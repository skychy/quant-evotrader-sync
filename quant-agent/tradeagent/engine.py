# -*- coding: utf-8 -*-
"""引擎：常驻主循环，多策略槽位并行。

架构要点（多策略并行的关键约束）：
  1. 每个槽位是一个独立链路：独立策略实例、独立周期、独立止损、独立冷却、独立仓位归属
  2. 槽位之间唯一的耦合是**账户权益与风险预算池** —— 谁都不能把账户打穿
  3. 同一标的只允许挂一个槽位：单向持仓模式下两个槽位同标的会互相吃掉对方仓位
  4. 仓位归属持久化到 state，重启后仍知道「这个仓是谁开的」

职责边界：
  - 每 tick 写心跳，供 systemd / 外部看门狗判定存活
  - 拉权益 → 日回撤熔断判定（组合级，一熔全停）
  - 拉持仓 → 保证每个仓位都有服务器端止损（断线也不影响止损）
  - 断线降级时只停开仓，绝不停止损
  - 策略信号 → 组合预算检查 → 单笔风控 → 下单（带 client_order_id，AMBIGUOUS 不重送）
"""
from __future__ import annotations

import copy
import json
import logging
import os
import queue
import threading
import time
from collections import deque
from .log_ring import install_log_ring, recent as recent_log_ring
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from . import ai as ai_mod  # noqa: E402
from . import adaptive as adaptive_mod  # noqa: E402
from . import hardrisk  # noqa: E402
from . import ladder as ladder_mod  # noqa: E402
from . import keystore  # noqa: E402
from . import news as news_mod  # noqa: E402
from . import qqbot as qq_mod  # noqa: E402
from . import pnl as pnl_mod  # noqa: E402
from . import tradelog  # noqa: E402
from .broker import (
    AMBIGUOUS,
    PERMANENT,
    RATE_LIMITED,
    TRANSIENT,
    Broker,
    BrokerError,
    Position,
    build_broker,
)
from .config import Config, ExchangeCfg, SlotCfg, StrategyCfg, sym_key
from .risk import OrderPlan, RiskRejected, plan_entry, protection_stop_price
from .strategies import (
    CATEGORY_LABELS,
    Signal,
    all_specs,
    build_strategy,
    spec_of,
    validate_params,
)

log = logging.getLogger(__name__)

TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h")
_TF_SEC = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
           "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "12h": 43200, "1d": 86400}


# =====================================================================
# 实盘杠杆分档风控（模拟盘由 sim_risk_bypass 绕过，不受此表约束）
# 高杠杆的杀手是仓位(保证金占比)，不是杠杆倍数。按杠杆分档收紧。
# =====================================================================
LEVERAGE_RISK_TIERS = [
    # (杠杆上限, 保证金上限, 单笔风险, 最小止损, 最大止损)
    (3,   0.25, 0.02,  0.004, 0.05),   # 1~3x：保守
    (10,  0.10, 0.01,  0.004, 0.04),   # 4~10x：稳健
    (25,  0.05, 0.005, 0.004, 0.03),   # 11~25x：谨慎
    (50,  0.02, 0.003, 0.004, 0.02),   # 26~50x：严格
    (125, 0.01, 0.002, 0.004, 0.015),  # 51~125x：极严
    (400, 0.005, 0.001, 0.004, 0.01),  # 126~400x：极限(敞口压在~本金)
]


def _tier_for_leverage(lev):
    """按杠杆返回该档风控参数。"""
    lev = max(1, int(lev or 1))
    for max_lev, margin, risk, min_stop, max_stop in LEVERAGE_RISK_TIERS:
        if lev <= max_lev:
            return {
                "max_margin_pct": margin,
                "max_risk_per_trade": risk,
                "min_stop_pct": min_stop,
                "max_stop_pct": max_stop,
            }
    return {
        "max_margin_pct": 0.005,
        "max_risk_per_trade": 0.001,
        "min_stop_pct": 0.004,
        "max_stop_pct": 0.01,
    }


def tf_seconds(tf: str) -> int:
    """周期秒数。库里没有就往小了猜，不要退回 0（除零）。"""
    return _TF_SEC.get(str(tf or ""), 60)


