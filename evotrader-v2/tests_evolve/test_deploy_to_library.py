# -*- coding: utf-8 -*-
"""进化冠军推送策略库（三段式第 1 步：只写 sim）测试。

覆盖：
  D1. deploy_champion 无冠军时抛 ValueError
  D2. 有冠军时写入 sim 库，字段与 quant-agent evo_registry 对齐
  D3. 只写 sim，绝不写 live
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

sys.path.insert(0, str(Path(__file__).resolve().parents[1].parent / "quant-agent"))


class TestDeployChampion(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("EVOLVE_DATA_DIR")
        os.environ["EVOLVE_DATA_DIR"] = self._tmp.name

    def tearDown(self):
        if self._old is None:
            os.environ.pop("EVOLVE_DATA_DIR", None)
        else:
            os.environ["EVOLVE_DATA_DIR"] = self._old
        self._tmp.cleanup()

    def _engine_with_champion(self):
        from evolve import config as C
        from evolve.engine import EvolutionEngine
        cfg = C.EvolveCfg()
        eng = EvolutionEngine(Path(self._tmp.name) / "work", cfg)
        eng.generation = 2
        eng.scored = [{
            "gene": {
                "name": "g-abc12345",
                "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
                "exit": {"sl_pct": 0.012, "tp_pct": 0.04,
                         "trail_pct": 0.0, "max_hold_bars": 96},
                "sizing": {"risk_pct": 0.01},
                "meta": {"origin": "seed", "parents": [], "reason": ""},
            },
            "fitness": 0.87,
            "metrics": {"win_rate_pct": 55.0, "sharpe": 1.2,
                        "avg_return_pct": 3.0, "max_dd_pct": 8.0, "trades": 45},
            "valid": {"fitness": 0.71},
        }]
        return eng

    def test_d1_no_champion_raises(self):
        from evolve import config as C
        from evolve.engine import EvolutionEngine
        eng = EvolutionEngine(Path(self._tmp.name) / "w2", C.EvolveCfg())
        eng.scored = []
        with self.assertRaises(ValueError):
            eng.deploy_champion()

    def test_d2_deploy_writes_sim(self):
        eng = self._engine_with_champion()
        eng._oos_guard = lambda gene: {"passed": True, "reason": "OOS 通过",
                                       "payoff": 1.8, "expectancy": 0.6, "trades": 12}
        res = eng.deploy_champion()
        self.assertTrue(res["ok"])
        name = res["strategy"]["name"]
        self.assertTrue(name.startswith("evo_ema_cross_"))
        item = res["strategy"]
        self.assertEqual(item["env"], "sim")
        self.assertEqual(item["entry_type"], "ema_cross")
        self.assertIn("explain", item)          # 自动中文解释
        self.assertAlmostEqual(item["metrics"]["win_rate"], 0.55)
        self.assertIn("oos_payoff", item["metrics"])   # OOS 指标入库
        self.assertEqual(item["metrics"]["oos_payoff"], 1.8)
        # 落盘在 sim 子目录
        sim_file = Path(self._tmp.name) / "sim" / "evotrader_strategies.json"
        self.assertTrue(sim_file.exists(), f"应写入 {sim_file}")

    def test_d3_never_writes_live(self):
        eng = self._engine_with_champion()
        eng._oos_guard = lambda gene: {"passed": True, "reason": "OOS 通过",
                                       "payoff": 1.8, "expectancy": 0.6, "trades": 12}
        eng.deploy_champion()
        live_file = Path(self._tmp.name) / "live" / "evotrader_strategies.json"
        self.assertFalse(live_file.exists(), "推送阶段绝不写实盘库")

    def test_d4_oos_block_prevents_push(self):
        """样本外盲测不通过 → 拒绝推送（防过拟合「背题」基因）。"""
        eng = self._engine_with_champion()
        eng._oos_guard = lambda gene: {"passed": False,
                                       "reason": "OOS 盈亏比 1.2 < 1.5",
                                       "payoff": 1.2, "expectancy": 0.1,
                                       "trades": 12}
        with self.assertRaises(ValueError) as ctx:
            eng.deploy_champion()
        self.assertIn("样本外盲测未通过", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
