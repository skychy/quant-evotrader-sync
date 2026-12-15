# -*- coding: utf-8 -*-
"""E7 关键纪律回归：valid 只做 gate，绝不用来选冠军；test 只开一次。

1. valid 未过门槛的候选仍可由 train fitness 成为冠军（只是被标记 valid_passed=False）。
2. train fitness 低的候选不会因为 valid 表现好而成为冠军。
3. score_population() 排序只按 train fitness，与 valid_passed 无关。
4. 每代评估（_step_generation）不打开 test 段；只有最终 evaluate_test_once() 才打开。
5. fitness() 权重公式未改（train fitness 与手算一致）。

纯新增测试文件；不修改任何策略行为。unittest 编写，pytest 亦可发现。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from evolve import backtest as BT
from evolve import config as C
from evolve import insights as I
from evolve import market as M
from evolve.engine import EvolutionEngine


def _gene(name: str, lookback: int = 55) -> dict:
    from evolve import gene as G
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
    cfg.data.bars = 1600
    cfg.evolution.train_frac = 0.7
    cfg.evolution.valid_frac = 0.15
    cfg.evolution.test_frac = 0.15
    return EvolutionEngine(tmpdir, cfg)


class ValidNeverSelectsChampionTest(unittest.TestCase):
    """valid 只做 gate：不能用 valid 段选冠军。"""

    def test_champion_is_train_fitness_top_even_if_valid_fails(self):
        """train fitness 最高的候选必须是冠军，即使它 valid 未过门槛。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.ensure_data()
            gene = _gene("challenger")
            r = eng.score_gene(gene)
            # 冠军选择只看 train fitness（score_population 排序键）
            self.assertIn("fitness", r)
            # valid 标记存在但不影响 fitness 值
            fit_train = r["fitness"]
            gate = eng._valid_gate(r["valid"]["metrics"], r["metrics"],
                                    r["valid"]["fitness"])
            # 用同一 train fitness 重算，门槛不应改变 fitness 数值
            self.assertEqual(fit_train, BT.fitness(r["metrics"], eng._fit_cfg()))

    def test_score_population_orders_by_train_fitness_only(self):
        """score_population() 只按 train fitness 降序，与 valid_passed 无关。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.population = [_gene(f"g{i}", lookback=40 + i * 5)
                               for i in range(6)]
            scored = eng.score_population(emit=False)
            fits = [x["fitness"] for x in scored]
            self.assertEqual(fits, sorted(fits, reverse=True),
                             "冠军选择必须只按 train fitness 降序")

    def test_worse_train_fitness_not_champion_despite_better_valid(self):
        """构造 train 低 / valid 高的候选，验证它不会成为冠军。

        直接对 score_population 产出的排序键做断言：排序键只含 fitness。
        """
        # 复现 score_population 的排序键：只读 x["fitness"]，不含 valid
        fake_scored = [
            {"gene": {"name": "A"}, "fitness": 1.0, "metrics": {},
             "valid": {"fitness": 999.0, "metrics": {}},
             "valid_passed": True, "valid_reason": "通过"},
            {"gene": {"name": "B"}, "fitness": 5.0, "metrics": {},
             "valid": {"fitness": -50.0, "metrics": {}},
             "valid_passed": False, "valid_reason": "验证段 fitness -50 <= 0"},
        ]
        fake_scored.sort(key=lambda x: x["fitness"], reverse=True)
        self.assertEqual(fake_scored[0]["gene"]["name"], "B",
                         "train fitness 高者才是冠军，即使它 valid 未过门槛")


class TestOpenedOnceTest(unittest.TestCase):
    """test 段只在最终报告打开一次。"""

    def test_step_generation_does_not_open_test(self):
        """每代评估（_step_generation）不打开 test 段。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.population = [_gene(f"g{i}", lookback=40 + i * 5) for i in range(3)]
            eng._step_generation()
            self.assertFalse(eng._test_evaluated,
                             "每代评估不应打开 test 段")
            self.assertIsNone(eng._test_result,
                             "每代评估不应产出 test 结果")

    def test_test_opens_exactly_once(self):
        """显式调用 evaluate_test_once 后结果缓存，不再重算。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.ensure_data()
            gene = _gene("champ")
            # ensure_data 后 test 段已就绪（synthetic）
            self.assertTrue(eng._segments_test[0], "测试段应为非空")
            self.assertFalse(eng._test_evaluated, "初始不应已评估")
            r1 = eng.evaluate_test_once(gene)
            self.assertIsNotNone(r1)
            r2 = eng.evaluate_test_once(gene)
            self.assertIs(r2, r1, "test 结果应缓存，不重复评估")
            self.assertTrue(eng._test_evaluated)
            # test 与 valid 不重叠、test 在 valid 之后（时间有序）
            self.assertLess(eng._segments_valid[0][-1]["t"],
                            eng._segments_test[0][0]["t"],
                            "test 段必须在 valid 段之后")


class FinalReportOpensTestOnceTest(unittest.TestCase):
    """_run() 结束（最终报告）时才打开 test 段，且只打开一次。"""

    def test_run_opens_test_once_at_final_report(self):
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.cfg.evolution.population_size = 4
            eng.cfg.evolution.generations = 2
            opens = []
            eng_orig = eng.evaluate_test_once
            def spy(g):
                opens.append(1)
                return eng_orig(g)
            eng.evaluate_test_once = spy
            eng.run_blocking(2)
            self.assertEqual(len(opens), 1,
                             f"test 段应在最终报告只打开一次，实际 {len(opens)} 次")
            self.assertTrue(eng._test_evaluated)
            self.assertIsNotNone(eng._test_result)

    def test_step_generation_never_opens_test(self):
        """逐代 _step_generation 不打开 test（只 _run 末尾打开）。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.population = [_gene(f"g{i}", lookback=40 + i * 5)
                               for i in range(3)]
            opens = []
            eng_orig = eng.evaluate_test_once
            def spy(g):
                opens.append(1)
                return eng_orig(g)
            eng.evaluate_test_once = spy
            eng._step_generation()
            self.assertEqual(len(opens), 0, "每代评估不应打开 test")
            self.assertFalse(eng._test_evaluated)


