"""数据加载：M15 K 线 + tick。时间对齐、tick 价格还原。"""
from __future__ import annotations
import functools
import os
import numpy as np
import pandas as pd
from . import config as C

# 实盘钩子：设为 callable(m15_close_time_s, n) -> DataFrame 时，
# h1_closed_before 改从它取 H1（例如币安实时 K 线）。回测时保持 None。
H1_PROVIDER = None


def replay_market():
    source = os.getenv('TRADER_REPLAY_SOURCE')
    symbol = os.getenv('TRADER_REPLAY_SYMBOL')
    if not source and not symbol:
        return None
    if source not in ('binance_spot', 'binance') or not symbol:
        raise ValueError('回放需同时配置 TRADER_REPLAY_SOURCE (binance_spot/binance) 和 TRADER_REPLAY_SYMBOL')
    return source, symbol.upper()


def _history(interval, path):
    market = replay_market()
    if not market:
        return pd.read_parquet(path)
    from microstructure.replay import load_bars
    df = load_bars(*market, interval)
    if df.empty:
        raise ValueError(f'{market} 缺少 {interval} 历史行情，请先导入')
    return df


@functools.lru_cache(maxsize=1)
def load_m15() -> pd.DataFrame:
    """加载 M15，按时间升序。time 为秒级 Unix。附带 ATR 与 EMA20。"""
    df = _history('15m', C.M15_PATH)
    df = df[["time", "open", "high", "low", "close", "tick_volume"]].copy()
    df = df.sort_values("time").reset_index(drop=True)
    df["atr"] = _atr(df, C.ATR_PERIOD)
    df["ema20"] = _ema(df["close"], 20)
    return df


def _ema(close: pd.Series, n: int) -> pd.Series:
    """EMA。递推只依赖过去的收盘价，无未来函数。
    第 i 根的值只用到 close[0..i]。"""
    return close.ewm(span=n, adjust=False, min_periods=n).mean()


@functools.lru_cache(maxsize=1)
def load_h1() -> pd.DataFrame:
    """加载 H1 大周期，升序。time 为秒级 Unix(该根开盘时间)。附带 ATR 与 EMA20。
    H1 每根覆盖 3600 秒，收盘时间 = time + 3600。"""
    df = _history('1h', C.H1_PATH)
    df = df[["time", "open", "high", "low", "close", "tick_volume"]].copy()
    df = df.sort_values("time").reset_index(drop=True)
    df["atr"] = _atr(df, C.ATR_PERIOD)
    df["ema20"] = _ema(df["close"], 20)
    df["close_time"] = df["time"] + 3600   # 该根 H1 收盘的秒级时间
    return df


def h1_closed_before(m15_time_s: int, n: int | None = None) -> pd.DataFrame:
    """取在给定 M15 时间点之前"已经完整收盘"的 H1，最近 n 根。
    防未来函数：只要 close_time <= m15_time_s 的 H1（当前还在走的那根 H1 不给）。
    m15_time_s 用该 M15 根的收盘时间(time+900)判断。
    实盘时设置 H1_PROVIDER 钩子，改从实时行情取。"""
    if H1_PROVIDER is not None:
        return H1_PROVIDER(m15_time_s, n)
    h = load_h1()
    closed = h[h["close_time"] <= m15_time_s]
    if n:
        closed = closed.tail(n)
    return closed.reset_index(drop=True)


def _atr(df: pd.DataFrame, n: int) -> pd.Series:
    """Wilder ATR。"""
    h, l, c = df["high"], df["low"], df["close"]
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def is_train(ts: int) -> bool:
    return ts < C.TRAIN_END


def is_test(ts: int) -> bool:
    return ts >= C.TEST_START


# ---------- tick ----------

def _tick_path(year: int, month: int):
    return C.TICK_DIR / f"XAUUSD_{year:04d}{month:02d}.parquet"


@functools.lru_cache(maxsize=12)
def _load_tick_month(year: int, month: int) -> pd.DataFrame | None:
    """加载某月 tick，价格已除以 scale。ms 为毫秒级。缺文件返回 None。"""
    p = _tick_path(year, month)
    if not p.exists():
        return None
    t = pd.read_parquet(p)
    t = t.sort_values("ms").reset_index(drop=True)
    t["bid"] = t["bid_p"] / C.TICK_PRICE_SCALE
    t["ask"] = t["ask_p"] / C.TICK_PRICE_SCALE
    return t[["ms", "bid", "ask"]]


def ticks_in_bar(bar_time_s: int, bar_seconds: int = 900) -> pd.DataFrame | None:
    """取某根 M15 K 线覆盖时间段内的 tick。bar_time_s 是该根的开盘秒级时间。
    返回 None 表示该段无 tick（成交只能退回用 K 线 OHLC）。"""
    import datetime as dt
    if replay_market():  # 绝不能用本地黄金 tick 判定币安成交顺序
        return None
    start_ms = bar_time_s * 1000
    end_ms = (bar_time_s + bar_seconds) * 1000
    d = dt.datetime.fromtimestamp(bar_time_s, tz=dt.timezone.utc)
    frames = []
    for y, m in {(d.year, d.month), ((d + dt.timedelta(seconds=bar_seconds)).year,
                                     (d + dt.timedelta(seconds=bar_seconds)).month)}:
        tm = _load_tick_month(y, m)
        if tm is not None:
            frames.append(tm)
    if not frames:
        return None
    t = pd.concat(frames).drop_duplicates("ms").sort_values("ms")
    seg = t[(t["ms"] >= start_ms) & (t["ms"] < end_ms)]
    return seg if len(seg) else None


if __name__ == "__main__":
    df = load_m15()
    print("M15 根数:", len(df))
    print("时间范围:", df["time"].iloc[0], "->", df["time"].iloc[-1])
    print("ATR 有效起点:", df["atr"].first_valid_index())
    print(df.tail(3).to_string())
    # 抽一根训练期的 K 线试 tick
    row = df[df["time"].apply(is_train)].iloc[-1]
    seg = ticks_in_bar(int(row["time"]))
    print("该根 tick 数:", 0 if seg is None else len(seg))
