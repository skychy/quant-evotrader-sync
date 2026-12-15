# -*- coding: utf-8 -*-
"""LLM 熔断器 + 快慢模型分级路由测试。

覆盖：
  1. 正常本地端点成功 → 熔断器保持闭合；
  2. 连续 2 次超时/失败 → 熔断（open，冷却 600s），冷却期允许调用方跳过本地直切在线 Fallback；
  3. 冷却期结束 → 半开（Half-Open）探测一次，成功则恢复本地优先，失败则重新进入冷却；
  4. fast / reasoning 分级路由：resolve_model 选择正确模型名，未指定回退主模型。

运行：
    PYTHONPATH=. python -m unittest discover -s tests_evolve -t .
"""
from __future__ import annotations

import time
import unittest

import sim.llm as LLM


class TestLocalCircuitBreaker(unittest.TestCase):
    """熔断器状态机（用假时钟隔离时间）。"""

    def _make(self, clock):
        return LLM._LocalCircuitBreaker(
            fail_threshold=2, cooldown_sec=600.0, clock=clock)

    def test_normal_success_stays_closed(self):
        """正常成功不触发熔断。"""
        now = [1000.0]
        cb = self._make(lambda: now[0])
        self.assertTrue(cb.allows())
        cb.record_success()
        self.assertFalse(cb.status()["local_circuit_open"])
        self.assertEqual(cb.status()["consecutive_failures"], 0)

    def test_two_failures_trips_and_blocks(self):
        """连续 2 次失败 → 熔断，冷却期内拒绝本地。"""
        now = [1000.0]
        cb = self._make(lambda: now[0])
        cb.record_failure("超时1")
        self.assertFalse(cb.status()["local_circuit_open"])
        cb.record_failure("超时2")
        st = cb.status()
        self.assertTrue(st["local_circuit_open"])
        self.assertGreater(st["remaining_sec"], 0)
        # 冷却中不允许本地
        self.assertFalse(cb.allows())

    def test_cooldown_expiry_half_open_recovers(self):
        """冷却到期 → 半开探测一次；成功则恢复本地优先。"""
        now = [1000.0]
        cb = self._make(lambda: now[0])
        cb.record_failure("a")
        cb.record_failure("b")
        self.assertTrue(cb.status()["local_circuit_open"])
        # 时间推进超过冷却期
        now[0] += 601.0
        self.assertTrue(cb.allows(), "冷却到期应放行一次探测")
        # 半开探测成功后恢复
        cb.record_success()
        self.assertFalse(cb.status()["local_circuit_open"])
        self.assertTrue(cb.allows())

    def test_cooldown_expiry_half_open_fails_reopens(self):
        """冷却到期 → 半开探测失败 → 重新进入冷却。"""
        now = [1000.0]
        cb = self._make(lambda: now[0])
        cb.record_failure("a")
        cb.record_failure("b")
        now[0] += 601.0
        self.assertTrue(cb.allows())
        # 探测失败 → 重新熔断
        cb.record_failure("探测失败")
        self.assertTrue(cb.status()["local_circuit_open"])
        self.assertFalse(cb.allows())

    def test_failure_only_counts_for_local_endpoint(self):
        """非本地端点（公网）不应计入本地熔断。"""
        self.assertEqual(LLM._is_local_endpoint("http://192.168.1.20:8080/v1"), True)
        self.assertEqual(LLM._is_local_endpoint("https://api.deepseek.com/v1"), False)


class TestModelTiering(unittest.TestCase):
    """fast / reasoning 分级路由解析。"""

    def tearDown(self):
        # 还原分级设置，避免污染其他测试
        LLM.set_tier_models(fast="", reasoning="")

    def test_fast_model_selected(self):
        LLM.set_tier_models(fast="deepseek-v4.1-flash", reasoning="deepseek-v4.1")
        self.assertEqual(LLM.resolve_model("fast"), "deepseek-v4.1-flash")
        self.assertEqual(LLM.resolve_model("reasoning"), "deepseek-v4.1")

    def test_fallback_to_primary_when_not_set(self):
        # 未设置分级时，fast/reasoning 回退主模型（_model()）
        LLM.set_tier_models(fast="", reasoning="")
        self.assertEqual(LLM.resolve_model("fast"), LLM._model())
        self.assertEqual(LLM.resolve_model("reasoning"), LLM._model())

    def test_empty_tier_uses_primary(self):
        LLM.set_tier_models(fast="f", reasoning="r")
        self.assertEqual(LLM.resolve_model(""), LLM._model())

    def test_evolve_llm_cfg_tier_fallback(self):
        """evolve.config.LLMCfg.resolve_model 向后兼容：未指定回退 model。"""
        from evolve import config as C
        c = C.LLMCfg(model="deepseek-v4.1")
        self.assertEqual(c.resolve_model("fast"), "deepseek-v4.1")
        self.assertEqual(c.resolve_model("reasoning"), "deepseek-v4.1")
        c2 = C.LLMCfg(model="qwen2.5:14b", fast_model="deepseek-v4.1-flash",
                      reasoning_model="deepseek-v4.1")
        self.assertEqual(c2.resolve_model("fast"), "deepseek-v4.1-flash")
        self.assertEqual(c2.resolve_model("reasoning"), "deepseek-v4.1")


class TestLLMClientTiering(unittest.TestCase):
    """evolve.llm.LLMClient 分级模型名。"""

    def test_client_resolve_model(self):
        from evolve.llm import LLMClient
        client = LLMClient("http://127.0.0.1:8080/v1", "qwen2.5:14b",
                           fast_model="deepseek-v4.1-flash",
                           reasoning_model="deepseek-v4.1")
        self.assertEqual(client.resolve_model("fast"), "deepseek-v4.1-flash")
        self.assertEqual(client.resolve_model("reasoning"), "deepseek-v4.1")
        self.assertEqual(client.resolve_model(""), "qwen2.5:14b")


if __name__ == "__main__":
    unittest.main()
