# -*- coding: utf-8 -*-
"""LLM 故障隔离测试：熔断器 401/超时 → 30 分钟冷却，页面接口快速返回。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradeagent import ai as AI
from tradeagent.engine import Engine
from types import SimpleNamespace


class _FakeTime:
    def __init__(self, now=1000.0):
        self.now = now
    def __call__(self):
        return self.now
    def advance(self, sec):
        self.now += sec


class TestAICircuitBreaker(unittest.TestCase):
    def test_401_trips_30min(self):
        clock = _FakeTime()
        cb = AI._AICircuitBreaker(clock=clock)
        cb.record_failure("HTTP 401", auth=True)
        self.assertFalse(cb.allows())
        self.assertGreater(cb.remaining_sec(), 1700)
        # 30 分钟后恢复
        clock.advance(1801)
        self.assertTrue(cb.allows())

    def test_two_timeouts_trips(self):
        clock = _FakeTime()
        cb = AI._AICircuitBreaker(clock=clock)
        cb.record_failure("超时", timeout=True)
        self.assertTrue(cb.allows())
        cb.record_failure("超时", timeout=True)
        self.assertFalse(cb.allows())

    def test_success_resets(self):
        clock = _FakeTime()
        cb = AI._AICircuitBreaker(clock=clock)
        cb.record_failure("超时", timeout=True)
        cb.record_success()
        self.assertTrue(cb.allows())
        self.assertEqual(cb.remaining_sec(), 0)

    def test_unlock_clears(self):
        clock = _FakeTime()
        cb = AI._AICircuitBreaker(clock=clock)
        cb.record_failure("HTTP 403", auth=True)
        self.assertFalse(cb.allows())
        cb.unlock()
        self.assertTrue(cb.allows())


class TestChatDegraded(unittest.TestCase):
    def _cfg(self):
        return AI.AIConfig(enabled=True, provider="custom",
                           base_url="http://127.0.0.1:9", model="m",
                           timeout_sec=8)

    def test_circuit_open_returns_fast(self):
        """熔断冷却期 _chat 立即返回 degraded（本地规则兜底）。"""
        os.environ["AI_API_KEY"] = "test-key"
        cfg = self._cfg()
        # 触发熔断
        AI._CIRCUIT.record_failure("HTTP 401", auth=True)
        t0 = time.time()
        res = AI._chat(cfg, [{"role": "user", "content": "x"}])
        dt = time.time() - t0
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("degraded"))
        self.assertTrue(res.get("circuit_open"))
        self.assertLess(dt, 0.1)      # 毫秒级返回，不阻塞
        AI._CIRCUIT.unlock()

    def test_401_records_failure(self):
        """401 触发熔断并快速返回（不重试、不阻塞）。"""
        os.environ["AI_API_KEY"] = "test-key"
        cfg = self._cfg()
        with mock.patch.object(AI, "_post_json",
                               side_effect=_mk_http_error(401)):
            t0 = time.time()
            res = AI._chat(cfg, [{"role": "user", "content": "x"}])
            dt = time.time() - t0
            self.assertFalse(res["ok"])
            self.assertIn("401", res["error"])
            self.assertLess(dt, 0.5)
        AI._CIRCUIT.unlock()


class TestAsyncReviewNonBlocking(unittest.TestCase):
    def test_submit_returns_immediately(self):
        """打分 AI 复核提交到后台线程，主流程立即返回（不阻塞）。"""
        from tradeagent import api as API
        eng = _engine()
        eng.review_scores_ai = lambda scores, regimes=None: {"ok": False,
                                                             "degraded": True}
        eng.set_ai_review_async = lambda review: None
        t0 = time.time()
        API._submit_ai_review_async(eng, [], {}, {})
        dt = time.time() - t0
        self.assertLess(dt, 0.1)   # 提交立即返回，不等待 LLM


def _engine():
    eng = Engine.__new__(Engine)
    eng.cfg = SimpleNamespace(ai=AI.AIConfig(), risk=SimpleNamespace(),
                              exchange=SimpleNamespace(),
                              runtime=SimpleNamespace())
    eng.state = {}
    eng._state_lock = __import__("threading").Lock()
    eng._lock = __import__("threading").Lock()
    eng._alert_seq = 0
    eng._alerts = __import__("collections").deque(maxlen=200)
    eng._save_state = lambda: None
    eng._env_path = lambda: Path(tempfile.mkdtemp())
    return eng


def _mk_http_error(code):
    import urllib.error
    def _raise(*a, **k):
        raise urllib.error.HTTPError("http://x", code, "err",
                                     None, None)
    return _raise


class TestEvolveCircuitBreaker(unittest.TestCase):
    def test_evolve_401_trips(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1].parent / "evotrader-v2"))
        from evolve import llm as EL
        clock = _FakeTime()
        cb = EL._EvolveCircuitBreaker(clock=clock)
        cb.record_failure("HTTP 401", auth=True)
        self.assertFalse(cb.allows())
        clock.advance(1801)
        self.assertTrue(cb.allows())


if __name__ == "__main__":
    unittest.main()
