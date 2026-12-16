# -*- coding: utf-8 -*-
"""进化策略卡片 / 中文解释 / 三段式晋升 / 执行保护 测试。

覆盖：
  E1. build_chinese_explain：自动生成中文说明书（适用行情/原理/参数对比/风控）
  E2. upsert_strategy + register_into：进化策略进 REGISTRY 与 BUILDERS，可挂载
  E3. 三段式晋升隔离：push 只写 sim；promote 才复制到 live
  E4. StrategyLossTracker：连亏 4 笔 / 累计亏损 15U 触发熔断
  E5. opposite_side_conflict：同币种反向单拦截
  E6. spread_blocks：点差 > 0.15% 拦截市价开仓
  E7. check_exec_guards：注入 bid/ask 验证点差拦截与放行
  E8. list_strategies 返回进化策略卡片（含 explain/signal/stats 字段）
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradeagent import evo_registry as ER
from tradeagent import exec_guard as EG


def _item(name="evo_ema_cross_abc", **over):
    base = {
        "name": name, "title": "EvoTrader·EMA交叉 v3", "entry_type": "ema_cross",
        "params": {"fast": 15, "slow": 80},
        "exit": {"sl_pct": 0.015, "tp_pct": 0.05, "trail_pct": 0.0,
                 "max_hold_bars": 120},
        "sizing": {"risk_pct": 0.012},
        "metrics": {"win_rate": 0.55, "sharpe": 1.2, "avg_return": 0.03,
                    "max_drawdown": 0.08, "trades": 45, "fitness": 0.87},
        "generation": 3,
    }
    base.update(over)
    return base


class _TmpEnv(unittest.TestCase):
    """每个用例独立数据目录，避免互相污染。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("EVOLVE_DATA_DIR")
        os.environ["EVOLVE_DATA_DIR"] = self._tmp.name
        ER.EVO_META.clear()
        ER.EVO_EXPLAIN.clear()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("EVOLVE_DATA_DIR", None)
        else:
            os.environ["EVOLVE_DATA_DIR"] = self._old
        self._tmp.cleanup()


class TestChineseExplain(_TmpEnv):
    def test_e1_generates_all_sections(self):
        ex = ER.build_chinese_explain(_item())
        self.assertEqual(ex["market"], "趋势")
        self.assertIn("双均线交叉", ex["principle"])
        self.assertIn("止损", ex["risk_rule"])
        self.assertIn("1.5%", ex["risk_rule"])
        keys = {r["key"] for r in ex["params_vs_default"]}
        self.assertIn("fast", keys)
        self.assertIn("slow", keys)
        fast_row = next(r for r in ex["params_vs_default"] if r["key"] == "fast")
        self.assertEqual(fast_row["value"], 15)
        self.assertEqual(fast_row["default"], 20)

    def test_e1_market_label_per_base(self):
        self.assertEqual(ER.build_chinese_explain(
            _item(entry_type="rsi_reversion"))["market"], "震荡")
        self.assertEqual(ER.build_chinese_explain(
            _item(entry_type="donchian_break"))["market"], "突破")

    def test_e1_summary_contains_metrics(self):
        ex = ER.build_chinese_explain(_item())
        self.assertIn("进化交易员", ex["summary"])
        self.assertIn("趋势", ex["summary"])


class TestRegister(_TmpEnv):
    def test_e2_registers_and_buildable(self):
        from tradeagent import strategies as S
        ER.upsert_strategy(_item(), env="sim")
        n = ER.register_into(S.REGISTRY, S.BUILDERS, env="sim")
        self.assertGreaterEqual(n, 1)
        name = "evo_ema_cross_abc"
        self.assertIn(name, S.REGISTRY)
        self.assertIn(name, S.BUILDERS)
        spec = S.REGISTRY[name]
        self.assertEqual(spec.category, "evotrader")
        # 进化参数（止损/止盈/风险）已进 defaults
        for k in ("stop_pct", "tp_pct", "trail_pct", "max_hold_bars", "risk_pct"):
            self.assertIn(k, spec.defaults)
        # to_dict 带 explain 与 source
        d = spec.to_dict()
        self.assertEqual(d.get("source"), "evotrader")
        self.assertIn("explain", d)
        # 可从 StrategyCfg 构建实例（可执行）
        from tradeagent.config import StrategyCfg
        inst = S.build_strategy(StrategyCfg(name=name, params=dict(spec.defaults)))
        self.assertIsNotNone(inst)

    def test_e2_upsert_autogenerates_explain(self):
        out = ER.upsert_strategy(_item(), env="sim")
        self.assertIn("explain", out)
        self.assertIn("market", out["explain"])


