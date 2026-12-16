# -*- coding: utf-8 -*-
"""QQ 机器人升级测试：互动卡片 / 回调路由 / 白名单 / 二次确认 / 新指令 / 分级通知。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradeagent import qq_cards as C
from tradeagent.qqbot import CommandProcessor, notify_allowed, parse_openids


class TestCards(unittest.TestCase):
    def test_ark_when_template_configured(self):
        card = C.card_evo_strategy(
            strategy_name="evo_ema_cross_ab", metrics={"win_rate": 0.55, "sharpe": 1.2,
                                                       "avg_return": 3.0},
            env="sim", enable_buttons=True, template_id="tpl_1")
        self.assertEqual(card["kind"], "ark")
        self.assertEqual(card["ark"]["template"], "tpl_1")
        # 两个按钮：晋升 + 详情
        btns = card["ark"]["keyboard"][0]["rows"][0]["buttons"]
        self.assertEqual(len(btns), 2)
        self.assertIn("晋升至实盘", btns[0]["label"])

    def test_degrade_without_template(self):
        card = C.card_evo_strategy(
            strategy_name="evo_x", metrics={}, env="sim",
            enable_buttons=True, template_id="")
        self.assertEqual(card["kind"], "text")
        self.assertIn("降级", card["content"])

    def test_degrade_when_buttons_disabled(self):
        card = C.card_alert(title="熔断", desc="日亏损超限", env="live",
                            enable_buttons=False, template_id="tpl")
        self.assertEqual(card["kind"], "text")

    def test_alert_card_has_three_buttons(self):
        card = C.card_alert(title="熔断", desc="x", env="live",
                            enable_buttons=True, template_id="t")
        btns = card["ark"]["keyboard"][0]["rows"][0]["buttons"]
        self.assertEqual(len(btns), 3)
        labels = " ".join(b["label"] for b in btns)
        self.assertIn("全平", labels)
        self.assertIn("暂停", labels)
        self.assertIn("解除熔断", labels)

    def test_digest_card_three_buttons(self):
        card = C.card_digest(title="战报", desc="x", env="sim",
                             enable_buttons=True, template_id="t")
        btns = card["ark"]["keyboard"][0]["rows"][0]["buttons"]
        self.assertEqual(len(btns), 3)

    def test_confirm_card_ttl(self):
        card = C.card_confirm(action="panic", summary="将全平", env="live",
                              ttl_sec=15, enable_buttons=True, template_id="t")
        self.assertEqual(card["kind"], "ark")
        self.assertIn("15", card["ark"]["content"]["text"]["elements"][0]["data"]["text"])

    def test_env_tag_in_fallback(self):
        card = C.card_alert(title="t", desc="d", env="live",
                            enable_buttons=False, template_id="")
        self.assertIn("【实盘】", card["content"])


class _FakeProc:
    """记录动作的最小 processor 替身。"""

    def __init__(self):
        self.calls = []

    def begin_confirm(self, action, payload):
        self.calls.append(("begin", action))
        return f"待确认 {action}"

    def execute_pending(self, action, openid):
        self.calls.append(("exec", action))
        return f"已执行 {action}"

    def handle(self, text, openid):
        self.calls.append(("handle", text))
        return f"OK:{text}"


class TestInteractionRouter(unittest.TestCase):
    def test_panic_needs_confirm(self):
        p = _FakeProc()
        r = C.InteractionRouter(p)
        out = r.route(C.ACT_PANIC, "panic", "u1")
        self.assertIn("待确认", out)
        self.assertEqual(p.calls[0], ("begin", "panic"))

    def test_confirm_executes(self):
        p = _FakeProc()
        r = C.InteractionRouter(p)
        out = r.route(C.ACT_CONFIRM, "confirm:panic", "u1")
        self.assertIn("已执行", out)
        self.assertEqual(p.calls[0], ("exec", "panic"))

    def test_cancel(self):
        p = _FakeProc()
        r = C.InteractionRouter(p)
        self.assertIn("取消", r.route(C.ACT_CANCEL, "cancel:panic", "u1"))

    def test_chart_action(self):
        p = _FakeProc()
        r = C.InteractionRouter(p)
        r.route(C.ACT_CHART, "chart", "u1")
        self.assertEqual(p.calls[0], ("handle", "净值图"))


class TestWhitelist(unittest.TestCase):
    def test_not_admin_by_default(self):
        p = CommandProcessor(agent_url="http://x", admin_openids=["a"])
        self.assertTrue(p._is_admin("a"))
        self.assertFalse(p._is_admin("b"))

    def test_bind_owner_when_empty(self):
        p = CommandProcessor(agent_url="http://x")
        msg = p.bind_owner("first_user")
        self.assertIn("已绑定", msg)
        self.assertTrue(p._is_admin("first_user"))

    def test_bind_owner_skipped_when_configured(self):
        p = CommandProcessor(agent_url="http://x", admin_openids=["a"])
        self.assertEqual(p.bind_owner("b"), "")
        self.assertFalse(p._is_admin("b"))

    def test_owner_counts_as_admin(self):
        p = CommandProcessor(agent_url="http://x", owner_openids=["o"])
        self.assertTrue(p._is_admin("o"))


class TestTwoStepConfirm(unittest.TestCase):
    def test_begin_then_execute(self):
        p = CommandProcessor(agent_url="http://x", admin_openids=["u"])
        msg = p.begin_confirm("panic", {"label": "全平", "openid": "u",
                                        "ttl": 15.0})
        self.assertIn("15", msg)
        self.assertIn("panic", p._pending)

    def test_expired_rejected(self):
        import time
        p = CommandProcessor(agent_url="http://x")
        p.begin_confirm("unlock", {"openid": "u", "ttl": -1.0,
                                   "opened_at": time.time()})
        out = p.execute_pending("unlock", "u")
        self.assertIn("过期", out)

    def test_wrong_person_rejected(self):
        p = CommandProcessor(agent_url="http://x")
        p.begin_confirm("panic", {"openid": "u1", "ttl": 15.0})
        out = p.execute_pending("panic", "u2")
        self.assertIn("不一致", out)


class TestNotifyRouting(unittest.TestCase):
    def test_live_all(self):
        self.assertTrue(notify_allowed("live", "entry"))
        self.assertTrue(notify_allowed("live", "digest"))

    def test_sim_only_protection_and_digest(self):
        self.assertFalse(notify_allowed("sim", "entry"))
        self.assertFalse(notify_allowed("sim", "exit"))
        self.assertTrue(notify_allowed("sim", "protection"))
        self.assertTrue(notify_allowed("sim", "digest"))

    def test_none_rule(self):
        self.assertFalse(notify_allowed("live", "protection", live_rule="none"))

    def test_custom_rule(self):
        self.assertTrue(notify_allowed("sim", "evolve",
                                       sim_rule="evolve,digest"))
        self.assertFalse(notify_allowed("sim", "entry",
                                        sim_rule="evolve,digest"))

    def test_parse_openids(self):
        self.assertEqual(parse_openids("a, b ,,c"), ["a", "b", "c"])


class TestCharts(unittest.TestCase):
    def test_equity_chart_or_graceful(self):
        from tradeagent import charts
        import time
        now = time.time()
        hist = [{"t": now - i * 3600, "v": 1000 + i} for i in range(30)]
        png = charts.equity_chart_png(hist, days=7)
        # matplotlib 可用 → PNG 魔数；不可用 → None（降级）
        if png is not None:
            self.assertTrue(png.startswith(b"\x89PNG"))

    def test_insufficient_data_returns_none(self):
        from tradeagent import charts
        self.assertIsNone(charts.equity_chart_png([], days=7))
        self.assertIsNone(charts.equity_chart_png([{"t": 1, "v": 2}], days=7))


if __name__ == "__main__":
    unittest.main()
