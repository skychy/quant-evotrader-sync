# -*- coding: utf-8 -*-
"""风控层：任何下单请求必须经过 plan_entry()，没有第二条通路。

对应复盘结论：
  - 先定止损，再定仓位
  - 止损必须落在强平线之内，否则直接拒绝该笔交易
  - 逐仓、杠杆硬上限、单笔风险上限
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import RiskCfg


class RiskRejected(Exception):
    """风控拒绝：属于正常业务路径，不是程序错误。"""


@dataclass
class OrderPlan:
    symbol: str
    position_side: str   # long / short
    order_side: str      # buy / sell
    qty: float
    entry: float
    stop: float
    notional: float
    margin: float
    risk_amount: float
    liq_price: float
    leverage: int

    def describe(self, base: str = "USDT") -> str:
        return (
            f"{self.position_side.upper()} {self.symbol} qty={self.qty:.6f} "
            f"entry={self.entry:.2f} stop={self.stop:.2f} liq≈{self.liq_price:.2f} "
            f"名义={self.notional:.2f}{base} 保证金={self.margin:.2f}{base} "
            f"最大亏损={self.risk_amount:.2f}{base} 杠杆={self.leverage}x"
        )


def liquidation_price(entry: float, position_side: str, leverage: int, mmr: float) -> float:
    """逐仓强平价近似（不含手续费、资金费）。够用来做"止损是否在强平线内"的判定。"""
    if leverage <= 0:
        raise RiskRejected("杠杆必须大于 0")
    if position_side == "long":
        return entry * (1.0 - 1.0 / leverage + mmr)
    return entry * (1.0 + 1.0 / leverage - mmr)


def plan_entry(
    *,
    symbol: str,
    position_side: str,
    entry: float,
    stop: float,
    equity: float,
    leverage: int,
    cfg: RiskCfg,
    risk_pct: float | None = None,
    risk_budget: float | None = None,
    margin_budget: float | None = None,
    skip_liq_check: bool = False,
) -> OrderPlan:
    """把「开仓意图」翻译成「可执行的订单」。

    多槽位并行时由引擎传入三个额外预算参数：
      risk_pct      该槽位自己的单笔风险比例（覆盖 cfg.max_risk_per_trade）
      risk_budget   组合层剩余的可承受亏损金额，超出直接拒绝 —— 这是槽位之间唯一的耦合点
      margin_budget 组合层剩余的保证金额度
    """
    if equity <= 0:
        raise RiskRejected(f"权益异常：{equity}")
    if position_side not in ("long", "short"):
        raise RiskRejected(f"非法方向：{position_side}")
    if entry <= 0 or stop <= 0:
        raise RiskRejected("价格非法")
    if leverage < 1 or leverage > cfg.max_leverage:
        raise RiskRejected(f"杠杆 {leverage}x 超出硬上限 {cfg.max_leverage}x")

    if position_side == "long" and stop >= entry:
        raise RiskRejected("多单止损必须低于开仓价")
    if position_side == "short" and stop <= entry:
        raise RiskRejected("空单止损必须高于开仓价")

    stop_pct = abs(entry - stop) / entry
    if stop_pct < cfg.min_stop_pct:
        raise RiskRejected(f"止损过近（{stop_pct:.3%} < {cfg.min_stop_pct:.3%}），会被噪音扫掉")
    if stop_pct > cfg.max_stop_pct:
        raise RiskRejected(f"止损过远（{stop_pct:.3%} > {cfg.max_stop_pct:.3%}），单笔风险不可控")

    liq = liquidation_price(entry, position_side, leverage, cfg.maintenance_margin_rate)
    buffer = entry * cfg.liq_buffer_pct
    if not skip_liq_check:   # 模拟盘绕过风控时跳过强平线校验
        if position_side == "long" and stop <= liq + buffer:
            raise RiskRejected(
                f"止损 {stop:.2f} 落在强平线 {liq:.2f} 之外/贴着强平线 —— "
                f"这个仓位从开出来就无法保护，拒绝下单"
            )
        if position_side == "short" and stop >= liq - buffer:
            raise RiskRejected(
                f"止损 {stop:.2f} 落在强平线 {liq:.2f} 之外/贴着强平线 —— "
                f"这个仓位从开出来就无法保护，拒绝下单"
            )

    # 槽位 risk_pct 只能在上限之内微调，不能穿透「单笔风险」硬上限：
    # 引擎传入的 cfg 已按杠杆分档收紧 max_risk_per_trade，这里再截断一次，
    # 保证任何配置/前端输入都无法把单笔亏损放大到上限之上。
    pct = cfg.max_risk_per_trade if risk_pct is None else max(0.0, float(risk_pct))
    pct = min(pct, cfg.max_risk_per_trade)
    risk_amount = equity * pct
    if risk_amount <= 0:
        raise RiskRejected("该槽位风险预算为 0，未配置 risk_pct")
    if risk_budget is not None:
        if risk_budget <= equity * 0.001:
            raise RiskRejected(
                f"组合风险预算已用尽（剩余 {risk_budget:.2f} USDT，低于最小下单风险），"
                f"等已有仓位平掉再开"
            )
        risk_amount = min(risk_amount, risk_budget)

    qty = risk_amount / abs(entry - stop)
    notional = qty * entry
    margin = notional / leverage

    # ── 以损定仓（risk-based sizing）：名义额钳位阶梯作战上限 ──
    # 公式 notional = min(equity * risk_pct / stop_pct, ladder_cap) 在
    # 上面 qty = risk_amount / stop_dist 已天然成立；这里再钳位一次阶梯上限，
    # 保证「每笔止损的绝对亏损」= equity * pct，高度一致且可控。
    ladder_cap = getattr(cfg, "risk_based_notional_cap", None)
    if ladder_cap:
        ladder_cap = float(ladder_cap)
        if ladder_cap > 0 and notional > ladder_cap + 1e-9:
            scale = ladder_cap / notional
            qty *= scale
            notional = ladder_cap
            margin = notional / leverage

    cap = equity * cfg.max_margin_pct
    if margin_budget is not None:
        cap = min(cap, max(0.0, margin_budget))
    if margin > cap:
        if cap <= 0:
            raise RiskRejected("组合保证金额度已用尽，拒绝开新仓")
        scale = cap / margin
        qty *= scale
        notional *= scale
        margin = cap

    if qty <= 0:
        raise RiskRejected("计算出的仓位为 0，账户太小或止损太远")

    # 缩放后风险敞口同比下降，此处重新以真实仓位回算最大亏损
    risk_amount = qty * abs(entry - stop)

    return OrderPlan(
        symbol=symbol,
        position_side=position_side,
        order_side="buy" if position_side == "long" else "sell",
        qty=qty,
        entry=entry,
        stop=stop,
        notional=notional,
        margin=margin,
        risk_amount=risk_amount,
        liq_price=liq,
        leverage=leverage,
    )


def protection_stop_price(
    *, entry: float, position_side: str, leverage: int, cfg: RiskCfg
) -> float | None:
    """给无保护持仓生成兜底止损价；若兜底价已在强平线外则返回 None（该提示人工处理）。"""
    pct = cfg.protection_stop_pct
    liq = liquidation_price(entry, position_side, leverage, cfg.maintenance_margin_rate)
    buffer = entry * cfg.liq_buffer_pct
    if position_side == "long":
        price = entry * (1.0 - pct)
        return price if price > liq + buffer else None
    price = entry * (1.0 + pct)
    return price if price < liq - buffer else None
