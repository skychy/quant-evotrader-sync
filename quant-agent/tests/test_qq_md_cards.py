# -*- coding: utf-8 -*-
"""免模板 Markdown 卡片：8 类场景、敏感字符/外链清洗、三级降级。"""
from __future__ import annotations

import unittest
from unittest import mock

from tradeagent import qq_cards as C


class TestSanitize(unittest.TestCase):
    def test_unbalanced_asterisk_escaped(self):
        self.assertIn(r"\*", C.sanitize_qq_markdown("未闭合 * 星号"))
        # 成对的保留
        self.assertEqual(C.sanitize_qq_markdown("**加粗**"), "**加粗**")

    def test_unclosed_code_fence(self):
        # 未闭合反引号会被转义（加 \ 前缀），避免触发 QQ Markdown 渲染错误
        out = C.sanitize_qq_markdown("代码 ` 未完成")
        self.assertIn("\\`", out)
        self.assertNotIn("```", out)

    def test_angle_bracket(self):
        out = C.sanitize_qq_markdown("a<b>c")
        self.assertNotIn("<", out)

    def test_external_link_masked(self):
        out = C.sanitize_qq_markdown("见 http://evil.com/x?y=1 与 https://a.cn/p")
        self.assertNotIn("http://", out)
        self.assertNotIn("https://", out)
        self.assertIn("[链接:", out)

    def test_extra_newlines_collapsed(self):
        self.assertNotIn("\n\n\n", C.sanitize_qq_markdown("a\n\n\n\nb"))

    def test_empty(self):
        self.assertEqual(C.sanitize_qq_markdown(""), "")


class TestBuildMdCard(unittest.TestCase):
    def test_msg_type_is_two(self):
        p = C.build_md_card(title="账户概览", env_tag="🔵【模拟】",
                            summary_quote="权益 100U", bullets=["a", "b"],
                            footer_hint="提示")
        self.assertEqual(p["msg_type"], 2)
        self.assertIn("markdown", p)

    def test_layout_order(self):
        p = C.build_md_card(title="T", env_tag="【E】", summary_quote="Q",
                            bullets=["- x"], footer_hint="F")
        md = p["markdown"]["content"]
        self.assertLess(md.index("**【E】 T**"), md.index("> Q"))
        self.assertLess(md.index("> Q"), md.index("---"))
        self.assertLess(md.index("---"), md.index("F"))

    def test_no_table_syntax(self):
        p = C.build_md_card(title="T", bullets=["a", "b"])
        self.assertNotIn("|", p["markdown"]["content"])

    def test_buttons_add_keyboard(self):
        p = C.build_md_card(title="T",
                            buttons=[C._btn("确认", C.ACT_CONFIRM, "panic")])
        self.assertIn("keyboard", p["markdown"])
        q = C.build_md_card(title="T", markdown_only=True,
                           buttons=[C._btn("确认", C.ACT_CONFIRM, "panic")])
        self.assertNotIn("keyboard", q["markdown"])

    def test_text_to_md_card(self):
        p = C.text_to_md_card("状态\n权益 100U\n持仓 2 个")
        self.assertEqual(p["msg_type"], 2)
        self.assertIn("权益 100U", p["markdown"]["content"])


