# -*- coding: utf-8 -*-
"""决策卡与经验卡的确定性生成。

只根据本轮回测数字与基因参数拼装，不调用 LLM、不编造置信度；
confidence 仅在调用方明确提供数值时透传。
"""
from __future__ import annotations

import hashlib
import json
import time

# E5：决策卡/结果记录使用的代码版本（与基因 schema 版本解耦，用于追溯血统）
EVOLVE_CODE_VERSION = "1.0.0"


def _num(value, digits: int = 3):
    if isinstance(value, (int, float)):
        return round(float(value), digits)
    return None


def _pct(value, digits: int = 2) -> str:
    return "—" if value is None else f"{float(value):.{digits}f}%"


def _initial_capital(data_cfg) -> float | None:
    """回测实际本金口径：与 engine._bt_cfg() 同源（data.initial_equity）。"""
    value = (data_cfg.get("initial_equity")
             if isinstance(data_cfg, dict)
             else getattr(data_cfg, "initial_equity", None))
    try:
        capital = float(value)
    except (TypeError, ValueError):
        return None
    return capital if capital > 0 else None


def _usdt(return_pct, capital: float | None) -> float | None:
    """百分比收益换算 USDT；本金或收益缺失时返回 None，不编造金额。"""
    if capital is None or not isinstance(return_pct, (int, float)):
        return None
    return round(float(capital) * float(return_pct) / 100.0, 2)


def _capital_text(capital: float | None) -> str:
    if capital is None:
        return "—"
    return (f"{capital:,.0f}" if float(capital).is_integer()
            else f"{capital:,.2f}")


def cost_stress_view(base_metrics: dict | None,
                     stressed_metrics: dict | None, *,
                     fee_mult: float = 2.0, slip_mult: float = 2.0) -> dict | None:
    """E8：成本压力视图（纯展示）。

    base_metrics 是冠军在原始手续费/滑点下的指标，stressed_metrics 是
    shadow_cost_backtest() 的成本翻倍结果。任一缺失返回 None（省略字段，
    不编造数字）。不进 fitness、不影响冠军选择。
    """
    if not isinstance(base_metrics, dict) or not isinstance(stressed_metrics, dict):
        return None
    base = base_metrics.get("avg_return_pct")
    stressed = stressed_metrics.get("avg_return_pct")
    if not isinstance(base, (int, float)) or not isinstance(stressed, (int, float)):
        return None
    return {
        "train_ret": _num(base),
        "stressed_ret": _num(stressed),
        "decay_pct": _num(float(base) - float(stressed)),
        "fee_mult": float(fee_mult),
        "slip_mult": float(slip_mult),
        "note": "影子回测：手续费与滑点同时翻倍，仅展示收益衰减，不影响评分。",
    }


def _fingerprint_safe(gene: dict) -> str:
    """基因指纹：形状非法时降级为空串，不让血统展开打断主流程。"""
    if not isinstance(gene, dict):
        return ""
    try:
        from . import gene as _G
        fp = _G.fingerprint(gene)
    except Exception:  # noqa: BLE001
        fp = ""
    return fp if isinstance(fp, str) else ""


def _gene_view(gene: dict, gene_map: dict | None = None) -> dict:
    """冠军基因视图，并把 meta.parents（父代名字）展开成「名字 + 指纹」血统。

    gene_map 为 {name: gene} 索引，用于把父代名字解析成指纹；缺 map 或
    父代不在 map 中时只保留名字（向后兼容：旧数据无指纹时不报错）。
    """
    exit_ = gene.get("exit") or {}
    sizing = gene.get("sizing") or {}
    entry = gene.get("entry") or {}
    origin = (gene.get("meta") or {}).get("origin", "")
    parent_names = [str(p) for p in
                     (gene.get("meta") or {}).get("parents") or []
                     if isinstance(p, (str, int))]
    parents: list[dict] = []
    for pname in parent_names:
        if not pname:
            continue
        parent_gene = (gene_map or {}).get(pname)
        parents.append({"name": pname, "fingerprint": _fingerprint_safe(parent_gene)
                        if isinstance(parent_gene, dict) else ""})
    return {
        "name": gene.get("name", ""),
        "direction": gene.get("direction", ""),
        "entry": {"type": entry.get("type", ""),
                  "params": entry.get("params") or {}},
        "exit": {key: exit_.get(key) for key in
                 ("sl_pct", "tp_pct", "trail_pct", "max_hold_bars")
                 if key in exit_},
        "sizing": {"risk_pct": sizing.get("risk_pct")},
        "origin": origin,
        "parents": parents,
    }


