"""下单死规则：每单必须有 tp1、tp2；tp1 盈亏比锁在 [1.0, 1.5]。

盈亏比 rr1 = |tp1 - entry| / |entry - sl|
- rr1 < 1.0  -> 拉近止损，使 rr1 = 1.0
- rr1 > 1.5  -> 拉远止损，使 rr1 = 1.5
入场价 entry 和 tp1 永不改动，只动 sl。
"""
from __future__ import annotations

RR_MIN = 1.0
RR_MAX = 1.5


class RuleError(ValueError):
    pass


def enforce(side: str, entry: float, sl: float, tp1: float, tp2: float):
    """校验并修正一单。返回修正后的 (sl, tp1, tp2)。非法方向/缺价会抛 RuleError。"""
    if side not in ("buy", "sell"):
        raise RuleError(f"side 必须 buy/sell，收到 {side!r}")
    if not (tp1 and tp2 and entry and sl):
        raise RuleError("entry/sl/tp1/tp2 都必须给")

    # 方向一致性：买单 tp 在上、sl 在下；卖单相反
    if side == "buy":
        if not (tp1 > entry and sl < entry):
            raise RuleError("买单要求 tp1>entry 且 sl<entry")
        if tp2 < tp1:
            tp2 = tp1
    else:
        if not (tp1 < entry and sl > entry):
            raise RuleError("卖单要求 tp1<entry 且 sl>entry")
        if tp2 > tp1:
            tp2 = tp1

    reward = abs(tp1 - entry)
    risk = abs(entry - sl)
    if risk <= 0:
        raise RuleError("止损风险为 0")
    rr1 = reward / risk

    if rr1 < RR_MIN or rr1 > RR_MAX:
        # 目标盈亏比：越界就夹到最近的边界
        target = RR_MIN if rr1 < RR_MIN else RR_MAX
        new_risk = reward / target
        if side == "buy":
            sl = entry - new_risk
        else:
            sl = entry + new_risk
    return sl, tp1, tp2


def rr1_of(side: str, entry: float, sl: float, tp1: float) -> float:
    risk = abs(entry - sl)
    if risk <= 0:
        return 0.0
    return abs(tp1 - entry) / risk


if __name__ == "__main__":
    # 自测
    # 买单，盈亏比 3（过大）-> 拉远止损到 1.5
    sl, t1, t2 = enforce("buy", entry=100, sl=99, tp1=103, tp2=105)
    print("过大:", sl, t1, t2, "rr1=", rr1_of("buy", 100, sl, t1))  # 期望 rr1=1.5 -> sl=98
    # 买单，盈亏比 0.5（过小）-> 拉近止损到 1.0
    sl, t1, t2 = enforce("buy", entry=100, sl=96, tp1=102, tp2=104)
    print("过小:", sl, t1, t2, "rr1=", rr1_of("buy", 100, sl, t1))  # 期望 rr1=1.0 -> sl=98
    # 卖单，盈亏比 1.2（合规）-> 不变
    sl, t1, t2 = enforce("sell", entry=100, sl=101, tp1=98.8, tp2=97)
    print("合规:", sl, t1, t2, "rr1=", rr1_of("sell", 100, sl, t1))
