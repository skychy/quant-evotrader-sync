# -*- coding: utf-8 -*-
"""四级持仓状态机（收盘 K 线驱动，与 hardrisk.py / ladder.py 完全解耦）。

设计原则
--------
* 纯函数、零副作用：本模块不碰 broker、不碰 state、不下单。只根据"已经收盘的
  K 线"和持仓元数据，给出 level(valid/warning/weakening/invalid) + 建议动作 +
  结构极值。所有对外动作由 engine 侧执行，便于单测、便于审计。
* 只在收盘 K 线评估一次：盘中插针不改状态。调用方负责按 K 线收盘时间戳去重。
* 默认关闭、可配置：engine 侧用 risk.position_state_enabled 控制，默认 False，
  不改变任何现有行为；未开启时 engine 根本不调用本模块。

四级语义
--------
valid      逻辑有效：维持当前挂单/持仓，达标正常延伸止盈（不动作）。
warning    出现警告：跟随不足或反向动能增强，仅更新标签与日志，不急于平仓。
weakening  明显减弱：关键位被收回或结构恶化，收紧止损到结构极值附近（改单）。
invalid    逻辑失效：原始交易依据被破坏，reduceOnly 主动平仓并撤销保护单。

判定采用"结构 + 动能"两条低相关证据，避免单指标抖动：
  - 结构：最近 N 根摆动高低点（swing high/low）是否守住开仓方向的关键位；
  - 动能：收盘相对 N 根均线（方向斜率）与近几根 K 线实体强度。
两条都恶化 → invalid；结构破+动能弱 → weakening；仅一侧轻微转弱 → warning。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID = "valid"
WARNING = "warning"
WEAKENING = "weakening"
INVALID = "invalid"
_LEVELS = (VALID, WARNING, WEAKENING, INVALID)


@dataclass
class PositionState:
    level: str
    action: str            # hold | tag | tighten | close
    reason: str
    structure_extreme: float  # 结构极值价（多=近期摆动低点，空=近期摆动高点）
    key_level: float          # 关键位（多=开仓价/突破位，空=开仓价/跌进位）
    score: float              # 0~1，越大越接近失效（仅用于展示/阈值微调）

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "action": self.action,
            "reason": self.reason,
            "structure_extreme": round(float(self.structure_extreme), 8),
            "key_level": round(float(self.key_level), 8),
            "score": round(float(self.score), 4),
        }


def _f(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _swing_extremes(bars: list[list[float]], side: str, lookback: int) -> tuple[float, float]:
    """返回 (结构极值, 关键位)。bars 为 [ts, open, high, low, close, vol]，按时间升序。

    多单：结构极值 = 最近 lookback 根的最低 low（守住它就是多头结构在）；
         关键位 = 最近 lookback 根的最高 high 被收回则视为突破失败。
    空单：镜像。数据不足时返回 (0, 0)，调用方据此跳过判定。
    """
    if not bars or lookback <= 0:
        return 0.0, 0.0
    win = bars[-min(lookback, len(bars)):]
    highs = [_f(r[2]) for r in win if len(r) >= 5]
    lows = [_f(r[3]) for r in win if len(r) >= 5]
    if not highs or not lows:
        return 0.0, 0.0
    if side == "long":
        return min(lows), max(highs)
    return max(highs), min(lows)


def _momentum(bars: list[list[float]], side: str, ma_n: int) -> tuple[float, float]:
    """返回 (动能分 0~1 越大越不利, 收盘相对均线偏离)。"""
    closes = [_f(r[4]) for r in bars if len(r) >= 5]
    if len(closes) < 2:
        return 0.0, 0.0
    n = max(2, min(ma_n, len(closes)))
    ma = sum(closes[-n:]) / n
    last = closes[-1]
    dev = (last - ma) / ma if ma else 0.0
    # 多单：收盘跌破均线且偏离越大越不利；空单：收盘站上均线越不利
    adverse = -dev if side == "long" else dev
    score = min(1.0, max(0.0, adverse / 0.01))  # 1% 偏离即记满
    return score, dev


def evaluate(
    *,
    bars: list[list[float]],
    side: str,
    entry: float,
    mark: float,
    rec: dict | None = None,
    lookback: int = 8,
    ma_n: int = 10,
    warn_score: float = 0.35,
    weaken_score: float = 0.60,
    invalid_score: float = 0.85,
) -> PositionState:
    """判定单个持仓的四级状态。

    bars: 已收盘 K 线（升序）。side: long/short。entry/mark: 开仓价/当前价。
    rec: 持仓账本记录（可含 tp_stage/stop/关键位覆盖 key_level_override）。
    warn/weaken/invalid_score: 失效分阈值，按配置可调。

    返回 PositionState；action ∈ hold/tag/tighten/close。
    """
    rec = rec or {}
    side = str(side or "").lower()
    entry = _f(entry)
    mark = _f(mark) or entry
    if side not in ("long", "short") or entry <= 0 or not bars:
        return PositionState(VALID, "hold", "数据不足，维持", 0.0, entry, 0.0)

    extreme, key = _swing_extremes(bars, side, lookback)
    # 账本可覆盖关键位（例如突破位/结构位由开仓策略写死）
    try:
        key_override = _f(rec.get("key_level_override"))
    except Exception:  # noqa: BLE001
        key_override = 0.0
    if key_override > 0:
        key = key_override
    if extreme <= 0 or key <= 0:
        return PositionState(VALID, "hold", "K线不足，维持", extreme, key or entry, 0.0)

    mom_score, dev = _momentum(bars, side, ma_n)
    # 结构破位分：多单跌破近期摆动低点；空单站上近期摆动高点
    if side == "long":
        struct_broken = mark < extreme
        struct_near = mark < extreme * 1.003
        key_lost = mark < key
    else:
        struct_broken = mark > extreme
        struct_near = mark > extreme * 0.997
        key_lost = mark > key

    # 综合失效分：结构破位权重高，动能次之
    score = mom_score * 0.45
    if struct_near:
        score += 0.30
    if struct_broken:
        score += 0.20
    if key_lost:
        score += 0.15
    score = min(1.0, score)

    if score >= invalid_score or (struct_broken and key_lost and mom_score >= weaken_score):
        return PositionState(
            INVALID, "close",
            f"结构极值{extreme:.4g}与关键位{key:.4g}双破、动能×{mom_score:.2f}，交易依据失效",
            extreme, key, score,
        )
    if score >= weaken_score or (struct_broken and mom_score >= warn_score):
        return PositionState(
            WEAKENING, "tighten",
            f"结构极值{extreme:.4g}被收回/动能转弱(×{mom_score:.2f})，收紧止损",
            extreme, key, score,
        )
    if score >= warn_score or struct_near:
        return PositionState(
            WARNING, "tag",
            f"跟随不足或反向动能增强(偏离{dev*100:.2f}%)，仅标记观察",
            extreme, key, score,
        )
    return PositionState(VALID, "hold", "结构与动能有效，维持", extreme, key, score)


__all__ = [
    "VALID", "WARNING", "WEAKENING", "INVALID",
    "PositionState", "evaluate",
]