class TestPromotion(_TmpEnv):
    def test_e3_push_only_writes_sim(self):
        ER.upsert_strategy(_item(), env="sim")
        self.assertEqual(len(ER.load_evo_strategies("sim")), 1)
        self.assertEqual(len(ER.load_evo_strategies("live")), 0,
                         "推送不得写入实盘库")

    def test_e3_promote_copies_to_live(self):
        ER.upsert_strategy(_item(), env="sim")
        res = ER.promote_to_live("evo_ema_cross_abc")
        self.assertIsNotNone(res)
        self.assertEqual(res["env"], "live")
        live = ER.load_evo_strategies("live")
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["name"], "evo_ema_cross_abc")
        # sim 保留
        self.assertEqual(len(ER.load_evo_strategies("sim")), 1)

    def test_e3_promote_missing_returns_none(self):
        self.assertIsNone(ER.promote_to_live("not_exist"))


class TestLossBreaker(unittest.TestCase):
    def test_e4_streak_triggers(self):
        t = EG.StrategyLossTracker()
        for _ in range(3):
            t.on_close("s1", -2.0)
        self.assertFalse(t.should_trip("s1", streak_limit=4, usdt_limit=0)[0])
        t.on_close("s1", -2.0)
        trip, why = t.should_trip("s1", streak_limit=4, usdt_limit=0)
        self.assertTrue(trip)
        self.assertIn("连续止损", why)

    def test_e4_usdt_triggers(self):
        t = EG.StrategyLossTracker()
        t.on_close("s1", -8.0)
        t.on_close("s1", -8.0)
        trip, why = t.should_trip("s1", streak_limit=99, usdt_limit=15.0)
        self.assertTrue(trip)
        self.assertIn("累计净亏损", why)

    def test_e4_win_resets_streak(self):
        t = EG.StrategyLossTracker()
        t.on_close("s1", -2.0)
        t.on_close("s1", -2.0)
        t.on_close("s1", +5.0)
        self.assertEqual(t.streak["s1"], 0)
        self.assertFalse(t.should_trip("s1", streak_limit=2, usdt_limit=0)[0])


class TestExecGuards(unittest.TestCase):
    def test_e5_opposite_side(self):
        self.assertTrue(EG.opposite_side_conflict("long", "short"))
        self.assertTrue(EG.opposite_side_conflict("short", "long"))
        self.assertFalse(EG.opposite_side_conflict("long", "long"))
        self.assertFalse(EG.opposite_side_conflict("", "long"))

    def test_e6_spread_blocks(self):
        blocked, sp = EG.spread_blocks(100.0, 100.2, 0.0015)
        self.assertTrue(blocked)
        self.assertGreater(sp, 0.0015)
        ok, sp2 = EG.spread_blocks(100.0, 100.1, 0.0015)
        self.assertFalse(ok)
        self.assertLess(sp2, 0.0015)

    def test_e6_bad_data_not_blocked(self):
        self.assertEqual(EG.spread_pct(0, 0), 0.0)
        self.assertEqual(EG.spread_pct(100, 99), 0.0)
        self.assertFalse(EG.spread_blocks(0, 0, 0.0015)[0])


