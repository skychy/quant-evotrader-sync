# -*- coding: utf-8 -*-
"""基因中文原理翻译器（Rule-Based Strategy Explainer）。

LLM 未生成策略中文说明时（主备大模型双双失效 / 熔断冷却 / 纯本地模式），
本模块**纯本地规则解析基因**，输出结构清晰的中文策略原理解析与风险提示，
供 Web 前端（8777 进化控制台 / 8788 策略库）与 QQ 机器人推送卡片直接展示。

零依赖、零网络、零 LLM：只读 gene 的 entry/direction/exit/sizing 字段。
"""
from __future__ import annotations

# 入场类型中文原理
ENTRY_EXPLAIN: dict[str, dict[str, str]] = {
    "ema_cross": {
        "name": "EMA 双均线交叉",
        "principle": "快慢 EMA 金叉做多、死叉做空，捕捉趋势启动与反转。",
        "market": "趋势",
    },
    "rsi_reversion": {
        "name": "RSI 均值回归",
        "principle": "RSI 低于下轨视为超卖逢低吸纳，高于上轨视为超买逢高抛出。",
        "market": "震荡",
    },
    "donchian_break": {
        "name": "唐奇安通道突破",
        "principle": "价格突破 N 周期最高价做多、跌破最低价做空，追随价格新高新低。",
        "market": "突破",
    },
    "macd_cross": {
        "name": "MACD 柱线交叉",
        "principle": "MACD 快慢线与信号线交叉，结合柱线斜率确认动能方向。",
        "market": "趋势",
    },
    "atr_trend": {
        "name": "ATR 趋势跟踪",
        "principle": "价格站上长期 EMA 且波动率（ATR）放大时顺势进场。",
        "market": "趋势",
    },
}

DIRECTION_CN = {"both": "双向", "long": "仅做多", "short": "仅做空"}


def _risk_pct(risk: float) -> str:
    return f"{risk * 100:.2f}%"


def explain_gene_offline(gene: dict) -> dict:
    """纯本地规则生成基因中文原理解析。

    返回 {
      "summary": 一句话摘要,
      "market": 适用行情,
      "principle": 入场原理,
      "entry_detail": 入场参数中文,
      "exit_detail": 出场风控中文,
      "risk_rule": 仓位风控中文,
      "warnings": 风险提示列表,
    }
    """
    entry = gene.get("entry") or {}
    etype = str(entry.get("type") or "")
    params = dict(entry.get("params") or {})
    exit_cfg = dict(gene.get("exit") or {})
    sizing = dict(gene.get("sizing") or {})
    direction = DIRECTION_CN.get(str(gene.get("direction") or "both"), "双向")
    info = ENTRY_EXPLAIN.get(etype)

    # ── 入场参数中文 ──
    entry_detail = _entry_detail(etype, params)

    # ── 出场风控中文 ──
    sl = float(exit_cfg.get("sl_pct") or 0)
    tp = float(exit_cfg.get("tp_pct") or 0)
    trail = float(exit_cfg.get("trail_pct") or 0)
    hold = int(exit_cfg.get("max_hold_bars") or 0)
    be = float(exit_cfg.get("be_at_r") or 0)
    partial = float(exit_cfg.get("partial_close_r") or 0)
    chand = float(exit_cfg.get("chandelier_atr") or 0)
    exit_detail = (
        f"初始止损 {sl * 100:.2f}%"
        + (f"，固定止盈 {tp * 100:.2f}%" if tp > 0 else "（未设固定止盈，靠追踪离场）")
        + (f"，追踪止损 {trail * 100:.2f}%" if trail > 0 else "")
        + f"，最长持有 {hold} 根 K 线"
        + (f"，浮盈达 {be:.1f}R 上移保本" if be > 0 else "")
        + (f"，{1.5}R 时平掉 {partial * 100:.0f}% 仓位" if partial > 0 else "")
        + (f"，剩余仓位 {chand:.1f}×ATR 吊灯追踪" if chand > 0 else "")
    )

    risk = float(sizing.get("risk_pct") or 0)
    risk_rule = f"单笔风险占总权益 {_risk_pct(risk)}（以止损距离反推仓位，亏定仓）"

    # ── 风险提示 ──
    warnings: list[str] = []
    if etype == "rsi_reversion" and tp <= 0:
        warnings.append("均值回归策略未设固定止盈，需依靠追踪止损及时离场，防止回吐。")
    if trail <= 0 and tp <= 0:
        warnings.append("未启用追踪止损与固定止盈，浮盈可能全部回吐，建议开启吊灯追踪。")
    if hold <= 0:
        warnings.append("未设最长持有期，亏损单可能长期占用资金。")
    if chand <= 0:
        warnings.append("未启用吊灯追踪，强趋势单难以让利润奔跑。")
    if be > 0:
        warnings.append(f"已配置 {be:.1f}R 保本上移，可锁定浮盈、降低回吐概率。")
    if sl > 0.03:
        warnings.append("初始止损偏宽（>3%），单笔亏损绝对值较大，请留意资金承受力。")

    principle = info["principle"] if info else f"入场类型 {etype}（由遗传算法优化参数）。"
    return {
        "summary": _summary(etype, params, sl, be, chand, risk, direction),
        "market": info["market"] if info else "趋势",
        "principle": principle,
        "entry_detail": entry_detail,
        "exit_detail": exit_detail,
        "risk_rule": risk_rule,
        "direction": direction,
        "warnings": warnings,
    }


