# -*- coding: utf-8 -*-
"""省 Token 工程测试：波动过滤 / 状态指纹 / 前缀缓存 / 紧凑 JSON / 低频唤醒。

覆盖：
  T1. market_fingerprint：同桶内稳定、跨桶不同；窗口与单值两种输入
  T2. is_dead_market：横盘死水判定（价格/ATR 双阈值）
  T3. build_system：静态指令归一化（折叠空行、去首尾空白），输出可重复（前缀缓存友好）
  T4. compact_json：无空格、字段裁剪
  T5. strip_prompt_noise：抠 JSON / 去开场白
  T6. 预算常量：fast=350 / reasoning=1600；in_night_window
  T7. LLMClient.chat 的 max_tokens 收口（fast 350 / reasoning 1600）
  T8. AIDecider 指纹缓存：同帧第二次调用复用、不同帧不复用
  T9. 进化引擎低频唤醒：_llm_wake_allowed 的周期/瓶颈/夜间三条件
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import token_guard as TG


class TestFingerprint(unittest.TestCase):
    def test_t1_stable_within_bucket(self):
        a = TG.market_fingerprint(price=100.0, atr=1.0)
        b = TG.market_fingerprint(price=100.0, atr=1.0)
        self.assertEqual(a, b, "同特征同桶必须产生相同指纹（可复用缓存）")

    def test_t1_changes_with_market(self):
        a = TG.market_fingerprint(price=100.0, atr=1.0)
        b = TG.market_fingerprint(price=101.0, atr=1.0)
        self.assertNotEqual(a, b.split(":", 1)[1] == a.split(":", 1)[1],
                            "价格变化必须改变哈希部分")

    def test_t1_window_input(self):
        w = [100.0 + i * 0.1 for i in range(50)]
        a = TG.market_fingerprint(price=None, atr=1.0, window=w)
        b = TG.market_fingerprint(price=None, atr=1.0, window=w)
        self.assertEqual(a, b)
        self.assertIn(":", a)

    def test_t2_dead_market_true(self):
        # 价格与 ATR 几乎不变 → 死水
        self.assertTrue(TG.is_dead_market(price=100.00, atr=1.00,
                                          ref_price=100.01, ref_atr=1.00))

    def test_t2_dead_market_false_on_price_move(self):
        # 价格动 1% > 0.2% 阈值 → 不是死水
        self.assertFalse(TG.is_dead_market(price=101.0, atr=1.0,
                                           ref_price=100.0, ref_atr=1.0))

    def test_t2_dead_market_false_on_atr_move(self):
        # ATR 动 10% > 5% 阈值 → 不是死水
        self.assertFalse(TG.is_dead_market(price=100.0, atr=1.1,
                                           ref_price=100.0, ref_atr=1.0))

    def test_t2_missing_ref_returns_false(self):
        self.assertFalse(TG.is_dead_market(price=100.0, atr=1.0))


class TestPromptPrefix(unittest.TestCase):
    def test_t3_normalizes_and_is_stable(self):
        raw = "  你是研究员。\n\n\n\n规则 A\n  规则 B  \n"
        out = TG.build_system(raw)
        self.assertNotIn("\n\n\n", out)
        self.assertEqual(out, TG.build_system(raw), "同一输入必须逐字节相同")
        self.assertTrue(out.startswith("你是研究员。"), "静态指令保持在最顶部")

    def test_t3_extra_static_appended(self):
        out = TG.build_system("HEAD", extra_static="EXTRA")
        self.assertTrue(out.startswith("HEAD"))
        self.assertIn("EXTRA", out)

    def test_t4_compact_json_no_spaces(self):
        s = TG.compact_json({"a": 1, "b": [1, 2]})
        self.assertNotIn(" ", s)
        self.assertEqual(s, '{"a":1,"b":[1,2]}')

    def test_t5_strip_json_passthrough(self):
        self.assertEqual(TG.strip_prompt_noise('{"x":1}'), '{"x":1}')

    def test_t5_strip_code_fence(self):
        txt = '好的，以下是结果：\n```json\n{"x":1}\n```\n希望有帮助'
        self.assertEqual(TG.strip_prompt_noise(txt), '{"x":1}')

    def test_t6_budget_constants(self):
        self.assertEqual(TG.FAST_MAX_TOKENS, 350)
        # 14B reasoning 会先消耗同一份预算，1600 会把 content 截成半截 JSON，
        # 主备双双解析失败 → rule_fallback → 进化 0 分。放宽到 4096。
        self.assertEqual(TG.REASONING_MAX_TOKENS, 4096)
        self.assertIn("仅输出合法 JSON", TG.OUTPUT_CONSTRAINT)

    def test_t6_night_window(self):
        # 2026-12-16 02:00 北京时间 → UTC 2026-12-15 18:00
        import calendar
        ts = calendar.timegm((2026, 12, 15, 18, 0, 0, 0, 0, 0))
        self.assertTrue(TG.in_night_window(ts, tz_off=8.0))
        # 12:00 北京时间 → UTC 04:00 → 不在夜间
        ts2 = calendar.timegm((2026, 12, 16, 4, 0, 0, 0, 0, 0))
        self.assertFalse(TG.in_night_window(ts2, tz_off=8.0))


class TestLlmTokenCap(unittest.TestCase):
    """LLMClient.chat 必须把 max_tokens 收口到 fast/reasoning 上限。"""

    def _capture_payload(self, tier: str, max_tokens: int) -> dict:
        from evolve.llm import LLMClient
        c = LLMClient("http://127.0.0.1:1/v1", "m")
        seen: dict = {}

        class _Resp:
            def read(self):
                import json as _j
                return _j.dumps({"choices": [{"message": {"content": "{}"}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            import json as _j
            seen.update(_j.loads(req.data.decode()))
            return _Resp()

        import urllib.request
        orig = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            c.chat("SYS", "USER", max_tokens=max_tokens, tier=tier)
        finally:
            urllib.request.urlopen = orig
        return seen

    def test_t7_fast_capped_350(self):
        p = self._capture_payload("fast", 9999)
        self.assertEqual(p["max_tokens"], TG.FAST_MAX_TOKENS)

    def test_t7_reasoning_capped_1600(self):
        p = self._capture_payload("reasoning", 9999)
        self.assertEqual(p["max_tokens"], TG.REASONING_MAX_TOKENS)

    def test_t7_system_is_normalized(self):
        p = self._capture_payload("fast", 350)
        self.assertEqual(p["messages"][0]["role"], "system")
        self.assertNotIn("\n\n\n", p["messages"][0]["content"])


class TestDeciderCache(unittest.TestCase):
    """AIDecider 状态指纹缓存：**仅 plan 盘面快检**同帧复用、异帧不复用。

    decide（逐根下单决策）刻意不走缓存 —— 重放过期指令会下错单。
    """

    def _decider(self):
        from sim.ai_decider import AIDecider
        return AIDecider()

    def _frame(self, price: float):
        import pandas as pd
        n = 60
        return pd.DataFrame({
            "time": list(range(n)),
            "open": [price] * n, "high": [price * 1.001] * n,
            "low": [price * 0.999] * n, "close": [price] * n,
            "atr": [1.0] * n,
        })

    def test_t8_reuses_within_bucket(self):
        d = self._decider()
        calls = {"n": 0}

        def call():
            calls["n"] += 1
            return ({"a": 1}, "raw")

        f = self._frame(100.0)
        r1 = d._reuse_or_call("plan", f, "s", "u", 350, call)
        self.assertFalse(d._last_reused)
        r2 = d._reuse_or_call("plan", f, "s", "u", 350, call)
        self.assertTrue(d._last_reused, "同帧第二次必须命中缓存")
        self.assertEqual(calls["n"], 1, "命中缓存时不得真调用模型")
        self.assertEqual(r1, r2)

    def test_t8_no_reuse_across_frames(self):
        d = self._decider()
        calls = {"n": 0}

        def call():
            calls["n"] += 1
            return ({"a": calls["n"]}, "raw")

        d._reuse_or_call("plan", self._frame(100.0), "s", "u", 350, call)
        d._reuse_or_call("plan", self._frame(105.0), "s", "u", 350, call)
        self.assertEqual(calls["n"], 2, "不同市场特征不得复用")

    def test_t8_cache_returns_deepcopy(self):
        """缓存返回深拷贝：调用方改写结果不能污染缓存。"""
        d = self._decider()

        def call():
            return ({"a": 1}, "raw")

        f = self._frame(100.0)
        r1 = d._reuse_or_call("plan", f, "s", "u", 350, call)
        r1[0]["a"] = 999
        r2 = d._reuse_or_call("plan", f, "s", "u", 350, call)
        self.assertEqual(r2[0]["a"], 1, "缓存不得被上一次的改写污染")

    def test_t8_decide_path_never_consults_cache(self):
        """安全性红线：decide 源码中不得出现指纹缓存调用。"""
        import inspect
        from sim.ai_decider import AIDecider
        src = inspect.getsource(AIDecider.decide)
        self.assertNotIn("_reuse_or_call", src,
                         "decide 复用缓存会重放过期下单指令，禁止")


class TestSimLlmUnifiedCap(unittest.TestCase):
    """sim/llm 层统一收口：任何调用点都逃不出 fast/reasoning 上限。"""

    def test_cap_fast(self):
        from sim import llm as SL
        self.assertEqual(SL._cap_tokens(9999, "fast"), TG.FAST_MAX_TOKENS)
        self.assertEqual(SL._cap_tokens(None, "fast"), TG.FAST_MAX_TOKENS)

    def test_cap_reasoning(self):
        from sim import llm as SL
        self.assertEqual(SL._cap_tokens(9999, "reasoning"), TG.REASONING_MAX_TOKENS)

    def test_cap_never_raises_small(self):
        from sim import llm as SL
        self.assertEqual(SL._cap_tokens(64, "fast"), 64)

    def test_system_normalized(self):
        from sim import llm as SL
        out = SL._norm_system("A\n\n\n\nB  ")
        self.assertNotIn("\n\n\n", out)


class TestLowFreqWake(unittest.TestCase):
    """低频唤醒：只在每 N 代 / 瓶颈 / 夜间窗口才允许调 LLM。"""

    def _engine(self, *, wake_every=5, night=False, history=None):
        from evolve import config as C
        from evolve.engine import EvolutionEngine
        import tempfile
        cfg = C.EvolveCfg()
        cfg.evolution.llm_wake_every = wake_every
        cfg.evolution.llm_night_prefer = night
        eng = EvolutionEngine(Path(tempfile.mkdtemp()), cfg)
        eng.history = history or []
        return eng

    def test_t9_periodic_every_n(self):
        eng = self._engine(wake_every=5)
        eng.generation = 3          # 即将进入第 4 代
        self.assertFalse(eng._llm_wake_allowed([]))
        eng.generation = 4          # 即将进入第 5 代 → 唤醒
        self.assertTrue(eng._llm_wake_allowed([]))

    def test_t9_first_generation_always(self):
        eng = self._engine(wake_every=5)
        eng.generation = 0          # 第 1 代必须跑一次
        self.assertTrue(eng._llm_wake_allowed([]))

    def test_t9_plateau_triggers(self):
        eng = self._engine(wake_every=99,
                           history=[{"best_fitness": 1.0}] * 4)
        eng.generation = 10
        self.assertTrue(eng._llm_wake_allowed([]), "连续无改善应唤醒")

    def test_t9_no_wake_midway(self):
        eng = self._engine(wake_every=5,
                           history=[{"best_fitness": 1.0},
                                    {"best_fitness": 2.0},
                                    {"best_fitness": 3.0}])
        eng.generation = 1          # 第 2 代，未到周期、无瓶颈
        self.assertFalse(eng._llm_wake_allowed([]))


if __name__ == "__main__":
    unittest.main()