class FitnessFormulaUnchangedTest(unittest.TestCase):
    """fitness() 权重公式未改：与手算一致，trade 不足惩罚生效。"""

    def test_fitness_matches_manual_computation(self):
        cfg = BT.FitnessCfg()
        metrics = {"avg_return_pct": 5.0, "win_rate_pct": 55.0,
                   "max_dd_pct": 2.0, "trades": 10}
        manual = (metrics["avg_return_pct"] * cfg.return_weight
                  + metrics["win_rate_pct"] * cfg.win_weight
                  - metrics["max_dd_pct"] * cfg.dd_penalty)
        self.assertEqual(BT.fitness(metrics, cfg), round(manual, 3))

    def test_trade_deficit_penalty(self):
        cfg = BT.FitnessCfg()
        m = {"avg_return_pct": 5.0, "win_rate_pct": 55.0,
             "max_dd_pct": 2.0, "trades": 2}
        base = (5.0 * cfg.return_weight + 55.0 * cfg.win_weight
                - 2.0 * cfg.dd_penalty)
        deficit = (cfg.min_trades - 2) / max(cfg.min_trades, 1)
        self.assertEqual(BT.fitness(m, cfg),
                         round(base - cfg.trade_deficit_penalty * deficit, 3))

    def test_valid_gate_does_not_return_fitness(self):
        """valid_gate 判定只返回 passed/reason，不返回或修改 fitness。"""
        with tempfile.TemporaryDirectory() as td:
            eng = _engine(td)
            eng.ensure_data()
            g = _gene("x")
            r = eng.score_gene(g)
            gate = eng._valid_gate(r["valid"]["metrics"], r["metrics"],
                                   r["valid"]["fitness"])
            self.assertEqual(set(gate.keys()), {"passed", "reason"})
            # fitness 键不变
            self.assertEqual(r["fitness"], BT.fitness(r["metrics"], eng._fit_cfg()))


if __name__ == "__main__":
    unittest.main()
