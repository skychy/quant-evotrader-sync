"""Shared volume profiles; no network access. Prices are binned in [low, high)."""
from __future__ import annotations
import math

VP_HOURS = 72
VP_MAX_ROWS = 120
HVN_MIN_RATIO = 1.5

def nice_bin(price: float) -> float:
    """价格格子：现价的 0.025%，取整到 1/2/5 × 10^k。XAU 3780 -> 1，BTC 11 万 -> 20。"""
    t = max(price * 0.00025, 1e-9)
    e = math.floor(math.log10(t))
    m = t / 10 ** e
    step = 1 if m < 1.5 else 2 if m < 3.5 else 5 if m < 7.5 else 10
    return round(step * 10 ** e, 10)


def _fl(p: float, b: float) -> int:
    """价格落在第几个格子（加一点容差，避免 3.15/0.05 = 62.9999 这种误差）。"""
    return math.floor(p / b + 1e-9)


def vp_calc(bars: list[tuple], b0: float, hours: int = VP_HOURS) -> dict | None:
    """bars: [(high, low, volume), ...]。返回成交量分布；没数据返回 None。"""
    bars = [x for x in bars if x[2] > 0]
    if not bars:
        return None
    lo = min(row[1] for row in bars)
    hi = max(row[0] for row in bars)
    n0 = max(1, math.ceil((hi - lo) / b0))
    k = max(1, math.ceil(n0 / VP_MAX_ROWS))
    vb = round(b0 * k, 10)
    i0, i1 = _fl(lo, vb), _fl(hi, vb)
    n = i1 - i0 + 1
    vol = [0.0] * n
    for h, l, v, *_ in bars:
        a, c = _fl(l, vb), _fl(h, vb)
        if a == c or h - l <= 1e-12:
            vol[a - i0] += v
            continue
        span = h - l
        for i in range(a, c + 1):
            s_lo, s_hi = max(l, i * vb), min(h, (i + 1) * vb)
            if s_hi > s_lo:
                vol[i - i0] += v * (s_hi - s_lo) / span
    total = sum(vol)
    if total <= 0:
        return None
    poc = max(range(n), key=lambda j: vol[j])
    lo_j = hi_j = poc
    acc, target = vol[poc], 0.7 * total
    while acc < target:                      # 从 POC 往两边扩，每次并入量更大的那一侧
        up = vol[hi_j + 1] if hi_j + 1 < n else -1.0
        dn = vol[lo_j - 1] if lo_j - 1 >= 0 else -1.0
        if up < 0 and dn < 0:
            break
        if up >= dn:
            hi_j += 1; acc += up
        else:
            lo_j -= 1; acc += dn
    nz = [x for x in vol if x > 0]
    mean_nz = sum(nz) / len(nz)
    hvn = [j for j in range(n)
           if vol[j] >= HVN_MIN_RATIO * mean_nz
           and vol[j] >= (vol[j - 1] if j > 0 else 0.0)
           and vol[j] >= (vol[j + 1] if j + 1 < n else 0.0)]
    hvn.sort(key=lambda j: -vol[j])
    return {
        "bin": vb,
        "rows": [[i0 + j, vol[j]] for j in range(n) if vol[j] > 0],
        "poc": round((i0 + poc + 0.5) * vb, 8),
        "val": round((i0 + lo_j) * vb, 8),
        "vah": round((i0 + hi_j + 1) * vb, 8),
        "hours": hours,
        "_total": total, "total": total, "method": "estimated",
        "_hvn": [(i0 + j, vol[j] / total * 100) for j in hvn[:8]],
    }



def from_trades(trades, bin_size: float) -> dict:
    """Aggregate actual (price, quantity) fills; bin is coarsened for wide ranges."""
    if not math.isfinite(bin_size) or bin_size < 1e-10:
        return {}
    bars = [(p, p, q) for p, q in trades if math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0]
    profile = vp_calc(bars, bin_size, None)
    if not profile:
        return {}
    return {**profile, 'method': 'trade'}


