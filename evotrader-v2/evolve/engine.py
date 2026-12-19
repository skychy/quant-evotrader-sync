# -*- coding: utf-8 -*-
"""进化引擎：代际循环（初始化 -> 回测评分 -> 淘汰 -> 变异/交叉/LLM 建议 -> 下一代）。

运行模式门控：
  learning  只做历史回测与进化，不产生任何订单请求。
  paper     在 learning 基础上，每代把冠军放到验证段做纸面推演并记账（仍不下单）。
  live      需接口确认词 LIVE 批准；切档后下单仍受 8787 实盘总开关
            （dry_run / strategy_enabled / 硬风控）双重保护。
            按冠军策略在最新信号上通过控制台 broker 真实下单（缺确认词时拒绝切换）。
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import random
import threading
import time
from collections import deque
from pathlib import Path

from . import backtest as BT
from . import broker as BR
from . import config as C
from . import explainer as EXPL
from . import gene as G
from . import insights as I
from . import market as M
from . import mutator as MUT
from . import operators as OP
from . import profile_sync
from . import store
from .advisor import StrategyAdvisor
from .assist import AssistService
from .console import ConsoleClient
from .llm import LLMClient, LLMError, LLMRouter, ai_mode_for_provider

log = logging.getLogger("tradeagent.evolve.engine")

LIVE_CONFIRM_WORD = "LIVE"
PAPER_CONFIRM_WORD = "PAPER"


def _plain_snapshot(obj) -> dict:
    """把 broker 返回的持仓/成交对象收敛成可 JSON 序列化的 dict（只读）。"""
    if isinstance(obj, dict):
        return {str(k): v for k, v in obj.items()
                if isinstance(v, (str, int, float, bool, type(None)))}
    d = getattr(obj, "__dict__", None)
    if isinstance(d, dict):
        return {str(k): v for k, v in d.items()
                if isinstance(v, (str, int, float, bool, type(None)))}
    return {"raw": str(obj)[:200]}


class ModeError(RuntimeError):
    pass


class EvolutionEngine:
    def __init__(self, workdir: str | Path, cfg: C.EvolveCfg | None = None,
                 *, llm_client=None, notifier=None, data_loader=None,
                 console_client=None, assist_service=None,
                 main_config: str | Path | None = None):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        C.load_env_file(self.workdir / ".env")
        self.cfg = cfg or C.load_config(self.workdir)
        # 个人中心主配置路径（EVOLVE_CONSOLE_CONFIG / 默认候选）。
        # 大模型等外部设置以它为唯一真值源，见 profile_sync。
        self._main_config = (str(main_config) if main_config
                             else str(profile_sync.console_config_path() or ""))
        # 启动即把个人中心的在线大模型配置投影到 cfg.llm（单向联动）
        profile_sync.apply_to_llm_cfg(self.cfg.llm, main_config=self._main_config)
        # 临时零 LLM 开关：workdir 下存在 .llm_temp_off 时强制关闭全部大模型
        # （本地主模型 + 在线兜底都不构建），进化只走纯规则/指标定向变异。
        # 这是一个文件级开关，不触碰任何 state.json / 交易配置；删除该文件并
        # 重启即可恢复原 LLM 链路。放在 profile_sync 之后，覆盖真值源投影。
        if (self.workdir / ".llm_temp_off").is_file():
            self.cfg.llm.enabled = False
            log.info("检测到 .llm_temp_off：本轮禁用全部 LLM，仅走规则/随机变异")
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self.phase = "idle"           # idle | running | stopping | stopped
        self.last_error = ""
        self.generation = 0
        self.current_generation = 0
        self._target_generations = 0
        # 运行方式：False=单次 N 代批处理（跑满即停）；True=持续挂机循环（直到 stop）
        self._continuous = False
        self.round = 0                # 持续挂机：当前轮次
        self.total_generations = 0    # 本次运行累计完成代数
        self._round_generations = 0   # 本轮已完成代数
        self.population: list[dict] = []
        self.scored: list[dict] = []
        self.champion: dict | None = None
        self.best_fitness: float | None = None
        self.history: list[dict] = []
        self._last_record_sig = ""
        self.rng = random.Random(int(self.cfg.evolution.seed))
        # E5：运行标识（workdir + seed + 启动时间戳派生），用于血统追溯
        self._run_id = hashlib.sha1(
            f"{Path(self.workdir).resolve()}|{int(self.cfg.evolution.seed)}|{int(time.time())}"
            .encode("utf-8")).hexdigest()[:16]
        self._event_lock = threading.Lock()
        self._events: deque[dict] = deque(maxlen=1000)
        self._event_seq = 0
        self._interrupted = False
        self._segments_train: list[list[dict]] = []
        self._segments_valid: list[list[dict]] = []
        # E7：测试段只在最终报告打开一次（不参与每代评估/冠军选择）
        self._segments_test: list[list[dict]] = []
        self._test_evaluated = False
        self._test_result: dict | None = None
        # E6：walk-forward 结果，只在最终报告算一次（不进每代/冠军选择）
        self._walk_forward_result: dict | None = None
        self._data_loaded = False
        self._data_loader = data_loader or M.load_bars
        # E4：累计评估基因次数（纯披露，不影响冠军选择）
        self._eval_count = 0
        # paper/sim 半仓出场状态（仅内存，不落盘、不碰 8788 state.json）。
        # 重启后无状态则不猜持仓、不补发半仓单，安全降级为旧行为。
        self._paper_partial_state: dict[str, dict] = {}

        self._notifier = notifier
        self._llm_client = llm_client
        self._advisor: StrategyAdvisor | None = None
        self._llm_build()
        # LLM 预取缓存：后台线程提前生成变异候选，主循环读缓存不阻塞。
        self._llm_prefetch: list[dict] = []
        self._llm_prefetch_lock = threading.Lock()
        self._llm_prefetch_ts = 0.0

        self._console_client = console_client
        if self._console_client is None:
            try:
                self._console_client = ConsoleClient(
                    self.cfg.console.base_url,
                    os.environ.get(self.cfg.console.token_env, "").strip(),
                    timeout_sec=self.cfg.console.timeout_sec,
                    cache_sec=self.cfg.console.cache_sec)
            except Exception as exc:  # noqa: BLE001
                log.warning("控制台聚合未初始化：%s", exc)
        self._assist = assist_service or AssistService(
            lambda: self.cfg, self.assist_context)

        # 下单适配层（直接对接控制台 broker，不做域名切换）
        self._broker = self._build_broker()

        self._restore()

    # ---------- LLM ----------
    def _llm_prefetch_async(self, scored_top: list[dict], n: int) -> None:
        """后台线程预取 LLM 变异候选（不阻塞 GA 主循环）。

        即使外部 LLM 卡死/401，该 daemon 线程自行结束；主循环读不到缓存
        就回退随机算子，遗传算法照常推进。
        """
        def _run() -> None:
            try:
                cands = self._advisor.propose_mutations(scored_top, n) if self._advisor else []
            except Exception as exc:  # noqa: BLE001 - LLM 故障回退随机
                log.warning("LLM 预取失败（回退随机算子）：%s", exc)
                cands = []
            with self._llm_prefetch_lock:
                self._llm_prefetch = cands
                self._llm_prefetch_ts = time.time()

        threading.Thread(target=_run, name="llm-prefetch", daemon=True).start()

    def _llm_take_prefetched(self) -> list[dict]:
        """主循环取预取候选（若有），无则返回空（用随机算子）。"""
        with self._llm_prefetch_lock:
            out = list(self._llm_prefetch)
            self._llm_prefetch = []
        return out

    def _llm_build(self) -> None:
        """构建 LLM 客户端。个人中心改了配置会自动重建（见 _llm_refresh）。

        单向联动：个人中心的在线大模型配置是真值源，evolve 侧不再独立维护。
        每次调用都重新读个人中心 —— 个人中心一改，下一轮就生效。
        """
        # 个人中心快照变化 → 丢弃旧客户端，强制重建
        prof = profile_sync.profile_llm(self._main_config)
        fp = (prof.get("base_url", ""), prof.get("model", ""),
              prof.get("fast_model", ""), prof.get("reasoning_model", ""),
              prof.get("enabled"), prof.get("api_key_set"))
        if fp != getattr(self, "_llm_profile_fp", None):
            self._llm_profile_fp = fp
            self._llm_client = None      # 触发下方重建
            if prof.get("configured"):
                log.info("检测到个人中心大模型配置变更，重建 LLM 客户端")

        if self._llm_client is None and self.cfg.llm.enabled:
            # 只用本地主模型：上游（个人中心在线配置）可能把主链路 base_url
            # 覆盖成在线端点（如 api.deepseek.com，余额不足 402 污染熔断）。
            # 这里强制把主链路锁定为本地 .11 / Qwen3:14B，并禁用在线兜底。
            self.cfg.llm.base_url = C.DEFAULT_LLM_BASE_URL
            self.cfg.llm.model = C.DEFAULT_LLM_MODEL
            if self.cfg.llm.fallback is not None:
                self.cfg.llm.fallback.enabled = False
            providers: list[tuple[str, LLMClient]] = []
            primary = self.cfg.llm.primary_provider()
            if primary.base_url and primary.model:
                # 密钥实时从个人中心 .env / 进程环境解析（不落盘）
                key = profile_sync.resolve_secret(
                    primary.api_key_env, main_config=self._main_config) \
                    or os.environ.get(primary.api_key_env, "").strip()
                try:
                    providers.append((primary.name, LLMClient(
                        primary.base_url, primary.model, api_key=key,
                        timeout_sec=primary.timeout_sec,
                        fast_model=self.cfg.llm.resolve_model("fast"),
                        reasoning_model=self.cfg.llm.resolve_model("reasoning"))))
                except LLMError as exc:
                    self.last_error = str(exc)
            fb = self.cfg.llm.fallback
            if fb is not None and fb.enabled and fb.base_url and fb.model:
                key = profile_sync.resolve_secret(
                    fb.api_key_env, main_config=self._main_config) \
                    or os.environ.get(fb.api_key_env, "").strip()
                try:
                    providers.append((fb.name or "fallback", LLMClient(
                        fb.base_url, fb.model, api_key=key,
                        timeout_sec=fb.timeout_sec)))
                except LLMError as exc:
                    log.warning("fallback provider 初始化失败：%s", exc)
            if providers:
                try:
                    self._llm_client = LLMRouter(providers)
                except LLMError as exc:
                    self.last_error = str(exc)
        if self._llm_client is not None:
            self._advisor = StrategyAdvisor(
                self._llm_client,
                generate_per_round=self.cfg.llm.generate_per_round,
                max_tokens=self.cfg.llm.max_tokens,
                temperature=self.cfg.llm.temperature)
        else:
            self._advisor = None

    def _llm_refresh(self) -> bool:
        """对外入口：按个人中心最新配置刷新 LLM（热生效）。返回是否发生重建。"""
        before = id(self._llm_client)
        # 先把个人中心的非密钥字段覆盖到 cfg.llm，再重建客户端
        profile_sync.apply_to_llm_cfg(self.cfg.llm, main_config=self._main_config)
        self._llm_build()
        return id(self._llm_client) != before

    def _latest_provider(self) -> str:
        return str(getattr(self._llm_client, "last_provider", "") or "")

    def _current_ai_mode(self) -> str:
        """该代实际生效链路：本地主模型 / 在线兜底 / 规则兜底。"""
        provider = self._latest_provider()
        if provider:
            return ai_mode_for_provider(provider)
        return str(getattr(self._llm_client, "ai_mode", "") or "rule_fallback")

    def _llm_wake_allowed(self, scored: list[dict]) -> bool:
        """省 Token：低频唤醒大模型。

        日常参数微调交给本地遗传算法，只在以下情形唤醒 reasoning_model：
          1. 每 N 代唤醒一次（默认每 5 代）；
          2. 出现连续回撤瓶颈（最近若干代 fitness 无改善）；
          3. 若配置了夜间半价优先窗口，且当前处于夜间窗口 → 放宽一次。

        返回 True 表示本轮可以调用 LLM。
        """
        ev = self.cfg.evolution
        every = max(1, int(getattr(ev, "llm_wake_every", 5) or 5))
        gen = int(self.generation) + 1          # 即将进入的代
        # 条件 1：每 N 代唤醒一次
        periodic = (gen % every == 0) or gen == 1
        # 条件 2：连续回撤瓶颈（最近 3 代 best_fitness 未改善）
        plateau = False
        try:
            window = max(2, int(getattr(ev, "llm_plateau_window", 3) or 3))
            hist = [h.get("best_fitness") for h in self.history[-window:]
                    if h.get("best_fitness") is not None]
            if len(hist) >= window and max(hist) <= hist[0] + 1e-9:
                plateau = True
        except Exception:  # noqa: BLE001
            plateau = False
        # 条件 3：夜间半价窗口优先
        night = False
        try:
            from . import token_guard as TG
            if bool(getattr(ev, "llm_night_prefer", False)):
                night = TG.in_night_window()
        except Exception:  # noqa: BLE001
            night = False

        allowed = periodic or plateau or night
        if not allowed:
            log.debug("LLM 跳过第 %d 代（低频唤醒：每 %d 代 / 瓶颈 / 夜间）", gen, every)
        return allowed

    def _dataset_fingerprint(self) -> str:
        """E5：当前数据集指纹（symbols + interval + bars + 首尾时间 + 数据哈希）。

        使用 _segments_train/valid 已加载的行情计算；未加载时返回空串（不编造）。
        E7：test 段仅在最终报告打开时计入指纹（见 evaluate_test_once）。
        """
        segs = list(self._segments_train) + list(self._segments_valid)
        if not segs:
            return ""
        bars = segs[0]
        if not bars:
            return ""
        # 数据哈希：全部已加载段的 OHLC 时间戳+收盘价序列，稳定且不泄露无关字段
        h = hashlib.sha1()
        for seg in segs:
            for b in seg:
                h.update(f"{b.get('t')}|{b.get('o')}|{b.get('c')}".encode("utf-8"))
        return I.dataset_fingerprint(
            symbols=list(self.cfg.data.symbols),
            interval=self.cfg.data.interval,
            bars=int(self.cfg.data.bars),
            first_t=bars[0].get("t"),
            last_t=bars[-1].get("t"),
            data_hash=h.hexdigest(),
            source=self.cfg.data.source)


    def _llm_provider_label(self) -> str:
        """事件展示用：成功时是实际 provider；全部失败时列出尝试过的名称。"""
        latest = self._latest_provider()
        if latest:
            return latest
        attempts = getattr(self._llm_client, "last_attempts", None)
        if attempts:
            return "/".join(str(x) for x in attempts) + "(失败)"
        return "none"

    # ---------- 指标驱动定向变异（LLM 不可用时自动启用） ----------
    def _metric_guided_enabled(self) -> bool:
        """LLM 完全不可用（未启用 / advisor None / rule_fallback）时启用。"""
        if self._advisor is None or not self.cfg.llm.enabled:
            return True
        mode = str(getattr(self._llm_client, "ai_mode", "") or "")
        return mode == "rule_fallback"

    def _metric_guided_breed(self, scored: list[dict], size: int) -> list[dict]:
        """按上一代回测短板定向变异，产出候选（确定性，不阻塞）。"""
        out: list[dict] = []
        if not scored:
            return out
        # 用前 3 名（指标最全）做定向变异
        for i, item in enumerate(scored[:3]):
            gene = item.get("gene")
            metrics = item.get("metrics") or {}
            if not gene:
                continue
            try:
                cand = MUT.mutate_guided(gene, metrics, seed=self.generation * 10 + i)
            except Exception as exc:  # noqa: BLE001 - 定向变异失败不阻塞
                log.warning("指标定向变异失败（回退随机）：%s", exc)
                continue
            if cand and G.fingerprint(cand) != G.fingerprint(gene):
                out.append(cand)
        self._emit(
            "llm", generation=self.generation + 1,
            provider="rule_fallback", ok=True, candidates=len(out),
            error="指标驱动定向变异（LLM 不可用，本地规则兜底）",
        )
        return out

    # ---------- 事件（页面实时进度；不落盘、不含密钥/prompt） ----------
    def _emit(self, kind: str, **fields) -> dict:
        with self._event_lock:
            self._event_seq += 1
            event = {"seq": self._event_seq, "ts": int(time.time()),
                     "type": kind, **fields}
            self._events.append(event)
        return event

    def events_since(self, since_seq: int = 0, limit: int = 200) -> dict:
        try:
            since = max(0, int(since_seq or 0))
        except (TypeError, ValueError):
            since = 0
        try:
            limit = max(1, min(500, int(limit or 200)))
        except (TypeError, ValueError):
            limit = 200
        with self._event_lock:
            items = [e for e in self._events if int(e.get("seq", 0)) > since]
            latest = self._event_seq
        if len(items) > limit:
            items = items[-limit:]
        return {"ok": True, "events": items, "latest_seq": latest,
                "since_seq": since}

    # ---------- 持久化恢复 ----------
    def _restore(self) -> None:
        state = store.load_state(self.workdir)
        if not state:
            return
        self.generation = int(state.get("generation") or 0)
        self.best_fitness = state.get("best_fitness")
        # E4：恢复累计评估计数（旧状态无该键时保持 0，不报错）
        ev = state.get("eval_count")
        if isinstance(ev, (int, float)) and float(ev) >= 0:
            self._eval_count = int(ev)
        if isinstance(state.get("champion"), dict):
            self.champion = state["champion"]
        pop = state.get("population")
        if isinstance(pop, list):
            genes: list[dict] = []
            for raw in pop:
                try:
                    g, _ = G.normalize(raw)
                    genes.append(g)
                except G.GeneError:
                    continue
            self.population = genes
        self.history = store.load_results(self.workdir, limit=200)
        # 最近一条已记录世代的种群签名：用于恢复“已记录、未繁殖”的停止窗口。
        for rec in reversed(self.history):
            sig = rec.get("population_sig") if isinstance(rec, dict) else ""
            if sig:
                self._last_record_sig = str(sig)
                break

    def _save(self) -> None:
        store.save_state(self.workdir, {
            "mode": self.cfg.mode,
            "phase": self.phase,
            "generation": self.generation,
            "best_fitness": self.best_fitness,
            "champion": self.champion,
            "population": self.population,
            "last_error": self.last_error,
            "eval_count": self._eval_count,
        })

    # ---------- 数据 ----------
    def ensure_data(self, *, force: bool = False) -> None:
        """加载/刷新所有标的行情并切分 train / valid / test 三段。

        E7：三段切分。valid 段只做晋级门槛（gate），test 段只在最终报告打开
        一次（见 evaluate_test_once）；每代评估只跑 train 与 valid。
        """
        if self._data_loaded and not force:
            return
        cache_dir = Path(self.cfg.data.cache_dir) if self.cfg.data.cache_dir \
            else self.workdir / "klines"
        train: list[list[dict]] = []
        valid: list[list[dict]] = []
        test: list[list[dict]] = []
        errors: list[str] = []
        ev = self.cfg.evolution
        valid_frac = float(getattr(ev, "valid_frac", 0.15))
        test_frac = float(getattr(ev, "test_frac", 0.15))
        for sym in self.cfg.data.symbols:
            try:
                bars = self._data_loader(
                    cache_dir, sym, self.cfg.data.interval, self.cfg.data.bars,
                    source=self.cfg.data.source,
                    freshness_sec=self.cfg.data.freshness_sec,
                    base_url=self.cfg.data.binance_base,
                    weex_base=self.cfg.data.weex_base,
                    weex_seed_ips=self.cfg.data.weex_seed_ips,
                    console_data_dir=self.cfg.data.console_data_dir)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{sym}: {exc}")
                continue
            if len(bars) < 200:
                errors.append(f"{sym}: 数据过短({len(bars)})")
                continue
            # E7：三段切分。valid 占 valid_frac，test 取剩余 (1-train-valid)，
            # 与 test_frac 默认值一致；test_frac 仅用于展示/校验。
            tr, va, te = M.split_train_valid_test(bars, ev.train_frac, valid_frac)
            train.append(tr)
            valid.append(va)
            test.append(te)
        if not train:
            raise M.MarketError("所有标的行情均不可用：" + "；".join(errors) or "未知原因")
        self._segments_train = train
        self._segments_valid = valid
        self._segments_test = test
        self._test_evaluated = False
        self._test_result = None
        self._data_loaded = True
        self._emit("data_loaded", source=self.cfg.data.source,
                   symbols=list(self.cfg.data.symbols),
                   interval=self.cfg.data.interval,
                   bars=int(self.cfg.data.bars),
                   train_frac=float(ev.train_frac),
                   valid_frac=valid_frac,
                   test_frac=test_frac,
                   train_bars=len(train[0]) if train else 0,
                   valid_bars=len(valid[0]) if valid else 0,
                   test_bars=len(test[0]) if test else 0,
                   usable=len(train), errors=errors[:5])
        if errors:
            log.warning("部分标的不可用：%s", "；".join(errors))

    # ---------- 评分 ----------
    def _bt_cfg(self) -> BT.BacktestCfg:
        return BT.BacktestCfg(fee_bps=self.cfg.data.fee_bps,
                              slippage_bps=self.cfg.data.slippage_bps,
                              initial_equity=self.cfg.data.initial_equity)

    def _fit_cfg(self) -> BT.FitnessCfg:
        e = self.cfg.evolution
        return BT.FitnessCfg.for_mode(
            self.cfg.mode, live_min_trades=e.min_trades,
            min_trades_floor=int(getattr(e, "min_trades_floor", 0) or 0),
            dd_penalty=e.dd_penalty, win_weight=e.win_weight)

    def score_gene(self, gene: dict) -> dict:
        """在训练段回测得到 fitness，验证段结果只作展示（防止样本内自嗨）。

        E7：验证段只做「晋级门槛」（gate），不参与 fitness 排序、不改冠军选择。
        valid_passed / valid_reason 为纯披露标记：冠军仍由 train fitness 决定；
        若某候选 valid 未过门槛，仅标记不能成为冠军（不用于排序）。
        """
        self.ensure_data()
        bt_cfg = self._bt_cfg()
        train_results = [BT.run_segment(gene, seg, bt_cfg) for seg in self._segments_train]
        train_m = BT.summarize(train_results)
        fit = BT.fitness(train_m, self._fit_cfg())
        valid_m: dict = {}
        valid_fit: float | None = None
        if self._segments_valid:
            valid_results = [BT.run_segment(gene, seg, bt_cfg) for seg in self._segments_valid]
            valid_m = BT.summarize(valid_results)
            valid_fit = BT.fitness(valid_m, self._fit_cfg())
        # E7：valid 晋级门槛判定（gate）。只在冠军选择时检查，不影响 train fitness。
        gate = self._valid_gate(valid_m, train_m, valid_fit)
        # E4：成功评估后累计 +1（纯披露，不影响选择）
        self._eval_count += 1
        return {"gene": gene, "fitness": fit, "metrics": train_m,
                "valid": {"fitness": valid_fit, "metrics": valid_m},
                "valid_passed": gate["passed"],
                "valid_reason": gate["reason"]}

    def _valid_gate(self, valid_m: dict, train_m: dict,
                    valid_fit: float | None) -> dict:
        """E7：valid 晋级门槛判定（只作 gate，不进 fitness 排序）。

        门槛：valid_trades >= valid_min_trades、valid_fitness > 0、
              valid_return >= train_return - valid_return_tolerance。
        valid_min_trades 默认 0 = 跟随 min_trades。
        返回 {"passed": bool, "reason": str}。
        """
        ev = self.cfg.evolution
        # 两档门槛：paper 跟随放宽后的 3 笔，live/learning 保持原 min_trades；
        # valid_min_trades 若显式设置则仍优先覆盖。
        base_min = self._fit_cfg().min_trades
        min_trades = int(getattr(ev, "valid_min_trades", 0) or base_min)
        tol = float(getattr(ev, "valid_return_tolerance", 0.05))
        if not valid_m:
            return {"passed": False, "reason": "无验证段数据"}
        valid_trades = int(valid_m.get("trades") or 0)
        if valid_trades < min_trades:
            return {"passed": False,
                    "reason": f"验证段交易 {valid_trades} 笔 < 门槛 {min_trades} 笔"}
        if valid_fit is None or not (float(valid_fit) > 0):
            return {"passed": False,
                    "reason": f"验证段 fitness {valid_fit} <= 0"}
        v_ret = valid_m.get("avg_return_pct")
        t_ret = train_m.get("avg_return_pct")
        if isinstance(v_ret, (int, float)) and isinstance(t_ret, (int, float)):
            if float(v_ret) < float(t_ret) - tol:
                return {"passed": False,
                        "reason": (f"验证段收益 {v_ret}% 低于训练段收益 "
                                   f"{t_ret}% - 容差 {tol}%")}
        return {"passed": True, "reason": "通过"}

    def score_population(self, *, emit: bool = True) -> list[dict]:
        scored = []
        total = len(self.population)
        gen = self.generation + 1
        for index, gene in enumerate(self.population, 1):
            # 每个候选回测前检查停止：最多跑完当前这一个原子小步。
            if self._stop.is_set():
                self._interrupted = True
                break
            item = self.score_gene(gene)
            scored.append(item)
            metrics = item["metrics"]
            if emit:
                self._emit(
                    "candidate", generation=gen, index=index, total=total,
                    name=gene.get("name", ""),
                    origin=gene.get("meta", {}).get("origin", ""),
                    fitness=item["fitness"],
                    avg_return_pct=metrics.get("avg_return_pct"),
                    win_rate_pct=metrics.get("win_rate_pct"),
                    max_dd_pct=metrics.get("max_dd_pct"),
                    trades=metrics.get("trades"))
            log.info("回测 %s fitness=%s ret=%s%% wr=%s%% trades=%s",
                     gene.get("name"), item["fitness"],
                     metrics.get("avg_return_pct"),
                     metrics.get("win_rate_pct"),
                     metrics.get("trades"))
        scored.sort(key=lambda x: x["fitness"], reverse=True)
        return scored

    def evaluate_test_once(self, gene: dict) -> dict | None:
        """E7：test 段只在最终报告打开一次。

        不参与每代评估与冠军选择。首次调用对指定基因在测试段回测，结果缓存；
        后续调用直接返回缓存（同一 run 内 test 只开一次）。返回 dict 含
        metrics / fitness / gene_name；无测试段或未加载数据时返回 None。
        """
        if self._test_evaluated:
            return self._test_result
        if not self._segments_test:
            return None
        bt_cfg = self._bt_cfg()
        try:
            test_results = [BT.run_segment(gene, seg, bt_cfg)
                            for seg in self._segments_test]
            test_m = BT.summarize(test_results)
            test_fit = BT.fitness(test_m, self._fit_cfg())
        except Exception as exc:  # noqa: BLE001
            log.warning("E7 测试段评估失败：%s", exc)
            self._test_result = {"metrics": {}, "fitness": None,
                                 "gene_name": (gene or {}).get("name", ""),
                                 "error": str(exc)[:200]}
            self._test_evaluated = True
            return self._test_result
        self._test_result = {
            "metrics": test_m,
            "fitness": test_fit,
            "gene_name": (gene or {}).get("name", ""),
        }
        self._test_evaluated = True
        self._emit("test_evaluated", gene=(gene or {}).get("name", ""),
                   fitness=test_fit,
                   avg_return_pct=test_m.get("avg_return_pct"),
                   trades=test_m.get("trades"))
        return self._test_result

    def walk_forward(self, gene: dict, folds: int = 3) -> dict:
        """E6：多折 walk-forward（展示用，不进冠军选择）。

        对给定基因做 ``folds`` 折 walk-forward：每折用该折起点之前的历史训练、
        紧邻之后验证，最后统一在尾段测试。返回各折 train/valid/test 指标与
        稳定性统计；仅用于展示策略在不同阶段的表现。
        """
        self.ensure_data()
        folds = max(2, min(int(folds), 8))
        per_fold: list[dict] = []
        bt_cfg = self._bt_cfg()
        for seg in self._segments_train:
            folds_data = M.walk_forward_folds(seg, folds)
            for fd in folds_data:
                tr, va, te = fd["train"], fd["valid"], fd["test"]
                r_tr = BT.summarize([BT.run_segment(gene, tr, bt_cfg)]) if tr else {}
                r_va = BT.summarize([BT.run_segment(gene, va, bt_cfg)]) if va else {}
                r_te = BT.summarize([BT.run_segment(gene, te, bt_cfg)]) if te else {}
                per_fold.append({
                    "fold": fd["fold"],
                    "train": {"fitness": BT.fitness(r_tr, self._fit_cfg()) if r_tr else None,
                              "avg_return_pct": r_tr.get("avg_return_pct"),
                              "trades": r_tr.get("trades")},
                    "valid": {"fitness": BT.fitness(r_va, self._fit_cfg()) if r_va else None,
                              "avg_return_pct": r_va.get("avg_return_pct"),
                              "trades": r_va.get("trades")},
                    "test": {"fitness": BT.fitness(r_te, self._fit_cfg()) if r_te else None,
                             "avg_return_pct": r_te.get("avg_return_pct"),
                             "trades": r_te.get("trades")},
                })
        # 稳定性：各折 train/valid fitness 的极差与均值
        def _stats(items):
            vals = [x.get("fitness") for x in items
                    if isinstance(x.get("fitness"), (int, float))]
            if not vals:
                return {"mean": None, "spread": None, "min": None, "max": None}
            return {"mean": round(sum(vals) / len(vals), 3),
                    "spread": round(max(vals) - min(vals), 3),
                    "min": round(min(vals), 3), "max": round(max(vals), 3)}
        train_fits = [x["train"] for x in per_fold]
        valid_fits = [x["valid"] for x in per_fold]
        return {
            "gene": (gene or {}).get("name", ""),
            "folds": folds,
            "per_fold": per_fold,
            "train_stability": _stats(train_fits),
            "valid_stability": _stats(valid_fits),
            "note": "多折 walk-forward 展示：每折只用该折之前数据训练、之后验证。",
        }

    # ---------- 种群 ----------
    def _init_population(self) -> None:
        pop: list[dict] = []
        seen: set[str] = set()
        for raw in G.SEED_GENES:
            g, _ = G.normalize(raw)
            fp = G.fingerprint(g)
            if fp not in seen:
                seen.add(fp)
                pop.append(g)
        while len(pop) < self.cfg.evolution.population_size:
            g = OP.random_gene(self.rng)
            fp = G.fingerprint(g)
            if fp in seen:
                continue
            seen.add(fp)
            pop.append(g)
        self.population = pop[:self.cfg.evolution.population_size]

    def _breed(self, scored: list[dict]) -> list[dict]:
        """精英保留 + 锦标赛选择 + 交叉/变异 + LLM 建议（可失败回退）。"""
        if self._stop.is_set():
            return self.population
        ev = self.cfg.evolution
        size = max(2, int(ev.population_size))
        elite = self.population_of(scored)[:max(1, min(int(ev.elite), size - 1))]
        next_pop: list[dict] = [copy.deepcopy(g) for g in elite]
        seen = {G.fingerprint(g) for g in next_pop}

        llm_quota = 0
        llm_candidates: list[dict] = []
        if self._advisor is not None and self.cfg.llm.enabled and self._llm_wake_allowed(scored):
            llm_quota = max(0, min(int(self.cfg.llm.generate_per_round),
                                   int(size * max(0.0, ev.llm_rate))))
            if llm_quota:
                # Zero-LLM-on-Read：LLM 变异候选走后台预取，主循环读缓存
                # 不阻塞。缓存有就用，没有（外部 LLM 卡死/401/还在算）就
                # 回退随机算子，遗传算法照常推进。
                llm_candidates = self._llm_take_prefetched()
                if not llm_candidates:
                    self._llm_prefetch_async([x for x in scored[:3]], llm_quota)
                    self._emit(
                        "llm", generation=self.generation + 1,
                        provider=self._llm_provider_label(),
                        ok=False, candidates=0, pending=True,
                        error="LLM 预取中（未阻塞，本轮用随机算子）",
                    )
                else:
                    self._emit(
                        "llm", generation=self.generation + 1,
                        provider=self._llm_provider_label(),
                        ok=True, candidates=len(llm_candidates),
                        error=(self._advisor.last_error if self._advisor else "")[:200],
                    )

        # LLM 不可用（rule_fallback / 未启用 / advisor None）时启用
        # 指标驱动定向变异器：按上一代回测短板定向调节，而非纯随机盲猜。
        if not llm_candidates and self._metric_guided_enabled():
            llm_candidates = self._metric_guided_breed(scored, size)

        # LLM 调用后检查停止：不再做随机变异/交叉，直接结束本轮。
        if self._stop.is_set():
            return self.population

        pool = self.population_of(scored)
        for cand in llm_candidates:
            if len(next_pop) >= size:
                break
            fp = G.fingerprint(cand)
            if fp in seen:
                continue
            seen.add(fp)
            next_pop.append(cand)

        guard = 0
        while len(next_pop) < size and guard < size * 40:
            guard += 1
            r = self.rng.random()
            child: dict
            if r < ev.mutation_rate or len(pool) < 2:
                parent = OP.tournament(self.population, scored, self.rng)
                child = OP.mutate(parent, self.rng)
            else:
                a = OP.tournament(self.population, scored, self.rng)
                b = OP.tournament(self.population, scored, self.rng)
                child = OP.crossover(a, b, self.rng)
            fp = G.fingerprint(child)
            if fp in seen:
                continue
            seen.add(fp)
            next_pop.append(child)
        return next_pop[:size]

    @staticmethod
    def population_of(scored: list[dict]) -> list[dict]:
        return [item["gene"] for item in scored]

    # ---------- 单代推进 ----------
    def _notify(self, text: str) -> None:
        if self._notifier is None:
            return
        try:
            self._notifier.send(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("通知发送异常：%s", exc)

    def _record_generation(self, scored: list[dict],
                           born: list[dict] | None = None) -> dict:
        top = scored[0] if scored else None
        # 逐代差异证据：种群指纹 + 本代新个体最佳者。即使冠军被精英保留
        # 原样延续，这两项仍随本代繁殖结果变化，决策卡不会重复上一代。
        population_sig = I.population_signature(scored)
        best_fresh = I.best_new(born if born is not None else scored, top)
        prev_top = ""
        if self.history:
            prev_top = str((self.history[-1].get("champion") or {})
                           .get("name") or "")
        champion_changed = None
        if top is not None and prev_top:
            champion_changed = top["gene"]["name"] != prev_top
        # E5：血统展开所需的名字→基因索引（仅当前种群，父代不在其中时留空指纹）
        gene_map = I.lineage_map(self.population or [])
        dataset_fp = self._dataset_fingerprint()
        # E9：种群多样性统计（轻量两两距离，纯展示/记录，不进冠军选择）
        population_diversity = G.population_diversity(self.population or [])
        record = {
            "ts": int(time.time()),
            "generation": self.generation,
            "mode": self.cfg.mode,
            "llm_provider": self._latest_provider(),
            "population_size": len(scored),
            "population_sig": population_sig,
            "best_new": best_fresh,
            "champion_changed": champion_changed,
            "dataset_fingerprint": dataset_fp,
            # E9：种群多样性（唯一形状率 / 平均两两距离 / 最近最远）
            "population_diversity": population_diversity,
            "seed": int(self.cfg.evolution.seed),
            "code_version": I.EVOLVE_CODE_VERSION,
            "run_id": self._run_id,
            "champion": {
                "name": top["gene"]["name"] if top else "",
                "gene": top["gene"] if top else None,
                "fitness": top["fitness"] if top else None,
                "metrics": top["metrics"] if top else None,
                "valid": top.get("valid") if top else None,
                "valid_passed": bool(top.get("valid_passed", True)) if top else None,
                "valid_reason": top.get("valid_reason", "") if top else "",
            },
            "individuals": [{
                "name": x["gene"]["name"],
                "origin": x["gene"]["meta"].get("origin", ""),
                "fitness": x["fitness"],
                "avg_return_pct": x["metrics"]["avg_return_pct"],
                "win_rate_pct": x["metrics"]["win_rate_pct"],
                "max_dd_pct": x["metrics"]["max_dd_pct"],
                "trades": x["metrics"]["trades"],
                "valid_fitness": (x.get("valid") or {}).get("fitness"),
                # E7：valid 晋级门槛标记（纯披露，不影响 train fitness 排序）
                "valid_passed": bool(x.get("valid_passed", True)),
                "valid_reason": x.get("valid_reason", ""),
                "parents": [{"name": p,
                             "fingerprint": I._fingerprint_safe(gene_map.get(p))}
                            for p in x["gene"]["meta"].get("parents") or []
                            if isinstance(p, (str, int))],
            } for x in scored[:20]],
        }
        store.append_result(self.workdir, record)
        self.history = (self.history + [record])[-200:]
        self._last_record_sig = population_sig
        if top is not None and self.cfg.experience.auto_record:
            try:
                cap = int(self.cfg.experience.max_cards)
                provider = self._latest_provider()
                # E8：对冠军跑成本翻倍影子回测（纯展示，不进 fitness）。
                cost_stress = None
                try:
                    bt_cfg = self._bt_cfg()
                    stressed = BT.shadow_cost_backtest(
                        top["gene"], self._segments_train, bt_cfg,
                        fee_mult=2.0, slip_mult=2.0)
                    cost_stress = I.cost_stress_view(
                        top.get("metrics"), stressed,
                        fee_mult=2.0, slip_mult=2.0)
                except Exception as exc:  # noqa: BLE001 - 展示失败不影响落盘
                    log.warning("E8 成本压力展示失败：%s", exc)
                decision = I.build_decision(
                    generation=self.generation, top=top, data_cfg=self.cfg.data,
                    mode=self.cfg.mode, llm_provider=provider,
                    ai_mode=self._current_ai_mode(),
                    population_sig=population_sig, best_new=best_fresh,
                    champion_changed=champion_changed,
                    dataset_fingerprint=dataset_fp,
                    seed=int(self.cfg.evolution.seed),
                    code_version=I.EVOLVE_CODE_VERSION,
                    run_id=self._run_id,
                    gene_map=gene_map,
                    evaluated_count=self._eval_count,
                    cost_stress=cost_stress,
                    test_result=self._test_result,
                    valid_gate={"passed": bool(top.get("valid_passed", True)),
                                "reason": top.get("valid_reason", "")},
                    walk_forward=self._walk_forward_result,
                    population_diversity=population_diversity)
                store.append_decision(self.workdir, decision, max_records=cap)
                experience = I.build_experience(
                    generation=self.generation, top=top, data_cfg=self.cfg.data)
                store.append_experience(self.workdir, experience, max_records=cap)
                self._emit("decision", generation=self.generation,
                           id=decision["id"], champion=decision["champion"],
                           fitness=decision.get("fitness"),
                           provider=provider)
                self._emit("experience", generation=self.generation,
                           id=experience["id"], title=experience["title"],
                           tags=experience.get("tags") or [])
            except Exception as exc:  # noqa: BLE001 - 卡片失败不影响进化/落盘
                log.warning("决策卡/经验卡写入失败：%s", exc)
        return record

    def _write_final_report(self, top: dict | None = None) -> None:
        """E7/E6：最终结论展示——在 test/walk_forward 算完后补写一张最终决策卡。

        代际循环内写的决策卡不含 test/walk_forward（它们在循环后才算）。这里在
        _run 末尾（最终报告）用已算好的 test_result + walk_forward 补写一张
        final_report 卡片，供前端展示。失败只记 warning，不影响主流程。
        """
        if top is None:
            if not self.scored:
                return
            top = self.scored[0]
        if not isinstance(top, dict) or not top.get("gene"):
            return
        try:
            cap = int(self.cfg.experience.max_cards)
            provider = self._latest_provider()
            gene_map = I.lineage_map(self.population or [])
            dataset_fp = self._dataset_fingerprint()
            population_sig = I.population_signature(self.scored)
            best_fresh = I.best_new(self.scored, top)
            decision = I.build_decision(
                generation=self.generation, top=top, data_cfg=self.cfg.data,
                mode=self.cfg.mode, llm_provider=provider,
                ai_mode=self._current_ai_mode(),
                population_sig=population_sig, best_new=best_fresh,
                dataset_fingerprint=dataset_fp,
                seed=int(self.cfg.evolution.seed),
                code_version=I.EVOLVE_CODE_VERSION,
                run_id=self._run_id,
                gene_map=gene_map,
                evaluated_count=self._eval_count,
                test_result=self._test_result,
                valid_gate={"passed": bool(top.get("valid_passed", True)),
                            "reason": top.get("valid_reason", "")},
                walk_forward=self._walk_forward_result,
                population_diversity=G.population_diversity(self.population or []))
            decision["is_final_report"] = True
            store.append_decision(self.workdir, decision, max_records=cap)
            self._emit("decision", generation=self.generation,
                       id=decision["id"], champion=decision["champion"],
                       fitness=decision.get("fitness"),
                       provider=provider, final_report=True)
            log.info("最终报告卡片已写入：第 %d 代冠军 %s（含 test+walk_forward）",
                     self.generation, decision.get("champion"))
        except Exception as exc:  # noqa: BLE001 - 展示失败不影响主流程
            log.warning("最终报告卡片写入失败：%s", exc)

    # ---------- 下单适配层 ----------
    def _console_exchange_cfg(self):
        """读控制台主配置的 exchange 段，交给控制台自己的 build_broker。

        不做任何域名/环境切换：sandbox=true 时控制台 broker 自动走 api-sim，
        sandbox=false 走 api-contract，同一把 Key。evolve 只读不改。
        """
        if not self.cfg.live.order_enabled:
            return None
        try:
            from .notify import _find_main_config
        except Exception:  # noqa: BLE001
            return None
        try:
            main_path, _ = _find_main_config(
                self.workdir, getattr(self.cfg.notify, "main_config", ""), "")
            if main_path is None:
                log.warning("evolve 下单：未找到控制台主配置，真实下单降级关闭")
                return None
            try:
                from ..config import load as load_main_cfg   # 作为子包时
            except ImportError:
                from tradeagent.config import load as load_main_cfg  # 顶层包+控制台同机
            main = load_main_cfg(main_path)
            exchange = getattr(main, "exchange", None)
            if exchange is None:
                return None
            # evolve 自己的交易对/杠杆覆盖到副本上，不污染主配置对象。
            # 注意 ExchangeCfg 的杠杆字段名是 default_leverage（不是 leverage）。
            import dataclasses
            fields = getattr(exchange, "__dataclass_fields__", {})
            overrides: dict = {}
            sym = str(self.cfg.live.symbol or getattr(exchange, "symbol", "") or "").strip()
            if sym and "symbol" in fields:
                overrides["symbol"] = sym
            lv = int(self.cfg.live.leverage or 0)
            if lv > 0:
                if "default_leverage" in fields:
                    overrides["default_leverage"] = lv
                elif "leverage" in fields:
                    overrides["leverage"] = lv
            # sandbox 由 evolve.live.sandbox 显式决定（True=模拟盘 api-sim /
            # False=实盘 api-contract），不跟随主配置，避免两边语义打架。
            if "sandbox" in fields:
                overrides["sandbox"] = bool(self.cfg.live.sandbox)
            return dataclasses.replace(exchange, **overrides) if overrides else exchange
        except Exception as exc:  # noqa: BLE001
            log.warning("evolve 下单：读取控制台 exchange 配置失败（降级不下单）：%s", exc)
            return None

    def _build_broker(self):
        """构建下单适配层（默认关闭；order_enabled=false 时绝不连交易所）。"""
        lv = self.cfg.live
        risk = BR.RiskGuard(
            max_notional_pct=float(lv.max_notional_pct),
            max_positions=int(lv.max_positions),
            max_daily_loss_pct=float(lv.max_daily_loss_pct))
        return BR.build_console_broker(
            enabled=bool(lv.order_enabled),
            risk=risk,
            notional_usdt=float(lv.notional_usdt),
            console_cfg=self._console_exchange_cfg())

    def broker_status(self) -> dict:
        """下单适配层状态快照（供 /api/evolve/status 展示）。"""
        try:
            return self._broker.status()
        except Exception as exc:  # noqa: BLE001
            return {"enabled": False, "available": False,
                    "init_error": f"status 失败：{exc}"}

    def live_status(self) -> dict:
        """live/paper 配置快照（供前端配置面板回显，不含 Key）。"""
        lv = self.cfg.live
        return {
            "order_enabled": bool(lv.order_enabled),
            "sandbox": bool(lv.sandbox),
            "symbol": lv.symbol,
            "leverage": int(lv.leverage),
            "notional_usdt": float(lv.notional_usdt),
            "max_notional_pct": float(lv.max_notional_pct),
            "max_positions": int(lv.max_positions),
            "max_daily_loss_pct": float(lv.max_daily_loss_pct),
            "paper_enabled": bool(lv.paper_enabled),
            "paper_initial_equity": float(lv.paper_initial_equity),
            "live_enabled": bool(self.cfg.live_enabled),
            "broker": self.broker_status(),
            # 账户权益自动同步（只读，不写死 1000）；仅在 learning 且外部
            # 账户连不上时 UI 才允许使用可编辑回退值。
            "account": self._account_view(),
        }

    def _account_view(self) -> dict:
        try:
            from . import equity_sync as EQ
            return EQ.account_snapshot(self.cfg.mode, sandbox=bool(self.cfg.live.sandbox))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "equity": None, "available": None,
                    "source": "", "label": "", "error": str(exc)[:200],
                    "fallback_allowed": self.cfg.mode == "learning",
                    "fallback_equity": 1000.0}

    def _latest_bars(self, n: int = 300) -> list[dict]:
        """取最新一段行情（优先 test 段尾部，其次 valid，最后 train）。

        paper/live 推演只在最新行情上做，不用历史回测段，避免"用未来"。
        """
        for seg in (self._segments_test, self._segments_valid,
                    self._segments_train):
            if seg and seg[0]:
                return seg[0][-n:]
        return []

    def _paper_forward(self, gene: dict, bars: list[dict]) -> dict:
        """按回测同规则，用最新行情做一次纸面成交推演（不触达交易所）。

        直接复用 backtest.run_segment，保证回测与 paper 账本同一套出场逻辑
        （含原版 TP1 半仓出场：TP1 平 ratio、剩仓保留原始 sl 扛到 TP2）。
        纯计算，不发送任何请求、不调用任何大模型。
        """
        from .backtest import run_segment, BacktestCfg
        gene = copy.deepcopy(gene)
        cfg = BacktestCfg(initial_equity=self.cfg.live.paper_initial_equity)
        res = run_segment(gene, bars, cfg)
        trades = [t.as_dict() for t in res.trades]
        return {"equity": round(res.equity_curve[-1] if res.equity_curve
                                else float(cfg.initial_equity), 4),
                "return_pct": round(res.return_pct, 4),
                "trades": trades, "n_trades": len(trades)}

    def _paper_broker_step(self, top: dict, bars: list[dict]) -> tuple[list[dict], list[dict]]:
        """paper 模拟盘下单：复用 _live_step 的信号→qty→place_market/close_position 逻辑。

        前置双校验由 _paper_step 完成（mode=paper + env=sim + sandbox=true）。
        本方法只以 confirm="" 调用 broker（绝不传 LIVE 确认词）；env=live 时上层已拦截。
        返回 (本次订单事件列表含 broker 回执, 下单后 positions() 快照)。
        """
        from .backtest import _signals, partial_exit_plan
        sig = _signals(top["gene"], bars)
        last_sig = sig[-1] if sig else 0
        gene = top["gene"]
        lv = self.cfg.live
        events: list[dict] = []
        sym = str(self._broker.symbol).upper()
        positions = self._broker.positions()
        open_pos = next((p for p in positions
                         if str(getattr(p, "symbol", "") or "").upper() == sym), None)
        side_txt = "long" if last_sig > 0 else ("short" if last_sig < 0 else "")
        gene_name = top["gene"]["name"]

        # 有持仓且信号反手 → 全平（不传 LIVE 确认词）
        if open_pos is not None and side_txt:
            p_side = str(getattr(open_pos, "side", "") or "").lower()
            if (p_side == "long" and last_sig < 0) or (p_side == "short" and last_sig > 0):
                result = self._broker.close_position(confirm="")
                events.append({"action": "close_flip", "side": p_side,
                               "gene": gene_name, "result": _plain_snapshot(result)})
                self._emit("paper_order", generation=self.generation,
                           action="close_flip", side=p_side, gene=gene_name)
                open_pos = None
                self._paper_partial_state.pop(sym, None)

        # 原版半仓出场：TP1 先平 ratio 仓，剩仓保留原始 sl 扛到 TP2。
        # 仅 paper + env=sim；绝不改止损、绝不调用任何模型、绝不碰 live。
        st = self._paper_partial_state.get(sym)
        if open_pos is not None and st is not None and not st.get("done"):
            pqty = 0.0
            for attr in ("qty", "contracts", "size", "amount"):
                try:
                    pqty = float(getattr(open_pos, attr, 0) or 0)
                except (TypeError, ValueError):
                    pqty = 0.0
                if pqty > 0:
                    break
            expected_left = float(st["qty"]) * (1.0 - float(st["ratio"]))
            if pqty > 0 and pqty <= expected_left * (1 + 1e-6):
                st["done"] = True  # 已平过半仓（例如进程重启后回读）
            if not st["done"]:
                last = bars[-1]
                hit_tp1 = ((float(last["h"]) >= st["tp1"]) if st["side"] == "long"
                           else (float(last["l"]) <= st["tp1"]))
                if hit_tp1:
                    close_qty = (pqty if pqty > 0 else float(st["qty"])) * float(st["ratio"])
                    close_side = "sell" if st["side"] == "long" else "buy"
                    result = self._broker.place_market(
                        close_side, close_qty,
                        client_id=f"evo-paper-tp1-{self.generation}",
                        price_hint=st["tp1"], confirm="", reduce_only=True,
                        skip_risk=True)
                    events.append({"action": "tp1_partial", "side": st["side"],
                                   "qty": round(close_qty, 6), "price": st["tp1"],
                                   "tp2": st["tp2"], "sl": st["sl"],
                                   "gene": gene_name, "result": _plain_snapshot(result),
                                   "note": "TP1 平半仓；剩仓保留原始止损，不移动保本"})
                    self._emit("paper_order", generation=self.generation,
                               action="tp1_partial", side=st["side"],
                               qty=round(close_qty, 6), gene=gene_name)
                    st["done"] = True
        if open_pos is None:
            self._paper_partial_state.pop(sym, None)

        # 无持仓且新信号 → 开仓（权益只读同步自 8788；paper/sim 双校验通过，跳过 broker 本地护栏）
        if open_pos is None and side_txt:
            price = float(bars[-1]["c"])
            try:
                from . import equity_sync as EQ
                acct = EQ.account_snapshot(self.cfg.mode, sandbox=bool(lv.sandbox))
                notional = EQ.effective_notional(
                    self.cfg.mode, sandbox=bool(lv.sandbox),
                    notional_usdt=float(lv.notional_usdt),
                    max_notional_pct=float(lv.max_notional_pct),
                    equity=acct.get("equity"))
            except Exception:  # noqa: BLE001 - 同步失败回退固定名义额
                notional = float(lv.notional_usdt)
            qty = float(notional) / max(price, 1e-9)
            result = self._broker.place_market(
                "buy" if last_sig > 0 else "sell", qty,
                client_id=f"evo-paper-{self.generation}",
                price_hint=price, confirm="", skip_risk=True)
            events.append({"action": "open", "side": side_txt,
                           "qty": round(qty, 6), "price": price,
                           "signal": last_sig, "gene": gene_name,
                           "result": _plain_snapshot(result)})
            self._emit("paper_order", generation=self.generation,
                       action="open", side=side_txt, qty=round(qty, 6), gene=gene_name)
            # 仅当基因启用半仓计划时记录；内存态，重启不猜持仓、不补单。
            plan = partial_exit_plan(gene)
            if plan is not None:
                sl_pct = float(gene["exit"]["sl_pct"])
                sign = 1.0 if last_sig > 0 else -1.0
                self._paper_partial_state[sym] = {
                    "side": side_txt, "qty": qty, "ratio": plan["ratio"],
                    "entry": price,
                    "tp1": price * (1 + sign * plan["tp1_pct"]),
                    "tp2": price * (1 + sign * plan["tp2_pct"]),
                    "sl": price * (1 - sign * sl_pct),
                    "gene": gene_name, "done": False,
                }

        positions_snap = [_plain_snapshot(p) for p in self._broker.positions()]
        return events, positions_snap

    def _paper_step(self, top: dict) -> None:
        """paper 模式：本地纸面推演 + 复用 broker 在 api-sim 真实下单并回传成交。

        安全双校验（缺一不可，任一不满足只做本地推演、绝不调用下单接口）：
          1) self.cfg.mode == "paper"；
          2) broker.available 且 broker.env == "sim"（sandbox=true）。
        绝不进入 env=live 分支、绝不传 LIVE 确认词、绝不触碰 8787 实盘、
        绝不写 8788 state.json（下单经 broker 走 api-sim，账本只写本地）。
        """
        bars = self._latest_bars(300)
        if len(bars) < 30:
            log.warning("paper 跳过：最新行情不足 30 根")
            return
        try:
            fwd = self._paper_forward(top["gene"], bars)
        except Exception as exc:  # noqa: BLE001 - 推演失败不影响主流程
            log.warning("paper 纸面推演失败（跳过记账）：%s", exc)
            return
        wins = sum(1 for t in fwd["trades"] if t["pnl"] > 0)

        broker = self._broker
        env = str(getattr(broker, "env", "") or "").strip().lower()
        paper_ok = (str(self.cfg.mode).strip().lower() == "paper"
                    and broker is not None and broker.available
                    and bool(self.cfg.live.sandbox)
                    and env == "sim")
        orders: list[dict] = []
        positions_snap: list[dict] = []
        if paper_ok:
            try:
                orders, positions_snap = self._paper_broker_step(top, bars)
            except Exception as exc:  # noqa: BLE001 - 下单失败只记录，不崩主循环
                log.warning("paper 模拟盘下单失败（只记录不崩主循环）：%s", exc)
                self._emit("paper_order_error", generation=self.generation,
                           error=str(exc)[:160])
        else:
            log.warning("paper 模拟盘下单跳过（双校验未通过）：mode=%s env=%s "
                        "available=%s sandbox=%s", self.cfg.mode, env or "none",
                        bool(broker and broker.available), bool(self.cfg.live.sandbox))
            # 只读回读持仓供账本展示；不下单、不写任何账户状态。
            if broker is not None and broker.available:
                try:
                    positions_snap = [_plain_snapshot(p) for p in broker.positions()]
                except Exception:  # noqa: BLE001
                    positions_snap = []

        record = {
            "ts": int(time.time()),
            "generation": self.generation,
            "gene": top["gene"]["name"],
            "kind": "paper_trade",
            "equity": fwd["equity"],
            "return_pct": fwd["return_pct"],
            "n_trades": fwd["n_trades"],
            "win_rate_pct": round(wins / fwd["n_trades"] * 100.0, 2) if fwd["n_trades"] else 0.0,
            "trades": fwd["trades"][-5:],
            "bars": len(bars),
            "note": "本地纸面推演 + api-sim 真实下单回执（双校验通过时）",
            "broker": {
                "env": env,
                "mode": str(self.cfg.mode),
                "eligible": paper_ok,
                "sandbox": bool(self.cfg.live.sandbox),
                "orders": orders,
                "positions": positions_snap,
            },
        }
        store.append_paper(self.workdir, record)
        log.info("paper 记账完成：%s 推演收益 %s%%（%d 笔）真实下单=%s 订单=%d",
                 top["gene"]["name"], fwd["return_pct"], fwd["n_trades"],
                 paper_ok, len(orders))

    def _live_step(self, top: dict) -> None:
        """live 模式：冠军策略在最新信号上通过控制台 broker 真实下单。

        双重批准已由 start()/set_mode() 保证（order_enabled + 确认词）。
        只在最新信号出现且无持仓时开仓；有持仓时按止盈止损/信号反手处理。
        任何护栏拦截只记录，不崩溃主循环。
        """
        if not self._broker.available:
            log.warning("live 下单跳过：broker 不可用")
            return
        bars = self._latest_bars(300)
        if len(bars) < 30:
            log.warning("live 下单跳过：最新行情不足 30 根")
            return
        try:
            from .backtest import _signals
            sig = _signals(top["gene"], bars)
            last_sig = sig[-1] if sig else 0
            lv = self.cfg.live
            positions = self._broker.positions()
            open_pos = next((p for p in positions
                             if str(getattr(p, "symbol", "") or "").upper()
                             == str(self._broker.symbol).upper()), None)
            side_txt = "long" if last_sig > 0 else ("short" if last_sig < 0 else "")
            # 有持仓：信号反手或平仓
            if open_pos is not None and side_txt:
                p_side = str(getattr(open_pos, "side", "") or "").lower()
                if (p_side == "long" and last_sig < 0) or (p_side == "short" and last_sig > 0):
                    self._broker.close_position(confirm="LIVE")
                    self._emit("live_order", generation=self.generation,
                               action="close_flip", side=p_side,
                               gene=top["gene"]["name"])
            # 无持仓且新信号：开仓
            if open_pos is None and side_txt:
                price = float(bars[-1]["c"])
                # 模拟盘/沙盒按账户权益比例计算名义额（不再写死固定值）；
                # 实盘用固定名义额（默认 50U）。权益只读同步，见 equity_sync。
                try:
                    from . import equity_sync as EQ
                    acct = EQ.account_snapshot(self.cfg.mode,
                                               sandbox=bool(lv.sandbox))
                    notional = EQ.effective_notional(
                        self.cfg.mode, sandbox=bool(lv.sandbox),
                        notional_usdt=float(lv.notional_usdt),
                        max_notional_pct=float(lv.max_notional_pct),
                        equity=acct.get("equity"))
                except Exception:  # noqa: BLE001
                    notional = float(lv.notional_usdt)
                qty = float(notional) / max(price, 1e-9)
                self._broker.place_market(
                    "buy" if last_sig > 0 else "sell", qty,
                    client_id=f"evo-{self.generation}",
                    price_hint=price, confirm="LIVE")
                self._emit("live_order", generation=self.generation,
                           action="open", side=side_txt, qty=round(qty, 6),
                           gene=top["gene"]["name"])
        except Exception as exc:  # noqa: BLE001 - 下单失败只记录，不崩主循环
            log.warning("live 下单失败（已记录，不影响主流程）：%s", exc)
            self._emit("live_order_error", generation=self.generation,
                       error=str(exc)[:160])

    def _step_generation(self) -> bool:
        """评估当前种群，记录并通知。不算繁殖。

        返回 False 表示因停止请求中断，未记录这一代。
        """
        self._interrupted = False
        with self._lock:
            self.current_generation = self.generation + 1
        gen = self.current_generation
        self._emit("generation_start", generation=gen,
                   population_size=len(self.population))
        # 上一代已评估个体的指纹：用于识别本代繁殖真正新增的个体。
        prev_fps = {G.fingerprint(x["gene"]) for x in self.scored}
        scored = self.score_population()
        if self._interrupted:
            self._emit("generation_aborted", generation=gen,
                       scored=len(scored), total=len(self.population))
            with self._lock:
                self.current_generation = 0
            return False
        self.scored = scored
        top = scored[0] if scored else None
        born = [x for x in scored
                if G.fingerprint(x["gene"]) not in prev_fps]

        with self._lock:
            self.generation += 1
            if top is not None:
                improved = (self.best_fitness is None
                            or top["fitness"] > float(self.best_fitness))
                if improved:
                    self.best_fitness = top["fitness"]
                    self.champion = {
                        "gene": top["gene"],
                        "fitness": top["fitness"],
                        "metrics": top["metrics"],
                        "valid": top.get("valid"),
                        # E7：valid 晋级门槛标记（纯披露，不改冠军=按 train fitness）
                        "valid_passed": bool(top.get("valid_passed", True)),
                        "valid_reason": top.get("valid_reason", ""),
                        "generation": self.generation,
                        "ts": int(time.time()),
                    }
                if self.cfg.mode == "paper":
                    self._paper_step(top)
                elif self.cfg.mode == "live":
                    self._live_step(top)
            self._record_generation(scored, born)
            self._save()

        self._emit(
            "generation_end", generation=self.generation,
            champion=top["gene"]["name"] if top else "",
            fitness=top["fitness"] if top else None,
            llm_provider=self._latest_provider())
        with self._lock:
            self.current_generation = 0

        if top is not None:
            log.info("第 %d 代完成：冠军 %s fitness=%s",
                     self.generation, top["gene"]["name"], top["fitness"])
            self._notify_generation(top)
            if self.champion is not None and self.champion.get("generation") == self.generation:
                self._notify_champion(top)
        return True

    def _notify_generation(self, top: dict) -> None:
        """每 500 代汇总一次（且距上次汇总至少 1 小时）；新纪录代交给 _notify_champion，避免重复刷屏。

        触发条件（满足其一才推，且同一代只推一条）：
          - 本代刷新历史最佳（best_fitness 创新高）→ 由 on_champion 推"新纪录"；
          - 第 500 的整数倍代 → 这里推"汇总"（受最小间隔 3600s 节流）。
        """
        from . import notify as N
        if self._notifier is None or not self._notifier.enabled:
            return
        is_new_best = (self.champion is not None
                       and self.champion.get("generation") == self.generation)
        champion_will_push = is_new_best and self.cfg.notify.on_champion
        is_milestone = self.generation > 0 and self.generation % 500 == 0
        # 非里程碑/非新纪录，或新纪录已由 champion 推送 → 不重复推
        if (not (is_milestone or is_new_best)) or champion_will_push:
            return
        if not self.cfg.notify.on_generation:
            return
        now_ts = time.time()
        min_interval = float(getattr(self.cfg.notify, "generation_min_interval_sec", 3600) or 0)
        last_ts = float(getattr(self, "_last_gen_notify_ts", 0.0) or 0.0)
        # 里程碑汇总最小间隔闸门（默认 1 小时）；新纪录兜底摘要不受此限，避免漏推
        if (not is_new_best and min_interval > 0
                and last_ts and now_ts - last_ts < min_interval):
            log.info("第 %d 代里程碑距上次汇总推送不足 %.0f 秒，跳过本次推送",
                     self.generation, min_interval)
            return
        text = N.format_generation(
            self.generation, top["gene"]["name"], top["metrics"],
            {"name": self.champion["gene"]["name"],
             "fitness": self.best_fitness} if self.champion else None,
            mode=self.cfg.mode)
        self._notify(text)
        if not is_new_best:
            self._last_gen_notify_ts = now_ts

    def _notify_champion(self, top: dict) -> None:
        from . import notify as N
        if self._notifier is None or not self._notifier.enabled:
            return
        if not self.cfg.notify.on_champion:
            return
        self._notify(N.format_champion(top["gene"], top["metrics"], self.cfg.mode))

    # ---------- 中断恢复 ----------
    @staticmethod
    def _fingerprints(items: list[dict]) -> list[str]:
        """scored 项（含 gene 键）或种群基因（直接是基因）的指纹集合。"""
        fps: list[str] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            gene = item.get("gene")
            if not isinstance(gene, dict):
                gene = item
            fps.append(G.fingerprint(gene))
        return sorted(fps)

    def _resume_prepare(self) -> bool:
        """补上“已记录本代、尚未繁殖”窗口丢失的繁殖。

        停止/重启若落在 _record_generation 之后、_breed 之前，工作目录
        保存的种群仍是刚记录过的同一批基因；直接开跑会把它们重复记成
        下一代（population_sig 相同、best_new 为空）。此处先补一次繁殖，
        保证每一代都有真实基因变化。返回是否补过繁殖。
        """
        if self._stop.is_set() or not self.population:
            return False
        rescored = False
        if self.scored:
            pending = (self._fingerprints(self.scored)
                       == self._fingerprints(self.population))
        else:
            pending = bool(self._last_record_sig) and (
                self._last_record_sig
                == I.population_signature([{"gene": g}
                                           for g in self.population]))
            if pending:
                # 服务重启后内存里没有评分，需先重评分同一批基因才能繁殖；
                # 这不是新的一代，因此不发候选事件、不写记录。
                recovered = self.score_population(emit=False)
                if self._interrupted or self._stop.is_set() or not recovered:
                    return False
                self.scored = recovered
                rescored = True
        if not pending:
            return False
        bred = self._breed(self.scored)
        if self._stop.is_set() or bred is self.population:
            return False
        self.population = bred
        self._emit("resume_breed", generation=self.generation,
                   population_size=len(self.population), rescored=rescored)
        log.info("恢复中断窗口：第 %d 代记录后未繁殖，已补繁殖 %d 个基因（重评分=%s）",
                 self.generation, len(self.population), rescored)
        return True

    # ---------- 主循环 ----------
    def _run_batch(self, target: int) -> int:
        """跑一轮（最多 target 代），返回本轮实际完成的代数。"""
        done = 0
        for _ in range(target):
            if self._stop.is_set():
                break
            if not self._step_generation():
                break
            if self._stop.is_set():
                break
            self.population = self._breed(self.scored)
            done += 1
            with self._lock:
                self.total_generations += 1
                self._round_generations += 1
        return done

    def _final_report(self) -> None:
        """E7：最终报告——test 段只在此打开一次（不在每代评估）。"""
        if self._stop.is_set() or self.champion is None:
            return
        champ_gene = self.champion.get("gene")
        if not champ_gene:
            return
        self.evaluate_test_once(champ_gene)
        # E6：walk-forward 同样只在最终报告算一次（不进每代/冠军选择）。
        # 失败只置 None，不影响主流程。
        try:
            folds = int(getattr(
                self.cfg.evolution, "walk_forward_folds", 0) or 3)
            self._walk_forward_result = self.walk_forward(
                champ_gene, folds=folds)
        except Exception as exc:  # noqa: BLE001
            log.warning("E6 walk-forward 展示失败（置空，不影响主流程）：%s", exc)
            self._walk_forward_result = None
        # 最终结论展示：补写一张含 test + walk_forward 的决策卡。
        if not self._stop.is_set():
            self._write_final_report(self.champion)

    def _run_continuous(self, target: int) -> None:
        """持续挂机：每轮跑满 target 代后经冷却自动开启下一轮，直到显式 stop。

        一轮没跑满（收到停止请求 / 世代被中断）时不再空转重开，避免
        在行情或数据异常时高速循环。
        """
        cooldown = max(0.0, float(getattr(
            self.cfg.evolution, "continuous_cooldown_sec", 3.0)))
        while not self._stop.is_set():
            with self._lock:
                self.round += 1
                self._round_generations = 0
                r = self.round
            self._emit("round_start", round=r, target_generations=target,
                       mode=self.cfg.mode)
            done = self._run_batch(target)
            self._emit("round_end", round=r, generations=done,
                       total_generations=self.total_generations)
            if self._stop.is_set() or done < target:
                break
            # 轮间冷却：可被 stop 立即打断
            self._stop.wait(cooldown)
        self._final_report()

    def _run(self, generations: int | None, continuous: bool = False) -> None:
        target = max(1, int(generations if generations is not None
                            else self.cfg.evolution.generations))
        try:
            with self._lock:
                self.last_error = ""
                self.current_generation = 0
                self._interrupted = False
                self._target_generations = target
                self._continuous = bool(continuous)
                self.round = 0
                self.total_generations = 0
                self._round_generations = 0
                if not self._stop.is_set():
                    self.phase = "running"
            self._emit("run_start", target_generations=target,
                       continuous=bool(continuous),
                       mode=self.cfg.mode,
                       llm_enabled=bool(self.cfg.llm.enabled),
                       llm_max_tokens=int(self.cfg.llm.max_tokens),
                       population_size=len(self.population))
            if not self._stop.is_set():
                self.ensure_data()
            if not self._stop.is_set() and not self.population:
                self._init_population()
                self._emit("population_ready",
                           population_size=len(self.population))
            if not self._stop.is_set():
                self._resume_prepare()
            if not self._stop.is_set():
                if continuous:
                    self._run_continuous(target)
                else:
                    self._run_batch(target)
                    self._final_report()
            log.info("进化结束：共 %d 代，最优 fitness=%s", self.generation, self.best_fitness)
        except Exception as exc:  # noqa: BLE001
            log.exception("进化循环异常")
            with self._lock:
                self.last_error = str(exc)[:500]
            self._emit("error", stage="run", message=str(exc)[:300])
        finally:
            stopped = self._stop.is_set()
            with self._lock:
                self.phase = "stopped" if stopped else "idle"
                self.current_generation = 0
                self._target_generations = 0
                err = self.last_error
                gen = self.generation
                best = self.best_fitness
            self._save()
            self._emit("run_end", stopped=stopped, generation=gen,
                       continuous=self._continuous, round=self.round,
                       total_generations=self.total_generations,
                       best_fitness=best, error=(err or "")[:200])

    def start(self, generations: int | None = None,
              continuous: bool = False) -> dict:
        if self.cfg.mode == "live":
            # live 必须已具备真实下单条件（order_enabled + broker 可用），否则拒绝。
            if not self.cfg.live.order_enabled:
                raise ModeError("live 模式未批准真实下单（live.order_enabled=false）。"
                                "请在 evolve_config.json 开启，并再次确认确认词 LIVE。")
            if not self._broker.available:
                raise ModeError(
                    f"live 下单适配层不可用：{getattr(self._broker, '_init_error', '') or '控制台 broker 未就绪'}。"
                    "真实下单未启用，禁止运行 live。")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise ModeError("进化已在运行中")
            self._stop.clear()
            self.last_error = ""
            self._interrupted = False
            self.phase = "running"
            self.current_generation = 0
            self._target_generations = max(
                1, int(generations if generations is not None
                       else self.cfg.evolution.generations))
            self._continuous = bool(continuous)
            self.round = 0
            self.total_generations = 0
            self._round_generations = 0
            self._thread = threading.Thread(
                target=self._run, args=(generations, bool(continuous)),
                name="evolve-loop", daemon=True)
            self._thread.start()
        return {"ok": True, "phase": "running",
                "continuous": bool(continuous),
                "message": ("持续挂机进化已启动（不限代数，直到手动停止）"
                            if continuous else "进化已启动")}

    def stop(self, wait_sec: float = 0.0) -> dict:
        """请求停止：立即返回，最多等当前一个原子小步（回测/LLM 调用）结束。

        重复调用幂等：不会重复发事件，也不会报错。
        """
        with self._lock:
            already = self._stop.is_set()
            t = self._thread
            alive = bool(t is not None and t.is_alive())
            if alive and not already:
                self.phase = "stopping"
            phase = self.phase
        if not already:
            self._stop.set()
            if alive:
                self._emit("stop_requested", generation=self.current_generation,
                           message="收到停止请求，等当前原子步完成后退出")
        if wait_sec > 0 and t is not None and t.is_alive():
            t.join(timeout=wait_sec)
        with self._lock:
            alive = bool(self._thread is not None and self._thread.is_alive())
            phase = self.phase
            stopping = bool(alive and phase == "stopping")
        if not alive:
            message = "未在运行" if not already else "已停止"
        else:
            message = "停止中…" if stopping else "已请求停止"
        return {"ok": True, "stopping": stopping, "phase": phase,
                "message": message}

    def run_blocking(self, generations: int | None = None,
                     continuous: bool = False) -> dict:
        """同步跑完（CLI 冒烟/测试用）。

        continuous=True 时会一直循环到 stop()，仅应由测试线程驱动。
        """
        self._stop.clear()   # 新一次运行不应继承上一次的停止请求
        self._run(generations, continuous=continuous)
        return {"ok": not self.last_error, "generation": self.generation,
                "continuous": self._continuous, "round": self.round,
                "total_generations": self.total_generations,
                "best_fitness": self.best_fitness, "error": self.last_error}

    # ---------- 模式 ----------
    def set_mode(self, mode: str, confirm: str = "") -> dict:
        mode = str(mode or "").strip().lower()
        if mode not in C.VALID_MODES:
            raise ModeError(f"未知模式：{mode}（可选 learning/paper/live）")
        with self._lock:
            if mode == "live":
                # 配置级 live_enabled 总闸已移除：实盘安全改由 confirm=LIVE 确认词
                # + 8787 实盘总开关（dry_run / strategy_enabled / 硬风控）双重保护。
                if str(confirm).strip().upper() != LIVE_CONFIRM_WORD:
                    raise ModeError("切到 live 需要在 confirm 字段输入确认词 LIVE。"
                                    "live 模式会按冠军策略在最新信号上真实下单；"
                                    "即便切换成功，下单仍受 8787 实盘总开关"
                                    "（dry_run / strategy_enabled / 硬风控）双重保护。")
            if mode == "paper" and self.phase == "running":
                raise ModeError("运行中不能切换模式，请先停止进化。")
            if mode == "paper":
                if str(confirm).strip().upper() != PAPER_CONFIRM_WORD:
                    raise ModeError("纸面成交需要明确批准：在 confirm 字段输入确认词 PAPER。")
            self.cfg.mode = mode
            C.save_config(self.workdir, self.cfg)
            self._save()
        return {"ok": True, "mode": mode}

    def live_approve(self, enabled: bool) -> dict:
        """配置级 live 批准开关（仍需接口确认词 LIVE）。"""
        self.cfg.live_enabled = bool(enabled)
        C.save_config(self.workdir, self.cfg)
        return {"ok": True, "live_enabled": self.cfg.live_enabled}

    def update_live(self, *, order_enabled: bool | None = None,
                    sandbox: bool | None = None, symbol: str | None = None,
                    leverage: int | None = None, notional_usdt: float | None = None,
                    max_notional_pct: float | None = None,
                    max_positions: int | None = None,
                    max_daily_loss_pct: float | None = None,
                    paper_enabled: bool | None = None,
                    paper_initial_equity: float | None = None,
                    confirm: str | None = None) -> dict:
        """热更新 live/paper 下单配置（保存后重建 broker，立即生效）。

        开真实下单（order_enabled=true）需要确认词 LIVE；关掉（false）不需要。
        """
        with self._lock:
            # 「保存下单配置」在持续挂机进化运行中也必须立即热生效：
            # 本方法持有 self._lock，与 _step_generation 的写路径互斥，
            # 因此运行中重建 broker 是线程安全的，下一代即刻用新配置。
            lv = self.cfg.live
            # 开真实下单前强制确认（防误触，页面与接口同守）
            if order_enabled is not None and bool(order_enabled) and lv.order_enabled is False:
                if str(confirm or "").strip().upper() != LIVE_CONFIRM_WORD:
                    raise ModeError(
                        "开启真实下单需在 confirm 字段输入确认词 LIVE。"
                        "请确认当前是模拟盘（sandbox=true）后再开。")
            if order_enabled is not None:
                lv.order_enabled = bool(order_enabled)
            if sandbox is not None:
                lv.sandbox = bool(sandbox)
            if symbol is not None:
                lv.symbol = str(symbol).strip() or lv.symbol
            if leverage is not None:
                lv.leverage = int(max(1, min(125, leverage)))
            if notional_usdt is not None:
                lv.notional_usdt = float(max(0.0, min(10000.0, notional_usdt)))
            if max_notional_pct is not None:
                lv.max_notional_pct = float(max(0.001, min(1.0, max_notional_pct)))
            if max_positions is not None:
                lv.max_positions = int(max(1, min(20, max_positions)))
            if max_daily_loss_pct is not None:
                lv.max_daily_loss_pct = float(max(0.001, min(1.0, max_daily_loss_pct)))
            if paper_enabled is not None:
                lv.paper_enabled = bool(paper_enabled)
            if paper_initial_equity is not None:
                lv.paper_initial_equity = float(
                    max(1.0, min(1_000_000.0, paper_initial_equity)))
            C.save_config(self.workdir, self.cfg)
            # 立即重建 broker（order_enabled / 风控参数变化都要生效）
            self._broker = self._build_broker()
            self._emit("live_config", order_enabled=bool(lv.order_enabled),
                       sandbox=bool(lv.sandbox), symbol=lv.symbol,
                       notional_usdt=float(lv.notional_usdt),
                       available=self._broker.available)
            return {"ok": True, "live": self.broker_status()}

    # ---------- 配置热更新 ----------
    def update_llm(self, *, base_url: str | None = None, model: str | None = None,
                   fast_model: str | None = None,
                   reasoning_model: str | None = None,
                   api_key: str | None = None, timeout_sec: int | None = None,
                   max_tokens: int | None = None, enabled: bool | None = None,
                   generate_per_round: int | None = None,
                   fallback_enabled: bool | None = None,
                   fallback_name: str | None = None,
                   fallback_base_url: str | None = None,
                   fallback_model: str | None = None,
                   fallback_api_key: str | None = None,
                   fallback_timeout_sec: int | None = None) -> dict:
        llm = self.cfg.llm
        if base_url is not None:
            llm.base_url = str(base_url).strip()
        if model is not None:
            llm.model = str(model).strip()
        # 快慢分级模型：空串=清除该槽位，回退主模型 model（向后兼容单模型配置）。
        if fast_model is not None:
            llm.fast_model = str(fast_model).strip()
        if reasoning_model is not None:
            llm.reasoning_model = str(reasoning_model).strip()
        if timeout_sec is not None:
            llm.timeout_sec = max(5, min(600, int(timeout_sec)))
        if max_tokens is not None:
            # 与 token_guard.REASONING_MAX_TOKENS 保持一致：Qwen3:14B 等思考
            # 模型先吃 reasoning token，1600 会把 content 截成半截 JSON 数组，
            # 主备双双解析失败 → rule_fallback → 进化每代 0 分。
            from . import token_guard as TG
            llm.max_tokens = max(256, min(TG.REASONING_MAX_TOKENS,
                                          int(max_tokens)))
        if enabled is not None:
            llm.enabled = bool(enabled)
        if generate_per_round is not None:
            llm.generate_per_round = max(0, min(6, int(generate_per_round)))
        if api_key is not None and str(api_key).strip():
            C.write_env_secret(self.workdir / ".env", llm.api_key_env, str(api_key).strip())

        fallback_requested = any((
            fallback_enabled is not None,
            fallback_name is not None,
            fallback_base_url is not None,
            fallback_model is not None,
            fallback_timeout_sec is not None,
            fallback_api_key is not None and bool(str(fallback_api_key).strip()),
        ))
        if fallback_requested:
            if llm.fallback is None:
                llm.fallback = C.LLMProviderCfg()
            fb = llm.fallback
            if fallback_enabled is not None:
                fb.enabled = bool(fallback_enabled)
            if fallback_name is not None:
                fb.name = str(fallback_name).strip() or "fallback"
            if fallback_base_url is not None:
                fb.base_url = str(fallback_base_url).strip()
            if fallback_model is not None:
                fb.model = str(fallback_model).strip()
            if fallback_timeout_sec is not None:
                fb.timeout_sec = max(5, min(600, int(fallback_timeout_sec)))
            if fallback_api_key is not None and str(fallback_api_key).strip():
                if not fb.api_key_env:
                    fb.api_key_env = "EVOLVE_LLM_FALLBACK_API_KEY"
                C.write_env_secret(self.workdir / ".env", fb.api_key_env,
                                   str(fallback_api_key).strip())

        C.save_config(self.workdir, self.cfg)
        self._llm_client = None   # 重建
        self._llm_build()
        return {"ok": True, "llm": self.llm_status()}

    @staticmethod
    def _mask_key(key: str) -> str:
        return (key[:3] + "****" + key[-4:]) if len(key) > 8 else ("****" if key else "")

    def _provider_status(self, provider: C.LLMProviderCfg, role: str,
                         *, enabled: bool | None = None) -> dict:
        key = os.environ.get(provider.api_key_env, "") or ""
        last_error = ""
        if isinstance(self._llm_client, LLMRouter):
            last_error = self._llm_client.last_errors.get(provider.name, "")
        latest = self._latest_provider()
        return {
            "name": provider.name,
            "role": role,
            "enabled": bool(provider.enabled) if enabled is None else bool(enabled),
            "configured": bool(provider.base_url and provider.model),
            "base_url": provider.base_url,
            "model": provider.model,
            "timeout_sec": provider.timeout_sec,
            "has_key": bool(key),
            "key_mask": self._mask_key(key),
            "last_error": last_error,
            "active": bool(latest and latest == provider.name),
        }

    def llm_status(self) -> dict:
        key = os.environ.get(self.cfg.llm.api_key_env, "")
        primary = self.cfg.llm.primary_provider()
        primary_status = self._provider_status(
            primary, "primary", enabled=self.cfg.llm.enabled)
        providers = [primary_status]
        if self.cfg.llm.fallback is not None:
            fallback_status = self._provider_status(self.cfg.llm.fallback, "fallback")
            providers.append(fallback_status)
        else:
            fallback_status = {
                "name": "fallback", "role": "fallback", "enabled": False,
                "configured": False, "base_url": "", "model": "",
                "timeout_sec": 60, "has_key": False, "key_mask": "",
                "last_error": "", "active": False,
            }
            providers.append(fallback_status)
        return {
            "enabled": self.cfg.llm.enabled,
            "base_url": self.cfg.llm.base_url,
            "model": self.cfg.llm.model,
            # 快慢分级槽位（空串=回退主模型）
            "fast_model": self.cfg.llm.fast_model,
            "reasoning_model": self.cfg.llm.reasoning_model,
            "fast_model_effective": self.cfg.llm.resolve_model("fast"),
            "reasoning_model_effective": self.cfg.llm.resolve_model("reasoning"),
            "timeout_sec": self.cfg.llm.timeout_sec,
            "max_tokens": self.cfg.llm.max_tokens,
            "has_key": bool(key),
            "key_mask": self._mask_key(key),
            "ready": bool(self._llm_client is not None),
            # 当前运行模式：online / local_ollama / rule_fallback
            "ai_mode": str(getattr(self._llm_client, "ai_mode", "")
                           or ("online" if self._llm_client else "rule_fallback")),
            "last_error": self._advisor.last_error if self._advisor else "",
            "latest_provider": self._latest_provider(),
            "providers": providers,
            "fallback": fallback_status,
        }

    def test_llm(self) -> dict:
        if self._llm_client is None:
            return {"ok": False, "providers": [],
                    "error": "LLM 未启用或未配置 base_url/model"}
        out = self._llm_client.test_connection()
        if isinstance(out, dict) and "providers" not in out:
            out = {**out, "providers": [{"name": "primary", **out}]}
        return out

    def update_data(self, *, source: str | None = None,
                    symbols=None, interval: str | None = None,
                    bars=None, console_data_dir: str | None = None) -> dict:
        """切换行情源/标的/周期（下一次 ensure_data 生效，不重启）。"""
        with self._lock:
            if self.phase in ("running", "stopping"):
                raise ModeError("运行中不能切换数据源，请先停止进化。")
            data = self.cfg.data
            if source is not None:
                src = str(source).strip().lower()
                if src not in ("binance", "weex", "console", "synthetic"):
                    raise ModeError("数据源只能是 binance / weex / console")
                data.source = src
            if symbols is not None:
                raw = symbols.split(",") if isinstance(symbols, str) else list(symbols)
                clean: list[str] = []
                for item in raw:
                    sym = "".join(ch for ch in str(item).upper()
                                  if ch.isalnum() or ch in "/:_-")
                    if sym and sym not in clean:
                        clean.append(sym)
                if not clean or len(clean) > 5:
                    raise ModeError("标的数量必须在 1~5 之间")
                data.symbols = clean
            if interval is not None:
                tf = str(interval).strip()
                if tf not in M._INTERVAL_SEC:
                    raise ModeError(f"不支持的周期 {tf!r}")
                if data.source == "weex" and tf not in M.WEEX_INTERVALS:
                    raise ModeError(
                        f"WEEX 不支持周期 {tf!r}，可选：{', '.join(sorted(M.WEEX_INTERVALS))}")
                data.interval = tf
            if bars is not None:
                n = int(bars)
                # 扩历史上限 7200+（15m × 75 天）。binance / weex 均自动分页。
                if not 200 <= n <= M.BINANCE_MAX_BARS * M.BINANCE_MAX_PAGES:
                    raise ModeError(
                        f"bars 必须在 200~{M.BINANCE_MAX_BARS * M.BINANCE_MAX_PAGES} 之间")
                if data.source == "weex" and n > M.WEEX_MAX_BARS:
                    # WEEX 的 klines 接口不认 startTime/endTime（实测被忽略），
                    # 没有时间游标就无法回溯更长历史：如实夹到上限并提示，
                    # 而不是让调用方以为拿到了 7200 根。
                    n = M.WEEX_MAX_BARS
                    log.warning(
                        "WEEX K 线接口无时间游标，单次上限 %d 根；已按 %d 根执行。"
                        "需要 7200 根请把行情源切到 binance。", M.WEEX_MAX_BARS, n)
                data.bars = n
            if data.source == "weex" and data.interval not in M.WEEX_INTERVALS:
                raise ModeError(
                    f"WEEX 不支持周期 {data.interval!r}，可选："
                    f"{', '.join(sorted(M.WEEX_INTERVALS))}")
            if console_data_dir is not None:
                data.console_data_dir = str(console_data_dir).strip()
            C.save_config(self.workdir, self.cfg)
            self._data_loaded = False
            self._segments_train = []
            self._segments_valid = []
            self._segments_test = []
            self._test_evaluated = False
            self._test_result = None
            self._emit("data_config", source=data.source,
                       symbols=list(data.symbols), interval=data.interval,
                       bars=int(data.bars))
            return {"ok": True, "data": self._data_meta()}

    def _data_meta(self) -> dict:
        ev = self.cfg.evolution
        return {
            "source": self.cfg.data.source,
            "symbols": list(self.cfg.data.symbols),
            "interval": self.cfg.data.interval,
            "bars": self.cfg.data.bars,
            "loaded": self._data_loaded,
            "train_segments": len(self._segments_train),
            # E7：三段切分 + 测试段状态（只在最终报告打开）
            "train_frac": float(getattr(ev, "train_frac", 0.7)),
            "valid_frac": float(getattr(ev, "valid_frac", 0.15)),
            "test_frac": float(getattr(ev, "test_frac", 0.15)),
            "test_evaluated": self._test_evaluated,
            "test_bars": len(self._segments_test[0]) if self._segments_test else 0,
            "valid_bars": len(self._segments_valid[0]) if self._segments_valid else 0,
            "recommended_sources": (["binance"] if self.cfg.mode == "learning"
                                    else ["weex", "console"]),
            "console_data_dir": self.cfg.data.console_data_dir,
            "weex_base": self.cfg.data.weex_base,
        }

    def decisions_view(self, limit: int = 20, offset: int = 0) -> dict:
        cards = store.load_decisions(self.workdir, limit=limit, offset=offset)
        return {"ok": True, "cards": cards,
                "total": store.count_jsonl(store.decisions_path(self.workdir)),
                "offset": max(0, int(offset or 0)),
                "limit": max(1, min(int(limit or 20), 200))}

    def experience_view(self, limit: int = 20, offset: int = 0,
                        mark: str | None = None) -> dict:
        cards = store.load_experience(self.workdir, limit=limit,
                                      offset=offset, mark=mark)
        return {"ok": True, "cards": cards,
                "total": store.count_experience(self.workdir, mark=mark or None),
                "offset": max(0, int(offset or 0)),
                "limit": max(1, min(int(limit or 20), 100)),
                "mark": mark or ""}

    def mark_experience(self, card_id: str, mark: str) -> dict:
        card_id = str(card_id or "").strip()
        if not card_id:
            raise ModeError("card_id 不能为空")
        marks = store.save_mark(self.workdir, card_id, mark)
        return {"ok": True, "id": card_id,
                "mark": marks.get(card_id, ""), "marks": len(marks)}

    def console_view(self) -> dict:
        if self._console_client is None:
            return {"ok": False, "error": "控制台聚合未初始化"}
        try:
            return self._console_client.overview()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "degraded": True,
                    "error": f"控制台聚合失败：{exc}"[:300]}

    def assist_context(self) -> dict:
        with self._lock:
            champion = copy.deepcopy(self.champion) if self.champion else None
            data = self._data_meta()
        gene = (champion or {}).get("gene")
        return {
            "mode": self.cfg.mode,
            "phase": self.phase,
            "generation": self.generation,
            "best_fitness": self.best_fitness,
            "data": data,
            "champion": {
                "name": (champion or {}).get("gene", {}).get("name", ""),
                "fitness": (champion or {}).get("fitness"),
                "metrics": (champion or {}).get("metrics"),
                "valid": (champion or {}).get("valid"),
                "gene": I._gene_view(gene) if gene else None,
            } if champion else None,
            "recent_decisions": store.load_decisions(self.workdir, limit=5),
            "experience": store.load_experience(self.workdir, limit=5),
            "note": "只读上下文，已剔除密钥与账户信息；基于历史回测，不构成投资建议。",
        }

    def ask_assist(self, question: str) -> dict:
        if self._assist is None:
            return {"ok": False, "error": "ASSIST 未初始化"}
        return self._assist.ask(question)

    # ---------- 查询 ----------
    def snapshot(self) -> dict:
        with self._lock:
            running = bool(self._thread is not None and self._thread.is_alive())
            paper_records = store.load_paper(self.workdir, limit=20)
            snap = {
                "ok": True,
                "mode": self.cfg.mode,
                "live_enabled": self.cfg.live_enabled,
                "executor_ready": self._broker.available if self._broker else False,
                "broker": self.broker_status(),
                "live": self.live_status(),
                "phase": self.phase,
                "running": running,
                "generation": self.generation,
                "current_generation": self.current_generation,
                "target_generations": self._target_generations,
                # 运行方式：单次 N 代批处理 vs 持续挂机循环
                "continuous": self._continuous,
                "round": self.round,
                "total_generations": self.total_generations,
                "generations_per_round": self._target_generations,
                "remaining_generations": max(0, self._target_generations -
                    (self._round_generations if self._continuous
                     else self.total_generations)),
                "best_fitness": self.best_fitness,
                "champion": self.champion,
                "population_size": len(self.population),
                "llm": self.llm_status(),
                "notify": self._notifier.status if self._notifier else {"enabled": False, "reason": "未初始化"},
                "data": self._data_meta(),
                "console": {
                    "base_url": self.cfg.console.base_url or "http://127.0.0.1:8788",
                    "has_token": bool(os.environ.get(self.cfg.console.token_env, "")),
                    "cache_sec": self.cfg.console.cache_sec,
                },
                "assist": {
                    "enabled": bool(self.cfg.assist.enabled),
                    "llm_ready": bool(self.cfg.llm.enabled and self._llm_client),
                },
                "decisions_count": store.count_jsonl(store.decisions_path(self.workdir)),
                "experience_count": store.count_jsonl(store.experience_path(self.workdir)),
                "paper": {"records": len(paper_records), "recent": paper_records[-5:]},
                # E7：test 段只在最终报告打开一次；walk-forward 结果（如有）
                "test_result": self._test_result,
                "walk_forward": getattr(self, "_walk_forward_result", None),
                "last_error": self.last_error,
                "updated_at": int(time.time()),
            }
        snap["latest_provider"] = self._latest_provider()
        with self._event_lock:
            snap["event_seq"] = self._event_seq
        return snap

    def deploy_champion(self) -> dict:
        """把当前冠军基因推送进 quant-agent 模拟盘策略库（三段式：sim）。

        只写 sim 库（/opt/quant-agent/data/sim/），绝不动实盘库。
        返回推送结果；无冠军时抛 ValueError。
        """
        with self._lock:
            top = self.scored[0] if self.scored else None
            if top is None or not top.get("gene"):
                raise ValueError("还没有冠军，先跑一轮进化")
            gene = top["gene"]
            metrics = top.get("metrics") or {}
            valid = top.get("valid") or {}
            entry = gene.get("entry") or {}
            exit_cfg = gene.get("exit") or {}
            sizing = gene.get("sizing") or {}

            # ── 样本外盲测准入（OOS Guard）：防过拟合「背题」基因 ──
            oos = self._oos_guard(gene)
            if not oos["passed"]:
                raise ValueError(
                    f"样本外盲测未通过，禁止推送（{oos['reason']}）。"
                    f"该基因是过拟合候选，继续进化筛选。"
                )
            # 构造进化策略条目（与 quant-agent evo_registry 格式对齐）
            import time as _t  # noqa: PLC0415
            item = {
                "name": f"evo_{entry.get('type','gene')}_{str(gene.get('name',''))[:8]}",
                "title": f"EvoTrader·{entry.get('type','基因')} v{int(self.generation or 1)}",
                "entry_type": str(entry.get("type") or ""),
                "params": dict(entry.get("params") or {}),
                "exit": {
                    "sl_pct": float(exit_cfg.get("sl_pct", 0.012)),
                    "tp_pct": float(exit_cfg.get("tp_pct", 0.04)),
                    "trail_pct": float(exit_cfg.get("trail_pct", 0.0)),
                    "max_hold_bars": int(exit_cfg.get("max_hold_bars", 96)),
                },
                "sizing": {"risk_pct": float(sizing.get("risk_pct", 0.01))},
                "metrics": {
                    "win_rate": float(metrics.get("win_rate_pct", 0) or 0) / 100.0,
                    "sharpe": float(metrics.get("sharpe", 0) or 0),
                    "avg_return": float(metrics.get("avg_return_pct", 0) or 0),
                    "max_drawdown": float(metrics.get("max_dd_pct", 0) or 0),
                    "trades": int(metrics.get("trades", 0) or 0),
                    "fitness": float(top.get("fitness", 0) or 0),
                    "valid_fitness": float((valid or {}).get("fitness", 0) or 0),
                    "oos_payoff": oos.get("payoff"),
                    "oos_expectancy": oos.get("expectancy"),
                },
                "generation": int(self.generation or 1),
                "bars": int(entry.get("params", {}).get("slow", 65) or 65) + 5,
            }
            result = self._deploy_quant_agent(item)
            return {"ok": True, "strategy": result}

    def _oos_guard(self, gene: dict) -> dict:
        """Walk-Forward 样本外盲测：前 75% 训练 + 后 25% OOS。

        候选必须在 OOS 同时满足「平均盈亏比 >= 1.5」且「单笔期望 > 0」才准入。
        返回 {"passed": bool, "reason": str, "payoff": float, "expectancy": float,
              "trades": int}。
        """
        try:
            self.ensure_data()
            oos_min_payoff = float(getattr(self.cfg.evolution, "oos_min_payoff", 1.5))
            bt_cfg = self._bt_cfg()
            # 汇总所有训练段（多标的取并集切分）
            all_bars: list[dict] = []
            for seg in self._segments_train:
                all_bars.extend(seg)
            if len(all_bars) < 90:
                return {"passed": False, "reason": "样本过短，无法盲测",
                        "payoff": None, "expectancy": None, "trades": 0}
            train, oos = M.split_train_valid(all_bars, frac=0.75)
            r_train = BT.summarize([BT.run_segment(gene, train, bt_cfg)]) if train else {}
            r_oos = BT.summarize([BT.run_segment(gene, oos, bt_cfg)]) if oos else {}
            avg_win = float(r_oos.get("avg_win") or 0)
            avg_loss = float(r_oos.get("avg_loss") or 0)
            wr = float(r_oos.get("win_rate_pct") or 0) / 100.0
            trades = int(r_oos.get("trades") or 0)
            payoff = abs(avg_win / avg_loss) if avg_loss < 0 else (
                float("inf") if avg_win > 0 else 0.0)
            expectancy = wr * avg_win + (1 - wr) * avg_loss
            if trades < int(getattr(self.cfg.evolution, "min_trades", 6) or 6):
                return {"passed": False,
                        "reason": f"OOS 交易 {trades} 笔不足（<{getattr(self.cfg.evolution,'min_trades',6)}）",
                        "payoff": round(payoff, 3), "expectancy": round(expectancy, 3),
                        "trades": trades}
            if payoff < oos_min_payoff:
                return {"passed": False,
                        "reason": f"OOS 盈亏比 {payoff:.2f} < {oos_min_payoff:.2f}",
                        "payoff": round(payoff, 3), "expectancy": round(expectancy, 3),
                        "trades": trades}
            if expectancy <= 0:
                return {"passed": False,
                        "reason": f"OOS 单笔期望 {expectancy:.3f} <= 0",
                        "payoff": round(payoff, 3), "expectancy": round(expectancy, 3),
                        "trades": trades}
            return {"passed": True, "reason": f"OOS 盲测通过（盈亏比 {payoff:.2f}，期望 {expectancy:.3f}，{trades} 笔）",
                    "payoff": round(payoff, 3), "expectancy": round(expectancy, 3),
                    "trades": trades}
        except Exception as exc:  # noqa: BLE001 - OOS 失败应拦截而非放行
            log.warning("OOS 盲测异常，按不通过处理：%s", exc)
            return {"passed": False, "reason": f"OOS 盲测异常：{exc}",
                    "payoff": None, "expectancy": None, "trades": 0}

    def _deploy_quant_agent(self, item: dict) -> dict:
        """调用 quant-agent 的推送接口写 sim 库。失败回退直接写文件。"""
        # 优先走 HTTP（若控制台可达）；否则直接写 sim 库文件（同机直写）
        try:
            from . import profile_sync  # noqa: PLC0415
            main_cfg = profile_sync.console_config_path(self._main_config)
            if main_cfg:
                import sys  # noqa: PLC0415
                from pathlib import Path as _P  # noqa: PLC0415
                qa = _P("/opt/quant-agent")
                if str(qa) not in sys.path:
                    sys.path.insert(0, str(qa))
                from tradeagent import evo_registry  # noqa: PLC0415
                return evo_registry.upsert_strategy(item, env="sim")
        except Exception as exc:  # noqa: BLE001
            log.warning("部署进化策略到 sim 库失败（回退直写）：%s", exc)
            raise

    def population_view(self, limit: int = 30) -> dict:
        with self._lock:
            items = []
            scored_map = {id(x["gene"]): x for x in self.scored}
            for gene in self.population[:limit]:
                hit = scored_map.get(id(gene))
                items.append({
                    "gene": gene,
                    "fitness": hit["fitness"] if hit else None,
                    "metrics": hit["metrics"] if hit else None,
                    "valid": hit.get("valid") if hit else None,
                    # 离线中文原理：LLM 未生成时用纯本地规则翻译器（零依赖）
                    "explain_offline": EXPL.explain_gene_offline(gene),
                })
            return {"ok": True, "population": items}

    def results_view(self, limit: int = 30, detail: bool = False,
                     generation: int | None = None) -> dict:
        """默认精简列表（首屏几十 KB）；detail=True 返回完整记录。

        detail=True 且带 generation 时只返回该代完整 record（单条详情），
        其余情况返回完整 record 列表（保持旧行为，供详情/导出调用）。
        """
        if detail and generation is not None:
            hit = store.find_result(self.workdir, int(generation))
            if hit is None:
                return {"ok": False, "error": f"generation {generation} 未找到"}
            return {"ok": True, "detail": True, "result": hit}
        results = store.load_results(self.workdir, limit=limit)
        if detail:
            return {"ok": True, "detail": True, "results": results}
        return {"ok": True, "detail": False,
                "results": [store.slim_result(r) for r in results]}
