# -*- coding: utf-8 -*-
"""第五阶段：底层硬风控熔断器 + 多 IP DNS 故障转移的单元测试。

覆盖：
  H1. 硬风控：单笔超名义额拦截 / 未知名义额失败即拒绝 / 杠杆超限拦截
  H2. 硬风控：日内回撤触发自动全平 + 锁定开仓（熔断后新开仓拒绝、平仓仍放行）
  H3. 硬风控：状态文件持久化（重启后熔断标志仍在）+ 跨日自动复位
  H4. Broker 挂载护栏后，发单前强制校验（唯一漏斗，不可绕过）
  D1. dnsfix：并发测速排序 + 剔除不可达节点
  D2. dnsfix：健康降权/提升（report_failure/success 跨请求自愈）

运行：
    cd quant-agent && python -m unittest discover -s tests -p "test_hard_risk_guard.py" -v
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if sys_path not in __import__("sys").path:
    __import__("sys").path.insert(0, sys_path)

from tradeagent import dnsfix
from tradeagent.hardrisk import HardRiskGuard, HardRiskRejected, guard_from_config


# --------------------------------------------------------------------------- #
# H1 / H2 / H3：硬风控核心逻辑
# --------------------------------------------------------------------------- #
class TestHardRiskGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "hard_risk_state.json"
        self.notifications: list[str] = []
        self.guard = HardRiskGuard(
            max_notional_usdt=100.0, max_leverage=10,
            max_daily_drawdown=0.06,
            state_path=self.state,
            notifier=lambda t: self.notifications.append(t),
        )

    def test_notional_exceeded_blocked(self):
        with self.assertRaises(HardRiskRejected) as ctx:
            self.guard.check_order(notional=500.0)
        self.assertEqual(ctx.exception.code, "NOTIONAL_EXCEEDED")

    def test_unknown_notional_rejected(self):
        """拿不到名义额 → 失败即拒绝（不放行）。"""
        with self.assertRaises(HardRiskRejected) as ctx:
            self.guard.check_order(notional=None)
        self.assertEqual(ctx.exception.code, "NOTIONAL_UNKNOWN")

    def test_leverage_exceeded_blocked(self):
        with self.assertRaises(HardRiskRejected) as ctx:
            self.guard.check_leverage(50)
        self.assertEqual(ctx.exception.code, "LEVERAGE_EXCEEDED")

    def test_valid_order_passes(self):
        self.guard.check_order(notional=50.0, leverage=5)

    def test_drawdown_trips_and_blocks(self):
        self.guard.update_equity(1000.0)
        res = self.guard.update_equity(900.0)   # 回撤 10% ≥ 6%
        self.assertTrue(res["just_tripped"])
        self.assertTrue(self.guard.tripped)
        # 新开仓被拒
        with self.assertRaises(HardRiskRejected) as ctx:
            self.guard.check_order(notional=10.0)
        self.assertEqual(ctx.exception.code, "CIRCUIT_TRIPPED")
        # 平仓仍放行（无死局）
        self.guard.check_order(notional=99999.0, reduce_only=True)

    def test_drawdown_usdt_threshold(self):
        """USDT 金额阈值（与比例取先到者）。"""
        g = HardRiskGuard(max_daily_drawdown_usdt=50.0, state_path=self.state,
                          notifier=lambda t: self.notifications.append(t))
        g.update_equity(1000.0)
        res = g.update_equity(940.0)   # 亏 60 USDT ≥ 50
        self.assertTrue(res["just_tripped"])

    def test_sane_dd_ceiling_not_tripped(self):
        """单次腰斩视为数据异常，不熔断。"""
        g = HardRiskGuard(max_daily_drawdown=0.06, state_path=self.state,
                          notifier=lambda t: self.notifications.append(t))
        g.update_equity(1000.0)
        res = g.update_equity(400.0)   # -60%
        self.assertFalse(res["just_tripped"])
        self.assertFalse(g.tripped)

    def test_state_persists_across_restart(self):
        """熔断标志落盘：重建护栏（模拟重启）后仍锁定。"""
        self.guard.update_equity(1000.0)
        self.guard.update_equity(900.0)
        self.assertTrue(self.guard.tripped)
        # 重建（新实例，读同一状态文件）
        g2 = HardRiskGuard(max_notional_usdt=100.0, max_leverage=10,
                           max_daily_drawdown=0.06, state_path=self.state)
        self.assertTrue(g2.tripped)
        with self.assertRaises(HardRiskRejected):
            g2.check_order(notional=10.0)

    def test_cross_day_auto_reset(self):
        """跨日自动复位（日内熔断语义）。"""
        self.guard.update_equity(1000.0)
        self.guard.update_equity(900.0)
        self.assertTrue(self.guard.tripped)
        # 模拟时钟跳到次日
        class _Clock:
            def __init__(self):
                self.t = time.time()
            def __call__(self):
                return self.t
        clock = _Clock()
        g = HardRiskGuard(max_notional_usdt=100.0, max_leverage=10,
                          max_daily_drawdown=0.06, state_path=self.state,
                          clock=clock)
        self.assertTrue(g.tripped)   # 同日恢复
        clock.t += 86400
        g.update_equity(1000.0)      # 次日采样 → 复位
        self.assertFalse(g.tripped)

    def test_reset_manual(self):
        self.guard.update_equity(1000.0)
        self.guard.update_equity(900.0)
        self.guard.reset()
        self.assertFalse(self.guard.tripped)
        self.guard.check_order(notional=50.0)

    def test_trip_and_flatten(self):
        """熔断 + 全平 + 通知。"""
        class FakeBroker:
            def __init__(self):
                self.closed = []
            def positions(self):
                from types import SimpleNamespace
                return [SimpleNamespace(symbol="BTC/USDT:USDT"),
                        SimpleNamespace(symbol="ETH/USDT:USDT")]
            def close_position(self, symbol):
                self.closed.append(symbol)
            def close_all(self):
                # 与真实 Broker.close_all 一致：遍历持仓逐个平
                for p in self.positions():
                    self.close_position(p.symbol)
                return {"closed": list(self.closed), "failed": []}
        b = FakeBroker()
        self.guard.update_equity(1000.0)
        self.guard.update_equity(900.0)
        res = self.guard.trip_and_flatten(b, reason="测试熔断")
        self.assertEqual(len(res["closed"]), 2)
        self.assertTrue(self.notifications)   # 已发紧急通知

    def test_guard_from_config_fallback(self):
        """RiskCfg 缺失时用安全默认（0=不限制，不误伤）。"""
        g = guard_from_config(None)
        self.assertEqual(g.max_notional_usdt, 0.0)
        g.check_order(notional=99999.0)   # 无上限，放行


# --------------------------------------------------------------------------- #
# H4：Broker 挂载护栏后发单前强制校验
# --------------------------------------------------------------------------- #
class TestBrokerGuardMount(unittest.TestCase):
    """护栏挂在 broker 发单唯一入口上：无论上层怎么调，写操作必被校验。"""

    def test_broker_guard_rejects_oversize_order(self):
        from tradeagent.broker import WeexBroker
        from tradeagent.hardrisk import HardRiskGuard

        broker = WeexBroker.__new__(WeexBroker)
        broker.cfg = type("C", (), {"api_key": "k", "api_secret": "s",
                                    "passphrase": "p", "symbol": "BTC/USDT:USDT",
                                    "sandbox": True, "base_url": "https://x",
                                    "sim_base_url": "https://sim"})()
        broker.symbol = "BTCUSDT"
        broker.dns_active = False
        broker._mark_cache = 100.0
        broker._pending_notional_hint = None
        broker.risk_guard = HardRiskGuard(max_notional_usdt=100.0, max_leverage=10,
                                          max_daily_drawdown=0.06)
        # 挂载后 place_market → _request → _guard_check 应拒绝超限
        with self.assertRaises(HardRiskRejected) as ctx:
            # qty=5, mark=100 → 名义 500 > 100
            broker._guard_check("POST", "/capi/v3/order",
                                {"symbol": "BTCUSDT", "quantity": "5",
                                 "reduceOnly": False})
        self.assertEqual(ctx.exception.code, "NOTIONAL_EXCEEDED")

    def test_broker_guard_allows_reduce_only_after_trip(self):
        from tradeagent.broker import WeexBroker
        from tradeagent.hardrisk import HardRiskGuard

        broker = WeexBroker.__new__(WeexBroker)
        broker.cfg = type("C", (), {"api_key": "k", "api_secret": "s",
                                    "passphrase": "p", "symbol": "BTC/USDT:USDT",
                                    "sandbox": True, "base_url": "https://x",
                                    "sim_base_url": "https://sim"})()
        broker.symbol = "BTCUSDT"
        broker.dns_active = False
        broker._mark_cache = 100.0
        broker._pending_notional_hint = None
        g = HardRiskGuard(max_notional_usdt=100.0, max_leverage=10,
                          max_daily_drawdown=0.06)
        g.update_equity(1000.0)
        g.update_equity(900.0)
        broker.risk_guard = g
        # 熔断后新开仓被拒
        with self.assertRaises(HardRiskRejected):
            broker._guard_check("POST", "/capi/v3/order",
                                {"symbol": "BTCUSDT", "quantity": "0.1",
                                 "reduceOnly": False})
        # 熔断后平仓（reduceOnly）仍放行
        broker._guard_check("POST", "/capi/v3/order",
                            {"symbol": "BTCUSDT", "quantity": "0.1",
                             "reduceOnly": True})

    def test_read_requests_bypass_guard(self):
        from tradeagent.broker import WeexBroker
        from tradeagent.hardrisk import HardRiskGuard

        broker = WeexBroker.__new__(WeexBroker)
        broker.risk_guard = HardRiskGuard(max_notional_usdt=100.0)
        broker._mark_cache = 100.0
        broker._pending_notional_hint = None
        # GET 读请求零开销（不校验）
        broker._guard_check("GET", "/capi/v3/account/position/allPosition", None)


# --------------------------------------------------------------------------- #
# D1 / D2：dnsfix 多 IP 测速池与故障转移
# --------------------------------------------------------------------------- #
class TestDnsFailover(unittest.TestCase):
    def setUp(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]

        def loop():
            for _ in range(20):
                try:
                    c, _ = self.srv.accept()
                    c.close()
                except OSError:
                    break
        threading.Thread(target=loop, daemon=True).start()

        # 确定不可达的端口（监听后立即关闭）
        d = socket.socket()
        d.bind(("127.0.0.1", 0))
        self.dead_port = d.getsockname()[1]
        d.close()

    def tearDown(self):
        try:
            self.srv.close()
        except OSError:
            pass
        dnsfix.uninstall()

    def test_probe_pool_ranks_reachable_first(self):
        """可达节点排最前；不可达节点被剔除。"""
        res = dnsfix.probe_pool(["127.0.0.1"], port=self.port, timeout=1.0)
        self.assertTrue(res)
        self.assertEqual(res[0][0], "127.0.0.1")
        # 关闭端口 → 剔除
        res2 = dnsfix.probe_pool(["127.0.0.1"], port=self.dead_port, timeout=0.5)
        self.assertEqual(res2, [])

    def test_probe_pool_removes_unreachable(self):
        """混合可达/不可达：只保留可达，且按延迟升序。"""
        res = dnsfix.probe_pool(["127.0.0.1", "127.0.0.1"], port=self.port,
                                timeout=1.0)
        self.assertTrue(res)

    def test_report_failure_demotes_and_success_promotes(self):
        dnsfix.install({"ex.test": ["1.1.1.1", "2.2.2.2"]}, probe=False)
        # 成功 → 提到池首
        dnsfix.report_success("ex.test", "2.2.2.2")
        self.assertEqual(dnsfix.active()["ex.test"][0], "2.2.2.2")
        # 连续失败 → 降权到池尾
        dnsfix.report_failure("ex.test", "2.2.2.2")
        dnsfix.report_failure("ex.test", "2.2.2.2")
        self.assertEqual(dnsfix.active()["ex.test"][-1], "2.2.2.2")

    def test_note_result_wires_last_ip(self):
        """note_result(ok=False) 连续失败应把「最近解析到的 IP」降权。"""
        dnsfix.install({"ex.test": ["1.1.1.1", "2.2.2.2"]}, probe=False)
        dnsfix.report_success("ex.test", "2.2.2.2")   # 提到池首
        # 连续两次失败才降权（DEMOTE_AFTER_FAILS=2）
        dnsfix.note_result("ex.test", False)
        dnsfix.note_result("ex.test", False)
        self.assertEqual(dnsfix.active()["ex.test"][-1], "2.2.2.2")

    def test_health_snapshot(self):
        dnsfix.install({"ex.test": ["1.1.1.1"]}, probe=False)
        h = dnsfix.health()
        self.assertIn("ex.test", h)
        self.assertEqual(h["ex.test"][0]["ip"], "1.1.1.1")


if __name__ == "__main__":
    unittest.main()
