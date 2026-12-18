# -*- coding: utf-8 -*-
"""训练段最低交易笔数硬门槛：杜绝极小样本高收益霸榜。"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import backtest as BT
from evolve import config as C
from evolve.engine import EvolutionEngine


# 复刻 m-e19301 病态样本：训练 6 笔、收益 11.8%、胜率 100%、回撤 0.96%，
# 旧公式下 fitness≈26 霸榜；验证段 0 笔。
OVERFIT = {"avg_return_pct": 11.814, "win_rate_pct": 100.0,
           "max_dd_pct": 0.96, "trades": 6,
           "avg_win": 19.69, "avg_loss": 0.0}
HEALTHY = {"avg_return_pct": 3.0, "win_rate_pct": 55.0,
           "max_dd_pct": 2.0, "trades": 25,
           "avg_win": 8.0, "avg_loss": -5.0}


class MinTradesFloorTests(unittest.TestCase):
    def test_floor_zero_preserves_legacy_behavior(self):
        """默认 floor=0：旧调用不受影响，病态样本仍按原公式高分。"""
        fit = BT.fitness(dict(OVERFIT), BT.FitnessCfg())
        self.assertGreater(fit, 20.0)

    def test_floor_kills_tiny_sample(self):
        cfg = BT.FitnessCfg(min_trades_floor=20)
        self.assertEqual(BT.fitness(dict(OVERFIT), cfg), 0.0)

    def test_floor_keeps_healthy_sample(self):
        cfg = BT.FitnessCfg(min_trades_floor=20)
        self.assertGreater(BT.fitness(dict(HEALTHY), cfg), 0.0)

    def test_boundary_below_and_at_floor(self):
        cfg = BT.FitnessCfg(min_trades_floor=20, min_payoff_ratio=0.0,
                            min_expectancy=-999.0)
        m = dict(HEALTHY)
        m["trades"] = 19
        self.assertEqual(BT.fitness(m, cfg), 0.0)
        m["trades"] = 20
        self.assertGreater(BT.fitness(m, cfg), 0.0)

    def test_engine_cfg_injects_floor(self):
        eng = EvolutionEngine(self._tmp(), C.EvolveCfg())
        self.assertEqual(eng._fit_cfg().min_trades_floor, 20)
        self.assertEqual(eng._fit_cfg().min_trades, 6)

    def test_engine_cfg_floor_override(self):
        cfg = C.EvolveCfg()
        cfg.evolution.min_trades_floor = 30
        eng = EvolutionEngine(self._tmp(), cfg)
        self.assertEqual(eng._fit_cfg().min_trades_floor, 30)

    def test_hard_timeout_raised_to_90(self):
        from evolve import llm as L
        self.assertGreaterEqual(L.HARD_TIMEOUT_SEC, 90.0)

    @staticmethod
    def _tmp():
        import tempfile
        return tempfile.mkdtemp()


if __name__ == "__main__":
    unittest.main()
