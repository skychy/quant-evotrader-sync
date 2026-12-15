# -*- coding: utf-8 -*-
"""跨槽位回测与相关性分析。

这份文件存在的唯一目的：回答"我配的这几个槽位，是真的分散，还是同一个赌注下了三遍"。

四条硬约束（决定了下面每一行的写法）：

1. **没有未来函数，而且是从数据供给层切断的。**
   回测时喂给策略的不是整段 K 线，而是 `_WindowBroker` 里刚好截到第 i 根的切片
   （长度与实盘 `limit` 一致）。策略代码里就算写了 `s.c[-1]`，拿到的也只是当前收盘价，
   不可能看到下一根。这一条不能靠"策略作者自觉"。

2. **同一份策略代码。**
   直接 `build_strategy(cfg)` 然后 `.signals(broker, symbol)`，实盘怎么算，回测就怎么算。
   没有"回测专用简化版"——那种版本的回测结果一文不值。

3. **止损用 bar 内的 high/low 判定，不是收盘价。**
   1 分钟插针把止损打掉，用收盘价算是看不出来的，会系统性高估收益。
   跳空时按开盘价成交（比止损价更差），不假设"总能止损在理想价格"。

4. **仓位口径与实盘完全一致。**
   每一笔都走 `risk.plan_entry()`，止损过近、止损在强平线外、保证金额度不足
   这些拒绝路径全部保留，拒绝次数计入 `rejections`。回测里出现 reject，
   说明实盘那一天也会被拒绝 —— 这是特性，不是噪音。

口径声明（回测结果必须带着这句话看）：
  - 每笔按「初始权益 × 该槽位 risk_pct」定仓位（固定分数，不随曲线复利）。
    这样各槽位的美元盈亏可以直接相加得到组合曲线，相关性矩阵也不会被复利效应污染。
  - 手续费按 taker 双边计，滑点按单边计，默认都给的是保守值。
  - 不含资金费率（funding）。持仓超过 8 小时的策略会被系统性高估，这一点在
    `warnings` 里会提示，不假装没有。
"""
from __future__ import annotations

import csv
import json
import math
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .allocator import DEFAULT_FLOOR, allocate as allocate_risk
from .config import RiskCfg, SlotCfg, StrategyCfg, sym_key
from .risk import RiskRejected, plan_entry
from .strategies import (build_strategy, spec_of, Series, sma_seq, stdev_seq, atr_seq)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
TIMEFRAME_SEC: dict[str, int] = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "8h": 28800,
    "12h": 43200,
    "1d": 86400,
}
YEAR_SEC = 365 * 24 * 3600
MAX_BARS = 5000          # 单次回测样本上限，超过就截断（否则同步 HTTP 会阻塞）

# 从交易所实盘取数时的硬上限。WEEX 的 klines 单次最多 1000 根，而且
# **根本不支持 startTime/endTime 回溯**（实测传了也被忽略，永远返回最新 N 根），
# 所以 broker 数据源最多只能拿到 1000 根。回测默认要 1200 根 → 直接
# HTTP 400 -1142，前端只显示"一根 K 线都没取到"。
# 这里按数据源分开限，不要把 synthetic（可以造任意多根）也一起砍掉。
LIVE_MAX_BARS = 1000
DEFAULT_THRESHOLD = 0.60  # |相关性| 超过这个值就判定为"分散是假的"


def timeframe_seconds(tf: str) -> int:
    return TIMEFRAME_SEC.get(str(tf), 300)


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class Trade:
    slot: str
    side: str
    entry_i: int
    exit_i: int
    entry: float
    exit: float
    qty: float
    notional: float
    margin: float
    pnl: float
    pnl_pct: float        # 相对本笔保证金
    r_multiple: float     # 相对本笔计划风险（1R 是多少倍）
    reason: str           # stop / end
    bars: int

    def to_dict(self) -> dict:
        return {
            "slot": self.slot,
            "side": self.side,
            "entry_i": self.entry_i,
            "exit_i": self.exit_i,
            "entry": round(self.entry, 8),
            "exit": round(self.exit, 8),
            "qty": round(self.qty, 8),
            "notional": round(self.notional, 4),
            "margin": round(self.margin, 4),
            "pnl": round(self.pnl, 4),
            "pnl_pct": round(self.pnl_pct, 6),
            "r_multiple": round(self.r_multiple, 4),
            "reason": self.reason,
            "bars": self.bars,
        }


