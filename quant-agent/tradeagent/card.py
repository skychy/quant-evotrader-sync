# -*- coding: utf-8 -*-
"""WEEX 官方分享图风格交易盈亏卡片绘制。

平仓后生成一张竖版黑底图片卡片，复刻 WEEX App「分享收益」版式：
  顶部  黄色 WEEX 字标；下方 标的 + 永续；再下 方向 | 杠杆
  中部  大号盈亏百分比（绿涨/红跌） + 盈亏金额（+X.XX USDT）
  底部  三行：开仓价格 / 标记价格 / 分享于 <MM/DD HH:MM:SS>
  装饰  右侧深灰折线山形（近似官方背景插画）
  页脚  右下角小字：槽位 · 策略 · 平仓原因

用 Pillow 离屏渲染，不依赖 GUI。产物为 PNG 字节流，供 QQ 富媒体上传。
字体在 Linux 容器 / Windows 宿主自动探测，优先 Noto CJK / 微软雅黑。
"""
from __future__ import annotations

import io
import os
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# ----------------------------------------------------------------- 配色
BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GRAY_LABEL = (150, 155, 160)      # 标签灰
GRAY_VALUE = (235, 238, 240)      # 数值近白
GRAY_DECO = (28, 30, 33)          # 装饰深灰
GRAY_DECO2 = (38, 41, 45)
PROFIT_GREEN = (52, 199, 123)     # 盈利绿（WEEX 官方绿）
LOSS_RED = (235, 64, 52)          # 亏损红（WEEX 官方红）
NEUTRAL_BLUE = (96, 165, 250)     # 中性蓝（盈亏 0）
WEEX_YELLOW = (245, 184, 0)       # WEEX 字标黄

W, H = 1080, 1440

# 字体候选：Linux 容器（Debian/Noto/wqy）与 Windows 宿主（微软雅黑）双路径。
_FONT_CANDIDATES = [
    # Linux（容器）
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    # Windows（宿主，仅本地生成示例用）
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]

_font_cache: dict[str, ImageFont.FreeTypeFont] = {}
_font_path: str | None = None


def _find_font() -> str | None:
    global _font_path
    if _font_path:
        return _font_path
    for cand in _FONT_CANDIDATES:
        p = Path(cand)
        if p.is_file():
            _font_path = str(p)
            return _font_path
    return None


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = f"{size}:{bold}"
    if key in _font_cache:
        return _font_cache[key]
    path = _find_font()
    if path is None:
        f = ImageFont.load_default(size=size)
    else:
        try:
            f = ImageFont.truetype(path, size=size)
        except OSError:
            f = ImageFont.load_default(size=size)
    _font_cache[key] = f
    return f


# ----------------------------------------------------------------- 装饰
def _draw_deco(draw: ImageDraw.ImageDraw) -> None:
    """右侧深灰折线山形装饰，近似官方背景插画的抽象折线。"""
    ridges = [
        (620, 300, 840, 160, 1080, 330, (22, 24, 28)),
        (680, 560, 900, 420, 1080, 590, (30, 33, 37)),
        (740, 820, 960, 680, 1080, 850, (40, 44, 48)),
        (800, 1080, 1000, 940, 1080, 1110, (50, 54, 58)),
    ]
    for x0, y0, xp, yp, x1, y1, color in ridges:
        draw.line([(x0, y0), (xp, yp), (x1, y1)], fill=color, width=52, joint="curve")


def _draw_logo(draw: ImageDraw.ImageDraw) -> None:
    """左上角 WEEX 字标：黄色菱形 + WEEX 文字。"""
    cx, cy, r = 118, 118, 34
    # 菱形（斜 45°）
    pts = [(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)]
    draw.polygon(pts, outline=WEEX_YELLOW, width=8)
    # 内部小菱形
    r2 = 14
    pts2 = [(cx, cy - r2), (cx + r2, cy), (cx, cy + r2), (cx - r2, cy)]
    draw.polygon(pts2, outline=WEEX_YELLOW, width=5)
    # WEEX 文字
    f = _font(52, bold=True)
    draw.text((cx + r + 28, cy), "WEEX", font=f, fill=WEEX_YELLOW, anchor="lm")


