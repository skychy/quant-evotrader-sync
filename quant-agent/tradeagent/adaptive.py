# -*- coding: utf-8 -*-
"""策略执行参数自适应校准（Adaptive Sizing）。

**只改执行参数，不动策略信号逻辑** —— 策略库（``strategies.py``）里 30+ 个
策略各自输出 ``Signal(symbol, side, stop_pct, reason)``，本模块在
``plan_entry`` 之后、真正发单之前介入，把「理论仓位」校准成「可成交仓位」。

解决两个真实会打架的问题
------------------------
1. **窄止损 → 名义额爆表被硬风控拒单**
   策略止损很窄（如 0.4%）时，``qty = risk_amount / |entry − stop|`` 会反推出
   巨大名义额，直接撞上 ``hardrisk.max_notional_usdt`` 被拒，且被拒后策略会
   反复重试同一个信号，日志刷满、永远开不了仓。
   → **向上钳位**：名义额超过 ``cap × 杠杆 × (1 − fee_buffer)`` 时，按比例
     缩放 qty 到该上限内成交（预留手续费缓冲），策略照常开仓。

2. **宽止损 → 算出数量低于 min_qty 被交易所报错**
   策略止损很宽或本金很小（50U）时，qty 可能小于交易所 ``minOrderSize``，
   交易所直接 400。盲目按 min_qty 放行会放大风险。
   → **向下对齐**：先校验「按 min_qty 开仓的理论止损额」是否落在单笔风险
     上限内；安全则对齐 min_qty 放行，超风险则优雅跳过
     （``ADAPTIVE_SKIP_RISK``），**不触发无效重试**。

为什么单独成模块
----------------
``risk.plan_entry`` 是纯函数式的「意图 → 订单」翻译，被回测与实盘共用，
不适合塞交易所元数据（min_qty）与资金阶梯（cap）这类运行时状态。
本模块只在实盘执行链路上生效，回测完全不受影响。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: 优雅跳过（风险超限）——上层据此跳过、不重试
ADAPTIVE_SKIP_RISK = "ADAPTIVE_SKIP_RISK"
#: 数量按 min_qty 对齐放行
ADAPTIVE_ALIGN_MIN_QTY = "ADAPTIVE_ALIGN_MIN_QTY"
#: 名义额向上钳位成交
ADAPTIVE_CLAMP_NOTIONAL = "ADAPTIVE_CLAMP_NOTIONAL"
#: 无需调整
ADAPTIVE_OK = "ADAPTIVE_OK"


@dataclass
class AdaptiveResult:
    ok: bool                      # False 表示应跳过（不重试）
    qty: float
    code: str
    note: str = ""
    notional: float = 0.0
    risk_amount: float = 0.0

    def as_dict(self) -> dict:
        return {"ok": self.ok, "qty": round(self.qty, 8), "code": self.code,
                "note": self.note, "notional": round(self.notional, 2),
                "risk_amount": round(self.risk_amount, 2)}


def calibrate(*, qty: float, entry: float, stop: float, plan: Any,
              cap_usdt: float, leverage: int, min_qty: float,
              fee_buffer_pct: float = 0.05,
              max_risk_pct: float = 0.02,
              enabled: bool = True) -> AdaptiveResult:
    """把 ``plan_entry`` 算出的 qty 校准为「一定能成交且风险可控」的数量。

    参数
    ----
    qty             plan_entry 给出的数量
    entry / stop    开仓价与止损价（用于回算风险与名义额）
    plan            plan_entry 的返回值（取 risk_amount 兜底）
    cap_usdt        当前阶梯作战本金上限（阶梯未启用时传账户权益）
    leverage        实际杠杆
    min_qty         交易所最小下单量（symbol_spec.minOrderSize）
    fee_buffer_pct  名义额上限的手续费缓冲（0.05 = 预留 5%）
    max_risk_pct    单笔风险上限（占 cap 比例），用于 min_qty 对齐时的安全性判定

    返回 ``AdaptiveResult``；``ok=False`` 时上层应跳过本次开仓并记录原因。
    """
    q = abs(float(qty or 0.0))
    e = abs(float(entry or 0.0))
    s = abs(float(stop or 0.0))
    stop_dist = abs(e - s)

    if not enabled:
        return AdaptiveResult(ok=True, qty=q, code=ADAPTIVE_OK,
                              notional=q * e, risk_amount=q * stop_dist)

    if q <= 0 or e <= 0 or stop_dist <= 0:
        # 理论上 plan_entry 已经拦住，这里只是兜底
        return AdaptiveResult(ok=False, qty=0.0, code=ADAPTIVE_SKIP_RISK,
                              note="数量/价格/止损距离非法")

    cap = max(1.0, float(cap_usdt or 0.0))
    lev = max(1, int(leverage or 1))
    # 名义额硬上限：作战上限 × 杠杆 × (1 − 手续费缓冲)
    notional_cap = cap * lev * (1.0 - max(0.0, min(0.5, float(fee_buffer_pct or 0.0))))
    # 单笔风险上限（金额）：cap × max_risk_pct
    risk_cap = cap * max(0.0, float(max_risk_pct or 0.0))
    min_q = max(0.0, float(min_qty or 0.0))

    notional = q * e
    risk_amt = q * stop_dist

    # ---- 情形 A：数量低于交易所 min_qty ----
    if min_q > 0 and q < min_q:
        align_qty = min_q
        align_risk = align_qty * stop_dist
        align_notional = align_qty * e
        # 按 min_qty 开仓是否同时满足：风险在单笔风险上限内 + 名义额在上限内
        if align_risk <= risk_cap + 1e-9 and align_notional <= notional_cap + 1e-9:
            log.info("自适应：数量 %.8f < min_qty %.8f，按 min_qty 对齐放行"
                     "（风险 %.2fU ≤ %.2fU，名义 %.2fU ≤ %.2fU）",
                     q, min_q, align_risk, risk_cap, align_notional, notional_cap)
            return AdaptiveResult(ok=True, qty=align_qty, code=ADAPTIVE_ALIGN_MIN_QTY,
                                  note=(f"对齐 min_qty={min_q:g}；"
                                        f"风险 {align_risk:.2f}U ≤ {risk_cap:.2f}U"),
                                  notional=align_notional, risk_amount=align_risk)
        # 超风险：优雅跳过，不重试
        log.warning("自适应跳过：按 min_qty=%s 开仓风险 %.2fU 超过上限 %.2fU"
                    "（或名义 %.2fU > %.2fU），本次不开仓",
                    min_q, align_risk, risk_cap, align_notional, notional_cap)
        return AdaptiveResult(ok=False, qty=0.0, code=ADAPTIVE_SKIP_RISK,
                              note=(f"min_qty={min_q:g} 所需风险 {align_risk:.2f}U "
                                    f"> 上限 {risk_cap:.2f}U"),
                              notional=align_notional, risk_amount=align_risk)

    # ---- 情形 B：名义额超过上限 → 向上钳位（缩量成交） ----
    if notional > notional_cap + 1e-9:
        scaled = notional_cap / e
        # 缩放后仍要 ≥ min_qty，否则退回跳过
        if min_q > 0 and scaled < min_q:
            log.warning("自适应跳过：钳位后数量 %.8f < min_qty %.8f，无法成交",
                        scaled, min_q)
            return AdaptiveResult(ok=False, qty=0.0, code=ADAPTIVE_SKIP_RISK,
                                  note=f"钳位后 {scaled:.8f} < min_qty {min_q:g}",
                                  notional=notional_cap, risk_amount=scaled * stop_dist)
        new_risk = scaled * stop_dist
        log.info("自适应钳位：名义额 %.2fU > 上限 %.2fU，数量 %.8f → %.8f 成交",
                 notional, notional_cap, q, scaled)
        return AdaptiveResult(ok=True, qty=scaled, code=ADAPTIVE_CLAMP_NOTIONAL,
                              note=(f"名义额钳位 {notional:.2f}U → {notional_cap:.2f}U"),
                              notional=notional_cap, risk_amount=new_risk)

    # ---- 情形 C：一切正常 ----
    return AdaptiveResult(ok=True, qty=q, code=ADAPTIVE_OK,
                          notional=notional, risk_amount=risk_amt)


def fetch_min_qty(broker: Any, symbol: str) -> float:
    """从 broker 取交易所最小下单量；取不到返回 0（= 不校验）。"""
    try:
        spec = broker.symbol_spec(symbol) or {}
        v = spec.get("minOrderSize") or spec.get("min_order_size")
        return abs(float(v)) if v else 0.0
    except Exception as exc:  # noqa: BLE001 - 取不到元数据不该阻断开仓
        log.debug("取 min_qty 失败（按不校验处理）：%s", exc)
        return 0.0
