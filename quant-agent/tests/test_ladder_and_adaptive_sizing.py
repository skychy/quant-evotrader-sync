# -*- coding: utf-8 -*-
"""第六阶段：50U 棘轮滚雪球阶梯 + 10x 杠杆 + 策略自适应校准。

覆盖：
  L1. 50U 初始本金 + 10x 杠杆 → 硬风控名义上限 500U（不含缓冲），
      自适应钳位目标 475U（预留 5% 手续费）
  L2. 奇数轮：空仓赚满 +50U → 自动划转 FUNDING 保本，cap 不变、轮次 +1
  L3. 有持仓时不触发（划走保证金会强平）
  L4. 划转失败不进位（rounds 不变）且 locked=True
  L5. 偶数轮：赚满 +50U → 不划转，cap 50→100，硬风控上限 500→1000
  L6. 状态持久化（重启后轮次/上限不丢）+ 模拟盘完全跳过
  A1. 窄止损 → 名义额超限自动向下钳位至 95% 缓冲上限成交（不拒单）
  A2. 宽止损 → 数量低于 min_qty 时按 min_qty 对齐放行（风险可控）
  A3. min_qty 对齐后风险超限 → 优雅跳过 ADAPTIVE_SKIP_RISK（不重试）
  A4. 正常单不改动（ADAPTIVE_OK）

运行：
    cd quant-agent && python -m unittest discover -s tests -p "test_ladder_and_adaptive_sizing.py" -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)

from tradeagent import adaptive as A
from tradeagent.config import LadderCfg
from tradeagent.ladder import LadderGuard


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #
class FakeBroker:
    """记录划转调用的最小 broker 替身。"""

    def __init__(self, *, ok: bool = True, min_qty: float = 0.0):
        self.ok = ok
        self.min_qty = min_qty
        self.transfers: list[tuple[float, dict]] = []
        self.env = "live"

    def transfer_to_spot(self, amount: float, **kw):
        self.transfers.append((float(amount), dict(kw)))
        if self.ok:
            return {"ok": True, "message": "划转成功"}
        return {"ok": False, "message": "余额不足"}

    def symbol_spec(self, symbol: str):
        return {"minOrderSize": self.min_qty} if self.min_qty else {}


def _cfg(**kw) -> LadderCfg:
    base = dict(enabled=True, base_cap_usdt=50.0, step_usdt=50.0,
                to_account="FUNDING", fee_buffer_pct=0.05)
    base.update(kw)
    return LadderCfg(**base)


# --------------------------------------------------------------------------- #
# L1–L6：棘轮阶梯状态机
# --------------------------------------------------------------------------- #
class TestLadderStateMachine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "ladder_state_live.json"
        self.alerts: list[str] = []
        self.lg = LadderGuard(_cfg(), state_path=self.state, leverage=10,
                              notifier=lambda t: self.alerts.append(t))

    # ---- L1: 50U + 10x → 500U 硬上限 / 475U 钳位目标 ----
    def test_initial_caps_50u_times_10x(self):
        self.assertAlmostEqual(self.lg.cap_usdt, 50.0)
        # 硬风控绝对上限：50 × 10 = 500（不含缓冲）
        self.assertAlmostEqual(self.lg.hard_notional_cap(), 500.0)
        # 自适应钳位目标：500 × 0.95 = 475
        self.assertAlmostEqual(self.lg.notional_cap(), 475.0)
        # 下一轮触发点：cap + step = 100
        self.assertAlmostEqual(self.lg.next_trigger_equity(), 100.0)

    def test_not_reached_does_nothing(self):
        b = FakeBroker()
        r = self.lg.step(equity=99.0, has_positions=False, broker=b)
        self.assertFalse(r["acted"])
        self.assertEqual(r["reason"], "not reached")
        self.assertEqual(b.transfers, [])
        self.assertEqual(self.lg.rounds, 0)

    # ---- L2: 奇数轮划转保本 ----
    def test_round1_transfers_to_funding(self):
        b = FakeBroker()
        r = self.lg.step(equity=100.0, has_positions=False, broker=b)
        self.assertTrue(r["acted"])
        self.assertEqual(r["action"], "transfer")
        self.assertEqual(r["round"], 1)
        # 划转 50U 到 FUNDING
        self.assertEqual(len(b.transfers), 1)
        amount, kw = b.transfers[0]
        self.assertAlmostEqual(amount, 50.0)
        self.assertEqual(kw.get("to_account"), "FUNDING")
        self.assertEqual(kw.get("from_account"), "UNIMARGIN")
        # 奇数轮 cap 不变
        self.assertAlmostEqual(self.lg.cap_usdt, 50.0)
        self.assertEqual(self.lg.rounds, 1)
        self.assertAlmostEqual(self.lg.status()["transferred_usdt"], 50.0)
        self.assertTrue(self.alerts)   # 已发通知

    # ---- L3: 有持仓不触发 ----
    def test_has_positions_blocks_action(self):
        b = FakeBroker()
        r = self.lg.step(equity=200.0, has_positions=True, broker=b)
        self.assertFalse(r["acted"])
        self.assertEqual(r["reason"], "has positions")
        self.assertEqual(b.transfers, [])
        self.assertEqual(self.lg.rounds, 0)

    # ---- L4: 划转失败不进位 ----
    def test_transfer_failure_does_not_advance(self):
        b = FakeBroker(ok=False)
        r = self.lg.step(equity=100.0, has_positions=False, broker=b)
        self.assertFalse(r["acted"])
        self.assertEqual(r["action"], "failed")
        # 轮次不变、cap 不变
        self.assertEqual(self.lg.rounds, 0)
        self.assertAlmostEqual(self.lg.cap_usdt, 50.0)
        # 锁死 sizing 不超过 cap
        self.assertTrue(self.lg.status()["locked"])
        self.assertLessEqual(self.lg.sizing_equity(1000.0), 50.0)

    # ---- L5: 偶数轮扩容 + 硬风控上限联动 ----
    def test_round2_expands_and_scales_guard(self):
        # 第 1 轮（划转，cap 仍 50）
        self.lg.step(equity=100.0, has_positions=False, broker=FakeBroker())
        self.assertAlmostEqual(self.lg.cap_usdt, 50.0)
        # 第 2 轮（扩容 → 100）
        b2 = FakeBroker()
        r = self.lg.step(equity=100.0, has_positions=False, broker=b2)
        self.assertTrue(r["acted"])
        self.assertEqual(r["action"], "expand")
        self.assertEqual(r["round"], 2)
        self.assertEqual(b2.transfers, [])          # 偶数轮不划转
        self.assertAlmostEqual(self.lg.cap_usdt, 100.0)
        # 硬风控上限联动：100 × 10 = 1000
        self.assertAlmostEqual(self.lg.hard_notional_cap(), 1000.0)
        self.assertAlmostEqual(r["notional_cap_usdt"], 950.0)   # 1000×0.95

    def test_round3_transfers_again_cap_unchanged(self):
        self.lg.step(equity=100.0, has_positions=False, broker=FakeBroker())  # r1
        self.lg.step(equity=100.0, has_positions=False, broker=FakeBroker())  # r2
        b3 = FakeBroker()
        r = self.lg.step(equity=150.0, has_positions=False, broker=b3)        # r3
        self.assertEqual(r["action"], "transfer")
        self.assertAlmostEqual(self.lg.cap_usdt, 100.0)   # 仍 100
        self.assertEqual(self.lg.rounds, 3)
        self.assertAlmostEqual(self.lg.status()["transferred_usdt"], 100.0)

    def test_full_ladder_sequence(self):
        """连续 4 轮：50 → 50 → 100 → 100，累计划转 100U。"""
        seq = [
            (100.0, "transfer", 50.0),
            (100.0, "expand", 100.0),
            (150.0, "transfer", 100.0),
            (150.0, "expand", 150.0),
        ]
        for eq, action, expect_cap in seq:
            r = self.lg.step(equity=eq, has_positions=False, broker=FakeBroker())
            self.assertEqual(r["action"], action, f"round {self.lg.rounds}")
            self.assertAlmostEqual(self.lg.cap_usdt, expect_cap)
        self.assertEqual(self.lg.rounds, 4)
        self.assertAlmostEqual(self.lg.status()["transferred_usdt"], 100.0)
        self.assertAlmostEqual(self.lg.hard_notional_cap(), 1500.0)

    # ---- L6: 持久化 + 模拟盘跳过 ----
    def test_state_persists_across_restart(self):
        self.lg.step(equity=100.0, has_positions=False, broker=FakeBroker())  # r1
        self.lg.step(equity=100.0, has_positions=False, broker=FakeBroker())  # r2
        self.assertTrue(self.state.exists())
        # 重建（模拟重启）
        lg2 = LadderGuard(_cfg(), state_path=self.state, leverage=10)
        self.assertEqual(lg2.rounds, 2)
        self.assertAlmostEqual(lg2.cap_usdt, 100.0)

    def test_disabled_ladder_never_acts(self):
        lg = LadderGuard(_cfg(enabled=False), state_path=self.state, leverage=10)
        b = FakeBroker()
        r = lg.step(equity=1000.0, has_positions=False, broker=b)
        self.assertFalse(r["acted"])
        self.assertEqual(b.transfers, [])
        # 未启用时 sizing 不封顶
        self.assertAlmostEqual(lg.sizing_equity(1000.0), 1000.0)

    def test_sizing_equity_capped_by_ladder(self):
        """阶梯启用时，仓位规划权益以作战上限为准，不拿整个账户放大。"""
        self.assertAlmostEqual(self.lg.sizing_equity(500.0), 50.0)
        self.assertAlmostEqual(self.lg.sizing_equity(30.0), 30.0)


# --------------------------------------------------------------------------- #
# A1–A4：自适应下单校准
# --------------------------------------------------------------------------- #
class TestAdaptiveSizing(unittest.TestCase):
    # cap=50, lev=10 → 硬上限 500，钳位目标 475
    CAP = 50.0
    LEV = 10
    FB = 0.05
    MAX_RISK = 0.02   # 单笔风险上限 = 50 × 2% = 1U

    def _run(self, *, qty, entry=100.0, stop=99.0, min_qty=0.0, cap=None,
             lev=None):
        return A.calibrate(
            qty=qty, entry=entry, stop=stop, plan=None,
            cap_usdt=cap if cap is not None else self.CAP,
            leverage=lev if lev is not None else self.LEV,
            min_qty=min_qty, fee_buffer_pct=self.FB,
            max_risk_pct=self.MAX_RISK, enabled=True,
        )

    # ---- A1: 窄止损 → 名义额爆表 → 向下钳位 ----
    def test_narrow_stop_clamps_notional(self):
        # 止损距离 1U（1%），风险 1U → qty = 1.0，名义 = 100U（未超限）
        r = self._run(qty=1.0, entry=100.0, stop=99.0)
        self.assertTrue(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_OK)

        # 窄止损 0.2%：风险 1U → qty = 5.0，名义 = 500U > 475U → 钳位
        r2 = self._run(qty=5.0, entry=100.0, stop=99.8)
        self.assertTrue(r2.ok)
        self.assertEqual(r2.code, A.ADAPTIVE_CLAMP_NOTIONAL)
        # 钳位后名义额 = 475U
        self.assertAlmostEqual(r2.notional, 475.0, places=4)
        self.assertAlmostEqual(r2.qty, 4.75, places=4)
        # 未被拒单（ok=True 表示可成交）

    def test_extreme_narrow_stop_still_tradeable(self):
        """极窄止损 0.1%：qty=10 → 名义 1000U，钳位到 475U 仍能成交。"""
        r = self._run(qty=10.0, entry=100.0, stop=99.9)
        self.assertTrue(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_CLAMP_NOTIONAL)
        self.assertAlmostEqual(r.notional, 475.0, places=4)

    # ---- A2: 宽止损 → 低于 min_qty → 对齐放行 ----
    def test_wide_stop_aligns_min_qty(self):
        # 止损 5%（5U），风险 1U → qty = 0.2；min_qty = 0.1 → 0.2 > 0.1 正常
        # 换更宽：止损 10%（10U），风险 1U → qty = 0.1；min_qty = 0.2 → 低于
        # 按 min_qty=0.2 开仓：风险 = 0.2 × 10 = 2U > 风险上限 1U → 应跳过
        r = self._run(qty=0.1, entry=100.0, stop=90.0, min_qty=0.2)
        self.assertFalse(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_SKIP_RISK)

        # 止损 2%（2U），qty=0.5，min_qty=0.6 → 低于
        # 按 0.6 开仓：风险 = 1.2U > 1U → 跳过
        r2 = self._run(qty=0.5, entry=100.0, stop=98.0, min_qty=0.6)
        self.assertFalse(r2.ok)

        # 止损 1.5%（1.5U），qty=0.667，min_qty=0.7 → 低于
        # 按 0.7 开仓：风险 = 1.05U，略超 1U → 跳过（边界严格）
        # 换 qty 使按 min_qty 风险刚好在限内：止损 1%（1U），min_qty=1.0
        r3 = self._run(qty=0.5, entry=100.0, stop=99.0, min_qty=1.0)
        self.assertTrue(r3.ok)
        self.assertEqual(r3.code, A.ADAPTIVE_ALIGN_MIN_QTY)
        self.assertAlmostEqual(r3.qty, 1.0)
        # 风险 = 1.0 × 1 = 1U ≤ 1U 上限
        self.assertAlmostEqual(r3.risk_amount, 1.0, places=4)

    # ---- A3: min_qty 超风险 → 优雅跳过 ----
    def test_min_qty_risk_exceeded_skips(self):
        # 止损 20%（20U），min_qty = 0.1 → 风险 = 2U > 1U 上限 → 跳过
        r = self._run(qty=0.01, entry=100.0, stop=80.0, min_qty=0.1)
        self.assertFalse(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_SKIP_RISK)
        self.assertIn("min_qty", r.note)

    # ---- A4: 正常单不改动 ----
    def test_normal_order_unchanged(self):
        r = self._run(qty=0.5, entry=100.0, stop=99.0, min_qty=0.1)
        self.assertTrue(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_OK)
        self.assertAlmostEqual(r.qty, 0.5)
        self.assertAlmostEqual(r.notional, 50.0)

    # ---- 边界：钳位后低于 min_qty → 跳过 ----
    def test_clamp_below_min_qty_skips(self):
        # 极窄止损 0.05%：qty=20 → 名义 2000U → 钳位到 475U → qty=4.75
        # min_qty = 10 → 钳位后 4.75 < 10 → 跳过
        r = self._run(qty=20.0, entry=100.0, stop=99.95, min_qty=10.0)
        self.assertFalse(r.ok)
        self.assertEqual(r.code, A.ADAPTIVE_SKIP_RISK)

    def test_disabled_returns_original(self):
        r = A.calibrate(qty=5.0, entry=100.0, stop=99.0, plan=None,
                        cap_usdt=50.0, leverage=10, min_qty=0.0,
                        enabled=False)
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.qty, 5.0)

    def test_fetch_min_qty_from_broker(self):
        b = FakeBroker(min_qty=0.001)
        self.assertAlmostEqual(A.fetch_min_qty(b, "BTC/USDT:USDT"), 0.001)
        self.assertAlmostEqual(A.fetch_min_qty(FakeBroker(), "BTC/USDT:USDT"), 0.0)

    def test_cap_expansion_allows_bigger_notional(self):
        """扩容到 100U 后，同样 950U 以内的单不再被钳位。"""
        # cap=100, lev=10 → 钳位目标 950U
        r = self._run(qty=8.0, entry=100.0, stop=99.8, cap=100.0)
        # 名义 800U < 950U → 无需钳位
        self.assertEqual(r.code, A.ADAPTIVE_OK)
        self.assertAlmostEqual(r.notional, 800.0)


# --------------------------------------------------------------------------- #
# 集成：engine 侧联动（不启动网络）
# --------------------------------------------------------------------------- #
class TestLadderGuardSync(unittest.TestCase):
    """验证「扩容 → 硬风控上限同步放大」这一关键联动。"""

    def test_expand_scales_hard_risk_cap(self):
        from tradeagent.hardrisk import HardRiskGuard

        tmp = Path(tempfile.mkdtemp())
        lg = LadderGuard(_cfg(), state_path=tmp / "l.json", leverage=10)
        guard = HardRiskGuard(max_notional_usdt=lg.hard_notional_cap(),
                              max_leverage=10, max_daily_drawdown=0.06)
        # 初始：50 × 10 = 500
        self.assertAlmostEqual(guard.max_notional_usdt, 500.0)
        # 第 1 轮划转（cap 不变）
        lg.step(equity=100.0, has_positions=False, broker=FakeBroker())
        self.assertAlmostEqual(guard.max_notional_usdt, 500.0)
        # 第 2 轮扩容 → 需外部同步（engine._sync_guard_to_ladder 的职责）
        lg.step(equity=100.0, has_positions=False, broker=FakeBroker())
        guard.max_notional_usdt = lg.hard_notional_cap()
        self.assertAlmostEqual(guard.max_notional_usdt, 1000.0)
        # 放大后 900U 的单不再被拒
        guard.check_order(notional=900.0)


class TestLadderDryRunGuard(unittest.TestCase):
    """dry_run 下阶梯只报告、不执行划转（真金白银操作必须受保护）。"""

    def _make_engine(self, *, dry_run: bool):
        """构造一个最小 Engine（绕过 __init__ 的网络/文件依赖）。"""
        import types
        from tradeagent.engine import Engine

        tmp = Path(tempfile.mkdtemp())
        eng = Engine.__new__(Engine)
        eng.state_path = tmp / "state.json"
        eng.heartbeat_path = tmp / "hb"
        eng._alerts = []
        eng._lock = __import__("threading").RLock()
        eng._state_lock = __import__("threading").RLock()
        eng.state = {}
        eng._alert_seq = 0
        eng.slots = []

        cfg = types.SimpleNamespace(
            runtime=types.SimpleNamespace(dry_run=dry_run, strategy_enabled=False),
            ladder=types.SimpleNamespace(enabled=True, base_cap_usdt=50.0,
                                         step_usdt=50.0, to_account="FUNDING",
                                         fee_buffer_pct=0.05),
            exchange=types.SimpleNamespace(default_leverage=10,
                                           default_leverage_sim=10,
                                           sandbox=False),
            risk=types.SimpleNamespace(max_notional_usdt=500.0,
                                       max_daily_drawdown_usdt=50.0,
                                       max_leverage=10,
                                       max_risk_per_trade=0.02),
            strategy=types.SimpleNamespace(adaptive_sizing=True),
        )
        eng.cfg = cfg
        eng.broker = FakeBroker()
        eng.broker.env = "live"
        eng.broker.risk_guard = None
        eng._alerts = []
        # 用真实 alert（需要 _alerts deque 与 _lock）
        from collections import deque
        eng._alerts = deque(maxlen=200)
        eng.ladder = eng._build_ladder("live")
        return eng

    def test_dry_run_does_not_transfer(self):
        eng = self._make_engine(dry_run=True)
        self.assertIsNotNone(eng.ladder)
        eng._check_ladder(100.0, [])
        # 未划转、未进位
        self.assertEqual(eng.broker.transfers, [])
        self.assertEqual(eng.ladder.rounds, 0)

    def test_live_mode_does_transfer(self):
        eng = self._make_engine(dry_run=False)
        eng._check_ladder(100.0, [])
        self.assertEqual(len(eng.broker.transfers), 1)
        self.assertAlmostEqual(eng.broker.transfers[0][0], 50.0)
        self.assertEqual(eng.ladder.rounds, 1)


if __name__ == "__main__":
    unittest.main()