def _fmt_price(v: float) -> str:
    """价格格式：>=1000 保留 2 位，>=1 保留 3 位，<1 保留 6 位。"""
    if v is None:
        return "—"
    av = abs(v)
    if av >= 1000:
        return f"{v:,.2f}"
    if av >= 1:
        return f"{v:,.3f}"
    return f"{v:.6f}"


def _fmt_amount(v: float) -> str:
    if v is None:
        return "+0.00"
    return f"{v:+,.2f}"


def _pct_color(v: float) -> tuple[int, int, int]:
    if v > 0:
        return PROFIT_GREEN
    if v < 0:
        return LOSS_RED
    return NEUTRAL_BLUE


def _text(draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str,
          font: ImageFont.FreeTypeFont, fill: tuple[int, int, int],
          *, anchor: str = "la") -> None:
    draw.text(xy, text, font=font, fill=fill, anchor=anchor)


def render_card(rec: dict[str, Any]) -> bytes:
    """把一笔平仓记录画成官方分享图风格卡片 PNG 字节流。

    rec 字段（与 tradelog.build_close 输出一致）：
      symbol, side(long/short), entry, exit, leverage, pnl, fee, pnl_net,
      pnl_pct, r_multiple, reason, source, hold_sec, slot, strategy, closed_at
    缺少字段时给占位，绝不抛异常（推送失败不能影响交易主流程）。
    """
    img = Image.new("RGB", (W, H), BLACK)
    draw = ImageDraw.Draw(img)
    _draw_deco(draw)
    _draw_logo(draw)

    # ---------- 数据 ----------
    raw_symbol = str(rec.get("symbol") or "—")
    base = raw_symbol.replace("/", "").split(":")[0].upper()
    side = str(rec.get("side") or rec.get("position_side") or "").lower()
    side_txt = "做多" if side == "long" else ("做空" if side == "short" else "—")
    lev = int(rec.get("leverage") or 0) or 1

    entry = float(rec.get("entry") or 0)
    exit_px = float(rec.get("exit") or entry)
    qty = abs(float(rec.get("qty") or 0))

    pnl_net = float(rec.get("pnl_net") or 0)
    fee = float(rec.get("fee") or 0)
    pnl_pct = float(rec.get("pnl_pct") or 0)
    r_mul = float(rec.get("r_multiple") or 0)
    hold_sec = int(rec.get("hold_sec") or 0)
    closed_at = int(rec.get("closed_at") or 0)

    reason = str(rec.get("reason_label") or "")
    if not reason:
        try:
            from .tradelog import close_label
            reason = close_label(str(rec.get("reason") or ""), str(rec.get("source") or ""))
        except Exception:  # noqa: BLE001
            reason = str(rec.get("reason") or "")
    strategy = str(rec.get("strategy") or "")

    # 盈亏百分比：优先 pnl_pct（相对保证金），否则按价格估算
    if pnl_pct == 0 and entry > 0 and lev > 0:
        sign = 1.0 if side == "long" else -1.0
        pnl_pct = (exit_px - entry) / entry * sign * lev * 100.0
    color = _pct_color(pnl_net)

    # ---------- 顶部：标的 + 永续 ----------
    f_title = _font(72, bold=True)
    f_side = _font(48)
    f_gray = _font(48)

    y_sym = 320
    _text(draw, (84, y_sym), base, f_title, WHITE, anchor="lm")
    w_title = draw.textlength(base, font=f_title)
    _text(draw, (84 + w_title + 24, y_sym + 6), "永续", f_title, WHITE, anchor="lm")

    # ---------- 方向 | 杠杆 ----------
    side_color = PROFIT_GREEN if side == "long" else LOSS_RED
    y_side = 420
    _text(draw, (88, y_side), side_txt, f_side, side_color, anchor="lm")
    w_side = draw.textlength(side_txt, font=f_side)
    _text(draw, (88 + w_side + 28, y_side + 4), "|", f_gray, GRAY_LABEL, anchor="lm")
    w_pipe = draw.textlength("|", font=f_gray)
    _text(draw, (88 + w_side + 28 + w_pipe + 28, y_side + 4), f"{lev}x",
          f_gray, GRAY_VALUE, anchor="lm")

    # ---------- 中部：大号百分比 ----------
    pct_txt = f"{pnl_pct:+.2f}%"
    f_pct = _font(168, bold=True)
    _text(draw, (84, 620), pct_txt, f_pct, color, anchor="lm")

    # 盈亏金额（官方用 +X.XX USDT）
    amount_txt = f"{_fmt_amount(pnl_net)} USDT"
    f_money = _font(60, bold=True)
    _text(draw, (88, 768), amount_txt, f_money, color, anchor="lm")

    # 辅助信息：R 倍数 + 持仓时长（小字灰）
    aux = []
    if r_mul:
        aux.append(f"{r_mul:+.2f}R")
    if hold_sec > 0:
        d, rem = divmod(int(hold_sec), 86400)
        h, rem = divmod(rem, 3600)
        m = rem // 60
        if d:
            dur = f"{d}天{h}小时"
        elif h:
            dur = f"{h}小时{m}分"
        else:
            dur = f"{max(1, m)}分"
        aux.append(f"持仓 {dur}")
    if aux:
        f_aux = _font(34)
        _text(draw, (90, 844), " · ".join(aux), f_aux, GRAY_LABEL, anchor="lm")

    # ---------- 底部：开仓价格 / 标记价格 / 分享于 ----------
    f_label = _font(40)
    f_val = _font(56, bold=True)
    x_lab, x_val = 88, 320

    rows = [
        ("开仓价格", _fmt_price(entry)),
        ("标记价格", _fmt_price(exit_px)),
    ]
    if closed_at:
        rows.append(("分享于", time.strftime("%m/%d %H:%M:%S", time.localtime(closed_at))))

    y = 1010
    for label, value in rows:
        _text(draw, (x_lab, y), label, f_label, GRAY_LABEL, anchor="lm")
        _text(draw, (x_val, y), value, f_val, GRAY_VALUE, anchor="lm")
        y += 118

    # ---------- 页脚：槽位/策略/原因 ----------
    foot = " · ".join(x for x in [str(rec.get("slot") or ""), strategy, reason] if x)
    if foot:
        f_foot = _font(30)
        _text(draw, (W - 84, H - 56), foot, f_foot, GRAY_LABEL, anchor="rm")

    # ---------- 导出 PNG ----------
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_to_file(rec: dict[str, Any], path: str | os.PathLike) -> str:
    """调试/示例用：渲染到文件，返回路径。"""
    data = render_card(rec)
    p = Path(path)
    p.write_bytes(data)
    return str(p)


# ----------------------------------------------------------------- 自测
if __name__ == "__main__":
    sample = {
        "symbol": "SOL/USDT:USDT",
        "side": "short",
        "qty": 121.2,
        "entry": 63.94,
        "exit": 57.59,
        "leverage": 5,
        "pnl": 769.62,
        "fee": 7.364718,
        "pnl_net": 762.255282,
        "pnl_pct": 49.18,
        "r_multiple": 3.927,
        "reason_label": "策略自动平仓",
        "reason": "manual",
        "source": "reconcile",
        "hold_sec": 22363,
        "closed_at": 1796428919,
        "slot": "break-sol",
        "strategy": "donchian_break",
    }
    out = render_to_file(sample, "data/demo/card_weex_style.png")
    print("WROTE", out, len(open(out, "rb").read()), "bytes")
