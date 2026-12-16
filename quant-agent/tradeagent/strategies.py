# -*- coding: utf-8 -*-
"""策略库：18 个可直接实盘的经典策略，统一接口。

设计约束（这四条决定了整个文件的结构）：
  1. 策略只产出「方向 + 止损百分比」，绝不产出数量 —— 仓位永远由 risk.plan_entry 决定，
     从类型上就不给策略留绕过风控的口子。
  2. 指标全部自实现，不引入 numpy / pandas / TA-Lib。N5105 上装 TA-Lib 要编译半小时，
     而且这些指标本身都是一二十行的事。
  3. 每个策略自带参数 schema（类型 / 上下限 / 中文描述 / 默认值），Web 表单、QQ 指令、
     API 校验共用同一份 schema，不存在"前端能改后端不认"的漂移。
  4. Series 只用 OHLC。WEEX 的 K 线接口只回 5 列（没有成交量），任何依赖 volume 的策略
     在 WEEX 上会静默失效，所以这里一个 volume 因子都不用。

信号约定：每次只回 0 或 1 个 Signal。同一标的同一时刻只持一个方向，避免策略自己打自己。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .broker import Broker
from .config import StrategyCfg

# --------------------------------------------------------------------------- #
# 基础结构
# --------------------------------------------------------------------------- #
@dataclass
class Signal:
    symbol: str
    position_side: str   # long / short
    stop_pct: float
    reason: str


class Series:
    """OHLC 序列。索引 -1 永远是"刚收盘的那根"。"""

    __slots__ = ("o", "h", "l", "c")

    def __init__(self, o: list[float], h: list[float], l: list[float], c: list[float]):
        self.o, self.h, self.l, self.c = o, h, l, c

    def __len__(self) -> int:
        return len(self.c)


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    typ: type
    default: Any
    lo: float
    hi: float
    step: float
    desc: str

    def cast(self, value: Any) -> Any:
        """按 schema 转换 + 区间校验，非法值统一抛 ValueError 由上层转 400。"""
        try:
            if self.typ is int:
                f = float(value)
                if f != int(f):
                    raise ValueError(f"{self.label}（{self.key}）必须是整数")
                v = int(f)
            else:
                v = self.typ(value)
        except (TypeError, ValueError) as exc:
            if "必须是整数" in str(exc):
                raise
            raise ValueError(f"{self.label}（{self.key}）类型必须是 {self.typ.__name__}") from None
        # 字符串类型（S() 定义，如 am_timeframe/am_source）无区间约束，跳过比较，
        # 否则 lo/hi 是 int 而值是 str 会触发 '<=' not supported TypeError。
        if self.typ is str:
            return v
        if not (self.lo <= v <= self.hi):
            raise ValueError(f"{self.label}（{self.key}）必须在 {self.lo} ~ {self.hi} 之间")
        return v

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "type": self.typ.__name__,
            "default": self.default,
            "min": self.lo,
            "max": self.hi,
            "step": self.step,
            "desc": self.desc,
        }


def I(key: str, label: str, default: int, lo: int, hi: int, step: int = 1, desc: str = "") -> Param:
    return Param(key, label, int, default, lo, hi, step, desc)


def F(key: str, label: str, default: float, lo: float, hi: float, step: float = 0.1, desc: str = "") -> Param:
    return Param(key, label, float, default, lo, hi, step, desc)


def S(key: str, label: str, default: str = "", desc: str = "") -> Param:
    """字符串参数（无 lo/hi 区间约束）。"""
    return Param(key, label, str, default, 0, 999999, 0, desc)


@dataclass(frozen=True)
class Spec:
    name: str
    title: str
    category: str
    desc: str
    params: list[Param]
    bars: int              # 至少需要多少根 K 线才能算
    stop_hint: float       # 切到这个策略时建议的止损百分比
    risk_note: str         # 该策略最典型的亏钱方式

    @property
    def defaults(self) -> dict[str, Any]:
        return {p.key: p.default for p in self.params}

    def to_dict(self) -> dict:
        out = {
            "name": self.name,
            "title": self.title,
            "category": self.category,
            "desc": self.desc,
            "bars": self.bars,
            "stop_hint": self.stop_hint,
            "risk_note": self.risk_note,
            "params": [p.to_dict() for p in self.params],
            "defaults": self.defaults,
        }
        # 进化策略的中文解释（模块级 dict，避免 frozen Spec 挂属性）
        try:
            from . import evo_registry  # noqa: PLC0415
            if self.name in evo_registry.EVO_EXPLAIN:
                out["explain"] = evo_registry.EVO_EXPLAIN[self.name]
                out["source"] = "evotrader"
        except Exception:  # noqa: BLE001 - 附加信息缺失不影响主结构
            pass
        return out


# --------------------------------------------------------------------------- #
# 指标（全部返回与输入等长的序列，头部不足处为 None，索引天然对齐）
# --------------------------------------------------------------------------- #
def sma_seq(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    if n <= 0:
        return out
    acc = 0.0
    for i, v in enumerate(vals):
        acc += v
        if i >= n:
            acc -= vals[i - n]
        if i >= n - 1:
            out[i] = acc / n
    return out


def ema_seq(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    if n <= 0 or len(vals) < n:
        return out
    k = 2.0 / (n + 1)
    prev = sum(vals[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(vals)):
        prev = vals[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def ema_of_seq(seq: list[float | None], n: int) -> list[float | None]:
    """对含 None 头部的序列做 EMA（MACD 的 signal 线用）。"""
    out: list[float | None] = [None] * len(seq)
    idx = [i for i, v in enumerate(seq) if v is not None]
    if len(idx) < n:
        return out
    sub = ema_seq([seq[i] for i in idx], n)  # type: ignore[list-item]
    for j, i in enumerate(idx):
        out[i] = sub[j]
    return out


def stdev_seq(vals: list[float], n: int) -> list[float | None]:
    """总体标准差（rolling），布林带与 Z-Score 用。"""
    out: list[float | None] = [None] * len(vals)
    if n <= 1 or len(vals) < n:
        return out
    s = 0.0
    s2 = 0.0
    for i, v in enumerate(vals):
        s += v
        s2 += v * v
        if i >= n:
            old = vals[i - n]
            s -= old
            s2 -= old * old
        if i >= n - 1:
            mean = s / n
            var = max(s2 / n - mean * mean, 0.0)
            out[i] = var ** 0.5
    return out


def rsi_seq(vals: list[float], n: int) -> list[float | None]:
    """Wilder RSI。"""
    out: list[float | None] = [None] * len(vals)
    if n <= 0 or len(vals) <= n:
        return out
    gain = loss = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gain += max(d, 0.0)
        loss += max(-d, 0.0)
    ag, al = gain / n, loss / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + max(d, 0.0)) / n
        al = (al * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    return out


def atr_seq(s: Series, n: int) -> list[float | None]:
    """Wilder ATR。"""
    L = len(s)
    out: list[float | None] = [None] * L
    if n <= 0 or L <= n:
        return out
    tr = [0.0] * L
    for i in range(L):
        if i == 0:
            tr[i] = s.h[i] - s.l[i]
        else:
            tr[i] = max(s.h[i] - s.l[i], abs(s.h[i] - s.c[i - 1]), abs(s.l[i] - s.c[i - 1]))
    prev = sum(tr[1 : n + 1]) / n
    out[n] = prev
    for i in range(n + 1, L):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def macd_seq(vals: list[float], fast: int, slow: int, signal: int):
    f = ema_seq(vals, fast)
    s = ema_seq(vals, slow)
    line: list[float | None] = [
        (f[i] - s[i]) if (f[i] is not None and s[i] is not None) else None for i in range(len(vals))
    ]
    sig = ema_of_seq(line, signal)
    hist: list[float | None] = [
        (line[i] - sig[i]) if (line[i] is not None and sig[i] is not None) else None
        for i in range(len(vals))
    ]
    return line, sig, hist


def adx_seq(s: Series, n: int):
    """返回 (adx, +DI, -DI)，Wilder 平滑。"""
    L = len(s)
    adx: list[float | None] = [None] * L
    pdi: list[float | None] = [None] * L
    mdi: list[float | None] = [None] * L
    if n <= 0 or L <= n + 1:
        return adx, pdi, mdi

    tr = [0.0] * L
    pdm = [0.0] * L
    mdm = [0.0] * L
    for i in range(1, L):
        up = s.h[i] - s.h[i - 1]
        dn = s.l[i - 1] - s.l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
        tr[i] = max(s.h[i] - s.l[i], abs(s.h[i] - s.c[i - 1]), abs(s.l[i] - s.c[i - 1]))

    st = sum(tr[1 : n + 1])
    sp = sum(pdm[1 : n + 1])
    sm = sum(mdm[1 : n + 1])
    dx_list: list[tuple[int, float]] = []
    for i in range(n, L):
        if i > n:
            st = st - st / n + tr[i]
            sp = sp - sp / n + pdm[i]
            sm = sm - sm / n + mdm[i]
        p = 100.0 * sp / st if st else 0.0
        m = 100.0 * sm / st if st else 0.0
        pdi[i], mdi[i] = p, m
        dx_list.append((i, 100.0 * abs(p - m) / (p + m) if (p + m) else 0.0))

    if len(dx_list) < n:
        return adx, pdi, mdi
    first = sum(d for _, d in dx_list[:n]) / n
    adx[dx_list[n - 1][0]] = first
    prev = first
    for i, dx in dx_list[n:]:
        prev = (prev * (n - 1) + dx) / n
        adx[i] = prev
    return adx, pdi, mdi


def stoch_seq(s: Series, k: int, d: int):
    L = len(s)
    K: list[float | None] = [None] * L
    D: list[float | None] = [None] * L
    if k <= 0 or L < k:
        return K, D
    for i in range(k - 1, L):
        hh = max(s.h[i - k + 1 : i + 1])
        ll = min(s.l[i - k + 1 : i + 1])
        K[i] = 50.0 if hh == ll else 100.0 * (s.c[i] - ll) / (hh - ll)
    dense = [v if v is not None else 0.0 for v in K]
    Dm = sma_seq(dense, d)
    for i in range(L):
        D[i] = Dm[i] if K[i] is not None else None
    return K, D


def supertrend_seq(s: Series, n: int, mult: float) -> list[int | None]:
    """标准 Supertrend：1 = 上升趋势，-1 = 下降趋势。"""
    L = len(s)
    atr = atr_seq(s, n)
    out: list[int | None] = [None] * L
    ub: list[float | None] = [None] * L
    lb: list[float | None] = [None] * L
    direction = 1
    for i in range(L):
        a = atr[i]
        if a is None:
            continue
        hl2 = (s.h[i] + s.l[i]) / 2.0
        raw_u, raw_l = hl2 + mult * a, hl2 - mult * a
        if i > 0 and ub[i - 1] is not None and lb[i - 1] is not None:
            prev_c = s.c[i - 1]
            raw_l = raw_l if (raw_l > lb[i - 1] or prev_c < lb[i - 1]) else lb[i - 1]  # type: ignore[operator]
            raw_u = raw_u if (raw_u < ub[i - 1] or prev_c > ub[i - 1]) else ub[i - 1]  # type: ignore[operator]
        ub[i], lb[i] = raw_u, raw_l
        if i > 0 and lb[i - 1] is not None and ub[i - 1] is not None:
            if direction == 1 and s.c[i] < lb[i - 1]:  # type: ignore[operator]
                direction = -1
            elif direction == -1 and s.c[i] > ub[i - 1]:  # type: ignore[operator]
                direction = 1
        out[i] = direction
    return out


def qqe_mod_seq(c: list[float], rsi_n: int = 6, sf: int = 5,
                 q_factor: float = 3.0, q_factor2: float = 1.61,
                 thresh: int = 3, boll_n: int = 50, boll_mult: float = 0.35):
    """QQE MOD（Mihkel100 版）+ A-V2 趋势线，纯 Python 实现。

    返回 (hist_dir, av2_dir)：
      hist_dir: 1 多头柱 / -1 空头柱 / 0 中性（双 QQE 共振 + Bollinger 阈值确认）
      av2_dir:  1 价格在 A-V2 线上方 / -1 下方
    视频（Yuchi Trader）参数为默认。
    """
    L = len(c)
    wilders = rsi_n * 2 - 1
    rsi1 = rsi_seq(c, rsi_n)
    rsi2 = rsi_seq(c, rsi_n)

    # RSI EMA 平滑
    rma1 = ema_of_seq(rsi1, sf)
    rma2 = ema_of_seq(rsi2, sf)

    # QQE 快线（factor=q_factor）与慢线（factor=q_factor2）
    def qqe_line(rma, factor):
        atr_rsi = [0.0] * L
        prev_rma = None
        for i in range(L):
            v = rma[i]
            if v is None:
                continue
            if prev_rma is not None:
                atr_rsi[i] = abs(prev_rma - v)
            prev_rma = v
        # dar = EMA(EMA(atr_rsi, wilders), wilders) * factor
        ma_atr = ema_of_seq(atr_rsi, wilders)
        dar = ema_of_seq(ma_atr, wilders)
        dar = [None if v is None else v * factor for v in dar]
        line = [None] * L
        for i in range(L):
            if rma[i] is not None:
                line[i] = rma[i] - 50.0
        return line, dar

    line1, _ = qqe_line(rma1, q_factor)
    line2, _ = qqe_line(rma2, q_factor2)

    # Bollinger 阈值（对 line1 做 SMA/StdDev）
    basis = sma_seq([v if v is not None else 0.0 for v in line1], boll_n)
    dev = [None] * L
    for i in range(L):
        if i + 1 >= boll_n:
            win = [v for v in line1[i - boll_n + 1:i + 1] if v is not None]
            if len(win) >= boll_n:
                m = sum(win) / len(win)
                var = sum((x - m) ** 2 for x in win) / len(win)
                dev[i] = boll_mult * (var ** 0.5)
    upper = [None] * L
    lower = [None] * L
    for i in range(L):
        if basis[i] is not None and dev[i] is not None:
            upper[i] = basis[i] + dev[i]
            lower[i] = basis[i] - dev[i]

    # A-V2 趋势线（EMA(close, 52) → EMA(10)）
    av2 = ema_of_seq(ema_seq(c, 52), 10)

    hist_dir: list[int | None] = [None] * L
    av2_dir: list[int | None] = [None] * L
    for i in range(L):
        if line1[i] is not None and line2[i] is not None:
            l1 = line1[i]
            l2 = line2[i]
            up_ok = l2 > thresh and upper[i] is not None and l1 > upper[i]
            dn_ok = l2 < -thresh and lower[i] is not None and l1 < lower[i]
            hist_dir[i] = 1 if up_ok else (-1 if dn_ok else 0)
        if av2[i] is not None:
            av2_dir[i] = 1 if c[i] > av2[i] else -1
    return hist_dir, av2_dir


def _quantile(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    ordered = sorted(vals)
    idx = min(max(int(len(ordered) * q), 0), len(ordered) - 1)
    return ordered[idx]


# --------------------------------------------------------------------------- #
# 策略基类
# --------------------------------------------------------------------------- #
class Strategy:
    spec: Spec = None  # type: ignore[assignment]

    def __init__(self, cfg: StrategyCfg):
        self.cfg = cfg

    # -- 参数读取 ---------------------------------------------------------
    def p(self, key: str) -> Any:
        raw = (self.cfg.params or {}).get(key)
        meta = next((x for x in self.spec.params if x.key == key), None)
        if meta is None:
            raise KeyError(f"策略 {self.spec.name} 没有参数 {key}")
        if raw is None:
            return meta.default
        return meta.typ(raw)

    # -- 取数 -------------------------------------------------------------
    def load(self, broker: Broker, symbol: str) -> Series:
        need = max(self.spec.bars * 2, 200)
        raw = broker.ohlcv(symbol, self.cfg.timeframe, need)
        o, h, l, c = [], [], [], []
        for row in raw:
            if len(row) < 5:
                continue
            o.append(float(row[1]))
            h.append(float(row[2]))
            l.append(float(row[3]))
            c.append(float(row[4]))
        return Series(o, h, l, c)

    def sig(self, symbol: str, side: str, reason: str) -> list[Signal]:
        return [Signal(symbol, side, float(self.cfg.stop_pct), reason)]

    def signals(self, broker: Broker, symbol: str) -> list[Signal]:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# 一、趋势跟随（8 个）
# --------------------------------------------------------------------------- #
class EmaCross(Strategy):
    spec = Spec(
        name="ema_cross",
        title="双均线交叉",
        category="trend",
        desc="快线 EMA 上穿慢线做多，下穿做空。最经典的趋势启动捕捉器，参数少、行为可预期。",
        params=[I("fast", "快线周期", 20, 3, 200, 1, "越小越灵敏，噪音越多"),
                I("slow", "慢线周期", 60, 10, 500, 1, "必须大于快线")],
        bars=65,
        stop_hint=0.012,
        risk_note="横盘震荡里会反复假叉，连续小亏。适合有明显趋势的时段，不适合深夜低波动。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        if f[-2] is None or sl[-2] is None:
            return []
        if f[-2] <= sl[-2] and f[-1] > sl[-1]:
            return self.sig(symbol, "long", "EMA 金叉")
        if f[-2] >= sl[-2] and f[-1] < sl[-1]:
            return self.sig(symbol, "short", "EMA 死叉")
        return []


class TrendPullback(Strategy):
    spec = Spec(
        name="trend_pullback",
        title="趋势回踩",
        category="trend",
        desc="确认均线多头排列后不追高，等价格回踩快线、收盘重新站上时进场。同一个趋势里进场更便宜。",
        params=[I("fast", "快线周期", 20, 3, 200, 1),
                I("slow", "慢线周期", 60, 10, 500, 1),
                F("pullback", "回踩容差", 0.004, 0.0005, 0.03, 0.0005, "最低价触及快线多少以内算回踩")],
        bars=65,
        stop_hint=0.010,
        risk_note="趋势已经结束时「回踩」变成「下跌中继」，亏损来得比双均线更快。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        if f[-2] is None or sl[-2] is None:
            return []
        tol = self.p("pullback")
        up = f[-1] > sl[-1] and f[-1] > f[-2]
        down = f[-1] < sl[-1] and f[-1] < f[-2]
        if up and s.l[-1] <= f[-1] * (1 + tol) and s.c[-1] > f[-1]:
            return self.sig(symbol, "long", "上升趋势回踩快线")
        if down and s.h[-1] >= f[-1] * (1 - tol) and s.c[-1] < f[-1]:
            return self.sig(symbol, "short", "下降趋势反抽快线")
        return []


class MacdCross(Strategy):
    spec = Spec(
        name="macd_cross",
        title="MACD 柱状转折",
        category="trend",
        desc="MACD 快慢线金叉/死叉时进场。比双均线多一层平滑，假信号更少但进场更晚。",
        params=[I("fast", "快线周期", 12, 3, 100, 1),
                I("slow", "慢线周期", 26, 6, 200, 1),
                I("signal", "信号线周期", 9, 2, 60, 1)],
        bars=40,
        stop_hint=0.013,
        risk_note="滞后是它的本性。快速 V 型反转时，MACD 交叉出来行情已经走完一半。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        _, _, hist = macd_seq(s.c, self.p("fast"), self.p("slow"), self.p("signal"))
        if hist[-1] is None or hist[-2] is None:
            return []
        if hist[-2] <= 0 < hist[-1]:
            return self.sig(symbol, "long", "MACD 柱转正")
        if hist[-2] >= 0 > hist[-1]:
            return self.sig(symbol, "short", "MACD 柱转负")
        return []


class DonchianBreak(Strategy):
    spec = Spec(
        name="donchian_break",
        title="唐奇安通道突破",
        category="trend",
        desc="收盘首次突破过去 N 根 K 线的最高/最低价。海龟法则的原型，最纯粹的突破逻辑。",
        params=[I("period", "通道周期", 20, 5, 200, 1, "越大越少信号，越可靠")],
        bars=25,
        stop_hint=0.015,
        risk_note="震荡市里这是标准的「高买低卖」机器。必须先确认波动率在放大。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < n + 3:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        prev_hh = max(s.h[-n - 2 : -2])
        prev_ll = min(s.l[-n - 2 : -2])
        if s.c[-1] > hh and s.c[-2] <= prev_hh:
            return self.sig(symbol, "long", f"突破 {n} 根高点 {hh:.2f}")
        if s.c[-1] < ll and s.c[-2] >= prev_ll:
            return self.sig(symbol, "short", f"跌破 {n} 根低点 {ll:.2f}")
        return []


class Supertrend(Strategy):
    spec = Spec(
        name="supertrend",
        title="ATR 超级趋势",
        category="trend",
        desc="用 ATR 构造动态上下轨，趋势翻转时进场。自带波动率自适应，止损距离天然跟着行情走。",
        params=[I("period", "ATR 周期", 10, 3, 100, 1),
                F("multiplier", "ATR 倍数", 3.0, 1.0, 8.0, 0.1)],
        bars=20,
        stop_hint=0.014,
        risk_note="倍数给小了会疯狂翻向，给大了会在转折点亏一整个 ATR。3.0 是震荡币的常见折中。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        d = supertrend_seq(s, self.p("period"), self.p("multiplier"))
        if d[-1] is None or d[-2] is None:
            return []
        if d[-2] == -1 and d[-1] == 1:
            return self.sig(symbol, "long", "Supertrend 转多")
        if d[-2] == 1 and d[-1] == -1:
            return self.sig(symbol, "short", "Supertrend 转空")
        return []


class SuperTrendQQE(Strategy):
    """SuperTrend + QQE MOD + A-V2 三指标共振（Yuchi Trader 视频版）

    入场：三指标同时同向才进（过滤假突破）
    出场：由 SuperTrend 反转 / stop_pct 控制（视频法则：ST 翻转即离场）
    止损：A-V2 线另一侧
    """
    spec = Spec(
        name="supertrend_qqe",
        title="SuperTrend+QQE MOD",
        category="trend",
        desc="SuperTrend 趋势方向 + QQE MOD 动能柱 + A-V2 趋势线，三指标共振才进场。"
             "适合有明显趋势的时段，可过滤大部分假突破。",
        params=[I("st_period", "ST ATR 周期", 9, 3, 50, 1, "视频默认 9"),
                F("st_mult", "ST ATR 倍数", 3.9, 1.0, 8.0, 0.1, "视频默认 3.9"),
                I("rsi_period", "QQE RSI 周期", 6, 3, 30, 1, "默认 6"),
                I("rsi_smooth", "RSI 平滑", 5, 3, 20, 1, "默认 5"),
                F("qqe_factor", "QQE 快线因子", 3.0, 1.0, 8.0, 0.1, "默认 3.0"),
                F("qqe_factor2", "QQE 慢线因子", 1.61, 1.0, 5.0, 0.1, "默认 1.61"),
                I("thresh", "QQE 阈值", 3, 1, 10, 1, "默认 3"),
                I("av2_len", "A-V2 EMA 周期", 52, 20, 100, 1, "默认 52"),
                I("av2_smooth", "A-V2 平滑", 10, 3, 30, 1, "默认 10")],
        bars=110,  # supertrend / qqe 的 warmup 需要
        stop_hint=0.014,
        risk_note="震荡市里三指标同时共振的信号很少，但一旦共振出现通常方向明确；"
                  "假突破过滤效果好，但趋势初期可能错过入场点。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []

        # 1) SuperTrend 方向（1 多 / -1 空）
        st_dir = supertrend_seq(s, self.p("st_period"), self.p("st_mult"))
        if st_dir[-1] is None or st_dir[-2] is None:
            return []

        # 2) QQE MOD 柱 + A-V2 方向
        hist_dir, av2_dir = qqe_mod_seq(
            s.c,
            rsi_n=self.p("rsi_period"),
            sf=self.p("rsi_smooth"),
            q_factor=self.p("qqe_factor"),
            q_factor2=self.p("qqe_factor2"),
            thresh=self.p("thresh"),
            boll_n=50, boll_mult=0.35,
        )
        if hist_dir[-1] is None or av2_dir[-1] is None:
            return []

        # 三指标共振才进场：ST 刚翻转 + QQE 同向 + A-V2 同向
        if st_dir[-2] == -1 and st_dir[-1] == 1:  # ST 翻多
            if hist_dir[-1] == 1 and av2_dir[-1] == 1:
                return self.sig(symbol, "long", "ST翻多+QQE多柱+AV2绿线 三共振")
            return []
        if st_dir[-2] == 1 and st_dir[-1] == -1:  # ST 翻空
            if hist_dir[-1] == -1 and av2_dir[-1] == -1:
                return self.sig(symbol, "short", "ST翻空+QQE空柱+AV2红线 三共振")
            return []
        return []


class KeltnerBreak(Strategy):
    spec = Spec(
        name="keltner_break",
        title="凯尔特纳通道突破",
        category="trend",
        desc="EMA 中轨 + ATR 带宽，收盘突破上/下轨顺势进场。与布林带的关键区别是带宽用 ATR，不会被单根暴涨撑爆。",
        params=[I("period", "中轨周期", 20, 5, 200, 1),
                F("multiplier", "ATR 倍数", 2.0, 0.5, 6.0, 0.1)],
        bars=30,
        stop_hint=0.014,
        risk_note="趋势末端突破经常是最后一棒。配合 ADX 过滤可以砍掉一部分。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        mid = ema_seq(s.c, self.p("period"))
        a = atr_seq(s, self.p("period"))
        if mid[-2] is None or a[-2] is None:
            return []
        k = self.p("multiplier")
        up_now, up_prev = mid[-1] + k * a[-1], mid[-2] + k * a[-2]
        dn_now, dn_prev = mid[-1] - k * a[-1], mid[-2] - k * a[-2]
        if s.c[-1] > up_now and s.c[-2] <= up_prev:
            return self.sig(symbol, "long", "上轨突破")
        if s.c[-1] < dn_now and s.c[-2] >= dn_prev:
            return self.sig(symbol, "short", "下轨突破")
        return []


class AoyingBreak(Strategy):
    """熬鹰资本 · 右侧突破 + 波动扩张确认（ATR 近似放量）

    提炼自交易员「熬鹰资本」(@thankUcrypto) 公开的右侧交易打法：
      · 4h 级别为主（弱化传统指标，只看裸 K 结构 + 波动/量能）
      · 大阳/大阴突破关键位时果断追入（右侧，很多人不敢追他最能吃）
      · 动能确认：突破伴随波动率扩张（ATR >= 均值×倍数，近似"放量"）
      · 止损铁律：突破失败、回到成本线直接离场认错
      · 杠杆风控：主流币 <=3x、山寨币 <=1x（由槽位配置，本策略只出方向）

    工程说明：熬鹰本人"没有固定系统、完全随机应变"，此处只把最能复刻的
    「右侧突破 + 动能确认 + 突破失败即认错」机械化为策略。事件驱动（消息面/
    叙事）无法量化，不在范围内。因 WEEX 行情不返回成交量，动能确认用 ATR
    波动扩张近似（大资金涌入→波动加剧，与放量高度相关）。
    """
    spec = Spec(
        name="aoying_break",
        title="熬鹰突破（右侧+动能）",
        category="trend",
        desc="提炼熬鹰资本右侧打法：突破 N 周期高点/低点 + 大实体阳/阴线，"
             "且 ATR 波动扩张(>=均值×倍数,近似放量)才进场，突破失败回成本即止损。"
             "建议 4h 周期；主流币配 <=3x、山寨币 <=1x 杠杆。",
        params=[I("period", "突破周期(高低点)", 20, 5, 100, 1, "前 N 根确认突破"),
                I("atr_n", "ATR 周期", 14, 5, 50, 1, "波动率基准"),
                F("atr_mult", "动能倍数", 1.3, 1.0, 4.0, 0.1, "ATR>=均值×此值=扩张(近似放量)"),
                F("body_min", "突破K最小实体", 0.6, 0.1, 1.0, 0.05, "实体占全K比例(过滤十字星)"),
                I("confirm", "收盘确认根数", 1, 1, 3, 1, "连续几根收在区间外才进")],
        bars=80,
        stop_hint=0.02,
        risk_note="右侧追突破在震荡市容易被来回打脸(追高被套)。假突破是主要亏损来源，"
                  "动能倍数调高可过滤但会错过机会；突破失败必须快速认错。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = len(s)
        if n < self.spec.bars:
            return []

        p = self.p("period")
        atr_n = self.p("atr_n")
        atr_mult = self.p("atr_mult")
        body_min = self.p("body_min")
        confirm = self.p("confirm")

        # ATR 扩张：刚收盘这根 ATR vs 前面 atr_n 根 ATR 均值
        a = atr_seq(s, atr_n)
        a_now = a[-1]
        a_base = [x for x in a[-1 - atr_n - 1:-1] if x is not None]
        if a_now is None or len(a_base) < atr_n:
            return []
        a_avg = sum(a_base) / len(a_base)
        if a_avg <= 0:
            return []
        expand_ok = a_now >= a_avg * atr_mult

        # 突破参考区间：不含刚收盘这根，看之前的 p 根
        i = -1
        if n < p + confirm + 1:
            return []
        prior_high = max(s.h[i - confirm - p:i - confirm])
        prior_low = min(s.l[i - confirm - p:i - confirm])

        # 阳线实体比例（(收-开)/全K），过滤十字星假突破
        rng = max(s.h[i] - s.l[i], 1e-9)
        body_ratio = (s.c[i] - s.o[i]) / rng
        body_ok_long = body_ratio >= body_min
        body_ok_short = (-body_ratio) >= body_min

        # 连续 confirm 根收在区间外
        up_confirm = all(s.c[i - k] > prior_high for k in range(confirm)) if confirm > 1 \
            else (s.c[i] > prior_high)
        dn_confirm = all(s.c[i - k] < prior_low for k in range(confirm)) if confirm > 1 \
            else (s.c[i] < prior_low)

        if up_confirm and expand_ok and body_ok_long:
            return self.sig(symbol, "long",
                            f"熬鹰右侧突破:ATR扩张{a_now/a_avg:.1f}x破{p}高")
        if dn_confirm and expand_ok and body_ok_short:
            return self.sig(symbol, "short",
                            f"熬鹰右侧突破:ATR扩张{a_now/a_avg:.1f}x破{p}低")
        return []


class DualThrust(Strategy):
    spec = Spec(
        name="dual_thrust",
        title="双推力区间突破",
        category="trend",
        desc="用前 N 根的区间宽度算出当根上下触发价，开盘后向上突破做多、向下突破做空。日内策略的经典款。",
        params=[I("period", "区间周期", 6, 2, 60, 1),
                F("k1", "上轨系数", 0.5, 0.1, 2.0, 0.05),
                F("k2", "下轨系数", 0.5, 0.1, 2.0, 0.05)],
        bars=12,
        stop_hint=0.010,
        risk_note="必须配合固定止损。区间被大阳线一次性穿透后回抽，是这个策略最常见的亏损形态。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < n + 2:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        hc = max(s.c[-n - 1 : -1])
        lc = min(s.c[-n - 1 : -1])
        rng = max(hh - lc, hc - ll)
        if rng <= 0:
            return []
        up = s.o[-1] + self.p("k1") * rng
        dn = s.o[-1] - self.p("k2") * rng
        if s.c[-1] > up:
            return self.sig(symbol, "long", f"上破 {up:.2f}")
        if s.c[-1] < dn:
            return self.sig(symbol, "short", f"下破 {dn:.2f}")
        return []


class AdxTrend(Strategy):
    spec = Spec(
        name="adx_trend",
        title="ADX 趋势过滤 +DI 交叉",
        category="trend",
        desc="只有 ADX 超过阈值（说明当前真有趋势）时，才跟随 +DI/-DI 交叉进场。专治震荡市里的连续假信号。",
        params=[I("period", "ADX 周期", 14, 5, 100, 1),
                F("threshold", "ADX 阈值", 22.0, 10.0, 60.0, 1.0, "低于此值视为无趋势，不进场")],
        bars=40,
        stop_hint=0.013,
        risk_note="ADX 是滞后指标，趋势末端它才刚过热，此时进场容易接最后一棒。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        adx, pdi, mdi = adx_seq(s, self.p("period"))
        if None in (adx[-1], adx[-2], pdi[-2], mdi[-2]):
            return []
        th = self.p("threshold")
        if adx[-1] < th:
            return []
        if pdi[-2] <= mdi[-2] and pdi[-1] > mdi[-1]:
            return self.sig(symbol, "long", f"ADX {adx[-1]:.1f} ↑ +DI 金叉")
        if pdi[-2] >= mdi[-2] and pdi[-1] < mdi[-1]:
            return self.sig(symbol, "short", f"ADX {adx[-1]:.1f} ↑ -DI 金叉")
        return []


# --------------------------------------------------------------------------- #
# 二、均值回归（6 个）
# --------------------------------------------------------------------------- #
class BollRevert(Strategy):
    spec = Spec(
        name="boll_revert",
        title="布林带回归",
        category="mean_reversion",
        desc="价格触及/跌破下轨做多、触及/突破上轨做空，赌价格回到中轨。区间行情的主力武器。",
        params=[I("period", "均线周期", 20, 5, 200, 1),
                F("multiplier", "标准差倍数", 2.0, 1.0, 5.0, 0.1)],
        bars=25,
        stop_hint=0.008,
        risk_note="单边行情里会一直贴着上轨往上走，逆势加仓就是从这里爆的。必须严格止损，不许扛。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < self.spec.bars:
            return []
        mid = sma_seq(s.c, n)
        sd = stdev_seq(s.c, n)
        if mid[-2] is None or sd[-2] is None:
            return []
        k = self.p("multiplier")
        if s.c[-2] >= mid[-2] - k * sd[-2] and s.c[-1] < mid[-1] - k * sd[-1]:
            return self.sig(symbol, "long", "跌破布林下轨")
        if s.c[-2] <= mid[-2] + k * sd[-2] and s.c[-1] > mid[-1] + k * sd[-1]:
            return self.sig(symbol, "short", "突破布林上轨")
        return []


class AtrRevert(Strategy):
    spec = Spec(
        name="atr_revert",
        title="ATR 通道回归",
        category="mean_reversion",
        desc="以 SMA 为中枢、ATR 为半径画通道，价格冲出通道后又收回时反向进场。比布林带更抗极端值。",
        params=[I("period", "中枢周期", 20, 5, 200, 1),
                F("multiplier", "ATR 倍数", 2.5, 1.0, 6.0, 0.1)],
        bars=30,
        stop_hint=0.009,
        risk_note="通道被突破往往意味着趋势启动，此时反向进场等于逆势。缩量假突破才是它的甜点区。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < self.spec.bars:
            return []
        mid = sma_seq(s.c, n)
        a = atr_seq(s, n)
        if mid[-2] is None or a[-2] is None:
            return []
        k = self.p("multiplier")
        if s.c[-2] < mid[-2] - k * a[-2] and s.c[-1] > mid[-1] - k * a[-1]:
            return self.sig(symbol, "long", "通道下沿回收")
        if s.c[-2] > mid[-2] + k * a[-2] and s.c[-1] < mid[-1] + k * a[-1]:
            return self.sig(symbol, "short", "通道上沿回收")
        return []


class RsiReversal(Strategy):
    spec = Spec(
        name="rsi_reversal",
        title="RSI 超买超卖反转",
        category="mean_reversion",
        desc="RSI 从超卖区回升时做多，从超买区回落时做空。等拐头才动手，不接下跌中的刀。",
        params=[I("period", "RSI 周期", 14, 3, 100, 1),
                F("oversold", "超卖线", 30.0, 5.0, 45.0, 1.0),
                F("overbought", "超买线", 70.0, 55.0, 95.0, 1.0)],
        bars=30,
        stop_hint=0.008,
        risk_note="强趋势里 RSI 能在超买区待几十根 K 线，提前逆势进场会被一路推着走。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        r = rsi_seq(s.c, self.p("period"))
        if r[-1] is None or r[-2] is None:
            return []
        lo, hi = self.p("oversold"), self.p("overbought")
        if r[-2] < lo <= r[-1]:
            return self.sig(symbol, "long", f"RSI {r[-1]:.1f} 脱离超卖")
        if r[-2] > hi >= r[-1]:
            return self.sig(symbol, "short", f"RSI {r[-1]:.1f} 脱离超买")
        return []


class ZScoreRevert(Strategy):
    spec = Spec(
        name="zscore_revert",
        title="Z-Score 偏离回归",
        category="mean_reversion",
        desc="价格偏离均线超过 N 个标准差时反向进场。RSI 的连续版替代品，参数含义最直观。",
        params=[I("period", "统计周期", 20, 5, 200, 1),
                F("entry_z", "进场 Z 值", 2.0, 0.5, 5.0, 0.1, "越大越少信号，越极端")],
        bars=25,
        stop_hint=0.009,
        risk_note="标准差在极端行情里会瞬间扩大，Z 值被稀释，看起来「不够极端」就进场是常见错误。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < self.spec.bars:
            return []
        mid = sma_seq(s.c, n)
        sd = stdev_seq(s.c, n)
        if mid[-2] is None or not sd[-1] or not sd[-2]:
            return []
        z_now = (s.c[-1] - mid[-1]) / sd[-1]
        z_prev = (s.c[-2] - mid[-2]) / sd[-2]
        trigger = self.p("entry_z")
        if z_prev > -trigger >= z_now:
            return self.sig(symbol, "long", f"Z 下穿 -{trigger:.1f}（{z_now:.2f}）")
        if z_prev < trigger <= z_now:
            return self.sig(symbol, "short", f"Z 上穿 {trigger:.1f}（{z_now:.2f}）")
        return []


class StochReversal(Strategy):
    spec = Spec(
        name="stoch_reversal",
        title="随机指标金叉反转",
        category="mean_reversion",
        desc="%K 在超卖区上穿 %D 做多，在超买区下穿 %D 做空。比 RSI 更早给信号，也更早犯错。",
        params=[I("k", "K 周期", 14, 3, 100, 1),
                I("d", "D 周期", 3, 2, 20, 1),
                F("oversold", "超卖线", 20.0, 5.0, 40.0, 1.0),
                F("overbought", "超买线", 80.0, 60.0, 95.0, 1.0)],
        bars=25,
        stop_hint=0.008,
        risk_note="信号频率高，手续费与滑点会吃掉大部分理论收益。必须把止损和频率一起控制。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        K, D = stoch_seq(s, self.p("k"), self.p("d"))
        if K[-2] is None or D[-2] is None:
            return []
        lo, hi = self.p("oversold"), self.p("overbought")
        if K[-2] <= D[-2] and K[-1] > D[-1] and K[-2] < lo:
            return self.sig(symbol, "long", f"K {K[-1]:.1f} 低位金叉")
        if K[-2] >= D[-2] and K[-1] < D[-1] and K[-2] > hi:
            return self.sig(symbol, "short", f"K {K[-1]:.1f} 高位死叉")
        return []


class MeanDev(Strategy):
    spec = Spec(
        name="mean_dev",
        title="均线偏离回归",
        category="mean_reversion",
        desc="价格偏离 EMA 超过固定百分比就反向进场。不带统计假设，只看「涨太快/跌太快」。",
        params=[I("period", "均线周期", 20, 5, 200, 1),
                F("dev", "偏离阈值", 0.02, 0.002, 0.15, 0.001, "相对 EMA 的偏离比例")],
        bars=25,
        stop_hint=0.009,
        risk_note="趋势行情里偏离可以持续扩大，固定阈值会被反复穿透。这是所有固定阈值策略的共性弱点。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        e = ema_seq(s.c, self.p("period"))
        if e[-2] is None:
            return []
        dev_now = (s.c[-1] - e[-1]) / e[-1]
        dev_prev = (s.c[-2] - e[-2]) / e[-2]
        th = self.p("dev")
        if dev_prev > -th >= dev_now:
            return self.sig(symbol, "long", f"偏离下穿 -{th:.2%}（{dev_now:.2%}）")
        if dev_prev < th <= dev_now:
            return self.sig(symbol, "short", f"偏离上穿 {th:.2%}（{dev_now:.2%}）")
        return []


# --------------------------------------------------------------------------- #
# 三、动量（4 个）
# --------------------------------------------------------------------------- #
class RocMomentum(Strategy):
    spec = Spec(
        name="roc_momentum",
        title="ROC 变动率动量",
        category="momentum",
        desc="N 根 K 线的涨跌幅穿过阈值时顺势进场。追的是「已经启动且在加速」的那一段。",
        params=[I("period", "回看周期", 10, 2, 100, 1),
                F("threshold", "动量阈值", 0.01, 0.001, 0.1, 0.001, "超过此涨跌幅才认动量")],
        bars=25,
        stop_hint=0.011,
        risk_note="动量策略的死亡区是「冲高回落再冲高」，会在同一个位置反复被扫损。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        th = self.p("threshold")
        if len(s) < n + 3:
            return []
        roc_now = s.c[-1] / s.c[-1 - n] - 1
        roc_prev = s.c[-2] / s.c[-1 - n - 1] - 1
        if roc_prev <= th < roc_now:
            return self.sig(symbol, "long", f"{n} 根动量 {roc_now:+.2%}")
        if roc_prev >= -th > roc_now:
            return self.sig(symbol, "short", f"{n} 根动量 {roc_now:+.2%}")
        return []


class MomentumBreak(Strategy):
    spec = Spec(
        name="momentum_break",
        title="动量新高突破",
        category="momentum",
        desc="突破 N 根新高且动量达到阈值才进场。比纯突破多一道确认，专门过滤缩量假突破。",
        params=[I("lookback", "回看根数", 30, 5, 300, 1),
                F("threshold", "动量阈值", 0.005, 0.0005, 0.1, 0.0005)],
        bars=35,
        stop_hint=0.013,
        risk_note="参数调得越紧信号越少，容易错过整段行情。先跑一周 dry-run 看信号频率。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("lookback")
        th = self.p("threshold")
        if len(s) < n + 3:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        roc = s.c[-1] / s.c[-1 - n] - 1
        if s.c[-1] > hh and roc > th:
            return self.sig(symbol, "long", f"{n} 根新高 {roc:+.2%}")
        if s.c[-1] < ll and roc < -th:
            return self.sig(symbol, "short", f"{n} 根新低 {roc:+.2%}")
        return []


class BollBreakout(Strategy):
    spec = Spec(
        name="boll_breakout",
        title="布林带突破（顺势）",
        category="momentum",
        desc="与布林回归相反：突破上轨视为强势启动做多，跌破下轨做空。同一套指标，两种世界观。",
        params=[I("period", "均线周期", 20, 5, 200, 1),
                F("multiplier", "标准差倍数", 2.0, 1.0, 5.0, 0.1)],
        bars=25,
        stop_hint=0.013,
        risk_note="震荡市里它是亏损机器，必须在波动率放大期使用。别在窄幅盘整里开它。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < self.spec.bars:
            return []
        mid = sma_seq(s.c, n)
        sd = stdev_seq(s.c, n)
        if mid[-2] is None or sd[-2] is None:
            return []
        k = self.p("multiplier")
        if s.c[-2] <= mid[-2] + k * sd[-2] and s.c[-1] > mid[-1] + k * sd[-1]:
            return self.sig(symbol, "long", "上轨突破")
        if s.c[-2] >= mid[-2] - k * sd[-2] and s.c[-1] < mid[-1] - k * sd[-1]:
            return self.sig(symbol, "short", "下轨突破")
        return []


class SqueezeBreak(Strategy):
    spec = Spec(
        name="squeeze_break",
        title="波动率挤压突破",
        category="momentum",
        desc="布林带宽压缩到近期低分位（挤压）之后，价格突破上/下轨时顺势进场。抓的是「平静之后的爆发」。",
        params=[I("period", "均线周期", 20, 5, 200, 1),
                F("multiplier", "标准差倍数", 2.0, 1.0, 5.0, 0.1),
                I("squeeze_pct", "挤压分位", 30, 5, 60, 1, "带宽低于近 100 根的百分之几分位算挤压")],
        bars=120,
        stop_hint=0.012,
        risk_note="挤压之后可能向上也可能向下，突破方向才是唯一依据。不要在挤压阶段提前埋伏。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < self.spec.bars:
            return []
        mid = sma_seq(s.c, n)
        sd = stdev_seq(s.c, n)
        if mid[-2] is None or sd[-2] is None or not mid[-1]:
            return []
        k = self.p("multiplier")
        widths = [
            (2 * k * sd[i] / mid[i])  # type: ignore[operator]
            for i in range(len(s))
            if sd[i] is not None and mid[i]
        ]
        hist = widths[-100:]
        thr = _quantile(hist, self.p("squeeze_pct") / 100.0)
        squeezed = min(widths[-6:]) <= thr
        if not squeezed:
            return []
        up_now, up_prev = mid[-1] + k * sd[-1], mid[-2] + k * sd[-2]
        dn_now, dn_prev = mid[-1] - k * sd[-1], mid[-2] - k * sd[-2]
        if s.c[-1] > up_now and s.c[-2] <= up_prev:
            return self.sig(symbol, "long", "挤压后向上突破")
        if s.c[-1] < dn_now and s.c[-2] >= dn_prev:
            return self.sig(symbol, "short", "挤压后向下突破")
        return []


# --------------------------------------------------------------------------- #
# 四、链动云风格（12 个）——按 ldyquant.com 策略广场的逻辑描述复刻
#     原作是闭源回测脚本，这里按文字描述的规则用 OHLC 重实现，
#     全都不依赖成交量（WEEX K 线只有 5 列），OBV/量能类用价格方向近似。
# --------------------------------------------------------------------------- #
class TidalDual(Strategy):
    """潮汐双擎 · 突破与回归：趋势突破抓主浪，低波回归补震荡，1H 双引擎。"""

    spec = Spec(
        name="ldy_tidal_dual",
        title="潮汐双擎 · 突破与回归",
        category="ldy",
        desc="趋势突破抓主浪，低波回归补震荡；1H 双引擎，固定仓位一单一结，高胜率、低回撤、纪律优先。"
             "（复刻自链动云策略广场，突破用唐奇安通道，回归只在低波动时启用）",
        params=[I("break_period", "突破周期", 20, 5, 200, 1, "唐奇安通道回看根数"),
                I("boll_period", "回归均线周期", 20, 5, 200, 1),
                F("boll_mult", "回归标准差倍数", 2.0, 1.0, 5.0, 0.1),
                F("lowvol_q", "低波分位阈值", 0.3, 0.05, 0.6, 0.05, "ATR 处于近 60 根的低分位才做回归")],
        bars=70,
        stop_hint=0.015,
        risk_note="突破与回归在同一根 K 线上给出相反信号时会抵消；低波回归在趋势启动初期容易被反向推走。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("break_period")
        if len(s) < max(self.spec.bars, n + 5):
            return []
        # 引擎一：唐奇安突破
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        prev_hh = max(s.h[-n - 2 : -2])
        prev_ll = min(s.l[-n - 2 : -2])
        if s.c[-1] > hh and s.c[-2] <= prev_hh:
            return self.sig(symbol, "long", f"双擎·突破 {n} 根高点")
        if s.c[-1] < ll and s.c[-2] >= prev_ll:
            return self.sig(symbol, "short", f"双擎·跌破 {n} 根低点")
        # 引擎二：低波下的布林回归
        bn = self.p("boll_period")
        atr = atr_seq(s, 14)
        hist = [a for a in atr[-60:] if a is not None]
        if not hist or atr[-1] is None:
            return []
        thr = _quantile(hist, self.p("lowvol_q"))
        if atr[-1] > thr:
            return []  # 不在低波区，不做回归
        mid = sma_seq(s.c, bn)
        sd = stdev_seq(s.c, bn)
        if mid[-2] is None or sd[-2] is None:
            return []
        k = self.p("boll_mult")
        if s.c[-2] >= mid[-2] - k * sd[-2] and s.c[-1] < mid[-1] - k * sd[-1]:
            return self.sig(symbol, "long", "双擎·低波下轨回归")
        if s.c[-2] <= mid[-2] + k * sd[-2] and s.c[-1] > mid[-1] + k * sd[-1]:
            return self.sig(symbol, "short", "双擎·低波上轨回归")
        return []


class BluntBlade(Strategy):
    """S06 · 钝刀：通道破了才进，止损宽、止盈近，一单一结不摊平。"""

    spec = Spec(
        name="ldy_blunt_blade",
        title="S06 · 钝刀 不贪不惧",
        category="ldy",
        desc="通道没破之前一动不动；破了才进。进了之后止损放得足够宽（让别人扫不到）、止盈收得足够近（风一变就走）。"
             "一次只做一单，不加仓、不摊平，平了当根不反手。（复刻自链动云 S06）",
        params=[I("period", "通道周期", 30, 5, 200, 1),
                F("buffer", "突破缓冲", 0.001, 0.0, 0.02, 0.001, "收盘需超出通道多少才算破")],
        bars=35,
        stop_hint=0.030,
        risk_note="宽止损意味着单笔亏损金额大；震荡市频繁假突破会被宽止损慢慢磨。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < n + 3:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        buf = self.p("buffer")
        if s.c[-2] <= hh and s.c[-1] > hh * (1 + buf):
            return self.sig(symbol, "long", f"钝刀·上破通道 {hh:.2f}")
        if s.c[-2] >= ll and s.c[-1] < ll * (1 - buf):
            return self.sig(symbol, "short", f"钝刀·下破通道 {ll:.2f}")
        return []


class SixFilter(Strategy):
    """六重滤网 · 单向短打：均线方向 + K线颜色 + 振幅 + 延伸度 + 波动率 + 笔间隔。"""

    spec = Spec(
        name="ldy_six_filter",
        title="六重滤网 · 单向短打",
        category="ldy",
        desc="方向只看长期均线与 K 线颜色；出手要过振幅、延伸度、效率比、波动率、风险敞口、笔间隔六道筛选。"
             "全部通过才进场，一单一结、固定仓位；止损宽、止盈紧，到点走人。宁可错过也不勉强。（复刻自链动云六重滤网）",
        params=[I("ma_period", "长期均线", 100, 20, 300, 1, "只做均线方向的单"),
                I("atr_period", "ATR 周期", 14, 5, 50, 1),
                F("min_amp", "最小振幅", 0.006, 0.001, 0.05, 0.001, "当根振幅低于此值不出手"),
                F("max_ext", "最大延伸度", 0.03, 0.005, 0.15, 0.005, "收盘离均线超过此值视为追高，不出手")],
        bars=110,
        stop_hint=0.020,
        risk_note="六道筛网会把信号压得很稀；参数调紧后可能整段行情都不出手，回测胜率高但样本少。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        ma = ema_seq(s.c, self.p("ma_period"))
        if ma[-1] is None:
            return []
        atr = atr_seq(s, self.p("atr_period"))
        if atr[-1] is None or atr[-1] <= 0:
            return []
        # 1) 振幅滤网
        amp = (s.h[-1] - s.l[-1]) / s.c[-1] if s.c[-1] else 0.0
        if amp < self.p("min_amp"):
            return []
        # 2) 延伸度滤网（离均线太远不追）
        ext = abs(s.c[-1] - ma[-1]) / ma[-1]
        if ext > self.p("max_ext"):
            return []
        # 3) K 线颜色 + 4) 均线方向，两者必须同向
        bull_bar = s.c[-1] > s.o[-1]
        bear_bar = s.c[-1] < s.o[-1]
        up = s.c[-1] > ma[-1] and ma[-1] > ma[-2]
        down = s.c[-1] < ma[-1] and ma[-1] < ma[-2]
        # 5) 波动率：ATR 相对价格在合理区间（0.1%~3%），过高视为异常
        vol = atr[-1] / s.c[-1] if s.c[-1] else 0.0
        if not (0.001 <= vol <= 0.03):
            return []
        # 6) 笔间隔：用「前一根是反向 K 线」近似一单一结的冷却
        if up and bull_bar and s.c[-2] <= s.o[-2]:
            return self.sig(symbol, "long", "六重滤网·多头全通过")
        if down and bear_bar and s.c[-2] >= s.o[-2]:
            return self.sig(symbol, "short", "六重滤网·空头全通过")
        return []


class CathodeYang(Strategy):
    """S04 · 阴极生阳：不追势，只等势尽；大势由均线定生死，回撤处接。"""

    spec = Spec(
        name="ldy_cathode_yang",
        title="S04 · 阴极生阳",
        category="ldy",
        desc="不追势，只等势尽。大势由一根长期均线定生死，落子在一口回撤处；来了便接、不来便走。"
             "成交之后只有两条路：见好便收，或认错便斩，不加仓、不摊平。（复刻自链动云 S04）",
        params=[I("trend_ma", "大势均线", 200, 50, 400, 1, "价格在此均线上方只做多、下方只做空"),
                I("rsi_period", "RSI 周期", 14, 3, 50, 1),
                F("deep", "回撤深度线", 35.0, 10.0, 50.0, 1.0, "RSI 跌到此值以下视为势尽")],
        bars=210,
        stop_hint=0.025,
        risk_note="「势尽」是主观判断；强趋势里 RSI 可以长期不到低位，会一直空仓错过整段行情。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        ma = sma_seq(s.c, self.p("trend_ma"))
        r = rsi_seq(s.c, self.p("rsi_period"))
        if ma[-1] is None or r[-1] is None or r[-2] is None:
            return []
        deep = self.p("deep")
        # 大势向上 + RSI 从势尽处回升 → 阴极生阳做多
        if s.c[-1] > ma[-1] and r[-2] < deep <= r[-1]:
            return self.sig(symbol, "long", f"阴极生阳·RSI 由 {r[-2]:.0f} 回升")
        if s.c[-1] < ma[-1] and r[-2] > 100 - deep >= r[-1]:
            return self.sig(symbol, "short", f"阴极生阳·RSI 由 {r[-2]:.0f} 回落")
        return []


class Serein(Strategy):
    """SEREIN · 弱趋势均衡：均线收复 + 超卖回归 + 区间突破三类收敛。"""

    spec = Spec(
        name="ldy_serein",
        title="SEREIN · 弱趋势均衡",
        category="ldy",
        desc="多信号收敛型趋势系统：均线收复、超卖回归、区间突破三类条件互相印证后才建仓；止盈收紧、止损放宽，"
             "不赌单次判断，靠结构与纪律取胜。（复刻自链动云 SEREIN，三条件至少两条同向才出手）",
        params=[I("fast", "快线周期", 20, 5, 100, 1),
                I("slow", "慢线周期", 50, 10, 300, 1),
                I("rsi_period", "RSI 周期", 14, 3, 50, 1),
                I("don_period", "区间周期", 20, 5, 100, 1)],
        bars=60,
        stop_hint=0.018,
        risk_note="三条独立信号凑同向会显著减少交易次数；横盘时三条互相打架，容易长期空仓。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        r = rsi_seq(s.c, self.p("rsi_period"))
        n = self.p("don_period")
        if f[-1] is None or sl[-1] is None or r[-1] is None:
            return []
        votes_long = 0
        votes_short = 0
        # 条件一：均线收复（快线上穿慢线）
        if f[-2] <= sl[-2] and f[-1] > sl[-1]:
            votes_long += 1
        if f[-2] >= sl[-2] and f[-1] < sl[-1]:
            votes_short += 1
        # 条件二：超卖/超买回归
        if r[-2] < 30 <= r[-1]:
            votes_long += 1
        if r[-2] > 70 >= r[-1]:
            votes_short += 1
        # 条件三：区间突破
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        if s.c[-1] > hh:
            votes_long += 1
        if s.c[-1] < ll:
            votes_short += 1
        if votes_long >= 2 and votes_long > votes_short:
            return self.sig(symbol, "long", f"SEREIN·{votes_long} 条件同向做多")
        if votes_short >= 2 and votes_short > votes_long:
            return self.sig(symbol, "short", f"SEREIN·{votes_short} 条件同向做空")
        return []


class BilateralBreak(Strategy):
    """双向突破 · 顺势熔断：收盘破前高做多、破前低做空，空单只做均线上方回踩。"""

    spec = Spec(
        name="ldy_bilateral_break",
        title="双向突破 · 顺势熔断",
        category="ldy",
        desc="收盘站上前期高点就做多，跌破前低就做空，但空单只做长期均线上方的回踩。一次一单，止盈近、止损宽，"
             "平仓后强制冷却；账户回撤触及阈值立即全平并暂停。（复刻自链动云双向突破，熔断交由风控层）",
        params=[I("period", "突破周期", 20, 5, 200, 1),
                I("ma_period", "长期均线", 100, 20, 300, 1, "空单只在此均线上方做")],
        bars=110,
        stop_hint=0.022,
        risk_note="只做空单在均线上方的回踩，会漏掉均线下方的顺势空；熔断由 engine 的日回撤/亏损限额负责。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("period")
        if len(s) < max(self.spec.bars, n + 3):
            return []
        ma = ema_seq(s.c, self.p("ma_period"))
        if ma[-1] is None:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        if s.c[-2] <= hh and s.c[-1] > hh:
            return self.sig(symbol, "long", f"双向突破·破前高 {hh:.2f}")
        # 空单：只做长期均线上方的回踩破位
        if s.c[-2] >= ll and s.c[-1] < ll and s.c[-1] > ma[-1]:
            return self.sig(symbol, "short", f"双向突破·均线上方破前低 {ll:.2f}")
        return []


class PullbackLimit(Strategy):
    """趋势回撤限价：趋势成立之后不追，只等回踩；回撤越深仓位越轻。"""

    spec = Spec(
        name="ldy_pullback_limit",
        title="趋势回撤限价",
        category="ldy",
        desc="趋势成立之后，它不追，只等回踩。回撤位挂限价，价格来了才进场；止盈近、止损宽，趋势一断就离场。"
             "回撤越深，仓位越轻，不赌单次判断。（复刻自链动云趋势回撤限价）",
        params=[I("fast", "快线周期", 20, 5, 100, 1),
                I("slow", "慢线周期", 60, 10, 300, 1),
                F("pull", "回踩容差", 0.004, 0.001, 0.03, 0.001, "最低价触及快线多少以内算回踩"),
                F("max_depth", "最大回撤深度", 0.02, 0.005, 0.08, 0.005, "回撤超过此值视为趋势走坏，不接")],
        bars=70,
        stop_hint=0.016,
        risk_note="趋势中断时「回踩」变「下跌中继」，接刀式亏损来得快；回撤深度上限是唯一保护。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        if f[-2] is None or sl[-2] is None:
            return []
        tol = self.p("pull")
        depth = self.p("max_depth")
        up = f[-1] > sl[-1] and f[-1] > f[-2]
        down = f[-1] < sl[-1] and f[-1] < f[-2]
        if up:
            touch = s.l[-1] <= f[-1] * (1 + tol)
            back = s.c[-1] > f[-1]
            dist = (f[-1] - s.l[-1]) / f[-1] if f[-1] else 1.0
            if touch and back and dist <= depth:
                return self.sig(symbol, "long", f"回撤限价·回踩快线 {dist:.2%}")
        if down:
            touch = s.h[-1] >= f[-1] * (1 - tol)
            back = s.c[-1] < f[-1]
            dist = (s.h[-1] - f[-1]) / f[-1] if f[-1] else 1.0
            if touch and back and dist <= depth:
                return self.sig(symbol, "short", f"回撤限价·反抽快线 {dist:.2%}")
        return []


class FourPhenomena(Strategy):
    """四象裂变：四路信号共振，同向共振才进，ATR 自适应止盈止损，到期强平。"""

    spec = Spec(
        name="ldy_four_phenomena",
        title="四象裂变",
        category="ldy",
        desc="四路信号（均线、MACD、RSI、通道）共振才建仓；不猜顶、不抄底，只在已收盘 K 线上跟随；"
             "ATR 自适应止盈止损，到期强制离场。不赌单次判断，靠共振取胜。（复刻自链动云四象裂变）",
        params=[I("ma_period", "均线周期", 20, 5, 100, 1),
                I("macd_fast", "MACD 快线", 12, 3, 50, 1),
                I("macd_slow", "MACD 慢线", 26, 6, 100, 1),
                I("rsi_period", "RSI 周期", 14, 3, 50, 1),
                I("don_period", "通道周期", 20, 5, 100, 1)],
        bars=60,
        stop_hint=0.018,
        risk_note="四路共振信号极稀疏，可能长时间不出手；一旦出手方向通常已明确，但也会错过行情启动段。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        ma = ema_seq(s.c, self.p("ma_period"))
        _, _, hist = macd_seq(s.c, self.p("macd_fast"), self.p("macd_slow"), 9)
        r = rsi_seq(s.c, self.p("rsi_period"))
        n = self.p("don_period")
        if ma[-1] is None or hist[-1] is None or hist[-2] is None or r[-1] is None:
            return []
        hh = max(s.h[-n - 1 : -1])
        ll = min(s.l[-n - 1 : -1])
        long_v = 0
        short_v = 0
        # 路一：均线
        if s.c[-1] > ma[-1]:
            long_v += 1
        elif s.c[-1] < ma[-1]:
            short_v += 1
        # 路二：MACD 柱
        if hist[-1] > 0:
            long_v += 1
        elif hist[-1] < 0:
            short_v += 1
        # 路三：RSI 强弱
        if r[-1] > 50:
            long_v += 1
        elif r[-1] < 50:
            short_v += 1
        # 路四：通道（在高位做多/低位做空视为顺势）
        if s.c[-1] > hh:
            long_v += 1
        elif s.c[-1] < ll:
            short_v += 1
        if long_v >= 3 and long_v > short_v:
            return self.sig(symbol, "long", f"四象裂变·{long_v} 路共振做多")
        if short_v >= 3 and short_v > long_v:
            return self.sig(symbol, "short", f"四象裂变·{short_v} 路共振做空")
        return []


class DarkBladeWhale(Strategy):
    """BTC 1H·WIN60 暗刃猎鲸 V3：多头主攻、空头补刀，回撤结束再二次上车。"""

    spec = Spec(
        name="ldy_dark_blade",
        title="BTC 1H·WIN60 暗刃猎鲸 V3",
        category="ldy",
        desc="只猎鲸不捡虾米，专打 1H 级别最肥的趋势段：多头主攻、空头补刀，趋势确认就顺势重拳，"
             "回撤结束再二次上车。平均持仓久、不靠高频刷单，靠节奏、盈亏比和执行力收割。（复刻自链动云暗刃猎鲸 V3）",
        params=[I("fast", "快线周期", 50, 10, 200, 1),
                I("slow", "慢线周期", 150, 30, 400, 1),
                F("pull", "回撤结束确认", 0.003, 0.0, 0.02, 0.001, "回踩后收盘站回均线多少才二次上车")],
        bars=160,
        stop_hint=0.028,
        risk_note="长周期慢线意味着信号少、持仓久；趋势末端进场会吃到整段回撤，止损必须严格执行。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        if f[-2] is None or sl[-2] is None or f[-3] is None or sl[-3] is None:
            return []
        pull = self.p("pull")
        # 主攻：快线在慢线上方且首次金叉
        if f[-3] <= sl[-3] and f[-2] <= sl[-2] and f[-1] > sl[-1]:
            return self.sig(symbol, "long", "暗刃猎鲸·主攻金叉")
        # 二次上车：多头排列里回踩慢线后重新站上快线
        if f[-1] > sl[-1] and f[-2] > sl[-2]:
            if s.l[-1] <= f[-1] * (1 + pull) and s.c[-1] > f[-1] and s.c[-2] <= f[-2]:
                return self.sig(symbol, "long", "暗刃猎鲸·回撤结束二次上车")
        # 补刀：空头排列里的死叉
        if f[-3] >= sl[-3] and f[-2] >= sl[-2] and f[-1] < sl[-1]:
            return self.sig(symbol, "short", "暗刃猎鲸·补刀死叉")
        return []


class ForceObv(Strategy):
    """BTC30m Force21-OBV 量能波段：Force21 动量 + OBV 量能双信号共振。"""

    spec = Spec(
        name="ldy_force_obv",
        title="BTC30m Force21-OBV 量能波段",
        category="ldy",
        desc="30 分钟波段策略，Force21 动量 + OBV 量能双信号共振，过滤假信号。"
             "（复刻自链动云 Force21-OBV；WEEX K 线无成交量，OBV 用价格方向累积近似）",
        params=[I("force_period", "Force 周期", 21, 5, 100, 1),
                F("force_th", "Force 阈值", 0.005, 0.0005, 0.05, 0.0005, "带内位置偏离中值多少算有动量"),
                I("obv_ma", "OBV 均线", 20, 5, 100, 1)],
        bars=60,
        stop_hint=0.014,
        risk_note="用价格方向近似 OBV 会丢掉真实成交量的背离信息，信号质量低于原生量能策略。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = self.p("force_period")
        m = self.p("obv_ma")
        if len(s) < max(self.spec.bars, n + m + 5):
            return []
        # Force Index 近似：价格变动 × 方向（无成交量，用方向代替 volume）
        force = [0.0] * len(s)
        for i in range(1, len(s)):
            d = s.c[i] - s.c[i - 1]
            force[i] = d  # 方向×幅度，相当于 volume=1 的 Force
        fma = sma_seq(force, n)
        if fma[-1] is None:
            return []
        # OBV 近似：涨计+1、跌计-1 的累积
        obv = [0.0] * len(s)
        for i in range(1, len(s)):
            obv[i] = obv[i - 1] + (1.0 if s.c[i] > s.c[i - 1] else (-1.0 if s.c[i] < s.c[i - 1] else 0.0))
        obv_ma = sma_seq(obv, m)
        if obv_ma[-1] is None:
            return []
        # 归一化 Force，跟阈值比较
        fval = fma[-1] / s.c[-1] if s.c[-1] else 0.0
        th = self.p("force_th")
        obv_up = obv[-1] > obv_ma[-1]
        obv_dn = obv[-1] < obv_ma[-1]
        if fval > th and obv_up:
            return self.sig(symbol, "long", f"Force21-OBV·动量+量能同向多({fval:.2%})")
        if fval < -th and obv_dn:
            return self.sig(symbol, "short", f"Force21-OBV·动量+量能同向空({fval:.2%})")
        return []


class Trend5mBtc(Strategy):
    """5 分钟趋势追踪比特版：短周期趋势追踪，快进快出。"""

    spec = Spec(
        name="ldy_trend_5m_btc",
        title="5分钟趋势追踪比特版",
        category="ldy",
        desc="5 分钟级别趋势追踪，短线快进快出，顺势跟进、趋势一缓就走。"
             "（复刻自链动云 5 分钟趋势追踪比特版，标的建议 BTC）",
        params=[I("fast", "快线周期", 9, 3, 60, 1),
                I("slow", "慢线周期", 21, 6, 120, 1),
                I("atr_period", "ATR 周期", 14, 5, 50, 1),
                F("atr_mult", "ATR 追踪倍数", 2.0, 0.5, 5.0, 0.1, "价格回撤超过 N×ATR 视为趋势结束")],
        bars=30,
        stop_hint=0.008,
        risk_note="5 分钟噪声大，手续费与滑点占比高；趋势频繁反复时会被反复扫损。",
    )

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        if len(s) < self.spec.bars:
            return []
        f = ema_seq(s.c, self.p("fast"))
        sl = ema_seq(s.c, self.p("slow"))
        atr = atr_seq(s, self.p("atr_period"))
        if f[-1] is None or sl[-1] is None or f[-2] is None or sl[-2] is None or atr[-1] is None:
            return []
        # 快线在慢线上方 + 当根回撤不超 ATR 倍数 → 持有/进场多
        if f[-2] <= sl[-2] and f[-1] > sl[-1]:
            return self.sig(symbol, "long", "5m趋势·金叉跟进")
        if f[-2] >= sl[-2] and f[-1] < sl[-1]:
            return self.sig(symbol, "short", "5m趋势·死叉跟进")
        # 趋势延续中的加减仓信号（回踩不破 ATR）
        if f[-1] > sl[-1] and s.l[-1] < s.c[-2] - self.p("atr_mult") * atr[-1] * 0.5 and s.c[-1] > f[-1]:
            return self.sig(symbol, "long", "5m趋势·回踩续势")
        if f[-1] < sl[-1] and s.h[-1] > s.c[-2] + self.p("atr_mult") * atr[-1] * 0.5 and s.c[-1] < f[-1]:
            return self.sig(symbol, "short", "5m趋势·反抽续势")
        return []


class Trend5mEth(Trend5mBtc):
    """5 分钟趋势追踪以太版：与比特版同逻辑，标的建议 ETH。"""

    spec = Spec(
        name="ldy_trend_5m_eth",
        title="5分钟趋势追踪以太版",
        category="ldy",
        desc="5 分钟级别趋势追踪，短线快进快出，与比特版同逻辑，标的建议 ETH。"
             "（复刻自链动云 5 分钟趋势追踪以太版）",
        params=[I("fast", "快线周期", 9, 3, 60, 1),
                I("slow", "慢线周期", 21, 6, 120, 1),
                I("atr_period", "ATR 周期", 14, 5, 50, 1),
                F("atr_mult", "ATR 追踪倍数", 2.0, 0.5, 5.0, 0.1, "价格回撤超过 N×ATR 视为趋势结束")],
        bars=30,
        stop_hint=0.008,
        risk_note="ETH 波动比 BTC 更剧烈，5 分钟级别假信号更多，止损要更果断。",
    )




# --------------------------------------------------------------------------- #
# 移植自 FMZ 免费教学策略（策略广场）
# --------------------------------------------------------------------------- #
class FmzMedianMad(Strategy):
    """均值回归教学策略（中位数 / MAD）。

    移植自 FMZ 549579：
    - 用前 N 根已结束 K 线的对数收盘价中位数表示近期价格常态；
    - 用 MAD（中位数绝对偏差）衡量正常波动，把偏离标准化为 z；
    - 极端偏离只进入观察状态，偏离连续收窄并回到确认线内才开仓；
    - 开仓时冻结目标中枢，价格回靠目标则退出。
    教学版：单品种、单方向，固定数量。
    """
    spec = Spec(
        name="fmz_median_mad",
        title="均值回归·中位数/MAD（FMZ）",
        category="mean_reversion",
        desc="用对数收盘价中位数做中枢、MAD 做波动，极端偏离后回靠才反向进场。比 Z-Score 更抗异常值。",
        params=[
            I("lookback", "参照周期", 120, 20, 400, 5),
            F("extreme_z", "极端偏离线", 2.5, 1.5, 5.0, 0.1, "越过此 z 才进入观察"),
            F("confirm_z", "回靠确认线", 2.0, 0.5, 4.0, 0.1, "偏离收窄回到此 z 内才开仓"),
            I("confirm_bars", "连续收窄根数", 2, 1, 6, 1),
            F("stop", "固定止损", 0.04, 0.0, 0.2, 0.01, "0 关闭"),
        ],
        bars=140,
        stop_hint=0.012,
        risk_note="中位数对单边趋势反应慢，价格持续新高会长期「不回归」，逆势接刀是主要亏损来源。",
    )

    def _median_mad_z(self, closes, n):
        """返回每根 K 线的 (z, median)。用对数收盘价。"""
        import math
        zs = [None] * len(closes)
        for i in range(n - 1, len(closes)):
            win = [math.log(max(c, 1e-12)) for c in closes[i - n + 1:i + 1]]
            med = _quantile(win, 0.5)
            devs = [abs(x - med) for x in win]
            mad = _quantile(devs, 0.5)
            scale = 1.4826 * mad if mad > 0 else 0.0
            if scale > 0:
                zs[i] = ((math.log(max(closes[i], 1e-12)) - med) / scale, med)
        return zs

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = int(self.p("lookback"))
        if len(s) < self.spec.bars:
            return []
        zs = self._median_mad_z(s.c, n)
        ex, cf, cb = self.p("extreme_z"), self.p("confirm_z"), int(self.p("confirm_bars"))
        if zs[-1] is None or zs[-2] is None:
            return []
        # 当前 z 与前一 z
        z1 = zs[-1][0]
        z0 = zs[-2][0]
        # 连续收窄判断：|z| 在最近 cb 根逐步下降
        recent = [zs[k][0] for k in range(-cb - 1, 0) if zs[k] is not None]
        if len(recent) < cb + 1:
            return []
        contracting = all(abs(recent[i + 1]) < abs(recent[i]) for i in range(len(recent) - 1))
        # 多头：先向下极端，再回靠收窄
        if (z0 < -ex) and contracting and abs(z1) < cf and z1 < 0:
            return self.sig(symbol, "long", f"MAD 下偏离后回靠（z {z1:.2f}）")
        # 空头：先向上极端，再回靠收窄
        if (z0 > ex) and contracting and abs(z1) < cf and z1 > 0:
            return self.sig(symbol, "short", f"MAD 上偏离后回靠（z {z1:.2f}）")
        return []


class FmzThreeChannel(Strategy):
    """三通道合约突破教学策略（静态 / 布林带 / ATR）。

    移植自 FMZ 549476：
    - 三种通道：静态（前N高/低）、布林带（均值±kσ）、ATR（均值±k·ATR）；
    - 收盘突破压力线做多，跌破支撑线做空；
    - 价格回到突破线反向平仓；固定止损可选。
    """
    spec = Spec(
        name="fmz_three_channel",
        title="三通道突破（FMZ）",
        category="trend",
        desc="静态/布林/ATR 三选一通道，收盘突破上轨做多、下轨做空，回轨平仓。",
        params=[
            I("channel", "通道类型", 0, 0, 2, 1, "0静态 1布林 2ATR"),
            I("period", "通道周期", 20, 5, 200, 1),
            F("multiplier", "通道倍数", 2.0, 0.5, 5.0, 0.1),
            F("stop", "固定止损", 0.03, 0.0, 0.2, 0.01, "0 关闭"),
        ],
        bars=30,
        stop_hint=0.014,
        risk_note="区间震荡会反复假突破打止损，趋势不延续时最容易被来回扫。",
    )

    def _bounds(self, s, n, ch, k):
        """返回 (resistance, support, center) 序列（None 头部不足）。"""
        import math
        r, sup, ctr = [None] * len(s.c), [None] * len(s.c), [None] * len(s.c)
        if ch == 0:
            for i in range(n, len(s.c)):
                r[i] = max(s.h[i - n:i])
                sup[i] = min(s.l[i - n:i])
                ctr[i] = (r[i] + sup[i]) / 2
        elif ch == 1:
            mid = sma_seq(s.c, n)
            sd = stdev_seq(s.c, n)
            for i in range(len(s.c)):
                if mid[i] is not None and sd[i] is not None:
                    ctr[i] = mid[i]
                    r[i] = mid[i] + k * sd[i]
                    sup[i] = mid[i] - k * sd[i]
        else:
            mid = sma_seq(s.c, n)
            a = atr_seq(s, n)
            for i in range(len(s.c)):
                if mid[i] is not None and a[i] is not None:
                    ctr[i] = mid[i]
                    r[i] = mid[i] + k * a[i]
                    sup[i] = mid[i] - k * a[i]
        return r, sup, ctr

    def signals(self, broker, symbol):
        s = self.load(broker, symbol)
        n = int(self.p("period"))
        ch = int(self.p("channel"))
        k = self.p("multiplier")
        if len(s) < self.spec.bars:
            return []
        r, sup, ctr = self._bounds(s, n, ch, k)
        if r[-1] is None or r[-2] is None or sup[-1] is None or sup[-2] is None:
            return []
        # 收盘突破上轨做多（上一根在上轨内/下，这一根收盘越过上轨）
        if s.c[-2] <= r[-2] and s.c[-1] > r[-1]:
            return self.sig(symbol, "long", "三通道向上突破")
        # 收盘跌破下轨做空
        if s.c[-2] >= sup[-2] and s.c[-1] < sup[-1]:
            return self.sig(symbol, "short", "三通道向下突破")
        return []


# --------------------------------------------------------------------------- #
# AlphaMaster 因子策略（桥接 AlphaMaster 强化学习挖出的因子）
# --------------------------------------------------------------------------- #
class AmFactor(Strategy):
    """AlphaMaster 因子策略（桥接）。

    通过 HTTP 调用 AlphaMaster 桥接接口，实时算因子信号（含 A股/加密货币/外汇），
    然后按 direction 生成开仓信号。不需要 TradeQuant 装 torch，跨 venv 隔离。
    配置参数：
      am_url: AlphaMaster 桥接地址（默认 http://127.0.0.1:8765）
      am_source: 数据源（ashare/mt5/tradingview）
      am_symbol: AlphaMaster 侧的品种代码（如 600519 茅台）
      am_timeframe: K线周期（1m/5m/15m/1h/1d）
    """
    spec = Spec(
        name="am_factor",
        title="AlphaMaster 因子",
        category="ldy",
        desc="桥接 AlphaMaster 强化学习因子，按 factor 值 tanh 后的方向开仓。",
        params=[
            F("entry_thr", "入场阈值", 0.3, 0.05, 0.9, 0.05, "因子 |tanh(factor)| 超过此阈值才开仓"),
            F("stop_pct", "止损百分比", 0.02, 0.005, 0.1, 0.005, "止损距离"),
            S("am_url", "AlphaMaster 地址", "http://127.0.0.1:8765", "桥接接口地址"),
            S("am_source", "数据源", "ashare", "ashare/mt5/tradingview"),
            S("am_symbol", "AlphaMaster 品种", "", "600519 茅台 等"),
            S("am_timeframe", "K线周期", "1h", "1m/5m/15m/1h/1d"),
        ],
        bars=100,  # 只是用作最小 bar 数下限（实际信号由 AlphaMaster 算）
        stop_hint=0.02,
        risk_note="因子模型依赖历史数据拟合，实盘可能失效；建议小仓试运行。",
    )

    def _load_am_monitors(self) -> list[dict]:
        """从 AlphaMaster monitor_index.json 读取全部监控合约（多合约模式）。"""
        import json
        import os
        p = "/opt/alphamaster/strategies/monitor_index.json"
        if not os.path.exists(p):
            return []
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            return d.get("monitors", []) or []
        except Exception:
            return []

    def _eval_one(self, am_url, am_source, am_symbol, am_timeframe, entry_thr):
        """对单个合约调用 AlphaMaster 桥接，返回信号列表。"""
        import urllib.request
        import json

        url = f"{am_url}/api/bridge/signal"
        payload = json.dumps({
            "source": am_source,
            "symbol": am_symbol,
            "timeframe": am_timeframe,
            "formula": [],
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return []
        direction = data.get("direction")
        strength = float(data.get("strength") or 0.0)
        if strength < entry_thr:
            return []
        if direction == "LONG":
            return self.sig(am_symbol, "long", f"AlphaMaster 因子看多 (强度 {strength:.2f})")
        elif direction == "SHORT":
            return self.sig(am_symbol, "short", f"AlphaMaster 因子看空 (强度 {strength:.2f})")
        return []

    def signals(self, broker, symbol):
        import urllib.request
        import json

        am_url = (self.p("am_url") or "http://127.0.0.1:8765").rstrip("/")
        am_source = self.p("am_source") or "gate"
        am_symbol = self.p("am_symbol") or ""
        am_timeframe = self.p("am_timeframe") or "1h"
        entry_thr = float(self.p("entry_thr") or 0.3)

        # ── AM 爆改：多合约监控模式 ──
        # am_symbol 为空时，自动从 AlphaMaster monitor_index.json 读取全部监控合约批量评估
        if not am_symbol:
            monitors = self._load_am_monitors()
            if not monitors:
                return []
            sigs = []
            for m in monitors:
                msym = m.get("symbol", "")
                mtf = m.get("timeframe") or am_timeframe
                if not msym or msym == "index":
                    continue
                sigs.extend(self._eval_one(am_url, am_source, msym, mtf, entry_thr))
            return sigs

        # 单合约模式：直接评估指定 symbol
        return self._eval_one(am_url, am_source, am_symbol, am_timeframe, entry_thr)


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
_CLASSES = [
    EmaCross, TrendPullback, MacdCross, DonchianBreak, Supertrend, SuperTrendQQE,
    KeltnerBreak, DualThrust, AdxTrend,
    BollRevert, AtrRevert, RsiReversal, ZScoreRevert, StochReversal, MeanDev,
    RocMomentum, MomentumBreak, BollBreakout, SqueezeBreak,
    # 链动云风格 12 个
    TidalDual, BluntBlade, SixFilter, CathodeYang, Serein, BilateralBreak,
    PullbackLimit, FourPhenomena, DarkBladeWhale, ForceObv,
    Trend5mBtc, Trend5mEth,
    AoyingBreak,
    # 移植自 FMZ 免费教学策略
    FmzMedianMad, FmzThreeChannel,
    AmFactor,
]
REGISTRY: dict[str, Spec] = {}
BUILDERS: dict[str, type] = {}
for _cls in _CLASSES:
    REGISTRY[_cls.spec.name] = _cls.spec
    BUILDERS[_cls.spec.name] = _cls

CATEGORY_LABELS = {
    "trend": "趋势跟随",
    "mean_reversion": "均值回归",
    "momentum": "动量突破",
    "ldy": "链动云策略",
}


def all_specs() -> list[Spec]:
    return list(REGISTRY.values())


def spec_of(name: str) -> Spec:
    spec = REGISTRY.get(name)
    if spec is None:
        raise ValueError(f"策略库里没有 {name}，可用：{', '.join(REGISTRY)}")
    return spec


def default_params(name: str) -> dict[str, Any]:
    return spec_of(name).defaults


def validate_params(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """按 spec 校验；未知参数直接报错，避免用户以为改了其实没生效。"""
    spec = spec_of(name)
    known = {p.key: p for p in spec.params}
    out: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if key == "stop_pct":      # 止损是全局参数，由 engine 单独处理
            continue
        meta = known.get(key)
        if meta is None:
            raise ValueError(f"策略 {spec.title} 没有参数 {key}，可用：{', '.join(known)}")
        out[key] = meta.cast(value)
    return out


def build_strategy(cfg: StrategyCfg):
    """按名称构建策略实例。名称非法或参数越界统一抛 ValueError，由上层转 400 并告警。"""
    spec = spec_of(cfg.name)
    cfg.params = {**spec.defaults, **validate_params(cfg.name, cfg.params or {})}
    _validate_relations(cfg.name, cfg.params)
    return BUILDERS[cfg.name](cfg)


def _validate_relations(name: str, params: dict[str, Any]) -> None:
    """跨参数约束：单参数区间管不住的关系，在这里补。"""
    def need(a: str, b: str) -> None:
        if a in params and b in params and params[a] >= params[b]:
            raise ValueError(f"{a}({params[a]}) 必须小于 {b}({params[b]})")

    if name in ("ema_cross", "trend_pullback"):
        need("fast", "slow")
    elif name == "macd_cross":
        need("fast", "slow")
    elif name == "rsi_reversal":
        if params.get("oversold", 0) >= params.get("overbought", 100):
            raise ValueError("超卖线必须小于超买线")
    elif name == "stoch_reversal":
        if params.get("oversold", 0) >= params.get("overbought", 100):
            raise ValueError("超卖线必须小于超买线")