def lineage(gene: dict, gene_map: dict | None = None,
            depth: int = 0, max_depth: int = 6) -> dict:
    """沿 meta.parents 向上追溯，产出带深度标注的血统链。

    gene_map 为 {name: gene}；父代不在 map 中时 chain 该节点 fingerprint 为空。
    max_depth 防止异常循环，depth 逐层累加（0 为本代）。
    """
    if depth > max_depth:
        return {"name": (gene or {}).get("name", ""), "depth": depth,
                "fingerprint": "", "parents": []}
    fp = _fingerprint_safe(gene)
    parents: list[dict] = []
    for pname in [str(p) for p in ((gene or {}).get("meta") or {}).get("parents") or []
                  if isinstance(p, (str, int))]:
        if not pname:
            continue
        parent_gene = (gene_map or {}).get(pname)
        if isinstance(parent_gene, dict):
            parents.append(lineage(parent_gene, gene_map, depth + 1, max_depth))
        else:
            parents.append({"name": pname, "depth": depth + 1,
                             "fingerprint": "", "parents": []})
    return {"name": (gene or {}).get("name", ""), "depth": depth,
            "fingerprint": fp, "parents": parents}


def dataset_fingerprint(*, symbols, interval, bars,
                        first_t=None, last_t=None, data_hash: str = "",
                        source: str = "") -> str:
    """数据集指纹：标的 + 周期 + 根数 + 首尾时间 + 数据哈希，可复现比对。"""
    payload = json.dumps({
        "source": str(source or ""),
        "symbols": [str(s) for s in (symbols or [])],
        "interval": str(interval or ""),
        "bars": bars if isinstance(bars, (int, float)) else None,
        "first_t": first_t if isinstance(first_t, (int, float)) else None,
        "last_t": last_t if isinstance(last_t, (int, float)) else None,
        "data_hash": str(data_hash or "")[:64],
    }, sort_keys=True, ensure_ascii=False)
    return "ds-" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def lineage_map(population) -> dict:
    """把种群/评分项构建为 {gene.name: gene} 索引，供血统展开使用。"""
    index: dict = {}
    for item in population or []:
        gene = item.get("gene") if isinstance(item, dict) else None
        if not isinstance(gene, dict):
            gene = item if isinstance(item, dict) else None
        if isinstance(gene, dict) and gene.get("name"):
            index[str(gene["name"])] = gene
    return index



def population_signature(population: list[dict]) -> str:
    """种群基因指纹签名（12 位）。

    与“冠军是否刷新”无关：只要本代种群个体组合变化（确定性变异/交叉/LLM
    任一来源），签名就变化。用于让相邻两代决策卡具备可核对的真实差异。
    """
    from . import gene as G
    fps: list[str] = []
    for item in population or []:
        gene = item.get("gene") if isinstance(item, dict) else None
        if isinstance(gene, dict):
            fps.append(G.fingerprint(gene))
    raw = "|".join(sorted(fps))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def best_new(scored: list[dict], top: dict | None = None) -> dict | None:
    """本代“新个体”中的最佳者（scored 已按 fitness 降序）。

    排除种子基因与当前冠军（精英），只代表本代繁殖产生的最好挑战者；
    LLM 不可用时确定性变异同样会产出新个体，因此逐代可见差异。
    """
    from . import gene as G
    top_fp = ""
    if top and isinstance(top.get("gene"), dict):
        top_fp = G.fingerprint(top["gene"])
    for item in scored or []:
        gene = item.get("gene") or {}
        origin = (gene.get("meta") or {}).get("origin", "")
        if origin == "seed":
            continue
        fp = G.fingerprint(gene)
        if fp == top_fp:
            continue
        return {
            "name": gene.get("name", ""),
            "origin": origin,
            "fitness": _num(item.get("fitness")),
            "avg_return_pct": _num(
                (item.get("metrics") or {}).get("avg_return_pct")),
            "valid_fitness": _num((item.get("valid") or {}).get("fitness")),
        }
    return None


