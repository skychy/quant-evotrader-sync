"""一局引擎：抽行情、画区间、逐根推进、挂单/撤单/成交、算 R。

AI 决策通过 Decider 接口注入，引擎不关心 AI 怎么来的。
"""
from __future__ import annotations
import random
import math
from copy import deepcopy
from dataclasses import dataclass, field, asdict
from typing import Protocol
import numpy as np
import pandas as pd

from . import config as C
from . import data as D


# ---------- 决策协议 ----------

@dataclass
class ZonePlan:
    """开局 AI 给出的上下价和周期。skip>0 表示这段没机会、快进 skip 根再重判。"""
    cycle: str
    upper: float          # 上方价（阻力）
    lower: float          # 下方价（支撑）
    reason: str = ""
    skip: int = 0         # 0=正常做；>0=跳过这么多根 K 线再重新判


@dataclass
class BarDecision:
    """逐根决策。action 之一：
    hold（不动）/ place_stop（挂突破单）/ place_limit（挂限价单）/
    cancel（撤单）/ modify（仅延伸未触发的止盈）。
    下单必须给 tp1 和 tp2（tp1 可等于 tp2）；盈亏比由 rules 锁在 [1.0,1.5]。
    """
    action: str
    side: str = ""        # buy / sell（下单时必填）
    entry: float = 0.0
    sl: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    reason: str = ""
    cycle: str = ""       # 这一根 AI 判断的周期
    upper: float = 0.0    # 这一根 AI 重判的上方阻力（0=没给，不更新）
    lower: float = 0.0    # 这一根 AI 重判的下方支撑（0=没给，不更新）
    market_context: dict = field(default_factory=dict)
    flow_effect: str = ""


class Decider(Protocol):
    def plan(self, warmup: pd.DataFrame) -> ZonePlan: ...
    def decide(self, ctx: pd.DataFrame, state: "EpisodeState") -> BarDecision: ...


# ---------- 订单与持仓 ----------

@dataclass
class Order:
    kind: str             # stop / limit
    side: str             # buy / sell
    entry: float
    sl: float
    tp1: float
    tp2: float

@dataclass
class Position:
    side: str
    entry: float
    sl: float
    tp1: float
    tp2: float
    half_closed: bool = False   # tp1 是否已平掉一半
    realized_R: float = 0.0     # 已平部分贡献的 R（半仓口径）
    initial_risk: float = 0.0   # 入场风险，延伸目标不改变 R 的分母


@dataclass
class EpisodeState:
    pending: Order | None = None
    position: Position | None = None
    risk: float = 0.0     # 入场时 |entry-sl|，用于算 R


# ---------- 一局 ----------

@dataclass
class Episode:
    episode_id: str
    start_index: int
    real_time_start: int
    cycle: str
    upper: float
    lower: float
    atr: float
    zone_plan_reason: str = ""
    steps: list = field(default_factory=list)
    result_R: float | None = None
    outcome: str = ""     # 止盈 / 止损 / 超时平仓 / 未触发作废
    review: str = ""
    gross_R: float | None = None
    cost_R: float | None = None
    net_R: float | None = None
    cost_bps: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionCosts:
    """每笔成交按名义金额估算摩擦，不改变原有 OHLC 触发规则。"""
    spread: float = field(default_factory=lambda: C.SPREAD_BPS)
    slippage: float = field(default_factory=lambda: C.SLIPPAGE_BPS)
    commission: float = field(default_factory=lambda: C.COMMISSION_BPS)

    def __post_init__(self):
        if any(not math.isfinite(x) or x < 0 for x in asdict(self).values()):
            raise ValueError("交易成本必须为有限非负基点数")

    def cost_R(self, pos: Position, exit_px: float, risk: float) -> float:
        if risk <= 0:
            return 0.0
        avg_exit = (pos.tp1 + exit_px) / 2 if pos.half_closed else exit_px
        rate = (self.spread / 2 + self.slippage + self.commission) / 10000
        return (pos.entry + avg_exit) * rate / risk


