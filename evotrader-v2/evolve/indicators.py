# -*- coding: utf-8 -*-
"""纯 Python 技术指标（无 numpy/pandas 依赖）。

全部只使用「当日及之前」的数据，回测中不存在未来函数。
函数返回与输入等长的 list，预热期不足的值为 None。
"""
from __future__ import annotations

from typing import Sequence


def ema(values: Sequence[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if n <= 0 or len(values) < n:
        return out
    alpha = 2.0 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = alpha * values[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def sma(values: Sequence[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if n <= 0:
        return out
    window = 0.0
    for i, v in enumerate(values):
        window += v
        if i >= n:
            window -= values[i - n]
        if i >= n - 1:
            out[i] = window / n
    return out


def rsi(values: Sequence[float], n: int) -> list[float | None]:
    """Wilder RSI。"""
    out: list[float | None] = [None] * len(values)
    if len(values) <= n:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, n + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(n + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (n - 1) + max(d, 0.0)) / n
        al = (al * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
        n: int) -> list[float | None]:
    """Wilder ATR。"""
    size = len(closes)
    out: list[float | None] = [None] * size
    if size <= n:
        return out
    trs = [0.0] * size
    for i in range(1, size):
        trs[i] = max(highs[i] - lows[i],
                     abs(highs[i] - closes[i - 1]),
                     abs(lows[i] - closes[i - 1]))
    prev = sum(trs[1:n + 1]) / n
    out[n] = prev
    for i in range(n + 1, size):
        prev = (prev * (n - 1) + trs[i]) / n
        out[i] = prev
    return out


def rolling_max(values: Sequence[float], n: int) -> list[float | None]:
    """过去 n 根（不含当前）的最高值，用于突破判断时避免自引用。"""
    out: list[float | None] = [None] * len(values)
    for i in range(len(values)):
        if i < n:
            continue
        out[i] = max(values[i - n:i])
    return out


def rolling_min(values: Sequence[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(len(values)):
        if i < n:
            continue
        out[i] = min(values[i - n:i])
    return out


def macd(values: Sequence[float], fast: int, slow: int,
         signal: int) -> tuple[list[float | None], list[float | None]]:
    """返回 (MACD 线, 信号线)。"""
    ef = ema(values, fast)
    es = ema(values, slow)
    line: list[float | None] = [
        (ef[i] - es[i]) if ef[i] is not None and es[i] is not None else None
        for i in range(len(values))
    ]
    valid = [v for v in line if v is not None]
    sig_valid = ema(valid, signal)
    sig: list[float | None] = [None] * len(values)
    j = 0
    for i, v in enumerate(line):
        if v is not None:
            sig[i] = sig_valid[j]
            j += 1
    return line, sig
