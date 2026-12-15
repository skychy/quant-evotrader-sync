"""假 AI：用简单规则代替真模型，只为验证引擎正确。
策略：开局取 warmup 的高低点当上下价；碰到下带挂买入突破单，碰到上带挂卖出突破单。
"""
from __future__ import annotations
import random
import pandas as pd
from .engine import ZonePlan, BarDecision, EpisodeState


class DummyDecider:
    def __init__(self, rng: random.Random):
        self.rng = rng

    def plan(self, warmup: pd.DataFrame) -> ZonePlan:
        upper = float(warmup["high"].tail(50).max())
        lower = float(warmup["low"].tail(50).min())
        rng_ = warmup["high"].tail(20).max() - warmup["low"].tail(20).min()
        cycle = "震荡区间" if rng_ < (upper - lower) * 0.6 else "上涨通道"
        return ZonePlan(cycle=cycle, upper=upper, lower=lower,
                        reason="warmup 高低点")

    def decide(self, ctx: pd.DataFrame, state: EpisodeState) -> BarDecision:
        if state.position is not None or state.pending is not None:
            return BarDecision("hold", reason="已有单/仓")
        last = ctx.iloc[-1]
        atr = float(ctx["high"].iloc[-14:].max() - ctx["low"].iloc[-14:].min()) / 14 or 1.0
        hi, lo, close = float(last["high"]), float(last["low"]), float(last["close"])
        recent_hi = float(ctx["high"].tail(20).max())
        recent_lo = float(ctx["low"].tail(20).min())
        # 靠近近期低点 -> 买入突破单；靠近近期高点 -> 卖出突破单
        if close - recent_lo < (recent_hi - recent_lo) * 0.35:
            entry = recent_lo + atr
            sl = recent_lo - atr
            risk = entry - sl
            return BarDecision("place_stop", side="buy", entry=entry,
                               sl=sl, tp1=entry + 1.3 * risk, tp2=entry + 3 * risk,
                               reason="近期低点上方挂买入突破单", cycle="震荡区间")
        if recent_hi - close < (recent_hi - recent_lo) * 0.35:
            entry = recent_hi - atr
            sl = recent_hi + atr
            risk = sl - entry
            return BarDecision("place_stop", side="sell", entry=entry,
                               sl=sl, tp1=entry - 1.3 * risk, tp2=entry - 3 * risk,
                               reason="近期高点下方挂卖出突破单", cycle="震荡区间")
        return BarDecision("hold", reason="区间中部不动")


if __name__ == "__main__":
    from . import data as D
    from .engine import run_episode
    df = D.load_m15()
    rng = random.Random(42)
    dd = DummyDecider(rng)
    outcomes = {}
    rs = []
    n = 200
    for k in range(n):
        ep = run_episode(df, dd, f"ep_{k:04d}", rng, train_only=True)
        outcomes[ep.outcome] = outcomes.get(ep.outcome, 0) + 1
        if ep.result_R is not None:
            rs.append(ep.result_R)
    print(f"{n} 局结果分布:")
    for o, c in sorted(outcomes.items(), key=lambda x: -x[1]):
        print(f"  {o}: {c}")
    if rs:
        import statistics as st
        print(f"有结果局数: {len(rs)}  平均R: {st.mean(rs):.3f}  "
              f"赢: {sum(1 for r in rs if r>0)}  亏: {sum(1 for r in rs if r<0)}")
