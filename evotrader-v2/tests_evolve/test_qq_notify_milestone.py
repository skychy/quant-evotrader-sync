# -*- coding: utf-8 -*-
"""QQ 进化推送：仅新纪录或每 500 代（最小间隔 1 小时）+ 模式文案动态读取的聚焦测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import config as C
from evolve import notify as N
from evolve.engine import EvolutionEngine


METRICS = {"avg_return_pct": 1.5, "win_rate_pct": 55.0,
           "max_dd_pct": 3.0, "trades": 12}
GENE = {"name": "g-x", "direction": "both",
        "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04, "trail_pct": 0.0,
                 "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01}}


class _Notifier:
    enabled = True

    def send(self, text):
        pass


def _engine(mode="paper", *, on_generation=True, on_champion=True):
    cfg = C.EvolveCfg()
    cfg.mode = mode
    cfg.notify.main_config = ""
    cfg.notify.on_generation = on_generation
    cfg.notify.on_champion = on_champion
    eng = EvolutionEngine(tempfile.mkdtemp(), cfg)
    eng._notifier = _Notifier()
    return eng


class ModeLabelTests(unittest.TestCase):
    def test_dynamic_labels_no_stale_wording(self):
        self.assertEqual(N.mode_label_text("paper"), "paper 模拟盘")
        self.assertIn("learning", N.mode_label_text("learning"))
        self.assertIn("实盘", N.mode_label_text("live"))
        for m in ("learning", "paper", "live"):
            self.assertNotIn("学习（仅回测，不下单）", N.mode_label_text(m))

    def test_format_generation_uses_real_mode(self):
        text = N.format_generation(50, "g-x", METRICS, mode="paper")
        self.assertIn("第 50 代汇总", text)
        self.assertIn("模式：paper 模拟盘", text)
        self.assertNotIn("学习（仅回测，不下单）", text)

    def test_format_champion_uses_real_mode(self):
        text = N.format_champion(GENE, METRICS, "paper")
        self.assertIn("模式：paper 模拟盘", text)
        self.assertNotIn("纸面推演（不下单）", text)


class NotifyMilestoneTests(unittest.TestCase):
    def setUp(self):
        self.sent = []

    def _eng(self, **kw):
        eng = _engine(**kw)
        eng._notify = lambda text: self.sent.append(text)
        return eng

    def _top(self):
        return {"gene": GENE, "fitness": 1.0, "metrics": METRICS}

    def test_normal_generation_not_pushed(self):
        eng = self._eng()
        eng.generation = 7
        eng.champion = {"generation": 3}  # 非本代新纪录
        eng._notify_generation(self._top())
        self.assertEqual(self.sent, [], "普通代不得推送")

    def test_old_50_milestone_no_longer_pushed(self):
        eng = self._eng()
        eng.generation = 50
        eng.champion = {"generation": 3, "gene": GENE}
        eng.best_fitness = 1.0
        eng._notify_generation(self._top())
        self.assertEqual(self.sent, [], "每 50 代旧里程碑不再推送")

    def test_milestone_generation_pushed_once(self):
        eng = self._eng()
        eng.generation = 500
        eng.champion = {"generation": 3, "gene": GENE}
        eng.best_fitness = 1.0
        eng._notify_generation(self._top())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("第 500 代汇总", self.sent[0])
        self.assertIn("模式：paper 模拟盘", self.sent[0])

    def test_milestone_min_interval_one_hour(self):
        eng = self._eng()
        eng.champion = {"generation": 3, "gene": GENE}
        eng.best_fitness = 1.0
        eng.generation = 500
        eng._notify_generation(self._top())
        self.assertEqual(len(self.sent), 1, "首个里程碑应推送")
        eng.generation = 1000
        eng._notify_generation(self._top())
        self.assertEqual(len(self.sent), 1, "1 小时内第二个里程碑应被节流")
        eng._last_gen_notify_ts -= 3601
        eng.generation = 1500
        eng._notify_generation(self._top())
        self.assertEqual(len(self.sent), 2, "超过 1 小时后恢复推送")

    def test_new_best_skipped_here_when_champion_on(self):
        """新纪录代由 _notify_champion 推送，_notify_generation 不重复。"""
        eng = self._eng(on_generation=True, on_champion=True)
        eng.generation = 51
        eng.champion = {"generation": 51, "gene": GENE}
        eng._notify_generation(self._top())
        self.assertEqual(self.sent, [])

    def test_new_best_pushed_as_summary_when_champion_off(self):
        """关闭 champion 推送时，新纪录至少由汇总兜底，不漏推。"""
        eng = self._eng(on_generation=True, on_champion=False)
        eng.generation = 51
        eng.champion = {"generation": 51, "gene": GENE}
        eng.best_fitness = 1.0
        eng._notify_generation(self._top())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("第 51 代汇总", self.sent[0])

    def test_generation_switch_disables_summary(self):
        eng = self._eng(on_generation=False, on_champion=True)
        eng.generation = 50
        eng.champion = {"generation": 3, "gene": GENE}
        eng._notify_generation(self._top())
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
