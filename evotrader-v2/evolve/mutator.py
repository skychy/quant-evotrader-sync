# -*- coding: utf-8 -*-
"""指标驱动定向变异器（Metric-Guided Deterministic Mutator）。

当 LLM 诊断不可用（主备大模型双双失效 / 熔断冷却 / 未配置）时，进化引擎
自动启用本模块，根据上一代回测指标的**短板**定向调节基因参数，而非纯随机
盲猜，保证 7×24 小时自主进化不中断：

  1. 交易样本不足（trades < min_trades）→ 放宽入场指标阈值（缩短均线确认
     周期 / 放宽 RSI 区间），让策略更容易触发信号、积累样本；
  2. 盈亏比偏低（payoff_ratio < 1.6）→ 收紧初始止损 ATR 倍数 / 提高半仓止盈
     R 目标 / 放宽吊灯追踪系数，强迫策略向「截断亏损、让利润奔跑」进化；
  3. 回撤过大或胜率过低 → 收紧高周期（HTF）趋势过滤，过滤掉逆势噪音。

纯确定性：同一输入 + 同一随机种子 → 同一输出，便于复现与单测。
"""
from __future__ import annotations

import copy
import random
from typing import Any

from . import gene as G

# 指标短板阈值（对齐 FitnessCfg）
MIN_TRADES = 6
MIN_PAYOFF_RATIO = 1.6
MAX_DD_PCT = 8.0           # 回撤超此视为过大
MIN_WIN_RATE = 45.0        # 胜率低于此视为过低

# 参数调整幅度（相对/绝对），确定性
ADJUST = 0.12              # 单次定向调整比例（12%）
ADJUST_ABS_INT = 2         # 整型参数的最小绝对步长


def _clamp_int(v: float, lo: float, hi: float) -> int:
    return max(int(lo), min(int(hi), int(round(v))))


def _clamp_float(v: float, lo: float, hi: float) -> float:
    return round(max(float(lo), min(float(hi), v)), 6)


def _payoff(metrics: dict) -> float:
    avg_win = float(metrics.get("avg_win") or 0)
    avg_loss = float(metrics.get("avg_loss") or 0)
    if avg_loss < 0:
        return abs(avg_win / avg_loss)
    return float("inf") if avg_win > 0 else 0.0


def _shortfall(metrics: dict) -> dict[str, bool]:
    """识别指标短板。"""
    trades = int(metrics.get("trades") or 0)
    dd = float(metrics.get("max_dd_pct") or 0)
    wr = float(metrics.get("win_rate_pct") or 0)
    return {
        "low_trades": trades < MIN_TRADES,
        "low_payoff": _payoff(metrics) < MIN_PAYOFF_RATIO,
        "high_dd": dd > MAX_DD_PCT,
        "low_win": wr < MIN_WIN_RATE,
    }


def _tune_entry(params: dict, etype: str, short: dict,
                rng: random.Random) -> dict:
    """根据短板定向调节入场参数。"""
    p = dict(params)
    if short["low_trades"]:
        # 样本不足 → 放宽入场阈值，更容易触发信号
        if etype == "ema_cross" and "slow" in p:
            spec = G.ENTRY_SPECS["ema_cross"]
            p["slow"] = _clamp_int(p["slow"] * (1 - ADJUST), spec["slow"][1], spec["slow"][2])
        elif etype == "rsi_reversion":
            spec = G.ENTRY_SPECS["rsi_reversion"]
            # 放宽 RSI 区间：lo 更低、hi 更高
            p["lo"] = _clamp_int(p["lo"] * (1 - ADJUST), spec["lo"][1], spec["lo"][2])
            p["hi"] = _clamp_int(p["hi"] * (1 + ADJUST), spec["hi"][1], spec["hi"][2])
        elif etype == "donchian_break" and "lookback" in p:
            spec = G.ENTRY_SPECS["donchian_break"]
            p["lookback"] = _clamp_int(p["lookback"] * (1 - ADJUST), spec["lookback"][1], spec["lookback"][2])
    if short["high_dd"] or short["low_win"]:
        # 回撤大/胜率低 → 收紧 HTF 趋势过滤（若有 trend filter 参数）
        # 当前 schema 未单列 trend 参数；通过收紧张期快线（减少噪音入场）
        if etype == "ema_cross" and "fast" in p:
            spec = G.ENTRY_SPECS["ema_cross"]
            p["fast"] = _clamp_int(p["fast"] * (1 + ADJUST * 0.5), spec["fast"][1], spec["fast"][2])
    return p