def build_decision(*, generation: int, top: dict, data_cfg, mode: str,
                   llm_provider: str = "", ts: int | None = None,
                   confidence=None, population_sig: str = "",
                   best_new: dict | None = None,
                   champion_changed: bool | None = None,
                   dataset_fingerprint: str = "",
                   seed: int | None = None,
                   code_version: str = "",
                   run_id: str = "",
                   gene_map: dict | None = None,
                   evaluated_count: int | None = None,
                   cost_stress: dict | None = None,
                   test_result: dict | None = None,
                   valid_gate: dict | None = None,
                   walk_forward: dict | None = None,
                   population_diversity: dict | None = None,
                   ai_mode: str = "") -> dict:
    ts = int(ts or time.time())
    gene = top.get("gene") or {}
    train = top.get("metrics") or {}
    valid = (top.get("valid") or {}).get("metrics") or {}
    valid_fit = (top.get("valid") or {}).get("fitness")
    name = gene.get("name", "")
    origin = (gene.get("meta") or {}).get("origin", "")
    valid_trades = valid.get("trades")
    has_valid = (isinstance(valid_trades, (int, float))
                 and float(valid_trades or 0) > 0)
    # E7：valid 晋级门槛（gate）——来自 top 或显式传参
    if valid_gate is None:
        valid_gate = {
            "passed": bool(top.get("valid_passed", True)),
            "reason": top.get("valid_reason", ""),
        }
    vp = bool(valid_gate.get("passed", True))
    vreason = str(valid_gate.get("reason", "") or "")
    expected = _num(valid.get("avg_return_pct") if has_valid
                    else train.get("avg_return_pct"))
    basis = "样本外验证段回测" if has_valid else "训练段回测"
    # E1：最差/最好品种收益（旧卡无这些键时 .get() 返回 None，不报错）
    min_ret = train.get("min_return_pct")
    max_ret = train.get("max_return_pct")
    spread = (float(max_ret) - float(min_ret)) if (
        isinstance(min_ret, (int, float)) and isinstance(max_ret, (int, float))
    ) else None
    capital = _initial_capital(data_cfg)
    expected_usdt = _usdt(expected, capital)
    train_usdt = _usdt(train.get("avg_return_pct"), capital)
    valid_usdt = _usdt(valid.get("avg_return_pct"), capital) if has_valid else None
    if expected_usdt is None or capital is None:
        expected_text = f"预期收益 {_pct(expected)}（{basis}）"
    else:
        expected_text = (
            f"预期收益 {_pct(expected)}（≈ {expected_usdt:+.2f} USDT，"
            f"按本金 {_capital_text(capital)} USDT · {basis}）")
    fresh = None
    if isinstance(best_new, dict):
        fresh = {key: best_new.get(key) for key in
                 ("name", "origin", "fitness", "avg_return_pct",
                  "valid_fitness")}
    summary = (
        f"第 {generation} 代冠军 {name}（来源 {origin or '随机'}）"
        f"训练段平均收益 {_pct(train.get('avg_return_pct'))}、"
        f"胜率 {_pct(train.get('win_rate_pct'))}、"
        f"最大回撤 {_pct(train.get('max_dd_pct'))}、"
        f"交易 {train.get('trades', 0)} 笔；"
        f"样本外得分 {'—' if valid_fit is None else round(float(valid_fit), 3)}；"
        f"{expected_text}。"
    )
    # E7：valid 晋级门槛标记（纯披露，不改冠军选择）
    if has_valid:
        summary += (
            f"验证段晋级 {'通过' if vp else '未通过'}；"
            + (f"（{vreason}）。" if not vp else "")
        )
    # E7：test 段只在最终报告打开一次
    if isinstance(test_result, dict) and isinstance(
            test_result.get("metrics"), dict) and test_result.get("metrics"):
        t_ret = test_result["metrics"].get("avg_return_pct")
        t_trades = test_result["metrics"].get("trades")
        t_fit = test_result.get("fitness")
        summary += (
            f"测试段（最终报告唯一一次）收益 {_pct(t_ret)}、"
            f"交易 {t_trades if t_trades is not None else 0} 笔、"
            f"得分 {'—' if t_fit is None else round(float(t_fit), 3)}。"
        )
    if min_ret is not None and max_ret is not None:
        summary += (
            f"最差品种收益 {_pct(min_ret)}、"
            f"收益差 {_pct(spread)}。"
        )
    # E4：累计评估基因次数（纯披露，不影响选择）
    if isinstance(evaluated_count, (int, float)) and int(evaluated_count) >= 0:
        summary += f"已评估 {int(evaluated_count)} 个基因，冠军为 best-of-{int(evaluated_count)}。"
    # E9：种群多样性（纯披露）
    if isinstance(population_diversity, dict) and "avg_distance" in population_diversity:
        us = population_diversity.get("unique_shapes")
        us_pct = f"{float(us) * 100:.1f}%" if isinstance(us, (int, float)) else "—"
        summary += (
            f"种群多样性：{us_pct}唯一形状，"
            f"平均距离 {_num(population_diversity.get('avg_distance'))}。"
        )
    # E8：成本压力衰减（纯展示）
    if isinstance(cost_stress, dict) and "decay_pct" in cost_stress:
        summary += (
            f"成本翻倍后收益 {_pct(cost_stress.get('stressed_ret'))}、"
            f"衰减 {_pct(cost_stress.get('decay_pct'))}。"
        )
    if fresh:
        fit = fresh.get("fitness")
        summary += (
            f"本代最佳新个体 {fresh.get('name')}"
            f"（{fresh.get('origin') or '随机'}，得分 "
            f"{'—' if fit is None else round(float(fit), 3)}）。")
    if champion_changed is False:
        summary += "冠军由精英保留延续，本代未刷新纪录。"
    card = {
        "id": f"dec-{generation}-{ts}",
        "ts": ts,
        "generation": generation,
        "mode": mode,
        "data": {"source": data_cfg.source,
                 "symbols": list(data_cfg.symbols),
                 "interval": data_cfg.interval,
                 "bars": int(data_cfg.bars)},
        "champion": name,
        "origin": origin,
        "fitness": _num(top.get("fitness")),
        "train": {key: _num(train.get(key)) for key in
                  ("avg_return_pct", "win_rate_pct", "max_dd_pct", "trades")},
        "valid": {key: _num(valid.get(key)) for key in
                  ("avg_return_pct", "win_rate_pct", "max_dd_pct", "trades")}
                 | {"fitness": _num(valid_fit)},
        "worst_symbol_return_pct": _num(min_ret),
        "return_spread_pct": _num(spread),
        "evaluated_count": (int(evaluated_count)
                            if isinstance(evaluated_count, (int, float))
                            and int(evaluated_count) >= 0 else None),
        "cost_stress": cost_stress if isinstance(cost_stress, dict) else None,
        # E7：valid 晋级门槛 + test 段（仅最终报告）
        "valid_gate": {"passed": vp, "reason": vreason},
        "test": ({
            "fitness": _num(test_result.get("fitness")),
            "avg_return_pct": _num(test_result["metrics"].get("avg_return_pct")),
            "win_rate_pct": _num(test_result["metrics"].get("win_rate_pct")),
            "max_dd_pct": _num(test_result["metrics"].get("max_dd_pct")),
            "trades": _num(test_result["metrics"].get("trades")),
        } if isinstance(test_result, dict) and isinstance(
            test_result.get("metrics"), dict) and test_result.get("metrics")
            else None),
        # E6：walk-forward 多折结果（仅最终报告，纯展示）
        "walk_forward": walk_forward if isinstance(walk_forward, dict) else None,
        # E9：种群多样性（唯一形状率 / 平均两两距离 / 最近最远，纯披露）
        "population_diversity": (population_diversity
                                 if isinstance(population_diversity, dict)
                                 else None),
        "expected_return_pct": expected,
        "expected_return_basis": basis,
        "initial_capital": capital,
        "expected_return_usdt": expected_usdt,
        "train_return_usdt": train_usdt,
        "valid_return_usdt": valid_usdt,
        "population_sig": str(population_sig or ""),
        "best_new": fresh,
        "champion_changed": champion_changed,
        "gene": _gene_view(gene, gene_map),
        "lineage": lineage(gene, gene_map),
        "dataset_fingerprint": str(dataset_fingerprint or ""),
        "seed": int(seed) if isinstance(seed, (int, float)) else None,
        "code_version": str(code_version or ""),
        "run_id": str(run_id or ""),
        "llm_provider": llm_provider or "",
        # 该代实际生效链路：local_ollama（本地主模型）/ online（在线兜底）/ rule_fallback
        "ai_mode": str(ai_mode or ""),
        "summary": summary,
        "note": "基于历史回测，不代表未来收益；learning 模式不产生订单。",
    }
    if any(v is not None for v in (expected_usdt, train_usdt, valid_usdt)):
        card["usdt_note"] = "USDT 按原始精度收益换算"
    if isinstance(confidence, (int, float)):
        card["confidence"] = round(float(confidence), 4)
    return card


