# -*- coding: utf-8 -*-
"""策略基因：结构化 JSON 描述，可校验、可序列化、可指纹去重。

基因不包含可执行代码，只描述规则与参数。回测器按入场类型解释执行，
LLM 只能在既定 schema 内生成或调整数值——即使模型输出异常也无法注入任意逻辑。

基因结构：
{
  "version": 1,
  "name": "g-xxxx",
  "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
  "direction": "both",                # both | long | short
  "exit": {"sl_pct": 0.012, "tp_pct": 0.04, "trail_pct": 0.0, "max_hold_bars": 96},
  "sizing": {"risk_pct": 0.01},       # 单笔风险占总权益比例
  "meta": {"origin": "seed", "parents": [], "reason": ""}
}
"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Any

GENE_VERSION = 1

DIRECTIONS = ("both", "long", "short")

# 每种入场类型的参数定义：key -> (类型, 最小值, 最大值)
ENTRY_SPECS: dict[str, dict[str, tuple[type, float, float]]] = {
    "ema_cross": {"fast": (int, 5, 60), "slow": (int, 15, 240)},
    "rsi_reversion": {"period": (int, 5, 30), "lo": (int, 15, 45), "hi": (int, 55, 85)},
    "donchian_break": {"lookback": (int, 10, 160)},
    "macd_cross": {"fast": (int, 5, 30), "slow": (int, 15, 60), "signal": (int, 4, 20)},
    "atr_trend": {"ema": (int, 30, 240), "atr_n": (int, 10, 30)},
}

EXIT_LIMITS = {
    "sl_pct": (0.002, 0.08),          # 止损 0.2% ~ 8%
    "tp_pct": (0.0, 0.30),            # 止盈 0（关闭）~ 30%
    "trail_pct": (0.0, 0.05),         # 追踪止损 0（关闭）~ 5%
    "max_hold_bars": (8, 500),
    # 「亏大赢小」退出基因：保本激活 R / 1.5R 平仓比例 / 吊灯 ATR 倍数
    "be_at_r": (0.5, 1.5),            # 浮盈达 N 个 R 后上移保本
    "partial_close_r": (0.0, 0.6),    # 1.5R 时平掉该比例仓位（0=不平，纯追踪）
    "chandelier_atr": (1.0, 3.0),     # 剩余仓位的 ATR 吊灯追踪倍数
}
# 可选半仓出场字段（原版 Self-Evolving_Trader 规则）：只在基因显式携带时
# 才写入 normalize 结果；默认不落字段，旧基因指纹与演化行为完全不变。
OPTIONAL_EXIT_LIMITS = {
    "tp1_pct": (0.0, 0.30),         # 第一段止盈（平半仓）
    "tp2_pct": (0.0, 0.30),         # 第二段止盈（剩半仓；缺省按原 tp_pct）
    "partial_tp_ratio": (0.0, 1.0), # TP1 平仓比例，0=旧出场逻辑
}
RISK_LIMITS = {"risk_pct": (0.002, 0.05)}


class GeneError(ValueError):
    """基因非法且无法安全修复。"""


def _clip_num(value: Any, lo: float, hi: float, as_int: bool) -> float | int:
    v = float(value)
    v = max(lo, min(hi, v))
    return int(round(v)) if as_int else round(v, 6)


def normalize(gene: Any) -> tuple[dict, list[str]]:
    """校验并夹紧基因到合法范围，返回 (基因, 修复说明列表)。

    结构性错误（未知入场类型、缺失关键字段）抛 GeneError；
    数值越界只做夹紧并记录，便于 LLM 输出小幅越界时仍可参评。
    """
    if not isinstance(gene, dict):
        raise GeneError("基因必须是 JSON 对象")
    fixes: list[str] = []

    entry = gene.get("entry")
    if not isinstance(entry, dict):
        raise GeneError("缺少 entry")
    etype = str(entry.get("type") or "").strip()
    if etype not in ENTRY_SPECS:
        raise GeneError(f"未知入场类型：{etype!r}（可选：{', '.join(ENTRY_SPECS)}）")
    spec = ENTRY_SPECS[etype]
    raw_params = entry.get("params")
    if not isinstance(raw_params, dict):
        raw_params = {}
    params: dict[str, float | int] = {}
    for key, (typ, lo, hi) in spec.items():
        if key not in raw_params:
            # 缺失参数用区间中值兜底，而不是让整个个体作废
            mid = (lo + hi) / 2
            params[key] = _clip_num(mid, lo, hi, typ is int)
            fixes.append(f"entry.params.{key} 缺失，取中值 {params[key]}")
            continue
        try:
            val = _clip_num(raw_params[key], lo, hi, typ is int)
        except (TypeError, ValueError):
            mid = (lo + hi) / 2
            params[key] = _clip_num(mid, lo, hi, typ is int)
            fixes.append(f"entry.params.{key} 非数值，取中值 {params[key]}")
            continue
        if float(raw_params[key]) != float(val):
            fixes.append(f"entry.params.{key} 越界夹紧 {raw_params[key]} -> {val}")
        params[key] = val
    # 结构约束：快线必须小于慢线，低阈值必须小于高阈值
    if etype in ("ema_cross", "macd_cross"):
        if params["fast"] >= params["slow"]:
            params["fast"] = max(spec["fast"][1], int(params["slow"] // 2))
            if params["fast"] >= params["slow"]:
                params["slow"] = min(spec["slow"][2], params["fast"] + 5)
            fixes.append(f"{etype} 快线>=慢线，已修正为 fast={params['fast']} slow={params['slow']}")
    if etype == "rsi_reversion" and params["lo"] >= params["hi"]:
        params["lo"], params["hi"] = 25, 75
        fixes.append("rsi lo>=hi，已重置为 25/75")

    direction = str(gene.get("direction") or "both")
    if direction not in DIRECTIONS:
        fixes.append(f"direction {direction!r} 非法，改为 both")
        direction = "both"

    exit_raw = gene.get("exit") if isinstance(gene.get("exit"), dict) else {}
    exit_cfg: dict[str, float | int] = {}
    for key, (lo, hi) in EXIT_LIMITS.items():
        default = {"sl_pct": 0.015, "tp_pct": 0.04, "trail_pct": 0.0,
                   "max_hold_bars": 96, "be_at_r": 1.0, "partial_close_r": 0.5,
                   "chandelier_atr": 2.0}[key]
        try:
            val = _clip_num(exit_raw.get(key, default), lo, hi, key == "max_hold_bars")
        except (TypeError, ValueError):
            val = default
            fixes.append(f"exit.{key} 非法，取默认 {default}")
        exit_cfg[key] = val

    # 半仓出场字段：显式携带才保留（默认关闭，不改任何现有基因形状）。
    for key, (lo, hi) in OPTIONAL_EXIT_LIMITS.items():
        if key not in exit_raw:
            continue
        try:
            exit_cfg[key] = _clip_num(exit_raw[key], lo, hi, False)
        except (TypeError, ValueError):
            fixes.append(f"exit.{key} 非法，已忽略")
    # 一致性兜底：给了 tp2 没给 tp1 → TP1 按半程；只给 tp1 → TP2 至少不低于 TP1。
    if exit_cfg.get("partial_tp_ratio", 0) > 0:
        if not exit_cfg.get("tp1_pct") and exit_cfg.get("tp2_pct"):
            exit_cfg["tp1_pct"] = round(float(exit_cfg["tp2_pct"]) / 2.0, 6)
        if not exit_cfg.get("tp2_pct") and exit_cfg.get("tp1_pct"):
            exit_cfg["tp2_pct"] = max(float(exit_cfg.get("tp_pct") or 0),
                                      float(exit_cfg["tp1_pct"]))

    sizing_raw = gene.get("sizing") if isinstance(gene.get("sizing"), dict) else {}
    try:
        risk = _clip_num(sizing_raw.get("risk_pct", 0.01),
                         *RISK_LIMITS["risk_pct"], False)
    except (TypeError, ValueError):
        risk = 0.01
        fixes.append("sizing.risk_pct 非法，取 0.01")

    meta_raw = gene.get("meta") if isinstance(gene.get("meta"), dict) else {}
    meta = {
        "origin": str(meta_raw.get("origin") or "unknown"),
        "parents": [str(p) for p in (meta_raw.get("parents") or []) if isinstance(p, (str, int))][:2],
        "reason": str(meta_raw.get("reason") or "")[:500],
    }

    name = str(gene.get("name") or "").strip() or fingerprint(
        {"entry_type": etype, "params": params})

    return {
        "version": GENE_VERSION,
        "name": name[:64],
        "entry": {"type": etype, "params": params},
        "direction": direction,
        "exit": exit_cfg,
        "sizing": {"risk_pct": risk},
        "meta": meta,
    }, fixes


def fingerprint(gene: dict) -> str:
    """基因形状指纹：类型+参数+方向+出场，不含名字与 meta，用于去重。"""
    core = {
        "entry": gene.get("entry"),
        "direction": gene.get("direction"),
        "exit": gene.get("exit"),
        "sizing": gene.get("sizing"),
    }
    raw = json.dumps(core, sort_keys=True, ensure_ascii=False)
    return "g-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def same_shape(a: dict, b: dict) -> bool:
    return fingerprint(a) == fingerprint(b)


def distance(a: dict, b: dict) -> float:
    """E9：轻量多样性度量——两个基因的归一化参数距离（0~1）。

    只比较决定策略行为的形状（entry 类型+参数、direction、exit、sizing），
    忽略 name/meta。同类型比较参数归一化欧氏距离；不同类型视为相距 1.0。
    用于种群多样性统计（纯展示/记录，不参与冠军选择、不进 fitness）。
    """
    if not isinstance(a, dict) or not isinstance(b, dict):
        return 1.0
    ea, eb = (a.get("entry") or {}), (b.get("entry") or {})
    ta, tb = str(ea.get("type") or ""), str(eb.get("type") or "")
    if ta != tb:
        return 1.0
    spec = ENTRY_SPECS.get(ta)
    if not spec:
        return 1.0
    # 各维度归一化距离（每个参数在其 [lo, hi] 区间内归一化）
    dims: list[float] = []
    pa, pb = (ea.get("params") or {}), (eb.get("params") or {})
    for key, (typ, lo, hi) in spec.items():
        try:
            va = float(pa.get(key, (lo + hi) / 2))
            vb = float(pb.get(key, (lo + hi) / 2))
        except (TypeError, ValueError):
            continue
        if hi > lo:
            dims.append(abs(va - vb) / (hi - lo))
    # 方向
    da, db = str(a.get("direction") or "both"), str(b.get("direction") or "both")
    dims.append(0.0 if da == db else 1.0)
    # 出场参数（sl/tp/trail 归一化；max_hold 单独归一化）
    xa, xb = (a.get("exit") or {}), (b.get("exit") or {})
    for key, (lo, hi) in EXIT_LIMITS.items():
        try:
            va = float(xa.get(key, (lo + hi) / 2))
            vb = float(xb.get(key, (lo + hi) / 2))
        except (TypeError, ValueError):
            continue
        if hi > lo:
            dims.append(abs(va - vb) / (hi - lo))
    # sizing.risk_pct
    sa, sb = (a.get("sizing") or {}), (b.get("sizing") or {})
    rlo, rhi = RISK_LIMITS["risk_pct"]
    try:
        ra = float(sa.get("risk_pct", (rlo + rhi) / 2))
        rb = float(sb.get("risk_pct", (rlo + rhi) / 2))
    except (TypeError, ValueError):
        ra = rb = (rlo + rhi) / 2
    if rhi > rlo:
        dims.append(abs(ra - rb) / (rhi - rlo))
    if not dims:
        return 1.0
    # 平均归一化距离（各维权重相同），夹紧到 [0,1]
    return max(0.0, min(1.0, sum(dims) / len(dims)))


def population_diversity(genes: list[dict]) -> dict:
    """E9：种群多样性统计（轻量，O(n^2) 两两距离均值）。

    返回：
      unique_shapes   —— 唯一指纹数 / 总个体数（去重率）
      avg_distance    —— 两两归一化距离均值（0~1，越大越多样）
      min_distance    —— 最近两两距离
      max_distance    —— 最远两两距离
      n               —— 个体数
    纯展示/记录，不影响冠军选择。
    """
    genes = [g for g in (genes or []) if isinstance(g, dict)]
    n = len(genes)
    if n < 2:
        return {"n": n, "unique_shapes": 1.0 if n else 0.0,
                "avg_distance": 0.0, "min_distance": 0.0, "max_distance": 0.0}
    fps = {fingerprint(g) for g in genes}
    total = 0.0
    min_d = 1.0
    max_d = 0.0
    pairs = 0
    for i in range(n):
        for j in range(i + 1, n):
            d = distance(genes[i], genes[j])
            total += d
            pairs += 1
            if d < min_d:
                min_d = d
            if d > max_d:
                max_d = d
    return {"n": n,
            "unique_shapes": round(len(fps) / n, 4),
            "avg_distance": round(total / pairs, 4),
            "min_distance": round(min_d, 4),
            "max_distance": round(max_d, 4)}


def new_name(prefix: str = "g") -> str:
    return f"{prefix}-{random.randint(0, 0xFFFFFF):06x}"


def describe(gene: dict) -> str:
    """给 LLM 或日志看的一行摘要。"""
    e = gene["entry"]
    p = ",".join(f"{k}={v}" for k, v in e["params"].items())
    x = gene["exit"]
    extra = ""
    if x.get("partial_tp_ratio"):
        extra = (f" | tp1={float(x.get('tp1_pct') or x['tp_pct'] / 2):.3f} "
                 f"tp2={float(x.get('tp2_pct') or x['tp_pct']):.3f} "
                 f"half={float(x['partial_tp_ratio']):.2f}")
    return (f"{gene.get('name')} | {e['type']}({p}) | {gene['direction']} | "
            f"sl={x['sl_pct']:.3f} tp={x['tp_pct']:.3f} trail={x['trail_pct']:.3f} "
            f"hold<={x['max_hold_bars']} risk={gene['sizing']['risk_pct']:.3f}{extra}")


# ---------- 种子基因 ----------

SEED_GENES: list[dict] = [
    {"name": "seed-ema-fast", "entry": {"type": "ema_cross", "params": {"fast": 9, "slow": 34}},
     "direction": "both",
     "exit": {"sl_pct": 0.012, "tp_pct": 0.035, "trail_pct": 0.0, "max_hold_bars": 96},
     "sizing": {"risk_pct": 0.01}, "meta": {"origin": "seed", "reason": "快速均线交叉"}},
    {"name": "seed-ema-slow", "entry": {"type": "ema_cross", "params": {"fast": 21, "slow": 89}},
     "direction": "both",
     "exit": {"sl_pct": 0.02, "tp_pct": 0.06, "trail_pct": 0.01, "max_hold_bars": 192},
     "sizing": {"risk_pct": 0.01}, "meta": {"origin": "seed", "reason": "慢速趋势跟随"}},
    {"name": "seed-rsi", "entry": {"type": "rsi_reversion", "params": {"period": 14, "lo": 30, "hi": 70}},
     "direction": "both",
     "exit": {"sl_pct": 0.015, "tp_pct": 0.025, "trail_pct": 0.0, "max_hold_bars": 64},
     "sizing": {"risk_pct": 0.01}, "meta": {"origin": "seed", "reason": "RSI 均值回归"}},
    {"name": "seed-donchian", "entry": {"type": "donchian_break", "params": {"lookback": 55}},
     "direction": "both",
     "exit": {"sl_pct": 0.018, "tp_pct": 0.06, "trail_pct": 0.012, "max_hold_bars": 160},
     "sizing": {"risk_pct": 0.01}, "meta": {"origin": "seed", "reason": "唐奇安通道突破"}},
    {"name": "seed-macd", "entry": {"type": "macd_cross", "params": {"fast": 12, "slow": 26, "signal": 9}},
     "direction": "both",
     "exit": {"sl_pct": 0.015, "tp_pct": 0.045, "trail_pct": 0.0, "max_hold_bars": 128},
     "sizing": {"risk_pct": 0.01}, "meta": {"origin": "seed", "reason": "MACD 交叉"}},
    {"name": "seed-atr-trend", "entry": {"type": "atr_trend", "params": {"ema": 120, "atr_n": 14}},
     "direction": "both",
     "exit": {"sl_pct": 0.022, "tp_pct": 0.08, "trail_pct": 0.015, "max_hold_bars": 240},
     "sizing": {"risk_pct": 0.008}, "meta": {"origin": "seed", "reason": "EMA 趋势 + ATR 通道"}},
]
