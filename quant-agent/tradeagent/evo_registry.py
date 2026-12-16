# -*- coding: utf-8 -*-
"""进化交易员（EvoTrader）推送策略的注册、合并、中文解释与三段式晋升。

架构
----
evotrader-v2（8777）把优化后的冠军基因写成「进化策略」文件，
quant-agent（8787 live / 8788 sim）启动与每次读取策略库时把它合并进来。

**关键**：进化策略必须注册进 ``strategies.REGISTRY`` **和** ``BUILDERS``
才能被 ``spec_of()`` / ``build_strategy()`` / ``update_slot()`` 识别并挂载执行
—— 否则「策略库没有该策略」直接报错，卡都渲染不出来。

三段式晋升（参考 Freqtrade / Hummingbot）：
  evotrader(8777) → 只写 SIM 库（/opt/quant-agent/data/sim/）
  → 人工在模拟盘卡片点「晋升至实盘」→ 才写 LIVE 库（/opt/quant-agent/data/live/）
  实盘绝不自动覆盖运行中槽位。

数据文件：
  <env_data_dir>/evotrader_strategies.json
    sim: /opt/quant-agent/data/sim/evotrader_strategies.json
    live: /opt/quant-agent/data/live/evotrader_strategies.json
  （live 与 sim 各一份，隔离晋升；共享元数据仍可读）

每个条目（与 /api/strategies 卡片字段对齐）：
  {
    "strategy_id", "name"(evo_...), "title", "category"="evotrader",
    "source"="evotrader", "entry_type", "params", "exit", "sizing",
    "metrics": {win_rate, sharpe, avg_return, max_drawdown, trades, fitness},
    "generation", "created_at", "enabled", "env"="sim"|"live",
    "explain": {中文策略说明书}
  }
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("tradeagent.evo_registry")

# Spec 是 frozen dataclass，不能挂额外属性 —— 用模块级 dict 存进化元数据
EVO_META: dict[str, dict] = {}
EVO_EXPLAIN: dict[str, dict] = {}
EVO_NAMES: set[str] = set()

# 中文底层基类模板（与内置策略的中文原理解释对齐）
_BASE_EXPLAIN = {
    "ema_cross": "双均线交叉：快线 EMA 上穿慢线做多、下穿做空，捕捉趋势启动。",
    "rsi_reversion": "RSI 超买超卖回归：RSI 进入超卖区反弹做多、超买区回落做空。",
    "donchian_break": "唐奇安通道突破：价格突破 N 根最高/最低做顺势突破。",
    "macd_cross": "MACD 金叉死叉：快慢线交叉 + 柱状图动能确认。",
    "atr_trend": "ATR 趋势跟踪：以 ATR 波动缩放趋势跟踪与止损。",
}
_BASE_MARKET = {
    "ema_cross": "趋势", "rsi_reversion": "震荡", "donchian_break": "突破",
    "macd_cross": "趋势", "atr_trend": "趋势",
}


def env_data_dir(env: str = "") -> Path:
    """当前环境的策略库数据目录。

    优先 EVOLVE_DATA_DIR（测试/自定义部署）；即使指定了根目录，
    仍按 env 分子目录（sim/live），保证两环境策略库隔离。
    否则按 env 判断：live → /opt/quant-agent/data/live，sim → .../data/sim。
    """
    kind = "live" if env == "live" else "sim"
    override = os.environ.get("EVOLVE_DATA_DIR", "").strip()
    if override:
        return Path(override) / kind
    return Path("/opt/quant-agent/data") / kind


def strategies_path(env: str = "") -> Path:
    return env_data_dir(env) / "evotrader_strategies.json"


# --------------------------------------------------------------------------- #
# 读
# --------------------------------------------------------------------------- #
def load_evo_strategies(env: str = "") -> list[dict]:
    """读取当前环境的进化策略列表。文件缺失/损坏返回空列表。"""
    p = strategies_path(env)
    if not p.exists():
        return []
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("进化策略文件损坏，忽略：%s", p)
        return []
    if isinstance(doc, dict):
        doc = doc.get("strategies", [])
    if not isinstance(doc, list):
        return []
    return [d for d in doc if isinstance(d, dict)]


def register_into(registry: dict, builders: dict, *, env: str = "") -> int:
    """把进化策略注册进 REGISTRY 与 BUILDERS（作为合法可执行策略）。

    重复注册（同名已存在）会更新参数。返回成功注册的数量。
    """
    from .strategies import Spec, Param  # noqa: PLC0415

    n = 0
    for item in load_evo_strategies(env):
        name = str(item.get("name") or "").strip()
        if not name or not name.startswith("evo_"):
            continue
        entry_type = str(item.get("entry_type") or "").strip()
        if not entry_type:
            continue
        base_cls = _find_base(entry_type)
        params = item.get("params") or {}
        exit_cfg = item.get("exit") or {}
        sizing = item.get("sizing") or {}

        param_list: list[Param] = []
        if base_cls is not None:
            param_list = list(getattr(base_cls.spec, "params", []) or [])
        param_list.extend([
            Param("stop_pct", "止损%", float, float(exit_cfg.get("sl_pct", 0.012)),
                  0.002, 0.08, 0.002, "单笔止损距离"),
            Param("tp_pct", "止盈%", float, float(exit_cfg.get("tp_pct", 0.04)),
                  0.0, 0.30, 0.01, "单笔止盈距离"),
            Param("trail_pct", "追踪%", float, float(exit_cfg.get("trail_pct", 0.0)),
                  0.0, 0.05, 0.005, "移动追踪止损"),
            Param("max_hold_bars", "最大持仓K线", int, int(exit_cfg.get("max_hold_bars", 96)),
                  8, 500, 8, "超过则平仓"),
            Param("risk_pct", "单笔风险%", float, float(sizing.get("risk_pct", 0.01)),
                  0.002, 0.05, 0.001, "单笔风险占权益"),
        ])

        explain = item.get("explain") or build_chinese_explain(item)
        spec = Spec(
            name=name,
            title=str(item.get("title") or name),
            category="evotrader",
            desc=explain.get("summary", f"进化交易员策略 · 第 {item.get('generation','?')} 代"),
            params=param_list,
            bars=int(item.get("bars") or 65),
            stop_hint=float(exit_cfg.get("sl_pct", 0.012)),
            risk_note=explain.get("risk_rule", "进化策略 · 由 evotrader-v2 遗传算法优化推送"),
        )
        # Spec 是 frozen dataclass，不能挂属性 —— 元数据存模块级 dict
        EVO_META[name] = item
        EVO_EXPLAIN[name] = explain
        registry[name] = spec
        if base_cls is not None:
            builders[name] = base_cls   # 用底层基类的 signals() 执行
        n += 1

    # 记录进化策略名集合（模块级，不改 registry 类型）
    names = {str(it.get("name") or "") for it in load_evo_strategies(env)
             if str(it.get("name") or "").startswith("evo_")}
    EVO_NAMES.clear()
    EVO_NAMES.update(names)
    return n


def _find_base(entry_type: str):
    from . import strategies as S  # noqa: PLC0415
    mapping = {
        "ema_cross": "EmaCross", "rsi_reversion": "RsiReversal",
        "donchian_break": "DonchianBreak", "macd_cross": "MacdCross",
        "atr_trend": "AdxTrend",
    }
    cls_name = mapping.get(entry_type)
    if not cls_name:
        return None
    return getattr(S, cls_name, None)


# --------------------------------------------------------------------------- #
# 中文策略解释（对齐内置策略）
# --------------------------------------------------------------------------- #
def build_chinese_explain(item: dict) -> dict:
    """自动生成标准化的中文策略说明书。

    返回 {
      "summary": 一句话摘要,
      "market": 适用行情[趋势/震荡/突破],
      "principle": 底层基类中文原理,
      "params_vs_default": [{key,label,value,default,delta}],
      "risk_rule": 止损风控规则,
    }
    """
    entry_type = str(item.get("entry_type") or "")
    base = _BASE_EXPLAIN.get(entry_type, f"底层基类 {entry_type}，由遗传算法优化参数。")
    market = _BASE_MARKET.get(entry_type, "趋势")
    params = item.get("params") or {}
    exit_cfg = item.get("exit") or {}
    sizing = item.get("sizing") or {}

    # 参数对比默认值（仅对比有意义的入场参数）
    base_cls = _find_base(entry_type)
    default_params = dict(base_cls.spec.defaults) if base_cls is not None else {}
    cmp_rows = []
    for k, v in (params or {}).items():
        if k in ("stop_pct", "tp_pct", "trail_pct", "max_hold_bars", "risk_pct"):
            continue
        d = default_params.get(k)
        if d is None:
            continue
        try:
            delta = float(v) - float(d)
            delta_txt = f"{delta:+.0f}" if abs(delta) >= 1 else f"{delta:+.2f}"
        except (TypeError, ValueError):
            delta_txt = "—"
        label = str(getattr(base_cls.spec, "params", []) and
                    next((p.label for p in base_cls.spec.params if p.key == k), k))
        cmp_rows.append({"key": k, "label": label, "value": v,
                         "default": d, "delta": delta_txt})

    sl = float(exit_cfg.get("sl_pct", 0.012))
    tp = float(exit_cfg.get("tp_pct", 0.04))
    risk = float(sizing.get("risk_pct", 0.01))
    summary = (
        f"进化交易员推送 · 第 {item.get('generation','?')} 代 · "
        f"适用【{market}】· 单笔风险 {risk*100:.1f}% · "
        f"止损 {sl*100:.1f}% / 止盈 {tp*100:.1f}%"
    )
    return {
        "summary": summary,
        "market": market,
        "principle": base,
        "params_vs_default": cmp_rows,
        "risk_rule": (f"单笔止损 {sl*100:.1f}% 触发强平；止盈 {tp*100:.1f}%；"
                      f"追踪 {float(exit_cfg.get('trail_pct',0))*100:.1f}%；"
                      f"最大持仓 {int(exit_cfg.get('max_hold_bars',96))} 根K线。"),
    }


# --------------------------------------------------------------------------- #
# 写：给 evotrader-v2 调用（推送一条进化策略到 SIM 库）
# --------------------------------------------------------------------------- #
def upsert_strategy(item: dict, *, env: str = "sim") -> dict:
    """写入/更新一条进化策略到指定环境的策略库。

    默认只写 SIM 库（三段式：evotrader→sim→人工晋升→live）。
    幂等：同名覆盖；保留其它条目。
    """
    p = strategies_path(env)
    p.parent.mkdir(parents=True, exist_ok=True)
    items = load_evo_strategies(env)
    name = str(item.get("name") or "").strip()
    import hashlib  # noqa: PLC0415
    if not item.get("strategy_id"):
        item["strategy_id"] = "evo_" + hashlib.sha1(name.encode()).hexdigest()[:8]
    item.setdefault("created_at", time.time())
    item.setdefault("enabled", True)
    item.setdefault("source", "evotrader")
    item.setdefault("category", "evotrader")
    item.setdefault("origin", "evotrader")
    item["env"] = env
    # 自动生成中文解释
    if not item.get("explain"):
        item["explain"] = build_chinese_explain(item)

    replaced = False
    for i, it in enumerate(items):
        if str(it.get("name") or "") == name:
            items[i] = item
            replaced = True
            break
    if not replaced:
        items.append(item)
    p.write_text(json.dumps({"strategies": items, "updated_at": time.time()},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("进化策略已写入 %s（env=%s）：%s（共 %d 条）", p, env, name, len(items))
    return item


def promote_to_live(name: str) -> dict | None:
    """三段式晋升：把 SIM 库的某条策略复制到 LIVE 库（人工确认触发）。

    返回晋升后的条目；找不到返回 None。**绝不覆盖运行中槽位**（只新增/更新库条目）。
    """
    src = None
    for it in load_evo_strategies("sim"):
        if str(it.get("name") or "") == name:
            src = it
            break
    if src is None:
        return None
    live_item = dict(src)
    live_item["env"] = "live"
    live_item["promoted_at"] = time.time()
    return upsert_strategy(live_item, env="live")