@dataclass
class SlotResult:
    slot_id: str
    symbol: str
    strategy: str
    title: str
    category: str
    timeframe: str
    stop_pct: float
    risk_pct: float
    initial: float
    start_i: int                       # 预热结束、开始出信号的位置
    ts: list[int] = field(default_factory=list)     # 每根 bar 的时间戳（ms），重采样对齐用
    ohlc: list[list[float]] = field(default_factory=list)   # [ts,o,h,l,c] 原始 K 线
    indicators: dict[str, list] = field(default_factory=dict)  # 指标线（前端叠加）
    equity: list[float] = field(default_factory=list)
    returns: list[float] = field(default_factory=list)
    direction: list[int] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    rejections: dict[str, int] = field(default_factory=dict)
    signals: int = 0
    errors: int = 0
    bars_held: int = 0
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def final_equity(self) -> float:
        return self.equity[-1] if self.equity else self.initial

    def to_dict(self, *, with_series: bool = False, series_points: int = 300) -> dict:
        data = {
            "slot": self.slot_id,
            "symbol": self.symbol,
            "strategy": self.strategy,
            "title": self.title,
            "category": self.category,
            "timeframe": self.timeframe,
            "stop_pct": round(self.stop_pct, 6),
            "risk_pct": round(self.risk_pct, 6),
            "initial": round(self.initial, 4),
            "final_equity": round(self.final_equity, 4),
            "start_i": self.start_i,
            "signals": self.signals,
            "errors": self.errors,
            "rejections": dict(sorted(self.rejections.items(), key=lambda kv: -kv[1])),
            "stats": self.stats,
            "trades": [t.to_dict() for t in self.trades[-50:]],
            "trade_count": len(self.trades),
            # K 线面板：蜡烛图数据 + 指标线 + 交易标记时间戳
            "ohlc": [
                {"time": int(r[0] // 1000), "open": r[1], "high": r[2], "low": r[3], "close": r[4]}
                for r in self.ohlc
            ],
            "indicators": self.indicators,
        }
        # 给 trades 补时间戳（entry_time/exit_time），供前端画开/平仓标记
        if self.ts:
            data["trades"] = [
                {**t, "entry_time": int(self.ts[t["entry_i"]] // 1000),
                 "exit_time": (int(self.ts[t["exit_i"]] // 1000) if t["exit_i"] >= 0 else None)}
                for t in data["trades"]
            ]
        if with_series:
            data["equity_curve"] = _downsample(self.equity, series_points)
            data["return_series"] = _downsample(self.returns, series_points)
        return data


def _downsample(series: list[float], points: int) -> list[float]:
    """等间隔抽稀，只用于前端画图；统计全部用全量数据算。"""
    n = len(series)
    if n <= points:
        return [round(v, 6) for v in series]
    step = n / points
    return [round(series[min(n - 1, int(i * step))], 6) for i in range(points)]


# --------------------------------------------------------------------------- #
# 行情来源
# --------------------------------------------------------------------------- #
class _WindowBroker:
    """只暴露「截至当前 bar」的行情，是"没有未来函数"的技术保证。

    刻意只实现 strategy 真正会用到的方法。少实现一个方法，就少一条泄漏未来的通路。
    """

    __slots__ = ("_rows", "_symbol")

    def __init__(self, rows: list[list[float]], symbol: str):
        self._rows = rows
        self._symbol = symbol

    def ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
        if not limit or limit <= 0:
            return list(self._rows)
        return self._rows[-int(limit):]

    def mark_price(self, symbol: str) -> float:
        return float(self._rows[-1][4])

    def equity(self) -> float:
        return 0.0

    def positions(self) -> list:
        return []

    def open_orders(self, symbol: str) -> list:
        return []


def _row(raw: Iterable[Any]) -> list[float] | None:
    vals = list(raw)
    if len(vals) < 5:
        return None
    try:
        return [
            float(vals[0]),
            float(vals[1]),
            float(vals[2]),
            float(vals[3]),
            float(vals[4]),
        ]
    except (TypeError, ValueError):
        return None


def normalize_bars(raw: Iterable[Any], *, limit: int = MAX_BARS) -> list[list[float]]:
    """把任意来源的 K 线统一成 [ts, o, h, l, c]，并做基本面校验。"""
    rows: list[list[float]] = []
    for item in raw or []:
        r = _row(item)
        if r is None:
            continue
        if r[1] <= 0 or r[2] <= 0 or r[3] <= 0 or r[4] <= 0:
            continue
        if r[2] < r[3]:          # high < low，数据坏了
            continue
        rows.append(r)
    rows.sort(key=lambda r: r[0])
    if limit and len(rows) > limit:
        rows = rows[-limit:]
    return rows


def synthetic_bars(
    *,
    symbol: str = "BTC",
    timeframe: str = "15m",
    count: int = 1200,
    seed: int | None = None,
    base: float = 60000.0,
    vol: float = 0.0035,
    regime: str = "cycle",
) -> list[list[float]]:
    """确定性合成行情：同一个 (symbol, regime, seed) 永远生成同一段走势。

    用途是把"回测"和"界面"解耦 —— 没有交易所密钥时也能验证整套链路。
    regime 决定行情形态，测一个策略是不是只在某种市场里赚钱：
      cycle   趋势与震荡交替（默认，最接近真实）
      trend   单边上涨
      down    单边下跌
      chop    纯震荡
      spike   震荡 + 偶发插针（专门打止损）
    """
    rnd = random.Random(seed if seed is not None else f"{symbol}:{timeframe}:{regime}")
    step = timeframe_seconds(timeframe)
    now = int(time.time()) // step * step
    cx = 0.0
    rows: list[list[float]] = []
    for i in range(count):
        if regime == "trend":
            drift = 0.0012
        elif regime == "down":
            drift = -0.0012
        elif regime == "chop":
            drift = 0.0016 * math.sin(i / 9.0)
        elif regime == "spike":
            drift = 0.0008 * math.sin(i / 13.0)
        else:                                   # cycle
            drift = 0.0020 * math.sin(i / 55.0) + 0.0007 * math.sin(i / 17.0)

        shock = rnd.gauss(0.0, vol)
        if regime == "spike" and rnd.random() < 0.012:
            shock += rnd.choice([-1, 1]) * vol * rnd.uniform(6.0, 12.0)
        cx += drift + shock
        close = base * math.exp(max(-1.5, min(1.5, cx)))
        open_ = close * math.exp(rnd.gauss(0.0, vol * 0.35))
        wick = close * vol * rnd.uniform(0.35, 1.1)
        high = max(open_, close) + wick * rnd.uniform(0.15, 1.0)
        low = max(1e-8, min(open_, close) - wick * rnd.uniform(0.15, 1.0))
        ts = (now - (count - 1 - i) * step) * 1000
        rows.append([float(ts), open_, high, low, close])
    return rows


def load_bars_file(path: str | Path) -> list[list[float]]:
    """从本地文件读历史 K 线。支持 .csv（ts,o,h,l,c 或带表头）与 .json（二维数组）。

    放在 backtest_data/ 目录下，用于"用真实历史跑"，不依赖交易所只给 1000 根的限流。
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"文件不存在：{p}")
    if p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("bars") or data.get("data") or data.get("candles") or []
        return normalize_bars(data)
    if p.suffix.lower() in (".csv", ".txt"):
        out: list[list[float]] = []
        with p.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.reader(fh):
                if not row:
                    continue
                try:
                    float(row[0])
                except (TypeError, ValueError):
                    continue          # 表头
                out.append(row)
        return normalize_bars(out)
    raise ValueError(f"只认 .csv / .json：{p.name}")


# --------------------------------------------------------------------------- #
# 单槽位回测
# --------------------------------------------------------------------------- #
def _adverse(price: float, side: str, bps: float, *, entering: bool) -> float:
    """滑点永远对自己不利：买价抬、卖价压。"""
    k = bps / 10000.0
    if side == "long":
        return price * (1 + k) if entering else price * (1 - k)
    return price * (1 - k) if entering else price * (1 + k)


def run_slot(
    *,
    slot_id: str,
    symbol: str,
    cfg: StrategyCfg,
    rows: list[list[float]],
    risk_cfg: RiskCfg,
    initial_equity: float = 100.0,
    risk_pct: float = 0.01,
    leverage: int = 5,
    fee_bps: float = 5.0,
    slippage_bps: float = 1.0,
    cooldown_sec: int = 0,
) -> SlotResult:
    """单个槽位的逐 bar 回测。返回完整资金曲线 + 交易明细 + 统计。"""
    spec = spec_of(cfg.name)
    strategy = build_strategy(cfg)          # 参数非法在这里就抛，绝不带着错参数跑
    tf = cfg.timeframe
    tf_sec = timeframe_seconds(tf)
    stop_pct = float(cfg.stop_pct)

    n = len(rows)
    if n < 3:
        raise ValueError(f"{slot_id}: K 线太少（{n} 根），至少要 3 根")

    # 实盘每 tick 喂给策略的就是 limit 根 K 线，回测必须同口径
    need = max(int(spec.bars) + 2, 60)
    need = min(need, n)
    cooldown_bars = max(0, math.ceil(cooldown_sec / tf_sec)) if cooldown_sec else 0

    result = SlotResult(
        slot_id=slot_id,
        symbol=symbol,
        strategy=spec.name,
        title=spec.title,
        category=spec.category,
        timeframe=tf,
        stop_pct=stop_pct,
        risk_pct=risk_pct,
        initial=initial_equity,
        start_i=need - 1,
        ts=[int(r[0]) for r in rows],
        ohlc=[list(r[:5]) for r in rows],
        equity=[initial_equity] * n,
        returns=[0.0] * n,
        direction=[0] * n,
    )

    realized = 0.0
    pos: dict[str, Any] | None = None
    pending: str | None = None            # 上一根收盘后的信号，等下一根开盘成交
    last_entry_i = -10**9
    last_exit_i = -10**9
    fee = fee_bps / 10000.0
    slip = slippage_bps / 10000.0

    def reject(reason: str) -> None:
        key = reason.split("（")[0].split("：")[0][:40]
        result.rejections[key] = result.rejections.get(key, 0) + 1

    def close(i: int, price: float, reason: str) -> None:
        nonlocal realized, pos
        assert pos is not None
        side = pos["side"]
        exit_px = _adverse(price, side, slippage_bps, entering=False)
        sign = 1.0 if side == "long" else -1.0
        gross = (exit_px - pos["entry"]) * pos["qty"] * sign
        exit_fee = exit_px * pos["qty"] * fee
        pnl = gross - exit_fee
        realized += pnl
        result.trades.append(
            Trade(
                slot=slot_id,
                side=side,
                entry_i=pos["i"],
                exit_i=i,
                entry=pos["entry"],
                exit=exit_px,
                qty=pos["qty"],
                notional=pos["notional"],
                margin=pos["margin"],
                pnl=pnl,
                pnl_pct=pnl / pos["margin"] if pos["margin"] else 0.0,
                r_multiple=pnl / pos["risk_amount"] if pos["risk_amount"] else 0.0,
                reason=reason,
                bars=i - pos["i"],
            )
        )
        result.bars_held += i - pos["i"]
        pos = None
        last_exit_i = i

    for i in range(n):
        o, h, l, c = rows[i][1], rows[i][2], rows[i][3], rows[i][4]

        # ---- 1. 上一根的挂单在本根开盘成交 ---------------------------------
        if pending is not None and pos is None and i > 0:
            side = pending
            entry = _adverse(o, side, slippage_bps, entering=True)
            stop = entry * (1 - stop_pct) if side == "long" else entry * (1 + stop_pct)
            try:
                plan = plan_entry(
                    symbol=symbol,
                    position_side=side,
                    entry=entry,
                    stop=stop,
                    equity=initial_equity,      # 固定分数：不随曲线复利，保证组合可加
                    leverage=leverage,
                    cfg=risk_cfg,
                    risk_pct=risk_pct,
                )
            except RiskRejected as exc:
                reject(str(exc))
            else:
                entry_fee = entry * plan.qty * fee
                realized -= entry_fee
                pos = {
                    "side": side,
                    "entry": entry,
                    "qty": plan.qty,
                    "stop": stop,
                    "notional": plan.notional,
                    "margin": plan.margin,
                    "risk_amount": plan.risk_amount,
                    "i": i,
                }
                last_entry_i = i
            pending = None

        # ---- 2. 持仓止损判定：用本根 high/low，跳空按开盘价 -------------------
        if pos is not None:
            side = pos["side"]
            stop = pos["stop"]
            if side == "long" and l <= stop:
                close(i, o if o <= stop else stop, "stop")
            elif side == "short" and h >= stop:
                close(i, o if o >= stop else stop, "stop")

        # ---- 3. 收盘后取信号（只有截至本根的窗口） --------------------------
        if i >= need - 1 and pos is None and pending is None:
            if i - last_exit_i >= cooldown_bars and i - last_entry_i >= 1:
                view = rows[i + 1 - need: i + 1]
                broker = _WindowBroker(view, symbol)
                try:
                    sigs = strategy.signals(broker, symbol) or []
                except Exception:               # 策略内部异常不能中断整段回测
                    result.errors += 1
                    sigs = []
                if sigs:
                    result.signals += 1
                    side = sigs[0].position_side
                    if side in ("long", "short"):
                        pending = side

        # ---- 4. 按收盘价盯市 ------------------------------------------------
        if pos is not None:
            sign = 1.0 if pos["side"] == "long" else -1.0
            unreal = (c - pos["entry"]) * pos["qty"] * sign
        else:
            unreal = 0.0
        eq = initial_equity + realized + unreal
        result.equity[i] = eq
        result.returns[i] = (eq / result.equity[i - 1] - 1.0) if i else 0.0
        result.direction[i] = (1 if pos["side"] == "long" else -1) if pos else 0

    # ---- 收尾：样本结束仍有持仓 → 按最后收盘平掉（reason=end）-------------
    if pos is not None:
        close(n - 1, rows[n - 1][4], "end")
        result.equity[n - 1] = initial_equity + realized
        if n >= 2:
            result.returns[n - 1] = result.equity[n - 1] / result.equity[n - 2] - 1.0

    # ---- 指标线（K 线面板叠加）：按策略分支算，复刻 strategies.py 逻辑 ----
    try:
        from .strategies import sma_seq, atr_seq, stdev_seq
        _p = cfg.params or {}
        _s = Series([r[1] for r in rows], [r[2] for r in rows],
                    [r[3] for r in rows], [r[4] for r in rows])
        _ts = [int(r[0] // 1000) for r in rows]

        def _pack(name, mid, upper, lower):
            # 序列长度对齐 rows，None 转 null
            result.indicators[name] = {
                "mid":   [{"time": t, "value": m} for t, m in zip(_ts, mid) if m is not None],
                "upper": [{"time": t, "value": u} for t, u in zip(_ts, upper) if u is not None],
                "lower": [{"time": t, "value": l} for t, l in zip(_ts, lower) if l is not None],
            }

        _sn = spec.name
        if _sn in ("atr_revert",):
            _n = int(_p.get("period", 20) or 20)
            _k = float(_p.get("multiplier", 2.5) or 2.5)
            _mid = sma_seq(_s.c, _n)
            _a = atr_seq(_s, _n)
            _up = [None if (m is None or a is None) else m + _k * a for m, a in zip(_mid, _a)]
            _lo = [None if (m is None or a is None) else m - _k * a for m, a in zip(_mid, _a)]
            _pack("atr_revert", _mid, _up, _lo)
        elif _sn in ("boll_revert",):
            _n = int(_p.get("period", 20) or 20)
            _k = float(_p.get("multiplier", 2.0) or 2.0)
            _mid = sma_seq(_s.c, _n)
            _sd = stdev_seq(_s.c, _n)
            _up = [None if (m is None or d is None) else m + _k * d for m, d in zip(_mid, _sd)]
            _lo = [None if (m is None or d is None) else m - _k * d for m, d in zip(_mid, _sd)]
            _pack("boll_revert", _mid, _up, _lo)
        elif _sn in ("donchian_break",):
            _n = int(_p.get("period", 20) or 20)
            _up, _lo, _mid = [None] * len(rows), [None] * len(rows), [None] * len(rows)
            for _i in range(_n + 1, len(rows)):
                _up[_i] = max(_s.h[_i - _n:_i])
                _lo[_i] = min(_s.l[_i - _n:_i])
                _mid[_i] = (_up[_i] + _lo[_i]) / 2.0
            _pack("donchian_break", _mid, _up, _lo)
    except Exception:  # noqa: BLE001 — 指标算不出不该影响回测主流程
        pass

    result.stats = _stats(result, tf_sec)
    return result


def _stats(r: SlotResult, tf_sec: int) -> dict[str, Any]:
    """统计口径全部写在 key 里，避免"夏普是多少"这种无法对齐的对话。"""
    n = len(r.equity)
    start = min(max(r.start_i, 1), n - 1)
    curve = r.equity[start:]
    rets = r.returns[start:]

    ret_pct = (r.final_equity / r.initial - 1.0) if r.initial else 0.0

    peak = curve[0] if curve else r.initial
    mdd = 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1.0 - v / peak)

    mu = sum(rets) / len(rets) if rets else 0.0
    var = sum((x - mu) ** 2 for x in rets) / len(rets) if rets else 0.0
    sd = math.sqrt(var)
    down = [x for x in rets if x < 0]
    dsd = math.sqrt(sum(x * x for x in down) / len(down)) if down else 0.0
    ann = math.sqrt(YEAR_SEC / tf_sec)

    wins = [t for t in r.trades if t.pnl > 0]
    losses = [t for t in r.trades if t.pnl <= 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    total_pnl = sum(t.pnl for t in r.trades)

    active = sum(1 for d in r.direction[start:] if d != 0)
    window = max(1, n - start)

    return {
        "return_pct": round(ret_pct, 6),
        "pnl_usdt": round(r.final_equity - r.initial, 4),
        "max_drawdown_pct": round(mdd, 6),
        # 年化夏普：用逐 bar 收益 × sqrt(每年 bar 数)，样本内数字，不要当成预期
        "sharpe": round((mu / sd * ann) if sd > 0 else 0.0, 3),
        "sortino": round((mu / dsd * ann) if dsd > 0 else 0.0, 3),
        "vol_annual_pct": round(sd * ann, 6),
        "trades": len(r.trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(r.trades), 4) if r.trades else 0.0,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0),
        "expectancy_usdt": round(total_pnl / len(r.trades), 4) if r.trades else 0.0,
        "expectancy_r": round(
            sum(t.r_multiple for t in r.trades) / len(r.trades), 4
        ) if r.trades else 0.0,
        "best_trade_r": round(max((t.r_multiple for t in r.trades), default=0.0), 3),
        "worst_trade_r": round(min((t.r_multiple for t in r.trades), default=0.0), 3),
        "avg_bars_held": round(r.bars_held / len(r.trades), 1) if r.trades else 0.0,
        "exposure_pct": round(active / window, 4),
        "stop_exits": sum(1 for t in r.trades if t.reason == "stop"),
        "end_exits": sum(1 for t in r.trades if t.reason == "end"),
        "rejected": sum(r.rejections.values()),
        "signal_errors": r.errors,
    }


# --------------------------------------------------------------------------- #
# 相关性
# --------------------------------------------------------------------------- #
def _trim_common(results: list[SlotResult]) -> int:
    """所有槽位共同的起点：早于任何一个槽位预热完成的收益都是 0，会虚假抬高相关性。"""
    return max((r.start_i for r in results), default=0)


# --------------------------------------------------------------------------- #
# 时间轴对齐
#
# 多槽位跑不同周期时（15m 与 5m 各 1200 根覆盖的时间跨度差 3 倍），按 bar 序号
# 相关是错的 —— 等于把「周一 9:00」和「周一 9:15」当成同一时刻。
# 所以一律重采样到最粗的那一档周期上对齐，用时间戳做键。
# --------------------------------------------------------------------------- #
def _bucket_ms(ts: int, bucket_sec: int) -> int:
    return int(ts) // (bucket_sec * 1000)


def _rets_by_bucket(r: SlotResult, bucket_sec: int) -> dict[int, float]:
    """把一个槽位的逐 bar 收益按时间桶复利合并（桶内 (1+r) 连乘）。"""
    out: dict[int, float] = {}
    for i in range(1, len(r.ts)):
        b = _bucket_ms(r.ts[i], bucket_sec)
        out[b] = out.get(b, 1.0) * (1.0 + r.returns[i])
    return {b: v - 1.0 for b, v in out.items()}


def _equity_by_bucket(r: SlotResult, bucket_sec: int) -> dict[int, float]:
    """每个时间桶末尾的权益（桶内最后一根的盯市值）。"""
    out: dict[int, float] = {}
    for i, ts in enumerate(r.ts):
        if i < len(r.equity):
            out[_bucket_ms(ts, bucket_sec)] = r.equity[i]
    return out


def _dirs_by_bucket(r: SlotResult, bucket_sec: int) -> dict[int, float]:
    """方向净暴露：桶内 +1/-1/0 的均值，比取最后一根更能代表整段时间的立场。"""
    acc: dict[int, list[int]] = {}
    for i, ts in enumerate(r.ts):
        if i < len(r.direction):
            acc.setdefault(_bucket_ms(ts, bucket_sec), []).append(r.direction[i])
    return {b: sum(v) / len(v) for b, v in acc.items() if v}


def _common_buckets(*maps: dict[int, Any]) -> list[int]:
    if not maps:
        return []
    keys = set(maps[0])
    for m in maps[1:]:
        keys &= set(m)
    return sorted(keys)


def pearson(a: list[float], b: list[float]) -> float:
    """皮尔逊相关系数。长度不同则按尾部对齐；零方差返回 0（而不是 NaN）。"""
    n = min(len(a), len(b))
    if n < 3:
        return 0.0
    x = a[-n:]
    y = b[-n:]
    mx = sum(x) / n
    my = sum(y) / n
    sxy = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y))
    sxx = sum((xi - mx) ** 2 for xi in x)
    syy = sum((yi - my) ** 2 for yi in y)
    if sxx <= 0 or syy <= 0:
        return 0.0
    return sxy / math.sqrt(sxx * syy)


def _bucket_sec(results: list[SlotResult]) -> int:
    """对齐用的时间桶 = 所有槽位里最粗的那一档周期。"""
    return max((timeframe_seconds(r.timeframe) for r in results), default=300)


def _aligned_returns(results: list[SlotResult], corr: dict) -> list[list[float]]:
    """把各槽位收益对齐成等长序列，供风险预算分配用。

    口径必须与 correlation() 完全一致，否则「相关性说 A/B 是一伙的，
    预算却按另一套数据算」，两条结论会互相矛盾。
    """
    bucket = int(corr.get("bucket_sec") or _bucket_sec(results))
    if corr.get("aligned") == "time":
        maps = {r.slot_id: _rets_by_bucket(r, bucket) for r in results}
        common = _common_buckets(*maps.values())
        return [[maps[r.slot_id][b] for b in common] for r in results]

    start = _trim_common(results)
    n = min(max(len(r.returns) - start, 0) for r in results)
    return [r.returns[start:start + n] for r in results]


def _norm_vol(series: list[float], base: float) -> float:
    """每 1% 风险预算对应的逐桶收益波动。

    除以 base 是必须的：不除的话，risk_pct 高的槽位 vol 天然更大，会被
    风险平价降权，降权后 vol 又变小 —— 迭代到最后收敛到一个跟策略质量
    无关的点上。
    """
    if base <= 0 or len(series) < 2:
        return 0.0
    xs = [v / base for v in series]
    m = sum(xs) / len(xs)
    var = sum((v - m) ** 2 for v in xs) / (len(xs) - 1)
    return math.sqrt(var) if var > 0 else 0.0


def correlation(results: list[SlotResult], *, threshold: float = DEFAULT_THRESHOLD) -> dict:
    """两条相关性，各有各的用途，不能混：

    return_corr  资金曲线逐 bar 收益的相关 —— 回答"它们会不会同时亏"。
                 这是组合层面的风险集中度指标，直接决定分散有没有用。
    position_corr 只在两边至少一边持仓的 bar 上算方向相关性 —— 回答"它们是不是在赌同一件事"。
                 两个策略可以资金曲线相关性不高，但方向判断高度一致（只是止损位不同），
                 这种组合一旦遇到单边行情会同时被扫。

    对齐方式：按时间戳重采样到最粗周期（不是按 bar 序号），否则跨周期对比毫无意义。
    """
    ids = [r.slot_id for r in results]
    bucket = _bucket_sec(results)

    ret_maps = {r.slot_id: _rets_by_bucket(r, bucket) for r in results}
    dir_maps = {r.slot_id: _dirs_by_bucket(r, bucket) for r in results}
    common = _common_buckets(*ret_maps.values())

    aligned = "time"
    if len(common) < 20:
        # 时间戳对不上（或数据本身是拼的）→ 退回按序号对齐，并在结果里标明
        aligned = "index"
        start = _trim_common(results)
        ret_series = {r.slot_id: r.returns[start:] for r in results}
        dir_series = {r.slot_id: [float(x) for x in r.direction[start:]] for r in results}
    else:
        ret_series = {sid: [m[b] for b in common] for sid, m in ret_maps.items()}
        dir_series = {sid: [m.get(b, 0.0) for b in common] for sid, m in dir_maps.items()}

    mat_ret: list[list[float]] = []
    mat_pos: list[list[float]] = []
    for i, a in enumerate(results):
        row_r, row_p = [], []
        for j, b in enumerate(results):
            if i == j:
                row_r.append(1.0)
                row_p.append(1.0)
                continue
            row_r.append(round(pearson(ret_series[a.slot_id], ret_series[b.slot_id]), 4))
            # 方向相关性只看"至少一边在场"的样本
            pair = [(x, y) for x, y in zip(dir_series[a.slot_id], dir_series[b.slot_id])
                    if x != 0 or y != 0]
            if len(pair) >= 3:
                row_p.append(round(pearson([x for x, _ in pair], [y for _, y in pair]), 4))
            else:
                row_p.append(0.0)
        mat_ret.append(row_r)
        mat_pos.append(row_p)

    pairs: list[dict] = []
    for i in range(len(results)):
        for j in range(i + 1, len(results)):
            rc = mat_ret[i][j]
            pc = mat_pos[i][j]
            flags = []
            if abs(rc) >= threshold:
                flags.append("同涨同跌：分散无效")
            if abs(pc) >= 0.8:
                flags.append("方向高度一致：在赌同一件事")
            pairs.append(
                {
                    "a": ids[i],
                    "b": ids[j],
                    "return_corr": rc,
                    "position_corr": pc,
                    "level": "high" if abs(rc) >= threshold else ("mid" if abs(rc) >= threshold * 0.6 else "low"),
                    "flags": flags,
                }
            )
    pairs.sort(key=lambda p: -abs(p["return_corr"]))

    # 组合层面的分散效果：有效独立槽位数 = N² / Σ|ρ|（相关性越高，越接近 1）
    k = len(results)
    if k > 1:
        total = sum(abs(mat_ret[i][j]) for i in range(k) for j in range(k))
        effective = (k * k / total) if total > 0 else float(k)
    else:
        effective = 1.0

    return {
        "labels": ids,
        "return_matrix": mat_ret,
        "position_matrix": mat_pos,
        "pairs": pairs,
        "threshold": threshold,
        "effective_slots": round(effective, 2),
        "max_abs_corr": round(max((abs(p["return_corr"]) for p in pairs), default=0.0), 4),
        # 对齐方式必须暴露出来：index 说明时间戳对不上，跨周期的数字不可信
        "aligned": aligned,
        "bucket_sec": bucket,
        "aligned_points": len(common) if aligned == "time" else len(ret_series[ids[0]]) if ids else 0,
    }


def combine(results: list[SlotResult], *, initial: float) -> dict:
    """把各槽位当成"同一账户里的独立资金流"直接相加，得到组合曲线。

    两个前提：
      1. 每笔仓位都按初始权益的固定比例下（run_slot 里就是这么做的），所以美元盈亏可加；
      2. 各槽位必须落在同一个真实时钟上 —— 这里按时间桶取各自权益再相加，
         跨周期并行（15m + 5m）也不会出现"把不同时刻的权益硬加在一起"。
    """
    if not results:
        return {"equity": [], "stats": {}, "returns": []}

    bucket = _bucket_sec(results)
    eq_maps = {r.slot_id: _equity_by_bucket(r, bucket) for r in results}
    common = _common_buckets(*eq_maps.values())

    if len(common) < 20:                     # 时间戳对不上，退回按序号（并标明）
        n = min(len(r.equity) for r in results)
        curve = [initial + sum(r.equity[i] - r.initial for r in results) for i in range(n)]
        aligned = "index"
    else:
        curve = [
            initial + sum(eq_maps[r.slot_id][b] - r.initial for r in results) for b in common
        ]
        aligned = "time"

    n = len(curve)
    rets = [0.0] * n
    for i in range(1, n):
        prev = curve[i - 1]
        rets[i] = (curve[i] / prev - 1.0) if prev else 0.0

    peak = curve[0]
    mdd = 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1.0 - v / peak)

    skip = min(20, n - 1)
    sub = rets[skip:]
    mu = sum(sub) / len(sub) if sub else 0.0
    var = sum((x - mu) ** 2 for x in sub) / len(sub) if sub else 0.0
    sd = math.sqrt(var)
    ann = math.sqrt(YEAR_SEC / bucket)

    total_pnl = sum(r.final_equity - r.initial for r in results)
    return {
        "initial": round(initial, 4),
        "final_equity": round(curve[-1], 4),
        "return_pct": round(total_pnl / initial, 6) if initial else 0.0,
        "pnl_usdt": round(total_pnl, 4),
        "max_drawdown_pct": round(mdd, 6),
        "sharpe": round((mu / sd * ann) if sd > 0 else 0.0, 3),
        "trades": sum(len(r.trades) for r in results),
        "risk_used_pct": round(sum(r.risk_pct for r in results), 6),
        "aligned": aligned,
        "points": n,
        "equity": curve,
        "returns": rets,
    }


# --------------------------------------------------------------------------- #
# 编排：一次跑完所有槽位
# --------------------------------------------------------------------------- #
def run(
    *,
    slots: list[SlotCfg],
    bars: dict[tuple[str, str], list[list[float]]],
    risk_cfg: RiskCfg,
    initial_equity: float = 100.0,
    leverage: int = 5,
    fee_bps: float = 5.0,
    slippage_bps: float = 1.0,
    cooldown_sec: int = 0,
    default_risk_pct: float = 0.01,
    default_timeframe: str = "15m",
    threshold: float = DEFAULT_THRESHOLD,
    with_series: bool = False,
    slot_cap: float | None = None,
    risk_floor: float = DEFAULT_FLOOR,
    max_total_risk: float = 0.04,
    total_risk: float | None = None,
    edge_tilt: float = 0.0,
    group_rho: float = 0.7,
) -> dict:
    """slots 里的每个槽位在各自标的/周期上独立回测，然后算相关性与组合。"""
    if not slots:
        raise ValueError("没有可回测的槽位")
    if initial_equity <= 0:
        raise ValueError("initial_equity 必须大于 0")

    results: list[SlotResult] = []
    warnings: list[str] = []
    used: dict[str, str] = {}

    for slot in slots:
        cfg = slot.strategy
        tf = str(cfg.timeframe or default_timeframe)
        if tf != cfg.timeframe:
            # 复制一份，避免把 "" 写给 run_slot 内部（timeframe_seconds("") 会静默退回 300s）
            cfg = StrategyCfg(name=cfg.name, timeframe=tf, stop_pct=cfg.stop_pct, params=dict(cfg.params or {}))
        key = (sym_key(slot.symbol), tf)
        rows = bars.get(key)
        if not rows:
            warnings.append(f"{slot.id}: 没有 {slot.symbol} {tf} 的行情，已跳过")
            continue
        dup = used.get(key)
        if dup:
            # 同标的同周期两个槽位不禁止（回测里正好可以对比两套参数），但要提示
            warnings.append(f"{slot.id} 与 {dup} 跑同一个标的同一周期，实盘中会互相平仓，只用于对比")
        used.setdefault(key, slot.id)
        risk_pct = float(slot.risk_pct) if slot.risk_pct and slot.risk_pct > 0 else default_risk_pct
        try:
            results.append(
                run_slot(
                    slot_id=slot.id,
                    symbol=slot.symbol,
                    cfg=cfg,
                    rows=rows,
                    risk_cfg=risk_cfg,
                    initial_equity=initial_equity,
                    risk_pct=risk_pct,
                    leverage=leverage,
                    fee_bps=fee_bps,
                    slippage_bps=slippage_bps,
                    cooldown_sec=cooldown_sec,
                )
            )
        except ValueError as exc:
            warnings.append(f"{slot.id}: {exc}")

    if not results:
        raise ValueError("所有槽位都回测失败：" + "；".join(warnings))

    corr = correlation(results, threshold=threshold)
    port = combine(results, initial=initial_equity)

    # ---- 组合层风险预算：按相关矩阵反推每个槽位该给多少 risk_pct -------
    allocation = None
    try:
        series = _aligned_returns(results, corr)
        vols = [_norm_vol(ser, r.risk_pct or default_risk_pct) for r, ser in zip(results, series)]
        allocation = allocate_risk(
            labels=[r.slot_id for r in results],
            corr=corr["return_matrix"],
            vol=vols,
            current_risk=[r.risk_pct for r in results],
            total_risk=total_risk,
            cap=slot_cap if slot_cap and slot_cap > 0 else min(risk_cfg.max_risk_per_trade, max_total_risk),
            floor=risk_floor,
            max_total_risk=max_total_risk,
            threshold=threshold,
            edge=[float(r.stats.get("sharpe") or 0.0) for r in results],
            edge_tilt=edge_tilt,
            group_rho=group_rho,
        )
    except Exception as exc:                      # noqa: BLE001
        # 预算分配失败不影响回测结果本身，但要明说，不能静默返回空
        allocation = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 样本长度 / 周期不一致时的诚实提示
    lens = {r.slot_id: len(r.equity) for r in results}
    if len(set(lens.values())) > 1 and corr["aligned"] == "index":
        warnings.append(f"各槽位 K 线长度不一致 {lens}，时间戳也对不上，相关性按尾部硬对齐，仅供参考")
    tfs = {r.slot_id: r.timeframe for r in results}
    if len(set(tfs.values())) > 1:
        warnings.append(
            f"各槽位周期不同 {tfs}，相关性与组合曲线已按 {corr['bucket_sec'] // 60} 分钟桶重采样对齐"
        )
    if any(abs(r.stop_pct - 0.0) < 1e-9 for r in results):
        warnings.append("有槽位止损为 0，已被风控拒绝全部信号")

    # 样本长度与交易数：统计量在这两种情况下没有意义，必须说清楚而不是给个漂亮数字
    for r in results:
        days = len(r.equity) * timeframe_seconds(r.timeframe) / 86400.0
        if days < 30:
            warnings.append(
                f"{r.slot_id}: 样本仅 {days:.1f} 天，年化夏普把噪音放大了 "
                f"{math.sqrt(365 / max(days, 0.1)):.0f} 倍，只能横向对比，不能当预期收益"
            )
        if len(r.trades) < 10:
            warnings.append(f"{r.slot_id}: 只有 {len(r.trades)} 笔交易，胜率/盈亏比/夏普都不具统计意义")

    for r in results:
        if r.stats.get("avg_bars_held", 0) * timeframe_seconds(r.timeframe) > 8 * 3600:
            warnings.append(f"{r.slot_id}: 平均持仓超过 8 小时，回测未计资金费率，实盘收益会被侵蚀")
    if corr["max_abs_corr"] >= threshold:
        worst = corr["pairs"][0]
        warnings.append(
            f"{worst['a']} 与 {worst['b']} 收益相关性 {worst['return_corr']:+.2f}，"
            f"这两条腿在赌同一件事，并行不产生分散"
        )
    if port["risk_used_pct"] > 0.06:
        warnings.append(
            f"各槽位 risk_pct 合计 {port['risk_used_pct']:.1%}，"
            f"同时触发止损会一次性亏掉这么多权益"
        )
    if allocation and allocation.get("ok"):
        big = [p for p in allocation["plan"] if abs(float(p.get("scale") or 1.0) - 1.0) >= 0.35]
        if big:
            moves = "、".join(f"{p['slot']} {p['current']:.2%}→{p['suggested']:.2%}" for p in big)
            warnings.append(f"组合层建议调整 {moves}（总预算不变，只改内部比例）")

    return {
        "ok": True,
        "generated_at": int(time.time()),
        "window": {
            "bars": max(lens.values()) if lens else 0,
            "initial_equity": initial_equity,
            "fee_bps": fee_bps,
            "slippage_bps": slippage_bps,
            "leverage": leverage,
            "sizing": "fixed_initial",     # 固定分数，不复利；这样组合曲线可直接相加
            "funding": "not_included",
            "aligned": corr["aligned"],
            "bucket_sec": corr["bucket_sec"],
        },
        "slots": [r.to_dict(with_series=with_series) for r in results],
        "correlation": corr,
        "allocation": allocation,
        "portfolio": {k: v for k, v in port.items() if k not in ("equity", "returns")},
        "portfolio_curve": _downsample(port["equity"], 300),
        "warnings": warnings,
    }


# --------------------------------------------------------------------------- #
# 请求编排：把「前端/QQ 发来的一段 JSON」翻译成一次回测
# --------------------------------------------------------------------------- #
# 绝对路径，锚在项目根（tradeagent/ 的上一级）。
# 原来写 "backtest_data" 是相对**当前工作目录**：`python -m tradeagent.run` 从
# 项目根跑没问题，但从别的目录跑、或者被 systemd/计划任务拉起，就会另建一个
# 空目录，表现为「明明拉了数据，回测说文件不存在」。
DATA_DIR = Path(
    os.environ.get("TRADE_BACKTEST_DIR")
    or (Path(__file__).resolve().parents[1] / "backtest_data")
)
HARD_MAX_SLOTS = 8
REGIMES = ("cycle", "trend", "down", "chop", "spike")


def _guess_data_file(symbol: str, timeframe: str,
                     directory: str | Path) -> str:
    """猜该用哪个本地数据文件，返回文件名（找不到就返回最可能的名字）。

    symbol 传**原始交易对**（"BTC/USDT:USDT"），不是 sym_key 的结果。
    sym_key 给的是基础币种 "BTC"，而 tools/fetch_history.py 产出的是
    "BTCUSDT_5m.csv" —— 用 "BTC" 去拼永远拼不出来。

    依次尝试：
      BTC/USDT:USDT → BTCUSDT_5m.csv（去掉分隔符）
                    → BTC_USDT_5m.csv（换下划线）
                    → BTC_5m.csv（只用基础币种）
      以及各自的小写版本与大小写不敏感匹配。
    """
    d = Path(directory)
    base = sym_key(symbol)                       # "BTC"
    raw = str(symbol or "").upper()
    # "BTC/USDT:USDT" → "BTCUSDT"；已经是 "BTCUSDT" 的不变
    joined = raw.split(":")[0].replace("/", "").replace("-", "").replace("_", "")
    us_core = re.split(r"[:/]", raw)[0]

    candidates: list[str] = []
    for stem in (joined, f"{us_core}_{sym_key(symbol)}", us_core, base):
        if not stem:
            continue
        for s_ in (stem, stem.upper(), stem.lower()):
            name = f"{s_}_{timeframe}.csv"
            if name not in candidates:
                candidates.append(name)

    for name in candidates:
        if (d / name).is_file():
            return name
    # 大小写不敏感兜底（用户可能改名成 btcusdt_5m.CSV）
    if d.is_dir():
        wanted = {c.lower() for c in candidates}
        for p in sorted(d.iterdir()):
            if p.name.lower() in wanted:
                return p.name
    return candidates[0] if candidates else f"{joined or base}_{timeframe}.csv"


def list_data_files(directory: str | Path | None = None) -> list[dict]:
    """列出本地历史数据目录里可用的文件，供前端下拉选择。"""
    d = Path(directory or DATA_DIR)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.suffix.lower() in (".csv", ".json"):
            out.append({"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1)})
    return out


def _override_cfg(base: StrategyCfg, patch: dict) -> StrategyCfg:
    """把一个槽位的策略配置按 patch 覆盖，参数走 build_strategy 的同一套校验。

    先建实例再丢弃 —— 校验不通过就在开跑前抛错，绝不让非法参数进循环。
    """
    name = str(patch.get("name") or base.name)
    spec = spec_of(name)
    params = dict(base.params or {}) if name == base.name else {}
    params.update({k: v for k, v in (patch.get("params") or {}).items() if v not in (None, "")})
    # 也允许把参数平铺在 patch 顶层（QQ 直接发 k=v 时更方便）
    for k, v in patch.items():
        if k not in ("name", "params", "timeframe", "stop_pct", "risk_pct", "symbol", "id", "slot") and v not in (None, ""):
            params[k] = v
    # 换了策略却没给止损 → 跟随该策略的建议值，和实盘切换时的行为一致
    stop = patch.get("stop_pct")
    if stop in (None, ""):
        stop = spec.stop_hint if name != base.name else base.stop_pct
    cfg = StrategyCfg(
        name=name,
        timeframe=str(patch.get("timeframe") or base.timeframe or ""),
        stop_pct=float(stop),
        params=params,
    )
    build_strategy(cfg)          # 语义校验（区间/跨参数关系），失败直接抛 ValueError
    return cfg


def run_request(
    *,
    slots: list[SlotCfg],
    risk_cfg: RiskCfg,
    body: dict,
    broker: Any = None,
    default_timeframe: str = "15m",
    data_dir: str | Path | None = None,
    max_total_risk: float = 0.04,
) -> dict:
    """一次完整的回测请求。body 全部字段都有默认值，前端可以只发 {}。"""
    body = body or {}

    # ---- 1. 选槽位 ------------------------------------------------------
    wanted = body.get("slots")
    if isinstance(wanted, str):
        wanted = [wanted]
    pool = list(slots)
    if wanted:
        ids = {str(x) for x in wanted}
        chosen = [s for s in pool if s.id in ids]
        missing = ids - {s.id for s in chosen}
        if missing:
            raise ValueError(f"没有这些槽位：{', '.join(sorted(missing))}")
    else:
        chosen = [s for s in pool if s.enabled] or pool
    if not chosen:
        raise ValueError("没有可回测的启用槽位")

    # ---- 2. 覆盖 + 对照槽位 ---------------------------------------------
    overrides = body.get("overrides") or {}
    merged: list[SlotCfg] = []
    for s in chosen:
        patch = overrides.get(s.id) if isinstance(overrides, dict) else None
        if not patch:
            merged.append(s)
            continue
        merged.append(
            SlotCfg(
                id=s.id,
                symbol=str(patch.get("symbol") or s.symbol),
                enabled=True,
                risk_pct=float(patch.get("risk_pct") or s.risk_pct),
                strategy=_override_cfg(s.strategy, patch),
            )
        )

    for i, item in enumerate(body.get("compare") or []):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or item.get("slot") or f"whatif{i + 1}")
        base = StrategyCfg()
        merged.append(
            SlotCfg(
                id=sid,
                symbol=str(item.get("symbol") or (chosen[0].symbol if chosen else "BTCUSDT")),
                enabled=True,
                risk_pct=float(item.get("risk_pct") or 0.0),
                strategy=_override_cfg(base, item),
            )
        )

    if len(merged) > HARD_MAX_SLOTS:
        raise ValueError(f"一次最多对比 {HARD_MAX_SLOTS} 个槽位（收到 {len(merged)} 个）")

    # ---- 3. 参数 --------------------------------------------------------
    try:
        initial = float(body.get("initial_equity") or 100.0)
        bars_n = int(body.get("bars") or 1200)
        fee_bps = float(body.get("fee_bps", 5.0))
        slip_bps = float(body.get("slippage_bps", 1.0))
        leverage = int(body.get("leverage") or 5)
        threshold = float(body.get("threshold") or DEFAULT_THRESHOLD)
    except (TypeError, ValueError):
        raise ValueError("initial_equity / bars / fee_bps / slippage_bps / leverage 必须是数字") from None
    if initial <= 0:
        raise ValueError("initial_equity 必须大于 0")
    if not 100 <= bars_n <= MAX_BARS:
        raise ValueError(f"bars 必须在 100 ~ {MAX_BARS} 之间")
    if leverage < 1 or leverage > risk_cfg.max_leverage:
        raise ValueError(f"leverage 必须在 1 ~ {risk_cfg.max_leverage} 之间")
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("threshold 必须在 0 ~ 1 之间")

    source = str(body.get("source") or ("broker" if broker is not None else "synthetic"))
    if source not in ("broker", "synthetic", "file"):
        raise ValueError("source 只能是 broker / synthetic / file")
    regime = str(body.get("regime") or "cycle")
    if regime not in REGIMES:
        raise ValueError(f"regime 只能是 {' / '.join(REGIMES)}")

    # 从实盘取数时把 bars 收敛到数据源能力内，而不是让请求直接 400。
    # 这里静默收敛但**必须留下 notes**，否则用户以为跑的是 1200 根，
    # 实际只有 1000 根，样本长度和预期不符却看不出来。
    notes: list[str] = []
    if source == "broker" and bars_n > LIVE_MAX_BARS:
        notes.append(
            f"实盘数据源单次最多 {LIVE_MAX_BARS} 根 K 线（交易所上限），"
            f"本次样本按 {LIVE_MAX_BARS} 根执行（请求 {bars_n} 根）"
        )
        bars_n = LIVE_MAX_BARS

    # ---- 4. 取行情（同标的同周期只取一次） -------------------------------
    bars: dict[tuple[str, str], list[list[float]]] = {}
    files_map = body.get("files") or {}
    single_file = str(body.get("file") or "")
    total_file_bars: dict[tuple[str, str], int] = {}   # 文件原始根数，用于 notes 提示

    for s in merged:
        tf = str(s.strategy.timeframe or default_timeframe)
        key = (sym_key(s.symbol), tf)
        if key in bars:
            continue
        try:
            if source == "synthetic":
                rows = synthetic_bars(symbol=key[0], timeframe=tf, count=bars_n, regime=regime)
            elif source == "file":
                name = str(files_map.get(f"{key[0]}:{tf}") or files_map.get(f"{key[0]}") or single_file or "")
                if not name:
                    # 自动匹配必须用**原始交易对**（BTC/USDT:USDT → BTCUSDT），
                    # 不能用 key[0]：sym_key 返回的是基础币种 "BTC"，而
                    # fetch_history.py 产出的文件名是 "BTCUSDT_5m.csv"，
                    # 拿 "BTC" 去拼永远拼不出正确的名字。
                    # 注意：这里刻意不做归一化，把原始 symbol 交给 helper 处理，
                    # 因为交易所可能有 1000PEPE 这类非标准转换。
                    name = _guess_data_file(s.symbol, tf, data_dir or DATA_DIR)
                path = Path(name)
                if not path.is_absolute():
                    path = Path(data_dir or DATA_DIR) / name
                rows = load_bars_file(path)
                # 文件里可能有一整年的数据（5m 三年就是 30 万根），但请求说了
                # bars=N 就必须真的只用最后 N 根 —— 否则：
                #   ① 前端把 bars 从 1000 调到 2000，曲线半点不变，用户会以为坏了；
                #   ② 跨槽位对比时各槽位实际样本长度不同，"同一段时间"的前提被破坏，
                #      夏普/回撤根本无法横向比较；
                #   ③ broker 源是遵守 bars 的，file 源不遵守 → 两条路径不可比。
                # 砍头保尾：留最近的 N 根，与 broker 返回「最新 N 根」语义一致。
                total_file_bars[key] = len(rows)
                if bars_n > 0 and len(rows) > bars_n:
                    rows = rows[-bars_n:]
            else:
                if broker is None:
                    raise ValueError("当前没有可用的交易所连接，请把 source 改成 synthetic")
                rows = normalize_bars(broker.ohlcv(s.symbol, tf, bars_n))
                if not rows:
                    raise ValueError(f"交易所没有返回 {s.symbol} {tf} 的 K 线")
        except ValueError as exc:
            notes.append(f"{s.id}: {exc}")
            continue
        except Exception as exc:                     # BrokerError / 网络错误
            notes.append(f"{s.id}: 取 {s.symbol} {tf} 行情失败（{exc}）")
            continue
        if key in total_file_bars and total_file_bars[key] > len(rows):
            # 说清楚"用了多少 / 文件里有多少"，否则用户看到 bars=2000 却分不清
            # 是截断生效了还是被忽略了。
            notes.append(
                f"{s.id}: {s.symbol} {tf} 文件共 {total_file_bars[key]} 根，"
                f"按 bars={len(rows)} 取最近 {len(rows)} 根（想全用请调大 bars）")
        if len(rows) < 100:
            notes.append(f"{s.id}: {s.symbol} {tf} 只有 {len(rows)} 根 K 线，样本太短，结果仅供参考")
        bars[key] = rows

    if not bars:
        raise ValueError("一根 K 线都没取到：" + ("；".join(notes) or "检查 source / 文件名"))

    wanted_tf = str(body.get("timeframe") or "")

    # 组合层预算参数：全部可选，缺省走保守值
    def _num(key: str, default: float | None = None) -> float | None:
        v = body.get(key)
        if v in (None, ""):
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是数字") from None

    out = run(
        slots=merged,
        bars=bars,
        risk_cfg=risk_cfg,
        initial_equity=initial,
        leverage=leverage,
        fee_bps=fee_bps,
        slippage_bps=slip_bps,
        cooldown_sec=int(risk_cfg.signal_cooldown_sec or 0),
        default_risk_pct=float(body.get("risk_pct") or 0.01),
        default_timeframe=wanted_tf or default_timeframe,
        threshold=threshold,
        slot_cap=_num("slot_cap"),
        risk_floor=_num("risk_floor", DEFAULT_FLOOR),
        max_total_risk=min(_num("max_total_risk", max_total_risk) or max_total_risk, 0.2),
        total_risk=_num("total_risk"),
        edge_tilt=_num("edge_tilt", 0.0),
        group_rho=_num("group_rho", 0.7),
    )
    out["source"] = source
    out["regime"] = regime if source == "synthetic" else ""
    out["warnings"] = notes + list(out.get("warnings") or [])
    return out

