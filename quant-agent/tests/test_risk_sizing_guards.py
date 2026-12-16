# -*- coding: utf-8 -*-
"""「亏大赢小」专项风控测试。

覆盖：
  R1. 以损定仓：risk_based_notional 公式 + 阶梯钳位 + 止损绝对金额锁死
  R2. 时间衰减：time_stop_due 的未保本超时触发 / 已保本不触发 / 关闭不触发
  R3. HTF 过滤：多头趋势拦逆势空、空头拦逆势多、趋势弱放行、flat 放行
  R4. plan_entry 以损定仓钳位：risk_based_notional_cap 生效
  R5. 进化 fitness 硬红线：payoff<1.6 淘汰、expectancy<0.25 淘汰、单笔亏损>30%回撤淘汰
  R6. 基因空间新增退出参数：be_at_r / partial_close_r / chandelier_atr 可进化
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[1]))                      # quant-agent
sys.path.insert(0, str(_HERE.parents[2] / "evotrader-v2"))      # evotrader-v2

from tradeagent import risk_sizing as RS
from tradeagent.risk import plan_entry, RiskRejected
from tradeagent.config import RiskCfg


class TestRiskBasedSizing(unittest.TestCase):
    def test_r1_formula(self):
        # equity=1000, risk 2.5%, stop 1% → notional = 1000*0.025/0.01 = 2500
        n = RS.risk_based_notional(equity=1000, risk_per_trade_pct=0.025,
                                   stop_loss_pct=0.01)
        self.assertAlmostEqual(n, 2500.0)

    def test_r1_high_vol_auto_reduce(self):
        # 止损 5%（高波动）→ 名义额减到 500
        n = RS.risk_based_notional(equity=1000, risk_per_trade_pct=0.025,
                                   stop_loss_pct=0.05)
        self.assertAlmostEqual(n, 500.0)

    def test_r1_ladder_cap_clamps(self):
        # 阶梯上限 300 钳位
        n = RS.risk_based_notional(equity=1000, risk_per_trade_pct=0.025,
                                   stop_loss_pct=0.01, ladder_cap=300)
        self.assertAlmostEqual(n, 300.0)

    def test_r1_absolute_loss_locked(self):
        # 任意 stop 下，单笔止损绝对亏损 = equity * risk_pct
        for sl in (0.005, 0.01, 0.02, 0.04):
            n = RS.risk_based_notional(equity=500, risk_per_trade_pct=0.025,
                                       stop_loss_pct=sl)
            loss = RS.risk_amount_from_notional(notional=n, stop_loss_pct=sl)
            self.assertAlmostEqual(loss, 500 * 0.025, places=4,
                                   msg=f"stop={sl} 时单笔绝对亏损必须锁死")

    def test_r1_bad_inputs_zero(self):
        self.assertEqual(RS.risk_based_notional(equity=0, risk_per_trade_pct=0.025,
                                                stop_loss_pct=0.01), 0.0)
        self.assertEqual(RS.risk_based_notional(equity=1000, risk_per_trade_pct=0,
                                                stop_loss_pct=0.01), 0.0)


class TestTimeStop(unittest.TestCase):
    def test_r2_unprofitable_triggers(self):
        st = RS.TimeStopState()
        for _ in range(12):
            st.tick(in_breakeven=False)
        self.assertTrue(RS.time_stop_due(st, max_unprofitable_bars=12))

    def test_r2_breakeven_disables(self):
        st = RS.TimeStopState()
        for _ in range(5):
            st.tick(in_breakeven=False)
        st.tick(in_breakeven=True)   # 进入保本
        for _ in range(20):
            st.tick(in_breakeven=True)
        self.assertFalse(RS.time_stop_due(st, max_unprofitable_bars=12),
                         "进入过保本后时间止损不再适用")

    def test_r2_disabled(self):
        st = RS.TimeStopState()
        for _ in range(20):
            st.tick(in_breakeven=False)
        self.assertFalse(RS.time_stop_due(st, max_unprofitable_bars=0))


class TestHtfFilter(unittest.TestCase):
    def test_r3_block_countertrend_long(self):
        # 空头趋势拦截逆势做多
        ok, why = RS.htf_filter(signal_side="long", htf_trend="down", adx=30)
        self.assertFalse(ok)
        self.assertIn("逆势做多", why)

    def test_r3_block_countertrend_short(self):
        # 多头趋势拦截逆势做空
        ok, why = RS.htf_filter(signal_side="short", htf_trend="up", adx=25)
        self.assertFalse(ok)
        self.assertIn("逆势做空", why)

    def test_r3_allow_flat(self):
        ok, _ = RS.htf_filter(signal_side="long", htf_trend="flat", adx=30)
        self.assertTrue(ok)

    def test_r3_allow_weak_adx(self):
        # ADX < 阈值，趋势强度不足 → 放行
        ok, _ = RS.htf_filter(signal_side="short", htf_trend="up", adx=10)
        self.assertTrue(ok)

    def test_r3_allow_with_trend(self):
        # 多头信号 + 多头趋势 → 放行
        ok, _ = RS.htf_filter(signal_side="long", htf_trend="up", adx=25)
        self.assertTrue(ok)


class TestPlanEntrySizing(unittest.TestCase):
    def _cfg(self, cap=None):
        c = RiskCfg()
        c.risk_based_notional_cap = cap
        return c

    def test_r4_notional_cap_applied(self):
        # equity=1000, risk 2%(钳位后), stop 1% → 理论 2000；cap=1000 → 钳到 1000
        cfg = self._cfg(cap=1000)
        plan = plan_entry(symbol="BTC/USDT:USDT", position_side="long",
                          entry=100.0, stop=99.0, equity=1000, leverage=10,
                          cfg=cfg, risk_pct=0.025)
        self.assertAlmostEqual(plan.notional, 1000.0, places=1)
        # 绝对亏损锁死 ≤ equity * max_risk_per_trade
        risk_amt = plan.qty * abs(plan.entry - plan.stop)
        self.assertLessEqual(risk_amt, 1000 * 0.02 + 1e-6)

    def test_r4_no_cap_normal(self):
        cfg = self._cfg(cap=None)
        plan = plan_entry(symbol="BTC/USDT:USDT", position_side="long",
                          entry=100.0, stop=99.0, equity=1000, leverage=10,
                          cfg=cfg, risk_pct=0.025)
        # risk_pct=0.025 但被 max_risk_per_trade=0.02 钳位 → 1000*0.02/1% = 2000
        self.assertAlmostEqual(plan.notional, 2000.0, places=1)


class TestFitnessRedLines(unittest.TestCase):
    def _metrics(self, **over):
        m = {"avg_return_pct": 5.0, "win_rate_pct": 60.0, "max_dd_pct": 4.0,
             "trades": 20, "avg_win": 30.0, "avg_loss": -18.0,
             "max_single_loss": -1.0}
        m.update(over)
        return m

    def test_r5_low_payoff_eliminated(self):
        from evolve.backtest import fitness
        # payoff = 5/20 = 0.25 < 1.6 → 淘汰
        m = self._metrics(avg_win=5.0, avg_loss=-20.0)
        self.assertEqual(fitness(m), 0.0)

    def test_r5_good_payoff_passes(self):
        from evolve.backtest import fitness
        # payoff = 30/18 = 1.67 ≥ 1.6，expectancy = 0.6*30+0.4*(-18)=10.8 ≥ 0.25
        m = self._metrics()
        self.assertGreater(fitness(m), 0.0)

    def test_r5_expectancy_eliminated(self):
        from evolve.backtest import fitness
        # 期望 = 0.5*5 + 0.5*(-10) = -2.5 < 0.25 → 淘汰
        m = self._metrics(win_rate_pct=50.0, avg_win=5.0, avg_loss=-10.0)
        self.assertEqual(fitness(m), 0.0)

    def test_r5_single_loss_too_big(self):
        from evolve.backtest import fitness
        # max_single_loss=-2, max_dd=4 → 2 > 0.30*4=1.2 → 淘汰
        m = self._metrics(max_single_loss=-2.0, max_dd_pct=4.0)
        self.assertEqual(fitness(m), 0.0)

    def test_r5_old_format_without_pnl_not_eliminated(self):
        from evolve.backtest import fitness
        # 无 avg_win/avg_loss（旧格式）→ 红线不误杀
        m = {"avg_return_pct": 2.5, "win_rate_pct": 60.0, "max_dd_pct": 5.0,
             "trades": 20}
        self.assertGreater(fitness(m), 0.0)


class TestGeneExitParams(unittest.TestCase):
    def test_r6_new_params_in_limits(self):
        from evolve.gene import EXIT_LIMITS, normalize
        self.assertIn("be_at_r", EXIT_LIMITS)
        self.assertIn("partial_close_r", EXIT_LIMITS)
        self.assertIn("chandelier_atr", EXIT_LIMITS)
        g = normalize({"name": "g1", "direction": "both",
                       "entry": {"type": "ema_cross",
                                 "params": {"fast": 12, "slow": 48}},
                       "exit": {"sl_pct": 0.012, "tp_pct": 0.04,
                                "trail_pct": 0.0, "max_hold_bars": 96},
                       "sizing": {"risk_pct": 0.01}})[0]
        self.assertIn("be_at_r", g["exit"])
        self.assertIn("partial_close_r", g["exit"])
        self.assertIn("chandelier_atr", g["exit"])

    def test_r6_fingerprint_includes_new(self):
        from evolve.gene import fingerprint
        g1 = {"name": "g1", "direction": "both",
              "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
              "exit": {"sl_pct": 0.012, "tp_pct": 0.04, "trail_pct": 0.0,
                       "max_hold_bars": 96, "be_at_r": 1.0,
                       "partial_close_r": 0.5, "chandelier_atr": 2.0},
              "sizing": {"risk_pct": 0.01}, "meta": {}}
        g2 = dict(g1)
        g2["exit"] = dict(g1["exit"], be_at_r=1.2)
        self.assertNotEqual(fingerprint(g1), fingerprint(g2),
                            "be_at_r 变化必须改变指纹（可进化）")


if __name__ == "__main__":
    unittest.main()