def _touches_zone(bar, upper_band, lower_band) -> bool:
    """K 线是否进入上带或下带区间。"""
    lo, hi = bar["low"], bar["high"]
    up_lo, up_hi = upper_band
    dn_lo, dn_hi = lower_band
    hit_up = lo <= up_hi and hi >= up_lo
    hit_dn = lo <= dn_hi and hi >= dn_lo
    return hit_up or hit_dn


def _entry_triggers_up(order: Order) -> bool:
    return (order.kind == "stop") == (order.side == "buy")


def _fill_pending(order: Order, bar) -> bool:
    """挂单在这根 K 线是否成交（用 OHLC 判断）。"""
    if _entry_triggers_up(order):
        return bar["high"] >= order.entry
    return bar["low"] <= order.entry


def _entry_bar_exit(pos: Position, order: Order, bar, bar_time: int, *, use_ticks: bool):
    """成交当根只用确知不早于成交的价格推进出场。"""
    up = _entry_triggers_up(order)

    buy = pos.side == "buy"

    def triggered(price):
        return price >= order.entry if up else price <= order.entry

    def at_price(price):
        return _exit_hit(pos, {"low": price, "high": price}, bar_time, use_ticks=False)

    lo, hi, close = bar["low"], bar["high"], bar["close"]
    at_open = triggered(bar["open"])
    if at_open:
        # 开盘已成交：先处理开盘就越过的出场价，剩下整根都在成交之后。
        result = at_price(bar["open"])
        if result[0]:
            return result
        after_lo, after_hi = lo, hi
    else:
        # 只有触发方向的极值必然不早于成交；另一侧只用确定在之后的收盘价。
        after_lo, after_hi = (close, hi) if up else (lo, close)

    target = pos.tp2 if pos.half_closed else pos.tp1
    sl_certain = after_lo <= pos.sl if buy else after_hi >= pos.sl
    if at_open:
        needs_ticks = sl_certain and (hi >= target if buy else lo <= target)
    else:
        opposite = pos.sl if order.kind == "stop" else target
        needs_ticks = lo <= opposite if up else hi >= opposite
    if needs_ticks and use_ticks and C.USE_TICK_FOR_SAME_BAR:
        seg = D.ticks_in_bar(bar_time)
        if seg is not None:
            prices = seg["bid"].values  # ticks_in_bar 按时间升序
            prices = prices[(lo <= prices) & (prices <= hi)]
            if not at_open:
                hits = np.flatnonzero(triggered(prices))
                prices = prices[hits[0]:] if len(hits) else prices[:0]
            stops = prices <= pos.sl if buy else prices >= pos.sl
            # 缺失的 tick 不能把 K 线已证实的止损排到止盈之后。
            if not sl_certain or stops.any():
                targets = prices >= target if buy else prices <= target
                for price in prices[stops | targets]:
                    result = at_price(price)
                    if result[0]:
                        return result

    if not at_open:
        # 先处理触发方向极值，再处理收盘；不假定另一侧极值在成交之后。
        result = at_price(hi if up else lo)
        return result if result[0] else at_price(close)

    # 开盘之后两侧都确认触及却无法排序时，沿用止损优先。
    return _exit_hit(pos, bar, bar_time, use_ticks=False)


