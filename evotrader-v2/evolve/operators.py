# -*- coding: utf-8 -*-
"""进化算子：随机基因、变异、交叉。

全部接受 random.Random 实例，保证同一 seed 下进化过程可复现（可测试）。
生成结果统一走 gene.normalize 兜底，算子本身不产出非法基因。
"""
from __future__ import annotations

import copy
import random

from . import gene as G


def random_gene(rng: random.Random, *, origin: str = "random") -> dict:
    """在 schema 内均匀抽一个基因。"""
    etype = rng.choice(list(G.ENTRY_SPECS))
    params = {}
    for key, (typ, lo, hi) in G.ENTRY_SPECS[etype].items():
        params[key] = rng.randint(int(lo), int(hi)) if typ is int else rng.uniform(lo, hi)
    if etype in ("ema_cross", "macd_cross") and params["fast"] >= params["slow"]:
        params["fast"] = max(int(G.ENTRY_SPECS[etype]["fast"][1]),
                             int(params["slow"] // 3))
    if etype == "rsi_reversion" and params["lo"] >= params["hi"]:
        params["lo"], params["hi"] = sorted((params["lo"], params["hi"]))
        if params["lo"] == params["hi"]:
            params["hi"] = min(85, params["lo"] + 20)
    raw = {
        "name": G.new_name(),
        "entry": {"type": etype, "params": params},
        "direction": rng.choice(G.DIRECTIONS),
        "exit": {
            "sl_pct": round(rng.uniform(0.006, 0.04), 4),
            "tp_pct": round(rng.uniform(0.0, 0.12), 4),
            "trail_pct": rng.choice([0.0, 0.0, round(rng.uniform(0.004, 0.025), 4)]),
            "max_hold_bars": rng.choice([48, 64, 96, 128, 192, 288]),
        },
        "sizing": {"risk_pct": round(rng.uniform(0.005, 0.02), 4)},
        "meta": {"origin": origin, "parents": [], "reason": ""},
    }
    out, _ = G.normalize(raw)
    return out


def _jitter(rng: random.Random, value: float, *, rel: float, lo: float, hi: float,
            as_int: bool) -> float | int:
    """按相对比例扰动一个参数，夹紧到 [lo, hi]。"""
    span = hi - lo
    delta = rng.gauss(0.0, rel) * max(span * 0.15, abs(value) * 0.35)
    v = max(lo, min(hi, value + delta))
    return int(round(v)) if as_int else round(v, 5)


def mutate(parent: dict, rng: random.Random, *, strength: float = 1.0) -> dict:
    """变异：可能换入场类型、扰动参数、调出场。

    strength 1.0 为默认；LLM 建议可以传 weaker/stronger。
    """
    child = copy.deepcopy(parent)
    child["meta"] = {"origin": "mutation", "parents": [parent.get("name", "")],
                     "reason": ""}

    # 12% 概率整型换入场类型（探索新结构）
    if rng.random() < 0.12 * strength:
        etype = rng.choice([t for t in G.ENTRY_SPECS
                            if t != parent["entry"]["type"]] or list(G.ENTRY_SPECS))
        child["entry"] = {"type": etype, "params": {}}
        for key, (typ, lo, hi) in G.ENTRY_SPECS[etype].items():
            child["entry"]["params"][key] = (rng.randint(int(lo), int(hi))
                                             if typ is int else rng.uniform(lo, hi))
    else:
        spec = G.ENTRY_SPECS[parent["entry"]["type"]]
        for key, (typ, lo, hi) in spec.items():
            if rng.random() < 0.55 * strength:
                child["entry"]["params"][key] = _jitter(
                    rng, float(child["entry"]["params"][key]),
                    rel=0.25 * strength, lo=lo, hi=hi, as_int=(typ is int))

    # 方向
    if rng.random() < 0.15 * strength:
        child["direction"] = rng.choice(G.DIRECTIONS)

    # 出场参数
    for key, (lo, hi) in G.EXIT_LIMITS.items():
        if rng.random() < 0.35 * strength:
            cur = float(child["exit"].get(key, (lo + hi) / 2))
            child["exit"][key] = _jitter(rng, cur, rel=0.3 * strength,
                                         lo=lo, hi=hi, as_int=(key == "max_hold_bars"))

    if rng.random() < 0.25 * strength:
        cur = float(child["sizing"]["risk_pct"])
        lo, hi = G.RISK_LIMITS["risk_pct"]
        child["sizing"]["risk_pct"] = round(max(lo, min(hi, cur * rng.uniform(0.7, 1.4))), 5)

    child["name"] = G.new_name(prefix="m")
    out, _ = G.normalize(child)
    return out


def crossover(a: dict, b: dict, rng: random.Random) -> dict:
    """交叉：入场/出场/方向分别随机取自双亲。"""
    child = {
        "name": G.new_name(prefix="x"),
        "entry": copy.deepcopy(a["entry"] if rng.random() < 0.5 else b["entry"]),
        "direction": a["direction"] if rng.random() < 0.5 else b["direction"],
        "exit": {},
        "sizing": copy.deepcopy(a["sizing"] if rng.random() < 0.5 else b["sizing"]),
        "meta": {"origin": "crossover",
                 "parents": [a.get("name", ""), b.get("name", "")], "reason": ""},
    }
    # 出场参数逐项选亲
    for key in G.EXIT_LIMITS:
        src = a if rng.random() < 0.5 else b
        child["exit"][key] = src["exit"][key]
    out, _ = G.normalize(child)
    return out


def tournament(pool: list[dict], scored: list[dict], rng: random.Random, k: int = 3) -> dict:
    """锦标赛选择：从得分列表里抽 k 个，取 fitness 最高者的基因。"""
    picks = rng.sample(scored, k=min(k, len(scored)))
    best = max(picks, key=lambda x: x["fitness"])
    best_name = (best.get("gene") or {}).get("name")
    for g in pool:
        if g.get("name") == best_name:
            return g
    # 兜底：按指纹匹配（种群对象可能被重建）
    best_fp = None
    if isinstance(best.get("gene"), dict):
        try:
            from . import gene as _G
            best_fp = _G.fingerprint(best["gene"])
        except Exception:  # noqa: BLE001
            best_fp = None
    if best_fp:
        from . import gene as _G
        for g in pool:
            try:
                if _G.fingerprint(g) == best_fp:
                    return g
            except Exception:  # noqa: BLE001
                continue
    return pool[0]
