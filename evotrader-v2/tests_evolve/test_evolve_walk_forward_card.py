# -*- coding: utf-8 -*-
"""E6 集成缺口回归：walk_forward 透传到决策卡。

team-lead 发现的缺口：
  1. insights.build_decision() 没有 walk_forward 字段 → 补上。
  2. engine._walk_forward_result 从未被赋值 → 补赋值（仅最终报告一次）。
  3. engine.walk_forward() 从未被调用 → 在 _run 最终报告处调用一次。

本测试验证修复后：
  - build_decision 传 walk_forward → card 里有该字段。
  - _run 最终报告后 engine._walk_forward_result 非空（含 folds）。
  - snapshot() 里 walk_forward 有值。
  - 不变量：fitness/冠军排序/批次1字段未变。

纯新增测试文件；不修改任何策略行为。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from evolve import config as C
from evolve import gene as G
from evolve import insights as I
from evolve.engine import EvolutionEngine


def _gene(name="champ", lookback=55):
    g, _ = G.normalize({
        "name": name,
        "entry": {"type": "donchian_break", "params": {"lookback": lookback}},
        "direction": "both",
        "exit": {"sl_pct": 0.018, "tp_pct": 0.06, "trail_pct": 0.012,
                 "max_hold_bars": 160},
        "sizing": {"risk_pct": 0.01},
        "meta": {"origin": "seed", "parents": [], "reason": ""},
    })
    return g


def _engine(tmpdir: str) -> EvolutionEngine:
    cfg = C.EvolveCfg()
    cfg.llm.enabled = False
    cfg.data.source = "synthetic"
    cfg.data.symbols = ["BTCUSDT"]
    cfg.data.bars = 2400
    cfg.evolution.train_frac = 0.7
    cfg.evolution.valid_frac = 0.15
    cfg.evolution.test_frac = 0.15
    cfg.evolution.population_size = 4
    cfg.evolution.generations = 2
    cfg.evolution.walk_forward_folds = 3
    return EvolutionEngine(tmpdir, cfg)


class BuildDecisionWalkForwardTest(unittest.TestCase):
    """build_decision 透传 walk_forward 到 card。"""

    def test_build_decision_includes_walk_forward(self):
        top = {
            "gene": _gene("m-abc"),
            "fitness": 5.73,
            "metrics": {"avg_return_pct": 1.2, "win_rate_pct": 55.0,
                        "max_dd_pct": 2.0, "trades": 20},
            "valid": {"fitness": 0.9,
                      "metrics": {"avg_return_pct": 0.5, "win_rate_pct": 50.0,
                                  "max_dd_pct": 1.0, "trades": 10}},
            "valid_passed": True,
            "valid_reason": "通过",
        }
        wf = {"gene": "m-abc", "folds": 3, "per_fold": [],
              "train_stability": {"mean": 1.0, "spread": 0.5},
              "valid_stability": {"mean": 0.8, "spread": 0.3},
              "note": "多折 walk-forward 展示"}
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning", ts=1,
                                walk_forward=wf)
        self.assertEqual(card["walk_forward"]["folds"], 3)
        self.assertEqual(card["walk_forward"]["gene"], "m-abc")
        self.assertIn("per_fold", card["walk_forward"])

    def test_build_decision_walk_forward_none_backward_compat(self):
        """不传 walk_forward 时字段为 None（向后兼容）。"""
        top = {"gene": _gene("x"), "fitness": 1.0,
               "metrics": {"avg_return_pct": 1, "win_rate_pct": 50,
                           "max_dd_pct": 1, "trades": 10},
               "valid": {"fitness": 0.5,
                         "metrics": {"avg_return_pct": 0.5, "win_rate_pct": 50,
                                     "max_dd_pct": 1, "trades": 10}},
               "valid_passed": True, "valid_reason": "通过"}
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning", ts=1)
        self.assertIsNone(card["walk_forward"])
        # 批次1字段仍在
        self.assertIn("dataset_fingerprint", card)
        self.assertIn("evaluated_count", card)
        self.assertIn("cost_stress", card)


class RunPopulatesWalkForwardTest(unittest.TestCase):
    """_run 最终报告后 _walk_forward_result 非空；snapshot 有值。"""

    def test_run_populates_walk_forward(self):
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.run_blocking(2)
            wf = eng._walk_forward_result
            self.assertIsNotNone(wf, "最终报告后 walk_forward 不应为 None")
            self.assertEqual(wf["folds"], 3)
            self.assertIn("per_fold", wf)
            self.assertGreater(len(wf["per_fold"]), 0,
                               "至少应有一个标的的折结果")
            # snapshot 透传
            snap = eng.snapshot()
            self.assertIsNotNone(snap["walk_forward"])
            self.assertEqual(snap["walk_forward"]["folds"], 3)
            # 最新决策卡（前端读的位置）应含 walk_forward + test + valid_gate
            from evolve import store
            cards = store.load_decisions(td, limit=10)
            self.assertGreater(len(cards), 0)
            latest = cards[0]
            self.assertTrue(latest.get("is_final_report"),
                            "最新卡应为 final_report（含 walk_forward/test）")
            self.assertEqual((latest.get("walk_forward") or {}).get("folds"), 3,
                             "最新卡应含 walk_forward")
            self.assertIn("per_fold", latest.get("walk_forward") or {})
            self.assertIn("test", latest)
            self.assertIn("valid_gate", latest)
            # 批次1字段保留
            for key in ("worst_symbol_return_pct", "evaluated_count",
                        "cost_stress", "dataset_fingerprint", "lineage"):
                self.assertIn(key, latest, f"批次1字段 {key} 应保留")
            # 最新决策卡（前端读的位置）应含 walk_forward + test + valid_gate
            from evolve import store
            cards = store.load_decisions(td, limit=10)
            self.assertGreater(len(cards), 0)
            latest = cards[0]
            self.assertTrue(latest.get("is_final_report"),
                            "最新卡应为 final_report")
            self.assertEqual((latest.get("walk_forward") or {}).get("folds"), 3,
                             "最新卡应含 walk_forward")
            self.assertIn("per_fold", latest.get("walk_forward") or {})
            self.assertIn("test", latest)
            self.assertIn("valid_gate", latest)
            # 批次1字段保留
            for key in ("worst_symbol_return_pct", "evaluated_count",
                        "cost_stress", "dataset_fingerprint", "lineage"):
                self.assertIn(key, latest, f"批次1字段 {key} 应保留")

    def test_walk_forward_not_per_generation(self):
        """walk_forward 只在最终报告算一次，不每代算。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            calls = []
            orig = eng.walk_forward
            def spy(g, folds=3):
                calls.append((g, folds))
                return orig(g, folds=folds)
            eng.walk_forward = spy
            eng.run_blocking(2)
            self.assertEqual(len(calls), 1,
                             f"walk_forward 应只在最终报告调一次，实际 {len(calls)}")


class InvariantsStillHeldTest(unittest.TestCase):
    """不变量：fitness/冠军排序/批次1字段未变。"""

    def test_fitness_formula_unchanged(self):
        from evolve import backtest as BT
        cfg = BT.FitnessCfg()
        m = {"avg_return_pct": 5.0, "win_rate_pct": 55.0,
             "max_dd_pct": 2.0, "trades": 10}
        manual = (5.0 * cfg.return_weight + 55.0 * cfg.win_weight
                  - 2.0 * cfg.dd_penalty)
        self.assertEqual(BT.fitness(m, cfg), round(manual, 3))

    def test_champion_order_train_fitness_only(self):
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.population = [_gene(f"g{i}", lookback=40 + i * 5)
                               for i in range(6)]
            scored = eng.score_population(emit=False)
            fits = [x["fitness"] for x in scored]
            self.assertEqual(fits, sorted(fits, reverse=True))


if __name__ == "__main__":
    unittest.main()
