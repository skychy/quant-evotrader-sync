# -*- coding: utf-8 -*-
"""两档准入门槛：live 原硬门槛不变，paper 试错放宽。

- live/learning：盈亏比>=1.6、期望>=0.25、交易>=6（原样）
- paper：盈亏比>=1.1、期望>0、交易>=3
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import backtest as BT
from evolve import config as C
from evolve import market as M
from evolve.engine import EvolutionEngine


def _m(**kw):
    """一条带真实盈亏的 metrics，默认刚好过 live 硬门槛。"""
    base = dict(avg_return_pct=2.0, win_rate_pct=60.0, max_dd_pct=3.0,
                trades=10, avg_win=30.0, avg_loss=-18.0)  # payoff=1.667, exp=0.24+...
    base.update(kw)
    return base


def _make_engine(tmpdir, mode):
    cfg = C.EvolveCfg()
    cfg.mode = mode
    cfg.data.source = "synthetic"
    cfg.data.symbols = ["BTCUSDT"]
    cfg.data.bars = 600
    cfg.evolution.min_trades = 6
    cfg.evolution.generations = 1
    cfg.llm.enabled = False
    return EvolutionEngine(
        tmpdir, cfg, llm_client=None, notifier=None,
        data_loader=lambda cd, sym, itv, lim, **kw: M.synthetic_bars(
            seed=len(sym) * 17 + len(itv), n=lim))


class FitnessCfgForModeTest(unittest.TestCase):
    def test_live_thresholds_unchanged(self):
        for mode in ("live", "learning", "LIVE", ""):
            cfg = BT.FitnessCfg.for_mode(mode, live_min_trades=6)
            self.assertEqual(cfg.min_trades, 6)
            self.assertAlmostEqual(cfg.min_payoff_ratio, 1.6)
            self.assertAlmostEqual(cfg.min_expectancy, 0.25)
            self.assertFalse(cfg.expectancy_strict)

    def test_paper_thresholds_relaxed(self):
        for mode in ("paper", "PAPER", " paper "):
            cfg = BT.FitnessCfg.for_mode(mode, live_min_trades=6)
            self.assertEqual(cfg.min_trades, 3)
            self.assertAlmostEqual(cfg.min_payoff_ratio, 1.1)
            self.assertAlmostEqual(cfg.min_expectancy, 0.0)
            self.assertTrue(cfg.expectancy_strict)

    def test_overrides_win(self):
        cfg = BT.FitnessCfg.for_mode("paper", min_trades=9, dd_penalty=0.5)
        self.assertEqual(cfg.min_trades, 9)
        self.assertAlmostEqual(cfg.dd_penalty, 0.5)


class FitnessTwoTierTest(unittest.TestCase):
    """硬门槛在两档下的通过/拒绝边界。"""

    def test_live_payoff_redline_1_6(self):
        live = BT.FitnessCfg.for_mode("live", live_min_trades=6)
        # payoff 1.6 边界：win=32 loss=-20 => 1.6
        self.assertGreater(BT.fitness(_m(avg_win=32.0, avg_loss=-20.0), live), 0)
        self.assertEqual(BT.fitness(_m(avg_win=31.0, avg_loss=-20.0), live), 0.0)

    def test_paper_payoff_redline_1_1(self):
        paper = BT.FitnessCfg.for_mode("paper", live_min_trades=6)
        # payoff 1.1 边界：win=22 loss=-20 => 1.1
        self.assertGreater(BT.fitness(_m(avg_win=22.0, avg_loss=-20.0), paper), 0)
        self.assertEqual(BT.fitness(_m(avg_win=21.0, avg_loss=-20.0), paper), 0.0)

    def test_live_expectancy_redline_0_25(self):
        live = BT.FitnessCfg.for_mode("live", live_min_trades=6)
        # wr=0.3, loss=-10: w=24.17 → exp=0.25 (>= 通过, payoff>1.6); w=24 → exp=0.20 (拒绝)
        self.assertGreater(BT.fitness(_m(win_rate_pct=30.0, avg_win=24.17, avg_loss=-10.0), live), 0)
        self.assertEqual(BT.fitness(_m(win_rate_pct=30.0, avg_win=24.0, avg_loss=-10.0), live), 0.0)

    def test_paper_expectancy_strictly_positive(self):
        paper = BT.FitnessCfg.for_mode("paper", live_min_trades=6)
        # wr=0.4, loss=-20: w=30 → exp=0 且 payoff=1.5(>=1.1) → 拒绝; w=30.1 → exp>0 → 通过
        self.assertEqual(BT.fitness(_m(win_rate_pct=40.0, avg_win=30.0, avg_loss=-20.0), paper), 0.0)
        self.assertGreater(BT.fitness(_m(win_rate_pct=40.0, avg_win=30.1, avg_loss=-20.0), paper), 0)

    def test_paper_min_trades_3_vs_live_6(self):
        paper = BT.FitnessCfg.for_mode("paper", live_min_trades=6)
        live = BT.FitnessCfg.for_mode("live", live_min_trades=6)
        self.assertEqual(paper.min_trades, 3)
        self.assertEqual(live.min_trades, 6)
        m = _m(trades=4, avg_win=40.0, avg_loss=-10.0)  # payoff 4.0
        # 4 笔在 paper 不罚分；live 罚分但仍可能 >0，只断言罚分差异存在
        self.assertGreater(BT.fitness(m, paper), BT.fitness(m, live))


class ValidGateTwoTierTest(unittest.TestCase):
    """_valid_gate 交易门槛按 mode 取 3 / 6。"""

    def test_paper_min3_live_min6(self):
        with tempfile.TemporaryDirectory() as td:
            paper = _make_engine(td, "paper")
            live = _make_engine(td, "live")
            self.assertEqual(paper._fit_cfg().min_trades, 3)
            self.assertEqual(live._fit_cfg().min_trades, 6)
            train = {"avg_return_pct": 2.0}
            valid_ok = {"trades": 4, "avg_return_pct": 2.0}
            valid_low = {"trades": 3, "avg_return_pct": 2.0}
            # 3 笔：paper 过交易门槛（fitness 另算，这里只给正数验证 gate 逻辑）
            self.assertTrue(paper._valid_gate(valid_low, train, 1.0)["passed"])
            # 3 笔：live 仍不足 6
            self.assertFalse(live._valid_gate(valid_low, train, 1.0)["passed"])
            self.assertIn("门槛 6 笔", live._valid_gate(valid_low, train, 1.0)["reason"])

    def test_valid_min_trades_override_still_wins(self):
        with tempfile.TemporaryDirectory() as td:
            paper = _make_engine(td, "paper")
            paper.cfg.evolution.valid_min_trades = 5
            valid_low = {"trades": 3, "avg_return_pct": 2.0}
            gate = paper._valid_gate(valid_low, {"avg_return_pct": 2.0}, 1.0)
            self.assertFalse(gate["passed"])
            self.assertIn("门槛 5 笔", gate["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
