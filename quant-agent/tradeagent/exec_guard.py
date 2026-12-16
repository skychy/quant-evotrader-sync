# -*- coding: utf-8 -*-
"""执行保护：连亏熔断 / 同币种反向冲突 / 盘口点差保护。

纯函数 + 小状态对象，便于单测；engine 在开仓与平仓处调用。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class StrategyLossTracker:
    """单策略连亏计数与累计净亏损（策略失效熔断）。"""

    streak: dict[str, int] = field(default_factory=dict)
    loss_usdt: dict[str, float] = field(default_factory=dict)

    def on_close(self, strategy: str, pnl_usdt: float) -> None:
        """记录一笔平仓：盈利清零连亏，亏损累加连亏与金额。"""
        name = str(strategy or "")
        if not name:
            return
        pnl = float(pnl_usdt or 0.0)
        if pnl < 0:
            self.streak[name] = int(self.streak.get(name, 0)) + 1
            self.loss_usdt[name] = float(self.loss_usdt.get(name, 0.0)) + pnl
        else:
            self.streak[name] = 0

    def should_trip(self, strategy: str, *, streak_limit: int = 4,
                    usdt_limit: float = 15.0) -> tuple[bool, str]:
        """是否应熔断。返回 (是否, 原因)。"""
        name = str(strategy or "")
        if not name:
            return False, ""
        s = int(self.streak.get(name, 0))
        loss = float(self.loss_usdt.get(name, 0.0))
        if streak_limit > 0 and s >= streak_limit:
            return True, f"连续止损 {s} 笔（阈值 {streak_limit}）"
        if usdt_limit > 0 and loss <= -abs(usdt_limit):
            return True, f"累计净亏损 {loss:.2f}U（阈值 -{abs(usdt_limit):.0f}U）"
        return False, ""

    def reset(self, strategy: str) -> None:
        name = str(strategy or "")
        self.streak[name] = 0
        self.loss_usdt[name] = 0.0


def opposite_side_conflict(existing_side: str, new_side: str) -> bool:
    """同币种反向冲突：已有 long 想开 short（或反之）→ 冲突。"""
    a = str(existing_side or "").lower()
    b = str(new_side or "").lower()
    if a in ("", "flat") or b in ("", "flat"):
        return False
    return a != b


def spread_pct(best_bid: float, best_ask: float) -> float:
    """买一卖一价差占中间价的比例。数据异常返回 0（不误拦）。"""
    try:
        bid, ask = float(best_bid), float(best_ask)
    except (TypeError, ValueError):
        return 0.0
    if bid <= 0 or ask <= 0 or ask < bid:
        return 0.0
    mid = (bid + ask) / 2.0
    if mid <= 0:
        return 0.0
    return (ask - bid) / mid


def spread_blocks(best_bid: float, best_ask: float, limit_pct: float = 0.0015) -> tuple[bool, float]:
    """点差是否超限。返回 (是否拦截, 实际点差)。"""
    sp = spread_pct(best_bid, best_ask)
    if limit_pct > 0 and sp > limit_pct:
        return True, sp
    return False, sp
