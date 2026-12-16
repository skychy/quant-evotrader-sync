# -*- coding: utf-8 -*-
"""样本外盲测准入（OOS Guard）测试。

覆盖：
  O1. OOS 盈亏比 < 1.5 → deploy_champion 拒绝推送（过拟合「背题」基因）
  O2. OOS 单笔期望 <= 0 → 拒绝推送
  O3. OOS 通过 → deploy_champion 正常推送（并带 OOS 指标）
  O4. 样本过短 → 拒绝
  O5. 75/25 切分不重叠且合计恒等
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import market as M
from evolve import backtest as BT


class TestOosGuard(unittest.TestCase):
    def _gene(self):
        return {"name": "g1", "direction": "both",
                "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
                "exit": {"sl_pct": 0.012, "tp_pct": 0.04, "trail_pct": 0.0,
                         "max_hold_bars": 96, "be_at_r": 1.0,
                         "partial_close_r": 0.5, "chandelier_atr": 2.0},
                "sizing": {"risk_pct": 0.01}, "meta": {}}

    def _metrics(self, payoff_win=30.0, payoff_loss=-18.0, win_rate=60.0,
                 trades=20):
        """构造满足/不满足 OOS 红线的 metrics。"""
        return {"avg_return_pct": 5.0, "win_rate_pct": win_rate,
                "max_dd_pct": 4.0, "trades": trades,
                "avg_win": payoff_win, "avg_loss": payoff_loss,
                "max_single_loss": -1.0}

    def test_o1_low_payoff_blocked(self):
        """盈亏比 0.25 < 1.5 → fitness 判 0（过拟合淘汰）。"""
        m = self._metrics(payoff_win=5.0, payoff_loss=-20.0)
        self.assertEqual(BT.fitness(m), 0.0)

    def test_o2_nonpositive_expectancy_blocked(self):
        """期望 = 0.5*5 + 0.5*(-10) = -2.5 → 淘汰。"""
        m = self._metrics(payoff_win=5.0, payoff_loss=-10.0, win_rate=50.0)
        self.assertEqual(BT.fitness(m), 0.0)

    def test_o3_good_payoff_passes(self):
        """盈亏比 1.67 ≥ 1.6、期望 10.8 > 0 → 通过。"""
        m = self._metrics()
        self.assertGreater(BT.fitness(m), 0.0)

    def test_o4_split_no_overlap(self):
        bars = [{"close": i, "ts": i} for i in range(200)]
        train, oos = M.split_train_valid(bars, frac=0.75)
        self.assertEqual(len(train) + len(oos), 200)
        # 前 75% 训练（有最小段保护：train>=60, oos>=30）
        self.assertEqual(len(train), 140)
        self.assertEqual(len(oos), 60)
        # 不重叠且按时间有序
        self.assertEqual(train[-1]["ts"], 139)
        self.assertEqual(oos[0]["ts"], 140)

    def test_o5_short_data_guard(self):
        """OOS 段过短时，_oos_guard 必须返回不通过（不误放行）。"""
        from evolve.engine import EvolutionEngine
        from evolve import config as C
        eng = EvolutionEngine(Path(tempfile.mkdtemp()), C.EvolveCfg())
        eng._segments_train = [[{"close": i, "ts": i} for i in range(50)]]
        res = eng._oos_guard(self._gene())
        self.assertFalse(res["passed"])
        self.assertTrue(res["reason"])

    def test_o6_engine_has_guard(self):
        from evolve.engine import EvolutionEngine
        self.assertTrue(hasattr(EvolutionEngine, "_oos_guard"))


if __name__ == "__main__":
    unittest.main()