def _exit_hit(pos: Position, bar, bar_time: int, *, use_ticks: bool = True):
    """处理持仓在这根 K 线的出场推进，支持半仓 tp1 + tp2。
    返回 (done, exit_price_for_log, outcome)：
      done=True 表示整单已出场；done=False 表示还有半仓在场（已平 tp1）。
    """
    lo, hi = bar["low"], bar["high"]

    def touched(price):
        return lo <= price <= hi

    # 未平半仓前：可能本根同时碰 sl 和 tp1
    if not pos.half_closed:
        hit_sl = (lo <= pos.sl) if pos.side == "buy" else (hi >= pos.sl)
        hit_tp1 = (hi >= pos.tp1) if pos.side == "buy" else (lo <= pos.tp1)
        if hit_sl and hit_tp1:
            first = _which_first(pos, bar_time, pos.sl, pos.tp1) if use_ticks else "sl"
            if first == "sl":
                return True, pos.sl, "止损"
            # tp1 先到：平半仓，继续看剩半仓
            _do_half_tp1(pos)
        elif hit_sl:
            return True, pos.sl, "止损"
        elif hit_tp1:
            _do_half_tp1(pos)
        else:
            return False, None, ""

    # 已平半仓（或本根刚平）：剩半仓不移保本,用原始止损扛到 tp2
    # (回测: "扛原止损到tp2" 平均R最高 0.193 vs 现状保本 0.156)
    sl = pos.sl
    hit_sl = (lo <= sl) if pos.side == "buy" else (hi >= sl)
    hit_tp2 = (hi >= pos.tp2) if pos.side == "buy" else (lo <= pos.tp2)
    if pos.tp2 == pos.tp1:
        # tp2 等于 tp1：剩半仓也在 tp1 出，本根若已到 tp1 直接全平
        return True, pos.tp2, "止盈"
    if hit_sl and hit_tp2:
        first = _which_first(pos, bar_time, sl, pos.tp2) if use_ticks else "sl"
        if first == "sl":
            return True, sl, "止损"
        return True, pos.tp2, "止盈"
    if hit_tp2:
        return True, pos.tp2, "止盈"
    if hit_sl:
        return True, sl, "止损"
    return False, None, ""


def _do_half_tp1(pos: Position):
    """tp1 平半仓：记 0.5 * rr1 的 R。剩半仓不移保本,仍用原始止损扛到 tp2。"""
    risk = pos.initial_risk or abs(pos.entry - pos.sl)
    rr1 = abs(pos.tp1 - pos.entry) / risk if risk > 0 else 0.0
    pos.realized_R += 0.5 * rr1
    pos.half_closed = True
    # 止损保持不动（原始结构位止损）


def _which_first(pos: Position, bar_time: int, sl_price: float, tp_price: float) -> str:
    """同根 K 线同时触及两价，用 tick 找先到的。缺 tick 保守按 sl 先。"""
    if not C.USE_TICK_FOR_SAME_BAR:
        return "sl"
    seg = D.ticks_in_bar(bar_time)
    if seg is None:
        return "sl"
    for p in seg["bid"].values:
        if pos.side == "buy":
            if p <= sl_price:
                return "sl"
            if p >= tp_price:
                return "tp"
        else:
            if p >= sl_price:
                return "sl"
            if p <= tp_price:
                return "tp"
    return "sl"


def pick_start(df: pd.DataFrame, rng: random.Random, train_only=True) -> int:
    """随机挑一个开局点（warmup 之后还要留够推进空间）。
    开局时间限定在配置的左闭右开采样窗口内。"""
    lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    hi = len(df) - C.MAX_BARS - 2
    s_lo = getattr(C, "SAMPLE_START", None)
    s_hi = getattr(C, "SAMPLE_END", None)
    for _ in range(500):
        i = rng.randint(lo, hi)
        ts = int(df["time"].iloc[i])
        if s_lo is not None and not (s_lo <= ts < s_hi):
            continue
        if train_only and not D.is_train(ts):
            continue
        if np.isnan(df["atr"].iloc[i]):
            continue
        return i
    raise RuntimeError("找不到合适的开局点（检查 SAMPLE_START/END 是否在数据范围内）")


