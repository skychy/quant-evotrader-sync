# -*- coding: utf-8 -*-
"""HTTP 层：Web 交易台（静态页 + JSON API）+ QQ 机器人接口。

同一个进程同时服务三件事：
  1. 浏览器访问的 Web 控制台（/）
  2. NoneBot2 的告警轮询与指令下发（/api/*）
  3. 健康检查（/health）

方向是单向的：外部只能来查/发指令，Agent 从不外呼，QQ 端挂了不影响交易。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import random
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import allocator, backtest, keystore, scoring
from .config import Config, SlotCfg, StrategyCfg, sym_key
from .engine import Engine

log = logging.getLogger(__name__)

WEBUI_DIR = Path(__file__).resolve().parent / "webui"
# 免二次确认的危险指令：急停平仓场景，暴跌时多一步输入验证码会来不及。
# 这些指令仍属危险操作，但点击即执行（前端也不弹窗）。
SKIP_CONFIRM_CMDS = set()
DANGEROUS_CMDS = {
    "close_all",
    "close_slot",
    "disable_strategy",
    "enable_strategy",
    "disable_slot",
    "disable_and_close_slot",
    "enable_slot",
    "reset_breaker",
    "update_strategy",
    "switch_strategy",
    "update_slot",
    "open_manual",
    "set_risk_budget",
    "withdraw_principal",
    # QQ v2 新增：策略人工晋升实盘（写入 live 待命库，受 11 项硬红线与总开关保护）
    "promote_to_live",
}
CMD_TTL = 60


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _read_secret(engine: Engine, env_name: str) -> str:
    """按 keystore 的优先级读取明文：进程环境变量优先，其次 .env 文件。

    只在 reveal 请求里调用；绝不写日志、绝不拼进异常消息。
    """
    name = str(env_name or "").strip()
    if not name:
        return ""
    live = os.environ.get(name) or ""
    if live:
        return str(live)
    try:
        return str(keystore.read_env(engine._env_path()).get(name) or "")
    except Exception:  # noqa: BLE001 - 读不到时按未配置处理
        return ""


def _reveal_secret(engine: Engine, cfg: Config, kind: str,
                   field: str, venue: str | None) -> tuple[int, dict]:
    """按需返回单个密钥明文。

    TC-10（noauth，用户 2026-12-13 09:14 决定）：点眼睛即可显示对应单字段明文，
    不要求任何 token；仅限 sim 8788，live 8787 永不部署。
    普通 GET 接口仍只给打码值，永不返回明文。本函数只在显式请求时调用。
    """
    kind = str(kind or "").strip().lower()
    field = str(field or "").strip().lower()
    if kind == "exchange":
        if field not in ("api_key", "api_secret", "passphrase"):
            return 400, {"ok": False, "error": "unsupported field"}
        try:
            spec = engine._credential_spec(venue)
        except Exception:  # noqa: BLE001
            return 400, {"ok": False, "error": "unknown venue"}
        env_name = (spec.get("mapping") or {}).get(field)
        if not env_name:
            return 400, {"ok": False, "error": "unsupported field"}
        value = _read_secret(engine, env_name)
        if not value:
            return 404, {"ok": False, "error": "secret not set"}
        return 200, {
            "ok": True, "kind": kind, "field": field,
            "venue": spec.get("id") or venue, "value": value,
        }
    if kind == "ai":
        if field not in ("api_key", "key"):
            return 400, {"ok": False, "error": "unsupported field"}
        ai_cfg = getattr(cfg, "ai", None)
        value = _read_secret(engine, getattr(ai_cfg, "api_key_env", "AI_API_KEY"))
        if not value:
            value = str(getattr(ai_cfg, "api_key", "") or "")
        if not value:
            return 404, {"ok": False, "error": "secret not set"}
        return 200, {"ok": True, "kind": kind, "field": "api_key", "value": value}
    if kind == "qq":
        if field not in ("app_secret", "secret"):
            return 400, {"ok": False, "error": "unsupported field"}
        qq_cfg = getattr(cfg, "qq", None)
        value = _read_secret(engine, getattr(qq_cfg, "app_secret_env", "QQ_APP_SECRET"))
        if not value:
            value = str(getattr(qq_cfg, "app_secret", "") or "")
        if not value:
            return 404, {"ok": False, "error": "secret not set"}
        return 200, {"ok": True, "kind": kind, "field": "app_secret", "value": value}
    return 400, {"ok": False, "error": "unsupported kind"}


def _slot_cfgs(engine: Engine) -> list[SlotCfg]:
    """把运行时槽位拷成配置对象。

    必须复制 strategy.params —— build_strategy() 会把默认值回填到 params 里，
    直接传运行时对象等于在回测线程里改实盘槽位配置。
    """
    out: list[SlotCfg] = []
    for s in engine.slots:
        cfg = s.cfg
        out.append(
            SlotCfg(
                id=s.id,
                symbol=s.symbol,
                asset_class=s.asset_class,
                enabled=s.enabled,
                risk_pct=float(s.risk_pct),
                strategy=StrategyCfg(
                    name=cfg.name,
                    timeframe=cfg.timeframe,
                    stop_pct=float(cfg.stop_pct),
                    params=dict(cfg.params or {}),
                ),
            )
        )
    return out


# 后台 AI 复核执行器：daemon 线程池，卡死也不拖慢网页/交易
_AI_REVIEW_THREADS: list[threading.Thread] = []
_AI_REVIEW_MAX = 3
_AI_REVIEW_LOCK = threading.Lock()


def _submit_ai_review_async(engine: Engine, scores: list, regimes: dict,
                            result: dict) -> None:
    """把 AI 复核放入后台守护线程执行（Zero-LLM-on-Read）。

    打分接口立即返回规则结果（ai_review 置 pending 占位）；外部 LLM
    卡死/401 时该 daemon 线程自行结束，绝不阻塞打分响应与网页。
    完成后通过 engine.set_ai_review_async 回写快照，供 GET /api/scoring 轮询。
    """
    def _run() -> None:
        try:
            review = engine.review_scores_ai(scores, regimes)
            engine.set_ai_review_async(review)
        except Exception:  # noqa: BLE001 - AI 复核失败只记日志，不影响任何链路
            log.exception("后台 AI 复核失败（已降级为纯规则）")

    with _AI_REVIEW_LOCK:
        _AI_REVIEW_THREADS[:] = [t for t in _AI_REVIEW_THREADS if t.is_alive()]
        if len(_AI_REVIEW_THREADS) >= _AI_REVIEW_MAX:
            log.warning("后台 AI 复核并发已达上限，跳过本次")
            return
        t = threading.Thread(target=_run, name="ai-review-bg", daemon=True)
        _AI_REVIEW_THREADS.append(t)
        t.start()


def _run_scoring(engine: Engine, cfg: Config, body: dict) -> dict:
    """策略打分主流程：取数 → 逐组合打分 → 生成推荐。

    取数只按 (symbol, timeframe) 拉一次，18 个策略共用同一份 K 线 ——
    否则 18 次请求会撞交易所限流（实测 10 次/秒就开始 429）。
    """
    broker = engine.broker

    # ---- 参数 ----------------------------------------------------------
    syms_raw = body.get("symbols")
    if isinstance(syms_raw, str):
        symbols = [s.strip() for s in syms_raw.split(",") if s.strip()]
    elif isinstance(syms_raw, list) and syms_raw:
        symbols = [str(s).strip() for s in syms_raw if str(s).strip()]
    else:
        # 默认用当前槽位的标的（去重），这是用户真正在关心的那几个
        symbols = []
        for s in engine.slots:
            if s.symbol not in symbols:
                symbols.append(s.symbol)
        if not symbols:
            symbols = ["BTC/USDT:USDT"]

    names_raw = body.get("strategies")
    if isinstance(names_raw, str):
        names = [s.strip() for s in names_raw.split(",") if s.strip()]
    elif isinstance(names_raw, list) and names_raw:
        names = [str(s).strip() for s in names_raw if str(s).strip()]
    else:
        names = None          # None = 全部 18 个

    try:
        windows = int(body.get("windows") or 3)
        # 默认样本量：file 源没有交易所限制，默认就吃满可用样本（用长历史打分
        # 才有意义）；broker 源只能是 1000。
        _src_hint = str(body.get("source") or "broker")
        _dflt_bars = backtest.MAX_BARS if _src_hint == "file" else backtest.LIVE_MAX_BARS
        bars = int(body.get("bars") or _dflt_bars)
        initial = float(body.get("initial_equity") or 100.0)
        leverage = int(body.get("leverage") or 5)
        max_slots = int(body.get("max_slots") or 3)
        total_risk = float(body.get("total_risk") or cfg.portfolio.max_total_risk)
    except (TypeError, ValueError):
        raise ValueError("windows / bars / initial_equity / leverage / max_slots / total_risk 必须是数字")
    if not 1 <= windows <= 6:
        raise ValueError("windows 必须在 1 ~ 6 之间")

    # source=file 很重要：WEEX 单次最多 1000 根（1h 只有 41 天、15m 只有 10 天），
    # 而打分是靠「跨窗口 R 的稳定性」给分 —— 样本窗口太短会让 std 变成纯噪音，
    # 分数排序等于随机。想得到有意义的排序，必须能用 tools/fetch_history.py
    # 下下来的长历史。所以这里和回测一样支持 file。
    source = str(body.get("source") or "broker")
    if source not in ("broker", "synthetic", "file"):
        raise ValueError("source 只能是 broker / synthetic / file")

    # 上限按数据源区分，不是一刀切。
    # broker 源受交易所 klines limit=1000 的硬限制，超了必定 400；
    # file 源读本地 CSV，几十万根都在内存里，凭什么也卡 1000？
    # 一刀切会让「用长历史打分」这个最有价值的场景直接不可用。
    if not 200 <= bars <= backtest.MAX_BARS:
        raise ValueError(f"bars 必须在 200 ~ {backtest.MAX_BARS} 之间")
    if source == "broker" and bars > backtest.LIVE_MAX_BARS:
        raise ValueError(
            f"交易所数据源单次最多 {backtest.LIVE_MAX_BARS} 根 K 线（交易所上限），"
            f"想要更长样本请先 python tools/fetch_history.py 下到本地，再用 source=file")
        raise ValueError("source 只能是 broker / synthetic / file")

    # ---- 取数：按 (sym_key, tf) 缓存 -----------------------------------
    # 两种对齐方式，默认 slot：
    #
    #   slot（默认）—— 对**每个槽位的标的+周期**，把 18 个策略全打一遍分。
    #     回答的是「我现在这个槽位上，换成哪个策略最合适」。
    #     这是用户真正的问题：卡片显示的就是"这个策略放到我这个槽位会得多少分"，
    #     分数和卡片天然对得上。
    #
    #   strategy（兼容旧行为）—— 每个策略用自己建议的周期。
    #     回答的是「18 个策略在各自最擅长的周期上谁最强」。
    #     缺点是分数往往贴不到卡片上（实测 ema_cross 建议 1h 而槽位跑 15m），
    #     用户看到的是"未打分"，等于白算一次。
    #
    # 传了 symbols 或 timeframes 就自动走 strategy 模式 —— 显式指定标的/周期
    # 说明用户想按自己的组合试算，不该被槽位对齐覆盖掉。
    align = str(body.get("align") or "").strip().lower()
    if align not in ("slot", "strategy"):
        align = "strategy" if (body.get("symbols") or body.get("timeframes")) else "slot"

    if align == "slot" and engine.slots:
        # 槽位模式下标的由槽位决定，请求里的 symbols 不再生效
        symbols = []
        for s in engine.slots:
            if s.symbol not in symbols:
                symbols.append(s.symbol)

    # 每个策略用哪个周期。两种模式的语义不同，不能混：
    #   strategy 模式 —— 「各策略在各自最擅长的周期上谁最强」，
    #     所以只用 request → suggest_tf，**不查槽位周期**。
    #     混进槽位周期会把 ema_cross 从建议的 1h 拉回槽位的 15m，
    #     那就不再是"各显神通"的比较了。
    #   slot 模式 —— 周期由槽位决定，tfs 只是占位，实际在按槽位分组时填。
    tfs: dict[str, str] = {}
    names_all = names or [s.name for s in scoring.all_specs()]
    want_tfs = body.get("timeframes") or {}
    for n in names_all:
        spec = scoring.spec_of(n)
        if align == "strategy":
            tfs[n] = str(want_tfs.get(n) or scoring.suggest_tf(spec.bars))
        else:
            tfs[n] = ""

    rows_by: dict[tuple[str, str], list[list[float]]] = {}
    notes: list[str] = []
    files_map = body.get("files") or {}
    single_file = str(body.get("file") or "")

    # 要取哪些 (标的, 周期)。两种对齐模式的组合集合不同：
    #   槽位模式 → 每个槽位自己的那一个组合（不做笛卡尔积，
    #              否则 3 个槽位 × 3 个周期 = 9 次请求，其中 6 次是白拿）
    #   策略模式 → symbols × 用到的周期（可能多个策略共用同一个周期）
    if align == "slot" and engine.slots:
        combos: list[tuple[str, str]] = []
        for sl in engine.slots:
            pair = (sl.symbol, str(sl.cfg.timeframe or ""))
            if pair[1] and pair not in combos:
                combos.append(pair)
    else:
        combos = [(sym, tf) for sym in symbols for tf in sorted(set(tfs.values())) if tf]

    for sym, tf in combos:
        key = (sym_key(sym), tf)
        if key in rows_by:
            continue
        try:
            if source == "synthetic":
                raw = backtest.synthetic_bars(
                    symbol=key[0], timeframe=tf, count=bars,
                    regime=str(body.get("regime") or "cycle"),
                )
            elif source == "file":
                name = str(files_map.get(f"{key[0]}:{tf}")
                           or files_map.get(key[0]) or single_file or "")
                if not name:
                    name = f"{key[0]}_{tf}.csv"
                p = Path(name)
                if not p.is_absolute():
                    p = Path(str(body.get("data_dir") or backtest.DATA_DIR)) / name
                raw = backtest.load_bars_file(p)
                # 文件里可能有几十万根（三年 5m），但打分只需要最近 bars 根：
                # 多窗口滚动窗口是从尾部往前切的，砍头保留尾正好对上。
                if len(raw) > bars:
                    raw = raw[-bars:]
            else:
                raw = backtest.normalize_bars(broker.ohlcv(sym, tf, bars))
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{sym} {tf} 取数失败：{exc}")
            continue
        if raw:
            rows_by[key] = raw
        else:
            notes.append(f"{sym} {tf} 没有返回 K 线")
        time.sleep(0.1)      # 轻微限速，别把接口打爆

    if not rows_by:
        raise ValueError("一根 K 线都没取到：" + ("；".join(notes) or "检查 symbols / bars"))

    # ---- 打分 ----------------------------------------------------------
    if align == "slot" and engine.slots:
        # 槽位模式：以每个槽位的 (symbol, tf) 为一组，18 个策略共用同一份 K 线。
        # 这样算出来的 (策略, 标的, 周期) 和策略库卡片的上下文完全一致 ——
        # 卡片上那个分数就是"把这个策略放到我这个槽位会得多少分"。
        scores: list[scoring.StrategyScore] = []
        seen_slot: set[tuple[str, str, str]] = set()
        for sl in engine.slots:
            key = (sym_key(sl.symbol), str(sl.cfg.timeframe or ""))
            rows = rows_by.get(key)
            tf = key[1]
            if not rows:
                continue
            for name in names_all:
                dedup = (sym_key(sl.symbol), tf, name)
                if dedup in seen_slot:
                    continue
                seen_slot.add(dedup)
                spec = scoring.spec_of(name)
                scfg = StrategyCfg(
                    name=name, timeframe=tf,
                    stop_pct=float(spec.stop_hint or 0.015), params={},
                )
                try:
                    scores.append(scoring.score_one(
                        scfg, sl.symbol, rows, cfg.risk,
                        windows=windows, initial=initial, risk_pct=0.01,
                        leverage=leverage,
                        fee_bps=float(body.get("fee_bps", 5.0)),
                        slip_bps=float(body.get("slippage_bps", 1.0)),
                    ))
                except Exception as exc:  # noqa: BLE001 - 单组合失败不该中断整轮
                    notes.append(f"{sl.symbol} {tf} {name} 打分失败：{exc}")
        scores.sort(key=lambda r: (r.error == "", r.score), reverse=True)
    else:
        scores = scoring.rank(
            names, symbols, tfs, rows_by, cfg.risk,
            windows=windows, initial=initial, risk_pct=0.01, leverage=leverage,
            fee_bps=float(body.get("fee_bps", 5.0)),
            slip_bps=float(body.get("slippage_bps", 1.0)),
        )
    rec = scoring.recommend(scores, max_slots=max_slots, total_risk=total_risk)

    # ---- 序列化 --------------------------------------------------------
    def ser(s: scoring.StrategyScore) -> dict:
        return {
            "strategy": s.strategy, "title": s.title, "category": s.category,
            "symbol": s.symbol, "timeframe": s.timeframe,
            "score": s.score, "grade": s.grade,
            "trades": s.total_trades, "r_mean": round(s.r_mean, 4),
            "r_std": round(s.r_std, 4), "worst_dd_pct": round(s.worst_dd, 4),
            "fit": round(s.fit_ratio, 4), "parts": s.parts,
            "reasons": s.reasons, "error": s.error,
            "windows": [
                {"idx": w.idx, "bars": w.bars, "trades": w.trades,
                 "ret_pct": round(w.ret_pct, 4), "r_avg": round(w.r_avg, 4),
                 "max_dd_pct": round(w.max_dd_pct, 4),
                 "win_rate": round(w.win_rate, 4),
                 "profit_factor": round(w.profit_factor, 3),
                 "sharpe": round(w.sharpe, 3)}
                for w in s.windows
            ],
        }

    regimes = {}
    for (k, tf), rows in rows_by.items():
        if tf not in regimes:
            regimes[tf] = scoring.detect_regime(rows)

    payload = {
        "ok": True,
        "generated_at": int(time.time()),
        "source": source,
        "symbols": symbols,
        "bars": bars,
        "windows": windows,
        "scored": len(scores),
        "timeframes": tfs,
        "regimes": regimes,
        "scores": [ser(s) for s in scores],
        "recommendation": rec,
        "notes": notes,
    }

    # AI 复核是**旁路**：拿规则打分的结果去问模型，只出意见，不改分数。
    # 失败/未启用一律降级，绝不让它把整次打分带崩 —— 这是硬要求。
    # body.ai 显式 false 可以临时跳过（调试规则打分时不必等模型）。
    # Zero-LLM-on-Read：AI 复核放入后台守护线程，即使外部 LLM 卡死/401，
    # 也绝不阻塞打分接口返回（网页秒开）。
    want_ai = body.get("ai")
    if want_ai is not False:
        payload["ai_review"] = {
            "ok": False, "degraded": True, "review": None,
            "pending": True,
            "error": "AI 复核后台进行中（已返回规则打分，不阻塞）",
        }
        try:
            _submit_ai_review_async(engine, payload["scores"], regimes, payload)
        except Exception:  # noqa: BLE001 - 后台提交失败只记日志
            log.exception("AI 复核后台提交失败（已降级）")

    return payload

def make_handler(engine: Engine, cfg: Config):
    token = cfg.api.token
    pending: dict[str, dict] = {}   # 危险指令二次确认：{code: {"cmd":..., "payload":..., "expire":...}}
    bt_cache: dict[str, Any] = {"result": None, "ts": 0.0}
    score_cache: dict[str, Any] = {"result": None, "ts": 0.0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "trade-agent/1.1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            log.debug("http " + fmt, *args)

        # -- 基础工具 -----------------------------------------------------
        def _send(self, code: int, payload: dict) -> None:
            body = _json_bytes(payload)
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                # 客户端提前断开：静默收尾，不记错误、不向上抛（R2）。
                # 写回失败不等于业务失败，禁止让上层据此误标计算错误。
                pass

        def _send_png(self, data: bytes) -> None:
            """直接回写 PNG（QQ 净值图指令用）。"""
            try:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_file(self, path: Path) -> None:
            if not path.is_file():
                self._send(404, {"error": "not found"})
                return
            body = path.read_bytes()
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix in (".html", ".css", ".js"):
                ctype += "; charset=utf-8"
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                # 同上：静态文件写回遇客户端断开时静默返回。
                pass

        def _auth_ok(self) -> bool:
            # 2026-12-12: 用户要求撤掉访问令牌，sim 内网直接访问。
            return True

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode() or "{}")
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        # -- GET ----------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            qs = parse_qs(url.query)

            if path == "/health":
                self._send(200, {"ok": True, "ts": int(time.time())})
                return

            if path in ("/", "/index.html"):
                self._send_file(WEBUI_DIR / "index.html")
                return
            if path in ("/profile", "/profile.html"):
                self._send_file(WEBUI_DIR / "profile.html")
                return
            if path in ("/alphamaster", "/alphamaster.html"):
                # AlphaMaster 已禁用：302 跳转回首页
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            for _p, _f in (("/positions","positions.html"),("/trades","trades.html"),
                           ("/pnl","pnl.html"),("/risk","risk.html")):
                if path == _p:
                    self._send_file(WEBUI_DIR / _f)
                    return
            if path in ("/app.js", "/profile.js", "/style.css", "/profile.css"):
                self._send_file(WEBUI_DIR / path.lstrip("/"))
                return
            if path == "/evolve":
                # 进化交易控制台已迁移到独立服务 EvoTrader v2（8777）。
                # 302 跳到 evolve_base_url（默认局域网可达，不能写 127.0.0.1）。
                _evo_base = getattr(cfg, "api", None)
                _evo_url = (getattr(_evo_base, "evolve_base_url", None)
                            or "http://192.168.1.101:8777")
                self.send_response(302)
                self.send_header("Location", _evo_url)
                self.end_headers()
                return
            # vendor/：第三方前端库（lightweight-charts 等），本地部署不依赖 CDN。
            # 只放行 vendor/ 一层目录下的文件，防路径穿越。
            if path.startswith("/vendor/"):
                _name = path[len("/vendor/"):].lstrip("/")
                if "/" in _name or ".." in _name or not _name:
                    self._send(404, {"error": "not found"})
                    return
                self._send_file(WEBUI_DIR / "vendor" / _name)
                return

            if path.startswith("/api/"):
                if path == "/api/secrets/reveal":
                    # 显式请求单个密钥明文；noauth（仅 sim 8788），不做 token/回环校验。
                    # live 8787 永不部署此路由。
                    kind = (qs.get("kind") or [""])[0]
                    field = (qs.get("field") or [""])[0]
                    venue = (qs.get("venue") or [None])[0]
                    try:
                        code, payload = _reveal_secret(engine, cfg, kind, field, venue)
                    except Exception:  # noqa: BLE001
                        log.exception("读取密钥明文失败")
                        self._send(500, {"ok": False, "error": "读取密钥失败"})
                        return
                    self._send(code, payload)
                    return
                if not self._auth_ok():
                    self._send(401, {"error": "token invalid"})
                    return
                if path.startswith("/api/evolve/"):
                    # 进化控制台已迁移到 8777；此路由 410 Gone 并告知新地址。
                    _evo_base = getattr(cfg, "api", None)
                    _evo_url = (getattr(_evo_base, "evolve_base_url", None)
                                or "http://192.168.1.101:8777")
                    self._send(410, {"ok": False,
                                     "error": "moved_to_evotrader",
                                     "url": _evo_url})
                    return
                if path == "/api/state":
                    # 带 3s 短缓存：页面 3 秒轮询不重复打交易所，秒开
                    self._send(200, engine.snapshot_cached(ttl=3.0))
                    return
                if path == "/api/pnl":
                    # 轻量盈亏接口，页面 3 秒刷一次。别合并进 /api/profile：
                    # 那个要打 4~6 个接口，3 秒一次等于自己给自己限流。
                    # 计算与写回分离：写回断开由 _send 静默，不能误标为计算失败。
                    try:
                        doc = engine.pnl_live()
                    except Exception as exc:  # noqa: BLE001
                        log.exception("盈亏计算失败")
                        self._send(500, {"ok": False, "error": f"计算失败：{exc}"})
                        return
                    self._send(200, doc)
                    return
                if path == "/api/profile":
                    try:
                        doc = engine.profile()
                    except Exception as exc:  # noqa: BLE001
                        log.exception("个人中心数据组装失败")
                        self._send(500, {"ok": False, "error": f"组装失败：{exc}"})
                        return
                    self._send(200, doc)
                    return
                if path == "/api/slots":
                    self._send(200, engine.list_slots())
                    return
                if path == "/api/strategy":
                    self._send(200, engine.strategy_cfg_dict(qs.get("slot", [""])[0]))
                    return
                if path == "/api/strategies":
                    self._send(200, engine.list_strategies(qs.get("slot", [""])[0]))
                    return
                if path == "/api/chart/equity":
                    # 最近 N 天权益曲线 PNG（QQ /chart 指令用）
                    from . import charts  # noqa: PLC0415
                    days = int((qs.get("days") or ["7"])[0] or 7)
                    hist = engine.snapshot().get("equity_history") or []
                    png = charts.equity_chart_png(hist, days=days,
                                                  title=f"权益曲线（{days}日）")
                    if not png:
                        self._send(404, {"error": "权益数据不足，无法生成图表"})
                        return
                    self._send_png(png)
                    return
                if path == "/api/logs":
                    # 最近 N 行 WARNING/ERROR 运行日志（QQ /logs 指令用）
                    limit = max(1, min(200, int((qs.get("limit") or ["15"])[0] or 15)))
                    self._send(200, {"lines": engine.recent_logs(limit)})
                    return
                if path == "/api/alerts":
                    since = int((qs.get("since") or ["0"])[0] or 0)
                    self._send(200, {"alerts": engine.alerts_since(since)})
                    return
                if path == "/api/evo/strategies":
                    # QQ 晋升预览 / 暗色看板：读取指定环境策略库（默认 sim）。
                    # 仅返回库条目，绝不触发任何写操作（硬隔离只读）。
                    try:
                        from . import evo_registry  # noqa: PLC0415
                        env = str((qs.get("env") or ["sim"])[0])
                        items = evo_registry.load_evo_strategies(env)
                        self._send(200, {"ok": True, "env": env, "strategies": items})
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, {"ok": False, "error": str(exc)})
                    return
                if path == "/api/trades":
                    # 交易流水：每笔赚了多少亏了多少。
                    # stats 给汇总（一共赚/亏、胜率、最大单笔），trades 给明细。
                    limit = int((qs.get("limit") or ["50"])[0] or 50)
                    try:
                        self._send(200, engine.trade_log(limit))
                    except Exception as exc:  # noqa: BLE001
                        log.exception("交易流水读取失败")
                        self._send(500, {"ok": False, "error": f"读取失败：{exc}"})
                    return
                if path == "/api/trades/raw":
                    # 原始 jsonl 尾部：字段不加工，用于「我就要看日志本身」
                    limit = int((qs.get("limit") or ["100"])[0] or 100)
                    self._send(200, engine.trade_raw(limit))
                    return
                if path == "/api/account/credentials":
                    # 交易所接入弹窗的数据源：只给打码值，永不返回明文
                    try:
                        self._send(200, engine.exchange_credentials(qs.get("venue", [None])[0]))
                    except Exception as exc:  # noqa: BLE001
                        log.exception("读取交易所凭据状态失败")
                        self._send(500, {"ok": False, "error": f"读取失败：{exc}"})
                    return
                if path == "/api/ai/config":
                    # AI 复核配置：开关 / 服务商 / 端点 / 模型 / 密钥状态（打码）
                    try:
                        self._send(200, engine.ai_config())
                    except Exception as exc:  # noqa: BLE001
                        log.exception("读取 AI 配置失败")
                        self._send(500, {"ok": False, "error": f"读取失败：{exc}"})
                    return
                if path == "/api/qq/config":
                    try:
                        self._send(200, engine.qq_config())
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, {"ok": False, "error": f"读取失败：{exc}"})
                    return
                if path == "/api/news":
                    source = str((qs.get("source") or ["all"])[0])
                    try:
                        limit = int((qs.get("limit") or ["20"])[0])
                    except (TypeError, ValueError):
                        limit = 20
                    self._send(200, engine.fetch_news(source, limit))
                    return
                if path == "/api/risk/budget":
                    self._send(200, engine.risk_budget())
                    return
                if path == "/api/risk/rules":
                    self._send(200, engine.get_risk_rules())
                    return
                if path == "/api/profit-lock":
                    self._send(200, engine.profit_lock())
                    return
                if path == "/api/ladder":
                    # 棘轮阶梯 + 自适应校准的实时状态：
                    # 作战上限 / 有效杠杆 / 单笔名义额上限 / 下一轮触发点。
                    self._send(200, engine.ladder_status())
                    return
                if path == "/api/scoring":
                    # 最近一次打分快照。策略库卡片靠它显示分数，
                    # 页面一打开就能看到上次的结果，不用重跑 30 秒。
                    snap = engine._score_snapshot()
                    if not snap:
                        self._send(200, {"ok": False, "error": "还没有跑过打分", "stale": True})
                        return
                    self._send(200, {
                        "ok": True, "cached": True,
                        "age_sec": int(time.time() - (snap.get("at") or 0)),
                        **snap,
                    })
                    return
                if path == "/api/equity":
                    # 改读分桶历史（env_equity[env]）：旧顶层 equity_history
                    # 已被 _env_equity_hist 迁移清空，读它会恒为空数组。
                    self._send(200, {"history": engine._env_equity_hist()[-720:]})
                    return
                if path == "/api/equity/smooth":
                    out = engine.smooth_equity_history()
                    self._send(200, out)
                    return
                if path == "/api/backtest":
                    with lock:
                        payload = bt_cache.get("result")
                        ts = float(bt_cache.get("ts") or 0)
                    if not payload:
                        self._send(200, {"ok": False, "error": "还没有跑过回测", "stale": True})
                        return
                    self._send(200, {**payload, "cached": True, "age_sec": int(time.time() - ts)})
                    return
                if path == "/api/backtest/data":
                    self._send(
                        200,
                        {
                            "dir": str(backtest.DATA_DIR),
                            "files": backtest.list_data_files(),
                            "regimes": list(backtest.REGIMES),
                            "max_bars": backtest.MAX_BARS,
                        },
                    )
                    return
                if path == "/api/portfolio/alloc":
                    with lock:
                        payload = bt_cache.get("result")
                        ts = float(bt_cache.get("ts") or 0)
                    if not payload:
                        self._send(200, {"ok": False, "error": "还没有跑过回测", "stale": True})
                        return
                    alloc = payload.get("allocation") or {}
                    if not alloc.get("ok"):
                        self._send(
                            200,
                            {
                                "ok": False,
                                "error": alloc.get("error") or "这次回测没有生成风险预算",
                            },
                        )
                        return
                    self._send(200, {**alloc, "cached": True, "age_sec": int(time.time() - ts)})
                    return
                self._send(404, {"error": "not found"})
                return

            self._send(404, {"error": "not found"})

        # -- POST ---------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            if not self._auth_ok():
                self._send(401, {"error": "token invalid"})
                return
            body = self._body()
            if path.startswith("/api/evolve/"):
                # 进化控制台已迁移到 8777；POST 同样 410 Gone。
                _evo_base = getattr(cfg, "api", None)
                _evo_url = (getattr(_evo_base, "evolve_base_url", None)
                            or "http://192.168.1.101:8777")
                self._send(410, {"ok": False,
                                 "error": "moved_to_evotrader",
                                 "url": _evo_url})
                return

            if path == "/api/account/env":
                # 实盘 / 模拟盘切换。只换域名，不换 key、不动仓位。
                try:
                    result = engine.switch_env(str(body.get("env") or ""))
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("切换账户环境失败")
                    self._send(500, {"ok": False, "error": f"切换失败：{exc}"})
                    return
                self._send(200, result)
                return

            if path == "/api/account/credentials":
                # 交易所接入弹窗保存：写 .env + 热重建 broker，不重启进程
                try:
                    result = engine.set_exchange_credentials(body)
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("保存交易所凭据失败")
                    self._send(500, {"ok": False, "error": f"保存失败：{exc}"})
                    return
                self._send(200, result)
                return

            if path == "/api/account/test":
                # 用当前（或刚填的）凭据打一次最小请求，验证到底连不连得上
                try:
                    self._send(200, engine.test_exchange_connection(body))
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": f"测试失败：{exc}"})
                return

            if path == "/api/ai/config":
                # AI 配置保存：开关 / 服务商 / 端点 / 模型 / 密钥（密钥只进 .env）
                try:
                    result = engine.set_ai_config(body)
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("保存 AI 配置失败")
                    self._send(500, {"ok": False, "error": f"保存失败：{exc}"})
                    return
                self._send(200, result)
                return

            if path == "/api/ai/test":
                # 连通性测试：允许带未保存的临时参数（先试后存）
                try:
                    self._send(200, engine.test_ai_connection(body))
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": f"测试失败：{exc}"})
                return

            if path == "/api/qq/config":
                try:
                    result = engine.set_qq_config(body)
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("保存 QQ 配置失败")
                    self._send(500, {"ok": False, "error": f"保存失败：{exc}"})
                    return
                self._send(200, result)
                return

            if path == "/api/qq/test":
                try:
                    self._send(200, engine.test_qq_connection(body))
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": f"测试失败：{exc}"})
                return

            if path == "/api/risk/budget":
                try:
                    self._send(200, engine.set_risk_budget(float(body.get("amount"))))
                except (TypeError, ValueError) as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": str(exc)})
                return
            if path == "/api/risk/rules":
                if not self._auth_ok():
                    self._send(401, {"error": "token invalid"})
                    return
                try:
                    self._send(200, engine.set_risk_rules(body))
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/profit-lock":
                try:
                    self._send(200, engine.set_profit_lock({
                        "enabled": bool(body.get("enabled")),
                        "principal": float(body.get("principal", 50)),
                        "target": float(body.get("target", 50)),
                        "to_account": str(body.get("to_account", "SPOT")),
                    }))
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send(500, {"ok": False, "error": str(exc)})
                return

            if path == "/api/runtime/dry-run":
                # 自动下单开关。跟账户切换分开，避免"看一眼实盘余额"顺手打开了真下单。
                try:
                    result = engine.set_dry_run(
                        bool(body.get("enabled")), str(body.get("confirm") or "")
                    )
                except ValueError as exc:
                    self._send(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("切换 dry_run 失败")
                    self._send(500, {"ok": False, "error": f"切换失败：{exc}"})
                    return
                self._send(200, result)
                return

            if path in ("/api/evo/push", "/api/evo/promote"):
                # 三段式晋升：evotrader 只推 sim 库；promote 人工确认才复制到 live。
                try:
                    from . import evo_registry  # noqa: PLC0415
                    if path == "/api/evo/push":
                        item = dict(body.get("strategy") or body)
                        item.setdefault("name", str(body.get("name") or ""))
                        env = str(body.get("env") or "sim")
                        # 强制只写 sim（防误推 live）
                        result = evo_registry.upsert_strategy(item, env="sim")
                        self._send(200, {"ok": True, "env": "sim", "strategy": result})
                        return
                    # promote：从 sim 复制到 live
                    name = str(body.get("name") or "")
                    if not name:
                        raise ValueError("必须指定要晋升的策略名")
                    result = evo_registry.promote_to_live(name)
                    if result is None:
                        self._send(404, {"ok": False, "error": f"策略 {name} 不在模拟盘库"})
                        return
                    self._send(200, {"ok": True, "env": "live", "strategy": result})
                    return
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("evo 推送/晋升失败")
                    self._send(500, {"ok": False, "error": str(exc)})
                    return

            if path in ("/api/slot", "/api/strategy"):
                slot_id = str(body.get("slot") or "")
                try:
                    if path == "/api/slot" and not slot_id:
                        raise ValueError("必须指定 slot")
                    result = engine.update_slot(slot_id, body) if slot_id else engine.update_strategy(body)
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                self._send(200, {"ok": True, "slot": result, "strategy": result})
                return

            if path == "/api/am/analyze":
                # AlphaMaster AI 分析已禁用（前端入口已删除）
                self._send(200, {"ok": False, "error": "AlphaMaster feature disabled"})
                return

            if path == "/api/backtest":
                try:
                    result = backtest.run_request(
                        slots=_slot_cfgs(engine),
                        risk_cfg=cfg.risk,
                        body=body,
                        broker=engine.broker,
                        default_timeframe=(engine.slots[0].cfg.timeframe if engine.slots else "15m") or "15m",
                        max_total_risk=cfg.portfolio.max_total_risk,
                    )
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001 — 回测失败不能让 API 线程崩
                    log.exception("回测失败")
                    self._send(500, {"error": f"回测失败：{exc}"})
                    return
                with lock:
                    bt_cache["result"] = result
                    bt_cache["ts"] = time.time()
                self._send(200, result)
                return

            if path == "/api/scoring":
                # 策略打分：用历史行情给每个「策略 × 标的 × 周期」组合打分，
                # 再给出"今天跑哪几个、各配多少风险"的建议。
                # 和 /api/backtest 分开是因为两者的目的不同：
                #   回测 = "我配的这 3 个槽位表现如何"（验证既有配置）
                #   打分 = "18 个策略里哪个该上"（发现新配置）
                try:
                    # _run_scoring 是**模块级**函数，不是 handler 方法。
                    # 写成 self._run_scoring 会 500（'Handler' object has no attribute），
                    # 而错误被下面的 except 吞成 500 文案，很容易误判成打分逻辑挂了。
                    out = _run_scoring(engine, cfg, body)
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001 - 打分失败不能崩 API 线程
                    log.exception("策略打分失败")
                    self._send(500, {"error": f"策略打分失败：{exc}"})
                    return
                with lock:
                    score_cache["result"] = out
                    score_cache["ts"] = time.time()
                # 存快照：策略库卡片要读它显示分数。写库失败不该让打分白跑，
                # 所以单独 try —— state.json 写不进去时分数照样返回。
                try:
                    engine.save_score_snapshot(out)
                except Exception as exc:  # noqa: BLE001
                    log.warning("保存打分快照失败（不影响本次结果）：%s", exc)
                self._send(200, out)
                return

            if path == "/api/scoring/apply":
                # 一键启用推荐：把打分推荐套到现有槽位。
                # body.picks 缺省时用上次打分快照的 recommendation.picks。
                try:
                    picks = body.get("picks")
                    if not picks:
                        snap = (engine.state.get("scoring") or {}).get("recommendation") or {}
                        picks = snap.get("picks") or []
                    if not picks:
                        self._send(400, {"error": "没有可用的推荐：先跑一次 /api/scoring"})
                        return
                    out = engine.apply_recommendation(picks, source="web")
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("一键启用推荐失败")
                    self._send(500, {"error": f"一键启用推荐失败：{exc}"})
                    return
                self._send(200, out)
                return

            if path == "/api/portfolio/alloc":
                # 只调总预算/上下限，不重跑回测：用缓存里自描述的 inputs 重算
                with lock:
                    payload = bt_cache.get("result")
                alloc = (payload or {}).get("allocation") or {}
                inp = alloc.get("inputs") if alloc.get("ok") else None
                if not inp:
                    self._send(400, {"error": "还没有跑过回测，先跑一次 /api/backtest"})
                    return

                def _opt(key: str, default: Any = None) -> Any:
                    v = body.get(key)
                    if v in (None, ""):
                        return default
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        raise ValueError(f"{key} 必须是数字") from None

                try:
                    tr = _opt("total_risk")
                    if tr is not None and not (0 < tr <= 0.2):
                        raise ValueError("total_risk 必须在 0 ~ 0.2 之间（0.2 即 20% 权益）")
                    mr = _opt("max_total_risk", cfg.portfolio.max_total_risk)
                    if mr is not None and not (0 < mr <= 0.2):
                        raise ValueError("max_total_risk 必须在 0 ~ 0.2 之间")
                    # 单槽上限必须沿用风控的 max_risk_per_trade：漏掉它，
                    # 重算就会给出 3%+ 的单槽预算，实盘直接被拒单
                    default_cap = min(cfg.risk.max_risk_per_trade, float(mr or cfg.portfolio.max_total_risk))
                    result = allocator.allocate(
                        labels=inp["labels"],
                        corr=inp["corr"],
                        vol=inp["vol"],
                        current_risk=inp["current_risk"],
                        total_risk=tr,
                        cap=_opt("cap", default_cap),
                        floor=_opt("floor", allocator.DEFAULT_FLOOR),
                        max_total_risk=mr,
                        threshold=_opt("threshold", 0.6),
                        edge=inp.get("edge") or None,
                        edge_tilt=_opt("edge_tilt", 0.0),
                        group_rho=_opt("group_rho", allocator.GROUP_RHO),
                    )
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    log.exception("重算风险预算失败")
                    self._send(500, {"error": f"重算失败：{exc}"})
                    return
                self._send(200, {**result, "recomputed": True})
                return

            if path == "/api/command":
                cmd = str(body.get("cmd") or "")
                if cmd not in DANGEROUS_CMDS:
                    self._send(400, {"error": f"未知指令 {cmd}"})
                    return
                code = str(body.get("code") or "")
                # v2：本地 4 位 PIN 已在 QQ 端二次确认，标记 confirmed 直接执行。
                # 仅持有 token 的进程可用（_auth_ok 已把关），避免绕过 server 确认。
                confirmed = bool(body.get("confirmed"))
                item: dict | None = None

                # 免二次确认指令：直接执行（急停场景，暴跌时来不及输入验证码）
                if not code and cmd in SKIP_CONFIRM_CMDS:
                    engine.submit_command({"cmd": cmd, "payload": body.get("payload") or {}})
                    self._send(200, {"ok": True, "result": "已受理，下个 tick 执行"})
                    return

                if not code and confirmed:
                    # PIN 已在本地消费：构造 item 直接进入执行段
                    item = {"cmd": cmd, "payload": body.get("payload") or {}}
                elif not code:
                    confirm_code = f"{random.randint(0, 9999):04d}"
                    with lock:
                        now = time.time()
                        for key in [k for k, v in pending.items() if v["expire"] < now]:
                            pending.pop(key, None)
                        pending[confirm_code] = {
                            "cmd": cmd,
                            "payload": body.get("payload") or {},
                            "expire": now + CMD_TTL,
                        }
                    self._send(
                        200,
                        {
                            "need_confirm": True,
                            "code": confirm_code,
                            "ttl": CMD_TTL,
                            "message": f"确认执行请输入 {confirm_code}（{CMD_TTL} 秒内有效）",
                        },
                    )
                    return

                with lock:
                    if not confirmed:
                        item = pending.get(code)
                        if item and item["expire"] < time.time():
                            pending.pop(code, None)
                            item = None
                        if item and item["cmd"] != cmd:
                            item = None
                        if item:
                            pending.pop(code, None)
                if not item and not confirmed:
                    self._send(400, {"error": "确认码无效或已过期"})
                    return

                if cmd in ("update_strategy", "switch_strategy", "update_slot"):
                    payload = dict(item["payload"] or {})
                    slot_id = str(payload.get("slot") or "")
                    # 没指定槽位时只作用于第一个槽位，避免"改了一个看着像全改"
                    if not slot_id and len(engine.slots) > 1:
                        self._send(400, {"error": "多槽位模式下必须指定 slot，例如 {\"slot\":\"trend-btc\"}"})
                        return
                    try:
                        result = engine.update_slot(slot_id, payload) if slot_id else engine.update_strategy(payload)
                    except ValueError as exc:
                        self._send(400, {"error": str(exc)})
                        return
                    self._send(200, {"ok": True, "result": result, "slot": result})
                    return

                if cmd == "promote_to_live":
                    # 人工显式审批晋升：把 sim 库策略复制到 live 待命库（受总开关与硬红线保护）。
                    payload = dict(item["payload"] or {})
                    name = str(payload.get("name") or "")
                    if not name:
                        self._send(400, {"error": "必须指定要晋升的策略名"})
                        return
                    try:
                        from . import evo_registry  # noqa: PLC0415
                        result = evo_registry.promote_to_live(name)
                        if result is None:
                            self._send(404, {"error": f"策略 {name} 不在模拟盘库"})
                            return
                        self._send(200, {"ok": True, "env": "live",
                                         "result": f"已晋升 {name} 至实盘待命库（受 11 项硬红线保护）",
                                         "strategy": result})
                    except Exception as exc:  # noqa: BLE001
                        self._send(500, {"ok": False, "error": str(exc)})
                    return

                if cmd == "close_slot":
                    # 单币平仓：payload 可能带 symbol（QQ 中文别名），按 symbol 解析槽位。
                    payload = dict(item["payload"] or {})
                    sym = str(payload.get("symbol") or "")
                    slot_id = str(payload.get("slot") or "")
                    if sym and not slot_id:
                        for s in engine.slots:
                            if str(getattr(s, "symbol", "")) == sym:
                                slot_id = s.id
                                break
                        if not slot_id:
                            self._send(400, {"error": f"未找到 {sym} 对应槽位"})
                            return
                        payload["slot"] = slot_id
                    engine.submit_command({"cmd": cmd, "payload": payload})
                    self._send(200, {"ok": True, "result": "已受理，下个 tick 执行"})
                    return

                if cmd == "set_risk_budget":
                    payload = dict(item["payload"] or {})
                    try:
                        result = engine.set_risk_budget(float(payload.get("amount")))
                    except (TypeError, ValueError) as exc:
                        self._send(400, {"error": str(exc)})
                        return
                    self._send(200, {"ok": True, "result": f"风险预算 {result['amount']} USDT"
                                                  f"（{result['pct']:.2%}）"})
                    return

                if cmd == "withdraw_principal":
                    payload = dict(item["payload"] or {})
                    try:
                        result = engine.manual_withdraw_principal(float(payload.get("amount")))
                    except (TypeError, ValueError, RuntimeError) as exc:
                        self._send(400, {"error": str(exc)})
                        return
                    self._send(200, {"ok": True, "result":
                                     f"已取回 {result['amount']:.2f} USDT，"
                                     f"合约剩 {result['remaining_equity']:.2f} USDT，"
                                     f"累计划回 {result['withdrawn_total']:.2f} USDT"})
                    return

                if cmd == "open_manual":
                    payload = dict(item["payload"] or {})
                    try:
                        result = engine.open_manual(str(payload.get("slot") or ""),
                                                    str(payload.get("side") or ""),
                                                    payload.get("risk_amount"))
                    except ValueError as exc:
                        self._send(400, {"error": str(exc)})
                        return
                    self._send(200, result)
                    return

                engine.submit_command({"cmd": cmd, "payload": item["payload"] or {}})
                self._send(200, {"ok": True, "result": "已受理，下个 tick 执行"})
                return

            self._send(404, {"error": "not found"})

    return Handler


def _is_loopback(host: str) -> bool:
    h = str(host or "").strip().lower()
    return h in ("localhost", "::1") or h.startswith("127.")


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """浏览器预连接/刷新主动断开时只记访问日志，不打印 Traceback。"""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def start_api(engine: Engine, cfg: Config) -> ThreadingHTTPServer:
    host = str(cfg.api.host or "").strip()

    httpd = _QuietThreadingHTTPServer((host, cfg.api.port),
                                      make_handler(engine, cfg))
    httpd.daemon_threads = True
    log.info("Web 控制台与 API 监听 http://%s:%d", host, cfg.api.port)
    return httpd
