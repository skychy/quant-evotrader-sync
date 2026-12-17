# -*- coding: utf-8 -*-
"""paper 模式复用 ConsoleBroker 走 api-sim 真实下单的聚焦测试。

覆盖：
  1. mode=paper + env=sim + sandbox=true → place_market(confirm="") 真实下单；
  2. env=live → 双校验拦截，绝不调用下单接口（严禁碰 8787）；
  3. mode!=paper / sandbox=false → 拦截；
  4. 反手信号 → close_position(confirm="")；
  5. 成交字段 + positions() 回执写入本地 paper_ledger.jsonl；
  6. paper/sim 双校验时跳过 broker 本地护栏，live/env=live 仍强制（真实 ConsoleBroker 验证）。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import evolve.backtest as BT
from evolve import broker as BR
from evolve import config as C
from evolve import market as M
from evolve.engine import EvolutionEngine


@contextlib.contextmanager
def _last_signal(value: int):
    """固定最后一根 K 线信号，确保开/反手路径可确定性触发。"""
    real = BT._signals
    BT._signals = lambda gene, bars: [0] * (len(bars) - 1) + [value]
    try:
        yield
    finally:
        BT._signals = real


def _read_last(d):
    with open(os.path.join(d, "paper_ledger.jsonl"), encoding="utf-8") as fh:
        return json.loads(fh.read().splitlines()[-1])


def _gene():
    return {
        "name": "t-ema",
        "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "direction": "both",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04,
                 "trail_pct": 0.0, "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
    }


class _FakeInnerBroker:
    """控制台底层 broker 替身：记录调用、可控 env/持仓。"""

    def __init__(self, *, env="sim", positions=None, side="long"):
        self.env = env
        self._positions = list(positions or [])
        self.side = side
        self.calls: list[tuple] = []

    def equity(self):
        return 1000.0

    def positions(self):
        return list(self._positions)

    def place_market(self, symbol, side, qty, client_id, reduce_only=False):
        self.calls.append(("place_market", symbol, side, qty, client_id, reduce_only))
        return {"ok": True, "orderId": "sim-1", "symbol": symbol, "side": side}

    def close_position(self, symbol):
        self.calls.append(("close_position", symbol))
        return {"ok": True, "orderId": "sim-2", "symbol": symbol}


def _engine_with(broker, *, mode="paper", sandbox=True):
    cfg = C.EvolveCfg()
    cfg.mode = mode
    cfg.live.sandbox = sandbox
    cfg.live.notional_usdt = 100.0
    cfg.notify.main_config = ""
    d = tempfile.mkdtemp()
    eng = EvolutionEngine(d, cfg)
    eng._broker = broker
    eng._segments_test = [M.synthetic_bars(seed=7, n=300)]
    eng._data_loaded = True
    return eng, d


def _make_broker(*, env="sim", positions=None, side="long"):
    inner = _FakeInnerBroker(env=env, positions=positions, side=side)
    b = BR.ConsoleBroker(
        enabled=True,
        risk=BR.RiskGuard(max_positions=3),
        notional_usdt=100.0,
        console_cfg=SimpleNamespace(symbol="BTC/USDT:USDT"),
        broker=inner,
    )
    return b, inner


class PaperSimBridgeTests(unittest.TestCase):
    def test_paper_places_sim_order_with_no_confirm(self):
        """mode=paper + env=sim → 真实下单，confirm 为空（绝不传 LIVE）。"""
        b, inner = _make_broker()
        eng, d = _engine_with(b)
        with _last_signal(1):
            eng._paper_step({"gene": _gene(), "fitness": 1.0})

        places = [c for c in inner.calls if c[0] == "place_market"]
        self.assertEqual(len(places), 1, "应在 api-sim 真实开仓一次")
        self.assertIn(places[0][2], ("buy", "sell"))
        # confirm 由 ConsoleBroker 内部默认 ""，且 env=sim 不校验 LIVE
        self.assertTrue(eng._broker.available)

        rec = _read_last(d)
        br = rec["broker"]
        self.assertEqual(br["env"], "sim")
        self.assertTrue(br["eligible"])
        self.assertTrue(br["sandbox"])
        self.assertEqual(len(br["orders"]), 1)
        self.assertEqual(br["orders"][0]["action"], "open")
        self.assertEqual(br["orders"][0]["result"]["orderId"], "sim-1")
        self.assertIsInstance(br["positions"], list)

    def test_env_live_is_blocked_never_places(self):
        """env=live → 双校验拦截，绝不调用下单/平仓（严禁碰 8787）。"""
        b, inner = _make_broker(env="live")
        eng, d = _engine_with(b)
        with _last_signal(1):
            eng._paper_step({"gene": _gene(), "fitness": 1.0})
        self.assertEqual(inner.calls, [], "live 环境不得有任何下单调用")
        rec = _read_last(d)
        self.assertFalse(rec["broker"]["eligible"])
        self.assertEqual(rec["broker"]["env"], "live")
        self.assertEqual(rec["broker"]["orders"], [])

    def test_mode_not_paper_is_blocked(self):
        """mode!=paper 即使 broker=sim 也不下单。"""
        b, inner = _make_broker()
        eng, d = _engine_with(b, mode="learning")
        eng._paper_step({"gene": _gene(), "fitness": 1.0})
        self.assertEqual(inner.calls, [])

    def test_sandbox_false_is_blocked(self):
        """sandbox=false → 拦截（禁止 api-contract 实盘）。"""
        b, inner = _make_broker()
        eng, d = _engine_with(b, sandbox=False)
        eng._paper_step({"gene": _gene(), "fitness": 1.0})
        self.assertEqual(inner.calls, [])

    def test_flip_closes_with_no_confirm(self):
        """已有持仓 + 反手信号 → close_position（confirm=""）。"""
        pos = SimpleNamespace(symbol="BTC/USDT:USDT", side="long", qty=0.1)
        b, inner = _make_broker(positions=[pos])
        eng, d = _engine_with(b)
        # 强制最后一根信号为 -1（反手做空）
        orig = M.synthetic_bars
        eng._segments_test = [orig(seed=7, n=300)]
        import evolve.backtest as BT
        real_signals = BT._signals
        try:
            BT._signals = lambda gene, bars: [0] * (len(bars) - 1) + [-1]
            eng._paper_step({"gene": _gene(), "fitness": 1.0})
        finally:
            BT._signals = real_signals

        closes = [c for c in inner.calls if c[0] == "close_position"]
        self.assertEqual(len(closes), 1, "反手应先全平")
        rec = json.loads(open(os.path.join(d, "paper_ledger.jsonl"), encoding="utf-8").read().splitlines()[-1])
        actions = [o["action"] for o in rec["broker"]["orders"]]
        self.assertIn("close_flip", actions)

    def test_paper_sim_skips_risk_guard(self):
        """paper + env=sim 双校验通过 → 跳过本地护栏，持仓达上限也能下单并记账。"""
        inner = _FakeInnerBroker(env="sim")
        b = BR.ConsoleBroker(
            enabled=True,
            risk=BR.RiskGuard(max_positions=0),  # 护栏本应拒绝任何开仓
            notional_usdt=100.0,
            console_cfg=SimpleNamespace(symbol="BTC/USDT:USDT"),
            broker=inner,
        )
        eng, d = _engine_with(b)
        with _last_signal(1):
            eng._paper_step({"gene": _gene(), "fitness": 1.0})
        places = [c for c in inner.calls if c[0] == "place_market"]
        self.assertEqual(len(places), 1, "paper/sim 应跳过护栏成功开仓")
        rec = _read_last(d)
        self.assertTrue(rec["broker"]["eligible"])
        self.assertEqual(rec["broker"]["orders"][0]["action"], "open")

    def test_live_env_risk_guard_never_skipped(self):
        """硬红线：env=live 时即便 skip_risk=True 也强制护栏（绝不跳过）。"""
        inner = _FakeInnerBroker(env="live")
        b = BR.ConsoleBroker(
            enabled=True,
            risk=BR.RiskGuard(max_positions=0),
            notional_usdt=100.0,
            console_cfg=SimpleNamespace(symbol="BTC/USDT:USDT"),
            broker=inner,
        )
        with self.assertRaises(BR.BrokerBlocked):
            b.place_market("buy", 0.1, client_id="t", price_hint=1000.0,
                           confirm="LIVE", skip_risk=True)
        self.assertEqual(inner.calls, [], "live 环境护栏拦截，不得有下单调用")

    def test_default_call_still_enforces_risk_guard(self):
        """live 路径不传 skip_risk（默认 False）→ 护栏原封不动保留。"""
        inner = _FakeInnerBroker(env="sim")
        b = BR.ConsoleBroker(
            enabled=True,
            risk=BR.RiskGuard(max_positions=0),
            notional_usdt=100.0,
            console_cfg=SimpleNamespace(symbol="BTC/USDT:USDT"),
            broker=inner,
        )
        with self.assertRaises(BR.BrokerBlocked):
            b.place_market("buy", 0.1, client_id="t", price_hint=1000.0, confirm="")
        self.assertEqual(inner.calls, [])


if __name__ == "__main__":
    unittest.main()
