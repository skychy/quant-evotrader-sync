# -*- coding: utf-8 -*-
"""batch4 单元测试：控制台下单适配层 / 风控护栏 / paper 纸面成交 / live 护栏。

覆盖四件：
  1. broker 适配层默认关闭，不连交易所、不崩（order_enabled=False）。
  2. order_enabled=True 但无控制台/无 Key → 优雅降级 available=False（不静默下单）。
  3. RiskGuard 三条护栏（单笔名义额/持仓数/当日亏损）逐一拦截。
  4. _paper_forward 按回测同规则推演（不触达交易所、有成交记录）。
  5. live 无批准时 start() 拒绝（绝不静默假装运行）。
  6. BrokerDisabled / BrokerBlocked 写操作全拦（enabled=False）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import broker as BR
from evolve import config as C
from evolve import market as M
from evolve.engine import EvolutionEngine, ModeError


def _gene():
    return {
        "name": "t-ema",
        "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "direction": "both",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04,
                 "trail_pct": 0.0, "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
    }


class BrokerDisabledTests(unittest.TestCase):
    def test_default_disabled_no_crash(self):
        """order_enabled=False：broker 构建成功但不可用，不连交易所。"""
        cfg = C.EvolveCfg()
        cfg.live.order_enabled = False
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
        self.assertFalse(eng._broker.available)
        self.assertFalse(eng._broker.enabled)

    def test_order_enabled_but_no_console_degrades(self):
        """order_enabled=True 但无控制台主配置：降级 available=False，不崩。"""
        cfg = C.EvolveCfg()
        cfg.live.order_enabled = True
        cfg.notify.main_config = ""
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
        self.assertFalse(eng._broker.available)
        self.assertTrue(eng._broker._init_error)
        self.assertFalse(eng.broker_status()["available"])

    def test_write_methods_raise_when_disabled(self):
        """enabled=False 时所有写操作抛 BrokerDisabled（绝不静默下单）。"""
        b = BR.ConsoleBroker(enabled=False, risk=BR.RiskGuard(), notional_usdt=20)
        for coro in (
            lambda: b.place_market("buy", 1e-4, client_id="x", confirm="LIVE"),
            lambda: b.close_position(confirm="LIVE"),
        ):
            with self.assertRaises(BR.BrokerDisabled):
                coro()


class RiskGuardTests(unittest.TestCase):
    def test_notional_cap_blocks(self):
        g = BR.RiskGuard()
        ok, reason = g.check(equity=1000, open_positions=0, notional=500)
        self.assertFalse(ok)
        self.assertIn("名义额", reason)

    def test_max_positions_blocks(self):
        g = BR.RiskGuard()
        ok, reason = g.check(equity=1000, open_positions=3, notional=50)
        self.assertFalse(ok)
        self.assertIn("上限", reason)

    def test_daily_loss_blocks(self):
        g = BR.RiskGuard()
        g._roll_day(1000.0)
        ok, reason = g.check(equity=900.0, open_positions=0, notional=50)
        self.assertFalse(ok)
        self.assertIn("亏损", reason)

    def test_normal_passes_and_counts(self):
        g = BR.RiskGuard()
        ok, _ = g.check(equity=1000, open_positions=0, notional=100)
        self.assertTrue(ok)
        g.mark_placed()
        self.assertEqual(g.snapshot()["placed"], 1)

    def test_zero_equity_blocks(self):
        g = BR.RiskGuard()
        ok, _ = g.check(equity=0.0, open_positions=0, notional=50)
        self.assertFalse(ok)


class PaperForwardTests(unittest.TestCase):
    def test_paper_forward_produces_trades(self):
        """_paper_forward 在合成数据上按回测规则推演，有成交且结构完整。"""
        cfg = C.EvolveCfg()
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
            bars = M.synthetic_bars(seed=42, n=300)
            fwd = eng._paper_forward(_gene(), bars)
        self.assertGreater(fwd["n_trades"], 0)
        self.assertIn("equity", fwd)
        self.assertIn("return_pct", fwd)
        self.assertEqual(len(fwd["trades"]), fwd["n_trades"])
        for t in fwd["trades"]:
            self.assertIn("pnl", t)
            self.assertIn("reason", t)
            self.assertIn(t["reason"], {
                "stop_loss", "take_profit", "max_hold", "signal_flip",
                "data_end", "stop_gap", "take_profit_gap"})

    def test_paper_forward_no_exchange_call(self):
        """paper 推演绝不触达 broker：broker 保持不可用。"""
        cfg = C.EvolveCfg()
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
            bars = M.synthetic_bars(seed=7, n=300)
            eng._paper_forward(_gene(), bars)
            self.assertFalse(eng._broker.available)

    def test_paper_step_skips_on_short_data(self):
        """行情不足 30 根时跳过，不记账不崩。"""
        cfg = C.EvolveCfg()
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
            eng._paper_step({"gene": _gene(), "fitness": 1.0})
            # 无数据段 → 直接返回，paper_ledger 不生成
            self.assertFalse(os.path.exists(
                os.path.join(d, "paper_ledger.jsonl")))


class LiveGuardTests(unittest.TestCase):
    def test_live_start_rejected_without_order_enabled(self):
        """live 模式未开 order_enabled：start() 拒绝（绝不静默假装运行）。"""
        cfg = C.EvolveCfg()
        cfg.mode = "live"
        cfg.live.order_enabled = False
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
            with self.assertRaises(ModeError) as cm:
                eng.start(1)
        self.assertIn("order_enabled", str(cm.exception))

    def test_live_step_skips_when_broker_unavailable(self):
        """broker 不可用时 _live_step 跳过，不崩、不下单。"""
        cfg = C.EvolveCfg()
        cfg.mode = "live"
        with tempfile.TemporaryDirectory() as d:
            eng = EvolutionEngine(d, cfg)
            eng._live_step({"gene": _gene(), "fitness": 1.0})
        self.assertFalse(eng._broker.available)


class ConsoleBrokerEnvTests(unittest.TestCase):
    """broker 跟随控制台 env，evolve 不做任何域名/环境切换。"""

    def _fake_cfg(self, sym="BTC/USDT:USDT"):
        import types
        return types.SimpleNamespace(symbol=sym)

    def test_symbol_follows_console_cfg(self):
        b = BR.ConsoleBroker(enabled=False, risk=BR.RiskGuard(),
                             notional_usdt=20, console_cfg=self._fake_cfg())
        self.assertEqual(b.symbol, "BTC/USDT:USDT")

    def test_env_empty_when_no_broker(self):
        b = BR.ConsoleBroker(enabled=False, risk=BR.RiskGuard(), notional_usdt=20)
        self.assertEqual(b.env, "")


class UpdateLiveTests(unittest.TestCase):
    """live.order_enabled 接配置面板：/api/evolve/live → engine.update_live。"""

    def _engine(self):
        cfg = C.EvolveCfg()
        cfg.notify.main_config = ""
        d = tempfile.mkdtemp()
        return EvolutionEngine(d, cfg)

    def test_off_needs_no_confirm(self):
        """关掉真实下单不需要确认词。"""
        eng = self._engine()
        r = eng.update_live(order_enabled=False)
        self.assertTrue(r["ok"])
        self.assertFalse(r["live"]["enabled"])

    def test_on_requires_confirm(self):
        """开真实下单缺确认词 → 拒绝（防误触，页面与接口同守）。"""
        eng = self._engine()
        with self.assertRaises(ModeError) as cm:
            eng.update_live(order_enabled=True)
        self.assertIn("LIVE", str(cm.exception))
        self.assertFalse(eng.cfg.live.order_enabled)

    def test_on_with_confirm_rebuilds_broker(self):
        """有确认词 → 通过并重建 broker（无控制台时降级不可用）。"""
        eng = self._engine()
        r = eng.update_live(order_enabled=True, confirm="LIVE", sandbox=True,
                            notional_usdt=20)
        self.assertTrue(r["ok"])
        self.assertTrue(r["live"]["enabled"])
        self.assertFalse(r["live"]["available"])   # 无控制台 broker → 降级

    def test_snapshot_exposes_live(self):
        """snapshot 暴露 live 配置段（前端配置面板回显用）。"""
        eng = self._engine()
        snap = eng.snapshot()
        self.assertIn("live", snap)
        self.assertIn("broker", snap)
        for k in ("order_enabled", "sandbox", "symbol", "notional_usdt",
                  "max_notional_pct", "max_positions",
                  "max_daily_loss_pct", "paper_enabled"):
            self.assertIn(k, snap["live"])
        self.assertFalse(snap["live"]["order_enabled"])

    def test_risk_params_update(self):
        """风控护栏参数热更新立即生效。"""
        eng = self._engine()
        r = eng.update_live(max_notional_pct=0.3, max_positions=5,
                            max_daily_loss_pct=0.1)
        self.assertTrue(r["ok"])
        self.assertEqual(r["live"]["risk"]["max_positions"], 5)

    def test_hot_apply_while_running(self):
        """持续挂机进化运行中，保存下单配置可热更新并立即生效（不再拦截）。"""
        eng = self._engine()
        eng.phase = "running"
        r = eng.update_live(max_positions=4, notional_usdt=60)
        self.assertTrue(r["ok"])
        self.assertEqual(eng.cfg.live.max_positions, 4)
        self.assertEqual(eng.cfg.live.notional_usdt, 60)

    def test_paper_config(self):
        """paper 配置项可独立更新。"""
        eng = self._engine()
        r = eng.update_live(paper_enabled=False, paper_initial_equity=5000)
        self.assertTrue(r["ok"])
        self.assertFalse(eng.cfg.live.paper_enabled)
        self.assertEqual(eng.cfg.live.paper_initial_equity, 5000.0)


class ModeSwitchGateTests(unittest.TestCase):
    """切档门控：live_enabled 配置级总闸已移除，仅 confirm=LIVE 确认词守门。"""

    def _engine(self, live_enabled=False):
        cfg = C.EvolveCfg()
        cfg.live_enabled = live_enabled
        cfg.notify.main_config = ""
        return EvolutionEngine(tempfile.mkdtemp(), cfg)

    def test_live_with_confirm_without_live_enabled(self):
        """未配置 live_enabled 时，带 confirm=LIVE 可正常切到 live。"""
        eng = self._engine(live_enabled=False)
        self.assertFalse(eng.cfg.live_enabled)
        r = eng.set_mode("live", confirm="LIVE")
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "live")
        self.assertEqual(eng.cfg.mode, "live")

    def test_live_without_confirm_blocked(self):
        """缺 confirm 仍拦截（409 由 server 层映射），即便 live_enabled=True 也不放行。"""
        for live_enabled in (False, True):
            eng = self._engine(live_enabled=live_enabled)
            with self.assertRaises(ModeError) as cm:
                eng.set_mode("live")
            self.assertIn("LIVE", str(cm.exception))
            self.assertEqual(eng.cfg.mode, "learning")

    def test_live_confirm_case_insensitive(self):
        """confirm 大小写/空白不敏感（沿用 .strip().upper() 语义）。"""
        eng = self._engine()
        r = eng.set_mode("live", confirm="  live  ")
        self.assertEqual(r["mode"], "live")

    def test_paper_still_requires_confirm(self):
        """paper 门控不受本次改动影响，仍需 confirm=PAPER。"""
        eng = self._engine()
        with self.assertRaises(ModeError):
            eng.set_mode("paper")
        self.assertEqual(eng.cfg.mode, "learning")
        r = eng.set_mode("paper", confirm="PAPER")
        self.assertEqual(r["mode"], "paper")

    def test_learning_needs_no_confirm(self):
        """learning 切档无需确认词（最安全档）。"""
        eng = self._engine()
        eng.cfg.mode = "paper"
        r = eng.set_mode("learning")
        self.assertEqual(r["mode"], "learning")


if __name__ == "__main__":
    unittest.main()