def build_experience(*, generation: int, top: dict, data_cfg,
                     ts: int | None = None) -> dict:
    ts = int(ts or time.time())
    gene = top.get("gene") or {}
    train = top.get("metrics") or {}
    valid = (top.get("valid") or {}).get("metrics") or {}
    name = gene.get("name", "")
    origin = (gene.get("meta") or {}).get("origin", "")
    entry = gene.get("entry") or {}
    exit_ = gene.get("exit") or {}
    title = f"第 {generation} 代 · {name} 的样本内表现"
    observation = (
        f"{data_cfg.source} / {data_cfg.interval} / "
        f"{','.join(data_cfg.symbols)}：训练段收益 {_pct(train.get('avg_return_pct'))}，"
        f"胜率 {_pct(train.get('win_rate_pct'))}，回撤 {_pct(train.get('max_dd_pct'))}，"
        f"交易 {train.get('trades', 0)} 笔。"
    )
    action = (
        f"入场 {entry.get('type', '-')} {json.dumps(entry.get('params') or {}, ensure_ascii=False)}；"
        f"方向 {gene.get('direction', '-')}；"
        f"止损 {exit_.get('sl_pct', '-')}% / 止盈 {exit_.get('tp_pct', '-')}% / "
        f"追踪 {exit_.get('trail_pct', '-')}% / 最长持仓 {exit_.get('max_hold_bars', '-')} 根。"
    )
    result = (
        f"样本外：收益 {_pct(valid.get('avg_return_pct'))}，"
        f"胜率 {_pct(valid.get('win_rate_pct'))}，回撤 {_pct(valid.get('max_dd_pct'))}，"
        f"交易 {valid.get('trades', 0)} 笔。"
        if valid else "样本外：暂无可用的验证段结果。"
    )
    return {
        "id": f"exp-{generation}-{ts}",
        "ts": ts,
        "generation": generation,
        "title": title,
        "market": f"{data_cfg.source} · {data_cfg.interval} · "
                  f"{','.join(data_cfg.symbols)}",
        "observation": observation,
        "action": action,
        "result": result,
        "tags": [origin or "random", data_cfg.source, gene.get("direction", "")],
        "source": "auto",
        "note": "自动记录的历史回测经验，不构成投资建议。",
    }
