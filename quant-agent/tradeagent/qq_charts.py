# -*- coding: utf-8 -*-
"""QQ 富媒体图文合一图表：暗色策略看板长图 + 7 日净值曲线。

与 ``charts.py`` 分离，专供 QQ 机器人 ``qqbot-media://`` 嵌入：
  - ``strategy_dashboard_png()``：前 5 名高盈亏比进化策略的暗色金融看板长图
  - ``equity_curve_png()``：7 日净值曲线 PNG（顶部嵌卡片用）

所有图均用 matplotlib Agg 后端，无显示环境也能画；未安装 matplotlib
时返回 None，调用方自动降级纯文本 Markdown 卡片。
"""
from __future__ import annotations

import io
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

# 暗色金融主题
BG = "#12141c"
PANEL = "#1a1e2a"
FG = "#e8eaf2"
MUTED = "#8a90a8"
UP = "#e5484d"      # 涨（中国习惯：红）
DOWN = "#3dd68c"    # 跌（绿）
ACCENT = "#4f8ff7"
GOLD = "#f2b33d"


def _mpl():
    try:
        import matplotlib  # noqa: PLC0415
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt  # noqa: PLC0415
        _setup_cjk_font(matplotlib)
        return matplotlib, plt
    except Exception as exc:  # noqa: BLE001
        log.warning("matplotlib 不可用，暗色看板降级为文本：%s", exc)
        return None, None


def _setup_cjk_font(mpl) -> None:
    """配置中文字体（服务器常见字体；缺字体不致命，仅方块）。"""
    try:
        from matplotlib import font_manager  # noqa: PLC0415
        candidates = ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei",
                      "Source Han Sans SC", "PingFang SC", "Microsoft YaHei",
                      "SimHei", "DejaVu Sans"]
        installed = {f.name for f in font_manager.fontManager.ttflist}
        for name in candidates:
            if name in installed:
                mpl.rcParams["font.sans-serif"] = [name, "DejaVu Sans"]
                break
        else:
            mpl.rcParams["font.sans-serif"] = ["DejaVu Sans"]
        mpl.rcParams["axes.unicode_minus"] = False
    except Exception:  # noqa: BLE001
        pass


def _style(plt, mpl) -> None:
    mpl.rcParams.update({
        "figure.facecolor": BG, "axes.facecolor": PANEL,
        "savefig.facecolor": BG, "text.color": FG,
        "axes.labelcolor": FG, "xtick.color": MUTED, "ytick.color": MUTED,
        "axes.edgecolor": "#2a2f42", "axes.grid": True,
        "grid.color": "#252a3a", "grid.alpha": 0.5,
        "font.size": 9,
    })


