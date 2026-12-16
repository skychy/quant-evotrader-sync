# -*- coding: utf-8 -*-
"""QQ 指令用的图表生成：最近 N 天权益曲线 + 盈亏分布 PNG。

matplotlib 采用 Agg 后端（无显示环境也能画）。未安装 matplotlib 时
返回 None，调用方降级为纯文本，确保指令不报错。
"""
from __future__ import annotations

import io
import logging

log = logging.getLogger("tradeagent.charts")


def _mpl():
    try:
        import matplotlib  # noqa: PLC0415
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # noqa: PLC0415
        return plt
    except Exception as exc:  # noqa: BLE001
        log.warning("matplotlib 不可用，净值图降级为文本：%s", exc)
        return None


def equity_chart_png(history: list, *, days: int = 7,
                     title: str = "Equity (7d)") -> bytes | None:
    """画最近 days 天的权益曲线 + 每笔盈亏分布，返回 PNG 字节。

    history: [{"ts": epoch秒, "equity": float}, ...] 或 [[ts, equity], ...]
    """
    plt = _mpl()
    if plt is None:
        return None
    import time as _t  # noqa: PLC0415

    pts: list[tuple[float, float]] = []
    for row in history or []:
        try:
            if isinstance(row, dict):
                # engine 存的是 {"t": 秒, "v": 权益}；也兼容 {"ts","equity"}
                ts = row.get("t", row.get("ts"))
                v = row.get("v", row.get("equity"))
                pts.append((float(ts or 0), float(v or 0)))
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                pts.append((float(row[0]), float(row[1])))
        except (TypeError, ValueError):
            continue
    if len(pts) < 2:
        return None

    cutoff = _t.time() - days * 86400
    pts = [p for p in pts if p[0] >= cutoff]
    if len(pts) < 2:
        return None

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    fig, ax = plt.subplots(figsize=(7.2, 3.6), dpi=110)
    ax.plot(xs, ys, color="#c62828", linewidth=1.6)
    ax.fill_between(xs, ys, min(ys), color="#c62828", alpha=0.08)
    ax.set_title(title)
    ax.set_ylabel("USDT")
    ax.grid(alpha=0.25)
    fig.autofmt_xdate()
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def pnl_hist_png(pnls: list[float], *, title: str = "P&L distribution") -> bytes | None:
    """每笔净盈亏分布直方图（红涨绿跌）。"""
    plt = _mpl()
    if plt is None or not pnls:
        return None
    fig, ax = plt.subplots(figsize=(7.2, 3.0), dpi=110)
    pos = [p for p in pnls if p >= 0]
    neg = [p for p in pnls if p < 0]
    if pos:
        ax.hist(pos, bins=12, color="#c62828", alpha=0.75)
    if neg:
        ax.hist(neg, bins=12, color="#2e7d32", alpha=0.75)
    ax.axvline(0, color="#666", linewidth=0.8)
    ax.set_title(title)
    ax.set_xlabel("USDT")
    ax.grid(alpha=0.25)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()
