# -*- coding: utf-8 -*-
"""AI 复核链路的省 Token 优化测试。

覆盖：
  R1. build_review_messages：system 为静态前缀（逐字节稳定）+ user 末尾带纯 JSON 约束
  R2. 复核缓存：同一份打分 30 分钟内复用，不重复调模型
  R3. 缓存区分不同行情/不同模型
  R4. 失败结果不写入缓存（下次仍会重试）
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradeagent import ai as AI


def _scores(n: int = 3, score: float = 80.0) -> list[dict]:
    return [{
        "strategy": f"s{i}", "symbol": "BTC/USDT:USDT", "timeframe": "15m",
        "score": score + i, "grade": "A", "trades": 20,
        "r_mean": 0.5, "worst_dd_pct": 0.05,
        "parts": {"wr": 1.0}, "reasons": ["样本充足"],
    } for i in range(n)]


class TestReviewPrompt(unittest.TestCase):
    def test_r1_system_is_stable_prefix(self):
        m1 = AI.build_review_messages(_scores(), {"15m": {"label": "震荡"}})
        m2 = AI.build_review_messages(_scores(), {"15m": {"label": "震荡"}})
        self.assertEqual(m1[0]["role"], "system")
        # system 逐字节相同 → 上游 Prefix Cache 可命中
        self.assertEqual(m1[0]["content"], m2[0]["content"])
        # 不得混入动态内容（时间戳/随机数）
        self.assertNotIn("20", m1[0]["content"].split("规则打分器")[0][-3:])

    def test_r1_user_has_json_constraint(self):
        m = AI.build_review_messages(_scores())
        self.assertEqual(m[1]["role"], "user")
        self.assertIn("仅输出合法 JSON", m[1]["content"])
        self.assertIn("禁止任何开场白", m[1]["content"])

    def test_r1_system_normalized(self):
        m = AI.build_review_messages(_scores())
        self.assertNotIn("\n\n\n", m[0]["content"])
        self.assertFalse(m[0]["content"].startswith(" "))


class TestReviewCache(unittest.TestCase):
    def setUp(self):
        AI._REVIEW_CACHE.clear()
        self._orig = AI._chat
        self.calls = {"n": 0}

        def fake_chat(cfg, messages, *, max_tokens=None):
            self.calls["n"] += 1
            return {
                "ok": True, "text": '{"verdict":"可以","confidence":70,'
                                    '"approve":[],"reject":[],"warnings":[],"advice":"小仓试探"}',
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                "model": "m", "latency_ms": 10,
            }

        AI._chat = fake_chat
        self.cfg = AI.AIConfig(enabled=True, provider="custom",
                               base_url="https://x/v1", model="m",
                               api_key="k", max_tokens=8000)

    def tearDown(self):
        AI._chat = self._orig
        AI._REVIEW_CACHE.clear()

    def test_r2_reuses_same_scores(self):
        s = _scores()
        r1 = AI.review(s, self.cfg, {"15m": {"label": "震荡"}})
        self.assertTrue(r1["ok"])
        self.assertFalse(r1.get("cached"))
        self.assertEqual(self.calls["n"], 1)

        r2 = AI.review(s, self.cfg, {"15m": {"label": "震荡"}})
        self.assertTrue(r2.get("cached"), "同一份打分应命中缓存")
        self.assertEqual(self.calls["n"], 1, "命中缓存时不得再调模型")
        self.assertEqual(r1["review"], r2["review"])

    def test_r3_different_market_not_reused(self):
        s = _scores()
        AI.review(s, self.cfg, {"15m": {"label": "震荡"}})
        AI.review(s, self.cfg, {"15m": {"label": "趋势"}})
        self.assertEqual(self.calls["n"], 2, "行情状态变了必须重新复核")

    def test_r3_different_model_not_reused(self):
        s = _scores()
        AI.review(s, self.cfg, None)
        cfg2 = AI.AIConfig(enabled=True, provider="custom",
                           base_url="https://x/v1", model="m2",
                           api_key="k", max_tokens=8000)
        AI.review(s, cfg2, None)
        self.assertEqual(self.calls["n"], 2, "换模型必须重新复核")

    def test_r4_failure_not_cached(self):
        def failing(cfg, messages, *, max_tokens=None):
            self.calls["n"] += 1
            return {"ok": False, "error": "boom", "text": ""}

        AI._chat = failing
        s = _scores()
        r1 = AI.review(s, self.cfg, None)
        self.assertFalse(r1["ok"])
        r2 = AI.review(s, self.cfg, None)
        self.assertFalse(r2.get("cached"))
        self.assertEqual(self.calls["n"], 2, "失败不得缓存，下次必须重试")

    def test_r5_max_tokens_capped_1600(self):
        seen = {}

        def capture(cfg, messages, *, max_tokens=None):
            seen["mt"] = max_tokens
            return {"ok": True, "text": '{"verdict":"v","confidence":1,'
                                        '"approve":[],"reject":[],"warnings":[],"advice":"a"}',
                    "usage": {}, "model": "m", "latency_ms": 1}

        AI._chat = capture
        AI.review(_scores(), self.cfg, None)
        self.assertLessEqual(seen["mt"], 1600, "reasoning 复核必须封顶 1600")


if __name__ == "__main__":
    unittest.main()
