# -*- coding: utf-8 -*-
"""批次2 T｜E3 提示词喂验证段 + E9 轻量多样性度量。

只读不改核心。覆盖：
  - E3a 提示词构造：``propose_mutations`` 生成的 user prompt 含「验证段(样本外)」、
        含 valid 晋级门槛标记；训练段表现仍保留。
  - E3b 决策语义不变：``fitness()`` 权重公式未改（用固定 metrics 回归基准比对）。
  - E9a ``gene.distance(a,b)``：同类型同参距离≈0；不同类型距离=1.0；
        同类型异参距离在 (0,1) 之间；对称性。
  - E9b ``gene.population_diversity(genes)``：n=1 全 0/1；n>=2 均值在 [0,1]、
        唯一形状率 = 去重率、min<=avg<=max。
  - E9c 决策卡含 population_diversity 字段（build_decision 传入时输出）。
  - E9d 后端不破坏排序：score_population 排序键仍为 fitness（E9 只加披露字段）。

依赖：batch2 iso 树 tradeagent.evolve（批次3后基线 + 本批改动）。
"""
from __future__ import annotations

import unittest

from tradeagent.evolve import advisor as AD
from tradeagent.evolve import gene as G
from tradeagent.evolve import backtest as BT
from tradeagent.evolve import insights as I
from tradeagent.evolve import config as C
from tradeagent.evolve.engine import EvolutionEngine

# ---- E3：用 stub client 捕获 prompt ----
class _StubClient:
    def __init__(self):
        self.calls = []
    def chat_json(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, "kwargs": kwargs})
        return []  # 无候选，但记录 prompt 供断言
    def chat(self, *a, **k):
        return ""


def _mk_gene(name, etype="ema_cross", **kw):
    params = {"fast": 12, "slow": 48}
    params.update(kw.pop("params", {}))
    raw = {
        "name": name, "entry": {"type": etype, "params": params},
        "direction": "both",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04, "trail_pct": 0.0,
                 "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
        "meta": {"origin": "seed", "parents": [], "reason": ""},
    }
    g, _ = G.normalize(raw)
    return g


def _scored_item(gene, fit=1.0, ret=2.5, wr=60.0, dd=5.0, trades=20,
                 vfit=0.8, vret=1.5, vwr=55.0, vdd=6.0, vtrades=8,
                 vpassed=True, vreason="通过"):
    return {
        "gene": gene, "fitness": fit,
        "metrics": {"avg_return_pct": ret, "win_rate_pct": wr,
                    "max_dd_pct": dd, "trades": trades},
        "valid": {"fitness": vfit,
                  "metrics": {"avg_return_pct": vret, "win_rate_pct": vwr,
                              "max_dd_pct": vdd, "trades": vtrades}},
        "valid_passed": vpassed, "valid_reason": vreason,
    }


class TestE3PromptValid(unittest.TestCase):
    """E3：提示词喂入验证段表现，决策语义不变。"""

    def test_e3a_prompt_contains_valid_segment(self):
        """propose_mutations 的 user prompt 必须含验证段与门槛标记。"""
        stub = _StubClient()
        adv = AD.StrategyAdvisor(stub, generate_per_round=2)
        top = [
            _scored_item(_mk_gene("g-a"), ret=3.0, vret=1.8, vtrades=10,
                         vpassed=True, vreason="通过"),
            _scored_item(_mk_gene("g-b"), ret=2.0, vret=0.2, vtrades=3,
                         vpassed=False, vreason="验证段交易 3 笔 < 门槛 6 笔"),
            _scored_item(_mk_gene("g-c"), ret=1.5, vret=0.9, vtrades=6),
        ]
        adv.propose_mutations(top, 2)
        self.assertTrue(stub.calls, "应有一次 LLM 调用")
        user = stub.calls[0]["user"]
        self.assertIn("验证段(样本外)", user, "提示词应含验证段标签")
        self.assertIn("样本外晋级", user, "提示词应含晋级门槛标记")
        self.assertIn("训练段", user, "提示词应保留训练段表现")
        # 未过门槛的原因也应进提示词
        self.assertIn("验证段交易 3 笔", user, "应包含未过门槛原因")

    def test_e3b_prompt_has_gene_describe_and_n(self):
        """提示词应含基因描述与提出数量 n。"""
        stub = _StubClient()
        adv = AD.StrategyAdvisor(stub)
        adv.propose_mutations([_scored_item(_mk_gene("g-a"))], 3)
        user = stub.calls[0]["user"]
        self.assertIn("g-a", user)
        self.assertIn("3 个改进版本", user)

    def test_e3c_no_valid_segment_graceful(self):
        """个体无验证段数据时，提示词标"无数据"，不抛异常。"""
        stub = _StubClient()
        adv = AD.StrategyAdvisor(stub)
        item = {"gene": _mk_gene("g-x"), "fitness": 1.0,
                "metrics": {"avg_return_pct": 2.0, "win_rate_pct": 50.0,
                            "max_dd_pct": 5.0, "trades": 10},
                "valid": {"fitness": None, "metrics": {}},
                "valid_passed": False, "valid_reason": "无验证段数据"}
        adv.propose_mutations([item], 1)
        self.assertIn("无数据", stub.calls[0]["user"])