def _summary(etype: str, params: dict, sl: float, be: float,
             chand: float, risk: float, direction: str = "双向") -> str:
    name = ENTRY_EXPLAIN.get(etype, {}).get("name", etype or "未知策略")
    bits = [name, direction]
    if be > 0:
        bits.append(f"{be:.1f}R 保本")
    if chand > 0:
        bits.append(f"{chand:.1f}×ATR 吊灯追踪")
    bits.append(f"单笔风险 {_risk_pct(risk)}")
    return "；".join(bits)


def _entry_detail(etype: str, params: dict) -> str:
    """按入场类型生成参数中文描述。"""
    p = params
    if etype == "ema_cross":
        return (f"快线 EMA{int(p.get('fast', 0))} / 慢线 EMA{int(p.get('slow', 0))}；"
                "金叉做多、死叉做空。")
    if etype == "rsi_reversion":
        return (f"RSI({int(p.get('period', 0))}) 低于 {int(p.get('lo', 0))} 视为超卖低吸，"
                f"高于 {int(p.get('hi', 0))} 视为超抛高抛。")
    if etype == "donchian_break":
        return f"突破 {int(p.get('lookback', 0))} 周期通道上沿做多、下沿做空。"
    if etype == "macd_cross":
        return (f"MACD({int(p.get('fast', 0))},{int(p.get('slow', 0))},{int(p.get('signal', 0))}) "
                "柱线与信号线交叉确认方向。")
    if etype == "atr_trend":
        return (f"价格站上 EMA{int(p.get('ema', 0))} 且 ATR{int(p.get('atr_n', 0))} 放大时顺势进场。")
    items = "、".join(f"{k}={v}" for k, v in p.items())
    return f"入场参数：{items}。" if items else "入场参数默认。"


def explain_gene_card(gene: dict) -> str:
    """输出 Web 卡片 / QQ 机器人推送用的纯文本版（多行，无 Markdown 依赖）。"""
    info = explain_gene_offline(gene)
    lines = [
        f"【策略原理】{info['summary']}",
        f"适用行情：{info['market']}",
        f"入场逻辑：{info['principle']}",
        f"入场参数：{info['entry_detail']}",
        f"出场风控：{info['exit_detail']}",
        f"仓位风控：{info['risk_rule']}",
    ]
    if info["warnings"]:
        lines.append("风险提示：" + " ".join(info["warnings"]))
    return "\n".join(lines)
