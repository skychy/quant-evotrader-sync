# -*- coding: utf-8 -*-
"""决策卡 ai_mode 展示字段 + provider 名称到链路的映射回归。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import config as C
from evolve import insights as I
from evolve import llm as L
from evolve.engine import EvolutionEngine


class _OkClient:
    def __init__(self):
        self.calls = 0

    def chat(self, *a, **k):
        self.calls += 1
        return "ok"

    def chat_json(self, *a, **k):
        self.calls += 1
        return "ok"

    def test_connection(self):
        return {"ok": True, "reply": "ok"}


class _BadClient:
    def chat(self, *a, **k):
        raise L.LLMError("boom")

    def chat_json(self, *a, **k):
        raise L.LLMError("boom")

    def test_connection(self):
        return {"ok": False, "error": "boom"}


def _top():
    return {
        "gene": {"name": "m-1", "direction": "both",
                 "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
                 "exit": {"sl_pct": 0.02, "tp_pct": 0.04, "trail_pct": 0.0,
                          "max_hold_bars": 96},
                 "sizing": {"risk_pct": 0.01},
                 "meta": {"origin": "mutation", "parents": [], "reason": ""}},
        "fitness": 1.2,
        "metrics": {"avg_return_pct": 2.0, "win_rate_pct": 55.0,
                    "max_dd_pct": 3.0, "trades": 12},
        "valid": {"fitness": 0.4, "metrics": {"avg_return_pct": 0.8,
                                              "win_rate_pct": 50.0,
                                              "max_dd_pct": 2.0, "trades": 7}},
        "valid_passed": True,
        "valid_reason": "通过",
    }


class TestAiModeMapping(unittest.TestCase):
    def test_primary_is_local_main(self):
        r = L.LLMRouter([("primary", _OkClient()), ("fallback", _BadClient())])
        self.assertEqual(r.chat("s", "u"), "ok")
        self.assertEqual(r.ai_mode, "local_ollama")
        self.assertEqual(r.last_provider, "primary")

    def test_fallback_is_online(self):
        r = L.LLMRouter([("primary", _BadClient()), ("fallback", _OkClient())])
        self.assertEqual(r.chat("s", "u"), "ok")
        self.assertEqual(r.ai_mode, "online")
        self.assertEqual(r.last_provider, "fallback")

    def test_all_fail_rule_fallback(self):
        r = L.LLMRouter([("primary", _BadClient()), ("fallback", _BadClient())])
        self.assertIsNone(r.chat("s", "u"))
        self.assertEqual(r.ai_mode, "rule_fallback")

    def test_test_connection_uses_provider_name(self):
        r = L.LLMRouter([("primary", _OkClient()), ("fallback", _BadClient())])
        out = r.test_connection()
        self.assertEqual(out["ai_mode"], "local_ollama")

    def test_legacy_names_preserved(self):
        self.assertEqual(L.ai_mode_for_provider("online", 0), "online")
        self.assertEqual(L.ai_mode_for_provider("ollama", 1), "local_ollama")


class TestDecisionCardAiMode(unittest.TestCase):
    def test_card_includes_ai_mode(self):
        card = I.build_decision(
            generation=3, top=_top(), data_cfg=C.DataCfg(), mode="learning",
            llm_provider="fallback", ai_mode="online", ts=1)
        self.assertEqual(card["llm_provider"], "fallback")
        self.assertEqual(card["ai_mode"], "online")

    def test_card_ai_mode_defaults_empty(self):
        card = I.build_decision(
            generation=3, top=_top(), data_cfg=C.DataCfg(), mode="learning",
            ts=1)
        self.assertEqual(card["ai_mode"], "")

    def test_engine_current_ai_mode_tracks_provider_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = EvolutionEngine(Path(tmp) / "w", C.EvolveCfg())

            class _Stub:
                last_provider = "primary"
                ai_mode = "local_ollama"

            eng._llm_client = _Stub()
            self.assertEqual(eng._current_ai_mode(), "local_ollama")
            eng._llm_client.last_provider = "fallback"
            self.assertEqual(eng._current_ai_mode(), "online")
            eng._llm_client.last_provider = ""
            eng._llm_client.ai_mode = "rule_fallback"
            self.assertEqual(eng._current_ai_mode(), "rule_fallback")


if __name__ == "__main__":
    unittest.main()
