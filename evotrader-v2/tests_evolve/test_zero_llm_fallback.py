# -*- coding: utf-8 -*-
"""零 LLM 自主进化兜底测试：多级路由 / 指标定向变异 / 离线中文解释。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import llm as L
from evolve import mutator as M
from evolve import explainer as E
from evolve import gene as G


class _BadClient:
    """模拟 401 / 连接拒绝的 provider。"""
    def __init__(self, exc=None):
        self.exc = exc or L.LLMError("HTTP 401: invalid api key")
        self.calls = 0

    def chat(self, *a, **k):
        self.calls += 1
        raise self.exc

    def chat_json(self, *a, **k):
        self.calls += 1
        raise self.exc

    def test_connection(self):
        return {"ok": False, "error": str(self.exc)[:100]}


class _OkClient:
    def __init__(self, payload=None):
        self.payload = payload if payload is not None else "ok"
        self.calls = 0

    def chat(self, *a, **k):
        self.calls += 1
        return self.payload

    def chat_json(self, *a, **k):
        self.calls += 1
        return self.payload

    def test_connection(self):
        return {"ok": True, "reply": "ok"}


class TestMultiLevelRouting(unittest.TestCase):
    def test_online_first(self):
        r = L.LLMRouter([("online", _OkClient()), ("ollama", _BadClient())])
        self.assertEqual(r.chat("s", "u"), "ok")
        self.assertEqual(r.ai_mode, "online")

    def test_failover_to_ollama(self):
        r = L.LLMRouter([("online", _BadClient()), ("ollama", _OkClient())])
        self.assertEqual(r.chat("s", "u"), "ok")
        self.assertEqual(r.ai_mode, "local_ollama")

    def test_both_fail_returns_none(self):
        r = L.LLMRouter([("online", _BadClient()), ("ollama", _BadClient())])
        out = r.chat("s", "u")
        self.assertIsNone(out)                  # 0 毫秒返回 None，不抛错
        self.assertEqual(r.ai_mode, "rule_fallback")

    def test_both_fail_connection_refused(self):
        refused = L.LLMError("Connection refused: 127.0.0.1:11434")
        r = L.LLMRouter([("online", _BadClient()), ("ollama", _BadClient(refused))])
        self.assertIsNone(r.chat_json("s", "u"))
        self.assertEqual(r.ai_mode, "rule_fallback")

    def test_none_not_raising(self):
        """关键：全失败必须返回 None 而非抛错（不阻塞进化主循环）。"""
        r = L.LLMRouter([("only", _BadClient())])
        try:
            out = r.chat("s", "u")
        except Exception:  # noqa: BLE001
            self.fail("LLMRouter 全失败不应抛错")
        self.assertIsNone(out)

    def test_test_connection_ai_mode(self):
        r = L.LLMRouter([("online", _BadClient()), ("ollama", _OkClient())])
        out = r.test_connection()
        self.assertTrue(out["ok"])
        self.assertEqual(out["ai_mode"], "local_ollama")


def _gene(**kw):
    base = {
        "version": 1, "name": "g", "direction": "both",
        "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "exit": {"sl_pct": 0.02, "tp_pct": 0.04, "trail_pct": 0.0,
                 "max_hold_bars": 96, "be_at_r": 1.0, "partial_close_r": 0.5,
                 "chandelier_atr": 2.0},
        "sizing": {"risk_pct": 0.01},
        "meta": {"origin": "seed", "parents": [], "reason": ""},
    }
    base.update(kw)
    return base


class TestMetricGuidedMutator(unittest.TestCase):
    def test_low_payoff_tightens_stop_and_widens_chandelier(self):
        g = G.normalize(_gene())[0]
        low_payoff = {"trades": 30, "avg_win": 1.0, "avg_loss": -2.0,
                      "max_dd_pct": 3.0, "win_rate_pct": 60.0}
        self.assertLess(M.payoff_ratio(low_payoff), 1.6)
        out = M.mutate_guided(g, low_payoff, seed=7)
        # 收紧止损
        self.assertLess(out["exit"]["sl_pct"], g["exit"]["sl_pct"])
        # 放宽吊灯追踪
        self.assertGreater(out["exit"]["chandelier_atr"], g["exit"]["chandelier_atr"])
        self.assertEqual(out["meta"]["origin"], "metric_guided")

    def test_no_shortfall_jitter_does_not_crash(self):
        """无短板时轻微扰动 entry int 参数：不得抛 _clamp_int 参数个数错误。"""
        g = G.normalize(_gene())[0]
        healthy = {"trades": 30, "avg_win": 3.0, "avg_loss": -1.0,
                   "max_dd_pct": 3.0, "win_rate_pct": 70.0}
        self.assertFalse(any(M.metrics_shortfall(healthy).values()))
        # 修复前：_clamp_int(v, *(int, lo, hi)) → 4 positional args → TypeError
        out = M.mutate_guided(g, healthy, seed=1)
        norm, _ = G.normalize(out)
        p = norm["entry"]["params"]
        spec = G.ENTRY_SPECS["ema_cross"]
        for k in ("fast", "slow"):
            self.assertGreaterEqual(p[k], spec[k][1])
            self.assertLessEqual(p[k], spec[k][2])

    def test_low_trades_loosens_entry(self):
        g = G.normalize(_gene())[0]
        few = {"trades": 2, "avg_win": 1.0, "avg_loss": -1.0,
               "max_dd_pct": 2.0, "win_rate_pct": 70.0}
        short = M.metrics_shortfall(few)
        self.assertTrue(short["low_trades"])
        out = M.mutate_guided(g, few, seed=3)
        # EMA 慢线缩短 → 更容易触发
        self.assertLess(out["entry"]["params"]["slow"], g["entry"]["params"]["slow"])

    def test_high_dd_tightens_be(self):
        g = G.normalize(_gene())[0]
        big_dd = {"trades": 30, "avg_win": 3.0, "avg_loss": -1.0,
                  "max_dd_pct": 15.0, "win_rate_pct": 60.0}
        short = M.metrics_shortfall(big_dd)
        self.assertTrue(short["high_dd"])
        out = M.mutate_guided(g, big_dd, seed=5)
        self.assertLess(out["exit"]["be_at_r"], g["exit"]["be_at_r"])

    def test_deterministic(self):
        g = G.normalize(_gene())[0]
        m = {"trades": 30, "avg_win": 1.0, "avg_loss": -2.0,
             "max_dd_pct": 3.0, "win_rate_pct": 60.0}
        a = M.mutate_guided(g, m, seed=11)
        b = M.mutate_guided(g, m, seed=11)
        self.assertEqual(G.fingerprint(a), G.fingerprint(b))

    def test_output_is_valid_gene(self):
        g = G.normalize(_gene())[0]
        m = {"trades": 2, "avg_win": 1.0, "avg_loss": -2.0,
             "max_dd_pct": 15.0, "win_rate_pct": 30.0}
        out = M.mutate_guided(g, m, seed=1)
        norm, fixes = G.normalize(out)
        self.assertEqual(norm["entry"]["type"], g["entry"]["type"])


class TestOfflineExplainer(unittest.TestCase):
    def test_full_readable(self):
        g = G.normalize(_gene())[0]
        info = E.explain_gene_offline(g)
        for key in ("summary", "market", "principle", "entry_detail",
                    "exit_detail", "risk_rule", "direction", "warnings"):
            self.assertIn(key, info)
        self.assertIn("EMA", info["summary"])
        self.assertIn("止损", info["exit_detail"])
        self.assertIn("风险", info["risk_rule"])

    def test_rsi_warning_when_no_tp(self):
        g = G.normalize(_gene(entry={"type": "rsi_reversion",
                                     "params": {"period": 14, "lo": 30, "hi": 70}},
                              exit={"sl_pct": 0.02, "tp_pct": 0.0,
                                    "trail_pct": 0.0, "max_hold_bars": 64,
                                    "be_at_r": 1.0, "partial_close_r": 0.5,
                                    "chandelier_atr": 2.0}))[0]
        info = E.explain_gene_offline(g)
        self.assertTrue(any("止盈" in w for w in info["warnings"]))

    def test_card_text(self):
        g = G.normalize(_gene())[0]
        card = E.explain_gene_card(g)
        self.assertIn("策略原理", card)
        self.assertIn("出场风控", card)

    def test_all_entry_types(self):
        for et, params in [
            ("ema_cross", {"fast": 9, "slow": 34}),
            ("rsi_reversion", {"period": 14, "lo": 30, "hi": 70}),
            ("donchian_break", {"lookback": 55}),
            ("macd_cross", {"fast": 12, "slow": 26, "signal": 9}),
            ("atr_trend", {"ema": 100, "atr_n": 14}),
        ]:
            g = G.normalize(_gene(entry={"type": et, "params": params}))[0]
            info = E.explain_gene_offline(g)
            self.assertTrue(info["summary"])
            self.assertTrue(info["entry_detail"])
            self.assertNotEqual(info["market"], "")


if __name__ == "__main__":
    unittest.main()