class EpisodeRunner:
    """逐根推进的一局。回测和实盘共用这一套逻辑，保证规则完全一样。

    用法：
        r = EpisodeRunner(decider, episode_id)
        r.begin(df, last_idx)          # last_idx = 当前最新已收盘那根的下标
        每收盘一根新 K 线 j：r.feed(df, j)   # 返回 True 表示这局结束
    df 必须含到 j 为止的全部已收盘 K 线（含 atr/ema20 列），下标单调递增不变。
    """

    def __init__(self, decider: Decider, episode_id: str, *, use_ticks: bool = True,
                 costs: ExecutionCosts | None = None):
        self.costs = costs or ExecutionCosts()
        self._reviews = []
        self._bars = []
        self.decider = decider
        self.use_ticks = use_ticks
        self.episode_id = episode_id
        self.ep: Episode | None = None
        self.done = False
        self.plan: ZonePlan | None = None
        self.skip_events: list = []
        self.skip_count = 0
        self.skip_left = 0
        self.active = False          # 区间已激活(不在跳过中)
        self.i0: int | None = None   # 激活后的开局根下标
        self.step = 0                # 激活后已处理的根数(对应回测的 MAX_BARS 计数)
        self.state = EpisodeState()
        self.rezone_count = 0
        self.engaged = False
        self.atr: float | None = None
        self.upper_band = None
        self.lower_band = None
        # 执行后端回调（可选）：纸面模式下为 None，不影响任何既有行为。
        #   on_order(order, reason)  —— 新挂单产生时（已过精度对齐再发单）
        #   on_exit(outcome, exit_px) —— 本局结束时（清理/平仓）
        self.on_order = None
        self.on_exit = None

    # ---------- 阶段 ----------
    @property
    def phase(self) -> str:
        if self.done:
            return "done"
        if self.plan is None:
            return "planning"
        if self.skip_left > 0:
            return "skipping"
        if not self.engaged:
            return "waiting"
        return "engaged"

    def begin(self, df: pd.DataFrame, last_idx: int):
        warmup = df.iloc[last_idx + 1 - C.WARMUP_BARS:last_idx + 1].reset_index(drop=True)
        self.plan = self.decider.plan(warmup)
        self._after_plan(df, last_idx)

    def _after_plan(self, df: pd.DataFrame, last_idx: int):
        nxt = last_idx + 1
        if self.plan.skip > 0 and self.skip_count < C.MAX_SKIP:
            self.skip_count += 1
            self.skip_left = int(self.plan.skip)
            t = int(df["time"].iloc[last_idx]) + C.BASE_TF_SEC
            self.skip_events.append({"event": "skip", "from_bar": int(nxt), "n": int(self.plan.skip),
                                     "to_bar": int(nxt + self.plan.skip), "reason": self.plan.reason,
                                     "t": t})
            return
        if self.plan.skip > 0:      # 跳满 MAX_SKIP 次还在说跳 -> 作废
            row = df.iloc[min(nxt, len(df) - 1)]
            self._make_ep(nxt, int(row["time"]), float(row["atr"]))
            self.ep.outcome = "多次跳过无机会"
            self.ep.steps.append(self._zone_event(int(row["time"])))
            self.done = True
            return
        self.active = True          # 区间在下一根到来时激活

    def _make_ep(self, i0: int, t0: int, atr: float):
        self.i0 = i0
        self.atr = atr
        half = C.ATR_MULT * atr
        self.upper_band = (self.plan.upper - half, self.plan.upper + half)
        self.lower_band = (self.plan.lower - half, self.plan.lower + half)
        self.ep = Episode(
            episode_id=self.episode_id, start_index=i0, real_time_start=t0,
            cycle=self.plan.cycle, upper=self.plan.upper, lower=self.plan.lower,
            atr=atr, zone_plan_reason=self.plan.reason, cost_bps=asdict(self.costs),
        )
        self.ep.steps.extend(self.skip_events)

    def _zone_event(self, t: int) -> dict:
        return {"event": "init_zone", "upper": self.plan.upper, "lower": self.plan.lower,
                "cycle": self.plan.cycle, "reason": self.plan.reason, "t": t}

    def _finish(self, outcome: str, *, exit_px: float | None = None):
        self.ep.outcome = outcome
        if exit_px is not None:
            st = self.state
            self.ep.gross_R = _final_R(st.position, exit_px, st.risk, outcome)
            self.ep.cost_R = self.costs.cost_R(st.position, exit_px, st.risk)
            self.ep.result_R = self.ep.net_R = self.ep.gross_R - self.ep.cost_R
        self.done = True
        if self.state.position is None or exit_px is not None:
            self._review_actions()
        # 执行后端回调：本局结束（纸面模式 on_exit=None，零开销）。
        if self.on_exit is not None:
            try:
                self.on_exit(outcome, exit_px)
            except Exception:  # noqa: BLE001 - 平仓回调失败不能拖垮引擎
                __import__("logging").getLogger(__name__).exception(
                    "执行后端 on_exit 回调失败（已忽略）")

    def _review_actions(self):
        """局末复盘单动作 vs 不动；两支此后均不再决策，截止本局末根。"""
        for i, (offset, step, before, after) in enumerate(self._reviews):
            bars = self._bars[offset:]
            if not bars:
                continue
            # 行情反应相对决策收盘价，不等于实际持仓浮盈。只看下一次决策前的行情。
            origin = step['bar'][3]
            step['extra']['reaction'] = {
                'next_close_change': float(bars[0]['close']) - origin,
                'next_high_change': float(bars[0]['high']) - origin,
                'next_low_change': float(bars[0]['low']) - origin,
                'through': int(bars[-1]['time']) + C.BASE_TF_SEC,
            }
            hold = self._passive_R(before, bars)
            # 最后一次有效动作后未再干预，直接复用实际净值，避免重复读取同根 tick。
            action = (self.ep.net_R or 0.0) if i == len(self._reviews) - 1 else self._passive_R(after, bars)
            step['extra']['counterfactual'] = {
                'action_R': action, 'hold_R': hold, 'delta_R': action - hold, 'bars': len(bars)}
            if after.pending and not before.pending and len(bars) > 1:
                delayed = self._passive_R(after, bars[1:])
                step['extra']['counterfactual'].update(delayed_R=delayed, timing_delta_R=action - delayed)
            if before.position and after.position:
                step['extra']['counterfactual']['changes'] = {
                    field: [getattr(before.position, field), getattr(after.position, field)]
                    for field in ('sl', 'tp1', 'tp2') if getattr(before.position, field) != getattr(after.position, field)}

    def _passive_R(self, st, bars):
        st = deepcopy(st)  # 分支间不能共享半仓和风险状态
        pos, order = st.position, st.pending
        if not (pos or order):
            return 0.0
        for bar in bars:
            t = int(bar['time'])
            if pos is None:
                if not _fill_pending(order, bar):
                    continue
                st.risk = abs(order.entry - order.sl)
                pos = Position(order.side, order.entry, order.sl, order.tp1, order.tp2,
                               initial_risk=st.risk)
                result = _entry_bar_exit(pos, order, bar, t, use_ticks=self.use_ticks)
            else:
                result = _exit_hit(pos, bar, t, use_ticks=self.use_ticks)
            done, px, outcome = result
            if done:
                break
        else:
            if pos is None:
                return 0.0
            px, outcome = float(bars[-1]['close']), '超时平仓'
        return _final_R(pos, px, st.risk, outcome) - self.costs.cost_R(pos, px, st.risk)

    def _finish_auto_exit(self, j, bar, exit_px, outcome):
        st = self.state
        self.ep.steps.append(_snap(j, bar, st, BarDecision("auto_exit"),
                                   extra={"exit": exit_px, "outcome": outcome,
                                          "half_closed": st.position.half_closed}))
        self._finish(outcome, exit_px=exit_px)

    def _do_rezone(self, df, j, bar_time):
        self.plan, self.upper_band, self.lower_band, self.atr = _rezone(df, self.decider, j, self.atr)
        self.rezone_count += 1
        self.ep.steps.append({"event": "rezone", "bar_index": int(j),
                              "upper": self.plan.upper, "lower": self.plan.lower,
                              "cycle": self.plan.cycle, "reason": self.plan.reason,
                              "count": self.rezone_count, "t": bar_time})

    # ---------- 喂一根已收盘 K 线 ----------
    def feed(self, df: pd.DataFrame, j: int, *, execution_bar=None, passive=False) -> bool:
        if self.done:
            return True
        # 跳过中：只数根数，数满就重新判
        if self.skip_left > 0:
            self.skip_left -= 1
            if self.skip_left == 0 and passive:
                self.skip_left = 1  # 恢复在线后再重新规划
            elif self.skip_left == 0:
                warmup = df.iloc[j + 1 - C.WARMUP_BARS:j + 1].reset_index(drop=True)
                self.plan = self.decider.plan(warmup)
                self._after_plan(df, j)
            return self.done
        if not self.active:
            return self.done
        # 盘中手动挂单的首根仅用挂单后观测到的行情撮合，AI 仍看完整收盘线。
        bar = df.iloc[j] if execution_bar is None else execution_bar
        self._bars.append({k: bar[k] for k in ('time', 'open', 'high', 'low', 'close')})
        bar_time = int(bar["time"])
        if self.ep is None:         # 激活后的第一根：建局，画区间
            self._make_ep(j, bar_time, float(bar["atr"]))
            self.ep.steps.append(self._zone_event(bar_time))
        if not passive or self.state.position or self.state.pending:
            self._process(df, j, bar, bar_time, passive=passive)
        if not self.done:
            self.step += 1
            if self.step >= C.MAX_BARS:
                if self.state.position is not None:
                    exit_px = float(bar["close"])
                    self._finish("超时平仓", exit_px=exit_px)
                else:
                    self._finish("未成交超时")
        return self.done

    def _process(self, df, j, bar, bar_time, *, passive=False):
        st = self.state
        plan = self.plan
        if not self.engaged:
            if _touches_zone(bar, self.upper_band, self.lower_band):
                self.engaged = True
            else:
                # 还没碰到区间、价格已走远且无单无仓 -> 换区间
                mid = (plan.upper + plan.lower) / 2
                half_span = abs(plan.upper - plan.lower) / 2
                if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr) \
                        and st.pending is None and st.position is None:
                    if self.rezone_count >= C.MAX_REZONE:
                        self._finish("多次换区间未触发")
                        return
                    self._do_rezone(df, j, bar_time)
                return

        # 已碰过区间：若无单无仓且价格又走远，也让 AI 换区间
        if self.engaged and st.pending is None and st.position is None:
            mid = (plan.upper + plan.lower) / 2
            half_span = abs(plan.upper - plan.lower) / 2
            if abs(bar["close"] - mid) > (half_span + C.REZONE_LEAVE_ATR * self.atr):
                if self.rezone_count >= C.MAX_REZONE:
                    self._finish("多次换区间未成交")
                    return
                self._do_rezone(df, j, bar_time)
                self.engaged = False  # 换了新区间，重新等它被碰到
                return

        # 先判已有持仓是否出场（持仓本根之前已存在，本根极值可判）
        if st.position is not None:
            done, exit_px, outcome = _exit_hit(st.position, bar, bar_time, use_ticks=self.use_ticks)
            if done:
                self._finish_auto_exit(j, bar, exit_px, outcome)
                return

        # 再判挂单是否成交；只用成交后可确认的走势推进当根出场。
        if st.position is None and st.pending is not None and _fill_pending(st.pending, bar):
            o = st.pending
            st.risk = abs(o.entry - o.sl)
            st.position = Position(o.side, o.entry, o.sl, o.tp1, o.tp2, initial_risk=st.risk)
            st.pending = None
            fill = _snap(j, bar, st, BarDecision("filled"), extra={"filled_at": o.entry})
            self.ep.steps.append(fill)
            done, exit_px, outcome = _entry_bar_exit(st.position, o, bar, bar_time,
                                                     use_ticks=self.use_ticks)
            if done:
                self._finish_auto_exit(j, bar, exit_px, outcome)
            elif st.position.half_closed:
                # 本根没有单独的出场步，成交步保留收盘时剩半仓的状态。
                fill["position"] = asdict(st.position)
            return

        if passive:
            # 停机时只执行已有指令，不用事后行情伪造当时的 AI 决策。
            self.ep.steps.append(_snap(j, bar, st, BarDecision('hold', reason='离线补算，仅执行原订单'),
                                       extra={'offline': True}))
            return
        # 逐根决策（基于到当前根为止的上下文）
        ctx = df.iloc[max(0, j - C.CONTEXT_BARS + 1):j + 1].reset_index(drop=True)
        dec = self.decider.decide(ctx, st)
        self.commit_decision(df, j, dec)

    def commit_decision(self, df, j, dec, *, manual=False):
        """手动和自动共用同一个动作入口。手动决策不重复撮合、计时或推进跳过期。"""
        if not self.active or self.done or self.skip_left:
            return False
        bar = df.iloc[j]
        if self.ep is None:
            self._make_ep(j, int(bar['time']), float(bar['atr']))
            self.ep.steps.append(self._zone_event(int(bar['time'])))
        if any(s.get('bar_index') == j and 'decision' in s for s in reversed(self.ep.steps)):
            return False
        st = self.state
        before = deepcopy(st)
        _apply_decision(dec, st)
        # 每根用 AI 重判的支撑/阻力更新区间带（只更新显示参考，不动已有挂单/持仓）。
        self._update_zone(dec, bar)
        trace = getattr(self.decider, "last_trace", None)
        self.ep.steps.append(_snap(j, bar, st, dec,
                                   extra={"zone": {"upper": self.plan.upper, "lower": self.plan.lower,
                                                   "upper_band": list(self.upper_band),
                                                   "lower_band": list(self.lower_band)},
                                          "trace": trace, "manual": manual, "applied": before != st}))
        if before != st:
            self.engaged = True
            self._reviews.append((len(self._bars), self.ep.steps[-1], before, deepcopy(st)))
            # 执行后端回调：新挂单产生（纸面模式 on_order=None，零开销）。
            if self.on_order is not None and before.pending is None and st.pending is not None:
                try:
                    self.on_order(st.pending, str(dec.reason or ""))
                except Exception:  # noqa: BLE001 - 下单失败不能拖垮决策循环
                    log = __import__("logging").getLogger(__name__)
                    log.exception("执行后端 on_order 回调失败（已忽略）")
        return True

    def _update_zone(self, dec: "BarDecision", bar):
        """AI 每根给的 upper/lower 重判支撑阻力：更新 plan 和区间带（显示用）。
        两个价都要有效(>0)、上>下、且宽度 >= MIN_TP1_ATR*ATR 才更新；
        否则保持上一根（和开局 plan 的区间宽度下限一致，避免突然变得太窄）。
        不碰 st.pending/st.position。"""
        up, lo = dec.upper, dec.lower
        if up and lo:
            if up < lo:
                up, lo = lo, up
            if up == lo:
                return
            atr = self.atr or float(bar["atr"])
            min_width = C.MIN_TP1_ATR * atr
            if atr > 0 and (up - lo) < min_width:
                return                      # 太窄，不足 2 个 ATR -> 保持上一根
            half = C.ATR_MULT * atr
            self.plan.upper, self.plan.lower = up, lo
            self.upper_band = (up - half, up + half)
            self.lower_band = (lo - half, lo + half)

    def finish_data_end(self):
        """数据用完还没结束（回测尾部边界）。"""
        if self.done:
            return
        if self.ep is None:
            return
        if self.state.position is not None and self._bars:
            self._finish("数据结束平仓", exit_px=float(self._bars[-1]['close']))
        else:
            self._finish("未成交超时")