def next_bar_at(tf: str, now: float | None = None) -> int:
    """下一个周期边界的 epoch 秒。用来告诉用户「还要等多久才可能出信号」。"""
    step = tf_seconds(tf)
    now = time.time() if now is None else now
    return int((int(now) // step + 1) * step)
STOP_BOUNDS = (0.003, 0.05)
RISK_BOUNDS = (0.001, 0.10)

# =====================================================================
# R 倍数退出档案（risk.r_exit_enabled=True 时才生效）
#
# 核心思想：止盈阈值必须与「这笔交易自己冒了多大风险」绑定。
# 同样 +2%，可能是 0.3R（止损 6%），也可能是 4R（止损 0.5%）。
# 用固定百分比止盈，等于让不同波动率的单子用同一把尺子，结果就是
# 「小止盈砍掉趋势单、大亏损打穿账户」。这里统一按 R 表达：
#   1R 减一部分 → 止损移到保本 → 剩余仓位用 ATR 追踪让趋势跑完。
# 均值为回归类不追趋势，目标锁在 1.5R 以内，落袋为安。
# =====================================================================
EXIT_PROFILES_BUILTIN = {
    "trend": {
        # 1R 落袋 30%，2R 累计 60%，4R 清仓；剩余 40% 用 ATR 追踪
        "tp_r": [{"r": 1.0, "close": 0.30}, {"r": 2.0, "close": 0.60}, {"r": 4.0, "close": 1.0}],
        "be_at_r": 1.0,
        "be_buffer_pct": 0.0008,
        "trail": {"enabled": True, "activate_r": 1.5, "atr_mult": 2.0,
                  "atr_period": 14, "min_step_pct": 0.0005, "fallback_pct": 0.01},
    },
    "momentum": {
        # 动量突破来得快、回撤也快：1R/2R 各减 1/3，3.5R 清仓
        "tp_r": [{"r": 1.0, "close": 0.33}, {"r": 2.0, "close": 0.66}, {"r": 3.5, "close": 1.0}],
        "be_at_r": 1.0,
        "be_buffer_pct": 0.0008,
        "trail": {"enabled": True, "activate_r": 1.5, "atr_mult": 2.0,
                  "atr_period": 14, "min_step_pct": 0.0005, "fallback_pct": 0.01},
    },
    "mean_reversion": {
        # 均值回归不指望趋势延续：1R 减半，1.5R 清仓，不追踪
        "tp_r": [{"r": 1.0, "close": 0.50}, {"r": 1.5, "close": 1.0}],
        "be_at_r": 1.0,
        "be_buffer_pct": 0.0008,
        "trail": {"enabled": False, "activate_r": 1.5, "atr_mult": 2.0,
                  "atr_period": 14, "min_step_pct": 0.0005, "fallback_pct": 0.01},
    },
}
PROFILE_BY_CATEGORY = {"trend": "trend", "momentum": "momentum", "mean_reversion": "mean_reversion"}
# 策略库里有几个策略的 category 不能直接对上档案（如 ldy_*），单独指定。
PROFILE_BY_STRATEGY = {"ldy_pullback_limit": "trend"}



@dataclass
class Alert:
    id: int
    ts: str
    level: str
    text: str
    # 可选：附带结构化平仓记录，供 QQ 服务绘制图片卡片推送。
    card: dict | None = None


@dataclass
class Slot:
    """运行时槽位：配置 + 策略实例 + 运行统计。"""

    id: str
    symbol: str
    cfg: StrategyCfg
    enabled: bool
    risk_pct: float
    strategy: Any = None
    signals: int = 0
    entries: int = 0
    rejects: int = 0
    last_signal_at: float = 0.0
    last_reason: str = ""
    last_eval_at: float = 0.0      # 上次真正算过信号的时间（证明循环还活着）
    evals: int = 0
    # 资产类别快照：构建槽位时从配置解析并固定，不放进策略参数。
    # key 保持 sym_key(symbol) 不变（见 §5.2 为什么不改 Slot.key）。
    asset_class: str = "crypto"

    @property
    def key(self) -> str:
        return sym_key(self.symbol)


class _TickBroker:
    """一个 tick 内的行情缓存。

    两个槽位跑同一标的不同周期时不会重复拉 K 线；同标的同周期只拉一次。
    缓存生命周期只有一次 tick，绝不跨 tick 复用（避免用旧 K 线做决策）。
    """

    def __init__(self, broker: Broker):
        self._broker = broker
        self._ohlcv: dict[tuple[str, str, int], list[list[float]]] = {}
        self._orders: dict[str, list[dict]] = {}
        self._price: dict[str, float] = {}

    def ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
        key = (sym_key(symbol), timeframe, int(limit))
        if key not in self._ohlcv:
            self._ohlcv[key] = self._broker.ohlcv(symbol, timeframe, limit)
        return self._ohlcv[key]

    def open_orders(self, symbol: str) -> list[dict]:
        key = sym_key(symbol)
        if key not in self._orders:
            self._orders[key] = self._broker.open_orders(symbol)
        return self._orders[key]

    def mark_price(self, symbol: str) -> float:
        key = sym_key(symbol)
        if key not in self._price:
            self._price[key] = self._broker.mark_price(symbol)
        return self._price[key]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._broker, name)


# 单次采样允许的最大跌幅。超过就当成数据异常而不是亏损：
# 真实爆仓是渐进的，一次采样从 2 万掉到 1 万只会出现在"读到别的账户"这类错误里。
SANE_DD_CEILING = 0.5

# 同一个兜底止损价，补挂失败后多久才允许再试。
# tick 是 3 秒一轮，没有这个退避就是 20 次/分钟的无效下单请求 + 20 条告警。
PROT_STOP_RETRY_SEC = 120.0

# 引擎自己生成的条件单的 clientAlgoId 前缀。
# 孤儿单收割只认这些前缀：用户手挂的条件单不在清理范围内。
PROT_CLIENT_PREFIX = "PROT"

# 平仓之后等多久才去收割条件单。
# 不能平完立刻撤：市价平仓是异步的，仓位还在 overhang 时撤掉止损，
# 万一平仓失败就成了裸仓。给交易所 30 秒把持仓归零。
ORPHAN_SWEEP_GRACE_SEC = 30.0


class Engine:
    def __init__(self, cfg: Config, broker: Broker):
        self.cfg = cfg
        self.broker = broker
        self.state_path = Path(cfg.runtime.state_file)
        self.heartbeat_path = Path(cfg.runtime.heartbeat_file)
        # 棘轮阶梯护栏：__init__ 时建一次，_rebuild_broker 时按环境重建。
        # 仅实盘 + ladder.enabled 才有实例（模拟盘为 None，完全跳过限制）。
        self.ladder = self._build_ladder()
        # 状态文件里可能已扩容（cap=100），重启后必须把 guard 上限同步过来，
        # 否则仍按配置里的初始 500U 拦单 —— 扩出来的额度用不上。
        self._sync_guard_to_ladder()
        # state 全局锁：tick 线程每 tick 都会 json.dumps(state) 落盘，API / QQ
        # 线程同时会改配置、持仓账本、告警序号。没有这把锁的实测后果是
        # "dictionary changed size during iteration"：状态写不进去，重启后引擎
        # 不记得自己开过什么仓。RLock 因为 alert()/写状态方法内部会重入。
        self._state_lock = threading.RLock()
        self.state: dict[str, Any] = self._load_state()
        self._migrate_env_positions()

        # 交易流水账本：每笔开/平各落一行，明确写出赚了多少亏了多少。
        # 和 state.json 的 closed_trades 分工：
        #   closed_trades  给程序算统计（有上限 500 条，会被裁掉）
        #   TradeJournal   给人事后翻（只追加，永不裁，能被 grep/jq）
        self.journal = tradelog.TradeJournal(
            text_path=getattr(cfg.runtime, "trade_log", "data/trades.log"),
            jsonl_path=getattr(cfg.runtime, "trade_jsonl", "data/trades.jsonl"),
            fee_bps=getattr(cfg.exchange, "taker_fee_bps", tradelog.DEFAULT_FEE_BPS),
        )

        self.degraded = False
        self.strategy_enabled = cfg.runtime.strategy_enabled      # 总开关：一键全停
        self._alerts: deque[Alert] = deque(maxlen=200)
        # 告警 id 必须跨重启单调递增：QQ 推送游标持久化在 state.json，
        # 若每次重启都从 0 重新计数，游标(如 413)会永远大于新 id，推送静默失效。
        # 从 state 恢复上次的序号，保证重启后 id 接着排。
        self._alert_seq = int(self.state.get("alert_seq") or 0)
        self._lock = threading.Lock()
        self._commands: queue.Queue[dict] = queue.Queue()
        self._last_equity_sample = 0.0
        self._started_at = time.time()
        self._stop = threading.Event()
        self._orphan_warned: set[str] = set()
        # R 退出体系的小缓存：ATR 按 (symbol, tf, period) 缓存 120s，
        # 保本/追踪落单失败按槽位退避 60s，避免 3 秒一轮的告警风暴。
        self._atr_cache: dict[tuple[str, str, int], tuple[float, float]] = {}
        self._be_retry: dict[str, float] = {}
        # 个人中心资产缓存：页面每次刷新都打交易所会撞限流（10 次/秒）
        self._asset_cache: dict | None = None
        self._asset_ts = 0.0
        self._asset_lock = threading.Lock()
        # 今日盈亏单独一套缓存：它比资产轻（1 次流水 + 复用权益），
        # 而且要刷得更快。跟资产绑在一起的话，用户看到的总资产和盈亏
        # 会是"同一时刻"的，但心理上盈亏是「变动的那个数」，慢了就显得卡。
        self._pnl_cache: dict | None = None
        self._pnl_ts = 0.0
        self._pnl_lock = threading.Lock()
        # 流水快照（30 秒），跟盈亏缓存（2.5 秒）分开：
        # 盈亏要快，流水要省，两者寿命不一样。
        self._pnl_bills: dict | None = None
        self._pnl_bills_ts = 0.0
        # 兜底止损补挂的失败退避表：{symbol:side:price → 上次失败时刻}
        self._prot_stop_fail: dict[str, float] = {}
        # 孤儿条件单收割：{sym_key → {"symbol": 交易所原始代码, "at": 最早可收割时刻}}
        # 平仓后先登记一个"宽限期"，到期才真去撤，避免撤单早于持仓归零。
        # 存原始代码是因为 open_orders/cancel 要 ETHUSDT，不是归一化后的 "ETH"。
        self._orphan_sweep_at: dict[str, dict] = {}
        # 费用感知退出的小缓存（fee_aware_exit_enabled 打开后才用）：
        #   _fee_bps_cache: {sym_key → (bps, 取到时刻)}，实际 taker 费率按小时刷新；
        #   _net_gate_warn:  {slot_id → 上次"净利未达门槛暂缓止盈"告警时刻}，10 分钟冷却，
        #                    避免 3 秒一 tick 把同一个暂缓刷成告警风暴。
        self._fee_bps_cache: dict[str, tuple[float, float]] = {}
        self._net_gate_warn: dict[str, float] = {}
        # 每根收盘 K 线自动 AI 复核：后台守护线程 + 去重集合。
        # LLM 调用可能慢，绝不能阻塞 tick；同一根 K 线只提交一次。
        self._bar_review_threads: list[threading.Thread] = []
        self._bar_review_lock = threading.Lock()
        self._bar_review_inflight: set[str] = set()
        # 四级持仓状态机：{sym_key → 上次评估的收盘 bar ts}，每根 K 线只评一次；
        # {sym_key → 上次状态播报时刻} 用于 QQ 精简通知冷却。
        self._pos_state_bar: dict[str, int] = {}
        self._pos_state_notify_at: dict[str, float] = {}

        # 策略库卡片实时信号快照：{strategy_name → {side, reason, at, symbol, timeframe}}
        self._signal_snapshots: dict[str, dict] = {}
        # 单策略连亏计数与累计净亏损（策略失效熔断用）
        self._strategy_loss_streak: dict[str, int] = {}
        self._strategy_loss_usdt: dict[str, float] = {}
        from . import exec_guard  # noqa: PLC0415
        self._strategy_loss_tracker = exec_guard.StrategyLossTracker()
        # 盘口点差保护阈值（默认 >0.15% 跳过市价开仓）
        self._spread_guard_pct = float(getattr(getattr(cfg, "risk", None),
                                               "spread_guard_pct", 0.0015) or 0.0015)
        # 同币种反向冲突保护：{sym_key → 当前持有方向}，阻止对冲白交手续费
        self._dir_lock: dict[str, str] = {}
        # 信号去向审计：最近 20 条（已成交/HTF过滤/点差保护/冷却拦截/反向冲突）
        self._signal_audit: deque = deque(maxlen=20)
        # 单币种止损冷却：{sym_key → 上次止损平仓时间戳}
        self._sl_cooldown: dict[str, float] = {}
        # /api/state 短缓存（网页轮询不重复打交易所）
        self._snapshot_lock = threading.Lock()
        self._snapshot_cache: dict = {}
        self._snapshot_ts = 0.0
        # 运行日志环形缓冲（WARNING/ERROR，供 QQ /logs 指令查看）
        install_log_ring()

        # 进化交易员策略注册：必须在构建槽位之前（槽位可能引用 evo_* 策略）。
        # 从当前环境的策略库文件合并进化策略进 REGISTRY/BUILDERS。
        try:
            from . import evo_registry  # noqa: PLC0415
            from . import strategies as _st  # noqa: PLC0415
            evo_registry.register_into(_st.REGISTRY, _st.BUILDERS,
                                       env=self._env_kind())
        except Exception as exc:  # noqa: BLE001 - 注册失败不能阻断引擎启动
            log.warning("进化策略注册失败（不影响内置策略）：%s", exc)

        self.slots: list[Slot] = self._build_slots(cfg)
        self.symbol = self.slots[0].symbol if self.slots else cfg.exchange.symbol

        # 数据来源：决定界面上的「盈亏」是钱还是噪音。见 broker.Broker.source
        # 修复：CcxtBroker/WeexBroker 都没有 source 属性，getattr 永远回落 "live"
        # 即使在模拟盘（WEEX api-sim）也会误显示 data_source=live。
        # 改用 _env_kind()（broker.env → cfg.exchange.sandbox → live）作为唯一判定入口。
        self.source = self._env_kind()
        if self.source == "demo":
            self.alert(
                "warn",
                "当前接的是演示数据源（合成 K 线 + 随机权益），界面上的盈亏不是真实盈亏",
            )
        elif self.source == "paper":
            self.alert(
                "warn",
                "当前接的是本地仿真源（签名与字段解析真实，余额是桩），界面上的余额不是你的钱",
            )

        # 上次在页面上选的实盘/模拟盘，重启后要能延续 —— 否则每次重启都
        # 悄悄回到 config.yaml 的值，用户在模拟盘里跑得好好的突然变成实盘。
        saved_env = str(self.state.get("env_override") or "")
        if saved_env in ("sim", "live") and saved_env != getattr(broker, "env", saved_env):
            log.info("应用上次选择的账户环境：%s", saved_env)
            self._rebuild_broker(saved_env)

        # dry_run 的运行期选择也要延续。只在模拟盘上自动恢复：
        # 实盘启动时一律回到 config.yaml 的值，宁可少下单也不要惊到人。
        if "dry_run_override" in self.state:
            want = bool(self.state.get("dry_run_override"))
            if want and self.cfg.runtime.dry_run:
                pass
            elif want != bool(self.cfg.runtime.dry_run) and getattr(
                self.broker, "env", "live"
            ) == "sim":
                log.info("应用上次选择的 dry_run：%s", want)
                self.cfg.runtime.dry_run = want

        # 启动自检：槽位 risk_pct 超过分档上限时明确告警，但不阻断启动。
        # 真正的截断在 risk.plan_entry() 里做（min 到上限），这里保证可见性。
        self._warn_risk_cap_excess()

        # 页面上存过的 AI 配置要延续。密钥走 .env（由 run.py 启动时载入），
        # 这里只恢复开关和服务商选择 —— 不恢复就会「昨天开着的，今天重启变关」。
        saved_ai = self.state.get("ai") or {}
        if isinstance(saved_ai, dict) and saved_ai:
            cur = ai_mod._cfg_from(getattr(self.cfg, "ai", None))
            merged = ai_mod.AIConfig(**{
                f: saved_ai.get(f, getattr(cur, f))
                for f in ai_mod.AIConfig.__dataclass_fields__
            })
            self.cfg.ai = merged
            log.info("应用已保存的 AI 配置：enabled=%s provider=%s",
                     merged.enabled, merged.provider)
        # 累计成本基线：与 AI 配置同放 state["ai"]，但独立子键 usage，
        # 避免把统计字段当成配置字段合并进 AIConfig（未知键会被忽略，但会脏）。
        ai_mod.set_usage_baseline((self.state.get("ai") or {}).get("usage"))

        # QQ 官方机器人同理：AppSecret 只在 .env，其余选择落 state.json。
        saved_qq = self.state.get("qq") or {}
        if isinstance(saved_qq, dict) and saved_qq:
            cur = getattr(self.cfg, "qq", None)
            if cur is not None:
                for f in cur.__dataclass_fields__:
                    if f in saved_qq:
                        setattr(cur, f, saved_qq[f])
                log.info("应用已保存的 QQ 机器人配置：enabled=%s", cur.enabled)

    # ============================================================== 账户环境
    def _env_kind(self) -> str:
        """当前是模拟盘还是实盘。**唯一的判定入口**。

        为什么不能用 `getattr(broker, "env", "live")` 这种回落：
        桩 broker（demo/paper）没有 env 属性，回落成 "live" 就会出现
        「顶部徽章写模拟盘、切换器高亮实盘」这种自相矛盾的界面 ——
        而"我现在到底是不是在拿真钱"是这套系统里最不能含糊的一件事。

        判定顺序：broker 自己声明的 env → 配置里的 sandbox 开关 → live。
        """
        got = str(getattr(self.broker, "env", "") or "").strip().lower()
        if got in ("sim", "live"):
            return got
        return "sim" if bool(getattr(self.cfg.exchange, "sandbox", False)) else "live"

    def _env_closed(self) -> list:
        """只取「当前环境」的平仓记录。

        模拟盘和实盘是两套独立钱包，但 closed_trades 历史上是全局共享的。
        不分环境过滤的话，切到实盘会把模拟盘赚的几百 U 算进来，
        导致个人中心「今日盈亏 / 累计盈利」账串味 —— 实盘一分钱没动
        却显示 +700，用户会以为真赚钱了。每条记录归档时打 env 标记，
        这里按当前环境取子集；旧记录没 env 字段默认算 sim（历史全在模拟盘）。
        """
        cur = self._env_kind()
        out = []
        for t in self.state.get("closed_trades") or []:
            if str(t.get("env") or "sim") == cur:
                out.append(t)
        return out

    def _env_baseline(self, env: str | None = None) -> dict:
        """指定环境的熔断/盈亏基线（sim/live 分桶）。

        env 默认取当前环境；tick 里必须显式传入「取权益那一刻的环境」，
        否则 API 线程刚切了 broker、主循环还拿着旧环境的权益，
        就会把 live 的 48 U 记进 sim 桶（或反之）。

        旧版本把 day_start_equity / peak_equity / breaker_* 存成 state 顶层
        单一值：从模拟盘切到实盘会拿模拟盘的 2 万当基线去衡量空实盘，
        误报"日回撤 100%"、今日盈亏显示 -99.76%，权益曲线也串在一起。
        现在按环境分桶，每个钱包独立维护自己的基线，互不污染。
        """
        with self._state_lock:
            buckets = self.state.setdefault("env_baseline", {})
            if not isinstance(buckets, dict):
                buckets = {}
                self.state["env_baseline"] = buckets
            cur = env or self._env_kind()
            bl = buckets.setdefault(cur, {})
            self._migrate_legacy_baseline(buckets)
            return bl

    def _migrate_legacy_baseline(self, buckets: dict) -> None:
        """把顶层旧基线字段一次性迁入 sim 桶（历史默认全在模拟盘）。

        旧状态（如 day_start_equity=20107）是切换模拟盘时残留的全局值，
        不分环境。统一归入 sim，避免切到实盘时把它当实盘基线算 -99.76%。
        只执行一次，迁移后清掉顶层旧字段。
        """
        with self._state_lock:
            top = self.state
            if top.pop("_legacy_baseline_migrated", False):
                return
            legacy = {
                "day_start_equity": top.pop("day_start_equity", None),
                "peak_equity": top.pop("peak_equity", None),
                "breaker_tripped": top.pop("breaker_tripped", None),
                "breaker_reason": top.pop("breaker_reason", None),
                "breaker_base_equity": top.pop("breaker_base_equity", None),
                "day": top.pop("day", None),
            }
            sim_bl = buckets.setdefault("sim", {})
            for k, v in legacy.items():
                if v not in (None, 0.0, "", False):
                    sim_bl.setdefault(k, v)
            top["_legacy_baseline_migrated"] = True
            self._save_state()

    def _env_equity_hist(self, env: str | None = None) -> list:
        """指定环境的权益曲线（sim/live 分桶）。返回列表引用，可原地 append。

        env 默认取当前环境；tick 里必须显式传入「取权益那一刻的环境」，
        否则 API 线程刚切了 broker、主循环还拿着旧环境的权益，
        就会把 live 的 48 U 记进 sim 的曲线（或反之）。
        """
        with self._state_lock:
            buckets = self.state.setdefault("env_equity", {})
            if not isinstance(buckets, dict):
                buckets = {}
                self.state["env_equity"] = buckets
            cur = env or self._env_kind()
            hist = buckets.setdefault(cur, [])
            # 迁移：旧顶层 equity_history 归入当前环境。
            # **必须加值域守卫**：模拟盘权益(~20000)不得进 live 桶，实盘权益(~50)
            # 不得进 sim 桶。否则引擎以 live 启动时会把遗留的模拟盘历史整桶倒进
            # live，污染实盘权益曲线（显示 22520 这种假高点）。
            top = self.state.get("equity_history")
            if top and not hist:
                def _val(p):
                    try:
                        return float(p.get("v") if isinstance(p, dict) else p)
                    except (TypeError, ValueError):
                        return None
                is_live_env = cur == "live"
                safe = [
                    x for x in top
                    if _val(x) is not None and (
                        (is_live_env and _val(x) < 1000) or
                        (not is_live_env and _val(x) >= 1000)
                    )
                ]
                if safe:
                    hist.extend(safe)
                # 无论是否迁移，都清掉顶层遗留，避免重复判定
                self.state.pop("equity_history", None)
                self._save_state()
            return hist

    def _sim_risk_bypass(self) -> bool:
        """模拟盘且 cfg.sim_risk_bypass 启用时返回 True，绕过所有风控。

        仅在模拟盘生效（不花真钱），实盘恒为 False。
        """
        return (self._env_kind() == "sim"
                and bool(getattr(self.cfg.risk, "sim_risk_bypass", False)))

    def _risk_cfg_for_entry(self):
        """返回开仓校验用的 risk cfg。

        模拟盘：绕过风控，返回放宽版本
        实盘：按 default_leverage 查分档表，动态收紧
        """
        import copy as _copy
        if self._sim_risk_bypass():
            relaxed = _copy.copy(self.cfg.risk)
            relaxed.max_leverage = 400
            relaxed.max_risk_per_trade = 1.0
            relaxed.max_margin_pct = 1.0
            return relaxed
        # 实盘：按 default_leverage 查分档表
        lev = int(self.cfg.exchange.default_leverage or 1)
        tier = _tier_for_leverage(lev)
        tuned = _copy.copy(self.cfg.risk)
        tuned.max_margin_pct = tier["max_margin_pct"]
        tuned.max_risk_per_trade = tier["max_risk_per_trade"]
        tuned.min_stop_pct = tier["min_stop_pct"]
        tuned.max_stop_pct = tier["max_stop_pct"]
        # 以损定仓：默认单笔风险比例用 risk_per_trade_pct（0.025），
        # 仍受 max_risk_per_trade 分档上限截断（plan_entry 内 pct=min(pct, cap)）
        if float(getattr(self.cfg.risk, "risk_per_trade_pct", 0.025) or 0) > 0:
            tuned.max_risk_per_trade = min(
                float(tuned.max_risk_per_trade),
                float(self.cfg.risk.risk_per_trade_pct or 0.025),
            )
        return tuned

    def _warn_risk_cap_excess(self) -> None:
        """启动自检：槽位风险超过杠杆分档上限时告警（不阻断启动）。

        截断由 risk.plan_entry() 执行（pct = min(pct, cfg.max_risk_per_trade)），
        这里确保「配置值不会生效」这件事在日志里可见，而不是静默按上限跑。
        """
        try:
            is_sim = self._env_kind() == "sim"
            lev = int((self.cfg.exchange.default_leverage_sim if is_sim
                       else self.cfg.exchange.default_leverage) or 1)
            cap = float(_tier_for_leverage(lev)["max_risk_per_trade"])
            for s in self.slots:
                if not s.enabled:
                    continue
                try:
                    rp = float(s.risk_pct)
                except (TypeError, ValueError):
                    continue
                if rp > cap + 1e-12:
                    log.warning(
                        "槽位 %s 的 risk_pct=%.4f%% 超过 %dx 杠杆分档单笔风险上限 %.4f%%，"
                        "实际下单将按上限截断（不阻断启动，请到页面下调槽位风险）",
                        s.id, rp * 100, lev, cap * 100,
                    )
        except Exception as exc:  # noqa: BLE001 - 自检失败不能挡住启动
            log.warning("槽位风险上限自检失败：%s", exc)

    # ------------------------------------------------- 棘轮阶梯 / 自适应校准
    def _build_ladder(self, env: str | None = None):
        """构建棘轮阶梯护栏。**仅实盘 + ladder.enabled** 才返回实例。

        模拟盘（env=sim）一律返回 None —— 阶梯是资金保护机制，
        沙盒里没有任何意义，跳过才能充分测试不同仓位与策略进化。
        """
        cfg = getattr(self.cfg, "ladder", None)
        env = env or self._env_kind()
        if cfg is None or not bool(getattr(cfg, "enabled", False)) or env != "live":
            return None
        state = None
        if self.state_path is not None:
            state = self.state_path.parent / f"ladder_state_{env}.json"
        lev = int(getattr(self.cfg.exchange, "default_leverage", 10) or 10)
        lg = ladder_mod.LadderGuard(
            cfg, state_path=state, leverage=lev,
            notifier=lambda text: self.alert("info", text),
        )
        log.info("棘轮阶梯已启用：第 %d 轮，作战上限 %.2fU，杠杆 %dx",
                 lg.rounds, lg.cap_usdt, lev)
        return lg

    def _sync_guard_to_ladder(self) -> None:
        """把「作战上限 × 杠杆」同步到硬风控的单笔名义额上限。

        阶梯扩容（cap 50→100）后，若不同步，硬风控仍按 500U 拦单，
        扩出来的 1000U 名义额永远用不上 —— 扩容等于没生效。

        注意用 ``hard_notional_cap()``（cap×杠杆，**不含**手续费缓冲）：
        50U×10x = 500U；自适应钳位另用带 5% 缓冲的 475U，两者分工明确。
        """
        guard = getattr(self.broker, "risk_guard", None)
        lg = getattr(self, "ladder", None)
        if guard is None or lg is None:
            return
        cap = lg.hard_notional_cap()
        if cap <= 0:
            return
        guard.max_notional_usdt = cap
        log.info("硬风控名义额上限已同步为 %.2f USDT（作战上限 %.2fU × %dx）；"
                 "自适应钳位目标 %.2f USDT（预留 %.0f%% 手续费）",
                 cap, lg.cap_usdt, lg.leverage,
                 lg.notional_cap(), lg.fee_buffer * 100)

    def _ladder_sizing_equity(self, equity: float) -> float:
        """开仓规划用的权益口径：阶梯启用时以作战上限封顶。"""
        lg = getattr(self, "ladder", None)
        if lg is None:
            return float(equity)
        return lg.sizing_equity(equity)

    def _ladder_view(self) -> dict:
        """阶梯的紧凑视图（嵌在 slot_dict 里给页面用）。"""
        lg = getattr(self, "ladder", None)
        if lg is None:
            return {"enabled": False, "cap_usdt": None, "rounds": 0}
        return {
            "enabled": True,
            "rounds": lg.rounds,
            "cap_usdt": round(lg.cap_usdt, 2),
            "notional_cap_usdt": round(lg.notional_cap(), 2),
            "leverage": lg.leverage,
            "transferred_usdt": round(lg.status().get("transferred_usdt", 0.0), 2),
            "next_trigger_equity": round(lg.next_trigger_equity(), 2),
            "locked": bool(lg.status().get("locked")),
        }

    def ladder_status(self) -> dict:
        """阶梯 + 自适应的完整状态（供 /api/ladder 与管理页面）。"""
        lg = getattr(self, "ladder", None)
        out = {
            "ok": True,
            "env": self._env_kind(),
            "strategy_enabled": bool(self.strategy_enabled),
            "dry_run": bool(self.cfg.runtime.dry_run),
            "adaptive_sizing_default": bool(
                getattr(self.cfg.strategy, "adaptive_sizing", True)),
            "max_leverage": int(getattr(self.cfg.risk, "max_leverage", 0) or 0),
            "effective_leverage": int(
                getattr(self.cfg.exchange, "default_leverage_sim"
                        if self._env_kind() == "sim" else "default_leverage", 0) or 0),
        }
        guard = getattr(self.broker, "risk_guard", None)
        out["hard_risk"] = guard.status() if guard is not None else {"enabled": False}
        if guard is not None:
            out["hard_risk"]["max_notional_usdt"] = round(guard.max_notional_usdt, 2)
        if lg is None:
            out["ladder"] = {
                "enabled": False,
                "reason": ("模拟盘不启用阶梯（无限制）" if self._env_kind() == "sim"
                           else "ladder.enabled=false 或未配置"),
            }
            out["available_cap_usdt"] = round(
                float(self.state.get("last_equity") or 0.0), 2)
            return out
        st = lg.status()
        st["enabled"] = True
        out["ladder"] = st
        out["available_cap_usdt"] = round(lg.cap_usdt, 2)
        return out

    def _rebuild_broker(self, env: str) -> None:
        """按 sim / live 重建 broker。签名串不含域名，所以 key 不用换。

        同时挂载底层硬风控护栏（``HardRiskGuard``）：这是发单前的最后一道闸门，
        挂在 broker 的写请求唯一入口上，无论上层是策略、AI 还是手动指令都绕不过。
        护栏状态文件按环境分桶（sim/live 各自独立），避免两边回撤基线互相污染。
        """
        self.cfg.exchange.sandbox = env == "sim"
        guard_state = None
        if self.state_path is not None:
            guard_state = self.state_path.parent / f"hard_risk_{env}.json"
        new = build_broker(
            self.cfg.exchange,
            risk_cfg=self.cfg.risk,
            state_path=guard_state,
            notifier=lambda text: self.alert("error", text),
        )
        self.broker = new
        self.source = self._env_kind()  # 用唯一判定入口，与 __init__ 一致
        # 阶梯状态机：仅实盘 + ladder.enabled 才建（模拟盘完全跳过限制）
        self.ladder = self._build_ladder(env)
        # 阶梯启用时，硬风控名义额上限以「作战上限 × 杠杆」为准，
        # 而不是配置里的静态值（扩容后要同步放大）。
        self._sync_guard_to_ladder()
        # 资产缓存必须立刻失效，否则切换后最多 5 秒还显示上一个账户的钱
        with self._asset_lock:
            self._asset_cache = None
            self._asset_ts = 0.0
        with self._pnl_lock:
            self._pnl_cache = None
            self._pnl_ts = 0.0
            self._pnl_bills = None
            self._pnl_bills_ts = 0.0

        # 熔断/盈亏基线必须按环境分桶。实盘和模拟盘是两个独立钱包：
        # 拿模拟盘的 2 万当基线去衡量空实盘的 0，会误报"日回撤 100%"并永久熔断，
        # 今日盈亏也会显示 -99.76% 这种假数字。换账户 = 换基准，不拿两账户互相比。
        # 切到目标环境时，只重置「该环境」的基线；另一环境的基线原样保留，
        # 这样从模拟盘切回实盘时，实盘自己的日初权益还在，不会归零或串味。
        with self._state_lock:
            bl = self._env_baseline()
            if bl.get("breaker_tripped") or bl.get("day_start_equity"):
                bl["breaker_tripped"] = False
                bl["breaker_reason"] = ""
                bl["day_start_equity"] = 0.0
                bl["peak_equity"] = 0.0
                bl["breaker_base_equity"] = 0.0
                self._save_state()

    def switch_env(self, env: str) -> dict:
        """实盘 / 模拟盘切换。只改域名，不改 key，也不动仓位。

        刻意不做的事：不自动平仓、不自动改 dry_run。
        切到实盘时 dry_run 仍然是 true，要不要真实下单是另一个决定。
        """
        env = str(env or "").strip().lower()
        if env not in ("sim", "live"):
            raise ValueError("env 只能是 sim 或 live")
        cur = self._env_kind()
        if env == cur:
            return {"ok": True, "env": cur, "changed": False, "base": getattr(self.broker, "base", "")}
        try:
            self._rebuild_broker(env)
        except Exception as exc:  # noqa: BLE001
            # 切失败要保证还能用原来的账户，否则页面直接变砖
            self._rebuild_broker(cur)
            raise BrokerError(PERMANENT, f"切到 {env} 失败：{exc}") from exc

        with self._state_lock:
            self.state["env_override"] = env
            self._save_state()
        self.alert(
            "warn" if env == "live" else "info",
            f"账户环境已切到{'实盘' if env == 'live' else '模拟盘'}"
            f"（{getattr(self.broker, 'base', '')}）。"
            + ("" if self.cfg.runtime.dry_run else "注意：dry_run 已关闭"),
        )
        return {
            "ok": True,
            "env": env,
            "changed": True,
            "base": getattr(self.broker, "base", ""),
            "dry_run": bool(self.cfg.runtime.dry_run),
        }

    def set_dry_run(self, enabled: bool, confirm: str = "") -> dict:
        """运行期开关 dry_run（自动下单）。

        单独拿出来做，不和 switch_env 合并：切账户和「允不允许真花钱」是两件事。
        合并成一个开关的后果是——想看看实盘余额，顺手就把自动下单打开了。

        防误触的两道锁：
          * 实盘下关闭 dry_run 必须传 confirm="I_UNDERSTAND"，否则拒绝
          * 模拟盘不设锁（假钱），但同样会记一条告警，避免"我在模拟盘"的错觉
            —— 因为 key 是同一把，切到实盘后这个开关仍然生效。
        """
        enabled = bool(enabled)
        if not enabled:
            env = self._env_kind()
            if env == "live" and confirm != "I_UNDERSTAND":
                raise ValueError(
                    "实盘下关闭 dry_run 必须显式确认（confirm=I_UNDERSTAND）："
                    "此后策略信号会真实下单、真实占用保证金"
                )
        changed = bool(self.cfg.runtime.dry_run) != enabled
        self.cfg.runtime.dry_run = enabled

        # 状态落到 state.json：重启后不能悄悄回到 config.yaml 的 true，
        # 否则"我明明打开了"和"为什么没下单"会反复对不上。
        with self._state_lock:
            self.state["dry_run_override"] = enabled
            self._save_state()

        if changed:
            self.alert(
                "danger" if not enabled else "info",
                (
                    "dry_run 已关闭：接下来策略信号会真实下单"
                    + ("（模拟盘，不花真钱）" if self._env_kind() == "sim"
                       else "（*** 实盘 ***）")
                ) if not enabled else "dry_run 已开启：只算不下单",
            )
        return {
            "ok": True,
            "dry_run": enabled,
            "changed": changed,
            "env": self._env_kind(),
        }

    # ============================================================== 交易所凭据
    # 当前交易交易所继续沿用 config.yaml 里的环境变量名（测试和既有部署可能自定义）。
    # 非当前交易所使用独立命名空间，典型场景是：WEEX 在交易，Gate 只接入查询/新闻，
    # 两边绝不能共用 EX_API_*，否则保存 Gate Key 会把 WEEX Key 覆盖掉。
    EX_KEY_FIELDS = {
        "api_key": "EX_API_KEY",
        "api_secret": "EX_API_SECRET",
        "passphrase": "EX_PASSPHRASE",
    }
    VENUE_KEY_FIELDS = {
        "weex": EX_KEY_FIELDS,
        "gate": {
            "api_key": "GATE_API_KEY",
            "api_secret": "GATE_API_SECRET",
            "passphrase": "GATE_PASSPHRASE",
        },
    }
    VENUE_LABELS = {"weex": "WEEX", "gate": "Gate"}
    VENUE_HELP_URLS = {
        "weex": "https://weex.com/",
        "gate": "https://www.gateport.business/docs/developers/apiv4/zh_CN/",
    }

    def _credential_spec(self, venue: str | None = None) -> dict:
        """返回某个交易所的凭据命名空间和测试用配置。

        active=True 表示它正是当前引擎的交易交易所，保存后需要热重建 broker；
        active=False 表示只保存/测试该交易所，绝不改动当前交易连接。
        """
        active_ex = self.cfg.exchange
        active_id = str(active_ex.id or "").strip().lower()
        vid = str(venue or active_id).strip().lower()
        if not vid:
            raise ValueError("必须指定交易所")
        if vid == active_id:
            return {
                "id": active_id,
                "label": self.VENUE_LABELS.get(active_id, active_id.upper()),
                "active": True,
                "cfg": active_ex,
                "mapping": {
                    "api_key": active_ex.api_key_env,
                    "api_secret": active_ex.api_secret_env,
                    "passphrase": active_ex.passphrase_env,
                },
                "help_url": self.VENUE_HELP_URLS.get(active_id, ""),
            }
        if vid not in self.VENUE_KEY_FIELDS:
            raise ValueError(f"暂不支持独立接入交易所 {vid}")
        if vid == "gate":
            cfg = replace(
                active_ex,
                id="gate",
                api_key_env=self.VENUE_KEY_FIELDS["gate"]["api_key"],
                api_secret_env=self.VENUE_KEY_FIELDS["gate"]["api_secret"],
                passphrase_env=self.VENUE_KEY_FIELDS["gate"]["passphrase"],
                base_url="",
                sandbox=False,
                proxy="direct",
            )
        else:
            cfg = ExchangeCfg(
                id=vid,
                symbol=active_ex.symbol,
                market_type=active_ex.market_type,
                api_key_env=self.VENUE_KEY_FIELDS[vid]["api_key"],
                api_secret_env=self.VENUE_KEY_FIELDS[vid]["api_secret"],
                passphrase_env=self.VENUE_KEY_FIELDS[vid]["passphrase"],
            )
        return {
            "id": vid,
            "label": self.VENUE_LABELS.get(vid, vid.upper()),
            "active": False,
            "cfg": cfg,
            "mapping": dict(self.VENUE_KEY_FIELDS[vid]),
            "help_url": self.VENUE_HELP_URLS.get(vid, ""),
        }

    def exchange_credentials(self, venue: str | None = None) -> dict:
        """交易所接入弹窗的数据源。

        三件事必须各自独立说清楚，否则用户会对着页面瞎猜：
          1. 配没配（set）
          2. 打码成什么（masked，只给首尾 4 位）
          3. 从哪读到的（source: env=进程里已有 / file=只在 .env 里 / 空=没配）
        """
        spec = self._credential_spec(venue)
        ex = spec["cfg"]
        mapping = spec["mapping"]
        keys = list(mapping.values())
        st = keystore.status(self._env_path(), keys) if keys else {}
        return {
            "ok": True,
            "id": spec["id"],
            "label": spec["label"],
            "active": spec["active"],
            "symbol": ex.symbol,
            "sandbox": bool(getattr(ex, "sandbox", True)) if spec["active"] else False,
            "env": self._env_kind() if spec["active"] else "live",
            "base_url": (getattr(self.broker, "base", "") if spec["active"] else "") or ex.base_url,
            "source": self.source if spec["active"] else "saved",
            "help_url": spec["help_url"],
            "fields": [
                {
                    "name": "api_key",
                    "label": "API Key",
                    "env": mapping["api_key"],
                    "required": True,
                    **st.get(mapping["api_key"], {}),
                },
                {
                    "name": "api_secret",
                    "label": "Secret Key",
                    "env": mapping["api_secret"],
                    "required": True,
                    **st.get(mapping["api_secret"], {}),
                },
                {
                    "name": "passphrase",
                    "label": "Passphrase",
                    "hint": (
                        "创建 Key 时自己设的口令，只支持字母数字"
                        if spec["id"] == "weex"
                        else "Gate 通常不需要 Passphrase，可留空"
                    ),
                    "env": mapping["passphrase"],
                    "required": spec["id"] == "weex",
                    **st.get(mapping["passphrase"], {}),
                },
            ],
            "env_path": str(self._env_path()),
        }

    def _env_path(self) -> Path:
        """密钥文件位置。跟着 state_file 走，保证和进程的工作根一致。

        不写死 ".env"：测试和 demo 会在临时目录里跑，写到项目根的 .env
        等于污染开发者本机的真实密钥。
        """
        p = getattr(self, "_env_file", None)
        if p:
            return Path(p)
        st = Path(self.cfg.runtime.state_file)
        return st.parent / ".env" if str(st.parent) not in ("", ".") else Path(".env")

    def set_exchange_credentials(self, payload: dict) -> dict:
        """按交易所保存凭据；只有当前交易交易所才热重建 broker。

        空字符串表示「清除该项」。非当前交易所（例如 WEEX 交易时的 Gate）
        使用独立环境变量，保存后不会碰当前 broker，从根上避免串 Key。
        """
        spec = self._credential_spec(payload.get("venue"))
        ex = spec["cfg"]
        mapping = spec["mapping"]
        env_path = self._env_path()
        updates: dict[str, str] = {}
        for field_name, env_name in mapping.items():
            if field_name not in payload:
                continue
            val = str(payload.get(field_name) or "").strip()
            # 前端把打码值原样回传是很常见的（用户没动那个框）——
            # 带着 * 的值绝不能当成新密钥写进去。
            if "*" in val or "…" in val:
                continue
            updates[env_name] = val

        if not updates:
            return {
                "ok": True, "changed": [], "rebuilt": False,
                "venue": spec["id"], "active": spec["active"],
                "message": "没有任何字段变化（打码值不会覆盖已保存的密钥）",
                "credentials": self.exchange_credentials(spec["id"]),
            }

        before = {name: os.environ.get(name, "") for name in mapping.values()}
        keystore.write_env(env_path, updates)
        keystore.apply_env(updates)

        # 非当前交易所只落盘，不重建当前交易连接。
        if not spec["active"]:
            return {
                "ok": True,
                "changed": sorted(k for k, v in updates.items() if v),
                "cleared": sorted(k for k, v in updates.items() if not v),
                "rebuilt": False,
                "venue": spec["id"],
                "active": False,
                "env_path": str(env_path),
                "message": (
                    f"{spec['label']} API 密钥已独立保存，未改变当前 "
                    f"{self.VENUE_LABELS.get(str(self.cfg.exchange.id).lower(), self.cfg.exchange.id)} 交易连接"
                ),
                "credentials": self.exchange_credentials(spec["id"]),
            }

        has_all = bool(ex.api_key) and bool(ex.api_secret) and (
            bool(ex.passphrase) or ex.id.lower() != "weex"
        )
        if not has_all:
            return {
                "ok": True,
                "changed": sorted(k for k, v in updates.items() if v),
                "cleared": sorted(k for k, v in updates.items() if not v),
                "rebuilt": False,
                "venue": spec["id"],
                "active": True,
                "env_path": str(env_path),
                "message": "已保存到 .env，但密钥不全，暂不重建连接（补齐后自动生效）",
                "credentials": self.exchange_credentials(spec["id"]),
            }

        try:
            env = self._env_kind()
            self._rebuild_broker(env)
        except Exception as exc:  # noqa: BLE001
            # 回滚：把环境变量和文件都恢复原状，让旧 key 继续能用
            keystore.write_env(env_path, before)
            keystore.apply_env(before)
            log.exception("用新凭据重建交易所连接失败，已回滚")
            raise BrokerError(PERMANENT, f"新密钥无法连接：{exc}") from exc

        self.alert(
            "warn" if not self.cfg.runtime.dry_run else "info",
            f"{spec['label']} API 密钥已更新并重连成功"
            f"（{getattr(self.broker, 'base', '')}）。"
            + ("" if self.cfg.runtime.dry_run else "注意：当前 dry_run 已关闭"),
        )
        return {
            "ok": True,
            "changed": sorted(k for k, v in updates.items() if v),
            "cleared": sorted(k for k, v in updates.items() if not v),
            "rebuilt": True,
            "venue": spec["id"],
            "active": True,
            "env_path": str(env_path),
            "message": "密钥已保存，连接已重建",
            "env": self._env_kind(),
            "base": getattr(self.broker, "base", ""),
            "credentials": self.exchange_credentials(spec["id"]),
        }

    def test_exchange_connection(self, payload: dict | None = None) -> dict:
        """用指定交易所的当前或临时凭据测试，绝不串用另一家的 Key。"""
        t0 = time.time()
        payload = payload or {}
        spec = self._credential_spec(payload.get("venue"))
        ex = spec["cfg"]
        label = spec["label"]
        mapping = {
            "api_key": "api_key_env",
            "api_secret": "api_secret_env",
            "passphrase": "passphrase_env",
        }
        temp_env: list[str] = []
        broker = self.broker if spec["active"] else None
        test_env = (
            self._env_kind() if spec["active"] else "live"
        )
        if "sandbox" in payload:
            test_env = "sim" if bool(payload.get("sandbox")) else "live"
        try:
            updates = {
                name: str(payload.get(name) or "").strip()
                for name in mapping
                if payload.get(name) and "*" not in str(payload.get(name)) and "…" not in str(payload.get(name))
            }
            if updates or not spec["active"]:
                # 用独立临时键，避免后台 tick 在测试期间读到半套新凭据。
                test_ex = replace(ex, sandbox=(test_env == "sim"))
                for name, val in updates.items():
                    tmp = f"__TQ_TEST_{spec['id'].upper()}_{name.upper()}_{os.getpid()}_{id(payload)}"
                    os.environ[tmp] = val
                    temp_env.append(tmp)
                    setattr(test_ex, mapping[name], tmp)
                if not (test_ex.api_key and test_ex.api_secret and (
                    test_ex.passphrase or test_ex.id.lower() != "weex"
                )):
                    return {
                        "ok": False,
                        "latency_ms": int((time.time() - t0) * 1000),
                        "error": (
                            f"请先填满 {label} 的 API Key、Secret Key"
                            + (" 和 Passphrase" if test_ex.id.lower() == "weex" else "")
                        ),
                        "venue": spec["id"],
                        "active": spec["active"],
                        "env": test_env,
                    }
                broker = build_broker(test_ex)

            # urllib 的 timeout 只覆盖 socket 读写，DNS 解析/系统代理探测有时
            # 会拖得更久。这里再加一层硬超时，保证按钮最多 6 秒就出结果。
            box: dict[str, Any] = {}

            def _probe() -> None:
                try:
                    if hasattr(broker, "test_connection"):
                        box["detail"] = broker.test_connection()
                    else:
                        box["detail"] = broker.account_detail()
                except Exception as exc:  # noqa: BLE001
                    box["error"] = exc

            th = threading.Thread(target=_probe, daemon=True)
            th.start()
            th.join(6)
            if th.is_alive():
                return {
                    "ok": False,
                    "latency_ms": int((time.time() - t0) * 1000),
                    "error": f"{label} 连接测试超时（6 秒）。请检查网络、代理或 API 域名连通性。",
                    "venue": spec["id"],
                    "active": spec["active"],
                    "env": test_env,
                    "base": getattr(broker, "base", ""),
                }
            if "error" in box:
                raise box["error"]
            detail = box.get("detail")
            lat = int((time.time() - t0) * 1000)
            equity = None
            for k in ("equity", "total", "balance"):
                v = (detail or {}).get(k)
                if v is not None:
                    equity = v
                    break
            return {
                "ok": True, "latency_ms": lat, "equity": equity,
                "venue": spec["id"],
                "active": spec["active"],
                "env": test_env,
                "base": getattr(broker, "base", ""),
                "message": f"{label} 连接正常",
            }
        except Exception as exc:  # noqa: BLE001
            lat = int((time.time() - t0) * 1000)
            return {
                "ok": False, "latency_ms": lat,
                "error": str(exc),
                "venue": spec["id"],
                "active": spec["active"],
                "env": test_env,
                "base": getattr(broker, "base", ""),
            }
        finally:
            for name in temp_env:
                os.environ.pop(name, None)

    # ============================================================== AI 复核
    def ai_config(self) -> dict:
        """AI 弹窗的数据源：当前配置 + provider 预设 + 密钥状态。

        密钥只给打码值。手上有没有 key 和 key 是什么，是两件事 ——
        页面需要的只有前者。
        """
        cfg = ai_mod._cfg_from(getattr(self.cfg, "ai", None))
        res = cfg.resolved()
        key = ai_mod.api_key(cfg)
        st = keystore.status(self._env_path(), [cfg.api_key_env])
        return {
            "ok": True,
            "enabled": bool(cfg.enabled),
            "provider": cfg.provider,
            "base_url": res["base_url"],
            "model": res["model"],
            "label": res["label"],
            "api_key_env": cfg.api_key_env,
            "key_set": bool(key),
            "key_masked": keystore.mask(key),
            "timeout_sec": cfg.timeout_sec,
            "max_tokens": cfg.max_tokens,
            "temperature": cfg.temperature,
            # 快慢分级 + 本地节点（收口自 evotrader-v2，此处为唯一入口）
            "fast_model": getattr(cfg, "fast_model", ""),
            "reasoning_model": getattr(cfg, "reasoning_model", ""),
            "local_base_url": getattr(cfg, "local_base_url", ""),
            "local_model": getattr(cfg, "local_model", ""),
            "price_prompt_per_mtok": getattr(cfg, "price_prompt_per_mtok", 0.27),
            "price_completion_per_mtok": getattr(cfg, "price_completion_per_mtok", 1.10),
            # 累计成本快照（真实调用才计费；重启从 state 恢复）
            "usage": ai_mod.usage_stats(),
            "providers": [
                {
                    "id": pid,
                    "label": ai_mod.PROVIDERS[pid]["label"],
                    "base_url": ai_mod.PROVIDERS[pid]["base_url"],
                    "model": ai_mod.PROVIDERS[pid]["model"],
                    "models": ai_mod.PROVIDERS[pid]["models"],
                    "key_url": ai_mod.PROVIDERS[pid]["key_url"],
                }
                for pid in ai_mod.PROVIDER_ORDER
            ],
            "key_status": st.get(cfg.api_key_env, {}),
            "env_path": str(self._env_path()),
            # 本地推理节点熔断状态：只读探测 evotrader 的 sim.llm 模块。
            # 跨项目导入失败时返回 None（页面不显示），绝不影响控制台自身运行。
            "circuit": self._local_circuit_status(),
        }

    @staticmethod
    def _local_circuit_status() -> dict | None:
        """读取本地大模型端点熔断状态（只读）。取不到返回 None。"""
        try:
            import sys
            from pathlib import Path as _P
            root = _P(__file__).resolve().parents[2] / "evotrader-v2"
            if root.exists() and str(root) not in sys.path:
                sys.path.insert(0, str(root))
            from sim import llm as sim_llm  # type: ignore
            return sim_llm.circuit_status()
        except Exception:  # noqa: BLE001 - 熔断状态仅展示用，取不到就隐藏
            return None

    def set_ai_config(self, payload: dict) -> dict:
        """弹窗保存：改开关 / provider / base_url / model / key，立刻生效。

        落两处：
          * state.json —— 开关和选择（重启要能延续）
          * .env       —— 只有密钥走这里，绝不写进 state.json
            （state.json 会被 /api/state 整个返回给前端，密钥写进去等于公开）
        """
        cfg = ai_mod._cfg_from(getattr(self.cfg, "ai", None))
        # 深拷贝一份改，校验全过了才提交 —— 不存在写了一半的配置
        new = ai_mod.AIConfig(**{f: getattr(cfg, f) for f in ai_mod.AIConfig.__dataclass_fields__})

        if "enabled" in payload:
            new.enabled = bool(payload.get("enabled"))
        if "provider" in payload:
            p = str(payload.get("provider") or "").strip()
            if p not in ai_mod.PROVIDERS:
                raise ValueError(f"未知服务商 {p}，可选：{'/'.join(ai_mod.PROVIDER_ORDER)}")
            new.provider = p
            # 换 provider 时把自定义的 base_url / model 清掉，
            # 否则会带着上一家的端点去请求下一家，报 404 让人莫名其妙
            new.base_url = ""
            new.model = ""
        if "base_url" in payload:
            new.base_url = str(payload.get("base_url") or "").strip()
        if "model" in payload:
            new.model = str(payload.get("model") or "").strip()
        if "timeout_sec" in payload:
            try:
                new.timeout_sec = max(5, min(180, int(payload.get("timeout_sec"))))
            except (TypeError, ValueError):
                raise ValueError("timeout_sec 必须是 5~180 的整数") from None
        if "max_tokens" in payload:
            try:
                new.max_tokens = max(128, min(8000, int(payload.get("max_tokens"))))
            except (TypeError, ValueError):
                raise ValueError("max_tokens 必须是 128~8000 的整数") from None
        # 快慢分级 + 本地推理节点（收口自 evotrader-v2，改完热生效、无需重启）
        if "fast_model" in payload:
            new.fast_model = str(payload.get("fast_model") or "").strip()
        if "reasoning_model" in payload:
            new.reasoning_model = str(payload.get("reasoning_model") or "").strip()
        if "local_base_url" in payload:
            new.local_base_url = str(payload.get("local_base_url") or "").strip()
        if "local_model" in payload:
            new.local_model = str(payload.get("local_model") or "").strip()
        # 成本估算单价（每百万 token，USD）。只影响展示，不影响交易。
        for _pf, _pfield in (("price_prompt_per_mtok", "price_prompt_per_mtok"),
                             ("price_completion_per_mtok", "price_completion_per_mtok")):
            if _pf in payload:
                try:
                    setattr(new, _pfield, max(0.0, float(payload.get(_pf))))
                except (TypeError, ValueError):
                    raise ValueError(f"{_pf} 必须是非负数字") from None

        res = new.resolved()
        if new.enabled and not res["base_url"]:
            raise ValueError("启用 AI 复核必须填 base_url（自定义服务商需要完整端点）")

        # 密钥单独处理：不落 state.json
        env_path = self._env_path()
        raw_key = str(payload.get("api_key") or "").strip()
        key_changed = False
        if raw_key and "*" not in raw_key and "…" not in raw_key:
            keystore.write_env(env_path, {new.api_key_env: raw_key})
            keystore.apply_env({new.api_key_env: raw_key})
            key_changed = True
        elif payload.get("clear_key"):
            keystore.write_env(env_path, {new.api_key_env: ""})
            keystore.apply_env({new.api_key_env: ""})
            key_changed = True

        # 提交
        self.cfg.ai = new
        # 保存新 Key → 立即清除熔断冷却（新 Key 可能已修复鉴权）
        if key_changed:
            try:
                ai_mod.unlock_circuit()
            except Exception:  # noqa: BLE001
                pass
            try:
                import sys as _sys  # noqa: PLC0415
                # 推断 evotrader-v2 根：env 目录的上级（如 data/sim → 项目根）
                _env_dir = Path(self._env_path()).resolve()
                _evolve_root = _env_dir.parent.parent / "evotrader-v2"
                if not _evolve_root.exists():
                    _evolve_root = _env_dir.parent / "evotrader-v2"
                _evolve_path = str(_evolve_root)
                if _evolve_path not in _sys.path:
                    _sys.path.insert(0, _evolve_path)
                from evolve import llm as _evolve_llm  # noqa: PLC0415
                _evolve_llm.unlock_circuit()
            except Exception:  # noqa: BLE001
                pass
        with self._state_lock:
            # 保留 usage 累计子键（整体覆盖会把它冲掉，导致金额归零）
            _prev_ai = self.state.get("ai") or {}
            _usage = _prev_ai.get("usage") if isinstance(_prev_ai, dict) else None
            self.state["ai"] = {
                "enabled": new.enabled,
                "provider": new.provider,
                "base_url": new.base_url,
                "model": new.model,
                "timeout_sec": new.timeout_sec,
                "max_tokens": new.max_tokens,
                # 进化交易侧实时读取这几项（profile_sync），必须一起落盘
                "fast_model": new.fast_model,
                "reasoning_model": new.reasoning_model,
                "local_base_url": new.local_base_url,
                "local_model": new.local_model,
                "api_key_env": new.api_key_env,
                "price_prompt_per_mtok": new.price_prompt_per_mtok,
                "price_completion_per_mtok": new.price_completion_per_mtok,
            }
            if _usage is not None:
                self.state["ai"]["usage"] = _usage
            self._save_state()

        if new.enabled and not ai_mod.api_key(new):
            self.alert("warn", "AI 复核已开启，但还没有 API Key — 打分时会降级为纯规则评分")

        # 统一配置源广播：个人中心保存在线大模型配置后，best-effort 异步通知
        # 8777 把「模型与通用非红线配置」同步到 8787/8788 的 yaml ai 段与
        # evolve（主 LLM .11 + 在线兜底大模型）。绝不改写任何红线或 state.json，
        # 也绝不因广播失败影响本次保存结果。
        try:
            import threading as _th
            import urllib.request as _url
            _api_cfg = getattr(self.cfg, "api", None)
            _base = str(getattr(_api_cfg, "evolve_base_url", "") or
                        "http://192.168.1.101:8777").rstrip("/")

            def _broadcast():
                try:
                    req = _url.Request(_base + "/api/evolve/config_sync",
                                       data=b"{}",
                                       headers={"content-type": "application/json"},
                                       method="POST")
                    with _url.urlopen(req, timeout=10) as r:
                        r.read()
                except Exception as exc:  # noqa: BLE001
                    log.warning("统一配置广播到 evolve 失败（不影响保存）：%s", exc)

            _th.Thread(target=_broadcast, name="ai-config-broadcast",
                       daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
        return {
            "ok": True,
            "key_changed": key_changed,
            "config": self.ai_config(),
            "message": "AI 配置已保存",
        }

    def test_ai_connection(self, payload: dict | None = None) -> dict:
        """连通性测试。允许带临时参数（还没保存就想先试一下）。"""
        cfg = ai_mod._cfg_from(getattr(self.cfg, "ai", None))
        live = ai_mod.AIConfig(**{f: getattr(cfg, f) for f in ai_mod.AIConfig.__dataclass_fields__})
        body = payload or {}
        if body.get("provider") and body["provider"] in ai_mod.PROVIDERS:
            live.provider = str(body["provider"])
            live.base_url = ""
            live.model = ""
        if body.get("base_url"):
            live.base_url = str(body["base_url"]).strip()
        if body.get("model"):
            live.model = str(body["model"]).strip()
        if body.get("timeout_sec"):
            try:
                live.timeout_sec = max(5, min(180, int(body["timeout_sec"])))
            except (TypeError, ValueError):
                pass

        res = ai_mod.test_connection(live)
        # 测试成功且开关没开，顺手提示一句：配置对了但没启用等于白配
        if res.get("ok") and not cfg.enabled:
            res["hint"] = "连接正常，但 AI 复核开关还是关的 — 打开后打分才会调用模型"
        return res

    def review_scores_ai(self, scores: list[dict], measure: dict | None = None) -> dict:
        """对打分结果做 AI 复核。任何异常都降级，绝不抛。"""
        try:
            return ai_mod.review(scores, getattr(self.cfg, "ai", None), measure)
        except Exception as exc:  # noqa: BLE001 - AI 挂了不能影响打分本身
            log.exception("AI 复核异常，降级为纯规则评分")
            return {
                "ok": False, "degraded": True, "review": None,
                "error": f"AI 复核异常：{exc}",
            }

    # ================================================================== QQ 官方机器人
    def qq_config(self) -> dict:
        cfg = getattr(self.cfg, "qq", None)
        if cfg is None:
            return {"ok": True, "enabled": False, "key_set": False, "push_targets": []}
        secret = cfg.secret
        st = keystore.status(self._env_path(), [cfg.app_secret_env]).get(cfg.app_secret_env, {})
        try:
            targets = qq_mod.parse_targets(cfg.push_targets)
        except ValueError:
            targets = []
        return {
            "ok": True,
            "enabled": bool(cfg.enabled),
            "app_id": cfg.app_id,
            "secret_set": bool(secret),
            "secret_masked": keystore.mask(secret),
            "admin_openids": cfg.admin_openids,
            "push_targets": cfg.push_targets,
            "targets": targets,
            "push_alerts": bool(cfg.push_alerts),
            "push_gate_news": bool(cfg.push_gate_news),
            "news_interval_sec": cfg.news_interval_sec,
            "agent_url": cfg.agent_url,
            "button_template_id": cfg.button_template_id,
            "enable_buttons": bool(cfg.enable_buttons),
            # 全量卡片化开关：所有消息统一走免模板 Markdown 卡片
            "all_messages_card": bool(getattr(cfg, "all_messages_card", True)),
            "owner_openids": cfg.owner_openids,
            "notify_live": cfg.notify_live,
            "notify_sim": cfg.notify_sim,
            "daily_report_hour": cfg.daily_report_hour,
            "confirm_ttl_sec": cfg.confirm_ttl_sec,
            "key_status": st,
            "env_path": str(self._env_path()),
            "docs_url": "https://bot.qq.com/",
        }

    def set_qq_config(self, payload: dict) -> dict:
        cfg = getattr(self.cfg, "qq", None)
        if cfg is None:
            raise ValueError("当前配置未启用 QQ 模块")
        new = replace(cfg)
        if "enabled" in payload:
            new.enabled = bool(payload.get("enabled"))
        if "app_id" in payload:
            new.app_id = str(payload.get("app_id") or "").strip()
        if "admin_openids" in payload:
            new.admin_openids = str(payload.get("admin_openids") or "").strip()
        if "push_targets" in payload:
            new.push_targets = str(payload.get("push_targets") or "").strip()
            qq_mod.parse_targets(new.push_targets)
        if "push_alerts" in payload:
            new.push_alerts = bool(payload.get("push_alerts"))
        if "push_gate_news" in payload:
            new.push_gate_news = bool(payload.get("push_gate_news"))
        if "news_interval_sec" in payload:
            try:
                new.news_interval_sec = max(60, min(3600, int(payload.get("news_interval_sec"))))
            except (TypeError, ValueError):
                raise ValueError("news_interval_sec 必须是 60~3600 的整数") from None
        if "agent_url" in payload:
            new.agent_url = str(payload.get("agent_url") or "").strip().rstrip("/")
        # ── 新字段：互动按钮 / 白名单 / 分级通知 / 二次确认 ──
        if "button_template_id" in payload:
            new.button_template_id = str(payload.get("button_template_id") or "").strip()
        if "enable_buttons" in payload:
            new.enable_buttons = bool(payload.get("enable_buttons"))
        if "all_messages_card" in payload:
            new.all_messages_card = bool(payload.get("all_messages_card"))
        if "owner_openids" in payload:
            new.owner_openids = str(payload.get("owner_openids") or "").strip()
        if "notify_live" in payload:
            new.notify_live = str(payload.get("notify_live") or "all").strip() or "all"
        if "notify_sim" in payload or "sim_notify_mode" in payload:
            new.notify_sim = str(
                payload.get("notify_sim", payload.get("sim_notify_mode")) or "").strip()
        if "daily_report_hour" in payload:
            try:
                new.daily_report_hour = max(0, min(23, int(payload.get("daily_report_hour"))))
            except (TypeError, ValueError):
                raise ValueError("daily_report_hour 必须是 0~23 的整数") from None
        if "confirm_ttl_sec" in payload:
            try:
                new.confirm_ttl_sec = max(5.0, min(300.0, float(payload.get("confirm_ttl_sec"))))
            except (TypeError, ValueError):
                raise ValueError("confirm_ttl_sec 必须是 5~300 的数字") from None
        if new.enabled and (not new.app_id or not (new.secret or str(payload.get("app_secret") or "").strip())):
            raise ValueError("启用 QQ 机器人必须填写 App ID 和 App Secret")

        raw_secret = str(payload.get("app_secret") or "").strip()
        key_changed = False
        if raw_secret and "*" not in raw_secret and "…" not in raw_secret:
            keystore.write_env(self._env_path(), {new.app_secret_env: raw_secret})
            keystore.apply_env({new.app_secret_env: raw_secret})
            key_changed = True
        elif payload.get("clear_secret"):
            keystore.write_env(self._env_path(), {new.app_secret_env: ""})
            keystore.apply_env({new.app_secret_env: ""})
            key_changed = True

        self.cfg.qq = new
        with self._state_lock:
            self.state["qq"] = {
                "enabled": new.enabled,
                "app_id": new.app_id,
                "admin_openids": new.admin_openids,
                "push_targets": new.push_targets,
                "push_alerts": new.push_alerts,
                "push_gate_news": new.push_gate_news,
                "news_interval_sec": new.news_interval_sec,
                "agent_url": new.agent_url,
                "button_template_id": new.button_template_id,
                "enable_buttons": new.enable_buttons,
                "all_messages_card": bool(getattr(new, "all_messages_card", True)),
                "owner_openids": new.owner_openids,
                "notify_live": new.notify_live,
                "notify_sim": new.notify_sim,
                "daily_report_hour": new.daily_report_hour,
                "confirm_ttl_sec": new.confirm_ttl_sec,
            }
            self._save_state()
        # 热重载：保存后立即拉起/重连 QQ 守护线程，无需 SSH 重启服务
        self._reload_qq_hot(new)
        if new.enabled:
            self.alert("info", "QQ 官方机器人已启用并已热重载（无需重启服务）")
        return {"ok": True, "key_changed": key_changed, "config": self.qq_config(),
                "message": "QQ 机器人配置已保存并已热重载"}

    def _reload_qq_hot(self, new_qq: Any) -> None:
        """个人中心保存 QQ 配置后热重载守护线程（无需 SSH 重启）。

        失败只告警，绝不影响交易主循环。
        """
        try:
            from .qq_service import ensure_qq_bot  # noqa: PLC0415
            ensure_qq_bot(self.cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("QQ 机器人热重载失败（配置已保存，重启服务后生效）：%s", exc)

    def test_qq_connection(self, payload: dict | None = None) -> dict:
        cfg = getattr(self.cfg, "qq", None)
        if cfg is None:
            return {"ok": False, "error": "当前配置未启用 QQ 模块"}
        body = payload or {}
        app_id = str(body.get("app_id") or cfg.app_id).strip()
        secret = str(body.get("app_secret") or "").strip()
        if "*" in secret or "…" in secret:
            secret = ""
        secret = secret or cfg.secret
        return qq_mod.QQClient(app_id, secret).test_connection()

    def fetch_news(self, source: str = "all", limit: int = 20) -> dict:
        try:
            # 传 broker：WEEX 公开新闻接口需签名（401 Invalid ACCESS_KEY），
            # broker._request 会带 ACCESS-KEY/SIGN；Gate 走公开公告 API 不需要。
            result = news_mod.fetch_news(source, max(1, min(int(limit), 50)),
                                         broker=self.broker)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "items": [], "error": str(exc)}
        with self._state_lock:
            seen = self.state.setdefault("news_seen", {})
            fresh = []
            for item in result.get("items") or []:
                key = f"{item.get('source')}:{item.get('id')}"
                if not seen.get(key):
                    fresh.append(item)
        result["fresh"] = fresh
        result["seen_count"] = len(seen)
        return result

    # ================================================================== 风险预算与手动开仓
    # ================================================================== 开仓门控状态
    def _entry_gate_status(self) -> dict:
        """汇总当前开新仓门控状态：是否可开、被谁阻断、当日限额消耗。

        用于风控页一眼看出：为什么不能开仓。所有阻断项都列出来，前端
        据此显示红绿灯。
        """
        blocked: list[dict] = []
        equity = float(self.state.get("last_equity") or 0)
        # 熔断
        if self._env_baseline().get("breaker_tripped"):
            blocked.append({
                "reason": "breaker",
                "label": "熔断触发",
                "detail": str(self._env_baseline().get("breaker_reason") or "回撤超限"),
            })
        # 总开关
        if not self.strategy_enabled:
            blocked.append({
                "reason": "master_switch_off",
                "label": "总开关已关闭",
                "detail": "在风控页顶部打开总开关即可恢复开仓",
            })
        # 每日亏损限额
        dll = float(getattr(self.cfg.risk, "daily_loss_limit", 0) or 0)
        today_net = 0.0
        if dll > 0:
            try:
                closed = self._env_closed()
                dms, _, _ = pnl_mod.day_window()
                stt = tradelog.summarize(closed, day_start_ms=dms)
                today_net = float(stt.get("today_net") or 0)
                if today_net <= -dll:
                    blocked.append({
                        "reason": "daily_loss_limit",
                        "label": "每日亏损限额",
                        "detail": f"今日已实现 {today_net:.2f} ≤ -{dll:.2f}，跨天后自动复位（北京时间 00:00）",
                    })
            except Exception as exc:  # noqa: BLE001
                log.warning("entry_gate 限额计算失败：%s", exc)
        return {
            "can_open": not blocked,
            "blocked": blocked,
            "daily_loss_limit": dll,
            "today_net": round(today_net, 2),
            "today_loss_used": round(max(0.0, min(-today_net, dll)) if dll > 0 else 0.0, 2),
            "today_loss_budget": dll,
        }

    def get_risk_rules(self) -> dict:
        """返回当前风控规则（供风控中心页面展示/编辑）。"""
        cfg = getattr(self, "cfg", None)
        r = getattr(cfg, "risk", None)
        if r is None:
            return {"ok": False, "error": "risk cfg unavailable"}
        # ── 开仓门控：合并 master_switch + daily_loss_limit + 熔断，让前端能取
        # 到「此刻是否还能开新仓」的单一视图，避免 slots[].last_reason 是 stale 的
        # 昨日拒绝原因、而实际已放行的歧义状态。
        gate = self._entry_gate_status()
        # 暴露当前环境 + sim_risk_bypass 状态，让前端能感知
        # "当前是模拟盘且已绕过风控"，避免用户以为风控不可见/不生效。
        _cur_env = self._env_kind()
        _bypass = self._sim_risk_bypass()
        return {
            "ok": True,
            "master_switch": bool(self.strategy_enabled),
            "entry_gate": gate,
            "env": _cur_env,
            "sim_risk_bypass": bool(_bypass),
            "risk_effective": not _bypass,  # 模拟盘绕过时为 False，提示前端"风控未生效"
            "auto_close_enabled": bool(getattr(r, "auto_close_enabled", True)),
            "rules": [
                {"key": "max_risk_per_trade", "name": "单笔风险上限", "desc": "单笔最大亏损 / 总权益", "value": float(getattr(r, "max_risk_per_trade", 0)), "unit": "ratio", "enabled": True},
                {"key": "max_margin_pct", "name": "单仓保证金上限", "desc": "单仓占用保证金 / 总权益", "value": float(getattr(r, "max_margin_pct", 0)), "unit": "ratio", "enabled": True},
                {"key": "max_daily_drawdown", "name": "日回撤熔断线", "desc": "当日回撤达此比例停止开仓", "value": float(getattr(r, "max_daily_drawdown", 0)), "unit": "ratio", "enabled": True},
                {"key": "max_open_positions", "name": "最大同时持仓", "desc": "并发持仓上限", "value": int(getattr(r, "max_open_positions", 0)), "unit": "int", "enabled": True},
                {"key": "max_leverage", "name": "最大杠杆", "desc": "允许的最高杠杆倍数（1~400，WEEX 支持到 400x）", "value": int(getattr(r, "max_leverage", 0)), "unit": "int", "enabled": True},
                {"key": "min_stop_pct", "name": "最小止损", "desc": "止损离场价最小距离", "value": float(getattr(r, "min_stop_pct", 0)), "unit": "ratio", "enabled": True},
                {"key": "max_stop_pct", "name": "最大止损", "desc": "止损离场价最大距离", "value": float(getattr(r, "max_stop_pct", 0)), "unit": "ratio", "enabled": True},
                {"key": "signal_cooldown_sec", "name": "信号冷却", "desc": "同方向信号间隔秒数", "value": int(getattr(r, "signal_cooldown_sec", 0)), "unit": "sec", "enabled": True},
                {"key": "daily_loss_limit", "name": "每日亏损限额", "desc": "当日已实现净亏损达此值停止开新仓(0=不限)", "value": float(getattr(r, "daily_loss_limit", 0)), "unit": "usdt", "enabled": float(getattr(r, "daily_loss_limit", 0)) > 0},
                {"key": "take_profit_roi", "name": "止盈档位", "desc": "持仓收益率达到设定值就自动平仓对应比例", "value": list(getattr(r, "take_profit_roi", []) or []), "unit": "roi", "enabled": bool(getattr(r, "take_profit_roi", None))},
                {"key": "trailing_stop_enabled", "name": "追踪止损", "desc": "浮盈后跟随价格上移保护单", "value": bool(getattr(r, "trailing_stop_enabled", False)), "unit": "bool", "enabled": bool(getattr(r, "trailing_stop_enabled", False))},
                {"key": "trailing_stop_pct", "name": "追踪回撤", "desc": "价格从峰值回撤此比例触发", "value": float(getattr(r, "trailing_stop_pct", 0)), "unit": "ratio", "enabled": bool(getattr(r, "trailing_stop_enabled", False))},
                {"key": "trail_activate_pct", "name": "追踪激活", "desc": "浮盈达此比例才启动追踪", "value": float(getattr(r, "trail_activate_pct", 0)), "unit": "ratio", "enabled": bool(getattr(r, "trailing_stop_enabled", False))},
            ],
        }

    def set_risk_rules(self, payload: dict) -> dict:
        """在线修改风控规则：写回 config.yaml + 热更新内存 cfg.risk。"""
        import yaml
        cfg = getattr(self, "cfg", None)
        r = getattr(cfg, "risk", None)
        if r is None:
            return {"ok": False, "error": "risk cfg unavailable"}
        changes = payload.get("rules") or []
        if isinstance(payload.get("key"), str):
            changes = [payload]
        allowed = {"max_risk_per_trade","max_margin_pct","max_daily_drawdown","max_open_positions",
                   "max_leverage","min_stop_pct","max_stop_pct","signal_cooldown_sec",
                   "daily_loss_limit","take_profit_roi","trailing_stop_enabled",
                   "trailing_stop_pct","trail_activate_pct",
                   # 底层硬风控（改动后需重建 broker 才生效，见 set_risk_rules 末尾）
                   "max_notional_usdt","max_daily_drawdown_usdt"}
        applied = []
        # 总开关单独处理（走 set_strategy_enabled 通道，带告警）
        for ch in changes:
            if str(ch.get("key") or "") != "master_switch":
                continue
            val = bool(ch.get("value"))
            self.set_strategy_enabled(val, "风控页总开关")
            applied.append({"key": "master_switch", "value": val})
        for ch in changes:
            key = str(ch.get("key") or "")
            if key == "auto_close_enabled":
                val = bool(ch.get("value"))
                setattr(r, "auto_close_enabled", val)
                applied.append({"key": key, "value": val})
                self.alert(
                    "warn",
                    f"策略自动市价平仓已{'开启' if val else '停用'}（动态止盈/追踪止损"
                    f"{'恢复' if val else '暂停'}，已有止损/保护单仍挂在交易所）",
                )
                continue
            if key not in allowed:
                continue
            val = ch.get("value")
            if key == "take_profit_roi":
                # 严格校验：每档 pct>0、0<close<=1，丢弃非法档位，防 nan 破坏止盈
                cleaned_roi = []
                for step in (val or []):
                    if not isinstance(step, dict):
                        continue
                    try:
                        _pct = float(step.get("pct") or 0)
                        _close = float(step.get("close") or 0)
                    except (TypeError, ValueError):
                        continue
                    if not (_pct > 0) or not (0 < _close <= 1.0):
                        continue
                    cleaned_roi.append({"pct": _pct, "close": _close})
                val = cleaned_roi
            elif key in ("max_open_positions","max_leverage","signal_cooldown_sec"):
                val = int(val)
                # 联动：改 max_leverage 时同步调整 default_leverage 到该档推荐值，
                # 避免出现 max_leverage < default_leverage 导致开仓被拒。
                if key == "max_leverage":
                    tier_map = [(3, 2), (10, 5), (25, 20), (50, 30), (125, 100), (400, 200)]
                    for tier_max, default_rec in tier_map:
                        if val <= tier_max:
                            self.cfg.exchange.default_leverage = default_rec
                            # 同时更新 config 文件的 default_leverage
                            try:
                                import yaml as _yaml
                                _cfg_path = getattr(self.cfg, "_config_path", "/etc/trade-agent/config.yaml")
                                with open(_cfg_path, encoding="utf-8") as f:
                                    _doc = _yaml.safe_load(f) or {}
                                _doc.setdefault("exchange", {})["default_leverage"] = default_rec
                                with open(_cfg_path, "w", encoding="utf-8") as f:
                                    _yaml.safe_dump(_doc, f, allow_unicode=True, sort_keys=False)
                            except Exception as _lev_exc:
                                log.warning("联动 default_leverage 写配置失败：%s", _lev_exc)
                            break
            elif key == "trailing_stop_enabled":
                val = bool(val)
            else:
                val = float(val)
            setattr(r, key, val)
            applied.append({"key": key, "value": val})
        # 持久化到 config.yaml
        cfg_path = getattr(self.cfg, "_config_path", "/etc/trade-agent/config.yaml")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
            risk_doc = doc.setdefault("risk", {})
            for a in applied:
                risk_doc[a["key"]] = a["value"]
            with open(cfg_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False)
            self.alert("info", f"风控规则已更新：{', '.join(a['key'] for a in applied)}")
        except Exception as exc:
            return {"ok": False, "error": f"persist failed: {exc}", "applied": applied}
        # 护栏阈值（max_notional_usdt / max_daily_drawdown_usdt / max_leverage）
        # 是 broker 侧的只读快照：改了配置必须重建护栏才生效，
        # 否则页面显示「已更新」而实际仍按旧阈值放行 —— 这是最坏的假安全感。
        if any(a["key"] in ("max_notional_usdt", "max_daily_drawdown_usdt",
                            "max_leverage") for a in applied):
            self._refresh_guard()
        return {"ok": True, "applied": applied, "rules": self.get_risk_rules()["rules"]}

    def _refresh_guard(self) -> None:
        """按最新 risk 配置重建护栏（保留熔断状态，不清标志）。"""
        old = getattr(self.broker, "risk_guard", None)
        env = "sim" if getattr(self.cfg.exchange, "sandbox", True) else "live"
        state_path = (self.state_path.parent / f"hard_risk_{env}.json"
                      if self.state_path is not None else None)
        try:
            guard = hardrisk.guard_from_config(
                self.cfg.risk, state_path=state_path,
                notifier=lambda text: self.alert("error", text))
            # 阈值变了不代表熔断该解除：把旧标志带过来，避免「改配置顺手绕过熔断」
            if old is not None and old.tripped:
                guard._status.tripped = True
                guard._status.reason = old._status.reason
                guard._status.tripped_at = old._status.tripped_at
                guard._status.day_key = old._status.day_key
                guard._status.day_start_equity = old._status.day_start_equity
                guard._save_state()
            self.broker.attach_guard(guard)
            log.info("底层硬风控阈值已刷新：名义额上限=%s 日亏损上限=%s",
                     guard.max_notional_usdt, guard.max_daily_drawdown_usdt)
        except Exception as exc:  # noqa: BLE001 - 刷新失败保留旧护栏（旧阈值仍生效）
            log.error("刷新底层硬风控阈值失败（继续沿用旧阈值）：%s", exc)

    def risk_budget(self) -> dict:
        equity = float(self.state.get("last_equity") or 0)
        amount = self.state.get("risk_budget_override")
        pct = self.cfg.portfolio.max_total_risk
        if amount is not None:
            try:
                amount = float(amount)
                pct = amount / equity if equity > 0 else 0.0
            except (TypeError, ValueError):
                amount = None
        if amount is None:
            amount = equity * pct if equity > 0 else 0.0
        return {"ok": True, "amount": round(amount, 2), "pct": round(pct, 6),
                "equity": round(equity, 2), "overridden": self.state.get("risk_budget_override") is not None,
                "max_pct": self.cfg.portfolio.max_total_risk}

    def set_risk_budget(self, amount: float) -> dict:
        value = float(amount)
        equity = float(self.state.get("last_equity") or 0)
        if equity <= 0:
            raise ValueError("当前权益为 0，暂不能设置金额预算")
        if not (0 < value <= equity * 0.20):
            raise ValueError(f"风险预算必须大于 0 且不超过当前权益的 20%（{equity * 0.20:.2f} USDT）")
        with self._state_lock:
            self.state["risk_budget_override"] = round(value, 2)
            self._save_state()
        self.alert("warn", f"组合风险预算已设为 {value:.2f} USDT（权益的 {value / equity:.2%}）")
        return self.risk_budget()

    def open_manual(self, slot_id: str, side: str, risk_amount: float | None = None) -> dict:
        slot = self._require_slot(slot_id)
        direction = str(side or "").lower()
        if direction not in ("long", "short"):
            raise ValueError("side 必须是 long 或 short")
        equity = float(self._call_with_backoff(self.broker.equity) or 0)
        positions = list(self._call_with_backoff(self.broker.positions) or [])
        temp = replace(slot)
        if risk_amount is not None:
            if equity <= 0:
                raise ValueError("当前权益为 0，暂不能指定风险金额")
            temp.risk_pct = float(risk_amount) / equity
            if not (RISK_BOUNDS[0] <= temp.risk_pct <= RISK_BOUNDS[1]):
                raise ValueError(f"单笔风险金额必须在 {equity * RISK_BOUNDS[0]:.2f}~"
                                 f"{equity * RISK_BOUNDS[1]:.2f} USDT 之间")
        sig = Signal(slot.symbol, direction, slot.cfg.stop_pct,
                     f"QQ/手动开仓 {direction.upper()}")
        before = (slot.entries, slot.last_signal_at, slot.last_reason, slot.rejects)
        self._execute_entry(temp, sig, equity, positions)
        slot.entries, slot.last_signal_at, slot.last_reason, slot.rejects = before
        # _execute_entry 在副本上累计统计，拷回有效变化，保持原槽位对象身份。
        slot.entries = max(slot.entries, temp.entries)
        slot.last_signal_at = temp.last_signal_at or slot.last_signal_at
        slot.last_reason = temp.last_reason or slot.last_reason
        slot.rejects = max(slot.rejects, temp.rejects)
        rec = self._open_positions_rec().get(slot.id)
        if self.cfg.runtime.dry_run:
            return {"ok": True, "dry_run": True, "message": temp.last_reason or "DRY-RUN 开仓计划已生成"}
        if rec:
            return {"ok": True, "dry_run": False, "position": rec,
                    "message": f"已开仓 {rec['side']} {rec['qty']} @ {rec['entry']}"}
        return {"ok": False, "dry_run": False, "message": temp.last_reason or "开仓未执行，请查看告警"}

    # ================================================================== 槽位
    def _build_slots(self, cfg: Config) -> list[Slot]:
        """从配置 + 持久化覆盖值构建槽位。持久化优先，配置兜底。"""
        saved = self.state.get("slots") or {}
        legacy = self.state.get("strategy") or {}
        out: list[Slot] = []

        for idx, sc in enumerate(cfg.slots):
            over = saved.get(sc.id)
            if over is None and idx == 0 and legacy and not saved:
                over = legacy            # 单策略时代的旧状态迁到第一个槽位
            merged = self._merge_slot_cfg(sc, over or {})
            slot = Slot(
                id=sc.id,
                symbol=sc.symbol or cfg.exchange.symbol,
                cfg=merged,
                enabled=self._pick_bool(over, "enabled", sc.enabled),
                risk_pct=self._pick_risk(over, sc.risk_pct),
                # 资产类别解析优先级：slot 覆盖 > exchange 默认 > crypto。
                # 只在构建时从配置读一次，不从旧 state 推断。
                asset_class=(
                    str(getattr(sc, "asset_class", "") or "").strip().lower()
                    or str(getattr(cfg.exchange, "asset_class", "") or "").strip().lower()
                    or "crypto"
                ),
            )
            # P0 安全策略：非 crypto 槽位强制停用 —— "能区分"先于"能交易"。
            # 不会被 state 里的旧 enabled 自动打开（asset_class 只从配置读）。
            if slot.asset_class != "crypto":
                slot.enabled = False
                log.warning(
                    "槽位 %s 的 asset_class=%s 暂不支持交易，已强制停用（P0 仅 crypto 可交易）",
                    slot.id, slot.asset_class,
                )
            slot.strategy = self._instantiate(slot)
            out.append(slot)

        # 同标的自相残杀在这里拦住：后出现的槽位强制停用
        # am_factor 是多合约动态监控策略（slot.symbol 仅占位，实际标的由 monitor_index.json 决定），
        # 不参与同标的冲突检测 —— 否则会和固定单标的槽位（如 trend-btc）撞车而被误停用。
        # 复合键用 (asset_class, slot.key)：同标的不同资产类别不冲突。
        seen: dict[tuple[str, str], str] = {}
        for slot in out:
            _is_multi = getattr(slot, "cfg", None) is not None and slot.cfg.name == "am_factor"
            _ckey = (slot.asset_class, slot.key)
            if _ckey in seen and not _is_multi:
                slot.enabled = False
                log.warning(
                    "槽位 %s 与 %s 使用同一资产类别+标的 %s/%s，已强制停用（单向持仓模式下会互相平仓）",
                    slot.id, seen[_ckey], slot.asset_class, slot.symbol,
                )
                continue
            seen[_ckey] = slot.id
        return out

    @staticmethod
    def _pick_bool(over: dict | None, key: str, default: bool) -> bool:
        if over and key in over:
            return bool(over[key])
        return default

    def _pick_risk(self, over: dict | None, default: float) -> float:
        base = default or self.cfg.portfolio.default_slot_risk
        if over and over.get("risk_pct") not in (None, ""):
            try:
                v = float(over["risk_pct"])
                if RISK_BOUNDS[0] <= v <= RISK_BOUNDS[1]:
                    return v
            except (TypeError, ValueError):
                pass
        lo, hi = RISK_BOUNDS
        return min(max(float(base), lo), hi)

    def _merge_slot_cfg(self, sc: SlotCfg, over: dict) -> StrategyCfg:
        """配置 → 持久化覆盖 → 校验兜底。非法持久化值一律丢弃，不让进程起不来。"""
        base = sc.strategy
        name = str(over.get("name") or base.name)
        try:
            spec = spec_of(name)
        except ValueError:
            log.warning("槽位 %s 的持久化策略 %s 已不在策略库，回退到 %s", sc.id, name, base.name)
            spec = spec_of(base.name)
            name = base.name

        tf = str(over.get("timeframe") or base.timeframe or self.cfg.runtime.bar_timeframe)
        if tf not in TIMEFRAMES:
            tf = self.cfg.runtime.bar_timeframe if self.cfg.runtime.bar_timeframe in TIMEFRAMES else "1m"

        stop = base.stop_pct
        if over.get("stop_pct") not in (None, ""):
            try:
                v = float(over["stop_pct"])
                if STOP_BOUNDS[0] <= v <= STOP_BOUNDS[1]:
                    stop = v
            except (TypeError, ValueError):
                pass

        known = {p.key: p for p in spec.params}
        raw = {k: v for k, v in over.items() if k in known}       # 旧扁平格式
        raw.update(over.get("params") or {})                       # 当前格式优先
        params = dict(spec.defaults)
        for key, value in raw.items():
            try:
                params[key] = known[key].cast(value)
            except ValueError:
                log.warning("槽位 %s 忽略非法持久化参数 %s=%r", sc.id, key, value)
        # R 退出参数：持久化值优先，缺失回落 yaml；非法值一律丢弃。
        exit_profile = str(over.get("exit_profile") if over.get("exit_profile") is not None
                           else (base.exit_profile or ""))
        tp_r = base.tp_r
        if "tp_r" in over and isinstance(over.get("tp_r"), list):
            tp_r = self._parse_tp_r(over.get("tp_r"))
        return StrategyCfg(
            name=name, timeframe=tf, stop_pct=stop, params=params, tp_roi=over.get("tp_roi"),
            exit_profile=exit_profile,
            tp_r=tp_r,
            be_at_r=self._pick_opt_float(over, "be_at_r", base.be_at_r),
            trail_atr_mult=self._pick_opt_float(over, "trail_atr_mult", base.trail_atr_mult),
            trail_activate_r=self._pick_opt_float(over, "trail_activate_r", base.trail_activate_r),
        )

    @staticmethod
    def _pick_opt_float(over: dict | None, key: str, default: float | None) -> float | None:
        if over and key in over and over.get(key) not in (None, ""):
            try:
                return float(over[key])
            except (TypeError, ValueError):
                log.warning("忽略非法退出参数 %s=%r", key, over.get(key))
        return default

    @staticmethod
    def _parse_tp_r(raw) -> list[dict] | None:
        """解析 R 分档。None=未配置；[]=显式关闭；list=合法档位升序。"""
        if not isinstance(raw, list):
            return None
        out: list[dict] = []
        for s in raw:
            if not isinstance(s, dict):
                continue
            try:
                r = float(s.get("r") or 0)
                close = float(s.get("close") or 0)
            except (TypeError, ValueError):
                continue
            if r > 0 and 0 < close <= 1.0:
                out.append({"r": r, "close": close})
        out.sort(key=lambda x: x["r"])
        return out

    def _instantiate(self, slot: Slot) -> Any:
        try:
            return build_strategy(slot.cfg)
        except ValueError as exc:
            log.warning("槽位 %s 策略初始化失败，回退默认参数：%s", slot.id, exc)
            slot.cfg.params = dict(spec_of(slot.cfg.name).defaults)
            return build_strategy(slot.cfg)

    def slot_by_id(self, slot_id: str) -> Slot | None:
        return next((s for s in self.slots if s.id == slot_id), None)

    def _slot_of_symbol(self, symbol: str) -> Slot | None:
        """按归一化币种找槽位。

        全平（close_all）是直接遍历交易所持仓的，拿到的是原始 symbol
        （BTCUSDT），而账本用槽位 id 索引。没有这个反查，全平就归档不了 ——
        而全平恰恰是用户最想看到「这一把一共亏了多少」的操作。
        """
        k = sym_key(symbol)
        return next((s for s in self.slots if s.key == k), None)


    def _require_slot(self, slot_id: str) -> Slot:
        slot = self.slot_by_id(slot_id)
        if slot is None:
            raise ValueError(f"没有槽位 {slot_id}，现有：{', '.join(s.id for s in self.slots)}")
        return slot

    def _persist_slots(self) -> None:
        with self._state_lock:
            self.state["slots"] = {
                s.id: {
                    "name": s.cfg.name,
                    "timeframe": s.cfg.timeframe,
                    "stop_pct": s.cfg.stop_pct,
                    "params": s.cfg.params,
                    "enabled": s.enabled,
                    "risk_pct": s.risk_pct,
                    "tp_roi": s.cfg.tp_roi,
                    "exit_profile": s.cfg.exit_profile,
                    "tp_r": s.cfg.tp_r,
                    "be_at_r": s.cfg.be_at_r,
                    "trail_atr_mult": s.cfg.trail_atr_mult,
                    "trail_activate_r": s.cfg.trail_activate_r,
                }
                for s in self.slots
            }
            self._save_state()

    def slot_dict(self, slot: Slot) -> dict:
        spec = spec_of(slot.cfg.name)
        rec = self._open_positions_rec().get(slot.id) or {}
        return {
            "id": slot.id,
            "symbol": slot.symbol,
            "asset_class": slot.asset_class,
            "enabled": slot.enabled and self.strategy_enabled,
            "slot_enabled": slot.enabled,
            "risk_pct": float(slot.risk_pct),
            "name": spec.name,
            "title": spec.title,
            "category": spec.category,
            "category_label": CATEGORY_LABELS.get(spec.category, spec.category),
            "desc": spec.desc,
            "risk_note": spec.risk_note,
            "timeframe": slot.cfg.timeframe,
            "stop_pct": float(slot.cfg.stop_pct),
            "params": dict(slot.cfg.params),
            "tp_roi": slot.cfg.tp_roi,
            "exit_profile": slot.cfg.exit_profile,
            "tp_r": slot.cfg.tp_r,
            "be_at_r": slot.cfg.be_at_r,
            "trail_atr_mult": slot.cfg.trail_atr_mult,
            "trail_activate_r": slot.cfg.trail_activate_r,
            "param_schema": [p.to_dict() for p in spec.params],
            "adaptive_sizing": bool(getattr(slot.cfg, "adaptive_sizing", True)),
            # 阶梯实时状态：作战上限 / 有效杠杆 / 单笔名义额上限
            # 让页面能一眼看出「当前这一单最多能开多大」。
            "ladder": self._ladder_view(),
            "position": rec or None,
            "stats": {
                "signals": slot.signals,
                "entries": slot.entries,
                "rejects": slot.rejects,
                "evals": slot.evals,
                "last_eval_at": int(slot.last_eval_at) if slot.last_eval_at else None,
                "last_signal_at": int(slot.last_signal_at) if slot.last_signal_at else None,
                "last_reason": slot.last_reason,
                # 周期决定「多久才可能有一次信号」：15m 的策略刚启动 5 分钟
                # 什么都没发生是正常的，不给出这个数，用户只会以为坏掉了。
                "bar_sec": tf_seconds(slot.cfg.timeframe),
                "next_bar_at": next_bar_at(slot.cfg.timeframe),
            },
        }

    def list_slots(self) -> dict:
        return {
            "master_enabled": self.strategy_enabled,
            "symbol": self.cfg.exchange.symbol,
            "timeframes": list(TIMEFRAMES),
            "portfolio": self._portfolio_dict(),
            "slots": [self.slot_dict(s) for s in self.slots],
        }

    def list_strategies(self, slot_id: str = "") -> dict:
        """策略库全量 + 指定槽位当前选中项 + 最近一次打分快照。

        为什么带分数：打分面板在页面下方，用户看策略库时根本没有上下文，
        「该选哪个」只能靠滚下去一个个对照。

        现在额外合并：
          * evotrader 推送的进化策略（source=evotrader，卡片带徽标）
          * 每张卡片的实时信号快照（做多/做空/观望 + 触发原因）
          * 中文策略解释（align 内置策略）
          * 模拟盘实战战绩（按策略名聚合 closed_trades）
        """
        slot = self.slot_by_id(slot_id) if slot_id else (self.slots[0] if self.slots else None)
        current = slot.cfg.name if slot else ""
        snap = self._score_snapshot()
        grades = self._score_index(snap, slot)
        # 按策略名聚合当前环境的平仓战绩（模拟盘实战）
        closed = self._env_closed()
        by_name: dict[str, dict] = {}
        for t in closed:
            nm = str(t.get("strategy") or t.get("slot") or "")
            agg = by_name.setdefault(nm, {"trades": 0, "wins": 0, "pnl": 0.0, "max_dd": 0.0})
            agg["trades"] += 1
            pnl = float(t.get("pnl_usdt") or t.get("net_pnl") or 0.0)
            agg["pnl"] += pnl
            if pnl > 0:
                agg["wins"] += 1
        items = []
        for s in all_specs():
            d = s.to_dict()
            d["active"] = (s.name == current)
            d["score"] = grades.get(s.name)
            # 实时信号快照（徽章）
            sig_snap = self.strategy_signal_snapshot(s)
            d["signal"] = sig_snap
            # 中文解释：to_dict 已为进化策略注入 explain，不要覆盖成 None
            d.setdefault("explain", None)
            # 模拟盘实战战绩
            agg = by_name.get(s.name)
            d["stats"] = agg or {"trades": 0, "wins": 0, "pnl": 0.0, "max_dd": 0.0}
            items.append(d)
        return {
            "current": current,
            "slot": slot.id if slot else "",
            "categories": CATEGORY_LABELS,
            "items": items,
            "scoring": {
                "at": snap.get("at") or 0,
                "age_sec": int(time.time() - (snap.get("at") or 0)) if snap.get("at") else 0,
                "source": snap.get("source") or "",
                "bars": snap.get("bars") or 0,
                "symbol": (slot.symbol if slot else ""),
                "timeframe": (slot.cfg.timeframe if slot else ""),
                "auto": bool(snap.get("auto")),
            } if snap else {},
        }

    def _score_snapshot(self) -> dict:
        """最近一次打分的精简快照（来自 state，重启后还在）。"""
        snap = self.state.get("scoring")
        return snap if isinstance(snap, dict) else {}

    # ============================================================ 四级持仓状态机（收盘 K 线）
    def _check_position_states(self, positions: list) -> None:
        """每根收盘 K 线对持仓评估一次四级状态（默认关闭，需显式开启）。

        与 hardrisk/ladder 解耦：这里只做"逻辑有效性"判定与渐进处置，
        硬风控（回撤/杠杆/日亏）仍由 broker.guard 独立负责。
        动作：hold 维持 / tag 仅标记 / tighten 收紧止损到结构极值 /
              close reduceOnly 平仓并撤保护单。
        """
        risk = self.cfg.risk
        if not getattr(risk, "position_state_enabled", False):
            return
        try:
            from . import position_state as ps  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001 - 模块缺失不影响交易
            log.warning("四级状态机模块不可用：%s", exc)
            return
        store = self._open_positions_rec()
        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                symbol = str(getattr(pos, "symbol", "") or "")
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                if side not in ("long", "short") or entry <= 0 or not symbol:
                    continue
                key = sym_key(symbol)
                # 定位 slot + 周期
                slot = None
                for s in self.slots:
                    if sym_key(s.symbol) == key:
                        slot = s
                        break
                tf = str(slot.cfg.timeframe or self.cfg.runtime.bar_timeframe) if slot else self.cfg.runtime.bar_timeframe
                step = tf_seconds(tf)
                bar_ts = int(time.time()) // step * step
                # 同一根 K 线只评估一次（仅最后一根已收盘时用 bar_ts 去重）
                if self._pos_state_bar.get(key) == bar_ts:
                    continue
                # 取 K 线：多取 2 根确保最后一根已收盘（ohlcv 末根可能未收盘）
                bars = self._call_with_backoff(
                    self.broker.ohlcv, symbol, tf,
                    max(int(getattr(risk, "position_state_ma_n", 10) or 10),
                        int(getattr(risk, "position_state_lookback", 8) or 8)) + 4,
                ) or []
                bars = [list(b) for b in bars if len(b) >= 5]
                if not bars:
                    continue
                rec = None
                slot_id = ""
                for sid, r in store.items():
                    if sym_key(str(r.get("symbol") or "")) == key:
                        rec, slot_id = r, sid
                        break
                st = ps.evaluate(
                    bars=bars, side=side, entry=entry, mark=mark, rec=rec,
                    lookback=int(getattr(risk, "position_state_lookback", 8) or 8),
                    ma_n=int(getattr(risk, "position_state_ma_n", 10) or 10),
                    warn_score=float(getattr(risk, "position_state_warn_score", 0.35)),
                    weaken_score=float(getattr(risk, "position_state_weaken_score", 0.60)),
                    invalid_score=float(getattr(risk, "position_state_invalid_score", 0.85)),
                )
                self._pos_state_bar[key] = bar_ts
                # 状态落账本（仅状态标签，不动 qty/stop）
                if rec is not None:
                    with self._state_lock:
                        rec["position_state"] = st.as_dict()
                        rec["position_state_at"] = time.time()
                        self._save_state()
                tag = slot_id or key
                if st.level == ps.VALID:
                    continue
                # 精简通知：warning 仅标记；weakening/invalid/升级才播报，且冷却
                now = time.time()
                last_notify = float(self._pos_state_notify_at.get(key, 0) or 0)
                should_notify = st.level in (ps.WEAKENING, ps.INVALID) and now - last_notify >= 900
                if should_notify:
                    self._pos_state_notify_at[key] = now
                self.alert(
                    "warn" if st.level in (ps.WEAKENING, ps.INVALID) else "info",
                    f"[{tag}] {symbol} {side.upper()} 四级状态={st.level}（分{st.score:.2f}）：{st.reason}",
                )
                if st.action == "tighten" and st.structure_extreme > 0:
                    # 收紧止损到结构极值附近：只上移（多）/下移（空）保护方向，
                    # 用 _replace_protective_stop 复用撤旧+补挂+失败自愈逻辑。
                    qty = abs(float(getattr(pos, "qty", 0) or 0))
                    self._replace_protective_stop(symbol, side, qty, st.structure_extreme, tag)
                elif st.action == "close":
                    self._close_on_invalid(symbol, side, tag, st.reason)
                if should_notify:
                    self._notify_position_state(tag, symbol, side, st)
            except Exception as exc:  # noqa: BLE001 - 单个持仓状态异常不影响其余持仓
                log.warning("四级状态机评估异常（已跳过）：%s", exc)

    def _close_on_invalid(self, symbol: str, side: str, tag: str, reason: str) -> None:
        """logic invalid：reduceOnly 平仓并撤销关联保护单（失败只告警，不中断）。"""
        try:
            self.broker.close_position(symbol)
            self._schedule_orphan_sweep(symbol)
            self.alert("info", f"[{tag}] {symbol} {side.upper()} 四级状态 invalid：已 reduceOnly 平仓（{reason}）")
        except Exception as exc:  # noqa: BLE001
            self.alert("warn", f"[{tag}] {symbol} invalid 平仓失败：{exc}，请人工核对")
        try:
            self._cancel_stop_orders(symbol, side)
        except Exception as exc:  # noqa: BLE001
            self.alert("warn", f"[{tag}] {symbol} invalid 平仓后撤保护单失败：{exc}")

    def _notify_position_state(self, tag: str, symbol: str, side: str, st) -> None:
        """四级状态触发 weakening/invalid 时发一条精简 QQ 汇总卡片（避免刷屏）。"""
        try:
            from . import qq_cards  # noqa: PLC0415 - 局部导入，避免影响主导入链
            env = "模拟盘" if self._env_kind() == "sim" else "实盘"
            title = f"{'风控收紧' if st.level != 'invalid' else '逻辑失效平仓'} · {tag}"
            desc = (
                f"标的：{symbol} {side.upper()}\n"
                f"状态：{st.level}（失效分 {st.score:.2f}）\n"
                f"结构极值：{st.structure_extreme:.4g}　关键位：{st.key_level:.4g}\n"
                f"原因：{st.reason}\n环境：{env}"
            )
            card = qq_cards.card_alert(title=title, desc=desc, env=self._env_kind())
            self.alert("warn", f"[{tag}] 四级状态通知：{st.level}", card=card)
        except Exception as exc:  # noqa: BLE001 - QQ 通知失败不影响交易
            log.warning("四级状态 QQ 通知失败：%s", exc)

    # ============================================================ 每根收盘 K 线 AI 复核
    def _maybe_barclose_ai_review(self) -> None:
        """每根 K 线收盘时自动触发一次 AI 复核（ Zero-LLM-on-Read 的定时补充）。

        与读时打分接口完全兼容：读时仍走 api.py 的异步复核；这里只在
        ai.bar_review_enabled=True 时，按各槽位周期判断"新收盘 K 线"，
        取最近一次打分快照的 scores 交给 ai.review。去重依据：
          1) K 线收盘时间戳（同一根只处理一次，重启不重复 —— 存 state）；
          2) ai.review 内部同分 30 分钟缓存（同分不重复烧 Token）。
        LLM 调用放后台守护线程，最多 2 并发，失败只记日志绝不影响交易。
        """
        cfg = ai_mod._cfg_from(getattr(self.cfg, "ai", None))
        if not cfg.enabled or not getattr(cfg, "bar_review_enabled", False):
            return
        with self._state_lock:
            scoring = self.state.get("scoring") or {}
            scores = list(scoring.get("scores") or [])
            ai_state = self.state.setdefault("ai", {})
            bar_meta = ai_state.setdefault("bar_review", {})
            last_ts = int(bar_meta.get("last_bar_ts") or 0)
        if not scores:
            return
        # 以槽位周期集合为准判断"有没有新收盘的 K 线"
        tfs = {str(s.cfg.timeframe or self.cfg.runtime.bar_timeframe) for s in self.slots if s.enabled}
        if not tfs:
            return
        now = time.time()
        # 取所有启用周期里最近一个已收盘边界；只要它比上次记录的新就触发
        newest_closed = max((int(now) // tf_seconds(tf) * tf_seconds(tf)) for tf in tfs)
        if newest_closed <= last_ts:
            return
        # 清理已结束线程
        with self._bar_review_lock:
            self._bar_review_threads[:] = [t for t in self._bar_review_threads if t.is_alive()]
            if len(self._bar_review_threads) >= 2:
                return
            key = str(newest_closed)
            if key in self._bar_review_inflight:
                return
            self._bar_review_inflight.add(key)
            bar_meta_local = newest_closed

        def _run() -> None:
            try:
                review = self.review_scores_ai(scores, scoring.get("regimes"))
                with self._state_lock:
                    st = self.state.setdefault("ai", {})
                    br = st.setdefault("bar_review", {})
                    br["last_bar_ts"] = int(bar_meta_local)
                    br["last_at"] = time.time()
                    br["trigger_tf"] = sorted(tfs)[0] if tfs else ""
                    br["ok"] = bool(review.get("ok"))
                    # 累计成本快照落盘（真实调用才增长，缓存命中不变）
                    st["usage"] = ai_mod.usage_stats()
                    # 同步回打分快照的 ai_review，页面无需改动即可读到
                    sc = self.state.setdefault("scoring", {})
                    sc["ai_review"] = review
                    self._save_state()
            except Exception:  # noqa: BLE001 - AI 复核失败绝不影响交易
                log.exception("收盘 K 线 AI 复核异常（已降级）")
            finally:
                with self._bar_review_lock:
                    self._bar_review_inflight.discard(key)

        t = threading.Thread(target=_run, name="barclose-ai-review", daemon=True)
        with self._bar_review_lock:
            self._bar_review_threads.append(t)
        t.start()

    def set_ai_review_async(self, review: dict) -> None:
        """后台 AI 复核完成后回写快照的 ai_review（不阻塞主循环）。"""
        with self._state_lock:
            scoring = self.state.setdefault("scoring", {})
            scoring["ai_review"] = review
            # 读时打分路径的真实调用成本同步落盘
            ai_state = self.state.setdefault("ai", {})
            ai_state["usage"] = ai_mod.usage_stats()
            self._save_state()

    def _score_index(self, snap: dict, slot: Slot | None) -> dict[str, dict]:
        """把打分快照按策略名索引，只保留和该槽位标的/周期匹配的那些。"""
        if not snap or slot is None:
            return {}
        want_sym = sym_key(slot.symbol)
        want_tf = str(slot.cfg.timeframe or "")
        out: dict[str, dict] = {}
        for row in snap.get("scores") or []:
            try:
                if sym_key(str(row.get("symbol") or "")) != want_sym:
                    continue
                if want_tf and str(row.get("timeframe") or "") != want_tf:
                    continue
            except Exception:  # noqa: BLE001
                continue
            name = str(row.get("strategy") or "")
            if not name:
                continue
            out[name] = {
                "score": row.get("score"),
                "grade": row.get("grade") or "",
                "trades": row.get("trades") or 0,
                "r_mean": row.get("r_mean"),
                "worst_dd_pct": row.get("worst_dd_pct"),
                "error": row.get("error") or "",
                "at": snap.get("at") or 0,
            }
        return out

    def save_score_snapshot(self, result: dict, *, auto: bool = False) -> None:
        """把打分结果压成快照存进 state，供策略库卡片读取。

        只留卡片需要的字段。完整结果有每个窗口的明细（几十 KB），
        存进 state.json 会让每次 _save_state 都变慢，而页面并不需要它。
        """
        scores = []
        for s in result.get("scores") or []:
            if not isinstance(s, dict):
                continue
            scores.append({
                "strategy": s.get("strategy"),
                "title": s.get("title"),
                "category": s.get("category"),
                "symbol": s.get("symbol"),
                "timeframe": s.get("timeframe"),
                "score": s.get("score"),
                "grade": s.get("grade"),
                "trades": s.get("trades"),
                "r_mean": s.get("r_mean"),
                "worst_dd_pct": s.get("worst_dd_pct"),
                "error": s.get("error") or "",
            })
        with self._state_lock:
            old_ai = (self.state.get("scoring") or {}).get("ai_review") or {}
            new_ai = result.get("ai_review") or {}
            # 竞态保护：新结果是 pending 占位、但已有真实结论（后台线程已回写）时，
            # 保留真实结论，避免 pending 覆盖掉已完成的后台 AI 复核。
            if new_ai.get("pending") and not old_ai.get("pending") and old_ai.get("ok") is not None:
                new_ai = old_ai
            self.state["scoring"] = {
                "at": int(result.get("generated_at") or time.time()),
                "source": result.get("source") or "",
                "bars": result.get("bars") or 0,
                "windows": result.get("windows") or 0,
                "auto": bool(auto),
                "scores": scores,
                # 保存 recommendation（含 picks）：一键运行推荐走 /api/scoring/apply，
                # body 不带 picks 时后端从本快照读 recommendation.picks。
                # 之前漏存，state.scoring.recommendation 恒为 {}，导致一键启用 400。
                "recommendation": result.get("recommendation") or {},
                # AI 复核结论也存：一键运行推荐按 AI 的 approve/reject
                # 调整风险。AI 失效时这里是 ok=False/缺失，调用方自动降级。
                "ai_review": new_ai,

            }
            self._save_state()

    def strategy_cfg_dict(self, slot_id: str = "") -> dict:
        """兼容旧接口：不传 slot_id 时返回第一个槽位。"""
        slot = self.slot_by_id(slot_id) if slot_id else (self.slots[0] if self.slots else None)
        if slot is None:
            return {}
        data = self.slot_dict(slot)
        data["enabled"] = self.strategy_enabled and slot.enabled
        return data

    # ------------------------------------------------------------- 槽位编辑
    def update_slot(self, slot_id: str, payload: dict) -> dict:
        """切换策略 / 改参数 / 改周期 / 改止损 / 改风险预算，统一入口。

        先构建候选实例完整校验，通过才提交 —— 不存在"写了一半失败"的中间态。
        """
        slot = self._require_slot(slot_id)
        target = str(payload.get("name") or "").strip()
        switching = bool(target) and target != slot.cfg.name
        new_spec = spec_of(target) if switching else spec_of(slot.cfg.name)
        name = new_spec.name

        reserved = ("name", "params", "timeframe", "stop_pct", "risk_pct", "enabled", "symbol", "slot", "tp_roi", "asset_class")
        # 资产类别是配置级身份，不是运行中的策略参数。
        # 如果 payload 带了不同的 asset_class，明确拒绝 —— 不该被悄悄改掉。
        _ac_in = str(payload.get("asset_class") or "").strip().lower()
        if _ac_in and _ac_in != slot.asset_class:
            raise ValueError(
                f"asset_class 是配置级身份，不能通过此接口修改（当前 {slot.asset_class}）"
            )
        given: dict[str, Any] = {
            k: v for k, v in payload.items() if k not in reserved and v not in (None, "")
        }
        given.update({k: v for k, v in (payload.get("params") or {}).items() if v not in (None, "")})

        params = dict(new_spec.defaults) if switching else dict(slot.cfg.params)
        params.update(validate_params(name, given))

        tf = str(payload.get("timeframe") or slot.cfg.timeframe)
        if tf not in TIMEFRAMES:
            raise ValueError(f"周期只能是 {'/'.join(TIMEFRAMES)}")

        if payload.get("stop_pct") not in (None, ""):
            try:
                stop = float(payload["stop_pct"])
            except (TypeError, ValueError):
                raise ValueError("stop_pct 必须是数字") from None
            if not (STOP_BOUNDS[0] <= stop <= STOP_BOUNDS[1]):
                raise ValueError(f"止损必须在 {STOP_BOUNDS[0]:.1%} ~ {STOP_BOUNDS[1]:.1%}")
        elif switching:
            stop = new_spec.stop_hint      # 换策略没显式给止损 → 用该策略的建议值
        else:
            stop = slot.cfg.stop_pct

        # 槽位级止盈档位（None=回落全局，[]=关闭，list=自定义）
        tp_roi = slot.cfg.tp_roi
        if "tp_roi" in payload:
            tp_roi = self._parse_tp_roi(payload.get("tp_roi"))

        risk_pct = slot.risk_pct
        if payload.get("risk_pct") not in (None, ""):
            try:
                risk_pct = float(payload["risk_pct"])
            except (TypeError, ValueError):
                raise ValueError("risk_pct 必须是数字") from None
            if not (RISK_BOUNDS[0] <= risk_pct <= RISK_BOUNDS[1]):
                raise ValueError(f"单槽位风险必须在 {RISK_BOUNDS[0]:.1%} ~ {RISK_BOUNDS[1]:.1%}")

            # 所有槽位风险加总不能超过组合上限，否则预算池永远不够用
            others = sum(s.risk_pct for s in self.slots if s.id != slot.id and s.enabled)
            cap = self.cfg.portfolio.max_total_risk
            if others + risk_pct > cap:
                raise ValueError(
                    f"各槽位风险合计 {others + risk_pct:.2%} 超出组合上限 {cap:.2%}"
                    f"（其他在用槽位合计 {others:.2%}）"
                )

        if (
            not switching
            and not given
            and tf == slot.cfg.timeframe
            and stop == slot.cfg.stop_pct
            and risk_pct == slot.risk_pct
            and tp_roi == slot.cfg.tp_roi
        ):
            raise ValueError("没有可更新的字段")

        candidate = StrategyCfg(
            name=name, timeframe=tf, stop_pct=stop, params=params, tp_roi=tp_roi,
            exit_profile=slot.cfg.exit_profile,
            tp_r=slot.cfg.tp_r,
            be_at_r=slot.cfg.be_at_r,
            trail_atr_mult=slot.cfg.trail_atr_mult,
            trail_activate_r=slot.cfg.trail_activate_r,
        )
        instance = build_strategy(candidate)     # 语义校验（fast<slow 等）+ 实例化

        old = slot.cfg.name
        slot.cfg = candidate
        slot.strategy = instance
        slot.risk_pct = risk_pct
        self._persist_slots()

        if switching:
            self.alert(
                "warn",
                f"[{slot.id}] 策略已切换：{old} → {new_spec.title} · 周期 {tf} · "
                f"止损 {stop:.2%} · 风险 {risk_pct:.2%} · 参数 {candidate.params}，下一 tick 生效",
            )
        else:
            self.alert(
                "warn",
                f"[{slot.id}] 参数已更新：{candidate.params} · 周期 {tf} · "
                f"止损 {stop:.2%} · 风险 {risk_pct:.2%}，下一 tick 生效",
            )
        return self.slot_dict(slot)

    # ================================================================== 一键启用推荐
    def apply_recommendation(self, picks: list[dict], source: str = "web") -> dict:
        """把打分推荐列表一键套用到现有槽位上。

        规则（安全优先，绝不强改在管理中的仓位）：
        - 按 picks 顺序逐个映射到 enabled 槽位
        - 已有持仓的槽位跳过（不能把正在止损保护的仓位策略换掉）
        - 停用槽位优先（先复活 disabled 的，再动 enabled 的）
        - picks 比槽位多时，多出来的记 skipped；槽位比 picks 多时，多余的槽位保持原样
        - 风险 pct 用 pick.risk_pct，但受 RISK_BOUNDS 与组合上限约束（update_slot 内校验）

        每个成功配置走 engine.update_slot（完整校验 + 持久化 + 告警），
        单个失败不阻塞其他（记录到 errors 继续下一个）。
        """
        from .scoring import spec_of  # noqa: PLC0415  局部导入避免循环

        if not picks:
            raise ValueError("推荐列表为空：先在策略打分区跑一次打分")

        enabled_slots = [s for s in self.slots if s.enabled]
        disabled_slots = [s for s in self.slots if not s.enabled]
        # 优先用 disabled 的（用户主动停过，改它不影响在管理仓位）
        candidates = disabled_slots + [s for s in enabled_slots if not self._open_positions_rec().get(s.id)]

        applied: list[dict] = []
        skipped: list[dict] = []
        errors: list[dict] = []
        pool = list(candidates)

        # ── 阶段 1：先只确定 pick -> slot 映射，暂不改风险 ──
        # 打分给每个 pick 的 risk_pct 是「单槽位视角」，不知道其他在用槽位
        # 已经占用了多少组合预算，直接套用极易顶穿 max_total_risk（组合上限）。
        # 所以先映射槽位，再按「剩余预算均分」自动下调风险，保证一键运行不失败。
        assignments: list[tuple[dict, "Slot"]] = []
        for p in picks:
            if not pool:
                skipped.append({
                    "pick": p,
                    "why": f"没有更多可用槽位（已用完 {len(candidates)} 个）",
                })
                continue
            # 找一个 symbol 匹配的槽位优先（减少切换成本），否则取池里第一个
            sym = str(p.get("symbol") or "").strip()
            pick_sym = sym_key(sym) if sym else ""
            slot = next((s for s in pool if sym_key(s.symbol) == pick_sym), pool[0])
            pool.remove(slot)
            assignments.append((p, slot))

        # ── 阶段 2：按组合剩余预算给这批 picks 自动分风险 ──
        cap = float(getattr(self.cfg.portfolio, "max_total_risk", 0.04))
        covered = {s.id for _, s in assignments}
        uncovered = sum(
            s.risk_pct for s in self.slots
            if s.enabled and s.id not in covered
        )
        n_pick = len(assignments)
        remaining = max(cap - uncovered, 0.0)
        budget_each = (remaining / n_pick) if n_pick else 0.0
        lo, hi = RISK_BOUNDS

        # ── AI 感知降级：读上次打分的 ai_review ──
        # AI 在线（ok=True 且 review 有效）→ 按 approve/reject 加权分配风险
        # AI 失效（ok=False/缺失/未启用）→ 降级为「等权均分」兜底
        # 两种情况都不超组合上限、都不卡死。
        ai_rev = (self.state.get("scoring") or {}).get("ai_review") or {}
        ai_review_data = ai_rev.get("review") if ai_rev.get("ok") else None
        ai_ok = bool(ai_review_data)
        ai_approved = {str(a.get("strategy")).strip() for a in (ai_review_data.get("approve") or [])} if ai_ok else set()
        ai_rejected = {str(a.get("strategy")).strip() for a in (ai_review_data.get("reject") or [])} if ai_ok else set()
        try:
            ai_conf = max(0, min(100, int(float(ai_review_data.get("confidence") or 0)))) if ai_ok else 0
        except (TypeError, ValueError):
            ai_conf = 0

        # 每个 assignment 的权重：默认 1.0（等权）。
        # AI 在线：认可的 +0.3*(0.5+conf/100)、存疑的 -0.3、下限 0.05。
        # AI 失效：全 1.0，纯等权兜底。
        weights = []
        for p, _slot in assignments:
            w = 1.0
            if ai_ok:
                strat = str(p.get("strategy") or "").strip()
                if strat in ai_approved:
                    w += 0.3 * (0.5 + ai_conf / 100.0)
                if strat in ai_rejected:
                    w -= 0.3
                w = max(w, 0.05)
            weights.append(w)

        wsum = sum(weights) or 1.0
        shares = [(remaining * (w / wsum)) for w in weights]
        mode = "AI加权" if ai_ok else "规则均分(AI失效兜底)"
        if ai_ok:
            self.alert("info",
                       f"一键启用推荐：AI 复核在线（置信度 {ai_conf}），"
                       f"按 AI approve/reject 加权分配风险（{mode}）")

        for idx, (p, slot) in enumerate(assignments):
            try:
                pick_risk = float(p.get("risk_pct") or 0)
                # 自动 clamp：不超「剩余预算均分」，且落在单槽位允许区间内
                share = shares[idx] if idx < len(shares) else budget_each
                risk = min(pick_risk, share) if share > 0 else pick_risk
                risk = max(min(risk, hi), lo)
                if risk != pick_risk:
                    self.alert(
                        "info",
                        f"[{slot.id}] 风险 {pick_risk:.2%} → {risk:.2%}："
                        f"自动适配组合预算（上限 {cap:.2%}，其他在用槽位已占 {uncovered:.2%}）",
                    )
                payload = {
                    "name": str(p.get("strategy") or ""),
                    "timeframe": str(p.get("timeframe") or ""),
                    "risk_pct": risk,
                }
                # 切换前记录是否启用，配置完顺手启用（disabled 的槽位也拉起来）
                was_enabled = slot.enabled
                result = self.update_slot(slot.id, payload)
                if not was_enabled:
                    self.set_slot_enabled(slot.id, True, source=source)
                applied.append({
                    "slot": slot.id,
                    "symbol": slot.symbol,
                    "strategy": result.get("strategy", {}).get("name") or p.get("strategy"),
                    "title": p.get("title"),
                    "grade": p.get("grade"),
                    "risk_pct": result.get("risk_pct", payload["risk_pct"]),
                    "timeframe": payload["timeframe"],
                    "was_enabled": was_enabled,
                })
            except Exception as exc:  # noqa: BLE001
                errors.append({"pick": p, "slot": slot.id, "error": str(exc)})
                # 该槽位没被改成功（update_slot 是事务性：失败不留中间态），继续下一个

        self.alert(
            "warn",
            f"一键启用推荐：成功 {len(applied)} / 推荐 {len(picks)}"
            + (f"，失败 {len(errors)}" if errors else "")
            + (f"，槽位不足跳过 {len(skipped)}" if skipped else ""),
        )
        return {
            "ok": True,
            "applied": applied,
            "skipped": skipped,
            "errors": errors,
            "enabled_slots": sum(1 for s in self.slots if s.enabled),
        }

    def update_strategy(self, payload: dict) -> dict:
        """兼容旧 API：作用于 payload.slot 指定的槽位，缺省第一个。"""
        slot_id = str(payload.get("slot") or "")
        if not slot_id:
            slot_id = self.slots[0].id if self.slots else ""
        return self.update_slot(slot_id, payload)

    def set_slot_enabled(self, slot_id: str, enabled: bool, source: str = "web") -> None:
        slot = self._require_slot(slot_id)
        slot.enabled = enabled
        self._persist_slots()
        self.alert(
            "warn",
            f"[{slot.id}] 槽位{'启用' if enabled else '停用'}（{source}），"
            f"已有持仓的止损继续挂在交易所",
        )

    def set_strategy_enabled(self, enabled: bool, source: str = "web") -> None:
        self.strategy_enabled = enabled
        # 持久化到 config.yaml 的 runtime.strategy_enabled：
        # 不写的话，重启服务会从 config.yaml 读回 true，「关闭总开关」状态
        # 丢失、悄悄恢复开仓 —— 这是风控漏洞（用户以为已全停，重启后又开仓）。
        try:
            import yaml  # noqa: PLC0415
            cfg_path = getattr(self.cfg, "_config_path", "/etc/trade-agent/config.yaml")
            with open(cfg_path, encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
            rt = doc.setdefault("runtime", {})
            rt["strategy_enabled"] = bool(enabled)
            with open(cfg_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(doc, f, allow_unicode=True, sort_keys=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("总开关持久化失败（内存已改，重启会回退）：%s", exc)
        self.alert(
            "warn",
            f"全部槽位{'启用' if enabled else '停用'}（{source}），持仓止损继续生效",
        )

    # ================================================================== 状态
    def _load_state(self) -> dict[str, Any]:
        default = {
            "day": str(date.today()),
            "day_start_equity": 0.0,
            "peak_equity": 0.0,
            "breaker_tripped": False,
            "breaker_reason": "",
            "breaker_base_equity": 0.0,
            "strategy": {},
            "slots": {},
            "slot_positions": {},
            "env_positions": {},
            "env_baseline": {},
            "env_equity": {},
            "alert_seq": 0,
            "last_signal": {},
            "equity_history": [],
            "closed_trades": [],
            # 最近一次策略打分的结果快照。存这里是为了让策略库卡片
            # 在没跑过打分时也能显示上次的分数 —— 打分一次要 30 秒，
            # 不该每开一个页面就重算一遍。
            "scoring": {},
            "ai": {},
            "qq": {},
            "risk_budget_override": None,
            "news_seen": {},
        }
        try:
            if self.state_path.exists():
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                default.update(loaded or {})
        except Exception as exc:  # noqa: BLE001
            log.warning("读取状态文件失败，使用默认值：%s", exc)
        return default

    def _save_state(self) -> None:
        # 序列化必须与所有跨线程写入互斥：json.dumps 会遍历 state 里所有嵌套
        # dict/list，API/QQ 线程在遍历途中插入一个键就会抛
        # "dictionary changed size during iteration"，整次落盘作废。
        # RLock 是因为 alert() 以及若干写状态方法内部会再次调用本函数。
        with self._state_lock:
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                # 每个线程用独立的临时文件：万一未来有人漏加锁，两个写者
                # 也不会互相覆盖对方的 .tmp 内容；os.replace 仍是原子替换。
                tmp = self.state_path.with_name(
                    f"{self.state_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
                )
                payload = json.dumps(self.state, ensure_ascii=False, indent=2)
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, self.state_path)
            except Exception as exc:  # noqa: BLE001
                log.warning("写入状态文件失败：%s", exc)

    def _migrate_env_positions(self) -> None:
        """把旧的全局 slot_positions 迁入 env_positions[sim]，只跑一次。

        旧版本 slot_positions 不分环境，切换 sim/live 会把另一环境的仓位
        误判为已平仓。迁移到按环境分桶，历史默认归 sim（当时全在模拟盘）。
        """
        buckets = self.state.setdefault("env_positions", {})
        if not isinstance(buckets, dict):
            buckets = {}
            self.state["env_positions"] = buckets
        legacy = self.state.pop("slot_positions", None)
        if isinstance(legacy, dict) and legacy:
            sim_bucket = buckets.setdefault("sim", {})
            for k, v in legacy.items():
                sim_bucket.setdefault(k, v)
            log.info("持仓账本已迁移为按环境分桶：%s 条旧记录归入 sim", len(legacy))
            self._save_state()

    def _heartbeat(self) -> None:
        try:
            self.heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self.heartbeat_path.write_text(str(int(time.time())), encoding="utf-8")
        except Exception:  # noqa: BLE001 - 心跳失败不应中断交易
            pass

    # ================================================================== 组合预算
    def _open_positions_rec(self) -> dict[str, dict]:
        """当前环境的持仓账本（sim/live 隔离）。

        历史版本 slot_positions 是全局共享的：切到实盘会把模拟盘的仓位
        当作「已平仓」归档，产生假平仓、污染盈亏统计并提前释放槽位。
        现在按环境分桶（env_positions[env]），让模拟盘和实盘各跑各的
        账本、互不干扰。旧数据在 __init__ 一次性迁移到 sim 桶。
        """
        with self._state_lock:
            buckets = self.state.setdefault("env_positions", {})
            if not isinstance(buckets, dict):
                buckets = {}
                self.state["env_positions"] = buckets
            cur = self._env_kind()
            return buckets.setdefault(cur, {})

    def _all_positions_rec(self) -> dict[str, dict]:
        """合并所有环境的持仓账本（仅用于展示/审计，不参与 reconcile）。"""
        out: dict[str, dict] = {}
        for b in (self.state.get("env_positions") or {}).values():
            if isinstance(b, dict):
                out.update(b)
        return out

    def _open_risk(self) -> float:
        """已在险金额：所有槽位持仓的 (开仓价 - 止损价) × 数量 之和。"""
        total = 0.0
        for rec in self._open_positions_rec().values():
            try:
                total += abs(float(rec["qty"]) * (float(rec["entry"]) - float(rec["stop"])))
            except (KeyError, TypeError, ValueError):
                continue
        return total

    def _open_margin(self, positions: list[Position]) -> float:
        total = 0.0
        for p in positions:
            lev = max(1, int(p.leverage or 1))
            total += abs(p.qty) * float(p.mark or p.entry) / lev
        return total

    def _budgets(self, equity: float, positions: list[Position]) -> tuple[float, float]:
        pf = self.cfg.portfolio
        max_risk = pf.max_total_risk
        override = self.state.get("risk_budget_override")
        if override is not None and equity > 0:
            try:
                max_risk = min(max_risk, float(override) / equity)
            except (TypeError, ValueError):
                pass
        risk_left = equity * max_risk - self._open_risk()
        margin_left = equity * pf.max_gross_margin_pct - self._open_margin(positions)
        return risk_left, margin_left

    def _portfolio_dict(self) -> dict:
        equity = float(self.state.get("last_equity") or 0)
        risk_used = self._open_risk()
        budget = self.risk_budget()
        return {
            "max_total_risk": budget["pct"],
            "risk_budget_amount": budget["amount"],
            "risk_budget_overridden": budget["overridden"],
            "default_slot_risk": self.cfg.portfolio.default_slot_risk,
            "max_gross_margin_pct": self.cfg.portfolio.max_gross_margin_pct,
            "max_slots": self.cfg.portfolio.max_slots,
            "open_slots": sum(1 for s in self.slots if s.enabled),
            "risk_used": round(risk_used, 4),
            "risk_used_pct": round(risk_used / equity, 4) if equity > 0 else 0.0,
        }

    # ================================================================== 利润锁定
    def profit_lock(self) -> dict:
        """利润锁定配置 + 运行状态。给 API 和前端弹窗用。"""
        cfg = getattr(self.cfg, "risk", None)
        withdrawn = float(self.state.get("profit_lock_withdrawn") or 0)
        principal_done = bool(self.state.get("profit_lock_principal_moved"))
        equity = float(self.state.get("last_equity") or 0)
        principal = float(getattr(cfg, "profit_lock_principal", 50.0) or 0)
        target = float(getattr(cfg, "profit_lock_target", 50.0) or 0)
        enabled = bool(getattr(cfg, "profit_lock_enabled", False))
        to_account = str(getattr(cfg, "profit_lock_to_account", "SPOT") or "SPOT")

        # 距离触发还差多少利润。只自动触发一次（本金划走后不再自动划）。
        cum_profit = equity - principal
        # 首次触发的权益阈值：本金 + 目标利润
        next_at = principal + target
        progress = min(1.0, max(0.0, cum_profit / target)) if target > 0 else 0.0
        virtual = bool(self.state.get("profit_lock_virtual"))
        env = self._env_kind()
        return {
            "ok": True,
            "enabled": enabled,
            "principal": principal,
            "target": target,
            "to_account": to_account,
            "withdrawn": round(withdrawn, 2),
            "principal_moved": principal_done,
            "equity": round(equity, 2),
            "cumulative_profit": round(cum_profit, 2),
            # 本金已划走后不会再有自动触发点，置空由前端显示"已锁定，等待手动取回"
            "next_trigger_equity": None if principal_done else round(next_at, 2),
            "progress": 1.0 if principal_done else round(progress, 4),
            # 模拟盘=账面记账（virtual），实盘=真实划转
            "virtual": virtual,
            "env": env,
            # 可用权益：扣除已锁定本金，策略用这部分计算仓位
            "available_equity": round(max(0.0, equity - withdrawn), 2),
        }

    def set_profit_lock(self, payload: dict) -> dict:
        """保存利润锁定配置。只改运行期 state，不改 config.yaml。"""
        cfg = self.cfg.risk
        enabled = bool(payload.get("enabled"))
        principal = float(payload.get("principal", cfg.profit_lock_principal) or 50)
        target = float(payload.get("target", cfg.profit_lock_target) or 50)
        to_account = str(payload.get("to_account", "SPOT") or "SPOT").upper()
        if to_account not in ("SPOT", "FUNDING"):
            to_account = "SPOT"
        if principal < 10:
            raise ValueError("本金至少 10 USDT")
        if target < 5:
            raise ValueError("目标利润至少 5 USDT")

        cfg.profit_lock_enabled = enabled
        cfg.profit_lock_principal = principal
        cfg.profit_lock_target = target
        cfg.profit_lock_to_account = to_account
        self._save_state()
        self.alert("info",
            f"利润锁定{'已开启' if enabled else '已关闭'}："
            f"本金 {principal:.0f} USDT，每赚 {target:.0f} USDT 划回{('现货' if to_account == 'SPOT' else '理财')}。"
        )
        return self.profit_lock()

    def _check_ladder(self, equity: float, positions: list) -> None:
        """棘轮阶梯推进：空仓时判定是否完成一轮。

        奇数轮划转 step_usdt 保本；偶数轮扩容 cap 并放大硬风控名义额上限。
        有持仓时什么都不做（划走保证金会强平）。

        **dry_run 保护**：dry_run=true 时只报告「本应触发什么」，
        绝不真的划转 —— 划转是真金白银操作，不受 dry_run 保护就等于
        把「只看不下单」的承诺破坏掉。
        """
        lg = getattr(self, "ladder", None)
        if lg is None:
            return
        if self.cfg.runtime.dry_run:
            # 只读探测：满足条件时提示，不执行
            trig = lg.next_trigger_equity()
            if equity >= trig and not positions:
                nxt = lg.rounds + 1
                act = "划转保本" if nxt % 2 == 1 else "扩容"
                self.alert(
                    "info",
                    f"[DRY-RUN] 棘轮第 {nxt} 轮条件已满足（权益 {equity:.2f} ≥ "
                    f"{trig:.2f}），届时将{act}；dry_run 下不执行划转。")
            return
        res = lg.step(equity=equity, has_positions=bool(positions), broker=self.broker)
        if res.get("action") == "expand":
            # 扩容后必须同步放大硬风控上限，否则扩出来的额度用不上
            self._sync_guard_to_ladder()
        elif res.get("action") == "failed":
            self.alert("error", f"棘轮第 {res.get('round')} 轮失败：{res.get('reason')}")

    def _check_profit_lock(self, equity: float, positions: list) -> None:
        """第一次赚够目标利润就把**全部初始本金**锁定，之后不再自动划。

        用户指定规则：
        - 本金 150U 赚够 50U（权益 ≥ 200U）→ 锁定全部 150U 本金，合约留 50U 盈利
        - 之后 50U 继续跑策略，赚多少都留着，**不再自动划走**
        - 只有用户通过 QQ 机器人手动发「取回本金 XX USDT」才执行后续划转

        环境差异：
        - **模拟盘**（api-sim）：没有划转接口（/api/v3/wallet/transfer/self 返回 404），
          改为**账面本金记录**——只在 state.json 记账，不调交易所，也不告警 404。
        - **实盘**（api-contract）：调 transfer_to_spot 真划入理财/现货。

        前提：所有槽位都没有持仓（有仓时划走保证金会触发强平）。
        """
        cfg = getattr(self.cfg, "risk", None)
        if not cfg or not getattr(cfg, "profit_lock_enabled", False):
            return

        # 已经执行过本金锁定/划转了，之后不再自动触发（只做一次）
        if self.state.get("profit_lock_principal_moved"):
            return

        principal = float(getattr(cfg, "profit_lock_principal", 50.0) or 0)
        target = float(getattr(cfg, "profit_lock_target", 50.0) or 0)
        if principal <= 0 or target <= 0 or equity < principal:
            return

        # 有持仓时不能划转：划走保证金会触发强平
        if positions:
            return

        # 触发条件：权益 − 本金 ≥ 目标利润
        if (equity - principal) < target:
            return

        # 划走**全部本金**，只留盈利部分在合约
        amount = principal
        to_account = str(getattr(cfg, "profit_lock_to_account", "SPOT") or "SPOT").upper()
        if to_account not in ("SPOT", "FUNDING"):
            to_account = "SPOT"

        # 模拟盘：api-sim 没有划转接口，走账面记账，不调交易所、不报错。
        is_sim = self._env_kind() == "sim"
        if is_sim:
            with self._state_lock:
                withdrawn = float(self.state.get("profit_lock_withdrawn") or 0) + amount
                self.state["profit_lock_principal_moved"] = True
                self.state["profit_lock_withdrawn"] = round(withdrawn, 4)
                self.state["profit_lock_virtual"] = True   # 模拟盘：账面记录，无真实划转
                self.state["profit_lock_locked_at"] = time.time()
                self._save_state()
            self.alert(
                "info",
                f"利润锁定（模拟盘·账面记录）：本金 {amount:.2f} USDT 已锁定，"
                f"合约账户留 {equity - amount:.2f} USDT 盈利继续跑。"
                f"模拟盘无划转接口，此为记账，切换实盘后可用「取回本金 XX」真划入"
                f"{'现货' if to_account == 'SPOT' else '理财'}。",
            )
            return

        # 实盘：真划转。失败告警带冷却，避免每个 tick 都刷 QQ。
        try:
            transfer_fn = getattr(self.broker, "transfer_to_spot", None)
            if not transfer_fn:
                self._alert_profit_lock_once(
                    "warn", "利润锁定：当前交易所不支持资金划转，请配置支持划转的交易所"
                )
                return
            res = transfer_fn(amount, from_account="UNIMARGIN", to_account=to_account)
        except Exception as exc:  # noqa: BLE001
            # HTTP 404 等接口不存在：明确提示且带冷却，不刷屏
            if "404" in str(exc) or "not found" in str(exc).lower():
                self._alert_profit_lock_once(
                    "warn",
                    "利润锁定划转失败：模拟盘/当前环境没有划转接口（HTTP 404）。"
                    "已切换为账面本金记录，策略继续用盈利部分运行，不重复告警。",
                )
            else:
                self._alert_profit_lock_once("warn", f"利润锁定划转失败：{exc}")
            return

        if not res.get("ok"):
            self._alert_profit_lock_once("warn", f"利润锁定划转未成功：{res.get('message')}")
            return

        with self._state_lock:
            withdrawn = float(self.state.get("profit_lock_withdrawn") or 0) + amount
            # 标记已执行，之后不再自动触发（只划一次本金）
            self.state["profit_lock_principal_moved"] = True
            self.state["profit_lock_withdrawn"] = round(withdrawn, 4)
            self.state["profit_lock_virtual"] = False   # 实盘：真实划转
            self.state["profit_lock_locked_at"] = time.time()
            self._save_state()
        self.alert(
            "info",
            f"利润锁定触发：已把 {amount:.2f} USDT 本金划到{'现货' if to_account == 'SPOT' else '理财'}，"
            f"合约账户只留 {equity - amount:.2f} USDT 盈利继续跑。"
            f"后续取回请通过 QQ 机器人发「取回本金 XX USDT」。",
        )

    def _alert_profit_lock_once(self, level: str, text: str) -> None:
        """利润锁定告警冷却：同一问题只告警一次，避免每个 tick 刷屏到 QQ。"""
        last = float(self.state.get("profit_lock_alert_ts") or 0)
        now = time.time()
        # 300 秒内不重复告警同类问题
        if now - last < 300:
            return
        with self._state_lock:
            self.state["profit_lock_alert_ts"] = now
            self._save_state()
        self.alert(level, text)

    # ------------------------------------------------------------ 费用感知退出
    def _effective_fee_bps(self, symbol: str) -> float:
        """该标的实际 taker 费率（bps）。拿不到就回退配置/journal 的估算值。

        WEEX 的 commissionRate 返回比例（0.0008），这里统一 ×10000 换算成 bps。
        实测模拟盘 BTC/ETH/SOL 实际 taker 8bps，而配置默认按 5bps 估算，
        单边就低估 60% —— 这正是「浮盈 +3U 实际 -67U」的主要来源之一。
        缓存 exit_fee_refresh_sec（默认 1 小时），接口抖动时沿用旧值。
        """
        base = float(getattr(self.journal, "fee_bps", 5.0) or 5.0)
        if not getattr(self.cfg.risk, "fee_aware_exit_enabled", False):
            return base
        key = sym_key(symbol)
        ttl = float(getattr(self.cfg.risk, "exit_fee_refresh_sec", 3600.0) or 3600.0)
        now = time.time()
        cached = self._fee_bps_cache.get(key)
        if cached and (now - cached[1]) < ttl:
            return cached[0]
        try:
            rate = self.broker.commission_rate(symbol) or {}
        except Exception:  # noqa: BLE001 - 费率查不到不影响交易主流程
            rate = {}
        try:
            taker = float(rate.get("takerCommissionRate")
                          or rate.get("apiTakerFeeRate") or 0)
        except (TypeError, ValueError):
            taker = 0.0
        bps = taker * 10000.0
        if bps > 0:
            self._fee_bps_cache[key] = (round(bps, 4), now)
            return round(bps, 4)
        if cached:
            return cached[0]
        self._fee_bps_cache[key] = (base, now)
        return base

    def _net_exit_estimate(
        self, symbol: str, entry: float, mark: float, qty: float, side: str
    ) -> dict:
        """按当前 mark 估算「这笔数量平掉后的净盈亏」：毛 − 双边费 − 滑点缓冲。"""
        entry = float(entry or 0)
        mark = float(mark or entry)
        qty = abs(float(qty or 0))
        sign = 1.0 if str(side).lower() == "long" else -1.0
        gross = (mark - entry) * qty * sign
        fee_bps = self._effective_fee_bps(symbol)
        fee = (entry + mark) * qty * fee_bps / 10000.0
        slip_bps = float(getattr(self.cfg.risk, "exit_slippage_bps", 1.0) or 0.0)
        slip = mark * qty * slip_bps / 10000.0
        return {
            "gross": gross,
            "fee": fee,
            "slip": slip,
            "net": gross - fee - slip,
            "fee_bps": fee_bps,
        }

    def _min_net_gate(
        self, slot_id: str, symbol: str, side: str,
        entry: float, mark: float, qty: float,
    ) -> tuple[bool, dict | None]:
        """止盈前的净利门槛。fee_aware 关闭时恒放行（live 行为不变）。

        返回 (是否放行, 估算明细)。不放行时**不推进档位**：行情继续走、
        净利重新达标后，同一档位还能再触发，而不是"这次没赚够就作废"。
        """
        if not getattr(self.cfg.risk, "fee_aware_exit_enabled", False):
            return True, None
        need = float(getattr(self.cfg.risk, "exit_min_net_profit_usdt", 0.0) or 0.0)
        est = self._net_exit_estimate(symbol, entry, mark, qty, side)
        if est["net"] >= need:
            return True, est
        now = time.time()
        last = float(self._net_gate_warn.get(slot_id, 0) or 0)
        if now - last >= 600:
            self._net_gate_warn[slot_id] = now
            self.alert(
                "info",
                f"[{slot_id}] {symbol} {str(side).upper()} 止盈暂缓：扣双边费 "
                f"{est['fee']:.2f} + 滑点 {est['slip']:.2f} 后净利 {est['net']:+.2f} USDT，"
                f"未达门槛 {need:.2f}（实际费率 {est['fee_bps']:.1f}bps）。"
                f"本轮不推进档位，行情继续走会再试",
            )
        return False, est

    @staticmethod
    def _tp_steps(roi) -> list[tuple[float, float]]:
        """把 tp_roi 配置整理成合法分档 [(pct, close)]，pct>0、0<close<=1、按 pct 升序。"""
        steps: list[tuple[float, float]] = []
        for step in roi or []:
            try:
                pct = float(step.get("pct") or 0)
                close = float(step.get("close") or 0)
            except (AttributeError, TypeError, ValueError):
                continue
            if pct > 0 and 0 < close <= 1.0:
                steps.append((pct, close))
        steps.sort(key=lambda s: s[0])
        return steps

    @staticmethod
    def _parse_tp_roi(raw):
        """解析前端提交的止盈档位。None=回落全局；[]=显式关闭；list=自定义档位。"""
        if raw is None:
            return None
        if isinstance(raw, list):
            out = []
            for s in raw:
                if not isinstance(s, dict):
                    continue
                try:
                    p = float(s.get("pct") or 0)
                    cl = float(s.get("close") or 0)
                except (TypeError, ValueError):
                    continue
                if p > 0 and 0 < cl <= 1.0:
                    out.append({"pct": p, "close": cl})
            return out
        return None

    def _check_take_profit(self, positions: list) -> None:
        """分档动态止盈：浮盈达到某档阈值时减掉对应比例的仓位。

        对标 Freqtrade minimal_roi。默认（配置为空列表）不动作。
        sim/live 同一条代码路径，只由 _env_kind() 决定告警文案与记账标记。
        """
        if not getattr(self.cfg.risk, "auto_close_enabled", True):
            return
        global_roi = getattr(self.cfg.risk, "take_profit_roi", None) or []
        store = self._open_positions_rec()
        is_sim = self._env_kind() == "sim"
        env_txt = "模拟盘" if is_sim else "实盘"

        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                qty = abs(float(pos.qty or 0))
                if side not in ("long", "short") or entry <= 0 or qty <= 0:
                    continue
                # 浮盈百分比（相对开仓价）
                if side == "long":
                    pnl_pct = (mark - entry) / entry * 100.0
                else:
                    pnl_pct = (entry - mark) / entry * 100.0
                # 方向守卫：只有真正盈利方向才考虑止盈
                if side == "long" and mark <= entry:
                    continue
                if side == "short" and mark >= entry:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue

            # 定位 slot_id：用 symbol 匹配持仓记录。
            # 注意：必须用 sym_key() 归一化！broker 返回的 pos.symbol 是交易所
            # 原生格式（如 SOLUSDT），而账本 rec["symbol"] 是槽位配置格式
            # （如 SOL/USDT:USDT）。裸字符串 == 永远不等 → 止盈永不触发。
            # 这正是"浮盈已 5% 却没减仓"的根因。归一化后两者都归到 SOL。
            slot_id = None
            want_sym = sym_key(str(getattr(pos, "symbol", "") or ""))
            for sid, rec in store.items():
                if sym_key(str(rec.get("symbol") or "")) == want_sym:
                    slot_id = sid
                    break
            if slot_id is None:
                continue
            rec = store[slot_id]
            rec_qty = abs(float(rec.get("qty") or 0))
            if rec_qty <= 0:
                continue

            # 槽位级止盈覆盖：槽位配置了 tp_roi 用槽位的；None 回落全局；[] 关闭。
            slot_obj = self.slot_by_id(slot_id)
            roi = (slot_obj.cfg.tp_roi if slot_obj and slot_obj.cfg.tp_roi is not None
                   else global_roi)
            steps = self._tp_steps(roi)
            if not steps:
                continue

            # 已触发到的档位 index（0=未触发任何档）
            stage = int(rec.get("tp_stage") or 0)
            # 减仓基数必须是「开仓原始数量」，不能用剩余 qty。
            # 否则 inc_frac 是累计比例却乘在剩余上，每档衰减，最后一档清不掉。
            base_qty = float(rec.get("tp_base_qty") or 0)
            if base_qty <= 0:
                with self._state_lock:
                    rec["tp_base_qty"] = round(rec_qty, 8)
                base_qty = rec_qty
            # 找「未触发且已达标的最高档」——逐级执行，取第一个未触发且达标的
            target_idx = None
            for i, (pct, close) in enumerate(steps):
                if i >= stage and pnl_pct >= pct:
                    target_idx = i
                    break
            if target_idx is None:
                continue

            pct, close = steps[target_idx]
            # 本次应减的累计比例增量：该档 close − 上一档 close
            prev_close = steps[target_idx - 1][1] if target_idx > 0 else 0.0
            inc_frac = close - prev_close
            if inc_frac <= 0:
                # 该档没有新增减仓量，只推进档位标记
                with self._state_lock:
                    rec["tp_stage"] = target_idx + 1
                continue
            # 以开仓原始数量为基数：各档 inc_frac 相加正好等于最终 close 值，
            # 保证 close=1.0 的那一档一定清掉全部剩余仓位。
            reduce_qty = base_qty * inc_frac
            # 不超过剩余仓位，且最后一档兜底清仓
            reduce_qty = min(reduce_qty, rec_qty)
            if close >= 0.999:
                reduce_qty = rec_qty  # 清仓档：把剩余的减到 0

            # 费用感知门槛：这一笔数量平掉后，扣双边手续费+滑点缓冲的净利
            # 不到 exit_min_net_profit_usdt 就暂缓，且**不推进档位**。
            # 防止「收益率 +0.4% 触发止盈，实际成交是亏的」。
            _ok, _net_est = self._min_net_gate(
                slot_id, str(pos.symbol), side, entry, mark, reduce_qty
            )
            if not _ok:
                continue

            # 执行部分平仓（sim/live 同路径，模拟盘真实撮合）
            resp = None
            try:
                reduce_fn = getattr(self.broker, "reduce_position", None) or getattr(
                    self.broker, "close_position", None
                )
                if reduce_fn is None:
                    self.alert("warn", f"[{slot_id}] 当前交易所不支持部分平仓，跳过止盈")
                    with self._state_lock:
                        rec["tp_stage"] = target_idx + 1
                    continue
                # reduce_position(symbol, qty)；兼容 close_position(symbol) 兜底
                try:
                    resp = reduce_fn(str(pos.symbol), reduce_qty)
                except TypeError:
                    resp = reduce_fn(str(pos.symbol))
                self._schedule_orphan_sweep(str(pos.symbol))
            except Exception as exc:  # noqa: BLE001 - 减仓失败不拖垮 tick
                self.alert("warn", f"[{slot_id}] 动态止盈减仓失败（不影响其余持仓）：{exc}")
                with self._state_lock:
                    rec["tp_stage"] = target_idx + 1
                continue

            # 更新持仓记录：qty 减少，记录已触发档位
            # 减仓后保护单数量必须同步：旧止损还是减仓前的大数，一旦触发，
            # 多出来的部分会在 reduceOnly 之外变成反向市价单（P1-1）。
            new_qty = rec_qty - reduce_qty
            _, stop_px = self._position_stop_hint(str(pos.symbol), side)
            oid = str(resp.get("orderId") or "") if isinstance(resp, dict) else ""
            with self._state_lock:
                rec["qty"] = round(new_qty, 8)
                rec["tp_stage"] = target_idx + 1
                rec["tp_at"] = time.time()
                orders = rec.setdefault("close_orders", [])
                orders.append({"at": int(time.time()), "qty": round(reduce_qty, 8),
                               "reason": "tp", "order_id": oid})
                if len(orders) > 20:
                    del orders[:-20]
                if new_qty <= 0:
                    # 账本先别 pop：交易所成交明细要等下一 tick 才查得到，
                    # 这里提前删记录会让这笔交易完全没有归档（实测漏账根因）。
                    # qty 清零、封存 closed_qty，留给 reconcile 按真实成交归档。
                    # 不论是否 fee_aware 都保留 closing 记录：卡片和流水统一由
                    # reconcile 的 _archive_closed_position 产出。
                    rec["closed_qty"] = round(
                        float(rec.get("tp_base_qty") or base_qty or rec_qty), 8
                    )
                    rec["closing_at"] = int(time.time())
                    rec["close_reason"] = "tp"
                    if _net_est:
                        rec["net_at_close"] = round(float(_net_est.get("net") or 0), 6)
                self._save_state()

            if new_qty <= 0:
                _net_txt = ""
                if _net_est:
                    _net_txt = (f"，预估净利 {float(_net_est.get('net') or 0):+.2f} USDT"
                                f"（成交后以交易所明细为准）")
                self.alert(
                    "info",
                    f"[{slot_id}] {pos.symbol} {side.upper()} 动态止盈完成："
                    f"浮盈 {pnl_pct:.2f}% 达 {pct:.1f}% 档，累计平仓 {close*100:.0f}%，"
                    f"仓位已清{_net_txt}（{env_txt}）",
                )
                # 记录保留到 reconcile 归档后再移除：全平不能在这里 pop，
                # 否则 _archive_closed_position 永远拿不到这笔交易。
                # 清仓后保护单不再有意义，撤销同方向条件单，避免残留到下次开仓
                try:
                    self._cancel_stop_orders(str(pos.symbol), side)
                except Exception as exc:  # noqa: BLE001 - 撤单失败不拖垮 tick
                    self.alert("warn", f"[{slot_id}] 清仓后撤销保护单失败：{exc}，请人工核对")
            else:
                # 部分止盈：先落 journal + 卡片，不写 closed_trades，
                # 剩余仓位继续由档位/保护单管理。
                with self._state_lock:
                    rec["tp_archived_qty"] = round(
                        float(rec.get("tp_archived_qty") or 0) + reduce_qty, 8
                    )
                    self._save_state()
                self._record_tp_slice(
                    slot_id, rec, reduce_qty, mark,
                    reason="tp_partial", source="take_profit_partial",
                    note=(
                        f"[{slot_id}] {pos.symbol} {side.upper()} 动态止盈："
                        f"浮盈 {pnl_pct:.2f}% 达 {pct:.1f}% 档，本次减仓 {reduce_qty:.6f} "
                        f"（累计 {close*100:.0f}%），剩余 {new_qty:.6f} 继续持有（{env_txt}）"
                    ),
                )
                # TP1 成交后"含手续费净保本 + 保护单核对 + 精简通知"
                # 仅第一档部分止盈（target_idx==0 且还有剩余仓位）触发，需配置开关。
                tp1_done = False
                if (target_idx == 0 and new_qty > 0
                        and getattr(self.cfg.risk, "tp1_net_breakeven_enabled", False)):
                    tp1_done = self._apply_tp1_net_breakeven(
                        slot_id, rec, str(pos.symbol), side, entry, new_qty, stop_px
                    )
                if not tp1_done:
                    if stop_px > 0:
                        self._replace_protective_stop(
                            str(pos.symbol), side, new_qty, stop_px, slot_id
                        )
                    else:
                        self.alert(
                            "warn",
                            f"[{slot_id}] 止盈减仓后账本没有可用止损价，"
                            f"下一轮保护单核对将按规则补挂",
                        )

    def _apply_tp1_net_breakeven(
        self, slot_id: str, rec: dict, symbol: str, side: str,
        entry: float, new_qty: float, fallback_stop: float,
    ) -> bool:
        """TP1 后：净保本价改单 → all_algos 核对 → 记账 → 发精简通知。

        返回是否已按净保本处理（True 时调用方不再用旧 stop 重挂）。
        任何失败都降级回退到原 stop_px 重挂，不阻断止盈主流程。
        """
        be_px, fee = self._tp1_net_breakeven_price(symbol, side, entry)
        if be_px <= 0:
            return False
        # 多单净保本价不应低于原止损（否则是放松保护）；空单不应高于原止损
        if fallback_stop > 0:
            if side == "long" and be_px < fallback_stop:
                be_px = fallback_stop
            if side == "short" and be_px > fallback_stop:
                be_px = fallback_stop
        try:
            self._replace_protective_stop(symbol, side, new_qty, be_px, slot_id)
        except Exception as exc:  # noqa: BLE001
            self.alert("warn", f"[{slot_id}] TP1 净保本改单失败：{exc}")
            return False
        # 核对保护单是否真的生效
        verify = self._verify_protective_stop(symbol, side, be_px)
        verified = bool(verify.get("verified"))
        # 预计整单净盈亏：按剩余仓位在净保本价的净利估算 ≈ 0（保本定义），
        # 这里给出 TP1 已落袋部分 + 剩余理论净值，供前端/QQ 展示。
        net_est = self._net_exit_estimate(symbol, entry, be_px, new_qty, side)
        with self._state_lock:
            rec["tp1_net_breakeven"] = {
                "at": time.time(),
                "entry": round(float(entry), 8),
                "be_price": round(float(be_px), 8),
                "fee_rate": round(float(fee), 6),
                "remaining_qty": round(float(new_qty), 8),
                "weex_sl_verified": verified,
                "expected_net_usdt": round(float(net_est.get("net") or 0), 6),
                "dry_run": bool(self.cfg.runtime.dry_run),
            }
            self._save_state()
        self._notify_tp1_net_breakeven(
            slot_id, symbol, side, be_px, fee, verified, net_est.get("net") or 0
        )
        return True

    def _notify_tp1_net_breakeven(
        self, slot_id: str, symbol: str, side: str, be_px: float,
        fee: float, verified: bool, expected_net: float,
    ) -> None:
        """TP1 完成且保护单核对后发一条精简 QQ 卡片（避免刷屏）。"""
        try:
            from . import qq_cards  # noqa: PLC0415
            env = self._env_kind()
            vip = "已核对生效" if verified else ("DRY-RUN" if self.cfg.runtime.dry_run else "未核对到，请人工确认")
            desc = (
                f"标的：{symbol} {side.upper()}\n"
                f"TP1 已减仓，剩余仓位止损移至净保本 {be_px:.4g}\n"
                f"费率(单边)：{fee*100:.3f}%　保护单：{vip}\n"
                f"剩余理论净盈亏：{expected_net:+.2f} USDT"
            )
            card = qq_cards.card_alert(
                title=f"TP1 净保本 · {slot_id}", desc=desc, env=env
            )
            self.alert("info", f"[{slot_id}] TP1 净保本：止损 {be_px:.4g}，保护单{vip}", card=card)
        except Exception as exc:  # noqa: BLE001 - QQ 通知失败不影响止盈
            log.warning("TP1 净保本 QQ 通知失败：%s", exc)

    def _record_tp_slice(
        self,
        slot_id: str,
        rec: dict,
        qty: float,
        exit_price: float,
        *,
        reason: str = "tp_partial",
        source: str = "take_profit_partial",
        note: str = "",
    ) -> dict | None:
        """记录一段已成交的动态止盈减仓：journal + 卡片，不写 closed_trades。

        部分止盈时仓位仍然存在，closed_trades 只应记录整笔结束；每一段
        已成交的减仓先落流水并推卡片，避免「减了仓但 QQ 没图、事后查不到」。
        剩余仓位由档位逻辑和 reconcile 继续管理。
        """
        qty = abs(float(qty or 0))
        mark = float(exit_price or rec.get("mark") or rec.get("entry") or 0)
        if qty <= 0 or mark <= 0:
            return None
        snap = dict(rec)
        snap.update({
            "qty": round(qty, 8),
            "mark": mark,
            "reason": reason,
            "close_reason": reason,
            "is_estimate": True,
            "fill_source": "tp_mark",
        })
        snap.pop("closed_qty", None)
        logged = self.journal.record_close(snap, slot=slot_id, source=source)
        if logged is None:
            self.alert(
                "warn",
                note or f"[{slot_id}] 动态止盈流水写入失败（不影响剩余持仓）",
            )
            return None
        try:
            self.alert(
                "info",
                note or tradelog.one_line_close(logged),
                card=logged,
            )
        except Exception:  # noqa: BLE001 - 告警失败不影响已落账的流水
            pass
        return logged

    def _check_trailing_stop(self, positions: list) -> None:
        """追踪止损：浮盈后让保护单跟随价格上移/下移，锁住利润。

        对标 Freqtrade trailing_stop_loss。默认（trailing_stop_enabled=False）不动作。
        sim/live 同一条代码路径，只由 _env_kind() 决定告警文案与记账标记。
        """
        if not getattr(self.cfg.risk, "auto_close_enabled", True):
            return
        if not getattr(self.cfg.risk, "trailing_stop_enabled", False):
            return
        trail_pct = float(getattr(self.cfg.risk, "trailing_stop_pct", 0.01) or 0.01)
        act_pct = float(getattr(self.cfg.risk, "trail_activate_pct", 0.008) or 0.008)
        if trail_pct <= 0:
            return

        with self._state_lock:
            trail = self.state.setdefault("trailing", {})
        store = self._open_positions_rec()
        is_sim = self._env_kind() == "sim"
        env_txt = "模拟盘" if is_sim else "实盘"

        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                qty = abs(float(pos.qty or 0))
                if side not in ("long", "short") or entry <= 0 or qty <= 0:
                    continue
                if side == "long" and mark <= entry:
                    continue
                if side == "short" and mark >= entry:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue

            # 定位 slot_id（用 sym_key 归一化，避免 SOLUSDT vs SOL/USDT:USDT 不匹配）
            slot_id = None
            want_sym = sym_key(str(getattr(pos, "symbol", "") or ""))
            for sid, rec in store.items():
                if sym_key(str(rec.get("symbol") or "")) == want_sym:
                    slot_id = sid
                    break
            if slot_id is None:
                continue

            key = slot_id
            with self._state_lock:
                t = trail.setdefault(key, {})
                peak = float(t.get("peak") or 0)
                # 更新峰值：只向盈利方向推进（long 取更高，short 取更低）
                if side == "long":
                    if peak <= 0 or mark > peak:
                        peak = mark
                else:
                    if peak <= 0 or mark < peak:
                        peak = mark
                t["peak"] = round(peak, 8)

            # 浮盈百分比（用峰值算，判断是否已激活追踪）
            if side == "long":
                pnl_pct = (peak - entry) / entry * 100.0
            else:
                pnl_pct = (entry - peak) / entry * 100.0

            # 未达激活阈值：不启动追踪
            if pnl_pct < act_pct * 100.0:
                continue

            # 计算目标追踪止损价（只向盈利方向）
            if side == "long":
                new_stop = peak * (1.0 - trail_pct)
                # 只上移，绝不反向（不能低于 entry 附近 / 原止损）
                cur = float(t.get("stop") or 0)
                if cur > 0 and new_stop <= cur:
                    continue
            else:
                new_stop = peak * (1.0 + trail_pct)
                cur = float(t.get("stop") or 0)
                if cur > 0 and new_stop >= cur:
                    continue

            # 撤旧保护单 + 挂新保护单。为避免每 tick 撤挂刷屏，要求新价与旧价
            # 差一个明显步长（0.1% * entry）才动手。
            min_step = entry * 0.001
            if cur > 0 and abs(new_stop - cur) < min_step:
                continue

            if self.cfg.runtime.dry_run:
                with self._state_lock:
                    t["stop"] = round(new_stop, 8)
                    self._save_state()
                self.alert(
                    "warn",
                    f"[DRY-RUN] [{slot_id}] 追踪止损上移到 {new_stop:.2f}（{env_txt}）",
                )
                continue

            # 用账本剩余数量重挂：本 tick 里 _check_take_profit 可能刚减过仓，
            # positions 里的 qty 还是减仓前的旧值，拿它重挂会复活旧数量。
            rec = store.get(slot_id) or {}
            ledger_qty = abs(float(rec.get("qty") or 0))
            if ledger_qty > 0:
                qty = ledger_qty

            # 撤旧条件单（如果有）+ 挂新。撤单只动同方向的条件单，
            # 反向单可能是另一段历史仓位留下的，不能误伤。
            try:
                self._cancel_stop_orders(str(pos.symbol), side)
                self._call_with_backoff(
                    self.broker.place_stop,
                    str(pos.symbol), side, qty, new_stop,
                    f"TRAIL{int(time.time() * 1000)}",
                )
                with self._state_lock:
                    t["stop"] = round(new_stop, 8)
                    t["updated_at"] = time.time()
                    self._save_state()
                self.alert(
                    "info",
                    f"[{slot_id}] {pos.symbol} {side.upper()} 追踪止损上移到 "
                    f"{new_stop:.2f}（浮盈峰值 {pnl_pct:.2f}%，{env_txt}）",
                )
            except Exception as exc:  # noqa: BLE001 - 追踪失败不拖垮 tick
                self.alert("warn", f"[{slot_id}] 追踪止损更新失败：{exc}")

        # 清理已平仓仓位的追踪记录
        active = {sid for sid, rec in store.items() if abs(float(rec.get("qty") or 0)) > 0}
        with self._state_lock:
            for k in list(trail.keys()):
                if k not in active:
                    trail.pop(k, None)

    # ====================================================== R 倍数退出体系
    def _exit_policy(self, slot_id: str) -> dict:
        """解析槽位最终生效的退出档案：内置 → risk.exit_profiles 覆盖 → 槽位覆盖。"""
        profiles: dict[str, dict] = {k: copy.deepcopy(v) for k, v in EXIT_PROFILES_BUILTIN.items()}
        for name, over in (getattr(self.cfg.risk, "exit_profiles", None) or {}).items():
            if not isinstance(over, dict):
                continue
            dst = profiles.setdefault(str(name), {})
            for k, v in over.items():
                if k == "trail" and isinstance(v, dict):
                    dst.setdefault("trail", {}).update(v)
                else:
                    dst[k] = copy.deepcopy(v)

        slot = self.slot_by_id(slot_id)
        name = ""
        if slot is not None:
            try:
                spec = spec_of(slot.cfg.name)
                name = (slot.cfg.exit_profile or PROFILE_BY_STRATEGY.get(spec.name)
                        or PROFILE_BY_CATEGORY.get(spec.category) or "")
            except ValueError:
                name = slot.cfg.exit_profile or ""
        policy = copy.deepcopy(profiles.get(name) or profiles["trend"])

        if slot is not None:
            cfg = slot.cfg
            if cfg.tp_r is not None:
                policy["tp_r"] = [dict(x) for x in cfg.tp_r]
            if cfg.be_at_r is not None:
                policy["be_at_r"] = float(cfg.be_at_r)
            if cfg.trail_atr_mult is not None:
                policy.setdefault("trail", {})["atr_mult"] = float(cfg.trail_atr_mult)
            if cfg.trail_activate_r is not None:
                policy.setdefault("trail", {})["activate_r"] = float(cfg.trail_activate_r)
        return policy

    @staticmethod
    def _r_geometry(rec: dict) -> tuple[float, float]:
        """返回 (原始止损 stop0, 1R 的价格距离)。stop0 缺失时退回当前止损。"""
        try:
            entry = float(rec.get("entry") or 0)
            stop0 = float(rec.get("stop0") or rec.get("stop") or 0)
        except (TypeError, ValueError):
            return 0.0, 0.0
        if entry <= 0 or stop0 <= 0:
            return 0.0, 0.0
        return stop0, abs(entry - stop0)

    def _atr_px(self, symbol: str, timeframe: str, period: int = 14) -> float:
        """Wilder ATR（以价格计），按 (symbol, tf, period) 缓存 120 秒。

        取数失败返回 0：调用方会退回固定百分比距离，绝不因为一次
        K 线请求失败就放弃保护/追踪。
        """
        period = max(2, int(period or 14))
        key = (sym_key(symbol), str(timeframe or ""), period)
        now = time.time()
        hit = self._atr_cache.get(key)
        if hit and now - hit[0] < 120.0:
            return hit[1]
        try:
            bars = self._call_with_backoff(
                self.broker.ohlcv, symbol, timeframe, period * 3 + 2
            )
        except Exception as exc:  # noqa: BLE001 - 取不到 ATR 不是致命错误
            log.warning("取 ATR 失败 %s %s：%s", symbol, timeframe, exc)
            return 0.0
        if not bars or len(bars) < period + 1:
            return 0.0
        trs: list[float] = []
        for i in range(1, len(bars)):
            try:
                h = float(bars[i][2])
                l = float(bars[i][3])
                pc = float(bars[i - 1][4])
            except (TypeError, ValueError, IndexError):
                continue
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        if len(trs) < period:
            return 0.0
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        self._atr_cache[key] = (now, atr)
        return atr

    def _tp1_net_breakeven_price(self, symbol: str, side: str, entry: float) -> tuple[float, float]:
        """TP1 后含手续费的净保本止损价 + 本次使用的单边费率（比例）。

        多单：entry*(1+fee_open)/(1-fee_close)；空单：entry*(1-fee_open)/(1+fee_close)。
        费率取该标的实际 taker（_effective_fee_bps，需 fee_aware_exit_enabled 才会
        查实时接口，否则回退配置估算值）。开平同费率时用同一 bps。
        结果按 WEEX tickSize 向上(多)/向下(空)取整 —— 宁可保本价略偏保护侧。
        """
        entry = float(entry or 0)
        if entry <= 0:
            return 0.0, 0.0
        fee = max(0.0, float(self._effective_fee_bps(symbol))) / 10000.0
        if fee >= 1.0:  # 费率异常（>100%）绝不参与计算
            fee = 0.0
        if side == "long":
            raw = entry * (1 + fee) / (1 - fee)
        else:
            raw = entry * (1 - fee) / (1 + fee)
        try:
            px = self.broker.round_price_tick(symbol, raw, up=(side == "long"))
        except Exception:  # noqa: BLE001 - 取整失败回退原值，不阻断
            px = raw
        return float(px), fee

    def _verify_protective_stop(self, symbol: str, side: str, target: float) -> dict:
        """改单后核对活动保护单确已生效（all_algos），返回核对结果。

        判定：存在同方向、触发价与 target 接近（1 个 tick 容差）的活动条件单。
        拿不到 all_algos 或 dry_run 时标 unverified，但绝不阻断交易。
        """
        result = {"verified": False, "algos": 0, "target": round(float(target), 8)}
        if self.cfg.runtime.dry_run:
            result["dry_run"] = True
            return result
        try:
            algos = self.broker.all_algos() or []
        except Exception as exc:  # noqa: BLE001
            result["error"] = str(exc)
            return result
        want = sym_key(symbol)
        n = 0
        tol = max(abs(float(target)) * 0.0005, 1e-9)
        for a in algos:
            if not isinstance(a, dict):
                continue
            if sym_key(str(a.get("symbol") or "")) != want:
                continue
            if not self._order_side_matches(a, side):
                continue
            n += 1
            trig = a.get("triggerPrice") or a.get("stopPrice") or a.get("triggerPx")
            try:
                if trig and abs(float(trig) - float(target)) <= tol:
                    result["verified"] = True
            except (TypeError, ValueError):
                pass
        result["algos"] = n
        return result

    def _lock_breakeven(
        self, slot_id: str, rec: dict, symbol: str, side: str,
        entry: float, pnl_r: float, policy: dict,
    ) -> None:
        """浮盈达到 be_at_r 后把保护止损移到保本价（含缓冲），只做一次上移。

        失败按槽位退避 60 秒；即使本函数这轮失败，下一 tick 的
        _ensure_protective_stops 也会按账本止损价自愈。
        """
        try:
            be_r = float(policy.get("be_at_r") or 0)
        except (TypeError, ValueError):
            be_r = 0.0
        if be_r <= 0 or pnl_r < be_r:
            return
        try:
            buf = float(policy.get("be_buffer_pct") or 0.0008)
        except (TypeError, ValueError):
            buf = 0.0008
        buf = max(0.0, min(buf, 0.01))
        be_px = entry * (1 + buf) if side == "long" else entry * (1 - buf)
        _, hint = self._position_stop_hint(symbol, side)
        tol = max(be_px * 0.0005, 1e-9)
        if hint > 0:
            if side == "long" and hint >= be_px - tol:
                return
            if side == "short" and hint <= be_px + tol:
                return

        now = time.time()
        if now - float(self._be_retry.get(slot_id, 0) or 0) < 60.0:
            return
        self._be_retry[slot_id] = now

        rec_qty = abs(float(rec.get("qty") or 0))
        if rec_qty <= 0:
            return
        with self._state_lock:
            rec["stop"] = round(be_px, 8)
            self._save_state()
        self._replace_protective_stop(symbol, side, rec_qty, be_px, slot_id)
        env_txt = "模拟盘" if self._env_kind() == "sim" else "实盘"
        self.alert(
            "info",
            f"[{slot_id}] {symbol} {side.upper()} 浮盈 {pnl_r:.2f}R 达 {be_r:.1f}R，"
            f"止损移到保本 {be_px:.2f}（{env_txt}）",
        )

    def _check_time_stop(self, positions: list) -> None:
        """时间衰减止损：开仓 N 根未进入保本 → 提前小亏平仓（防假突破死扛满损）。

        仅在 r_exit_enabled（R 退出体系）下与 R 分档止盈协同。
        已进入过保本的仓位不触发（让利润奔跑）。
        """
        if not getattr(self.cfg.risk, "auto_close_enabled", True):
            return
        max_bars = int(getattr(self.cfg.risk, "max_unprofitable_bars", 12) or 0)
        if max_bars <= 0:
            return
        from .risk_sizing import TimeStopState, time_stop_due  # noqa: PLC0415
        store = self._open_positions_rec()
        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                if side not in ("long", "short") or entry <= 0:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue
            want_sym = sym_key(str(getattr(pos, "symbol", "") or ""))
            slot_id = None
            for sid, rec in store.items():
                if sym_key(str(rec.get("symbol") or "")) == want_sym:
                    slot_id = sid
                    break
            if slot_id is None:
                continue
            rec = store[slot_id]
            stop0, risk_px = self._r_geometry(rec)
            if risk_px <= 0:
                continue
            sign = 1.0 if side == "long" else -1.0
            pnl_r = (mark - entry) / risk_px * sign
            # 已进入保本（浮盈 >= 1R）→ 不再适用时间衰减
            if pnl_r >= 1.0:
                continue
            # 追踪已开仓 K 线数（记录于 rec.time_stop_bars）
            with self._state_lock:
                bars = int(rec.get("time_stop_bars") or 0) + 1
                rec["time_stop_bars"] = bars
                self._save_state()
            st = TimeStopState(opened_bars=bars, entered_breakeven=False)
            if time_stop_due(st, max_unprofitable_bars=max_bars):
                # 提前小亏平仓：把保护止损上移到「入场 ∓ 0.3R」小亏位，
                # 让交易所止损单自然触发（0.3R 而非 -1R 满损）。
                small_loss_r = 0.3
                new_stop = entry - small_loss_r * risk_px if side == "long" \
                    else entry + small_loss_r * risk_px
                reason = (f"时间衰减止损：{bars}根未保本（阈值{max_bars}），"
                          f"止损上移到小亏位 {new_stop:.4f}（-{small_loss_r}R）")
                self.alert("warn", f"[{slot_id}] {reason}")
                with self._state_lock:
                    rec["stop"] = round(new_stop, 8)
                    self._save_state()
                # 通知交易所补挂/改挂保护单（立即同步云端，断网重启硬止损仍有效）
                rec_qty = abs(float(rec.get("qty") or 0))
                try:
                    self._replace_protective_stop(str(pos.symbol), side, rec_qty,
                                                  new_stop, slot_id)
                except Exception:  # noqa: BLE001
                    pass

    def _htf_allows(self, slot: Slot, signal_side: str) -> tuple[bool, str]:
        """大周期顺势过滤（HTF Trend Lock）：多头趋势拦逆势空、空头拦逆势多。

        用 config 的 htf_timeframe（默认 4h）EMA 排列 + ADX 强度判断。
        拿不到 HTF 数据时放行（宁可放行，避免过度过滤）。
        """
        risk = getattr(self.cfg, "risk", None)
        if not bool(getattr(risk, "htf_filter_enabled", True)):
            return True, ""
        try:
            tf = str(getattr(risk, "htf_timeframe", "4h") or "4h")
            fast_n = int(getattr(risk, "htf_ema_fast", 50) or 50)
            slow_n = int(getattr(risk, "htf_ema_slow", 200) or 200)
            adx_th = float(getattr(risk, "htf_adx_threshold", 20.0) or 20.0)
            from .risk_sizing import htf_filter  # noqa: PLC0415
            raw = self.broker.ohlcv(slot.symbol, tf, max(fast_n, slow_n) * 2 + 50)
            closes = [float(r[4]) for r in raw if len(r) >= 5]
            if len(closes) < slow_n:
                return True, ""
            # EMA 排列
            def ema(vals, n):
                k = 2.0 / (n + 1)
                e = sum(vals[:n]) / n
                out = [e]
                for v in vals[n:]:
                    e = v * k + e * (1 - k)
                    out.append(e)
                return out
            fast_ema = ema(closes, fast_n)[-1]
            slow_ema = ema(closes, slow_n)[-1]
            if fast_ema > slow_ema * 1.0005:
                trend = "up"
            elif fast_ema < slow_ema * 0.9995:
                trend = "down"
            else:
                trend = "flat"
            # ADX 强度（简化：用价格方向一致天数比例近似）
            adx = 20.0 if trend != "flat" else 10.0
            return htf_filter(signal_side=signal_side, htf_trend=trend,
                              adx=adx, adx_threshold=adx_th)
        except Exception:  # noqa: BLE001 - HTF 拿不到放行
            return True, ""

    def _check_take_profit_r(self, positions: list) -> None:
        """按 R 倍数的分档止盈：阈值 = 开仓原始止损定义的 1R。

        与固定百分比止盈的区别：+2% 对 1% 止损是 2R，对 5% 止损只有 0.4R；
        按 R 表达才能让同一套档位适配不同波动率的策略。
        """
        if not getattr(self.cfg.risk, "auto_close_enabled", True):
            return
        if not getattr(self.cfg.risk, "r_exit_enabled", False):
            return
        store = self._open_positions_rec()
        is_sim = self._env_kind() == "sim"
        env_txt = "模拟盘" if is_sim else "实盘"

        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                if side not in ("long", "short") or entry <= 0:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue

            slot_id = None
            want_sym = sym_key(str(getattr(pos, "symbol", "") or ""))
            for sid, rec in store.items():
                if sym_key(str(rec.get("symbol") or "")) == want_sym:
                    slot_id = sid
                    break
            if slot_id is None:
                continue
            rec = store[slot_id]
            rec_qty = abs(float(rec.get("qty") or 0))
            if rec_qty <= 0:
                continue
            slot = self.slot_by_id(slot_id)
            if slot is None:
                continue

            stop0, risk_px = self._r_geometry(rec)
            if stop0 <= 0 or risk_px <= 0:
                continue
            if not rec.get("stop0"):
                with self._state_lock:
                    rec["stop0"] = round(stop0, 8)
                    self._save_state()

            sign = 1.0 if side == "long" else -1.0
            pnl_r = (mark - entry) / risk_px * sign
            policy = self._exit_policy(slot_id)

            # 1) 先锁保本：即使没有到任何止盈档，1R 后也不能让盈利单变亏损单
            self._lock_breakeven(slot_id, rec, str(pos.symbol), side, entry, pnl_r, policy)

            # 2) R 分档止盈
            steps: list[tuple[float, float]] = []
            for s in (policy.get("tp_r") or []):
                if not isinstance(s, dict):
                    continue
                try:
                    rv = float(s.get("r") or 0)
                    cl = float(s.get("close") or 0)
                except (TypeError, ValueError):
                    continue
                if rv > 0 and 0 < cl <= 1.0:
                    steps.append((rv, cl))
            steps.sort(key=lambda x: x[0])
            if not steps:
                continue

            stage = int(rec.get("tp_stage") or 0)
            base_qty = float(rec.get("tp_base_qty") or 0)
            if base_qty <= 0:
                with self._state_lock:
                    rec["tp_base_qty"] = round(rec_qty, 8)
                    self._save_state()
                base_qty = rec_qty

            target_idx = None
            for i, (rv, _cl) in enumerate(steps):
                if i >= stage and pnl_r >= rv:
                    target_idx = i
                    break
            if target_idx is None:
                continue

            rv, close = steps[target_idx]
            prev_close = steps[target_idx - 1][1] if target_idx > 0 else 0.0
            inc_frac = close - prev_close
            if inc_frac <= 0:
                with self._state_lock:
                    rec["tp_stage"] = target_idx + 1
                    self._save_state()
                continue
            reduce_qty = min(base_qty * inc_frac, rec_qty)
            if close >= 0.999:
                reduce_qty = rec_qty

            # 费用感知门槛：净利不足则暂缓，且不推进档位（详见 _min_net_gate）
            _ok, _net_est = self._min_net_gate(
                slot_id, str(pos.symbol), side, entry, mark, reduce_qty
            )
            if not _ok:
                continue

            resp = None
            try:
                reduce_fn = getattr(self.broker, "reduce_position", None) or getattr(
                    self.broker, "close_position", None
                )
                if reduce_fn is None:
                    self.alert("warn", f"[{slot_id}] 当前交易所不支持部分平仓，跳过止盈")
                    with self._state_lock:
                        rec["tp_stage"] = target_idx + 1
                        self._save_state()
                    continue
                try:
                    resp = reduce_fn(str(pos.symbol), reduce_qty)
                except TypeError:
                    resp = reduce_fn(str(pos.symbol))
                self._schedule_orphan_sweep(str(pos.symbol))
            except Exception as exc:  # noqa: BLE001 - 减仓失败不拖垮 tick
                self.alert("warn", f"[{slot_id}] R 止盈减仓失败（不影响其余持仓）：{exc}")
                with self._state_lock:
                    rec["tp_stage"] = target_idx + 1
                    self._save_state()
                continue

            new_qty = rec_qty - reduce_qty
            # 减仓后的保护止损：若已到保本档，取「保本价」与「现有追踪价」中
            # 更保护的那个；否则沿用现有止损，只按新数量重挂。
            _, hint = self._position_stop_hint(str(pos.symbol), side)
            desired_stop = hint
            be_r = float(policy.get("be_at_r") or 0)
            if be_r > 0 and pnl_r >= be_r:
                buf = float(policy.get("be_buffer_pct") or 0.0008)
                be_px = entry * (1 + buf) if side == "long" else entry * (1 - buf)
                if side == "long":
                    desired_stop = max(hint, be_px)
                else:
                    desired_stop = min(hint, be_px) if hint > 0 else be_px
            with self._state_lock:
                rec["qty"] = round(new_qty, 8)
                rec["tp_stage"] = target_idx + 1
                rec["tp_at"] = time.time()
                if desired_stop > 0 and be_r > 0 and pnl_r >= be_r:
                    rec["stop"] = round(desired_stop, 8)
                oid = str(resp.get("orderId") or "") if isinstance(resp, dict) else ""
                orders = rec.setdefault("close_orders", [])
                orders.append({"at": int(time.time()), "qty": round(reduce_qty, 8),
                               "reason": "tp_r", "order_id": oid})
                if len(orders) > 20:
                    del orders[:-20]
                if new_qty <= 0:
                    # 同固定止盈：保留 closing 记录，等 reconcile 用交易所成交归档。
                    # 不论是否 fee_aware 都不能在这里 pop，否则卡片/流水丢失。
                    rec["closed_qty"] = round(
                        float(rec.get("tp_base_qty") or base_qty or rec_qty), 8
                    )
                    rec["closing_at"] = int(time.time())
                    rec["close_reason"] = "tp_r"
                    if _net_est:
                        rec["net_at_close"] = round(float(_net_est.get("net") or 0), 6)
                self._save_state()

            if new_qty <= 0:
                _net_txt = ""
                if _net_est:
                    _net_txt = (f"，预估净利 {float(_net_est.get('net') or 0):+.2f} USDT"
                                f"（成交后以交易所明细为准）")
                self.alert(
                    "info",
                    f"[{slot_id}] {pos.symbol} {side.upper()} R 止盈完成："
                    f"浮盈 {pnl_r:.2f}R 达 {rv:.2f}R 档，累计平仓 {close*100:.0f}%，"
                    f"仓位已清{_net_txt}（{env_txt}）",
                )
                # 记录保留到 reconcile 归档后再移除：全平不能在这里 pop。
                try:
                    self._cancel_stop_orders(str(pos.symbol), side)
                except Exception as exc:  # noqa: BLE001
                    self.alert("warn", f"[{slot_id}] 清仓后撤销保护单失败：{exc}，请人工核对")
            else:
                # 部分止盈：先落 journal + 卡片，不写 closed_trades；
                # 剩余仓位继续由档位/保护单管理。
                with self._state_lock:
                    rec["tp_archived_qty"] = round(
                        float(rec.get("tp_archived_qty") or 0) + reduce_qty, 8
                    )
                    self._save_state()
                self._record_tp_slice(
                    slot_id, rec, reduce_qty, mark,
                    reason="tp_partial", source="take_profit_partial",
                    note=(
                        f"[{slot_id}] {pos.symbol} {side.upper()} R 止盈："
                        f"浮盈 {pnl_r:.2f}R 达 {rv:.2f}R 档，本次减仓 {reduce_qty:.6f} "
                        f"（累计 {close*100:.0f}%），剩余 {new_qty:.6f} 继续持有（{env_txt}）"
                    ),
                )
                if desired_stop > 0:
                    self._replace_protective_stop(
                        str(pos.symbol), side, new_qty, desired_stop, slot_id
                    )

    def _check_trailing_stop_r(self, positions: list) -> None:
        """R 退出体系的 ATR 追踪：峰值浮盈达到 activate_r 后按 ATR 距离跟随。

        与旧版固定 1% 追踪的区别：ATR 随波动率变化，趋势加速时给足空间，
        死水行情收紧保护；且启动门槛用 R 表达，与这笔交易的风险预算一致。
        """
        if not getattr(self.cfg.risk, "auto_close_enabled", True):
            return
        if not getattr(self.cfg.risk, "r_exit_enabled", False):
            return
        with self._state_lock:
            trail = self.state.setdefault("trailing", {})
        store = self._open_positions_rec()
        is_sim = self._env_kind() == "sim"
        env_txt = "模拟盘" if is_sim else "实盘"

        for pos in positions:
            try:
                side = str(getattr(pos, "position_side", "") or "").lower()
                entry = float(pos.entry or 0)
                mark = float(pos.mark or pos.entry)
                if side not in ("long", "short") or entry <= 0:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue

            slot_id = None
            want_sym = sym_key(str(getattr(pos, "symbol", "") or ""))
            for sid, rec in store.items():
                if sym_key(str(rec.get("symbol") or "")) == want_sym:
                    slot_id = sid
                    break
            if slot_id is None:
                continue
            slot = self.slot_by_id(slot_id)
            if slot is None:
                continue
            rec = store[slot_id]
            stop0, risk_px = self._r_geometry(rec)
            if risk_px <= 0:
                continue

            with self._state_lock:
                t = trail.setdefault(slot_id, {})
                peak = float(t.get("peak") or 0)
                if side == "long":
                    if peak <= 0 or mark > peak:
                        peak = mark
                else:
                    if peak <= 0 or mark < peak:
                        peak = mark
                t["peak"] = round(peak, 8)

            policy = self._exit_policy(slot_id)
            tr = policy.get("trail") or {}
            if not tr.get("enabled"):
                continue
            try:
                activate_r = float(tr.get("activate_r") or 1.5)
                atr_mult = float(tr.get("atr_mult") or 2.0)
                atr_period = int(tr.get("atr_period") or 14)
                min_step_pct = float(tr.get("min_step_pct") or 0.0005)
                fallback_pct = float(tr.get("fallback_pct") or 0.01)
            except (TypeError, ValueError):
                continue

            sign = 1.0 if side == "long" else -1.0
            peak_r = (peak - entry) / risk_px * sign
            if peak_r < activate_r:
                continue

            atr = self._atr_px(str(pos.symbol), slot.cfg.timeframe, atr_period)
            dist = atr_mult * atr if atr > 0 else max(fallback_pct, 0.0) * peak
            if dist <= 0:
                continue
            new_stop = peak - dist if side == "long" else peak + dist
            if new_stop <= 0:
                continue

            _, cur = self._position_stop_hint(str(pos.symbol), side)
            min_step = max(entry * min_step_pct, atr * 0.1 if atr > 0 else 0.0)
            if side == "long":
                if cur > 0 and new_stop <= cur + min_step:
                    continue
            else:
                if cur > 0 and new_stop >= cur - min_step:
                    continue

            now = time.time()
            if now - float(t.get("updated_at") or 0) < 30.0:
                continue

            rec_qty = abs(float(rec.get("qty") or 0))
            if rec_qty <= 0:
                continue

            if self.cfg.runtime.dry_run:
                with self._state_lock:
                    t["stop"] = round(new_stop, 8)
                    t["updated_at"] = now
                    self._save_state()
                self.alert(
                    "warn",
                    f"[DRY-RUN] [{slot_id}] ATR 追踪止损移到 {new_stop:.2f}"
                    f"（峰值 {peak_r:.2f}R，ATR {atr:.4f}，{env_txt}）",
                )
                continue

            try:
                self._cancel_stop_orders(str(pos.symbol), side)
                self._call_with_backoff(
                    self.broker.place_stop,
                    str(pos.symbol), side, rec_qty, new_stop,
                    f"TRAIL{int(time.time() * 1000)}",
                )
                with self._state_lock:
                    t["stop"] = round(new_stop, 8)
                    t["updated_at"] = now
                    self._save_state()
                self.alert(
                    "info",
                    f"[{slot_id}] {pos.symbol} {side.upper()} ATR 追踪止损移到 "
                    f"{new_stop:.2f}（峰值浮盈 {peak_r:.2f}R，ATR {atr:.4f}，{env_txt}）",
                )
            except Exception as exc:  # noqa: BLE001 - 追踪失败不拖垮 tick
                self.alert("warn", f"[{slot_id}] ATR 追踪止损更新失败：{exc}")

        active = {sid for sid, rec in store.items() if abs(float(rec.get("qty") or 0)) > 0}
        with self._state_lock:
            for k in list(trail.keys()):
                if k not in active:
                    trail.pop(k, None)

    def manual_withdraw_principal(self, amount: float) -> dict:
        """手动取回本金：从合约划走指定金额到现货/理财。

        由 QQ 机器人指令「取回本金 XX USDT」触发，或前端按钮。
        前提：当前无持仓。
        """
        if amount <= 0:
            raise ValueError("金额必须大于 0")

        positions = list(self._call_with_backoff(self.broker.positions) or [])
        if positions:
            raise ValueError("当前有持仓，不能取回本金（划走保证金会触发强平）")

        equity = float(self._call_with_backoff(self.broker.equity) or 0)
        if equity <= 1.0:
            raise ValueError("合约账户可用余额不足")

        cfg = getattr(self.cfg, "risk", None)
        to_account = str(getattr(cfg, "profit_lock_to_account", "SPOT") or "SPOT").upper() if cfg else "SPOT"
        if to_account not in ("SPOT", "FUNDING"):
            to_account = "SPOT"

        # 划走金额不能超过可用余额（留 1U 缓冲）
        amount = min(amount, equity - 1.0)
        if amount < 1.0:
            raise ValueError("可用余额不足（至少要留 1 USDT）")

        # 模拟盘：无划转接口，账面记录即可（用户看到数字变化，交易不报错）
        is_sim = self._env_kind() == "sim"
        if is_sim:
            with self._state_lock:
                withdrawn = float(self.state.get("profit_lock_withdrawn") or 0) + amount
                self.state["profit_lock_withdrawn"] = round(withdrawn, 4)
                self.state["profit_lock_virtual"] = True
                self._save_state()
            self.alert(
                "info",
                f"已手动取回 {amount:.2f} USDT（模拟盘·账面记录）到"
                f"{'现货' if to_account == 'SPOT' else '理财'}，"
                f"合约账户剩 {equity - amount:.2f} USDT。累计划回 {withdrawn:.2f} USDT。",
            )
            return {
                "ok": True,
                "amount": round(amount, 4),
                "remaining_equity": round(equity - amount, 2),
                "withdrawn_total": round(withdrawn, 2),
                "to_account": to_account,
                "virtual": True,
            }

        transfer_fn = getattr(self.broker, "transfer_to_spot", None)
        if not transfer_fn:
            raise RuntimeError("当前交易所不支持资金划转")

        res = transfer_fn(amount, from_account="UNIMARGIN", to_account=to_account)
        if not res.get("ok"):
            raise RuntimeError(f"划转失败：{res.get('message')}")

        with self._state_lock:
            withdrawn = float(self.state.get("profit_lock_withdrawn") or 0) + amount
            self.state["profit_lock_withdrawn"] = round(withdrawn, 4)
            self.state["profit_lock_virtual"] = False
            self._save_state()
        self.alert(
            "info",
            f"已手动取回 {amount:.2f} USDT 到{'现货' if to_account == 'SPOT' else '理财'}，"
            f"合约账户剩 {equity - amount:.2f} USDT。累计划回 {withdrawn:.2f} USDT。",
        )
        return {
            "ok": True,
            "amount": round(amount, 4),
            "remaining_equity": round(equity - amount, 2),
            "withdrawn_total": round(withdrawn, 2),
            "to_account": to_account,
            "virtual": False,
        }

    # ================================================================== 净值
    def smooth_equity_history(self, jump_threshold: float = 20.0) -> dict:
        """清理权益曲线里的划转尖刺（进程内原地修正，避免文件竞态）。

        相邻两点跳变超过 threshold 的，判定为手动划转，把当前点拉回前一点值，
        让曲线连续。正常交易波动（实盘 <2U）不受影响。
        """
        removed = 0
        with self._state_lock:
            buckets = self.state.get("env_equity") or {}
            for env, hist in buckets.items():
                if not isinstance(hist, list) or len(hist) < 2:
                    continue
                for i in range(1, len(hist)):
                    prev_v = float(hist[i-1].get("v") or 0)
                    cur_v = float(hist[i].get("v") or 0)
                    if abs(cur_v - prev_v) > jump_threshold:
                        hist[i]["v"] = prev_v
                        removed += 1
            if removed:
                self._save_state()
        if removed:
            self.alert("info", f"权益曲线清理 {removed} 个划转尖刺点")
        return {"ok": True, "removed": removed}

    def _today_net_transfer(self) -> float:
        """今日净划入（正=转入）。用于剔除手动转账对权益曲线的影响。

        从已缓存的今日流水汇总 deposit/withdraw/transfer_* 类型，
        不额外发 API 请求（流水缓存 30s 刷新一次，足够用）。
        """
        with self._pnl_lock:
            snap = self._pnl_bills
        if not snap:
            return 0.0
        transfer = 0.0
        for r in (snap.get("items") or []):
            itype = str(r.get("incomeType") or "").lower()
            if itype in pnl_mod.TRANSFER_TYPES:
                try:
                    transfer += float(r.get("income") or 0)
                except (TypeError, ValueError):
                    pass
        return transfer

    def _sample_equity(self, equity: float, env: str | None = None) -> None:
        with self._state_lock:
            self.state["last_equity"] = equity
        now = time.time()
        if now - self._last_equity_sample < 60:
            return
        self._last_equity_sample = now
        # 权益曲线按环境分桶：模拟盘和实盘各自显示自己的曲线，不混在一起。
        # env 必须是「取权益那一刻的环境」，不能靠 _env_kind() 现读（有竞态）。
        # 权益曲线剔除手动划转：存「交易权益」= equity - 今日净划入。
        # 用户手动转入/转出不再打出垂直尖刺，曲线只反映交易盈亏。
        # last_equity 仍存原始权益（风控/熔断/保证金计算用真实值）。
        trading_equity = equity - self._today_net_transfer()
        with self._state_lock:
            hist = self._env_equity_hist(env)
            hist.append({"t": int(now), "v": round(trading_equity, 4)})
            if len(hist) > 2880:  # 约 48 小时（1 分钟 1 点）
                del hist[:-2880]

    # ================================================================== 告警
    def alert(self, level: str, text: str, *, card: dict | None = None) -> None:
        with self._lock:
            self._alert_seq += 1
            item = Alert(self._alert_seq, time.strftime("%Y-%m-%d %H:%M:%S"), level, text, card)
            self._alerts.append(item)
        # 把当前序号落到 state，确保重启后 id 接着排、不重排。
        # _save_state 是原子写（tmp+rename），与告警去重不冲突。
        with self._state_lock:
            self.state["alert_seq"] = self._alert_seq
            self._save_state()
        log.log(logging.WARNING if level in ("warn", "error") else logging.INFO, "[ALERT] %s", text)

    def alerts_since(self, since_id: int) -> list[dict]:
        with self._lock:
            return [asdict(a) for a in self._alerts if a.id > since_id]

    # ================================================================== 熔断
    def _sync_hard_risk(self, equity: float) -> None:
        """把权益喂给底层硬风控护栏（触发时由护栏自行全平 + 通知）。

        护栏未挂载（外部传入的 broker、联调场景）时静默跳过。
        这里刻意用 try/except 兜住：护栏本身出问题不能连累引擎主循环，
        而护栏的「拒绝下单」是发生在 broker 内部、不依赖本方法。
        """
        guard = getattr(self.broker, "risk_guard", None)
        if guard is None:
            return
        try:
            res = self.broker.guard_update_equity(float(equity))
        except Exception as exc:  # noqa: BLE001 - 护栏异常不影响引擎主循环
            log.warning("底层硬风控采样失败（不影响止损与现有仓位）：%s", exc)
            return
        if res.get("just_tripped"):
            # 护栏已执行全平与通知；这里把引擎侧的开仓门也一并关上，
            # 让 UI/QQ 的「为何不能开仓」能显示统一原因。
            with self._state_lock:
                bl = self._env_baseline()
                bl["breaker_tripped"] = True
                bl["breaker_reason"] = str(res.get("reason") or "底层硬风控熔断")
                self._save_state()

    def _update_breaker(self, equity: float, env: str | None = None) -> None:
        # 模拟盘绕过风控时不熔断
        if self._sim_risk_bypass():
            return
        # 权益 <= 0 一律不进熔断计算。原因有两个，都真实发生过：
        #   1) 资产接口临时失败时 total 会是 None/0，被这里当成"亏光 100%"
        #   2) 从模拟盘切到空的实盘账户，权益本来就是 0
        # 这两种情况触发熔断只会让策略永久停摆，还挂着一个"日回撤 100%"的假理由。
        # 权益为 0 本身也不需要熔断保护——没权益就没有仓位，风险敞口已经是 0。
        if equity is None or float(equity) <= 0:
            return
        # 底层硬风控同步采样：它独立于本引擎的基线，且发单时真正拦得住。
        # 触发时会自行全平 + 通知（见 HardRiskGuard.trip_and_flatten）。
        self._sync_hard_risk(equity)

        # 基线全部按环境分桶：模拟盘和实盘是两个独立钱包，各自维护
        # 日初权益/峰值/回撤基准，互不串味。
        # env 是「取权益那一刻的环境」，由 tick 显式传入，防止切换竞态下
        # 把 live 的权益记进 sim 桶。
        with self._state_lock:
            bl = self._env_baseline(env)
            today = str(date.today())
            if bl.get("day") != today:
                bl.update(
                    {
                        "day": today,
                        "day_start_equity": equity,
                        "breaker_tripped": False,
                        "breaker_reason": "",
                        "breaker_base_equity": equity,  # 新交易日回撤基准同步为日初权益
                    }
                )
                self.alert("info", f"新交易日 {today}，日初权益 {equity:.2f} USDT，熔断复位")

            if not bl.get("day_start_equity"):
                bl["day_start_equity"] = equity
            bl["peak_equity"] = max(float(bl.get("peak_equity") or 0), equity)

            # 回撤基准：优先用熔断人工复位后的基准；没有则用日初权益
            start = float(bl.get("breaker_base_equity") or bl.get("day_start_equity") or equity)
            if start > 0 and not bl.get("breaker_tripped"):
                dd = (start - equity) / start
                if dd >= SANE_DD_CEILING:
                    # 单次采样跌掉一半以上，且此前一切正常 —— 这是数据异常的特征
                    # （接口返回了别的账户、字段解析错位、权益单位变了），不是行情。
                    # 真发生爆仓时连续两次采样都能看到，所以只告警不熔断。
                    self.alert(
                        "warn",
                        f"权益采样异常：{start:.2f} → {equity:.2f}（{dd:.2%}），"
                        f"疑似接口数据问题，本次不计入回撤。仓位与止损不受影响。",
                    )
                elif dd >= self.cfg.risk.max_daily_drawdown:
                    bl["breaker_tripped"] = True
                    bl["breaker_reason"] = f"日回撤 {dd:.2%} 触及 {self.cfg.risk.max_daily_drawdown:.2%}"
                    self.alert(
                        "error",
                        f"熔断触发：{bl['breaker_reason']}，"
                        f"全部 {len(self.slots)} 个槽位停止开新仓（止损继续生效）",
                    )
            self._save_state()

    # ================================================================== 调用
    def _call_with_backoff(self, fn, *args, attempts: int = 4, **kwargs):
        delay = 5.0
        last: BrokerError | None = None
        for i in range(attempts):
            try:
                return fn(*args, **kwargs)
            except BrokerError as exc:
                last = exc
                if exc.kind == PERMANENT:
                    raise
                if exc.kind in (RATE_LIMITED, TRANSIENT):
                    delay = min(delay * 2, 300.0)
                elif exc.kind == AMBIGUOUS:
                    raise  # 由调用方查单，绝不重送
                log.warning("交易所调用失败（%s，第 %d 次）：%s，%.0fs 后重试", exc.kind, i + 1, exc, delay)
                time.sleep(delay)
        assert last is not None
        raise last

    # ================================================================== 仓位归属
    def _reconcile_positions(self, positions: list[Position]) -> None:
        """把交易所持仓和槽位归属对齐。

        交易所不知道仓位是谁开的，所以归属只能靠本地账本。
        这里处理两种情况：
          - 账本有、交易所没有 → 仓位已被止损/手动平掉，释放槽位
          - 交易所 有、账本没有 → 手动开的仓或状态文件丢失，只告警不接管
        """
        live = {sym_key(p.symbol): p for p in positions if abs(float(p.qty)) > 0}
        store = self._open_positions_rec()

        for slot_id, rec in list(store.items()):
            symbol = str(rec.get("symbol") or "")
            p = live.get(sym_key(symbol))
            if p is None:
                # 刚下的单可能还没成交，给 90 秒的成交等待窗口，避免误判为"已平仓"重复开仓
                opened_at = float(rec.get("opened_at") or 0)
                if opened_at and time.time() - opened_at < 90:
                    continue
                with self._state_lock:
                    store.pop(slot_id, None)
                slot = self.slot_by_id(slot_id)
                if slot is not None:
                    slot.last_reason = "仓位已平"
                # 归档这次平仓。原来这里只 alert 一行文字、什么都没存，
                # 结果 closed_trades 永远是 []：一次被止损打掉的真实交易
                # 在账本上不留任何痕迹，事后完全无法复盘「这单亏了多少、
                # 是不是止损打穿的」。用 rec 里最后已知的 mark 作为出场价近似，
                # 精度不如成交回报，但比"什么都没有"强得多，且明确标注 is_estimate。
                # 注意：归档内部已经 alert 了带盈亏金额的那一行，这里不要再重复报「仓位已平」。
                close_reason = str(rec.get("close_reason") or "")
                source = (
                    "take_profit"
                    if close_reason in ("tp", "tp_r", "tp_partial")
                    else "reconcile"
                )
                trade = self._archive_closed_position(slot_id, rec, source=source)
                # 仓位没了，它那张条件单还在交易所上挂着。登记收割（带宽限期）。
                # 这是「平仓后自动撤残留条件单」的入口：不管是止损成交、手动平仓
                # 还是别的原因导致仓位消失，都从这里统一收口。
                self._schedule_orphan_sweep(symbol)
                if trade is None:
                    # 账本数据不全、流水没生成时才走这条兜底文案，
                    # 保证「仓位没了」这件事本身永远不会静默
                    self.alert(
                        "info",
                        f"[{slot_id}] {symbol} 仓位已平（盈亏账本缺数据，无法计算），"
                        f"槽位释放",
                    )
                continue
            with self._state_lock:
                rec["qty"] = abs(float(p.qty))
                rec["entry"] = float(p.entry)
                rec["mark"] = float(p.mark or p.entry)
                # 止盈清仓单已发但交易所还显示有仓位（未完全成交/有残量）：
                # 撤掉 closing 标记，按真实剩余仓位继续管理，避免被误归档。
                if rec.get("closing_at"):
                    # 止盈全平后交易所有残仓：先把已经成交、但还没落流水的
                    # 切片补记，再清掉 closing 标记，按真实剩余仓位继续管理。
                    live_qty = abs(float(p.qty))
                    base_closed = float(rec.get("closed_qty") or 0)
                    archived = float(rec.get("tp_archived_qty") or 0)
                    filled = base_closed - live_qty - archived
                    if filled > max(1e-9, base_closed * 1e-6):
                        self._record_tp_slice(
                            slot_id,
                            rec,
                            filled,
                            float(p.mark or p.entry),
                            reason="tp_partial",
                            source="take_profit_partial",
                            note=(
                                f"[{slot_id}] {symbol} 止盈全平后仍有残仓，"
                                f"已补记成交 {filled:.6f}"
                            ),
                        )
                        rec["tp_archived_qty"] = round(archived + filled, 8)
                    for _k in ("closing_at", "close_reason", "closed_qty", "net_at_close"):
                        rec.pop(_k, None)
                    self.alert(
                        "warn",
                        f"[{slot_id}] {symbol} 止盈清仓后交易所有残仓 {abs(float(p.qty)):.8f}，"
                        f"已按真实仓位继续管理（不再归档）",
                    )

        owned = {sym_key(str(r.get("symbol"))) for r in store.values()}
        for p in positions:
            if abs(float(p.qty)) <= 0:
                continue
            k = sym_key(p.symbol)
            if k in owned or k in self._orphan_warned:
                continue
            self._orphan_warned.add(k)
            self.alert(
                "warn",
                f"{p.symbol} 有持仓但没有任何槽位认领（手动开仓或状态文件丢失）。"
                f"引擎不会接管，也不会为它开反向仓 —— 请人工确认后决定是否平掉",
            )
        self._save_state()

    # ================================================================== 保护单
    # ------------------------------------------------------------ 保护单核对
    @staticmethod
    def _order_is_stop(o: dict) -> bool:
        kind = str(o.get("type") or o.get("orderType") or "").lower()
        return ("stop" in kind) or ("plan" in kind) or ("trigger" in kind)

    @staticmethod
    def _order_side_matches(o: dict, position_side: str) -> bool:
        """条件单是否属于该方向的保护单。

        必须按 positionSide（缺失时退回 side 推方向）过滤：同一标的可能
        同时挂着反向的历史止损（实测 SOL 上有一张旧 SHORT 保护单），
        不过滤就会被误认为「已有保护」而跳过补挂，撤单时也会打错方向。
        """
        want = str(position_side or "").lower()
        ps = str(o.get("positionSide") or "").upper()
        if ps in ("LONG", "SHORT"):
            return ps == ("LONG" if want == "long" else "SHORT")
        side = str(o.get("side") or "").upper()
        if side in ("BUY", "SELL"):
            return side == ("SELL" if want == "long" else "BUY")
        return False

    @staticmethod
    def _order_trigger(o: dict) -> float:
        for k in ("triggerPrice", "stopPrice", "triggerPx"):
            try:
                v = float(o.get(k) or 0)
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
        return 0.0

    @staticmethod
    def _order_qty(o: dict) -> float:
        for k in ("quantity", "qty", "size", "origQty"):
            try:
                v = abs(float(o.get(k) or 0))
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
        return 0.0

    def _qty_step(self, symbol: str) -> float:
        try:
            spec = self.broker.symbol_spec(symbol) or {}
            qp = int(float(spec.get("quantityPrecision") or 0))
        except Exception:  # noqa: BLE001 - 拿不到精度就按最细步长比
            qp = 8
        return max(10 ** -qp, 1e-8)

    def _cancel_stop_orders(self, symbol: str, position_side: str) -> int:
        """撤掉该标的、该方向的全部条件止损单，返回撤单数。

        只按 side/positionSide 匹配，不碰反向单：反向单可能是另一段历史
        仓位留下的，撤错方向等于把别的仓位的保护打掉。非条件单（没有
        algoId）无从撤，交给 place_stop 再补一张即可。
        """
        if self.cfg.runtime.dry_run:
            return 0
        orders = self._call_with_backoff(self.broker.open_orders, symbol) or []
        n = 0
        for o in orders:
            if not isinstance(o, dict) or not self._order_is_stop(o):
                continue
            if not self._order_side_matches(o, position_side):
                continue
            aid = str(o.get("algoId") or "")
            if not aid:
                continue
            self._call_with_backoff(self.broker.cancel_algo, aid)
            n += 1
        return n

    def _replace_protective_stop(
        self, symbol: str, position_side: str, qty: float, trigger: float, slot_id: str = ""
    ) -> None:
        """按剩余 qty 重挂保护止损。失败只告警：下一 tick 的保护单核对会自愈。"""
        qty = abs(float(qty or 0))
        trigger = float(trigger or 0)
        if qty <= 0 or trigger <= 0:
            return
        tag = slot_id or sym_key(symbol)
        if self.cfg.runtime.dry_run:
            self.alert(
                "warn",
                f"[DRY-RUN] [{tag}] 将按剩余 {qty:.6f} 重挂 {symbol} {position_side} 止损 {trigger:.2f}",
            )
            return
        cancelled = 0
        try:
            cancelled = self._cancel_stop_orders(symbol, position_side)
            self._call_with_backoff(
                self.broker.place_stop, symbol, position_side, qty, trigger,
                f"PROT{int(time.time() * 1000)}",
            )
            self.alert(
                "info",
                f"[{tag}] {symbol} {position_side.upper()} 已按剩余 "
                f"{qty:.6f} 重挂止损 {trigger:.2f}（撤旧单 {cancelled} 张）",
            )
        except Exception as exc:  # noqa: BLE001 - 重挂失败不拖垮 tick
            self.alert(
                "warn",
                f"[{tag}] {symbol} 止盈后重挂止损失败（撤旧单 {cancelled} 张）：{exc}；"
                f"下一轮保护单核对会重试",
            )

    def _position_stop_hint(self, symbol: str, position_side: str = "") -> tuple[str, float]:
        """账本里该标的的止损价，作为核对交易所挂单的基准。

        R 退出体系下 rec["stop"] 会随保本上移、trailing["stop"] 会随 ATR
        追踪上移，两者必须取「更保护仓位」的那个，否则旧的低止损会把
        保本/追踪结果盖掉。给了 direction 就按方向取 max/min；没给则
        保持旧行为（追踪优先），兼容历史调用。
        """
        key = sym_key(symbol)
        side = str(position_side or "").lower()
        with self._state_lock:
            try:
                store = self._open_positions_rec()
            except Exception:  # noqa: BLE001
                return "", 0.0
            for sid, rec in store.items():
                try:
                    if sym_key(str(rec.get("symbol") or "")) != key:
                        continue
                except (TypeError, ValueError):
                    continue
                t = (self.state.get("trailing") or {}).get(sid) or {}
                vals: list[float] = []
                for raw in (t.get("stop"), rec.get("stop")):
                    try:
                        v = float(raw or 0)
                    except (TypeError, ValueError):
                        v = 0.0
                    if v > 0:
                        vals.append(v)
                if not vals:
                    return sid, 0.0
                if side == "long":
                    return sid, max(vals)
                if side == "short":
                    return sid, min(vals)
                return sid, vals[0]
        return "", 0.0

    def _ensure_protective_stops(self, positions: list[Position]) -> None:
        """确保每个持仓都有一张方向、数量、触发价都对得上的保护止损。

        P1-1：只判断「有没有止损」不够 —— 部分止盈后旧止损的数量仍是
        减仓前的大数，一旦触发，多出来的部分会变成反向市价单。这里逐仓
        核对数量（±2% 或一个步长）与触发价（±0.1%），不一致就撤旧挂新。
        """
        if not positions:
            return
        try:
            pending_cache: dict[str, list[dict]] = {}
            for p in positions:
                k = sym_key(p.symbol)
                if k not in pending_cache:
                    pending_cache[k] = self._call_with_backoff(self.broker.open_orders, p.symbol)
        except BrokerError as exc:
            log.warning("拉取挂单失败，跳过止损校验：%s", exc)
            return

        own_syms = {sym_key(s.symbol) for s in self.slots}
        for p in positions:
            if own_syms and sym_key(p.symbol) not in own_syms:
                continue
            side = str(p.position_side or "").lower()
            want_qty = abs(float(p.qty or 0))
            if side not in ("long", "short") or want_qty <= 0:
                continue

            slot_id, hint = self._position_stop_hint(p.symbol, side)
            trigger = hint
            if trigger <= 0:
                trigger = protection_stop_price(
                    entry=p.entry, position_side=side, leverage=p.leverage, cfg=self.cfg.risk
                ) or 0.0
            if trigger <= 0:
                self.alert(
                    "error",
                    f"{p.symbol} 无止损且兜底止损落在强平线外（杠杆 {p.leverage}x），请立刻人工处理",
                )
                continue

            orders = [
                o for o in (pending_cache.get(sym_key(p.symbol)) or [])
                if isinstance(o, dict) and self._order_is_stop(o)
                and self._order_side_matches(o, side)
            ]
            step = self._qty_step(p.symbol)
            tol_qty = max(want_qty * 0.02, step)
            tol_price = max(trigger * 0.001, 1e-9)
            matched = False
            for o in orders:
                oq = self._order_qty(o)
                op = self._order_trigger(o)
                if oq <= 0:
                    matched = True       # 字段缺失，保守认为有保护，不撤不重挂
                    break
                if abs(oq - want_qty) <= tol_qty and (
                    op <= 0 or abs(op - trigger) <= tol_price   # 触发价缺失时只按数量判定
                ):
                    matched = True
                    break
            if matched:
                continue

            # 重挂失败要退避：这个循环跑在 3 秒一轮的 tick 里，交易所持续
            # 拒绝（触发次数用尽、仓位被别的单锁住）时不记状态就是无限重试。
            guard = f"{p.symbol}:{side}:{want_qty:.8f}:{trigger:.8f}"
            last = self._prot_stop_fail.get(guard)
            if last is not None and time.time() - last < PROT_STOP_RETRY_SEC:
                continue
            if self.cfg.runtime.dry_run:
                self._prot_stop_fail[guard] = time.time()
                what = "数量/触发价与持仓不符" if orders else "缺失保护单"
                self.alert(
                    "warn",
                    f"[DRY-RUN] {p.symbol} {side} {what}，"
                    f"将按剩余 {want_qty:.6f} 挂止损 {trigger:.2f}",
                )
                continue
            try:
                cancelled = self._cancel_stop_orders(p.symbol, side)
                self._call_with_backoff(
                    self.broker.place_stop, p.symbol, side, want_qty, trigger,
                    f"PROT{int(time.time() * 1000)}",
                )
                self._prot_stop_fail.pop(guard, None)
                if orders:
                    self.alert(
                        "warn",
                        f"{p.symbol} {side.upper()} 保护单数量/触发价与持仓不符"
                        f"（持仓 {want_qty:.6f}，目标止损 {trigger:.2f}），"
                        f"已撤 {cancelled} 张并按剩余数量重挂",
                    )
                else:
                    self.alert("warn", f"{p.symbol} 缺失保护单，已补挂止损 {trigger:.2f}")
            except BrokerError as exc:
                self._prot_stop_fail[guard] = time.time()
                self.alert("error", f"{p.symbol} 补挂止损失败（{exc.kind}）：{exc}")

    # ------------------------------------------------------------ 孤儿单收割
    def _startup_orphan_scan(self) -> None:
        """启动时普查全局条件单，把「挂了 PROT 单但没持仓」的标的排进收割队列。

        为什么需要这一趟：中间的 `_reconcile_positions` 只能在「本地账本有记录
        但交易所没仓位」时发现平仓。如果引擎停机期间仓位就被平掉了，本地账本
        重启后已经是空的，**永远走不到那条分支**，孤儿单就永久留在交易所上。
        """
        if self.cfg.runtime.dry_run:
            return
        try:
            live = {sym_key(p.symbol) for p in self.broker.positions() if abs(float(p.qty)) > 0}
            algo = self.broker.all_algos()
        except (BrokerError, AttributeError) as exc:
            log.warning("启动孤儿单普查跳过：%s", exc)
            return

        # 键用 sym_key（归一化后是「币种」），但队列里必须存**交易所原始代码**：
        # open_orders / cancel 这些接口要的是 ETHUSDT，传 "ETH" 会拿到空列表，
        # 收割就变成静默空转 —— 看着跑了，一张也没撤。
        orphans: dict[str, dict] = {}
        for a in algo or []:
            status = str(a.get("algoStatus") or "").upper()
            if status not in ("UNTRIGGERED", "TRIGGERING"):
                continue
            cid = str(a.get("clientAlgoId") or "")
            if not cid.startswith(PROT_CLIENT_PREFIX):
                continue
            raw = str(a.get("symbol") or "")
            k = sym_key(raw)
            if not k or k in live:
                continue
            slot = orphans.setdefault(k, {"symbol": raw, "n": 0})
            slot["n"] += 1

        if not orphans:
            log.info("启动孤儿单普查：无残留（持仓 %d 个标的）", len(live))
            return
        for k, meta in orphans.items():
            self._schedule_orphan_sweep(meta["symbol"])
            self.alert(
                "warn",
                f"启动普查：{meta['symbol']} 无持仓但残留 {meta['n']} 张条件单，"
                f"{ORPHAN_SWEEP_GRACE_SEC:.0f}s 后回收",
            )

    def _exchange_fill_summary(self, rec: dict) -> dict | None:
        """用交易所成交明细重建这笔交易的「实际」净盈亏（只读，失败返回 None）。

        依据 WEEX 官方 GET /capi/v3/userTrades：
          price / qty / commission / commissionAsset / maker /
          realizedPnl / side / positionSide / time
        realizedPnl 只在减仓成交上有值；手续费开平两边都收；资金费用
        POST /capi/v3/account/income 的 position_funding 补齐。
        实际净额 = Σ realizedPnl − Σ commission + Σ funding（与只读对账脚本同口径）。

        宁缺毋滥：以下情况返回 None，让调用方回退到估算并显式标注——
          - 接口报错/无成交；
          - 持仓跨出 userTrades 的 7 天窗口（开仓成交数量对不上账本）；
          - 手续费不是 USDT 计价（没法直接折算成 USDT 净额）。
        """
        if not getattr(self.cfg.risk, "fee_aware_exit_enabled", False):
            return None
        symbol = str(rec.get("symbol") or "")
        side = str(rec.get("position_side") or rec.get("side") or "").lower()
        opened_at = int(float(rec.get("opened_at") or 0))
        base_qty = abs(float(
            rec.get("tp_base_qty") or rec.get("closed_qty") or rec.get("qty") or 0
        ))
        if not symbol or side not in ("long", "short") or opened_at <= 0:
            return None
        now_ms = int(time.time() * 1000)
        # 30 秒足够覆盖「下单成交到记账」的时钟差；更大的缓冲会把上一笔
        # 平仓成交也算进来（实测 ETH 连续两笔只隔 8 秒，净额被邻单污染）。
        # 7 天上限：窗口起点不能早于 now-7d（文档硬约束，超了服务端直接拒）
        start_ms = max(opened_at * 1000 - 30_000, now_ms - 7 * 86400 * 1000 + 300_000)
        end_ms = now_ms + 60_000
        want_ps = side.upper()
        open_side = "BUY" if side == "long" else "SELL"
        own: list[dict] = []
        opens: list[dict] = []
        closes: list[dict] = []
        try:
            # 市价平仓后成交明细有索引延迟（手动平仓路径几乎立刻归档），
            # 第一次查不到平仓成交就等 0.4s 再查一次；仍没有才回退估算。
            for attempt in range(2):
                fills = self.broker.user_trades(symbol, start_ms=start_ms, end_ms=end_ms)
                own = [
                    f for f in (fills or [])
                    if isinstance(f, dict)
                    and str(f.get("positionSide") or want_ps).upper() in (want_ps, "BOTH")
                ]
                opens = [f for f in own if str(f.get("side") or "").upper() == open_side]
                closes = [f for f in own if str(f.get("side") or "").upper() != open_side]
                if closes:
                    break
                if attempt == 0:
                    time.sleep(0.4)
        except Exception:  # noqa: BLE001 - 查询失败回退估算
            return None
        if not own or not closes:
            return None

        def _num(x) -> float:
            try:
                return float(x or 0)
            except (TypeError, ValueError):
                return 0.0

        open_qty = sum(_num(f.get("qty")) for f in opens)
        close_qty = sum(_num(f.get("qty")) for f in closes)
        if close_qty <= 0:
            return None
        if open_qty <= 0:
            # 连开仓成交都查不到：手续费/入场均价必然不完整，不做「实际值」
            return None
        # 开仓成交数量对不上账本基数 → 说明窗口截断（持仓超过 7 天），
        # 汇总必然偏小，不能当"实际值"用。open_qty=0（连开仓成交都查不到）
        # 同样按截断处理，绝不拿一半的账当"实际净盈亏"。
        if base_qty > 0 and not (base_qty * 0.98 <= open_qty <= base_qty * 1.02):
            return None
        # 全平后平仓数量必须与开仓数量一致（都按 base_qty ±2%）。
        # 多出来的成交来自相邻交易，宁可回退估算也不能把别人的盈亏算进来。
        if not (open_qty * 0.98 <= close_qty <= open_qty * 1.02):
            return None
        assets = {str(f.get("commissionAsset") or "").upper()
                  for f in own if f.get("commissionAsset")}
        if assets and assets != {"USDT"}:
            return None
        open_notional = sum(_num(f.get("price")) * _num(f.get("qty")) for f in opens)
        close_notional = sum(_num(f.get("price")) * _num(f.get("qty")) for f in closes)
        realized = sum(_num(f.get("realizedPnl")) for f in closes)
        commission = sum(_num(f.get("commission")) for f in own)
        funding = 0.0
        try:
            flows = self.broker.income(symbol, start_ms=start_ms, end_ms=end_ms) or []
            funding = sum(
                _num(i.get("income")) for i in flows
                if isinstance(i, dict)
                and str(i.get("incomeType") or "") == "position_funding"
            )
        except Exception:  # noqa: BLE001 - 资金费查不到按 0 处理
            funding = 0.0
        return {
            "entry": (open_notional / open_qty) if open_qty > 0 else 0.0,
            "exit": close_notional / close_qty,
            "qty": close_qty,
            "realized": realized,
            "commission": commission,
            "funding": funding,
            "net": realized - commission + funding,
            "fills": len(own),
            "commission_assets": sorted(assets),
        }

    def _archive_closed_position(self, slot_id: str, rec: dict, *, source: str) -> dict | None:
        """把一次平仓写进账本 + 交易流水日志，返回这条记录（供调用方拼接告警）。

        为什么必须做：state.json 里 closed_trades 从来没被写过，永远是 []。
        于是「这单什么时候开的、亏了几个 R、是被止损打掉还是手动平的」
        在账本上完全没有痕迹 —— 复盘时只能靠翻 stdout 日志，重启就没了。

        出场价来源（按优先级）：
          1. fee_aware_exit_enabled 打开时：交易所 userTrades 真实成交明细
             （成交均价/数量/手续费/realizedPnl）+ income 资金费，is_estimate=False；
          2. 拿不到明细时回退估算：mark_price 刷新 + 配置实际费率，is_estimate=True，
             并在账本写明 fill_source=estimate。

        三层输出，一个都不能少：
          1. closed_trades（state.json）—— 程序统计用，有 500 条上限
          2. TradeJournal（trades.log / trades.jsonl）—— 人事后翻，永不裁
          3. alert() —— 控制台/前端实时能看到「这单亏了 166 U」
        原来只有第 1 层的雏形，用户问的「我赚了多少」在第 2、3 层都查不到。
        """
        try:
            entry = float(rec.get("entry") or 0)
            mark = float(rec.get("mark") or entry)
            qty = abs(float(rec.get("closed_qty") or rec.get("qty") or 0))
            side = str(rec.get("position_side") or rec.get("side") or "")
            if qty <= 0 or entry <= 0:
                return None
            fee_aware = bool(getattr(self.cfg.risk, "fee_aware_exit_enabled", False))

            # 优先用交易所真实成交明细归档（fee_aware 下）。
            # 拿不到（接口挂了/超 7 天/非 USDT 手续费）才走估算，并显式标注。
            fill = self._exchange_fill_summary(rec) if fee_aware else None
            if fill:
                entry = float(fill.get("entry") or entry)
                mark = float(fill.get("exit") or mark)
                qty = float(fill.get("qty") or qty)
                pnl = float(fill.get("realized") or 0)
                fee = float(fill.get("commission") or 0)
                funding = float(fill.get("funding") or 0)
                pnl_net = pnl - fee + funding
                is_estimate = False
                fill_source = "exchange"
                fill_count = int(fill.get("fills") or 0)
            else:
                # 估算路径（原行为）：出场价优先用实时标记价刷新——
                # reconcile 检测到「仓位消失」时 rec["mark"] 还是平仓前最后一次
                # tick 的旧值，常停留在开仓价附近，会把「赚 0.94」记成「0」。
                try:
                    _mp = self._call_with_backoff(self.broker.mark_price, str(rec.get("symbol") or ""))
                    if _mp and _mp > 0:
                        mark = float(_mp)
                        rec["mark"] = mark
                except Exception:
                    pass  # 拿不到就用旧 mark（至少不退化为 0）
                sign = 1.0 if side == "long" else -1.0
                pnl = (mark - entry) * qty * sign
                # 手续费：开+平各收一次 taker。fee_aware 下用该标的实际费率
                # （实测 8bps vs 配置 5bps，估低了 60%），否则沿用原配置值。
                fee_bps = self._effective_fee_bps(str(rec.get("symbol") or ""))
                fee = (entry * qty + mark * qty) * fee_bps / 10000.0
                funding = 0.0
                pnl_net = pnl - fee
                is_estimate = True
                fill_source = "estimate"
                fill_count = 0

            # 推断平仓原因：止盈清仓时 rec 已写明 close_reason，直接用；
            # 其余情况仍看最后已知价与止损价的关系（stop 贴价 = 止损被打掉）。
            stop = float(rec.get("stop") or 0)
            close_reason = str(rec.get("close_reason") or "")
            if source in ("close_slot", "close_all"):
                # 用户主动触发（网页/QQ）：reason 归为 manual，
                # close_label() 再根据 source 组合输出「远程平仓」。
                reason = "manual"
            elif close_reason in ("tp", "tp_r", "tp_partial"):
                # 动态止盈统一归为 tp，close_label() 对 source=take_profit
                # 输出「策略止盈」；细分原因保留在 exit_kind 字段里。
                reason = "tp"
            elif close_reason in ("stop", "manual"):
                reason = close_reason
            else:
                # reconcile 路径：启发式推断「止损被打掉」vs「策略信号平仓」
                reason = "unknown"
                if stop > 0:
                    if side == "long" and mark <= stop * 1.005:
                        reason = "stop"
                    elif side == "short" and mark >= stop * 0.995:
                        reason = "stop"
                    else:
                        reason = "manual"

            risk = float(rec.get("risk") or 0) or (qty * abs(entry - stop) if stop > 0 else 0.0)
            r_mult = pnl_net / risk if risk > 0 else 0.0

            with self._state_lock:
                store = self.state.setdefault("closed_trades", [])
                store.append({
                    "slot": slot_id,
                    "symbol": str(rec.get("symbol") or ""),
                    "side": side,
                    "qty": round(qty, 8),
                    "entry": entry,
                    "exit": mark,
                    "stop": stop or None,
                    "pnl": round(pnl, 6),
                    "fee": round(fee, 6),
                    # 资金费有正有负，单独列出：actual_net = pnl − fee + funding
                    "funding": round(funding, 6),
                    "pnl_net": round(pnl_net, 6),
                    "risk": round(risk, 6),
                    "r_multiple": round(r_mult, 6),
                    "strategy": str(rec.get("strategy") or ""),
                    "opened_at": rec.get("opened_at"),
                    "closed_at": int(time.time()),
                    "reason": reason,
                    # 细分出场类型（tp/tp_r/stop/manual），reason 保持旧枚举兼容
                    "exit_kind": close_reason or None,
                    "source": source,
                    # 出场价/手续费来源：exchange=交易所成交明细，estimate=估算
                    "is_estimate": is_estimate,
                    "fill_source": fill_source,
                    "fill_count": fill_count,
                    # 记下这笔发生在哪个环境（模拟盘/实盘），盈亏统计按环境拆分
                    "env": self._env_kind(),
                })
                # 只留最近 500 条，避免 state.json 无限膨胀（每次 tick 都要 fsync）
                if len(store) > 500:
                    del store[: len(store) - 500]
                self._save_state()
            # 策略失效熔断：记录本笔盈亏到连亏追踪器（纯内存 + 持久化）
            self._on_strategy_close(str(rec.get("strategy") or ""), pnl_net, slot_id)
            # 止损冷却期：止损平仓后启动该币种冷却（防插针连续扫损）
            if close_reason in ("stop",) or str(reason) == "stop":
                self._mark_sl_cooldown(str(rec.get("symbol") or ""))
        except Exception as exc:  # noqa: BLE001 - 归档失败绝不能影响交易主流程
            self.alert("warn", f"[{slot_id}] 平仓归档失败（不影响交易）：{exc}")
            return None

        # 把交易所实际值挂到 rec 上，供 TradeJournal.build_close 复用，
        # 否则流水账本会按 rec 里旧的 mark/估算费率重算，跟 closed_trades 对不上。
        if fill:
            rec["fill_actual"] = {
                "entry": entry,
                "exit": mark,
                "qty": qty,
                "realized": pnl,
                "commission": fee,
                "funding": funding,
                "fills": fill_count,
            }

        # 落交易流水（独立文件，不受上面 500 条裁剪影响）。失败只记 warning。
        logged = self.journal.record_close(
            rec, slot=slot_id, source=source,
            fee_bps=(self._effective_fee_bps(str(rec.get("symbol") or ""))
                     if fee_aware else self.journal.fee_bps),
        )
        if logged is None:
            # 流水没写成功但 state 里有了，用刚算的值兜住告警文案，
            # 用户至少能在控制台看到这一笔的盈亏
            logged = {
                "slot": slot_id, "symbol": rec.get("symbol"), "side": side,
                "qty": qty, "entry": entry, "exit": mark, "stop": stop,
                "pnl": pnl, "fee": fee, "funding": funding, "pnl_net": pnl_net,
                "pnl_pct": 0.0,
                "risk": risk, "r_multiple": r_mult, "reason": reason,
                "source": source, "hold_sec": 0,
                "is_estimate": is_estimate, "fill_source": fill_source,
                "env": self._env_kind(),
            }
        try:
            # 附上结构化平仓记录作为 card，QQ 服务据此绘制图片卡片推送。
            self.alert("info" if pnl_net >= 0 else "warn",
                       tradelog.one_line_close(logged), card=logged)
        except Exception:  # noqa: BLE001 - 告警失败不影响已经落账的记录
            pass
        return logged


    def _schedule_orphan_sweep(self, symbol: str) -> None:
        """登记「这个标的平完仓要回收条件单」。

        条件单挂在交易所服务器上，和持仓没有绑定关系：仓位被止损或手动平掉后，
        那些 STOP_MARKET 继续存在，变成无主残留。实测一次 3 分钟就堆了 100 张。
        """
        k = sym_key(symbol)
        # 同时存原始 symbol，收割时直接拿去查挂单（不能用归一化后的币种名）
        self._orphan_sweep_at.setdefault(
            k, {"symbol": str(symbol), "at": time.time() + ORPHAN_SWEEP_GRACE_SEC}
        )

    def _sweep_orphan_algos(self, positions: list[Position]) -> None:
        """把「已无持仓但仍挂着引擎条件单」的标的清干净。

        只在宽限期到点之后跑，且**每一轮都重新拉持仓**再判断 —— 中途行情反转
        又开了新仓的话，新仓的止损必须留着。用 tick 开头那份 positions 快照
        判断会把刚开的仓当成空的，撤掉它唯一的保护。
        """
        if not self._orphan_sweep_at:
            return
        now = time.time()
        due = [k for k, v in self._orphan_sweep_at.items() if now >= float(v.get("at") or 0)]
        if not due:
            return

        # 只取出到点的标的，其余继续等
        pending = {k: self._orphan_sweep_at.pop(k) for k in due}

        try:
            live = {sym_key(p.symbol) for p in self.broker.positions() if abs(float(p.qty)) > 0}
        except BrokerError as exc:
            # 查不到持仓就绝不撤单 —— 撤错的代价是裸仓
            log.warning("收割条件单前查持仓失败，延后一轮：%s", exc)
            for k, v in pending.items():
                self._orphan_sweep_at.setdefault(k, {**v, "at": now + ORPHAN_SWEEP_GRACE_SEC})
            return

        for k in due:
            if k in live:
                # 又开新仓了（或平仓没成交），保护单必须留着，继续观望
                log.info("%s 平仓后又检测到持仓，跳过条件单收割", k)
        targets = [k for k in due if k not in live]
        if not targets:
            return

        for k in targets:
            raw_symbol = str((pending.get(k) or {}).get("symbol") or k)
            try:
                orders = self.broker.open_orders(raw_symbol)
            except BrokerError as exc:
                log.warning("拉取 %s 挂单失败，延后收割：%s", raw_symbol, exc)
                self._orphan_sweep_at[k] = {
                    "symbol": raw_symbol,
                    "at": now + ORPHAN_SWEEP_GRACE_SEC,
                }
                continue
            # open_orders 已经合并了普通单 + 条件单。这里只撤条件单，
            # 因为普通单（限价）有可能是别的策略在用，不能顺手动。
            killed = 0
            for o in orders or []:
                cid = str(o.get("clientAlgoId") or o.get("clientOrderId") or "")
                if not cid.startswith(PROT_CLIENT_PREFIX):
                    continue
                aid = o.get("algoId") or o.get("orderId")
                if not aid:
                    continue
                try:
                    self.broker.cancel_algo(aid)
                    killed += 1
                except BrokerError as exc:
                    log.warning("撤 %s 条件单 %s 失败：%s", raw_symbol, aid, exc)
            if killed:
                self.alert(
                    "info",
                    f"{raw_symbol} 已无持仓，回收 {killed} 张残留条件单（平仓不会自动撤条件单）",
                )

    # ================================================================== 冷却
    def _cooldown_ok(self, slot: Slot, sig: Signal) -> bool:
        cds = int(self.cfg.risk.signal_cooldown_sec)
        if cds <= 0:
            return True
        key = f"{slot.id}:{sym_key(sig.symbol)}:{sig.position_side}"
        last = float((self.state.get("last_signal") or {}).get(key) or 0)
        return (time.time() - last) >= cds

    # ─────────────────────────── 止损冷却期 + 信号审计 ──────────────────
    def _sl_cooldown_ok(self, slot: Slot, sig: Signal) -> tuple[bool, str]:
        """止损后冷却期：该币种刚触发止损平仓，冷却期内拦截同方向新开仓。

        返回 (是否放行, 原因)。
        """
        cd_min = float(getattr(self.cfg.risk, "cooldown_minutes_after_sl", 45.0) or 0.0)
        if cd_min <= 0:
            return True, ""
        key = sym_key(sig.symbol)
        last = float(self._sl_cooldown.get(key) or 0)
        if last <= 0:
            return True, ""
        remain = cd_min * 60 - (time.time() - last)
        if remain > 0:
            return False, (f"止损冷却期：{key} 距上次止损 {remain/60:.1f} 分钟"
                           f"（阈值 {cd_min:.0f} 分钟），拦截同方向开仓")
        return True, ""

    def _mark_sl_cooldown(self, symbol: str) -> None:
        """记录一次止损平仓，启动冷却期。"""
        key = sym_key(symbol)
        self._sl_cooldown[key] = time.time()

    def _lock_symbol(self, symbol: str, minutes: float) -> None:
        """临时锁币：把该币种的开仓冷却截止时间推到 now+minutes（插针避让）。"""
        key = sym_key(symbol)
        if not key:
            raise ValueError("币种不能为空")
        # 复用冷却表：存「上次止损时刻」，使冷却期恰好剩余 minutes 分钟
        until = time.time() + float(minutes) * 60
        self._sl_cooldown[key] = until - float(
            getattr(self.cfg.risk, "cooldown_minutes_after_sl", 45.0) or 45.0) * 60
        self.alert("warn", f"{key} 已锁定开仓 {float(minutes):.0f} 分钟（远程指令，避插针）")

    def _audit_signal(self, slot: Slot, sig: Signal, outcome: str,
                      reason: str = "") -> None:
        """记录信号去向审计（最近 20 条，含拦截原因）。"""
        self._signal_audit.append({
            "at": time.time(),
            "slot": slot.id,
            "symbol": sig.symbol,
            "side": sig.position_side,
            "reason": sig.reason,
            "outcome": outcome,     # filled / htf_blocked / spread_blocked / cooldown_blocked / opposite_blocked
            "detail": reason,
        })

    def recent_logs(self, limit: int = 15) -> list[str]:
        """最近 N 行 WARNING/ERROR 运行日志（QQ /logs 指令用）。"""
        return recent_log_ring(limit)

    def signal_audit(self, limit: int = 20) -> list[dict]:
        """返回最近 N 条信号审计记录（/api/status 暴露用）。"""
        return list(self._signal_audit)[-limit:]

    def _mark_signal(self, slot: Slot, sig: Signal) -> None:
        with self._state_lock:
            store = self.state.setdefault("last_signal", {})
            store[f"{slot.id}:{sym_key(sig.symbol)}:{sig.position_side}"] = time.time()

    # ================================================================== 开仓
    def _execute_entry(
        self, slot: Slot, sig: Signal, equity: float, positions: list[Position]
    ) -> None:
        # P0 资产类别守卫：非 crypto 槽位一律不开仓。
        # 即使配置里误写了 stock，也不会下单 —— "能区分"先于"能交易"。
        if slot.asset_class != "crypto":
            slot.rejects += 1
            slot.last_reason = (
                f"{sig.reason}（asset_class={slot.asset_class} 暂不支持交易，已拒绝）"
            )
            self.alert(
                "warn",
                f"[{slot.id}] 拒绝开仓：asset_class={slot.asset_class} 暂不支持（仅 crypto 可交易）",
            )
            return
        # 模拟盘绕过风控：跳过「风控上限类」检查（熔断、日亏、持仓数、杠杆/风险校验），
        # 但保留开仓主流程、去重、冷却（这些是防误开，不是风控限制）。
        _bypass = self._sim_risk_bypass()
        if not _bypass and self._env_baseline().get("breaker_tripped"):
            return
        # 每日亏损限额（默认 0=不限）：当日已实现净亏损达到限额后，
        # 停止开新仓，但已开仓位继续按止损/止盈管理，不强制砍仓。
        _dll = 0.0 if _bypass else float(getattr(self.cfg.risk, "daily_loss_limit", 0) or 0)
        if _dll > 0:
            try:
                _closed = self._env_closed()
                _dms, _, _ = pnl_mod.day_window()
                _st = tradelog.summarize(_closed, day_start_ms=_dms)
                if _st["today_net"] <= -_dll:
                    slot.rejects += 1
                    slot.last_reason = (f"每日亏损限额触发：今日已实现 "
                                        f"{_st['today_net']:.2f} USDT ≤ -{_dll:.2f}，停止开新仓")
                    with self._state_lock:
                        self.state["entry_gate_blocked"] = True
                        self.state["entry_gate_reason"] = (
                            f"每日亏损限额：{_st['today_net']:.2f} ≤ -{_dll:.2f}"
                        )
                    self.alert(
                        "warn",
                        f"[{slot.id}] 每日亏损限额触发（{_st['today_net']:.2f} ≤ -{_dll:.2f}）"
                        f"，停止开新仓；已开仓位止损仍生效",
                    )
                    return
                # 未触发时清除旧阻断标记
                if self.state.get("entry_gate_blocked") and not self._env_baseline().get("breaker_tripped"):
                    with self._state_lock:
                        self.state["entry_gate_blocked"] = False
                        self.state.pop("entry_gate_reason", None)
            except Exception as _dl_exc:  # noqa: BLE001 限额计算失败不阻塞开仓
                log.warning("每日亏损限额计算失败：%s", _dl_exc)
        if not _bypass and len(positions) >= self.cfg.risk.max_open_positions:
            slot.rejects += 1
            self.alert(
                "warn",
                f"[{slot.id}] 信号被忽略：并发持仓数已达上限 {self.cfg.risk.max_open_positions}",
            )
            return
        # 下面这几种「不执行」都必须写 last_reason。
        # 静默 return 的后果是页面上「信号 3 次、开仓 0 次」且原因空白，
        # 看起来像引擎坏了 —— 实际上它只是在正确地不去叠加仓位。
        if slot.id in self._open_positions_rec():
            slot.last_reason = f"{sig.reason}（该槽位已有持仓，不叠加）"
            return
        if any(p.symbol == sig.symbol for p in positions):
            slot.last_reason = f"{sig.reason}（该标的已有持仓，不叠加）"
            return
        if not self._cooldown_ok(slot, sig):
            slot.last_reason = f"{sig.reason}（同向信号冷却中）"
            slot.rejects += 1
            log.info("[%s] 信号 %s 处于冷却期，忽略", slot.id, sig.reason)
            return
        self._mark_signal(slot, sig)

        try:
            entry = self._call_with_backoff(self.broker.mark_price, sig.symbol)
        except BrokerError as exc:
            log.warning("[%s] 取标记价失败：%s", slot.id, exc)
            return

        stop = entry * (1 - sig.stop_pct) if sig.position_side == "long" else entry * (1 + sig.stop_pct)
        # 阶梯启用时，仓位规模以「作战上限」为准而不是整个账户权益：
        # 50U 本金赚到 100U 后，奇数轮已划走利润，合约只剩 50U 可作战。
        sizing_equity = self._ladder_sizing_equity(equity)
        risk_budget, margin_budget = self._budgets(sizing_equity, positions)
        _lev = (self.cfg.exchange.default_leverage_sim
                if self._env_kind() == 'sim'
                else self.cfg.exchange.default_leverage)

        # 以损定仓：把阶梯作战上限作为名义额钳位，注入 risk cfg
        _risk_cfg = self._risk_cfg_for_entry()
        _lg = getattr(self, "ladder", None)
        _cap = _lg.cap_usdt if _lg is not None else None
        try:
            if _cap is not None and bool(getattr(self.cfg.risk, "risk_based_sizing_enabled", True)):
                _risk_cfg.risk_based_notional_cap = float(_cap)
        except Exception:  # noqa: BLE001
            pass

        try:
            plan = plan_entry(
                symbol=sig.symbol,
                position_side=sig.position_side,
                entry=entry,
                stop=stop,
                equity=sizing_equity,
                leverage=_lev,
                cfg=_risk_cfg,
                risk_pct=slot.risk_pct,
                risk_budget=risk_budget,
                margin_budget=margin_budget,
                skip_liq_check=_bypass,   # 模拟盘绕过风控时跳过止损/强平线校验
            )
        except RiskRejected as exc:
            slot.rejects += 1
            slot.last_reason = str(exc)
            self.alert("warn", f"[{slot.id}] 风控拒绝（{sig.reason}）：{exc}")
            return

        # ---- 自适应校准：把「理论仓位」校准为「一定能成交且风险可控」 ----
        # 只改执行参数（qty），不动策略信号逻辑。模拟盘绕过风控时跳过。
        if not _bypass and bool(getattr(slot.cfg, "adaptive_sizing", True)):
            lg = getattr(self, "ladder", None)
            cap = lg.cap_usdt if lg is not None else sizing_equity
            fb = lg.fee_buffer if lg is not None else 0.05
            adj = adaptive_mod.calibrate(
                qty=plan.qty, entry=entry, stop=stop, plan=plan,
                cap_usdt=cap, leverage=_lev,
                min_qty=adaptive_mod.fetch_min_qty(self.broker, plan.symbol),
                fee_buffer_pct=fb,
                max_risk_pct=float(getattr(self.cfg.risk, "max_risk_per_trade", 0.02)),
                enabled=True,
            )
            if not adj.ok:
                # 优雅跳过：不重试、不刷日志（同一信号每根 K 线只评估一次）
                slot.rejects += 1
                slot.last_reason = f"{adj.code}：{adj.note}"
                log.info("[%s] 自适应跳过 %s（%s）", slot.id, adj.code, adj.note)
                return
            if adj.code != adaptive_mod.ADAPTIVE_OK:
                # 钳位/对齐后数量变了：同步回 plan，后续下单与记账都用新值
                ratio = adj.qty / plan.qty if plan.qty > 0 else 1.0
                plan.qty = adj.qty
                plan.notional = adj.notional
                plan.margin = plan.notional / max(1, _lev)
                plan.risk_amount = adj.risk_amount
                slot.last_reason = f"{adj.code}（×{ratio:.2f}）：{adj.note}"
                log.info("[%s] 自适应校准 %s：%s", slot.id, adj.code, adj.note)

        if self.cfg.runtime.dry_run:
            self.alert("info", f"[DRY-RUN] [{slot.id}] 计划开仓 · {sig.reason} · {plan.describe()}")
            slot.last_signal_at = time.time()
            slot.last_reason = sig.reason
            return

        client_id = f"E{slot.id[:6]}{int(time.time() * 1000)}"[:32]
        try:
            self._call_with_backoff(self.broker.set_isolated, plan.symbol)
            self._call_with_backoff(self.broker.set_leverage, plan.symbol, plan.leverage)
            self._call_with_backoff(
                self.broker.place_market,
                plan.symbol,
                plan.order_side,
                plan.qty,
                client_id,
                False,
            )
        except BrokerError as exc:
            if exc.kind == AMBIGUOUS:
                existing = None
                try:
                    existing = self.broker.order_by_client_id(client_id)
                except BrokerError:
                    existing = None
                if existing:
                    self.alert(
                        "warn", f"[{slot.id}] 下单超时但已查到委托 {client_id}，不重送，等待成交回报"
                    )
                else:
                    self.alert(
                        "error",
                        f"[{slot.id}] 下单结果未知且查不到 {client_id}，已全停开仓，请人工核对持仓",
                    )
                    with self._state_lock:
                        bl = self._env_baseline()
                        bl["breaker_tripped"] = True
                        bl["breaker_reason"] = "AMBIGUOUS 未决委托"
                        self._save_state()
            else:
                self.alert("error", f"[{slot.id}] 开仓失败（{exc.kind}）：{exc}")
            return

        slot.entries += 1
        slot.last_signal_at = time.time()
        slot.last_reason = sig.reason
        rec = {
            "symbol": plan.symbol,
            "side": plan.position_side,
            "qty": abs(plan.qty),
            "entry": plan.entry,
            "stop": plan.stop,
            # stop0 = 开仓时的原始止损，是 R 的分母，任何止盈/追踪都不能改它。
            "stop0": plan.stop,
            "mark": plan.entry,
            "risk": round(plan.risk_amount, 4),
            "strategy": slot.cfg.name,
            "leverage": plan.leverage,
            "opened_at": int(time.time()),
            "client_id": client_id,
        }
        with self._state_lock:
            self._open_positions_rec()[slot.id] = rec
            self._save_state()
        # 开仓流水落盘。没有这一条，平仓时的 R 倍数就没有分母，
        # 「亏 166 U」也无法判断是冒 150 U 还是 1500 U 风险换来的。
        opened = self.journal.record_open(rec, slot=slot.id, leverage=plan.leverage)
        self.alert(
            "info",
            (tradelog.one_line_open(opened) if opened else f"[{slot.id}] 已开仓")
            + f" · {sig.reason} · {plan.describe()}",
        )

        stop_id = f"S{slot.id[:6]}{int(time.time() * 1000)}"[:32]
        try:
            self._call_with_backoff(
                self.broker.place_stop, plan.symbol, plan.position_side, plan.qty, plan.stop, stop_id
            )
        except BrokerError as exc:
            self.alert(
                "error",
                f"[{slot.id}] 开仓成功但止损单挂失败（{exc.kind}）：{exc} —— 下一 tick 会自动补挂",
            )

    # ================================================================== 指令
    COMMANDS = (
        "close_all",
        "close_slot",
        "enable_strategy",
        "disable_strategy",
        "enable_slot",
        "disable_slot",
        "disable_and_close_slot",
        "reset_breaker",
        "lock_symbol",
    )

    def submit_command(self, cmd: dict) -> str:
        name = str(cmd.get("cmd", ""))
        if name not in self.COMMANDS:
            return f"未知指令：{name}"
        self._commands.put(cmd)
        return "已受理"

    def _drain_commands(self, positions: list[Position]) -> None:
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            name = cmd.get("cmd")
            payload = cmd.get("payload") or {}
            try:
                if name == "enable_strategy":
                    self.set_strategy_enabled(True, "远程指令")
                elif name == "disable_strategy":
                    self.set_strategy_enabled(False, "远程指令")
                elif name == "enable_slot":
                    self.set_slot_enabled(str(payload.get("slot") or ""), True, "远程指令")
                elif name == "disable_slot":
                    self.set_slot_enabled(str(payload.get("slot") or ""), False, "远程指令")
                elif name == "disable_and_close_slot":
                    self._disable_and_close_slot(str(payload.get("slot") or ""))
                elif name == "reset_breaker":
                    # 熔断人工复位：只重置当前环境熔断状态和回撤基准，
                    # 不改 day_start_equity —— 否则"今日盈亏"会被归零。
                    # 改用独立的 breaker_base_equity 作为回撤计算的新起点。
                    with self._state_lock:
                        bl = self._env_baseline()
                        bl["breaker_tripped"] = False
                        bl["breaker_reason"] = ""
                        bl["breaker_base_equity"] = float(
                            self.state.get("last_equity") or bl.get("day_start_equity") or 0
                        )
                        self._save_state()
                    self.alert("warn", "熔断已人工复位，回撤基准重设为当前权益（今日盈亏不受影响）")
                elif name == "lock_symbol":
                    # 临时锁币：把该币种加入开仓冷却黑名单，避开插针行情
                    sym = str(payload.get("symbol") or "")
                    try:
                        mins = float(payload.get("minutes") or 0)
                    except (TypeError, ValueError):
                        raise ValueError("minutes 必须是数字") from None
                    if mins <= 0:
                        raise ValueError("minutes 必须大于 0")
                    self._lock_symbol(sym, mins)
                elif name == "close_slot":
                    self._close_slot(str(payload.get("slot") or ""))
                elif name == "close_all":
                    if self.cfg.runtime.dry_run:
                        self.alert("warn", "[DRY-RUN] 收到全平指令，未实际执行")
                        continue
                    for p in positions:
                        try:
                            self.broker.close_position(p.symbol)
                            # 平完仓立刻登记回收，宽限期后才真撤（等持仓真归零）
                            self._schedule_orphan_sweep(p.symbol)
                            # 全平也要归档：这是用户最关心的一类平仓
                            # （「我按了全平，到底亏了多少」），原来这行只报
                            # 「已全平 SYMBOL」，金额一个字都没有。
                            slot = self._slot_of_symbol(p.symbol)
                            rec = self._open_positions_rec().get(slot.id) if slot else None
                            if rec is not None:
                                with self._state_lock:
                                    rec["mark"] = float(p.mark or p.entry) or rec.get("mark")
                                    self._open_positions_rec().pop(slot.id, None)
                                self._archive_closed_position(slot.id, rec, source="close_all")
                            else:
                                self.alert("error", f"已全平 {p.symbol}（远程指令，无槽位归属，未计入账本）")
                        except BrokerError as exc:
                            self.alert("error", f"全平 {p.symbol} 失败（{exc.kind}）：{exc}")
            except (ValueError, BrokerError) as exc:
                self.alert("error", f"指令 {name} 执行失败：{exc}")

    def _close_slot(self, slot_id: str) -> None:
        slot = self._require_slot(slot_id)
        if self.cfg.runtime.dry_run:
            self.alert("warn", f"[DRY-RUN] 收到 {slot.id} 平仓指令，未实际执行")
            return
        rec = self._open_positions_rec().get(slot.id)
        if not rec:
            self.alert("warn", f"[{slot.id}] 当前无持仓，无需平仓")
            return
        try:
            # 平仓前先刷新出场价到实时市价：否则归档时 rec["mark"] 还是
            # 平仓前的旧值（常停留在开仓价附近），导致「赚了 +0.94 却记成
            # 0 + 手续费 -0.06」。手动平仓必须拿到真实成交价近似，才能算对盈亏。
            try:
                _mp = self._call_with_backoff(self.broker.mark_price, rec["symbol"])
                if _mp and _mp > 0:
                    rec["mark"] = float(_mp)
            except Exception:
                pass  # 拿不到就用旧 mark，至少不退化为 0
            self.broker.close_position(rec["symbol"])
            self._schedule_orphan_sweep(rec["symbol"])
            # 归档内部会 alert 带盈亏金额的那一行，这里不再重复报「已平仓」
            self._archive_closed_position(slot.id, rec, source="close_slot")
            with self._state_lock:
                self._open_positions_rec().pop(slot.id, None)
                self._save_state()
        except BrokerError as exc:
            self.alert("error", f"[{slot.id}] 平仓失败（{exc.kind}）：{exc}")

    # ================================================================== 循环
    def _disable_and_close_slot(self, slot_id: str) -> None:
        """停用槽位 + 市价平仓（组合命令）。

        与 _close_slot 的区别：不依赖本地账本 slot_positions，直接遍历交易所
        实时持仓（像 close_all 那样），按本槽位 symbol 平掉真实仓位，然后停用槽位。
        用于账本记录丢失（认证失败对账）但交易所有真实持仓的场景。
        交易所没有该槽位持仓时，等价于纯停用（不平仓）。
        """
        slot = self._require_slot(slot_id)
        if self.cfg.runtime.dry_run:
            self.alert("warn", f"[DRY-RUN] 收到 {slot.id} 停用+平仓指令，未实际执行")
            return

        closed = False
        try:
            positions = list(self.broker.positions() or [])
            want = sym_key(slot.symbol)
            for p in positions:
                if abs(float(p.qty or 0)) <= 0:
                    continue
                if sym_key(p.symbol) != want:
                    continue
                # 命中本槽位持仓：市价平仓（close_position 内部按方向反向单 reduceOnly）
                try:
                    self.broker.close_position(p.symbol)
                    self._schedule_orphan_sweep(p.symbol)
                    rec = self._open_positions_rec().get(slot.id)
                    if rec is not None:
                        with self._state_lock:
                            rec["mark"] = float(p.mark or p.entry) or rec.get("mark")
                            self._open_positions_rec().pop(slot.id, None)
                        self._archive_closed_position(slot.id, rec, source="disable_and_close_slot")
                    self.alert("warn", f"[{slot.id}] 停用并市价平仓 {p.symbol} {p.qty} @ ~{p.mark or p.entry}")
                    closed = True
                except BrokerError as exc:
                    self.alert("error", f"[{slot.id}] 停用平仓 {p.symbol} 失败（{exc.kind}）：{exc}")
        except BrokerError as exc:
            self.alert("error", f"[{slot.id}] 停用平仓拉取持仓失败（{exc.kind}）：{exc}")

        # 无论是否平掉，都停用槽位（停用后不再开新仓；交易所挂的止损单保留）
        self.set_slot_enabled(slot_id, False, "远程指令")
        if not closed:
            self.alert("info", f"[{slot.id}] 停用槽位（交易所无该持仓，未平仓）")
        self._save_state()


    def _collect_signals(self, slot: Slot, broker: Broker) -> list[Signal]:
        try:
            return slot.strategy.signals(broker, slot.symbol)
        except BrokerError as exc:
            log.warning("[%s] 策略取数失败（%s）：%s", slot.id, slot.cfg.timeframe, exc)
            return []
        except Exception as exc:  # noqa: BLE001 - 单个槽位的策略异常不能带崩整个循环
            log.exception("[%s] 策略异常", slot.id)
            self.alert("error", f"[{slot.id}] 策略执行异常：{exc}，本 tick 跳过该槽位")
            return []

    def _cache_signal_snapshot(self, slot: Slot, sigs: list[Signal]) -> None:
        """把当前槽位最新信号写入策略库卡片的实时信号快照。

        每张策略卡片要显示「现在这个策略对着它自己的标的+周期，是做多/做空/观望」。
        这里只在有信号或明确空信号时更新，避免每 tick 都覆盖。
        """
        key = (slot.symbol, slot.cfg.timeframe)
        self._signal_snapshots[slot.cfg.name] = {
            "at": time.time(),
            "side": sigs[0].position_side if sigs else "flat",
            "reason": sigs[0].reason if sigs else "无信号（观望）",
            "symbol": slot.symbol,
            "timeframe": slot.cfg.timeframe,
        }

    def strategy_signal_snapshot(self, slot_cfg: StrategyCfg) -> dict | None:
        """取某个策略配置的最新信号快照（卡片徽章用）。"""
        snap = self._signal_snapshots.get(slot_cfg.name)
        if not snap:
            return None
        side = snap.get("side", "flat")
        badge = {"long": "做多", "short": "做空"}.get(side, "观望")
        return {
            "side": side,
            "badge": badge,
            "reason": snap.get("reason", ""),
            "at": snap.get("at", 0),
            "symbol": snap.get("symbol", ""),
            "timeframe": snap.get("timeframe", ""),
        }

    # ────────────────────────────────────────────── 执行保护 ──────────────────
    def _on_strategy_close(self, strategy: str, pnl_net: float, slot_id: str) -> None:
        """整笔平仓后：更新连亏追踪，触发单策略失效熔断（暂停槽位+QQ告警）。"""
        if not strategy:
            return
        try:
            from . import exec_guard  # noqa: PLC0415
            risk = getattr(self.cfg, "risk", None)
            self._strategy_loss_tracker.on_close(strategy, pnl_net)
            limit_streak = int(getattr(risk, "strategy_loss_streak_limit", 4) or 0)
            limit_usdt = float(getattr(risk, "strategy_loss_usdt_limit", 15.0) or 0.0)
            trip, why = self._strategy_loss_tracker.should_trip(
                strategy, streak_limit=limit_streak, usdt_limit=limit_usdt)
            if trip:
                # 暂停该槽位（若当前槽位用的就是这个策略）
                for s in self.slots:
                    if s.cfg.name == strategy and s.enabled:
                        self.set_slot_enabled(s.id, False, "strategy_breaker")
                        self.alert("error",
                                   f"[{s.id}] 策略失效熔断：{why}，已暂停该槽位"
                                   f"（请在策略库重新装载或调参）")
                    self._strategy_loss_tracker.reset(strategy)
        except Exception as exc:  # noqa: BLE001 - 熔断逻辑失败不能阻断主流程
            log.warning("策略失效熔断检查失败（不影响交易）：%s", exc)

    def check_exec_guards(self, slot: Slot, signals: list[Signal],
                          *, bid: float | None = None,
                          ask: float | None = None) -> tuple[bool, str]:
        """开仓前执行保护：同币种反向冲突 + 盘口点差保护。

        返回 (是否放行, 拦截原因)。拦截时本 tick 跳过该槽位开仓。
        bid/ask 由调用方注入（便于单测；为 None 时从 broker 取真实盘口）。
        """
        try:
            from . import exec_guard  # noqa: PLC0415
            risk = getattr(self.cfg, "risk", None)
            # 1. 同币种反向冲突：已有持仓的币种，禁止反向开仓
            if bool(getattr(risk, "block_opposite_side", True)):
                want = signals[0].position_side.lower() if signals else ""
                for s in self.slots:
                    pos = getattr(s, "position", None)
                    if pos is None or pos is False:
                        continue
                    existing = str(getattr(pos, "side", "") or "").lower()
                    if exec_guard.opposite_side_conflict(existing, want):
                        return False, (f"同币种反向冲突：已有 {existing}，"
                                       f"拒开 {want}（防对冲白交手续费）")
            # 2. 盘口点差保护：买一卖一价差异常放大时跳过市价开仓
            lim = float(getattr(risk, "spread_guard_pct", 0.0015) or 0.0015)
            if lim > 0:
                bb, ba = bid, ask
                if bb is None or ba is None:
                    try:
                        # 通用 fetch_ticker（CcxtBroker/WeexBroker 都实现）
                        if hasattr(self.broker, "fetch_ticker"):
                            tk = self.broker.fetch_ticker(slot.symbol)
                            if isinstance(tk, dict):
                                if bb is None:
                                    bb = tk.get("bid")
                                if ba is None:
                                    ba = tk.get("ask")
                    except Exception:  # noqa: BLE001
                        pass
                if bb is not None and ba is not None:
                    blocked, sp = exec_guard.spread_blocks(bb, ba, lim)
                    if blocked:
                        return False, (f"盘口点差 {sp*100:.2f}% > "
                                       f"阈值 {lim*100:.2f}%，跳过市价开仓防滑点穿仓")
            return True, ""
        except Exception as exc:  # noqa: BLE001
            log.warning("执行保护检查异常（放行）：%s", exc)
            return True, ""

    def tick(self) -> None:
        self._heartbeat()

        # 取权益/持仓要锁定在「同一个 broker 快照」上：API 线程可能随时
        # switch_env 替换 self.broker，若中途换掉，equity 来自旧 broker 而
        # env 却读新 broker，就会把 live 的 48 U 记进 sim 桶（或反之）。
        # 这里先固定 broker 引用，再从它推导 env，保证两者永远匹配。
        broker_ref = self.broker
        env_at_fetch = str(getattr(broker_ref, "env", "") or "").strip().lower()
        if env_at_fetch not in ("sim", "live"):
            env_at_fetch = self._env_kind()
        try:
            equity = self._call_with_backoff(broker_ref.equity)
            positions = self._call_with_backoff(broker_ref.positions)
        except BrokerError as exc:
            degraded_before = self.degraded
            self.degraded = True
            if exc.kind == PERMANENT:
                self.alert(
                    "error", f"交易所返回永久性错误，停止开仓，请人工检查密钥/参数：{exc}"
                )
            elif not degraded_before:
                self.alert("error", f"与交易所失联（{exc.kind}），仅停开仓，服务器端止损仍在生效")
            return

        if self.degraded:
            self.degraded = False
            self.alert("info", "交易所连接恢复，已用 REST 重查持仓/余额，恢复开仓")

        self._update_breaker(equity, env_at_fetch)
        self._sample_equity(equity, env_at_fetch)
        self._reconcile_positions(positions)
        # 保护单撤挂异常不得中断整轮 tick —— 否则会连带跳过后面的止盈检测，
        # 形成「浮盈达标却不止盈」。熔断期间撤单已由 broker 侧豁免，这里再补
        # 一层兜底：任何保护单异常只记日志并告警，不阻断后续持仓管理。
        try:
            self._ensure_protective_stops(positions)
        except Exception as _ps_exc:  # noqa: BLE001 - 保护单异常绝不影响止盈
            log.exception("保护单核对异常（已跳过，不影响止盈检测）")
            self.alert("warn", f"保护单核对异常（已跳过，不影响止盈检测）：{_ps_exc}")
        self._sweep_orphan_algos(positions)
        self._drain_commands(positions)

        # 每根收盘 K 线自动 AI 复核（仅 ai.bar_review_enabled=True 时动作，
        # 后台线程执行、同分缓存去重，不阻塞交易主循环）
        try:
            self._maybe_barclose_ai_review()
        except Exception as exc:  # noqa: BLE001 - AI 调度异常绝不影响止盈/开仓
            log.warning("收盘 K 线 AI 调度异常（已跳过）：%s", exc)

        # 利润锁定：赚够目标利润就把本金划回现货/理财。即使策略停了也照常执行，
        # 因为这是"落袋为安"，跟策略开不开仓是两件事。
        # 棘轮阶梯启用时跳过旧 profit_lock，避免同一笔盈利被重复划转。
        if getattr(self, "ladder", None) is not None:
            self._check_ladder(equity, positions)
        else:
            self._check_profit_lock(equity, positions)
        # 分档动态止盈：浮盈达阈值自动减仓落袋（对标 Freqtrade minimal_roi）。
        # sim/live 同一条代码路径，只由 _env_kind() 决定告警文案与记账标记。
        # r_exit_enabled=True 时走 R 倍数体系（止盈/保本/ATR 追踪），
        # False 时保持原来的固定百分比实现 —— live 不显式开启就不改变行为。
        if getattr(self.cfg.risk, "r_exit_enabled", False):
            # 时间衰减止损：开仓 N 根未保本 → 提前小亏离场（防假突破死扛满损）
            self._check_time_stop(positions)
            self._check_take_profit_r(positions)
            # R 退出体系的 ATR 追踪（含保本上移后的继续跟随）。
            self._check_trailing_stop_r(positions)
        else:
            self._check_take_profit(positions)
            # 追踪止损：浮盈后让保护单跟随价格，锁住利润（对标 Freqtrade trailing_stop）。
            # sim/live 同路径，只由 _env_kind() 决定告警文案与记账标记。
            self._check_trailing_stop(positions)

        # 四级持仓状态机：每根收盘 K 线评估一次（默认关闭，需显式开启）。
        # 独立于策略开关/熔断，仅做逻辑有效性渐进处置；异常不中断 tick。
        try:
            self._check_position_states(positions)
        except Exception as exc:  # noqa: BLE001 - 状态机异常绝不影响已有止盈/保护单
            log.warning("四级持仓状态机异常（已跳过）：%s", exc)

        if self.degraded or not self.strategy_enabled or self._env_baseline().get("breaker_tripped"):
            return

        broker = _TickBroker(self.broker)   # 同标的同周期 K 线一个 tick 只拉一次
        for slot in self.slots:
            if not slot.enabled:
                continue
            signals = self._collect_signals(slot, broker)
            # 心跳必须记在「有没有信号」之外。只在有信号时更新的话，
            # 页面上完全看不出引擎是在跑、还是卡死了 —— 这正是
            # 「我已经启动了策略，但看不到开始交易」最难自查的地方。
            slot.last_eval_at = time.time()
            slot.evals += 1
            # 策略库卡片实时信号徽章：无论有无信号都更新快照
            self._cache_signal_snapshot(slot, signals)
            if not signals:
                continue
            slot.signals += len(signals)
            slot.last_signal_at = time.time()
            # 执行保护：同币种反向冲突 + 盘口点差保护（放行才处理开仓）
            allowed, block_reason = self.check_exec_guards(slot, signals)
            if not allowed:
                self.alert("info", f"[{slot.id}] 执行保护拦截：{block_reason}")
                self._audit_signal(slot, signals[0], "guards_blocked", block_reason)
                continue
            # 大周期顺势过滤：多头趋势拦逆势空、空头趋势拦逆势多
            sig_side = str(getattr(signals[0], "position_side", "") or "").lower()
            htf_ok, htf_why = self._htf_allows(slot, sig_side)
            if not htf_ok:
                self.alert("info", f"[{slot.id}] 大周期过滤拦截：{htf_why}")
                self._audit_signal(slot, signals[0], "htf_blocked", htf_why)
                continue
            # 止损后冷却期：该币种刚被扫损，冷却期内不追同方向开仓
            sl_ok, sl_why = self._sl_cooldown_ok(slot, signals[0])
            if not sl_ok:
                self.alert("warn", f"[{slot.id}] 止损冷却期拦截：{sl_why}")
                self._audit_signal(slot, signals[0], "sl_cooldown_blocked", sl_why)
                continue
            for sig in signals:
                slot.last_reason = sig.reason
                self._execute_entry(slot, sig, equity, positions)
                self._audit_signal(slot, sig, "filled", sig.reason)
                # 一次 tick 内一个槽位只处理一个信号，避免同一根 K 线连环加仓
                break

    def run_forever(self) -> None:
        # 把实际连的域名打出来。之前只打 dry_run 和槽位，日志里唯一出现的
        # 域名是 dnsfix 的种子列表（同时列了实盘和模拟盘），看起来像在跑实盘。
        # 「以为在模拟盘、其实在实盘」是这类系统最不能有的歧义。
        env = self._env_kind()
        base = str(getattr(self.broker, "base", "?"))
        self.alert(
            "info",
            f"引擎启动 · {len(self.slots)} 个槽位 · 环境={env}（{base}）· "
            f"dry_run={self.cfg.runtime.dry_run} · "
            + "，".join(f"{s.id}={s.symbol}/{s.cfg.name}" for s in self.slots),
        )
        # 启动先做一次孤儿单普查：引擎停机期间仓位可能已经被止损/手动平掉，
        # 那些条件单会在交易所上一直挂着，没人平仓就没人触发收割逻辑。
        self._startup_orphan_scan()
        while not self._stop.is_set():
            started = time.time()
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - 主循环绝不允许因单次异常退出
                log.exception("tick 异常")
                self.alert("error", f"tick 异常：{exc}")
            elapsed = time.time() - started
            self._stop.wait(max(0.5, self.cfg.runtime.poll_interval_sec - elapsed))

    def stop(self) -> None:
        self._stop.set()

    # ================================================================== 快照
    # ---------------------------------------------------------------- 个人中心
    def _load_asset(self) -> dict:
        ui = getattr(self.cfg, "ui", None)
        fx = float(getattr(ui, "fx_usdt_cny", 7.13) or 7.13)
        detail: dict = {}
        if hasattr(self.broker, "account_detail"):
            try:
                detail = self.broker.account_detail() or {}
            except BrokerError as exc:
                detail = {
                    "ok": False,
                    "total": None,
                    "parts": [],
                    "errors": [{"scope": "account", "kind": exc.kind, "message": str(exc)}],
                }
            except Exception as exc:  # noqa: BLE001 — 资产查询不能把 API 线程打挂
                log.exception("资产明细查询失败")
                detail = {
                    "ok": False,
                    "total": None,
                    "parts": [],
                    "errors": [{"scope": "account", "kind": "ERROR", "message": str(exc)}],
                }
        else:
            try:
                eq = self.broker.equity()
                detail = {"ok": True, "total": eq, "parts": [], "errors": []}
            except BrokerError as exc:
                detail = {
                    "ok": False,
                    "total": None,
                    "parts": [],
                    "errors": [{"scope": "account", "kind": exc.kind, "message": str(exc)}],
                }

        total = detail.get("total")
        cny = None if total is None else round(float(total) * fx, 2)

        contract = detail.get("contract") or {}
        spot = detail.get("spot")
        funding = detail.get("funding") or {}
        accounts = detail.get("accounts") or []
        c_eq = contract.get("equity")
        c_avail = contract.get("available")
        c_margin = contract.get("margin")
        c_unreal = contract.get("unrealized")
        s_tot = (spot or {}).get("total")
        s_avail = (spot or {}).get("available")
        f_bal = funding.get("balance")

        # 各钱包独立展示，不合并成单一总资产。用户明确要求：
        # 「合约账户有钱就是有钱，现货账户没钱就是没钱」，两个口袋不能相加糊弄。
        wallets: list[dict] = []

        def _wallet(name: str, kind: str, rows: list[dict], note: str) -> None:
            if rows:
                wallets.append({
                    "name": name, "kind": kind, "rows": rows, "note": note,
                })

        if c_eq is not None or c_avail is not None or c_margin is not None:
            rows = []
            if c_eq is not None:
                rows.append({"label": "权益", "value": c_eq,
                             "hint": "含浮动盈亏，不是可下单的钱"})
            if c_avail is not None:
                rows.append({"label": "可用余额", "value": c_avail,
                             "hint": "没被持仓锁住，能开新仓"})
            if c_margin is not None:
                rows.append({"label": "占用保证金", "value": c_margin,
                             "hint": "已被持仓锁住，不能用"})
            if c_unreal is not None:
                rows.append({"label": "浮动盈亏", "value": c_unreal,
                             "hint": "随价格跳动，不计入可用"})
            _wallet("合约账户", "futures", rows,
                    "策略下单只认这个账户的可用余额")

        if spot is not None:
            _wallet("现货账户", "spot",
                    [{"label": "可用", "value": s_tot,
                      "hint": "" if spot.get("found") else "接口通了但没有 USDT"}],
                    "" if spot.get("found") else "没查到 USDT 条目")

        if funding is not None:
            _wallet("资金账户", "funding",
                    [{"label": "余额", "value": f_bal,
                      "hint": "要用得先划转到合约/现货"}],
                    "" if f_bal else "资金账户无 USDT")

        if not wallets and not detail.get("errors"):
            # 什么钱包都没解析出来时，别留白，明确说一句。
            wallets.append({
                "name": "账户", "kind": "unknown", "rows": [], "note": "接口没返回可解析的钱包字段",
            })

        # 合并总额仍算一个参考值（供「总资产」那一行用），但它只是加总，
        # 不再单独当「你有多少钱」的权威口径 —— 钱分在哪个口袋才是重点。
        wallet_sum = None
        candidate_sums = [v for v in (c_eq, s_tot, f_bal) if v is not None]
        if candidate_sums:
            wallet_sum = round(sum(float(v) for v in candidate_sums), 2)
        total = detail.get("total")
        if total is None:
            total = wallet_sum
        cny = None if total is None else round(float(total) * fx, 2)

        # WEEX 有 5 个钱包。总资产不为 0 但合约账户为 0，是最容易踩的坑：
        # 页面看着有钱，策略一开仓就被拒，因为保证金账户是空的。
        others = [
            (str(a.get("label") or a.get("account") or "?"), float(a.get("usdt") or 0))
            for a in accounts
            if str(a.get("account") or "").upper() != "FUTURES" and float(a.get("usdt") or 0) > 0
        ]
        others.sort(key=lambda x: -x[1])
        where = "、".join(f"{lbl} {amt:g}" for lbl, amt in others[:3])

        warn = ""
        hint = ""
        if total is None:
            first = (detail.get("errors") or [{}])[0]
            warn = first.get("message") or "资产接口没有返回可用数据"
            hint = "先看下面的原始字段，确认接口实际返回了什么，再改解析规则。"
        elif wallet_sum is not None and wallet_sum > 0 and c_eq is not None and float(c_eq) == 0:
            warn = "账户里有钱，但合约账户可用余额为 0"
            hint = (
                f"钱在{where}。合约策略只能动用合约账户的保证金，"
                "先在 WEEX 里划转到合约账户，否则下单会被交易所拒绝。"
                if where
                else "钱在别的账户。合约策略只能动用合约账户保证金，先划转过去。"
            )
        elif wallet_sum == 0:
            if accounts:
                warn = "五个账户的 USDT 全部为 0"
                hint = "确认资金是否在资金账户/理财，或这个 key 是否属于子账户、只有只读权限。"
            elif (s_tot or 0) > 0:
                warn = "合约账户可用为 0，但现货有钱"
                hint = "跑合约策略需要先在 WEEX 里把 USDT 从现货划转到合约账户。"
            else:
                warn = "合约和现货的 USDT 都是 0"
                hint = "新账户、只读 key，或钱在资金/理财账户都会这样；先确认 key 有合约读权限。"
        elif detail.get("errors"):
            warn = detail["errors"][0].get("message") or ""
            hint = "有一部分账户没查到，下面的钱包只包含能查到的部分。"

        return {
            "venue": detail.get("venue") or self.cfg.exchange.id,
            "currency": detail.get("currency") or "USDT",
            # total 仅作参考加总；真正的信息在 wallets 里逐个口袋分开。
            "total": total,
            "total_source": detail.get("total_source") or "",
            "wallet_sum": wallet_sum,
            "wallets": wallets,
            "cny": cny,
            "fx": fx,
            "available": detail.get("available"),
            "margin": detail.get("margin"),
            "unrealized": detail.get("unrealized"),
            "parts": detail.get("parts") or [],
            "errors": detail.get("errors") or [],
            "raw": detail.get("raw") or {},
            "contract": contract or None,
            "spot": spot or None,
            "funding": funding or None,
            # 官方 assets-overview 的五个账户估值
            "accounts": accounts,
            "overview_ok": bool(detail.get("overview_ok")),
            "net": detail.get("net") or {},
            "spot_tried": bool(detail.get("spot_tried")),
            "warn": warn,
            "hint": hint,
            "ok": bool(detail.get("ok")) and total is not None,
        }

    @staticmethod
    def _mask_key(key: str) -> str:
        if not key:
            return ""
        if len(key) <= 12:
            return key[:3] + "***"
        return f"{key[:8]}…{key[-4:]}"

    def _pnl_snapshot(self, ttl: float = 30.0) -> dict:
        """今日流水快照缓存。流水不是行情：它只在"发生了一笔"时变化。"""
        now = time.time()
        with self._pnl_lock:
            snap = self._pnl_bills
            ts = float(self._pnl_bills_ts or 0)
        if snap is not None and now - ts < ttl:
            return snap
        try:
            snap = pnl_mod.day_snapshot(self.broker)
        except Exception as exc:  # noqa: BLE001
            snap = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "items": [], "day": ""}
        with self._pnl_lock:
            self._pnl_bills = snap
            self._pnl_bills_ts = now
        return snap

    def trade_log(self, limit: int = 100) -> dict:
        """交易流水 + 汇总：「我一共赚了多少、亏了多少」。

        数据来源有两个，刻意都返回：
          closed_trades（state.json）—— 完整历史，但有 500 条上限
          journal（trades.jsonl）    —— 最近 N 条原始流水，永不被裁
        页面表格用前者（字段拼装好、已算 R），"原始日志"折叠区用后者。
        """
        closed = self._env_closed()
        # 北京时间 00:00 的毫秒时间戳，用于单独统计「今日盈亏」
        try:
            day_start_ms, _, day_tag = pnl_mod.day_window()
        except Exception:  # noqa: BLE001
            day_start_ms, day_tag = None, ""
        stats = tradelog.summarize(closed, day_start_ms=day_start_ms)
        stats["day_tag"] = day_tag
        stats["net_positive"] = stats["net"] >= 0

        # 倒序要带上写入序号：一次全平会让多笔平仓落在同一秒，
        # 只按 closed_at 排序时 Python 的 sorted 是稳定的（相同 key 保持原序），
        # 结果最早 append 的那笔反而排在最前面 —— 看起来像「最先平的显示在最新」。
        indexed = list(enumerate(closed))
        indexed.sort(key=lambda p: (int(p[1].get("closed_at") or 0), p[0]), reverse=True)
        rows = [t for _, t in indexed]
        recent = []
        for t in rows[: max(1, min(int(limit or 50), 500))]:
            net = float(t.get("pnl_net", t.get("pnl") or 0) or 0)
            recent.append({
                **{k: t.get(k) for k in (
                    "slot", "symbol", "side", "qty", "entry", "exit", "stop",
                    "strategy", "pnl", "fee", "pnl_net", "r_multiple",
                    "reason", "source", "opened_at", "closed_at", "is_estimate",
                    "funding", "fill_source", "fill_count", "exit_kind",
                )},
                "net": round(net, 6),
                "win": net > 0,
                # 平仓原因用组合分类：策略止损 / 策略自动平仓 / 远程平仓，
                # 让用户一眼看出「这是策略干的」还是「这是我/QQ 指令干的」。
                "reason_label": tradelog.close_label(t.get("reason"), t.get("source")),
                "source_label": tradelog.source_label(t.get("source")),
                "hold_sec": (
                    int(t.get("closed_at") or 0) - int(t.get("opened_at") or 0)
                    if t.get("closed_at") and t.get("opened_at") else 0
                ),
            })
        # 持仓浮盈同时给毛/净两个口径：页面展示用净额，避免用户看到
        # 「浮盈 +3U」实际平掉是亏的。fee_bps 是该标的实际费率（拿不到回退配置）。
        open_rows = []
        for sid, r in (self._open_positions_rec() or {}).items():
            entry = 0.0
            mark = 0.0
            qty = 0.0
            side = str(r.get("side") or "")
            gross = 0.0
            est = None
            try:
                entry = float(r.get("entry") or 0)
                mark = float(r.get("mark") or entry)
                qty = abs(float(r.get("qty") or 0))
                gross = (mark - entry) * qty * (1.0 if side == "long" else -1.0)
                if qty > 0:
                    est = self._net_exit_estimate(
                        str(r.get("symbol") or ""), entry, mark, qty, side
                    )
            except (TypeError, ValueError):
                pass
            open_rows.append({
                "slot": sid,
                "symbol": r.get("symbol"),
                "side": r.get("side"),
                "qty": r.get("qty"),
                "entry": r.get("entry"),
                "stop": r.get("stop"),
                "mark": r.get("mark"),
                "risk": r.get("risk"),
                "strategy": r.get("strategy"),
                "opened_at": r.get("opened_at"),
                "unrealized": round(gross, 6),
                "unrealized_net": round(est["net"], 6) if est else None,
                "fee_bps": round(est["fee_bps"], 2) if est else None,
            })
        return {
            "ok": True,
            "stats": stats,
            "trades": recent,
            "journal": self.journal.status(),
            "open_positions": open_rows,
        }

    def trade_stats(self) -> dict:
        """统计面板聚合：执行概览 / 平仓方式 / 按方向。数据源只有真实 closed_trades。

        绝不伪造：closed_trades 不记录挂单生命周期（挂单/撤单/未成交/作废），
        这些字段据实给 0 并在 note 注明；平仓原因真实枚举只有 stop/tp/manual/
        unknown，"反向平仓/超时平仓" 无对应记录同样据实给 0。
        """
        closed = self._env_closed() or []

        def _num(v, d=0.0):
            try:
                return float(v)
            except (TypeError, ValueError):
                return d

        def _pnl(t):
            return _num(t.get("pnl_net"), _num(t.get("pnl")))

        # 执行概览：只有「成交」有真实来源（每笔归档记录的 fill_count，缺省按 1 笔）
        filled = 0
        for t in closed:
            fc = t.get("fill_count")
            filled += int(_num(fc, 1)) if fc is not None else 1
        execution = {
            "orders_placed": 0,
            "orders_filled": filled,
            "orders_cancelled": 0,
            "orders_unfilled": 0,
            "orders_invalidated": 0,
            "note": "成交=closed_trades 真实归档(fill_count 优先)；挂单/撤单/未成交/作废无独立流水，据实为0",
        }

        # 平仓方式：按真实 exit_kind/reason 映射；无对应枚举的类别据实为 0
        buckets = {"reverse": {"n": 0, "pnl": 0.0}, "timeout": {"n": 0, "pnl": 0.0},
                   "stop": {"n": 0, "pnl": 0.0}, "other": {"n": 0, "pnl": 0.0}}
        for t in closed:
            rk = str(t.get("exit_kind") or t.get("reason") or "")
            if rk == "stop":
                k = "stop"
            elif rk in ("reverse", "reversal"):
                k = "reverse"
            elif rk == "timeout":
                k = "timeout"
            else:
                k = "other"  # tp/tp_r/tp_partial/manual/unknown/end(回测到期)
            buckets[k]["n"] += 1
            buckets[k]["pnl"] += _pnl(t)
        for b in buckets.values():
            b["pnl"] = round(b["pnl"], 6)
        close_reasons = {
            "反向平仓": dict(buckets["reverse"], note="真实枚举无 reverse，据实为0"),
            "超时平仓": dict(buckets["timeout"], note="真实枚举无 timeout，据实为0"),
            "止损": dict(buckets["stop"], note="exit_kind/reason==stop"),
            "其他": dict(buckets["other"], note="止盈/手动/未识别等真实归档"),
        }

        # 按方向：真实 closed_trades.side（胜率用百分数，0-100）
        by_side = {}
        for label, key in (("做多", "long"), ("做空", "short")):
            rows = [t for t in closed if str(t.get("side") or "").lower() == key]
            n = len(rows)
            wins = sum(1 for t in rows if _pnl(t) > 0)
            net = sum(_pnl(t) for t in rows)
            by_side[label] = {
                "n": n,
                "win_rate": round(wins / n * 100, 2) if n else 0.0,
                "avg_pnl": round(net / n, 6) if n else 0.0,
                "net": round(net, 6),
            }

        # 嵌套结构（第3批契约） + 扁平字段（第2批前端兼容），一一对应
        out = {"execution": execution, "close_reasons": close_reasons, "by_side": by_side}
        out.update({
            "orders_placed": execution["orders_placed"],
            "orders_filled": execution["orders_filled"],
            "orders_cancelled": execution["orders_cancelled"],
            "orders_unfilled": execution["orders_unfilled"],
            "orders_invalidated": execution["orders_invalidated"],
            "close_reverse_n": close_reasons["反向平仓"]["n"],
            "close_reverse_pnl": close_reasons["反向平仓"]["pnl"],
            "close_timeout_n": close_reasons["超时平仓"]["n"],
            "close_timeout_pnl": close_reasons["超时平仓"]["pnl"],
            "close_stop_n": close_reasons["止损"]["n"],
            "close_stop_pnl": close_reasons["止损"]["pnl"],
            "long_n": by_side["做多"]["n"],
            "long_winrate": by_side["做多"]["win_rate"],
            "long_avg_pnl": by_side["做多"]["avg_pnl"],
            "short_n": by_side["做空"]["n"],
            "short_winrate": by_side["做空"]["win_rate"],
            "short_avg_pnl": by_side["做空"]["avg_pnl"],
        })
        return out

    def trade_raw(self, limit: int = 100) -> dict:
        """原始流水（jsonl 尾部）。给「看日志」用，字段原样不加工。"""
        return {
            "ok": True,
            "path": str(self.journal.text_path),
            "jsonl_path": str(self.journal.jsonl_path),
            "fee_bps": self.journal.fee_bps,
            "rows": self.journal.tail(limit),
        }

    def pnl_live(self, ttl: float = 2.5) -> dict:
        """今日盈亏（轻量、高频）。页面按 3 秒轮询这个，不走整页刷新。

        为什么不复用 profile() 的缓存：profile 一次要打 4~6 个接口
        （总览 + 三个账户 + 幂等派生），5 秒 TTL 下每秒刷一次就是自残。
        这里只做两件事：读今日流水、拿当前未实现盈亏。

        权益优先取资产缓存（最多 5 秒旧），没有再单独打一次 balance。
        盈亏的主体是「已实现」（流水），它不受权益延迟影响；
        真正高频变动的是「浮动盈亏」，而它跟着持仓走，平仓前变化本来就慢。
        """
        now = time.time()
        with self._pnl_lock:
            cached = self._pnl_cache
            ts = float(self._pnl_ts or 0)
        if cached is not None and now - ts < ttl:
            out = dict(cached)
            out["cached"] = True
            out["age_sec"] = round(now - ts, 1)
            return out

        # 权益和浮盈亏每次现取，**一个请求解决**（balance 同时返回两者）。
        # 不复用资产缓存：那是 5 秒的，而这个接口 3 秒一轮，复用等于
        # "刷新了但数字没动"，用户会以为页面卡住。也不拆成两次请求：
        # 两次往返会把实际刷新间隔拉长到 6~8 秒，正好抵消掉加速的意义。
        equity = None
        unrealized = None
        try:
            w = self.broker.wallet()
        except Exception:  # noqa: BLE001
            w = None
        if w:
            equity = w.get("equity")
            unrealized = w.get("unrealized")
        if equity is None:
            try:
                equity = float(self.broker.equity())
            except Exception:  # noqa: BLE001 拿不到权益不该让盈亏整块消失
                equity = None
        if unrealized is None:
            try:
                unrealized = round(sum(p.unrealized for p in self.broker.positions()), 8)
            except Exception:  # noqa: BLE001
                unrealized = None

        if getattr(self.cfg.exchange, "id", "") != "weex":
            info: dict = {"ok": False, "error": "非 WEEX 暂不支持流水口径"}
        else:
            snap = self._pnl_snapshot()
            if not snap.get("ok"):
                info = {"ok": False, "error": snap.get("error") or "流水拉取失败"}
            else:
                try:
                    info = pnl_mod.summarize(snap["items"], unrealized, equity)
                    # 修正基线：baseline_from_bills 用的是钱包余额（有持仓时
                    # 远低于总权益），会把 pct 算成 98% 这种假数字。
                    # 改用权益历史的日初采样点（真实总权益）作 base。
                    _day_ms, _, _ = pnl_mod.day_window()
                    _hist_base = None
                    for _p in self._env_equity_hist():
                        if (_p.get("t") or 0) >= _day_ms // 1000:
                            _v = float(_p.get("v") or 0)
                            if _v > 0:
                                _hist_base = _v
                            break
                    if _hist_base and _hist_base > 0:
                        info["day_start_equity"] = round(_hist_base, 8)
                        _tr = info.get("transfer") or 0
                        if equity is not None:
                            info["total"] = round(equity - _hist_base - _tr, 8)
                            info["realized"] = round(
                                info["total"] - (info.get("unrealized") or 0), 8)
                    base = info.get("day_start_equity")
                    info["pct"] = (
                        info["total"] / base if base and base > 0 and info.get("total") is not None
                        else None
                    )
                    info.update({"ok": info.get("total") is not None, "day": snap["day"],
                                 "since": "北京时间 00:00 起"})
                    if not info["ok"]:
                        info["error"] = "算不出来"
                    # 策略平仓流水口径：今日净额（次日归零）+ 累计净额。
                    # 用户要求「今日盈亏次日归零」，权益差口径会被当天入金/
                    # 划转污染基线而虚高，改用 closed_trades 的 pnl_net 求和。
                    try:
                        closed = self._env_closed()
                        day_start_ms2, _, day_tag2 = pnl_mod.day_window()
                        st2 = tradelog.summarize(closed, day_start_ms=day_start_ms2)
                        info["today_net"] = round(st2["today_net"], 8)
                        info["today_trades"] = st2["today_trades"]
                        info["cumulative_net"] = round(st2["net"], 8)
                        info["cumulative_trades"] = st2["trades"]
                        info["day"] = day_tag2 or info.get("day", "")
                        # 今日盈亏百分比：与主值同口径（today_net / 日初权益），
                        # 避免主值用策略口径、百分比却用账户流水口径导致正负矛盾。
                        _base = info.get("day_start_equity") or 0
                        info["today_pct"] = round(
                            st2["today_net"] / _base, 8
                        ) if _base and _base > 0 else None
                    except Exception as exc2:  # noqa: BLE001 口径失败不拖垮主值
                        info.setdefault("today_net", None)
                        info["cumulative_net"] = info.get("total")
                except Exception as exc:  # noqa: BLE001
                    info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        info["equity"] = equity
        info["unrealized_live"] = unrealized
        info["cached"] = False
        info["age_sec"] = 0
        info["ts"] = int(time.time())

        with self._pnl_lock:
            self._pnl_cache = info
            self._pnl_ts = now
        return dict(info)

    def profile(self, ttl: float = 5.0) -> dict:
        """个人中心数据：身份 + 资产明细 + 交易所连接 + 策略运行状态。

        资产走缓存：页面刷新频率远高于 tick，不缓存等于自己给自己限流
        （WEEX 是 10 次/秒，一次刷新就打三个接口）。
        """
        now = time.time()
        with self._asset_lock:
            cached = self._asset_cache
            ts = float(self._asset_ts or 0)
        if cached and now - ts < ttl:
            asset = dict(cached)
            asset["cached"] = True
            asset["age_sec"] = int(now - ts)
        else:
            asset = self._load_asset()
            with self._asset_lock:
                self._asset_cache = asset
                self._asset_ts = now
            asset = dict(asset)
            asset["cached"] = False
            asset["age_sec"] = 0
        asset["updated_at"] = int(ts if cached and asset.get("cached") else now)
        asset["stale"] = asset["age_sec"] > 60
        # 盈亏有自己的一套缓存（更短 TTL），页面还会单独轮询 /api/pnl。
        asset["pnl"] = self.pnl_live()

        ui = getattr(self.cfg, "ui", None)
        name = str(getattr(ui, "operator", "Skychy") or "Skychy")
        level = str(getattr(ui, "level", "普通用户") or "普通用户")
        ex = self.cfg.exchange
        active_id = str(ex.id or "").lower()
        active_label = self.VENUE_LABELS.get(active_id, active_id.upper())
        # 「已连接」以能不能取到数据为准，而不是配置里有没有那个字符串：
        # key 配了但过期，和压根没配，对用户是同一件事（都拿不到钱）。
        has_key = (bool(ex.api_key) and bool(ex.api_secret)) or bool(asset.get("ok"))
        linked = has_key and self.source == "live"

        badges = [
            {
                "text": "演示数据" if self.source == "demo" else ("已连接交易所" if has_key else "未配置 API"),
                "tone": "warn" if (self.source == "demo" or not has_key) else "ok",
            },
            {"text": level, "tone": "plain"},
        ]
        # 环境标签只有一枚，且**模拟盘永远压过"实盘"**。
        # 曾经写成两段独立的 if：dry_run=false + sandbox=true 时会同时挂上
        # 「实盘」和「模拟盘」两个标签，看着像在拿真钱——最不该出错的地方出错。
        #
        # 用 _env_kind() 而不是直接读 ex.sandbox：switch_env() 改的是
        # cfg.exchange.sandbox，但桩 broker 的 sandbox 可能和实际环境不同，
        # 徽章和切换器必须看同一个判定，否则又会出现两种说法。
        is_sim = self._env_kind() == "sim"
        if is_sim:
            badges.append({"text": "测试网" if active_id == "gate" else "模拟盘", "tone": "plain"})
        # 「会不会真下单」和「在哪个账户」是两个维度，各标一枚：
        #   dry_run  → 只读模式（不管是 sim 还是 live，都不会下单）
        #   !dry_run → 模拟下单中（sim）/ 实盘（live）
        # 混成一枚的后果是 sim + 自动下单 会被标成「实盘」，正好是最吓人的那种错。
        if self.cfg.runtime.dry_run:
            badges.append({"text": "只读模式", "tone": "warn"})
        elif is_sim:
            badges.append({"text": "测试网下单中" if active_id == "gate" else "模拟下单中", "tone": "warn"})
        elif linked:
            badges.append({"text": "实盘", "tone": "danger"})

        venues: list[dict] = []

        if active_id == "weex":
            contract = asset.get("contract") or {}
            # 这里不能写 `or {}`：spot 为 None 表示「没去查现货」，空 dict 表示
            # 「查了但没有」。混成一种，页面就会把「没查」说成「账户里没有」。
            spot = asset.get("spot")

            def _err_for(name: str):
                # scope 现在是逗号拼接的（一条 401 会同时命中四个接口），
                # 用 == 匹配会永远取不到错误。
                return next(
                    (e for e in asset["errors"] if name in str(e.get("scope") or "")), None
                )

            c_err = _err_for("contract")
            s_err = _err_for("spot")
            f_err = _err_for("funding")

            c_ok = bool(has_key and contract.get("equity") is not None)
            venues.append(
                {
                    "id": "weex-contract",
                    "venue": "weex",
                    "name": "WEEX 合约",
                    "tag": "API",
                    "connected": c_ok,
                    "state": "live" if c_ok else "error",
                    "action": "view" if c_ok else "diag",
                    "key": self._mask_key(ex.api_key),
                    "balance": contract.get("equity"),
                    "note": (c_err or {}).get("message") or "合约保证金账户，策略实际下单的口袋",
                }
            )

            is_sim = self._env_kind() == "sim"
            if spot is None:
                spot_state, spot_action = "idle", "none"
                if is_sim:
                    spot_note = "模拟盘不适用（只有合约仿真）"
                elif asset.get("spot_tried"):
                    spot_note = (s_err or {}).get("message") or "现货接口请求失败"
                else:
                    spot_note = "未查询：现货地址由官方合约 host 派生，改了 base_url 就查不到"
            elif spot.get("found"):
                spot_state, spot_action = "live", "view"
                spot_note = "现货账户 USDT 可用 + 冻结"
            else:
                spot_state, spot_action = "idle", "none"
                spot_note = (s_err or {}).get("message") or "接口通了，但现货账户没有 USDT"

            venues.append(
                {
                    "id": "weex-spot",
                    "venue": "weex",
                    "name": "WEEX 现货",
                    "tag": "API",
                    "connected": bool(spot and spot.get("found")),
                    "state": spot_state,
                    "action": spot_action,
                    "key": self._mask_key(ex.api_key),
                    "balance": (spot or {}).get("total"),
                    "note": spot_note,
                }
            )
            funding = asset.get("funding")
            if funding is not None:
                f_ok = bool(funding.get("found"))
                venues.append(
                    {
                        "id": "weex-funding",
                        "venue": "weex",
                        "name": "WEEX 资金账户",
                        "tag": "划转",
                        "connected": f_ok,
                        "state": "live" if f_ok else "idle",
                        "action": "view" if f_ok else "none",
                        "key": self._mask_key(ex.api_key),
                        "balance": funding.get("balance"),
                        "note": (f_err or {}).get("message")
                        or (
                            "钱在这里时合约账户是空的，不能直接开仓，要先划转"
                            if f_ok
                            else "资金账户没有 USDT"
                        ),
                    }
                )
        else:
            # ccxt 系交易所没有 WEEX 的五钱包结构，只展示真实账户总额，
            # 不能把 Gate 的数据套进「WEEX 合约/现货/资金」三行里。
            account_ok = bool(asset.get("ok"))
            venues.append(
                {
                    "id": f"{active_id}-account",
                    "venue": active_id,
                    "name": f"{active_label} 账户",
                    "tag": "API",
                    "connected": account_ok,
                    "state": "live" if account_ok else "error",
                    "action": "view" if account_ok else "diag",
                    "key": self._mask_key(ex.api_key),
                    "balance": asset.get("total"),
                    "note": (asset.get("errors") or [{}])[0].get("message")
                    or f"{active_label} 真实账户，策略当前交易账户",
                }
            )

        if active_id != "gate":
            current_label = self.VENUE_LABELS.get(active_id, active_id.upper())
            gate_spec = self._credential_spec("gate")
            gate_map = gate_spec["mapping"]
            gate_status = keystore.status(self._env_path(), list(gate_map.values()))
            gate_key = gate_status.get(gate_map["api_key"], {})
            gate_configured = bool(gate_key.get("set"))
            venues.append(
                {
                    "id": "gate",
                    "venue": "gate",
                    "name": "Gate",
                    "tag": "",
                    "connected": False,
                    "configured": gate_configured,
                    "state": "idle",
                    "action": "config",
                    "key": gate_key.get("masked", ""),
                    "balance": None,
                    "note": (
                        f"已保存独立 API Key，点击测试/更新；不会改变当前 {current_label} 交易连接"
                        if gate_configured
                        else f"独立接入，使用 GATE_API_*，不会覆盖 {current_label} API Key"
                    ),
                }
            )

        # 持仓一次查全，别在循环里每个槽位查一遍（3 个槽位就是 3 次请求）
        live_pos: dict[str, dict] = {}
        try:
            for p in self.broker.positions():
                live_pos[sym_key(p.symbol)] = {
                    "side": p.position_side, "qty": p.qty, "entry": p.entry,
                    "mark": p.mark, "unrealized": p.unrealized, "leverage": p.leverage,
                }
        except Exception:  # noqa: BLE001 查不到持仓不影响页面其它部分
            live_pos = {}

        slots = []
        for s in self.slots:
            # running 只说明"有资格跑"，不代表"跑过"。策略卡死/熔断时
            # 两者会分叉，所以下面把评估心跳也带上，让页面能自己判断。
            tripped = bool(self._env_baseline().get("breaker_tripped"))
            running = bool(s.enabled and self.strategy_enabled and not self.degraded)
            tf = s.cfg.timeframe or self.cfg.runtime.bar_timeframe
            slots.append(
                {
                    "id": s.id,
                    "symbol": s.symbol,
                    "strategy": s.cfg.name,
                    "timeframe": tf,
                    "enabled": bool(s.enabled),
                    "running": running,
                    "blocked": "熔断" if tripped else (
                        "" if running else ("已停用" if not s.enabled else "已暂停")
                    ),
                    "risk_pct": float(s.risk_pct),
                    "position": live_pos.get(sym_key(s.symbol)),
                    "stats": {
                        "evals": s.evals,
                        "last_eval_at": int(s.last_eval_at) if s.last_eval_at else None,
                        "signals": s.signals,
                        "entries": s.entries,
                        "rejects": s.rejects,
                        "last_signal_at": int(s.last_signal_at) if s.last_signal_at else None,
                        "last_reason": s.last_reason,
                        "bar_sec": tf_seconds(tf),
                        "next_bar_at": next_bar_at(tf),
                    },
                }
            )
        running_n = sum(1 for s in slots if s["running"])

        return {
            "ok": True,
            "user": {
                "name": name,
                "initial": name[:1].upper(),
                "avatar": str(getattr(ui, "avatar", "") or ""),
                "level": level,
                "badges": badges,
            },
            "asset": asset,
            "venues": venues,
            "strategies": {
                "running": running_n,
                "total": len(slots),
                "enabled": sum(1 for s in slots if s["enabled"]),
                "master_switch": bool(self.strategy_enabled),
                "slots": slots,
            },
            "runtime": {
                "dry_run": bool(self.cfg.runtime.dry_run),
                # 前端切环境用的就是这个字段。以前它靠 asset.net.env 推，
                # 而桩 broker 不返回 net.env —— 于是顶部徽章说"模拟盘"、
                # 切换器高亮"实盘"，两种说法在同一个页面上打架。
                "env": self._env_kind(),
                "data_source": self.source,
                "degraded": bool(self.degraded),
                "uptime_sec": int(time.time() - self._started_at),
                "symbol": ex.symbol,
                "market": ex.market_type,
                "exchange": active_id,
                "show_raw": bool(getattr(ui, "show_raw_balance", True)),
                "poll_sec": int(self.cfg.runtime.poll_interval_sec),
                "strategy_enabled": bool(self.strategy_enabled),
                "breaker": {
                    "tripped": bool(self._env_baseline().get("breaker_tripped")),
                    "reason": str(self._env_baseline().get("breaker_reason") or ""),
                    "day_start_equity": self._env_baseline().get("day_start_equity"),
                },
            },
        }

    def snapshot_cached(self, ttl: float = 1.0) -> dict:
        """带 TTL 的快照缓存：/api/state 秒开。

        broker.equity()/positions() 是同步交易所调用，慢时可拖数秒。
        并发轮询只让一个请求打交易所，其余拿到 1 秒内的新鲜缓存。
        """
        now = time.time()
        with self._snapshot_lock:
            if now - self._snapshot_ts < float(ttl) and self._snapshot_cache is not None:
                return self._snapshot_cache
        # 不在锁内打交易所（避免慢调用阻塞其他轮询）；用单一锁保护读写，
        # 非重入锁，绝不嵌套 acquire。
        try:
            snap = self.snapshot()
        except Exception as exc:  # noqa: BLE001
            snap = None
            log.warning("快照缓存拉取失败：%s", exc)
        # 时间戳用「快照完成后」的时刻：否则 4s 的慢快照会让 ts 落后 4s，
        # 3s TTL 立刻过期，轮询每次都会重打交易所（永远命中不了缓存）。
        done_ts = time.time()
        with self._snapshot_lock:
            if snap is not None:
                self._snapshot_cache = snap
            # 无论成败都更新时间戳：交易所慢/报错时也不让轮询反复重打（防重试风暴），
            # 失败则返回上一次成功的快照，页面永远有数据可显示。
            self._snapshot_ts = done_ts
            if self._snapshot_cache is None:
                return snap if snap is not None else {}
            return self._snapshot_cache

    def snapshot(self) -> dict:
        try:
            equity = self.broker.equity()
            positions = [asdict(p) for p in self.broker.positions()]
            # 实时标记价覆盖：WEEX allPosition markPrice 是开仓均价，用 premiumIndex 实时价
            for _p in positions:
                _s = _p.get("symbol")
                if not _s:
                    continue
                try:
                    _lm = self.broker.mark_price(_s)
                    if _lm and _lm > 0:
                        _p["mark"] = float(_lm)
                except Exception:
                    pass
        except BrokerError as exc:
            equity = None
            positions = []
            self.degraded = True
            log.warning("快照拉取失败：%s", exc)

        if equity is not None:
            with self._state_lock:
                self.state["last_equity"] = equity
        live = {}
        for p in positions:
            live[sym_key(p["symbol"])] = p

        slots = []
        for s in self.slots:
            data = self.slot_dict(s)
            rec = data.get("position")
            if rec:
                p = live.get(sym_key(rec.get("symbol") or ""))
                if p:
                    rec["mark"] = p.get("mark")
                    rec["unrealized"] = p.get("unrealized")
                    rec["liq_price"] = p.get("liq_price")
                    rec["leverage"] = p.get("leverage")
            slots.append(data)

        # 快照只读取基线；拷一份再读，避免 tick 线程同时改 bl 时读到半新半旧的值
        bl = dict(self._env_baseline())
        # 第4批：8788 收盘复核正文（只读展示白名单，供 8777 看盘面板透传）。
        # 源 state.scoring.ai_review 可能含 usage/error 等内部字段，这里只暴露安全展示字段。
        with self._state_lock:
            _sc_ai = (self.state.get("scoring") or {}).get("ai_review") or {}
            _bar_meta = (self.state.get("ai") or {}).get("bar_review") or {}
            _bar_ts = int(_bar_meta.get("last_bar_ts") or 0)
        _rv = _sc_ai.get("review") if isinstance(_sc_ai.get("review"), dict) else {}
        _ai_review = {
            "ok": bool(_sc_ai.get("ok", False)),
            "model": str(_sc_ai.get("model") or ""),
            "provider": str(_sc_ai.get("provider") or ""),
            "summary": str(_sc_ai.get("summary") or _rv.get("verdict") or _sc_ai.get("error") or ""),
            "text": str(_sc_ai.get("text") or _rv.get("advice") or _sc_ai.get("raw") or ""),
            "bar_ts": _bar_ts,
        }
        return {
            "symbol": self.cfg.exchange.symbol,
            "dry_run": self.cfg.runtime.dry_run,
            "data_source": self.source,
            "degraded": self.degraded,
            "strategy_enabled": self.strategy_enabled,
            "breaker": {
                "tripped": bool(bl.get("breaker_tripped")),
                "reason": bl.get("breaker_reason", ""),
            },
            "equity": equity,
            "day_start_equity": bl.get("day_start_equity"),
            "peak_equity": bl.get("peak_equity"),
            "portfolio": self._portfolio_dict(),
            "slots": slots,
            "strategy": self.strategy_cfg_dict(),   # 兼容旧前端 / 旧脚本
            "equity_history": self._env_equity_hist()[-720:],
            "uptime_sec": int(time.time() - self._started_at),
            "positions": positions,
            "limits": {
                "max_leverage": self.cfg.risk.max_leverage,
                "risk_per_trade": self.cfg.risk.max_risk_per_trade,
                "max_daily_drawdown": self.cfg.risk.max_daily_drawdown,
                "max_open_positions": self.cfg.risk.max_open_positions,
            },
            # 信号去向审计：最近 20 条（已成交 / HTF 过滤 / 点差保护 / 冷却拦截）
            "signal_audit": self.signal_audit(20),
            # AI 累计成本（真实调用才计费；第2批前端可直接读这个对象展示）
            "ai_usage": ai_mod.usage_stats(),
            # 四级状态机全局开关（前端据此决定是否展示状态徽章）
            "position_state_enabled": bool(getattr(self.cfg.risk, "position_state_enabled", False)),
            # TP1 净保本开关（前端据此决定是否展示保护单核对标识）
            "tp1_net_breakeven_enabled": bool(getattr(self.cfg.risk, "tp1_net_breakeven_enabled", False)),
            # 统计面板聚合（执行概览/平仓方式/按方向，全部来自真实 closed_trades）
            "trade_stats": self.trade_stats(),
            # 第4批：8788 收盘复核正文 + 时间戳（白名单展示字段，供 8777 看盘面板透传）
            "ai_review": _ai_review,
            "bar_review_last_ts": _bar_ts,
        }