def _tune_exit(exit_cfg: dict, short: dict, rng: random.Random) -> dict:
    """根据短板定向调节退出风控参数。"""
    e = dict(exit_cfg)
    if short["low_payoff"]:
        # 盈亏比低 → 截断亏损、让利润奔跑：
        #   收紧初始止损（sl 更小）＋ 提高 1.5R 半仓止盈目标（partial_close_r 降低）
        #   ＋ 放宽吊灯追踪（chandelier_atr 更大，让盈利单多跑）
        lim = G.EXIT_LIMITS
        e["sl_pct"] = _clamp_float(e.get("sl_pct", 0.015) * (1 - ADJUST),
                                   *lim["sl_pct"])
        e["partial_close_r"] = _clamp_float(
            e.get("partial_close_r", 0.5) * (1 - ADJUST * 0.5),
            *lim["partial_close_r"])
        e["chandelier_atr"] = _clamp_float(
            e.get("chandelier_atr", 2.0) * (1 + ADJUST),
            *lim["chandelier_atr"])
    if short["high_dd"]:
        # 回撤大 → 更早上保本（be_at_r 更小），防回吐
        lim = G.EXIT_LIMITS
        e["be_at_r"] = _clamp_float(e.get("be_at_r", 1.0) * (1 - ADJUST * 0.5),
                                    *lim["be_at_r"])
    return e


def mutate_guided(parent: dict, metrics: dict, *, seed: int | None = None) -> dict:
    """基于上一代回测短板，定向变异一个基因。

    返回与父代形状兼容的新基因（已 normalize）。短板全无时做轻微扰动，
    保证种群多样性（确定性：seed 固定则输出固定）。
    """
    rng = random.Random(seed)
    short = _shortfall(metrics or {})
    gene = copy.deepcopy(parent)

    entry = gene.get("entry") or {}
    etype = str(entry.get("type") or "")
    params = dict(entry.get("params") or {})
    params = _tune_entry(params, etype, short, rng)

    exit_cfg = dict(gene.get("exit") or {})
    exit_cfg = _tune_exit(exit_cfg, short, rng)

    # 无任何短板时：轻微扰动（保持多样性），方向随机取
    if not any(short.values()):
        for k in params:
            if isinstance(params[k], int):
                spec = G.ENTRY_SPECS[etype].get(k)
                if spec:
                    # ENTRY_SPECS 值为 (type, lo, hi)；_clamp_int 只收 (v, lo, hi)
                    params[k] = _clamp_int(params[k] + rng.choice([-1, 1]),
                                           spec[1], spec[2])
            else:
                params[k] = round(params[k] * (1 + rng.uniform(-0.03, 0.03)), 6)

    new_gene = dict(gene)
    new_gene["entry"] = {"type": etype, "params": params}
    new_gene["exit"] = exit_cfg
    new_gene["meta"] = {
        **gene.get("meta", {}),
        "origin": "metric_guided",
        "reason": _reason_text(short),
    }
    # normalize 夹紧并确保结构合法
    try:
        norm, _ = G.normalize(new_gene)
    except G.GeneError:
        norm = copy.deepcopy(parent)
    return norm


def _reason_text(short: dict) -> str:
    """生成中文调整说明（供 Web / QQ 展示）。"""
    parts = []
    if short["low_trades"]:
        parts.append("样本不足，放宽入场阈值以积累交易")
    if short["low_payoff"]:
        parts.append("盈亏比偏低，收紧止损+提高止盈目标+放宽吊灯")
    if short["high_dd"]:
        parts.append("回撤过大，上移保本+收紧HTF过滤")
    if short["low_win"]:
        parts.append("胜率过低，收紧趋势过滤")
    return "指标定向变异：" + "；".join(parts) if parts else "指标定向变异：轻微扰动保持多样性"


def metrics_shortfall(metrics: dict) -> dict[str, bool]:
    """对外暴露短板诊断（供单测/展示）。"""
    return _shortfall(metrics)


def payoff_ratio(metrics: dict) -> float:
    """对外暴露盈亏比。"""
    return _payoff(metrics)
