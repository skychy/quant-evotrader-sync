# -*- coding: utf-8 -*-
"""「亏大赢小」专项风控：以损定仓 / 时间衰减止损 / 大周期顺势过滤。

纯函数模块，无网络/文件依赖，便于单测。engine 在开仓与持仓循环中调用。

三块：
 1. risk_based_notional：以损定仓。notional = equity * risk_pct / stop_loss_pct，
    并钳位到阶梯作战上限。高波动自动减仓、低波动适度加仓，单笔绝对亏损锁死。
 2. time_stop_due：时间衰减止损。开仓后 N 根未进入浮盈保本 → 提前小亏平仓。
 3. htf_filter：大周期顺势过滤。HTF 明确多头趋势时拦逆势做空，空头时拦逆势做多。
"""
from __future__ import annotations

from dataclasses import dataclass


# --------------------------------------------------------------------------- #
# 1. 以损定仓（风险定仓）
# --------------------------------------------------------------------------- #
def risk_based_notional(*, equity: float, risk_per_trade_pct: float,
                        stop_loss_pct: float,
                        ladder_cap: float | None = None,
                        max_notional: float | None = None) -> float:
    """以损定仓：单笔最大亏损 = equity * risk_pct（金额），除以止损距离得到名义额。

    notional = min(equity * risk_pct / stop_loss_pct, ladder_cap, max_notional)

    止损距离越宽 → 名义额越小（自动减仓）；止损越窄 → 名义额越大（适度加仓）。
    保证「每一笔止损的绝对亏损金额」= equity * risk_pct，高度一致且可控。
    """
    eq = float(equity or 0.0)
    rp = float(risk_per_trade_pct or 0.0)
    sl = float(stop_loss_pct or 0.0)
    if eq <= 0 or rp <= 0 or sl <= 0:
        return 0.0
    raw = (eq * rp) / sl
    cap = ladder_cap if ladder_cap is not None else float("inf")
    hard = max_notional if max_notional is not None else float("inf")
    return max(0.0, min(raw, float(cap), float(hard)))


def risk_amount_from_notional(*, notional: float, stop_loss_pct: float) -> float:
    """名义额对应的单笔止损绝对金额（风控核对用）。"""
    n = float(notional or 0.0)
    sl = float(stop_loss_pct or 0.0)
    return n * sl


# --------------------------------------------------------------------------- #
# 2. 时间衰减止损（Time-Based Stop）
# --------------------------------------------------------------------------- #
@dataclass
class TimeStopState:
    """单持仓的时间衰减状态。"""

    opened_bars: int = 0          # 已走过多少根 K 线
    entered_breakeven: bool = False   # 是否已进入浮盈保本

    def tick(self, *, in_breakeven: bool) -> None:
        self.opened_bars += 1
        if in_breakeven:
            self.entered_breakeven = True


def time_stop_due(state: TimeStopState, *, max_unprofitable_bars: int = 12) -> bool:
    """是否触发时间衰减止损。

    开仓后经过 max_unprofitable_bars 根仍未进入保本 → 提前小亏平仓。
    一旦进入过保本（entered_breakeven），时间止损不再适用（让利润奔跑）。
    """
    if state.entered_breakeven:
        return False
    if max_unprofitable_bars <= 0:
        return False
    return state.opened_bars >= max_unprofitable_bars


# --------------------------------------------------------------------------- #
# 3. 大周期顺势过滤（HTF Trend Lock）
# --------------------------------------------------------------------------- #
def htf_filter(*, signal_side: str, htf_trend: str, adx: float,
               adx_threshold: float = 20.0) -> tuple[bool, str]:
    """大周期顺势过滤。

    参数
    ----
    signal_side  本次开仓方向（long / short）
    htf_trend    HTF 趋势：up / down / flat
    adx          HTF 的 ADX 强度
    adx_threshold 只有 ADX >= 阈值才视为"明确趋势"（否则不拦）

    返回 (是否放行, 原因)。拦截时 reason 说明为何拦逆势。
    """
    side = str(signal_side or "").lower()
    trend = str(htf_trend or "").lower()
    adx = float(adx or 0.0)
    if side not in ("long", "short"):
        return True, ""
    if trend not in ("up", "down"):
        return True, ""
    if adx < adx_threshold:
        # 趋势强度不足，不拦截（宁可放行，避免过度过滤）
        return True, ""
    if side == "short" and trend == "up":
        return False, f"大周期多头(ADX {adx:.0f})，拦截逆势做空"
    if side == "long" and trend == "down":
        return False, f"大周期空头(ADX {adx:.0f})，拦截逆势做多"
    return True, ""