def strategy_dashboard_png(strategies: list[dict], *, top_n: int = 5) -> bytes | None:
    """生成前 N 名高盈亏比进化策略的暗色金融看板长图。

    strategies 为 evo_registry 格式条目（含 metrics.win_rate/payoff_ratio/avg_return）。
    返回 PNG 字节流；失败/空返回 None（调用方降级文本）。
    """
    mpl, plt = _mpl()
    if mpl is None:
        return None
    scored = sorted(
        strategies,
        key=lambda i: float((i.get("metrics") or {}).get("payoff_ratio")
                            or (i.get("metrics") or {}).get("payoff") or 0),
        reverse=True,
    )[:top_n]
    if not scored:
        return None
    _style(plt, mpl)
    n = len(scored)
    row_h = 1.15
    fig_h = 0.9 + n * row_h
    fig, ax = plt.subplots(figsize=(6.4, max(3.6, fig_h)), dpi=120)
    ax.set_facecolor(PANEL)
    ax.set_xlim(0, 100)
    ax.set_ylim(-0.5, n - 0.5)
    ax.axis("off")
    ax.set_title("🧬 进化策略看板 · 高盈亏比 TOP{}".format(n),
                 color=FG, fontsize=13, fontweight="bold", pad=12, loc="left")
    ax.text(100, n - 0.1, "EvoTrader v2 · {}".format(time.strftime("%m-%d %H:%M")),
            color=MUTED, fontsize=7, ha="right", va="top")

    for idx, it in enumerate(scored):
        m = it.get("metrics") or {}
        payoff = float(m.get("payoff_ratio") or m.get("payoff") or 0)
        win = float(m.get("win_rate") or 0) * 100
        avg_ret = float(m.get("avg_return_pct") or m.get("avg_return") or 0)
        sharpe = float(m.get("sharpe") or 0)
        name = str(it.get("name") or "?").replace("_", " ")[:22]
        y = n - 1 - idx
        # 名称
        ax.text(1, y + 0.28, name, color=FG, fontsize=9.5, fontweight="bold", va="center")
        # 盈亏比条形（背景）
        bar_w = min(60, max(4, payoff * 8))
        ax.barh(y, 100, height=0.32, color="#1e2334", edgecolor="none")
        ax.barh(y, bar_w, height=0.32, color=UP if payoff >= 1 else DOWN,
                alpha=0.9, edgecolor="none")
        ax.text(bar_w + 2, y, f"{payoff:.2f}x", color=GOLD, fontsize=10,
                fontweight="bold", va="center")
        # 指标
        ax.text(68, y, f"胜率 {win:.1f}%", color=FG, fontsize=8.5, va="center", ha="right")
        ax.text(80, y, f"Sharpe {sharpe:.2f}", color=MUTED, fontsize=8, va="center", ha="right")
        ax.text(94, y, f"均收 {avg_ret:+.1f}%", color=DOWN if avg_ret >= 0 else UP,
                fontsize=8.5, va="center", ha="right")
        # 分隔线
        ax.axhline(y - 0.42, color="#252a3a", linewidth=0.6)

    ax.text(1, -0.35, "样本外 + 模拟盘实测 · 晋升实盘需人工 4 位确认码",
            color=MUTED, fontsize=7.5, va="bottom")
    fig.tight_layout(pad=0.6)
    buf = io.BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=120, facecolor=BG,
                    bbox_inches="tight")
    except Exception as exc:  # noqa: BLE001
        log.warning("暗色看板生成失败：%s", exc)
        return None
    finally:
        plt.close(fig)
    return buf.getvalue()


def equity_curve_png(history: list[dict], *, days: int = 7,
                     title: str = "7 日净值曲线") -> bytes | None:
    """生成 7 日净值曲线 PNG（顶部嵌 QQ 卡片）。失败返回 None。"""
    mpl, plt = _mpl()
    if mpl is None:
        return None
    hist = [h for h in (history or []) if h.get("v") is not None]
    if len(hist) < 2:
        return None
    _style(plt, mpl)
    fig, ax = plt.subplots(figsize=(6.4, 3.2), dpi=120)
    ax.set_facecolor(PANEL)
    ts = [float(h.get("t") or 0) for h in hist]
    vals = [float(h.get("v") or 0) for h in hist]
    color = UP if vals[-1] >= vals[0] else DOWN
    ax.plot(range(len(vals)), vals, color=color, linewidth=2.0)
    ax.fill_between(range(len(vals)), vals, min(vals) * 0.99, color=color, alpha=0.12)
    ax.set_title(title, color=FG, fontsize=12, fontweight="bold", loc="left", pad=8)
    ax.set_xticks(range(0, len(vals), max(1, len(vals) // 6)))
    ax.tick_params(labelsize=7)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.set_ylabel("USDT", color=MUTED, fontsize=8)
    ax.grid(True, color="#252a3a", alpha=0.5)
    fig.tight_layout(pad=0.5)
    buf = io.BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=120, facecolor=BG,
                    bbox_inches="tight")
    except Exception as exc:  # noqa: BLE001
        log.warning("净值曲线生成失败：%s", exc)
        return None
    finally:
        plt.close(fig)
    return buf.getvalue()
