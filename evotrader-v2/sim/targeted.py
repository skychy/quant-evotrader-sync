"""下跌段定向：只在采样窗口内的下跌行情段挑开局点，跑局填满 极速下跌/下跌通道 的卡。

下跌段判定（M15，warmup 窗口末端那根）：
- 收盘在 EMA20 下方
- EMA20 本身向下（近 20 根斜率为负）
- 近 N 根里多数收盘在 EMA20 下方
这样 AI 大概率判成 极速下跌 或 下跌通道。
"""
from __future__ import annotations
import random
import numpy as np
from . import config as C, data as D


def is_downtrend_at(df, i: int, lookback: int = 20) -> bool:
    """判断第 i 根(开局点)之前是不是下跌段。只用 i 之前的数据,无未来函数。"""
    if i < C.WARMUP_BARS or np.isnan(df["ema20"].iloc[i]):
        return False
    seg = df.iloc[i - lookback:i]
    ema = seg["ema20"].values
    close = seg["close"].values
    if np.isnan(ema).any():
        return False
    ema_down = ema[-1] < ema[0]                       # 均线向下
    below = (close < ema).mean() >= 0.6               # 多数收盘在均线下
    last_below = close[-1] < ema[-1]                  # 当前在均线下
    return bool(ema_down and below and last_below)


def _seg(df, i, lookback):
    if i < C.WARMUP_BARS or np.isnan(df["ema20"].iloc[i]):
        return None
    s = df.iloc[i - lookback:i]
    if np.isnan(s["ema20"].values).any():
        return None
    return s


def is_cycle_at(df, i: int, cycle: str, lookback: int = 20) -> bool:
    """判断第 i 根之前的行情是否像某个周期。只用 i 之前数据,无未来函数。
    用于定向选开局点,让 AI 大概率判成该周期。"""
    s = _seg(df, i, lookback)
    if s is None:
        return False
    ema = s["ema20"].values
    close = s["close"].values
    openp = s["open"].values
    high = s["high"].values
    low = s["low"].values
    atr = float(df["atr"].iloc[i])
    slope = (ema[-1] - ema[0]) / max(atr, 1e-9)       # 均线斜率(ATR为单位)
    above = (close > ema).mean()
    body = np.abs(close - openp)
    rng = np.maximum(high - low, 1e-9)
    big_body = (body / rng > 0.5).mean()              # 大实体占比
    dist = (close[-1] - ema[-1]) / max(atr, 1e-9)     # 当前离均线(ATR)

    if cycle == "极速上涨":
        return slope > 2.0 and above > 0.7 and big_body > 0.4 and dist > 1.0
    if cycle == "极速下跌":
        return slope < -2.0 and above < 0.3 and big_body > 0.4 and dist < -1.0
    if cycle == "上涨通道":
        return 0.3 < slope <= 2.5 and above > 0.6 and dist > 0
    if cycle == "下跌通道":
        return -2.5 <= slope < -0.3 and above < 0.4 and dist < 0
    if cycle == "震荡区间":
        return abs(slope) < 0.6 and 0.3 < above < 0.7
    return False


def make_cycle_picker(cycle: str):
    """返回一个 (df,rng)->i0 选择器,只在像该周期的行情段挑开局点。"""
    def picker(df, rng: random.Random) -> int:
        lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
        hi = len(df) - C.MAX_BARS - 2
        s_lo, s_hi = C.SAMPLE_START, C.SAMPLE_END
        for _ in range(6000):
            i = rng.randint(lo, hi)
            ts = int(df["time"].iloc[i])
            if not (s_lo <= ts < s_hi):
                continue
            if is_cycle_at(df, i, cycle):
                return i
        # 窗口内该周期行情不足时退回随机选取
        from .engine import pick_start
        return pick_start(df, rng, True)
    return picker