class TestEightScenarios(unittest.TestCase):
    """8 类场景全部输出 msg_type=2。"""

    def test_all_scenarios_msg_type_two(self):
        cards = [
            C.card_status_md(state={"equity": 100, "day_start_equity": 95,
                                    "slots": [{"enabled": True}],
                                    "dry_run": True, "breaker": {},
                                    "stats": {"win_rate": 55, "payoff": 1.8}},
                               ladder={"ladder": {"enabled": True, "rounds": 2,
                                                 "cap_usdt": 100}}, env="sim"),
            C.card_positions_md(state={"positions": [
                {"position_side": "LONG", "symbol": "BTC", "entry": 60000,
                 "mark": 60600, "unrealized": 12.3, "stop": 59000}]}, env="sim"),
            C.card_trades_md(data={"trades": [
                {"symbol": "BTC", "side": "LONG", "pnl_net": 12.3,
                 "r_multiple": 1.6, "exit_reason": "止盈"}]}, env="sim"),
            C.card_trade_event_md(event="1R 保本上移",
                                  detail="BTC 止损上移至 60000", env="sim"),
            C.card_risk_md(title="连亏 4 笔熔断", detail="已暂停开仓",
                            env="sim", severity="error"),
            C.card_evo_md(strategy_name="g-abc", principle="EMA金叉+1.5R分批",
                          metrics={"win_rate": 0.55, "payoff_ratio": 2.1,
                                   "sharpe": 1.3, "avg_return_pct": 3.2},
                          env="sim"),
            C.card_receipt_md(command="/pause", result="已暂停", ok=True,
                              env="sim"),
            C.card_confirm_md(action="panic", summary="一键清仓", env="sim"),
            C.card_help_md(help_text="📊 查询\n/status 状态", env="sim"),
            C.card_logs_md(logs=["Traceback at http://x.com/a"], env="sim"),
        ]
        self.assertEqual(len(cards), 10)
        for c in cards:
            self.assertEqual(c["msg_type"], 2)
            self.assertTrue(c["markdown"]["content"])

    def test_logs_stack_and_url_not_rejected(self):
        """/logs 含报错堆栈和 URL 时，外链被去链、不触发拒收。"""
        p = C.card_logs_md(
            logs=["Traceback (most recent call last):\n"
                  "  File \"x.py\", line 1\n"
                  "ValueError: bad url http://api.x.com/v1"], env="sim")
        content = p["markdown"]["content"]
        self.assertEqual(p["msg_type"], 2)
        self.assertNotIn("http://", content)
        self.assertNotIn("https://", content)

    def test_positions_empty(self):
        p = C.card_positions_md(state={"positions": []}, env="sim")
        self.assertEqual(p["msg_type"], 2)


class TestThreeTierFallback(unittest.TestCase):
    """三级平滑降级：Markdown+按钮 → 纯 Markdown → msg_type=0。"""

    def _client(self):
        from tradeagent import qqbot
        c = qqbot.QQClient("app", "secret", timeout=1)
        c._token = "tok"
        c._expires_at = 9999999999
        return c

    def test_tier_one_success(self):
        c = self._client()
        p = C.build_md_card(title="T",
                            buttons=[C._btn("确认", C.ACT_CONFIRM, "panic")])
        with mock.patch.object(c, "_authorized", return_value={}) as m:
            c.send_md_card("user", "oid", p)
        sent = m.call_args[0][1]
        self.assertIn("keyboard", sent["markdown"])

    def test_tier_two_strips_keyboard(self):
        """按钮权限受限 → 剥离 keyboard 重发纯 Markdown。"""
        c = self._client()
        p = C.build_md_card(title="T",
                            buttons=[C._btn("确认", C.ACT_CONFIRM, "panic")])
        calls = []

        def side_effect(path, payload, **kw):
            calls.append(payload)
            if "keyboard" in payload.get("markdown", {}):
                raise RuntimeError("QQ OpenAPI 错误 100019：键盘按钮无权限")
            return {}

        with mock.patch.object(c, "_authorized", side_effect=side_effect):
            c.send_md_card("user", "oid", p)
        self.assertEqual(len(calls), 2)
        self.assertIn("keyboard", calls[0]["markdown"])
        self.assertNotIn("keyboard", calls[1]["markdown"])
        self.assertEqual(calls[1]["msg_type"], 2)

    def test_tier_three_plain_text(self):
        """Markdown 校验失败 → 剥除标签降级 msg_type=0 纯文本。"""
        c = self._client()
        p = C.build_md_card(title="T", summary_quote="> 引用",
                           footer_hint="尾部")
        calls = []

        def side_effect(path, payload, **kw):
            calls.append(payload)
            if payload["msg_type"] == 2:
                raise RuntimeError("QQ OpenAPI 错误 100018：Markdown 校验失败")
            return {}

        with mock.patch.object(c, "_authorized", side_effect=side_effect):
            c.send_md_card("user", "oid", p)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["msg_type"], 0)
        # 纯文本已剥除格式标签
        self.assertNotIn("**", calls[1]["content"])
        self.assertNotIn("> ", calls[1]["content"])
        self.assertIn("T", calls[1]["content"])

    def test_strip_markdown_to_text(self):
        md = "**标题**\n\n> 引用\n\n- 项1\n\n---\n\n尾部"
        out = C.strip_markdown_to_text(md)
        self.assertNotIn("**", out)
        self.assertNotIn("---", out)
        self.assertNotIn("- ", out)
        self.assertIn("标题", out)


class TestAllMessagesCardSwitch(unittest.TestCase):
    def test_config_default_true(self):
        from tradeagent.config import QQCfg
        q = QQCfg()
        self.assertTrue(getattr(q, "all_messages_card", False))


if __name__ == "__main__":
    unittest.main()
