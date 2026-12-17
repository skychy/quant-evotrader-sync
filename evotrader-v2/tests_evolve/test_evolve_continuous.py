# -*- coding: utf-8 -*-
"""运行方式单测：单次 N 代批处理 vs 持续挂机循环进化。

覆盖：
  1. continuous=false（默认）：严格跑满 generations 代后停止，phase=idle。
  2. continuous=true：跑完一轮自动进入下一轮，直到显式 stop 才停。
  3. /api/evolve/status 暴露 continuous / round / total_generations / remaining_generations。
  4. POST /api/evolve/start 的 continuous 字段正确透传到引擎。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import config as C
from evolve import server as S
from evolve.engine import EvolutionEngine


def _gene():
    return {
        "name": "t-fast",
        "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "direction": "both",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04,
                 "trail_pct": 0.0, "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
    }


class _FastEngine(EvolutionEngine):
    """只替身掉行情/回测/繁殖/落盘等重活，专注验证循环控制语义。"""

    def __init__(self, *args, **kwargs):
        self.steps = 0
        self.events = []
        super().__init__(*args, **kwargs)

    def _emit(self, kind: str, **fields) -> dict:
        self.events.append({"type": kind, **fields})
        return {"type": kind, **fields}

    def ensure_data(self, *, force: bool = False) -> None:
        return None

    def _init_population(self) -> None:
        self.population = [{"gene": _gene()}]

    def _resume_prepare(self) -> bool:
        return True

    def _step_generation(self) -> bool:
        if self._stop.is_set():
            self._interrupted = True
            return False
        with self._lock:
            self.generation += 1
            self.current_generation = 0
        self.steps += 1
        return True

    def _breed(self, scored: list[dict]) -> list[dict]:
        return self.population

    def _save(self) -> None:
        return None

    def _final_report(self) -> None:
        return None


def _events(eng, kind):
    return [e for e in eng.events if e["type"] == kind]


class SingleBatchTests(unittest.TestCase):
    def test_runs_exactly_n_generations_then_idle(self):
        """continuous=false：严格跑满 N 代后停止，不自动开下一轮。"""
        cfg = C.EvolveCfg()
        with tempfile.TemporaryDirectory() as d:
            eng = _FastEngine(d, cfg)
            eng.run_blocking(3)
            self.assertEqual(eng.steps, 3)
            self.assertEqual(eng.phase, "idle")
            self.assertFalse(eng._continuous)
            self.assertEqual(eng.round, 0)
            self.assertEqual(eng.total_generations, 3)
            self.assertEqual(len(_events(eng, "round_start")), 0)
            st = eng.snapshot()
            self.assertFalse(st["continuous"])
            self.assertEqual(st["round"], 0)
            self.assertEqual(st["total_generations"], 3)
            self.assertEqual(st["remaining_generations"], 0)
            self.assertFalse(_events(eng, "run_start")[0]["continuous"])
            self.assertFalse(_events(eng, "run_end")[0]["continuous"])

    def test_zero_rounds_when_stopped_before_start(self):
        """启动前已请求停止：不跑任何代，phase=stopped。"""
        cfg = C.EvolveCfg()
        with tempfile.TemporaryDirectory() as d:
            eng = _FastEngine(d, cfg)
            eng._stop.set()
            eng._run(3)
            self.assertEqual(eng.steps, 0)
            self.assertEqual(eng.phase, "stopped")


class ContinuousModeTests(unittest.TestCase):
    def test_auto_enters_next_round_until_stop(self):
        """continuous=true：跑完一轮自动进入下一轮，只有 stop 才停。"""
        cfg = C.EvolveCfg()
        cfg.evolution.continuous_cooldown_sec = 0.01
        with tempfile.TemporaryDirectory() as d:
            eng = _FastEngine(d, cfg)
            eng.start(3, continuous=True)
            try:
                deadline = time.time() + 8
                while eng.round < 3 and time.time() < deadline:
                    time.sleep(0.01)
                self.assertGreaterEqual(eng.round, 3, "应自动进入至少第 3 轮")
                self.assertGreaterEqual(eng.total_generations, 9)
                self.assertTrue(eng._thread.is_alive(), "未收到 stop 不应自行结束")
                st = eng.snapshot()
                self.assertTrue(st["continuous"])
                self.assertEqual(st["phase"], "running")
                self.assertGreaterEqual(st["round"], 3)
                self.assertGreaterEqual(st["total_generations"], 9)
                self.assertTrue(_events(eng, "run_start")[0]["continuous"])
                self.assertGreaterEqual(len(_events(eng, "round_start")), 3)
                self.assertGreaterEqual(len(_events(eng, "round_end")), 2)
            finally:
                eng.stop()
                eng._thread.join(timeout=5)
            self.assertFalse(eng._thread.is_alive())
            self.assertEqual(eng.phase, "stopped")
            frozen = eng.total_generations
            time.sleep(0.05)
            self.assertEqual(eng.total_generations, frozen, "stop 后不得再增长")
            end = _events(eng, "run_end")[0]
            self.assertTrue(end["continuous"])
            self.assertGreaterEqual(end["round"], 3)
            self.assertEqual(end["total_generations"], frozen)

    def test_start_api_passes_continuous_flag(self):
        """POST /api/evolve/start 的 continuous 字段透传到引擎。"""
        cfg = C.EvolveCfg()
        cfg.evolution.continuous_cooldown_sec = 0.01
        with tempfile.TemporaryDirectory() as d:
            eng = _FastEngine(d, cfg)
            code, out = S.dispatch_post(
                eng, "/api/evolve/start",
                {"generations": 2, "continuous": True})
            try:
                self.assertEqual(code, 200)
                self.assertTrue(out["continuous"])
                deadline = time.time() + 5
                while eng.round < 2 and time.time() < deadline:
                    time.sleep(0.01)
                self.assertGreaterEqual(eng.round, 2)
                self.assertTrue(eng.snapshot()["continuous"])
            finally:
                eng.stop()
                eng._thread.join(timeout=5)
            self.assertEqual(eng.phase, "stopped")


if __name__ == "__main__":
    unittest.main()
