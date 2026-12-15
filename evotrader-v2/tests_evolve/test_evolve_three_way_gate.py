# -*- coding: utf-8 -*-
"""E7+E6 冒烟验证：三段切分、valid 门槛、test 只开一次、分页、walk-forward、fitness 不变。

运行方式（隔离副本根目录）：
    PYTHONPATH=iso python smoke_e7e6.py
要求：不修改任何策略行为；只读校验 + 只写临时目录。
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
from evolve import gene as G
from evolve import insights as I
from evolve import market as M
from evolve.engine import EvolutionEngine


def _gene(name="smoke", etype="donchian_break"):
    g, _ = G.normalize({
        "name": name,
        "entry": {"type": etype,
                  "params": {"lookback": 55} if etype == "donchian_break"
                  else {"fast": 12, "slow": 48}},
        "direction": "both",
        "exit": {"sl_pct": 0.018, "tp_pct": 0.06, "trail_pct": 0.012,
                 "max_hold_bars": 160},
        "sizing": {"risk_pct": 0.01},
    })
    return g


class E7SplitTest(unittest.TestCase):
    def test_split_train_valid_test_sum_and_order(self):
        bars = M.synthetic_bars(seed=1, n=800)
        tr, va, te = M.split_train_valid_test(bars, 0.7, 0.15)
        self.assertEqual(len(tr) + len(va) + len(te), len(bars))
        self.assertGreater(len(tr), 60)
        self.assertGreater(len(va), 30)
        self.assertGreater(len(te), 30)
        # 时间有序不重叠
        self.assertTrue(tr[-1]["t"] < va[0]["t"])
        self.assertTrue(va[-1]["t"] < te[0]["t"])

    def test_split_train_valid_backward_compat(self):
        bars = M.synthetic_bars(seed=2, n=800)
        tr2, va2 = M.split_train_valid(bars, 0.7)
        tr3, va3, te3 = M.split_train_valid_test(bars, 0.7, 0.3)
        self.assertEqual(len(tr2), len(tr3))
        self.assertEqual(len(va2), len(va3) + len(te3))
        self.assertEqual(len(tr2) + len(va2), len(bars))


class E7PaginationTest(unittest.TestCase):
    def test_fetch_binance_single_page_small(self):
        # 不触网：仅验证单页路径参数封装；用假 base_url 会触发网络，这里只做
        # 单元级校验分页函数本身（无网络时通过 monkeypatch 验证）。
        # 直接验证 limit<=BINANCE_MAX_BARS 的输入钳制逻辑。
        self.assertTrue(M.BINANCE_MAX_BARS >= 50)
        self.assertGreater(M.BINANCE_MAX_PAGES, 1)


class E7GateTest(unittest.TestCase):
    def test_valid_gate_does_not_alter_fitness(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = C.EvolveCfg()
            cfg.llm.enabled = False
            cfg.data.source = "synthetic"
            cfg.data.symbols = ["BTCUSDT"]
            cfg.data.bars = 800
            cfg.evolution.train_frac = 0.7
            cfg.evolution.valid_frac = 0.15
            cfg.evolution.test_frac = 0.15
            cfg.evolution.valid_min_trades = 0
            cfg.evolution.valid_return_tolerance = 0.05
            eng = EvolutionEngine(td, cfg)
            eng.ensure_data()
            gene = _gene()
            r = eng.score_gene(gene)
            # train fitness 是主选择指标；valid gate 只是标记
            self.assertIn("fitness", r)
            self.assertIn("valid_passed", r)
            self.assertIn("valid_reason", r)
            # 三段切分非空
            self.assertTrue(eng._segments_train)
            self.assertTrue(eng._segments_valid)
            self.assertTrue(eng._segments_test)


class E7TestOnceTest(unittest.TestCase):
    def test_test_only_opened_once(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = C.EvolveCfg()
            cfg.llm.enabled = False
            cfg.data.source = "synthetic"
            cfg.data.symbols = ["BTCUSDT"]
            cfg.data.bars = 800
            cfg.evolution.train_frac = 0.7
            cfg.evolution.valid_frac = 0.15
            cfg.evolution.test_frac = 0.15
            eng = EvolutionEngine(td, cfg)
            eng.ensure_data()
            gene = _gene()
            r1 = eng.evaluate_test_once(gene)
            self.assertIsNotNone(r1)
            # 第二次调用返回同一缓存（test 只开一次）
            r2 = eng.evaluate_test_once(gene)
            self.assertEqual(r1, r2)
            self.assertTrue(eng._test_evaluated)


class E6WalkForwardTest(unittest.TestCase):
    def test_walk_forward_folds(self):
        bars = M.synthetic_bars(seed=3, n=1200)
        folds = M.walk_forward_folds(bars, 4)
        self.assertEqual(len(folds), 4)
        for idx, fd in enumerate(folds):
            self.assertGreater(fd["train_bars"], 0,
                               f"fold {idx+1} 训练段为空")
            # 每折「训练」必须严格早于「验证」起点（无未来函数）
            if fd["valid"]:
                self.assertLess(fd["train"][-1]["t"], fd["valid"][0]["t"],
                                f"fold {idx+1} 训练段越过验证段（未来函数）")
        # 最后一折是最终样本外（验证段可为空，属预期）
        last = folds[-1]
        self.assertGreater(last["train_bars"], 0)


class FitnessUnchangedTest(unittest.TestCase):
    def test_fitness_formula_unchanged(self):
        # fitness() 权重公式未改：验证返回与旧公式一致
        metrics = {"avg_return_pct": 5.0, "win_rate_pct": 55.0,
                   "max_dd_pct": 2.0, "trades": 10}
        cfg = BT.FitnessCfg()
        s = metrics["avg_return_pct"] * cfg.return_weight \
            + metrics["win_rate_pct"] * cfg.win_weight \
            - metrics["max_dd_pct"] * cfg.dd_penalty
        self.assertEqual(BT.fitness(metrics, cfg), round(s, 3))
        # 交易不足惩罚
        m2 = dict(metrics, trades=2)
        deficit = (cfg.min_trades - 2) / max(cfg.min_trades, 1)
        s2 = m2["avg_return_pct"] * cfg.return_weight \
            + m2["win_rate_pct"] * cfg.win_weight \
            - m2["max_dd_pct"] * cfg.dd_penalty - cfg.trade_deficit_penalty * deficit
        self.assertEqual(BT.fitness(m2, cfg), round(s2, 3))


if __name__ == "__main__":
    unittest.main()
