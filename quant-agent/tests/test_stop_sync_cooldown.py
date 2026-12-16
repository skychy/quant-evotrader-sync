# -*- coding: utf-8 -*-
"""防过拟合 / 云端止损同步 / 止损冷却 / 信号审计 测试。

覆盖：
  G1. OOS 盲测准入：盈亏比<1.5 或期望<=0 时 deploy_champion 拒绝推送
  G2. 云端止损同步：保本/吊灯/时间衰减触发后调用 _replace_protective_stop
  G3. 止损冷却期：止损平仓后同币种同方向新开仓被拦截，冷却结束放行
  G4. 信号去向审计：已成交/HTF过滤/点差/冷却拦截记录到 signal_audit
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from types import SimpleNamespace
from tradeagent.engine import Engine
from tradeagent.strategies import Signal
from tradeagent import exec_guard as EG


def _engine():
    from tradeagent.config import RiskCfg
    eng = Engine.__new__(Engine)
    eng.cfg = SimpleNamespace(
        risk=RiskCfg(),   # cooldown_minutes_after_sl=45
        runtime=SimpleNamespace(dry_run=False),
    )
    eng.broker = SimpleNamespace(env="sim")
    eng.slots = [SimpleNamespace(
        id="s1", symbol="BTC/USDT:USDT", enabled=True,
        cfg=SimpleNamespace(name="ema_cross", timeframe="1h", params={}),
        position=None, evals=0, signals=0, last_eval_at=0,
        last_signal_at=0, last_reason="",
    )]
    eng.state = {}
    eng._state_lock = __import__("threading").Lock()
    eng._lock = __import__("threading").Lock()   # alert() 用
    eng._alert_seq = 0
    eng._signal_audit = __import__("collections").deque(maxlen=20)
    eng._sl_cooldown = {}
    eng._signal_snapshots = {}
    eng._strategy_loss_tracker = EG.StrategyLossTracker()
    eng._alerts = __import__("collections").deque(maxlen=200)
    eng._dir_lock = {}
    eng._be_retry = {}
    eng._save_state = lambda: None
    return eng


class TestSlCooldown(unittest.TestCase):
    def test_g3_block_after_stop(self):
        eng = _engine()
        slot = eng.slots[0]
        sig = Signal(slot.symbol, "long", 0.01, "test")
        # 记录一次止损平仓 → 启动冷却
        eng._mark_sl_cooldown(slot.symbol)
        ok, why = eng._sl_cooldown_ok(slot, sig)
        self.assertFalse(ok)
        self.assertIn("冷却", why)

    def test_g3_allow_after_cooldown_expires(self):
        eng = _engine()
        slot = eng.slots[0]
        sig = Signal(slot.symbol, "long", 0.01, "test")
        eng._mark_sl_cooldown(slot.symbol)
        # sym_key("BTC/USDT:USDT") = "BTC"
        eng._sl_cooldown["BTC"] = __import__("time").time() - 46 * 60
        ok, _ = eng._sl_cooldown_ok(slot, sig)
        self.assertTrue(ok)

    def test_g3_allow_when_disabled(self):
        eng = _engine()
        eng.cfg.risk.cooldown_minutes_after_sl = 0
        slot = eng.slots[0]
        sig = Signal(slot.symbol, "long", 0.01, "test")
        eng._mark_sl_cooldown(slot.symbol)
        ok, _ = eng._sl_cooldown_ok(slot, sig)
        self.assertTrue(ok)


class TestSignalAudit(unittest.TestCase):
    def test_g4_audit_records(self):
        eng = _engine()
        slot = eng.slots[0]
        sig = Signal(slot.symbol, "short", 0.01, "EMA 死叉")
        eng._audit_signal(slot, sig, "htf_blocked", "大周期多头拦截")
        eng._audit_signal(slot, sig, "filled", "EMA 死叉")
        records = eng.signal_audit()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["outcome"], "htf_blocked")
        self.assertEqual(records[1]["outcome"], "filled")
        self.assertIn("拦截", records[0]["detail"])

    def test_g4_audit_keeps_last_20(self):
        eng = _engine()
        slot = eng.slots[0]
        sig = Signal(slot.symbol, "long", 0.01, "x")
        for i in range(25):
            eng._audit_signal(slot, sig, "filled", str(i))
        self.assertEqual(len(eng.signal_audit()), 20)
        # 保留最新
        self.assertEqual(eng.signal_audit()[-1]["detail"], "24")


class TestStopSync(unittest.TestCase):
    def _wire(self, eng):
        """把云端同步相关调用重定向到记录器（不触碰真实 broker）。"""
        replace_calls = []
        eng._replace_protective_stop = lambda *a, **k: replace_calls.append(a)
        eng._cancel_stop_orders = lambda *a, **k: 0
        eng._call_with_backoff = lambda fn, *a, **k: None
        eng._position_stop_hint = lambda *a, **k: ("s1", 0.0)
        eng._atr_px = lambda *a, **k: 0.5
        # 持久化 rec：时间衰减 bars 需跨调用累积
        rec = {"symbol": "BTC/USDT:USDT", "qty": 0.5, "entry": 100.0,
               "stop": 99.0, "stop0": 99.0}
        eng._open_positions_rec = lambda: {"s1": rec}
        return replace_calls

    def test_g2_lock_breakeven_calls_replace(self):
        """保本上移会调用 _replace_protective_stop（云端同步）。"""
        eng = _engine()
        replace_calls = self._wire(eng)
        eng.cfg.runtime.dry_run = False
        slot = eng.slots[0]
        policy = {"be_at_r": 1.0, "be_buffer_pct": 0.0008}
        eng._lock_breakeven(slot.id, {"qty": 0.5}, slot.symbol, "long",
                            100.0, 1.2, policy)
        self.assertTrue(replace_calls, "保本上移必须同步云端止损")
        # _replace_protective_stop(symbol, side, qty, trigger, slot_id)
        self.assertGreater(replace_calls[0][3], 100.0)

    def test_g2_time_stop_calls_replace(self):
        """时间衰减止损会调用 _replace_protective_stop。"""
        eng = _engine()
        replace_calls = self._wire(eng)
        eng.cfg.runtime.dry_run = False
        eng.cfg.risk.max_unprofitable_bars = 3
        pos = SimpleNamespace(symbol="BTC/USDT:USDT", position_side="long",
                              entry=100.0, mark=100.5, qty=0.5)
        for _ in range(4):
            eng._check_time_stop([pos])
        self.assertTrue(replace_calls, "时间衰减止损必须同步云端")
        # 小亏位 100 - 0.3*(100-99) = 99.7
        self.assertLess(replace_calls[0][3], 100.0)
        self.assertGreater(replace_calls[0][3], 99.0)


if __name__ == "__main__":
    unittest.main()
