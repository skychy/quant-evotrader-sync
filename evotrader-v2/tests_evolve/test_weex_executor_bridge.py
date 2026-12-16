# -*- coding: utf-8 -*-
"""EvoTrader v2 ↔ WeexBroker 执行适配器测试。

覆盖：
  1. Paper / Weex 双后端切换（含 order_enabled=False 时静默降级纸面）；
  2. 真盘双锁拦截：sandbox=False 且 live_confirm 不匹配 → LiveSafetyError；
     匹配 "LIVE_WEEX_CONFIRMED" → 放行；
  3. 开仓 / 止损挂单的精度舍入（round_qty / round_price 必须被调用，
     取整后为 0 的必须在本地拒绝、不发请求）；
  4. K 线收盘对账：交易所已无本地仓 → 判定外部止损，返回 externally_closed；
     对账拉取失败时不得误判（不返回 externally_closed）。

运行：
    PYTHONPATH=. python -m unittest discover -s tests_evolve -t .
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web import executor as EX


# --------------------------------------------------------------------------- #
# Mock WeexBroker：记录调用、模拟精度、可控持仓
# --------------------------------------------------------------------------- #
class MockBroker:
    """最小可控的 WeexBroker 替身（字段/方法签名与控制台一致）。"""

    def __init__(self, *, qty_precision: int = 3, price_precision: int = 1,
                 positions: list | None = None, fail_positions: bool = False):
        self.qty_precision = qty_precision
        self.price_precision = price_precision
        self.env = "sim"
        self._positions = list(positions or [])
        self.fail_positions = fail_positions
        self.calls: list[tuple] = []

    # --- 精度（与 WeexBroker 语义一致：开仓向下、平仓向上）---
    def round_qty(self, symbol, qty, up: bool = False):
        step = 10 ** -self.qty_precision
        q = abs(float(qty or 0))
        n = int(q / step + (1 - 1e-9 if up else 1e-9))
        if up and n * step < q - 1e-12:
            n += 1
        return round(n * step, self.qty_precision)

    def round_price(self, symbol, price):
        return round(float(price), self.price_precision)

    # --- 交易 ---
    def place_market(self, symbol, side, qty, client_id, reduce_only=False):
        self.calls.append(("place_market", symbol, side, qty, client_id, reduce_only))
        return {"orderId": f"mk-{len(self.calls)}"}

    def place_stop(self, symbol, position_side, qty, trigger, client_id):
        self.calls.append(("place_stop", symbol, position_side, qty, trigger, client_id))
        return {"algoId": f"al-{len(self.calls)}"}

    # --- 只读 ---
    def positions(self):
        if self.fail_positions:
            raise RuntimeError("网络错误：拉取持仓失败")
        return self._positions

    def open_orders(self, symbol):
        return []


def _pos(symbol="BTC/USDT:USDT", side="long", qty=0.5, entry=100.0, mark=101.0):
    """构造与控制台 Position 结构一致的持仓对象（用 SimpleNamespace 避免依赖）。"""
    from types import SimpleNamespace
    return SimpleNamespace(symbol=symbol, position_side=side, qty=qty,
                           entry=entry, mark=mark)


# --------------------------------------------------------------------------- #
# 1. 双后端切换
# --------------------------------------------------------------------------- #
class TestBackendSwitch(unittest.TestCase):
    def test_paper_backend_never_touches_exchange(self):
        ex = EX.build_executor(backend="paper", symbol="BTC/USDT:USDT")
        self.assertIsInstance(ex, EX.PaperExecutor)
        self.assertFalse(ex.touches_exchange)
        # 纸面下单永远成功、不发网络请求
        r = ex.place_entry(side="buy", qty=0.1, kind="stop", entry=100.0,
                           stop=99.0, tp1=102.0, tp2=104.0, client_id="c1")
        self.assertTrue(r.ok)

    def test_weex_backend_when_order_enabled(self):
        b = MockBroker()
        ex = EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                               order_enabled=True, sandbox=True, broker=b)
        self.assertIsInstance(ex, EX.WeexBrokerExecutor)
        self.assertTrue(ex.touches_exchange)

    def test_weex_degrades_to_paper_when_order_disabled(self):
        """order_enabled=False 时静默降级纸面，避免误下单。"""
        b = MockBroker()
        ex = EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                               order_enabled=False, sandbox=True, broker=b)
        self.assertIsInstance(ex, EX.PaperExecutor)
        self.assertFalse(ex.touches_exchange)

    def test_unknown_backend_raises(self):
        with self.assertRaises(EX.ExecutorError):
            EX.build_executor(backend="nope")


# --------------------------------------------------------------------------- #
# 2. 真盘双锁拦截
# --------------------------------------------------------------------------- #
class TestLiveDoubleLock(unittest.TestCase):
    def test_live_without_confirm_is_blocked(self):
        """sandbox=False 且未声明确认串 → 拒绝初始化（核心红线）。"""
        with self.assertRaises(EX.LiveSafetyError):
            EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                              order_enabled=True, sandbox=False,
                              live_confirm="", broker=MockBroker())

    def test_live_with_wrong_confirm_is_blocked(self):
        with self.assertRaises(EX.LiveSafetyError):
            EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                              order_enabled=True, sandbox=False,
                              live_confirm="yes please", broker=MockBroker())

    def test_live_with_correct_confirm_allowed(self):
        ex = EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                               order_enabled=True, sandbox=False,
                               live_confirm=EX.LIVE_CONFIRM_TOKEN,
                               broker=MockBroker())
        self.assertIsInstance(ex, EX.WeexBrokerExecutor)
        self.assertFalse(ex.sandbox)

    def test_sandbox_mode_needs_no_confirm(self):
        ex = EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                               order_enabled=True, sandbox=True,
                               live_confirm="", broker=MockBroker())
        self.assertIsInstance(ex, EX.WeexBrokerExecutor)
        self.assertTrue(ex.sandbox)


# --------------------------------------------------------------------------- #
# 3. 精度舍入
# --------------------------------------------------------------------------- #
class TestPrecisionRounding(unittest.TestCase):
    def test_entry_qty_rounded_down_and_price_rounded(self):
        b = MockBroker(qty_precision=3, price_precision=1)
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        # 0.12345 向下取整到 3 位 → 0.123
        r = ex.place_entry(side="buy", qty=0.12345, kind="stop", entry=100.0,
                           stop=98.9876, tp1=103.4444, tp2=105.9999, client_id="c1")
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.qty, 0.123)
        call = [c for c in b.calls if c[0] == "place_market"][0]
        self.assertAlmostEqual(call[3], 0.123)   # 发单数量已对齐

    def test_zero_qty_rejected_locally_without_request(self):
        """取整后为 0 → 本地拒绝，不发任何请求（避免 -1054 白重试）。"""
        b = MockBroker(qty_precision=3)
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        r = ex.place_entry(side="buy", qty=0.00001, kind="stop", entry=100.0,
                           stop=99.0, tp1=101.0, tp2=102.0, client_id="c0")
        self.assertFalse(r.ok)
        self.assertEqual(r.qty, 0.0)
        self.assertEqual([c for c in b.calls if c[0] == "place_market"], [])

    def test_stop_qty_rounded_up_and_trigger_rounded(self):
        b = MockBroker(qty_precision=3, price_precision=1)
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        # 止损数量向上取整（平干净），触发价按价格精度
        r = ex.place_stop(position_side="long", qty=0.12301, trigger=98.9876,
                          client_id="s1")
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.qty, 0.124)
        self.assertAlmostEqual(r.price, 99.0)
        call = [c for c in b.calls if c[0] == "place_stop"][0]
        self.assertAlmostEqual(call[3], 0.124)
        self.assertAlmostEqual(call[4], 99.0)

    def test_close_qty_rounded_up(self):
        b = MockBroker(qty_precision=3)
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        r = ex.close_position(position_side="long", qty=0.12301, client_id="x1")
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.qty, 0.124)


# --------------------------------------------------------------------------- #
# 4. K 线收盘对账
# --------------------------------------------------------------------------- #
class TestReconciliation(unittest.TestCase):
    def test_external_stop_detected(self):
        """本地有仓、交易所无仓 → 判定外部止损/平仓。"""
        b = MockBroker(positions=[])      # 交易所已无仓
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        local = [EX.PositionSnapshot(symbol="BTC/USDT:USDT", side="long",
                                     qty=1.0, entry=100.0)]
        res = ex.reconcile(local)
        self.assertTrue(res.changed)
        self.assertEqual(len(res.externally_closed), 1)
        self.assertEqual(res.externally_closed[0].side, "long")

    def test_position_still_open_not_flagged(self):
        """交易所仍有仓 → 不判定外部平仓。"""
        b = MockBroker(positions=[_pos(side="long")])
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        local = [EX.PositionSnapshot(symbol="BTC/USDT:USDT", side="long",
                                     qty=1.0, entry=100.0)]
        res = ex.reconcile(local)
        self.assertFalse(res.changed)
        self.assertEqual(res.externally_closed, [])

    def test_fetch_failure_does_not_clear_local(self):
        """对账拉取失败 → 不误判平仓（安全优先）。"""
        b = MockBroker(fail_positions=True)
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        local = [EX.PositionSnapshot(symbol="BTC/USDT:USDT", side="long",
                                     qty=1.0, entry=100.0)]
        res = ex.reconcile(local)
        self.assertFalse(res.changed)
        self.assertTrue(res.notes)   # 记录了失败原因

    def test_opposite_side_counts_as_closed(self):
        """交易所只剩空仓、本地是多仓 → 本地多仓视为已平（防重复反向开仓）。"""
        b = MockBroker(positions=[_pos(side="short")])
        ex = EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True)
        local = [EX.PositionSnapshot(symbol="BTC/USDT:USDT", side="long",
                                     qty=1.0, entry=100.0)]
        res = ex.reconcile(local)
        self.assertTrue(res.changed)
        self.assertEqual(res.externally_closed[0].side, "long")
        self.assertEqual(len(res.adopted), 1)   # 交易所空仓被采纳提示


class TestRunnerCallbacks(unittest.TestCase):
    """sim.engine 的执行后端回调钩子：纸面模式零开销，实盘模式被调用。"""

    def test_hooks_default_none(self):
        from sim.engine import EpisodeRunner

        class _D:
            last_trace = None

            def plan(self, df):
                raise AssertionError("not used")

            def decide(self, ctx, st):
                raise AssertionError("not used")

        r = EpisodeRunner(_D(), "ep-x")
        self.assertIsNone(r.on_order)
        self.assertIsNone(r.on_exit)


class TestLiveEngineDoubleLockOrdering(unittest.TestCase):
    """安全顺序回归：双锁必须先于 broker 构建校验。

    否则「sandbox=false + live_confirm 未声明 + 缺 API Key」时，
    broker 构建返回 None → 静默降级纸面 → 红线被绕过，
    用户以为在跑实盘、实际什么都没做。
    """

    def _engine_with_cfg(self, cfg_text: str):
        """用最小配置构建 LiveEngine（绕过 __init__，只测 _build_executor）。"""
        import tempfile
        from pathlib import Path
        from web.live import LiveEngine

        tmp = Path(tempfile.mkdtemp())
        cfg = tmp / "config.yaml"
        cfg.write_text(cfg_text, encoding="utf-8")
        old = os.environ.get("EVOLVE_CONSOLE_CONFIG")
        os.environ["EVOLVE_CONSOLE_CONFIG"] = str(cfg)
        try:
            eng = LiveEngine.__new__(LiveEngine)   # 不跑 __init__（避免网络）
            eng.symbol = "BTC/USDT:USDT"
            eng._exec_notional_usdt = 20.0
            return eng._build_executor()
        finally:
            if old is None:
                os.environ.pop("EVOLVE_CONSOLE_CONFIG", None)
            else:
                os.environ["EVOLVE_CONSOLE_CONFIG"] = old

    def test_live_without_confirm_blocked_even_without_key(self):
        """缺 API Key 也不能绕过双锁（安全顺序回归）。"""
        cfg = ("exchange: {id: weex, symbol: BTC/USDT:USDT, sandbox: false}\n"
               "live: {order_enabled: true, sandbox: false, live_confirm: ''}\n")
        with self.assertRaises(EX.LiveSafetyError):
            self._engine_with_cfg(cfg)

    def test_sandbox_mode_falls_back_to_paper_without_key(self):
        """sandbox=true 且缺 Key → 安全降级纸面（不抛异常）。"""
        cfg = ("exchange: {id: weex, symbol: BTC/USDT:USDT, sandbox: true}\n"
               "live: {order_enabled: true, sandbox: true, live_confirm: ''}\n")
        ex = self._engine_with_cfg(cfg)
        self.assertIsInstance(ex, EX.PaperExecutor)


class TestRiskBasedSizing(unittest.TestCase):
    """按单笔固定风险额计算仓位（risk_per_trade_usdt）+ 名义额上限封顶。"""

    def _ex(self, risk=0.0, cap=0.0):
        b = MockBroker(qty_precision=4, price_precision=2)
        return EX.WeexBrokerExecutor(b, symbol="BTC/USDT:USDT", sandbox=True,
                                     risk_per_trade_usdt=risk,
                                     max_notional_usdt=cap), b

    def test_risk_sizing_formula(self):
        """qty = risk / abs(entry - stop)。"""
        ex, _ = self._ex(risk=10.0)
        # 风险 10U，止损距离 2 → qty = 5
        self.assertAlmostEqual(ex._size_by_risk(0.1, 100.0, 98.0), 5.0)
        # 止损距离 10 → qty = 1
        self.assertAlmostEqual(ex._size_by_risk(0.1, 100.0, 90.0), 1.0)

    def test_risk_sizing_capped_by_max_notional(self):
        """名义额封顶：qty 受 max_notional_usdt 限制。"""
        ex, _ = self._ex(risk=10.0, cap=500.0)
        # entry=200, stop=196 → 距离4 → qty=2.5 → 名义=500（恰好上限）
        self.assertAlmostEqual(ex._size_by_risk(0.1, 200.0, 196.0), 2.5)
        # entry=200, stop=198 → 距离2 → qty=5 → 名义=1000 > 500 → 封顶到 2.5
        self.assertAlmostEqual(ex._size_by_risk(0.1, 200.0, 198.0), 2.5)

    def test_risk_zero_keeps_fixed_notional(self):
        """risk=0 → 沿用原 qty（固定名义额模式，向后兼容）。"""
        ex, _ = self._ex(risk=0.0)
        self.assertAlmostEqual(ex._size_by_risk(0.3, 100.0, 98.0), 0.3)

    def test_invalid_stop_falls_back(self):
        """止损无效（stop=0 / 距离 0）→ 安全回退原 qty。"""
        ex, _ = self._ex(risk=10.0)
        self.assertAlmostEqual(ex._size_by_risk(0.3, 100.0, 0.0), 0.3)
        self.assertAlmostEqual(ex._size_by_risk(0.3, 100.0, 100.0), 0.3)

    def test_place_entry_applies_risk_sizing(self):
        """place_entry 实际发单数量走等风险计算 + 精度向下取整。"""
        ex, b = self._ex(risk=10.0)
        # 风险10/距离2 = 5 → round_qty(4位) = 5.0
        r = ex.place_entry(side="buy", qty=0.01, kind="stop", entry=100.0,
                           stop=98.0, tp1=104.0, tp2=108.0, client_id="c1")
        self.assertTrue(r.ok)
        self.assertAlmostEqual(r.qty, 5.0)
        call = [c for c in b.calls if c[0] == "place_market"][0]
        self.assertAlmostEqual(call[3], 5.0)

    def test_factory_passes_risk_params(self):
        """工厂把 risk_per_trade_usdt / max_notional_usdt 传到执行器。"""
        b = MockBroker()
        ex = EX.build_executor(backend="weex", symbol="BTC/USDT:USDT",
                               order_enabled=True, sandbox=True, broker=b,
                               risk_per_trade_usdt=15.0, max_notional_usdt=300.0)
        self.assertEqual(ex.risk_per_trade_usdt, 15.0)
        self.assertEqual(ex.max_notional_usdt, 300.0)


if __name__ == "__main__":
    unittest.main()