def dynamic_profile(bars, price, atr, step=None, seconds=60) -> dict:
    """Closed (high, low, volume, close) bars in time order, up to 72h.

    Compare adjacent, equally long profiles (at most 24h each) on one grid.
    Test the final two closes against an independent pre-breakout profile.
    """
    bars = bars[-max(1, 72 * 3600 // seconds):]
    n = min((len(bars) - 2) // 2, 86400 // seconds)
    if n < 4 or any(not all(map(math.isfinite, (h, l, v, c))) or not (0 < l <= c <= h and v >= 0)
                    for h, l, v, c in bars):
        return {}
    price = float(price) if price is not None else bars[-1][3]
    if not math.isfinite(price) or price <= 0:
        return {}
    atr = float(atr) if atr is not None and math.isfinite(atr) and atr > 0 else None
    step = step or nice_bin(bars[-3][3])
    # No current high, low or volume can change the reference VA, even via bin sizing.
    frozen = vp_calc(bars[-n-2:-2], step, n * seconds / 3600)
    grid = vp_calc(bars[-2*n:], step)
    if not frozen or not grid:
        return {}
    prior = vp_calc(bars[-2*n:-n], grid['bin'])
    current = vp_calc(bars[-n:], grid['bin'])
    if not prior or not current:
        return {}
    keys = ('poc', 'vah', 'val')
    out = {key: current[key] for key in keys}
    for key in keys:
        out[f'distance_{key}_atr'] = round((price - current[key]) / atr, 4) if atr else None
    changes = {k: current[k] - prior[k] for k in keys}
    poc = 'up' if changes['poc'] > 0 else 'down' if changes['poc'] < 0 else 'flat'
    a, b = changes['val'], changes['vah']
    shift = ('up' if min(a,b) > 0 else 'down' if max(a,b) < 0 else
             'flat' if a == b == 0 else 'mixed')
    location = 'above_vah' if price > current['vah'] else 'below_val' if price < current['val'] else 'inside_va'
    lo, hi = frozen['val'], frozen['vah']
    before, first, last = (row[3] for row in bars[-3:])
    event = 'none'
    if lo <= before <= hi:
        if first > hi:
            event = 'accept_above' if last > hi else 'reject_above' if last >= lo else 'none'
        elif first < lo:
            event = 'accept_below' if last < lo else 'reject_below' if last <= hi else 'none'
    out.update(method='estimated', bin=current['bin'], bar_seconds=seconds, window_bars=n,
               previous={k: prior[k] for k in keys}, frozen_val=lo, frozen_vah=hi,
               location=location, poc_migration=poc, value_area_shift=shift, event=event)
    distances = '/'.join(str(out[f'distance_{k}_atr']) for k in keys) if atr else '不可用'
    out['text'] = (f"VP估算({n}×{seconds}s已收盘K线，量沿高低价均摊)：POC/VAH/VAL "
                   f"{out['poc']:g}/{out['vah']:g}/{out['val']:g}，现价减各位(ATR) {distances}；"
                   f"环比POC {poc}，价值区 {shift}；末两收盘对冻结区[{lo:g},{hi:g}]：{event}")
    return out


def from_frame(df) -> dict:
    """Pass only bars closed as of replay time; numeric time is Unix seconds."""
    volume = 'volume' if 'volume' in df else 'tick_volume'
    cols = ['high', 'low', volume, 'close']
    if len(df) < 10 or any(k not in df for k in cols):
        return {}
    df = df.tail(4320)
    seconds = 900
    if 'time' in df:
        gaps = df['time'].diff().dropna()
        if gaps.empty:
            return {}
        delta = gaps.mode().iloc[0]
        seconds = int(delta.total_seconds() if hasattr(delta, 'total_seconds') else delta)
        if seconds <= 0 or (gaps <= delta * 0).any():
            return {}
        for i, gap in enumerate(reversed(gaps.tolist())):
            if gap != delta:
                df = df.tail(i + 1)
                break
    bars = [tuple(map(float, row)) for row in df[cols].itertuples(index=False, name=None)]
    return dynamic_profile(bars, None, df['atr'].iloc[-1] if 'atr' in df else None, seconds=seconds)
