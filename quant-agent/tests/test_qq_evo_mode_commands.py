# -*- coding: utf-8 -*-
"""QQ 机器人 EvoTrader 三档模式中文指令测试。

覆盖：
  - 模式/当前模式查询（含数字快捷提示不含实盘、档位徽章）
  - 纯学习/模拟盘中文直切（映射到 evolve learning/paper + confirm）
  - 实盘模式高危拦截（默认拒绝、仅管理员、4 位随机码 30 秒有效、精准码才写入 live）
  - 红线：模式切换只写 8777 /api/evolve/mode，绝不触碰 8787/8788
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradeagent import qq_cards as C
from tradeagent.qqbot import CommandProcessor


ADMIN = "ADMIN_OPENID_1"
OTHER = "OTHER_OPENID_2"


class _FakeEvo:
    """记录对 8777 的请求，模拟 evolve status/mode 接口。"""

    def __init__(self, mode="learning", switch_ok=True):
        self.mode = mode
        self.switch_ok = switch_ok
        self.calls = []  # (method, path, body)

    def get(self, path):
        self.calls.append(("GET", path, None))
        return {"ok": True, "mode": self.mode}

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        if not self.switch_ok:
            return {"ok": False, "error": "拒绝"}
        self.mode = body.get("mode", self.mode)
        return {"ok": True, "mode": self.mode}


def make_proc(evo, mode="learning"):
    p = CommandProcessor(agent_url="http://x", admin_openids=[ADMIN])
    p.evo_current_mode = lambda: (p.EVOLVE_TO_MODE.get(evo.mode, "learn"), evo.mode, True)
    p.evo_switch_mode = lambda m: (True, m) if evo.switch_ok else (False, "拒绝")
    return p


class TestModeCards(unittest.TestCase):
    def test_badges(self):
        self.assertIn("🧠", C.mode_badge("learn"))
        self.assertIn("🧪", C.mode_badge("sim"))
        self.assertIn("🔒", C.mode_badge("live"))

    def test_mode_card_hides_live_in_digits(self):
        card = C.card_mode_md(mode="learn", raw_mode="learning")
        content = card["markdown"]["content"]
        self.assertIn("1 切纯学习", content)
        self.assertIn("2 切模拟盘", content)
        self.assertNotIn("切实盘", content)
        self.assertNotIn("3 切", content)

    def test_live_warn_card_has_pin_and_guard(self):
        card = C.card_live_warn_md(pin="1234", ttl_sec=30.0)
        content = card["markdown"]["content"]
        self.assertIn("1234", content)
        self.assertIn("8787", content)
        self.assertIn("30", content)

    def test_evo_card_badge_when_mode_given(self):
        card = C.card_evo_md(strategy_name="s1", principle="p", metrics={},
                             env="sim", mode="sim")
        self.assertIn("🧪", card["markdown"]["content"])


class TestModeQuery(unittest.TestCase):
    def test_query_returns_badge_and_digits(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("模式", ADMIN)
        self.assertIn("🧠 纯学习", out)
        self.assertIn("1 切纯学习", out)
        self.assertIn("2 切模拟盘", out)
        self.assertNotIn("3 切实盘", out)

    def test_current_mode_synonym(self):
        evo = _FakeEvo(mode="paper")
        p = make_proc(evo)
        out = p.handle("当前模式", ADMIN)
        self.assertIn("🧪 模拟盘测试", out)

    def test_digit_relay_1_to_learn_2_to_sim(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        p.handle("模式", ADMIN)  # 登记 1/2 分路
        out1 = p.handle("1", ADMIN)
        out2 = p.handle("2", ADMIN)
        self.assertIn("纯学习", out1)
        self.assertIn("模拟盘", out2)


class TestModeSwitch(unittest.TestCase):
    def test_learn_direct_switch(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("纯学习", ADMIN)
        self.assertIn("✅", out)
        self.assertIn("🧠", out)

    def test_sim_synonyms(self):
        for cmd in ("模拟盘", "模拟测试", "切模拟盘", "模拟盘测试"):
            with self.subTest(cmd=cmd):
                evo = _FakeEvo(mode="learning")
                p = make_proc(evo)
                out = p.handle(cmd, ADMIN)
                self.assertIn("✅", out)
                self.assertIn("🧪", out)

    def test_learn_synonyms(self):
        for cmd in ("纯学习", "切纯学习", "仅学习"):
            with self.subTest(cmd=cmd):
                evo = _FakeEvo(mode="learning")
                p = make_proc(evo)
                out = p.handle(cmd, ADMIN)
                self.assertIn("✅", out)

    def test_switch_only_posts_to_evolve(self):
        """红线：直切只调用 evo_switch_mode，不触碰 /api/command。"""
        evo = _FakeEvo(mode="learning")
        p = CommandProcessor(agent_url="http://agent", admin_openids=[ADMIN])
        posted = {}

        def fake_evo(m):
            posted["mode"] = m
            return True, m

        def fake_cmd(*a, **k):
            self.fail("模式切换不得调用 agent /api/command（会触碰 8787/8788）")

        p.evo_switch_mode = fake_evo
        p.post = fake_cmd
        p.handle("模拟盘", ADMIN)
        self.assertEqual(posted.get("mode"), "sim")


class TestLiveModeGuard(unittest.TestCase):
    def test_live_default_rejected_with_pin(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", ADMIN)
        self.assertIn("🚨", out)
        self.assertIn("默认拒绝", out)
        m = re.search(r"(\d{4})", out)
        self.assertIsNotNone(m, "应生成 4 位确认码")
        self.assertIn("30", out)

    def test_live_only_admin_can_start(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", OTHER)
        self.assertIn("管理员", out)
        self.assertNotIn("确认码", out)

    def test_pin_wrong_person_rejected(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", ADMIN)
        pin = re.search(r"(\d{4})", out).group(1)
        out2 = p.handle(pin, OTHER)
        self.assertIn("不一致", out2)

    def test_pin_exact_code_switches_live(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", ADMIN)
        pin = re.search(r"(\d{4})", out).group(1)
        switched = {}

        def fake_evo(m):
            switched["mode"] = m
            return True, m

        p.evo_switch_mode = fake_evo
        done = p.handle(pin, ADMIN)
        self.assertEqual(switched.get("mode"), "live")
        self.assertIn("🔒 实盘交易", done)
        self.assertIn("8787", done)

    def test_pin_consumed_once(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", ADMIN)
        pin = re.search(r"(\d{4})", out).group(1)
        p.handle(pin, ADMIN)  # 第一次消费
        # 第二次同码应失效（回落到帮助/其他分支，不再返回实盘成功回执）
        out2 = p.handle(pin, ADMIN)
        self.assertNotIn("已切换到 🔒", out2)

    def test_pin_expired_rejected(self):
        evo = _FakeEvo(mode="learning")
        p = make_proc(evo)
        out = p.handle("实盘模式", ADMIN)
        pin = re.search(r"(\d{4})", out).group(1)
        # 手动把该 pin 过期
        p._pin[pin]["expire"] = 0.0
        out2 = p.handle(pin, ADMIN)
        self.assertIn("过期", out2)


class TestEvolveApiMapping(unittest.TestCase):
    def test_mode_mapping_table(self):
        self.assertEqual(CommandProcessor.MODE_TO_EVOLVE,
                         {"learn": "learning", "sim": "paper", "live": "live"})
        self.assertEqual(CommandProcessor.EVOLVE_TO_MODE,
                         {"learning": "learn", "paper": "sim", "live": "live"})

    def test_switch_sends_paper_confirm(self):
        """sim→paper 必须带 confirm=PAPER；live→live 带 confirm=LIVE。"""
        import urllib.request

        p = CommandProcessor(agent_url="http://agent", evolve_url="http://evo:8777")
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok":true,"mode":"paper"}'

        def fake_urlopen(req, timeout=None):
            captured["path"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResp()

        orig = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            ok, info = p.evo_switch_mode("sim")
        finally:
            urllib.request.urlopen = orig
        self.assertTrue(ok)
        self.assertTrue(captured["path"].endswith("/api/evolve/mode"))
        self.assertEqual(captured["body"], {"mode": "paper", "confirm": "PAPER"})


if __name__ == "__main__":
    unittest.main()