def run_episode(df: pd.DataFrame, decider: Decider, episode_id: str,
                rng: random.Random, train_only=True, start_index: int | None = None,
                *, costs: ExecutionCosts | None = None) -> Episode:
    """回测一局：用 EpisodeRunner 逐根喂历史 K 线（与实盘同一套逻辑）。"""
    i0 = start_index if start_index is not None else pick_start(df, rng, train_only)
    r = EpisodeRunner(decider, episode_id, costs=costs)
    r.begin(df, i0 - 1)
    j = i0
    while not r.done and j < len(df):
        r.feed(df, j)
        j += 1
    r.finish_data_end()
    if r.ep is None:                 # 极端边界：一直在跳过直到数据尽头
        row = df.iloc[min(i0, len(df) - 1)]
        r._make_ep(i0, int(row["time"]), float(row["atr"]))
        r._finish("多次跳过无机会")
    return r.ep


def _rezone(df, decider, j, prev_atr):
    """价格走远时让 AI 重新给上下价。用到当前根为止的最近 K 线当 warmup。"""
    recent = df.iloc[max(0, j - C.WARMUP_BARS):j].reset_index(drop=True)
    new_plan = decider.plan(recent)
    new_atr = float(df["atr"].iloc[j]) if not np.isnan(df["atr"].iloc[j]) else prev_atr
    half = C.ATR_MULT * new_atr
    upper_band = (new_plan.upper - half, new_plan.upper + half)
    lower_band = (new_plan.lower - half, new_plan.lower + half)
    return new_plan, upper_band, lower_band, new_atr


