# -*- coding: utf-8 -*-
"""轻量回测执行器：把策略基因解释执行在历史 K 线上。

无 pandas/numpy 依赖。规则要点（与页面说明一致）：
  - 信号只用当前及过去的已收盘 K 线计算，下一根开盘成交（无未来函数）。
  - 多空双向；direction 过滤方向。
  - 出场优先级：跳空穿越 -> 止损 -> 止盈；同一根内止损与止盈都触及时保守按止损。
  - 追踪止损用「上一根为止」的峰值，保证当根判定不受本根极值影响。
  - 手续费与滑点按 bps 计入开平两端。
  - 仓位按单笔风险 = 权益 × risk_pct 计算，止损触发时亏损约等于该风险额。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import gene as G
from . import indicators as I

Bar = dict  # {"t": int, "o": float, "h": float, "l": float, "c": float, "v": float}


@dataclass
class BacktestCfg:
    fee_bps: float = 5.0          # 单边手续费
    slippage_bps: float = 1.0     # 单边滑点
    initial_equity: float = 1000.0


@dataclass
class Trade:
    side: str
    entry_idx: int
    exit_idx: int
    entry_t: int
    exit_t: int
    entry: float
    exit: float
    bars_held: int
    pnl: float
    fees: float
    reason: str
    equity_after: float

    def as_dict(self) -> dict:
        return {
            "side": self.side, "entry_t": self.entry_t, "exit_t": self.exit_t,
            "entry": round(self.entry, 6), "exit": round(self.exit, 6),
            "bars_held": self.bars_held, "pnl": round(self.pnl, 4),
            "fees": round(self.fees, 4), "reason": self.reason,
            "equity_after": round(self.equity_after, 4),
        }


@dataclass
class SegmentResult:
    trades: list[Trade] = field(default_factory=list)
    equity_curve: list[float] = field(default_factory=list)
    return_pct: float = 0.0
    max_dd_pct: float = 0.0


def _signals(gene: dict, bars: list[Bar]) -> list[int]:
    """逐根收盘信号：1 做多，-1 做空，0 无。预热期为 0。"""
    entry = gene["entry"]
    etype = entry["type"]
    p = entry["params"]
    closes = [b["c"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    n = len(bars)
    sig = [0] * n

    if etype == "ema_cross":
        fast = I.ema(closes, int(p["fast"]))
        slow = I.ema(closes, int(p["slow"]))
        for i in range(1, n):
            if None in (fast[i], slow[i], fast[i - 1], slow[i - 1]):
                continue
            if fast[i - 1] <= slow[i - 1] and fast[i] > slow[i]:
                sig[i] = 1
            elif fast[i - 1] >= slow[i - 1] and fast[i] < slow[i]:
                sig[i] = -1
    elif etype == "rsi_reversion":
        r = I.rsi(closes, int(p["period"]))
        lo, hi = float(p["lo"]), float(p["hi"])
        for i in range(1, n):
            if r[i] is None or r[i - 1] is None:
                continue
            if r[i - 1] <= lo < r[i]:
                sig[i] = 1
            elif r[i - 1] >= hi > r[i]:
                sig[i] = -1
    elif etype == "donchian_break":
        lb = int(p["lookback"])
        hh = I.rolling_max(highs, lb)
        ll = I.rolling_min(lows, lb)
        for i in range(n):
            if hh[i] is None or ll[i] is None:
                continue
            if closes[i] > hh[i]:
                sig[i] = 1
            elif closes[i] < ll[i]:
                sig[i] = -1
    elif etype == "macd_cross":
        line, signal = I.macd(closes, int(p["fast"]), int(p["slow"]), int(p["signal"]))
        for i in range(1, n):
            if None in (line[i], signal[i], line[i - 1], signal[i - 1]):
                continue
            if line[i - 1] <= signal[i - 1] and line[i] > signal[i]:
                sig[i] = 1
            elif line[i - 1] >= signal[i - 1] and line[i] < signal[i]:
                sig[i] = -1
    elif etype == "atr_trend":
        ema_v = I.ema(closes, int(p["ema"]))
        atr_v = I.atr(highs, lows, closes, int(p["atr_n"]))
        for i in range(1, n):
            if None in (ema_v[i], ema_v[i - 1], atr_v[i]):
                continue
            if closes[i] > ema_v[i] and ema_v[i] > ema_v[i - 1]:
                sig[i] = 1
            elif closes[i] < ema_v[i] and ema_v[i] < ema_v[i - 1]:
                sig[i] = -1
    else:  # normalize 已保证不会到这里
        raise G.GeneError(f"未知入场类型: {etype}")

    direction = gene.get("direction", "both")
    if direction == "long":
        sig = [s if s == 1 else 0 for s in sig]
    elif direction == "short":
        sig = [s if s == -1 else 0 for s in sig]
    return sig


def _apply_slippage(price: float, side: str, bps: float, *, entering: bool) -> float:
    """买入向上、卖出向下偏移。"""
    rate = bps / 10000.0
    if side == "long":
        return price * (1 + rate) if entering else price * (1 - rate)
    return price * (1 + rate) if entering else price * (1 - rate)


def run_segment(gene: dict, bars: list[Bar],
                cfg: BacktestCfg | None = None) -> SegmentResult:
    """在单段行情上回测一个基因。"""
    cfg = cfg or BacktestCfg()
    result = SegmentResult()
    if len(bars) < 3:
        return result

    sig = _signals(gene, bars)
    exit_cfg = gene["exit"]
    sl_pct = float(exit_cfg["sl_pct"])
    tp_pct = float(exit_cfg["tp_pct"])
    trail_pct = float(exit_cfg["trail_pct"])
    max_hold = int(exit_cfg["max_hold_bars"])
    risk_pct = float(gene["sizing"]["risk_pct"])

    equity = cfg.initial_equity
    pos: dict | None = None   # side/entry/entry_idx/t/pct_sl/pct_tp/peak/qty/fees
    equity_curve: list[float] = [equity]
    n = len(bars)

    def close_position(exit_raw: float, idx: int, reason: str) -> None:
        nonlocal equity, pos
        assert pos is not None
        exit_px = _apply_slippage(exit_raw, pos["side"], cfg.slippage_bps, entering=False)
        if pos["side"] == "long":
            gross = (exit_px - pos["entry"]) * pos["qty"]
        else:
            gross = (pos["entry"] - exit_px) * pos["qty"]
        fee = (pos["entry"] + exit_px) * pos["qty"] * cfg.fee_bps / 10000.0
        equity += gross - fee
        result.trades.append(Trade(
            side=pos["side"], entry_idx=pos["entry_idx"], exit_idx=idx,
            entry_t=pos["t"], exit_t=bars[idx]["t"],
            entry=pos["entry"], exit=exit_px,
            bars_held=idx - pos["entry_idx"], pnl=gross - fee,
            fees=pos["entry"] * pos["qty"] * cfg.fee_bps / 10000.0 + fee,
            reason=reason, equity_after=equity,
        ))
        pos = None

    def open_position(side: str, idx: int) -> None:
        nonlocal pos
        raw = bars[idx]["o"]
        entry_px = _apply_slippage(raw, side, cfg.slippage_bps, entering=True)
        risk_amount = max(equity, 1e-9) * risk_pct
        stop_dist = entry_px * sl_pct
        qty = risk_amount / max(stop_dist, 1e-9)
        # 名义价值不超过权益的 5 倍，防止极小止损导致天量仓位
        notional_cap = max(equity, 1e-9) * 5.0
        if qty * entry_px > notional_cap:
            qty = notional_cap / max(entry_px, 1e-9)
        pos = {
            "side": side, "entry": entry_px, "entry_idx": idx, "t": bars[idx]["t"],
            "sl": entry_px * (1 - sl_pct) if side == "long" else entry_px * (1 + sl_pct),
            "tp": (entry_px * (1 + tp_pct)) if (side == "long" and tp_pct > 0) else
                  ((entry_px * (1 - tp_pct)) if (side == "short" and tp_pct > 0) else None),
            "peak": entry_px, "qty": qty,
        }

    for i in range(n):
        bar = bars[i]

        if pos is not None:
            side = pos["side"]
            hit_sl = (bar["l"] <= pos["sl"]) if side == "long" else (bar["h"] >= pos["sl"])
            hit_tp = (pos["tp"] is not None and
                      ((bar["h"] >= pos["tp"]) if side == "long" else (bar["l"] <= pos["tp"])))
            # 跳空：开盘已越过止损（更差）或止盈（更好）
            gap_stop = (bar["o"] <= pos["sl"]) if side == "long" else (bar["o"] >= pos["sl"])
            gap_tp = pos["tp"] is not None and (
                (bar["o"] >= pos["tp"]) if side == "long" else (bar["o"] <= pos["tp"]))

            if gap_stop:
                close_position(bar["o"], i, "stop_gap")
            elif gap_tp:
                close_position(bar["o"], i, "take_profit_gap")
            elif hit_sl:
                # 同根同时触及止损与止盈时保守按止损
                close_position(pos["sl"], i, "stop_loss")
            elif hit_tp:
                close_position(pos["tp"], i, "take_profit")
            elif i - pos["entry_idx"] >= max_hold:
                close_position(bar["c"], i, "max_hold")
            elif sig[i] != 0 and ((side == "long" and sig[i] < 0) or
                                  (side == "short" and sig[i] > 0)):
                close_position(bar["c"], i, "signal_flip")
            elif trail_pct > 0:
                # 用本根极值更新峰值（只影响下一根判定，避免同根自触发）
                if side == "long":
                    pos["peak"] = max(pos["peak"], bar["h"])
                    trail_sl = pos["peak"] * (1 - trail_pct)
                    if trail_sl > pos["sl"] and trail_sl < bar["c"] * 1.5:
                        pos["sl"] = trail_sl
                else:
                    pos["peak"] = min(pos["peak"], bar["l"])
                    trail_sl = pos["peak"] * (1 + trail_pct)
                    if trail_sl < pos["sl"] and trail_sl > bar["c"] * 0.5:
                        pos["sl"] = trail_sl

        # 结算浮盈后做开仓判断：信号在 i，成交在 i+1 根开盘
        unrealized = 0.0
        if pos is not None:
            if pos["side"] == "long":
                unrealized = (bar["c"] - pos["entry"]) * pos["qty"]
            else:
                unrealized = (pos["entry"] - bar["c"]) * pos["qty"]
        equity_curve.append(equity + unrealized)

        if pos is None and sig[i] != 0 and i + 1 < n:
            open_position("long" if sig[i] > 0 else "short", i + 1)

    # 数据末尾仍有持仓：按最后收盘平掉，保证损益完整
    if pos is not None:
        close_position(bars[-1]["c"], n - 1, "data_end")
        equity_curve[-1] = equity

    result.equity_curve = equity_curve
    result.return_pct = (equity / cfg.initial_equity - 1.0) * 100.0
    peak = equity_curve[0]
    max_dd = 0.0
    for v in equity_curve:
        peak = max(peak, v)
        if peak > 0:
            max_dd = max(max_dd, (peak - v) / peak * 100.0)
    result.max_dd_pct = max_dd
    return result


def summarize(segments: list[SegmentResult]) -> dict:
    """把多段回测汇总成统一指标。收益取各段平均，回撤取最大，胜率按全部交易。"""
    trades: list[Trade] = []
    for s in segments:
        trades.extend(s.trades)
    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    returns = [s.return_pct for s in segments] or [0.0]
    dds = [s.max_dd_pct for s in segments] or [0.0]
    avg_hold = (sum(t.bars_held for t in trades) / len(trades)) if trades else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(100.0 * len(wins) / len(trades), 2) if trades else 0.0,
        "avg_return_pct": round(sum(returns) / len(returns), 3),
        "max_return_pct": round(max(returns), 3),
        "min_return_pct": round(min(returns), 3),
        "max_dd_pct": round(max(dds), 2),
        "profit_factor": round(pf, 3) if math.isfinite(pf) else 99.0,
        "avg_hold_bars": round(avg_hold, 1),
        "avg_win": round(sum(t.pnl for t in wins) / len(wins), 3) if wins else 0.0,
        "avg_loss": round(sum(t.pnl for t in losses) / len(losses), 3) if losses else 0.0,
        # 最大单笔亏损（绝对值），用于「单笔亏损 <= 总回撤 30%」硬红线
        "max_single_loss": round(min(t.pnl for t in losses), 3) if losses else 0.0,
        "recent_trades": [t.as_dict() for t in trades[-40:]],
    }


def shadow_cost_backtest(gene: dict, segments: list[list[Bar]],
                         cfg: BacktestCfg | None = None, *,
                         fee_mult: float = 2.0,
                         slip_mult: float = 2.0) -> dict:
    """成本压力影子回测（纯展示，不改主流程）。

    对每个分段用「手续费/滑点 ×fee_mult/×slip_mult」的 BacktestCfg 副本跑
    run_segment()，再 summarize() 汇总指标。主 run_segment() 与默认
    BacktestCfg 完全不动；供决策卡展示“成本翻倍后收益衰减”用。
    """
    cfg = cfg or BacktestCfg()
    stressed = BacktestCfg(
        fee_bps=float(cfg.fee_bps) * max(0.0, float(fee_mult)),
        slippage_bps=float(cfg.slippage_bps) * max(0.0, float(slip_mult)),
        initial_equity=float(cfg.initial_equity),
    )
    results = [run_segment(gene, seg, stressed) for seg in (segments or [])]
    return summarize(results)


@dataclass
class FitnessCfg:
    """淘汰评分权重。"""
    min_trades: int = 6
    # 最低交易笔数硬门槛：不足直接 0 分（淘汰「半年不开一单」的极小样本过拟合）。
    # 0 = 不启用（保持旧调用/测试兼容）；由 EvolutionCfg.min_trades_floor 注入。
    min_trades_floor: int = 0
    dd_penalty: float = 0.8       # 每 1% 最大回撤扣多少分
    win_weight: float = 0.15      # 每 1% 胜率加多少分
    return_weight: float = 1.0    # 每 1% 平均收益加多少分
    trade_deficit_penalty: float = 20.0  # 交易数不足时的重罚分
    # ── 「亏大赢小」硬红线 ──
    min_payoff_ratio: float = 1.6    # 平均盈亏比（|avg_win/avg_loss|）下限
    min_expectancy: float = 0.25     # 单笔数学期望下限
    expectancy_strict: bool = False  # True = 期望须严格 > 下限；False = >= 下限（live 默认）
    max_single_loss_dd_ratio: float = 0.30  # 最大单笔亏损 / 总回撤 上限

    @classmethod
    def for_mode(cls, mode: str, *, live_min_trades: int = 6,
                 **overrides) -> "FitnessCfg":
        """按进化档位产出准入门槛（两档）。

        - live/learning（实盘/学习）：盈亏比 >= 1.6、期望 >= 0.25、
          交易 >= live_min_trades（原硬门槛不变）。
        - paper（模拟盘试错）：盈亏比 >= 1.1、期望 > 0、交易 >= 3。

        其余参数（权重等）由 overrides 覆盖；显式传入的门槛字段优先。
        """
        paper = str(mode).strip().lower() == "paper"
        base: dict = dict(
            min_trades=3 if paper else live_min_trades,
            min_payoff_ratio=1.1 if paper else 1.6,
            min_expectancy=0.0 if paper else 0.25,
            expectancy_strict=paper,
        )
        base.update(overrides)
        return cls(**base)


def fitness(metrics: dict, cfg: FitnessCfg | None = None) -> float:
    """综合得分。交易数不足会被重罚，避免「一笔运气单」霸榜。

    「亏大赢小」硬红线（不满足直接判 0 分/淘汰）：
      1. 平均盈亏比 Payoff = |avg_win / avg_loss| >= 1.6
      2. 单笔数学期望 Expectancy = wr*avg_win + (1-wr)*avg_loss >= 0.25
      3. 最大单笔亏损 <= 总回撤的 30%（严禁抗单基因入选）
    """
    cfg = cfg or FitnessCfg()
    # 最低交易笔数硬门槛：样本太少一律 0 分，杜绝极小样本高收益霸榜。
    if int(cfg.min_trades_floor or 0) > 0:
        if int(metrics.get("trades") or 0) < int(cfg.min_trades_floor):
            return 0.0
    score = (metrics["avg_return_pct"] * cfg.return_weight
             + metrics["win_rate_pct"] * cfg.win_weight
             - metrics["max_dd_pct"] * cfg.dd_penalty)
    if metrics["trades"] < cfg.min_trades:
        deficit = (cfg.min_trades - metrics["trades"]) / max(cfg.min_trades, 1)
        score -= cfg.trade_deficit_penalty * deficit

    # ── 「亏大赢小」硬红线 ──
    # 仅在 metrics 带真实盈亏数据时生效（无 avg_win/avg_loss 的旧格式 metrics 不拦）。
    avg_win = float(metrics.get("avg_win") or 0)
    avg_loss = float(metrics.get("avg_loss") or 0)
    has_pnl = avg_win > 0 or avg_loss < 0
    if has_pnl:
        # 红线 1：平均盈亏比 Payoff = |avg_win / avg_loss| >= 1.6
        payoff = abs(avg_win / avg_loss) if avg_loss < 0 else (
            float("inf") if avg_win > 0 else 0.0)
        if payoff < cfg.min_payoff_ratio:
            return 0.0

        # 红线 2：单笔数学期望（live >= 0.25；paper 严格 > 0）
        wr = float(metrics.get("win_rate_pct") or 0) / 100.0
        expectancy = wr * avg_win + (1 - wr) * avg_loss
        if cfg.expectancy_strict:
            if expectancy <= cfg.min_expectancy:
                return 0.0
        elif expectancy < cfg.min_expectancy:
            return 0.0

    # 红线 3：最大单笔亏损 <= 总回撤的 30%（严禁抗单基因入选）。
    # 只有 metrics 显式提供 max_single_loss 才判（缺失不误杀旧格式）。
    max_loss = float(metrics.get("max_single_loss") or 0)
    max_dd = float(metrics.get("max_dd_pct") or 0)
    if max_loss < 0 and max_dd > 0:
        if abs(max_loss) > cfg.max_single_loss_dd_ratio * max_dd:
            return 0.0

    return round(score, 3)