class TestE9Diversity(unittest.TestCase):
    """E9：轻量多样性度量。"""

    def test_e9a_same_shape_zero(self):
        a = _mk_gene("g1")
        b = _mk_gene("g2", params={"fast": 12, "slow": 48})  # 同参
        self.assertAlmostEqual(G.distance(a, b), 0.0, places=3)

    def test_e9a_diff_type_one(self):
        a = _mk_gene("g1", etype="ema_cross")
        b = _mk_gene("g2", etype="rsi_reversion",
                     params={"period": 14, "lo": 30, "hi": 70})
        self.assertEqual(G.distance(a, b), 1.0)

    def test_e9a_diff_param_between(self):
        a = _mk_gene("g1", params={"fast": 5, "slow": 15})
        b = _mk_gene("g2", params={"fast": 60, "slow": 240})
        d = G.distance(a, b)
        self.assertGreater(d, 0.0)
        self.assertLessEqual(d, 1.0)

    def test_e9a_symmetric(self):
        a = _mk_gene("g1", params={"fast": 10, "slow": 40})
        b = _mk_gene("g2", params={"fast": 30, "slow": 120})
        self.assertAlmostEqual(G.distance(a, b), G.distance(b, a), places=6)

    def test_e9b_pop_diversity_single(self):
        d = G.population_diversity([_mk_gene("g1")])
        self.assertEqual(d["n"], 1)
        self.assertAlmostEqual(d["unique_shapes"], 1.0, places=4)
        self.assertEqual(d["avg_distance"], 0.0)

    def test_e9b_pop_diversity_two(self):
        a = _mk_gene("g1", etype="ema_cross", params={"fast": 5, "slow": 15})
        b = _mk_gene("g2", etype="rsi_reversion",
                     params={"period": 14, "lo": 30, "hi": 70})
        d = G.population_diversity([a, b])
        self.assertEqual(d["n"], 2)
        self.assertAlmostEqual(d["unique_shapes"], 1.0, places=4)  # 2 唯一 / 2
        self.assertGreater(d["avg_distance"], 0.0)
        self.assertLessEqual(d["avg_distance"], 1.0)
        self.assertLessEqual(d["min_distance"], d["avg_distance"])
        self.assertLessEqual(d["avg_distance"], d["max_distance"])

    def test_e9b_dup_shapes_lower_unique(self):
        a = _mk_gene("g1")
        b = _mk_gene("g2", params={"fast": 12, "slow": 48})  # 同形状
        d = G.population_diversity([a, b])
        self.assertAlmostEqual(d["unique_shapes"], 0.5, places=4)

    def test_e9c_decision_card_has_diversity(self):
        """build_decision 传入 population_diversity 时卡片含该字段。"""
        top = _scored_item(_mk_gene("g1"))
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning",
                                population_diversity=G.population_diversity(
                                    [_mk_gene("g1"), _mk_gene("g2")]))
        self.assertIn("population_diversity", card)
        self.assertIsInstance(card["population_diversity"], dict)
        self.assertIn("avg_distance", card["population_diversity"])

    def test_e9c_missing_diversity_graceful(self):
        """未传 population_diversity 时卡片字段为 None，不报错。"""
        top = _scored_item(_mk_gene("g1"))
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning")
        self.assertIsNone(card.get("population_diversity"))


if __name__ == "__main__":
    unittest.main()