def _apply_decision(dec: BarDecision, state: EpisodeState):
    from . import rules
    a = dec.action
    if a in ("place_stop", "place_limit") and state.position is None:
        try:
            sl, tp1, tp2 = rules.enforce(dec.side, dec.entry, dec.sl, dec.tp1, dec.tp2)
        except rules.RuleError:
            return  # 非法下单 -> 当作不动
        dec.sl, dec.tp1, dec.tp2 = sl, tp1, tp2  # 回写，便于落盘记录修正后的值
        kind = "stop" if a == "place_stop" else "limit"
        state.pending = Order(kind, dec.side, dec.entry, sl, tp1, tp2)
    elif a == "cancel":
        state.pending = None
    elif a == "modify":
        # 不再调用开仓的盈亏比修正，否则延伸 TP1 会连带移动止损。
        p = state.position
        requested = {'tp1': dec.tp1, 'tp2': dec.tp2}
        notes = []
        if p and dec.sl and dec.sl != p.sl:
            notes.append('止损已锁定')
        # 快照和经验卡只记录实际变更；模型原始请求另存在 trace 中。
        dec.entry = dec.sl = dec.tp1 = dec.tp2 = 0.0
        if p is None:
            dec.reason = '未持仓，不能延伸止盈。' + dec.reason
            return
        dec.side = p.side
        direction = 1 if p.side == 'buy' else -1
        # 先处理远端，允许一次将两个目标一起外移，但不自动移动未指定的目标。
        for field in ('tp2', 'tp1'):
            price = requested[field]
            old = getattr(p, field)
            if not price or price == old:
                continue
            label = field.upper()
            if field == 'tp1' and p.half_closed:
                notes.append('TP1 已触发')
            elif not math.isfinite(price) or price <= 0 or direction * (price - old) <= 0:
                notes.append(f'{label} 只能向盈利方向延伸')
            elif field == 'tp1' and direction * (price - p.tp2) > 0:
                notes.append('TP1 不可越过 TP2')
            else:
                setattr(p, field, price)
                setattr(dec, field, price)
                notes.append(f'{label} {old} → {price}')
        dec.reason = ('；'.join(notes) or '未提供更远的止盈目标') + '。' + dec.reason
    # close / hold: close 的即时平仓先不支持（用 auto_exit 出场），hold 不动


def _final_R(pos: Position, exit_px: float, risk: float, outcome: str) -> float:
    """总 R。半仓口径：
    - 未平半仓就止损/保本出场：全仓按 exit_px 算。
    - 已平半仓（tp1 命中）：realized_R(0.5*rr1) + 剩半仓 0.5 * 剩仓 R。
    """
    if risk <= 0:
        return 0.0

    def leg_R(px):
        if pos.side == "buy":
            return (px - pos.entry) / risk
        return (pos.entry - px) / risk

    if not pos.half_closed:
        return leg_R(exit_px)
    # 已平半仓：前半仓已记 realized_R；剩半仓按 exit_px
    return pos.realized_R + 0.5 * leg_R(exit_px)


def _snap(j, bar, state, dec: BarDecision, extra=None):
    e = extra or {}
    e.setdefault("cards_used", [])
    return {
        "bar_index": int(j),
        "t": int(bar["time"]),
        "bar": [float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])],
        "pending": asdict(state.pending) if state.pending else None,
        "position": asdict(state.position) if state.position else None,
        "decision": asdict(dec),
        "extra": e,
    }