class TestCheckExecGuards(_TmpEnv):
    """引擎级 check_exec_guards：注入 bid/ask 验证真实拦截逻辑。

    用 Engine.__new__ 构造轻量实例，只装配该函数真正读取的属性，
    避免拉起完整的 Config/Broker 初始化链。
    """

    def _engine(self):
        from tradeagent.engine import Engine
        from tradeagent.strategies import StrategyCfg
        eng = Engine.__new__(Engine)
        eng.cfg = SimpleNamespace(risk=SimpleNamespace(
            spread_guard_pct=0.0015, block_opposite_side=True))
        eng.broker = SimpleNamespace()          # 无 fetch_ticker → 走注入值
        eng.slots = [SimpleNamespace(
            id="s1", symbol="BTC/USDT:USDT",
            cfg=StrategyCfg(name="ema_cross", timeframe="1h"),
            position=None,
        )]
        return eng

    def test_e7_spread_blocks_entry(self):
        eng = self._engine()
        slot = eng.slots[0]
        from tradeagent.strategies import Signal
        sig = [Signal(slot.symbol, "long", 0.01, "test")]
        ok, why = eng.check_exec_guards(slot, sig, bid=100.0, ask=100.5)
        self.assertFalse(ok)
        self.assertIn("点差", why)

    def test_e7_spread_allows_normal(self):
        eng = self._engine()
        slot = eng.slots[0]
        from tradeagent.strategies import Signal
        sig = [Signal(slot.symbol, "long", 0.01, "test")]
        ok, why = eng.check_exec_guards(slot, sig, bid=100.0, ask=100.05)
        self.assertTrue(ok, why)

    def test_e7_opposite_side_blocks(self):
        eng = self._engine()
        slot = eng.slots[0]
        slot.position = SimpleNamespace(side="short")
        from tradeagent.strategies import Signal
        sig = [Signal(slot.symbol, "long", 0.01, "test")]
        ok, why = eng.check_exec_guards(slot, sig, bid=100.0, ask=100.05)
        self.assertFalse(ok)
        self.assertIn("反向冲突", why)


class TestListStrategiesCard(_TmpEnv):
    def test_e8_evo_card_fields(self):
        from tradeagent.engine import Engine
        from tradeagent.strategies import StrategyCfg
        eng = Engine.__new__(Engine)
        eng.slots = [SimpleNamespace(
            id="s1", symbol="BTC/USDT:USDT", enabled=True,
            cfg=StrategyCfg(name="ema_cross", timeframe="1h"),
            position=None, evals=0, signals=0, last_eval_at=0,
            last_signal_at=0, last_reason="",
        )]
        eng.state = {}
        eng.broker = SimpleNamespace(env="sim")   # _env_closed 需要
        eng._signal_snapshots = {}
        eng._strategy_loss_tracker = EG.StrategyLossTracker()
        ER.upsert_strategy(_item(), env="sim")
        from tradeagent import strategies as S
        ER.register_into(S.REGISTRY, S.BUILDERS, env="sim")
        data = eng.list_strategies()
        names = {i["name"] for i in data["items"]}
        self.assertIn("evo_ema_cross_abc", names)
        card = next(i for i in data["items"] if i["name"] == "evo_ema_cross_abc")
        for key in ("signal", "stats", "explain", "source", "score", "active"):
            self.assertIn(key, card)
        self.assertEqual(card["source"], "evotrader")
        self.assertIn("market", card["explain"])
        self.assertIn("trades", card["stats"])

    def test_e8_signal_snapshot_badge(self):
        from tradeagent.engine import Engine
        from tradeagent.strategies import StrategyCfg, Signal
        eng = Engine.__new__(Engine)
        eng._signal_snapshots = {}
        slot = SimpleNamespace(
            id="s1", symbol="BTC/USDT:USDT",
            cfg=StrategyCfg(name="ema_cross", timeframe="1h"))
        eng._cache_signal_snapshot(slot, [Signal(slot.symbol, "short", 0.01, "EMA 死叉")])
        snap = eng.strategy_signal_snapshot(slot.cfg)
        self.assertEqual(snap["side"], "short")
        self.assertEqual(snap["badge"], "做空")
        self.assertIn("死叉", snap["reason"])

    def test_e8_flat_snapshot(self):
        from tradeagent.engine import Engine
        from tradeagent.strategies import StrategyCfg
        eng = Engine.__new__(Engine)
        eng._signal_snapshots = {}
        slot = SimpleNamespace(
            id="s1", symbol="BTC/USDT:USDT",
            cfg=StrategyCfg(name="ema_cross", timeframe="1h"))
        eng._cache_signal_snapshot(slot, [])
        snap = eng.strategy_signal_snapshot(slot.cfg)
        self.assertEqual(snap["side"], "flat")
        self.assertEqual(snap["badge"], "观望")


if __name__ == "__main__":
    unittest.main()