def pick_downtrend_start(df, rng: random.Random) -> int:
    """在采样窗口内的下跌段里随机挑一个开局点。"""
    lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    hi = len(df) - C.MAX_BARS - 2
    s_lo, s_hi = C.SAMPLE_START, C.SAMPLE_END
    cand = []
    for _ in range(4000):
        i = rng.randint(lo, hi)
        ts = int(df["time"].iloc[i])
        if not (s_lo <= ts < s_hi):
            continue
        if is_downtrend_at(df, i):
            return i
        cand.append(i)
    raise RuntimeError("采样窗口内找不到合适的下跌段开局点")


def count_downtrend_points(df) -> int:
    """统计采样窗口内有多少根满足下跌段(供预估)。"""
    s_lo, s_hi = C.SAMPLE_START, C.SAMPLE_END
    lo = C.WARMUP_BARS + C.ATR_PERIOD + 1
    hi = len(df) - C.MAX_BARS - 2
    n = 0
    for i in range(lo, hi):
        ts = int(df["time"].iloc[i])
        if s_lo <= ts < s_hi and is_downtrend_at(df, i):
            n += 1
    return n


def cards_need(cycles=None) -> dict:
    """返回每个周期还缺多少盈利/亏损卡(到 CARDS_PER_SIDE)。"""
    from . import cards
    if cycles is None:
        cycles = C.CYCLES
    need = {}
    for cyc in cycles:
        cs = cards.load_cards(cyc)
        positive, negative, _ = cards._split_win_loss(cs)
        w, l = len(positive), len(negative)
        need[cyc] = {"win_need": max(0, C.CARDS_PER_SIDE - w),
                     "loss_need": max(0, C.CARDS_PER_SIDE - l),
                     "win": w, "loss": l}
    return need


def all_full(cycles=None) -> bool:
    n = cards_need(cycles)
    return all(v["win_need"] == 0 and v["loss_need"] == 0 for v in n.values())


def neediest_cycle() -> str | None:
    """缺口(盈利缺+亏损缺)最大的周期;全满返回 None。"""
    n = cards_need()
    ranked = sorted(n.items(), key=lambda kv: -(kv[1]["win_need"] + kv[1]["loss_need"]))
    top, info = ranked[0]
    if info["win_need"] + info["loss_need"] == 0:
        return None
    return top


if __name__ == "__main__":
    import sys
    df = D.load_m15()
    mode = sys.argv[1] if len(sys.argv) > 1 else "status"

    if mode == "smart":
        # 智能填满：每批锁定缺口最大的周期,用对应行情段定向跑,直到五周期全满每侧30
        from . import runner
        batch = int(sys.argv[2]) if len(sys.argv) > 2 else 6
        max_batches = int(sys.argv[3]) if len(sys.argv) > 3 else 1
        seed0 = 6000
        for b in range(max_batches):
            cyc = neediest_cycle()
            if cyc is None:
                print("五周期已全满每侧30!", flush=True)
                break
            n = cards_need()[cyc]
            print(f"\n=== 批 {b+1}: 定向[{cyc}] 缺(盈{n['win_need']}/亏{n['loss_need']}) {batch}局 ===", flush=True)
            runner.run_batch_parallel(batch, base_seed=seed0 + b * 100,
                                      start_picker=make_cycle_picker(cyc))
            print("跑后缺口:", {k: (v["win"], v["loss"]) for k, v in cards_need().items()}, flush=True)
    elif mode == "fill":
        from . import runner
        batch = int(sys.argv[2]) if len(sys.argv) > 2 else 6
        max_batches = int(sys.argv[3]) if len(sys.argv) > 3 else 1
        seed0 = 5000
        for b in range(max_batches):
            print(f"\n=== 定向批 {b+1} (下跌段, {batch}局) ===", flush=True)
            runner.run_batch_parallel(batch, base_seed=seed0 + b * 100,
                                      start_picker=pick_downtrend_start)
            print("跑后:", {k: (v["win"], v["loss"]) for k, v in cards_need().items()}, flush=True)
            if all_full(("极速下跌", "下跌通道")):
                break
    else:
        print("当前缺口(每侧目标%d):" % C.CARDS_PER_SIDE)
        for k, v in cards_need().items():
            print(f"  {k}: 盈{v['win']} 亏{v['loss']}  缺(盈{v['win_need']}/亏{v['loss_need']})")
