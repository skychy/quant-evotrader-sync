# -*- coding: utf-8 -*-
"""原版 Self-Evolving_Trader 半仓出场聚焦测试。

覆盖：
  1. 基因显式带 tp1/tp2 或 partial_tp_ratio → 自动启用；旧基因默认关闭；
  2. 回测：TP1 平 ratio 仓，剩仓保留原始 sl 扛到 TP2，不移动保本；
  3. paper/sim：TP1 在 api-sim 真实下单 half reduce_only，confirm=""、不碰 live；
  4. gene.normalize 显式字段才保留，旧基因形状不变。
不调用任何大模型、不消耗 token。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import evolve.backtest as BT
import evolve.equity_sync as EQ
from evolve import broker as BR
from evolve import config as C
from evolve import gene as G
from evolve.engine import EvolutionEngine


@contextlib.contextmanager
def _signals(values: list[int]):
    real = BT._signals
    BT._signals = lambda gene, bars: (values + [0] * len(bars))[:len(bars)]
    try:
        yield
    finally:
        BT._signals = real


def _gene(*, partial: bool = False, trail: float = 0.0) -> dict:
    g = {
        "name": "t-half", "entry": {"type": "ema_cross", "params": {"fast": 12, "slow": 48}},
        "direction": "long",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04, "trail_pct": trail,
                 "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
    }
    if partial:
        g["exit"]["partial_tp_ratio"] = 0.5
        g["exit"]["tp1_pct"] = 0.02
        g["exit"]["tp2_pct"] = 0.04
    return g


def _bars() -> list[dict]:
    return [
        {"t": 0, "o": 100, "h": 100, "l": 100, "c": 100, "v": 1},
        {"t": 1, "o": 100, "h": 101, "l": 99.5, "c": 100.5, "v": 1},
        {"t": 2, "o": 100.5, "h": 103, "l": 100, "c": 102.5, "v": 1},
        {"t": 3, "o": 102, "h": 103, "l": 100, "c": 101, "v": 1},
        {"t": 4, "o": 101, "h": 105, "l": 101, "c": 104, "v": 1},
    ]


class PartialPlanTests(unittest.TestCase):
    def test_legacy_gene_defaults_off(self):
        self.assertIsNone(BT.partial_exit_plan(_gene()))
        self.assertIsNone(BT.partial_exit_plan(_gene(), BT.BacktestCfg()))

    def test_explicit_fields_or_ratio_enable(self):
        plan = BT.partial_exit_plan(_gene(partial=True))
        self.assertEqual(plan["ratio"], 0.5)
        self.assertAlmostEqual(plan["tp1_pct"], 0.02)
        self.assertAlmostEqual(plan["tp2_pct"], 0.04)
        g = _gene()
        g["exit"]["partial_tp_ratio"] = 0.5
        derived = BT.partial_exit_plan(g)
        self.assertAlmostEqual(derived["tp1_pct"], 0.02)  # 原 tp 的一半
        self.assertAlmostEqual(derived["tp2_pct"], 0.04)  # 原 tp 作为 TP2

    def test_gene_normalize_keeps_optional_fields_only_when_present(self):
        legacy, _ = G.normalize(_gene())
        self.assertNotIn("tp1_pct", legacy["exit"])
        self.assertNotIn("partial_tp_ratio", legacy["exit"])
        norm, _ = G.normalize(_gene(partial=True))
        self.assertAlmostEqual(norm["exit"]["tp1_pct"], 0.02)
        self.assertAlmostEqual(norm["exit"]["partial_tp_ratio"], 0.5)


class BacktestPartialTests(unittest.TestCase):
    def test_half_then_remaining_to_tp2_without_breakeven(self):
        g = _gene(partial=True, trail=0.02)
        with _signals([1, 0, 0, 0, 0]):
            res = BT.run_segment(g, _bars())
        reasons = [t.reason for t in res.trades]
        self.assertIn("tp1_partial", reasons)
        self.assertIn("take_profit", reasons)
        self.assertNotIn("stop_loss", reasons, "剩仓不得被追踪止损上移后误止损")
        half = next(t for t in res.trades if t.reason == "tp1_partial")
        rest = next(t for t in res.trades if t.reason == "take_profit")
        self.assertAlmostEqual(half.qty, rest.qty, places=8)
        self.assertLess(half.exit, rest.exit)
        self.assertGreater(half.pnl, 0)

    def test_legacy_logic_unchanged(self):
        with _signals([1, 0, 0, 0, 0]):
            res = BT.run_segment(_gene(), _bars())
        reasons = [t.reason for t in res.trades]
        self.assertNotIn("tp1_partial", reasons)
        self.assertIn("take_profit", reasons)


class _MutableInnerBroker:
    def __init__(self, *, env="sim"):
        self.env = env
        self.positions_list: list = []
        self.calls: list[tuple] = []

    def equity(self):
        return 1000.0

    def positions(self):
        return list(self.positions_list)

    def place_market(self, symbol, side, qty, client_id, reduce_only=False):
        self.calls.append(("place_market", symbol, side, qty, client_id, reduce_only))
        if reduce_only and self.positions_list:
            self.positions_list[0].qty *= 0.5
        else:
            self.positions_list = [SimpleNamespace(symbol=symbol, side="long", qty=qty)]
        return {"ok": True, "orderId": "sim-x"}

    def close_position(self, symbol):
        self.calls.append(("close_position", symbol))
        self.positions_list = []
        return {"ok": True}


def _engine_with(inner):
    b = BR.ConsoleBroker(
        enabled=True, risk=BR.RiskGuard(max_positions=0), notional_usdt=100.0,
        console_cfg=SimpleNamespace(symbol="BTC/USDT:USDT"), broker=inner)
    cfg = C.EvolveCfg()
    cfg.mode = "paper"
    cfg.live.sandbox = True
    cfg.live.notional_usdt = 100.0
    cfg.notify.main_config = ""
    d = tempfile.mkdtemp()
    eng = EvolutionEngine(d, cfg)
    eng._broker = b
    eng._segments_test = [_bars_paper(100.5)]
    eng._data_loaded = True
    return eng, d


def _bars_paper(high: float) -> list[dict]:
    out = [{"t": i, "o": 100, "h": 100.5, "l": 99.5, "c": 100, "v": 1}
           for i in range(30)]
    out[-1] = {"t": 29, "o": 100, "h": high, "l": 99.5, "c": 100, "v": 1}
    return out


class PaperPartialTests(unittest.TestCase):
    def test_tp1_places_half_reduce_only_with_no_live_confirm(self):
        inner = _MutableInnerBroker()
        eng, d = _engine_with(inner)
        gene = _gene(partial=True)
        with mock.patch.object(EQ, "account_snapshot", return_value={"equity": 1000.0}), \
             mock.patch.object(EQ, "effective_notional", return_value=100.0), \
             _signals([0] * 29 + [1]):
            eng._paper_step({"gene": gene, "fitness": 1.0})
            eng._segments_test = [_bars_paper(103.0)]  # 触及 TP1=102
            eng._paper_step({"gene": gene, "fitness": 1.0})

        places = [c for c in inner.calls if c[0] == "place_market"]
        self.assertEqual(len(places), 2)
        self.assertTrue(places[1][5], "TP1 半仓必须 reduce_only")
        self.assertEqual(places[1][2], "sell")
        self.assertAlmostEqual(places[1][3], 0.5, places=6)
        rec = json.loads(open(os.path.join(d, "paper_ledger.jsonl"),
                              encoding="utf-8").read().splitlines()[-1])
        actions = [o["action"] for o in rec["broker"]["orders"]]
        self.assertIn("tp1_partial", actions)
        tp1 = next(o for o in rec["broker"]["orders"] if o["action"] == "tp1_partial")
        self.assertEqual(tp1["sl"], 98.5)  # 原始止损，未移保本

    def test_live_env_never_places_tp1_partial(self):
        inner = _MutableInnerBroker(env="live")
        eng, d = _engine_with(inner)
        with _signals([0] * 29 + [1]):
            eng._paper_step({"gene": _gene(partial=True), "fitness": 1.0})
        self.assertEqual(inner.calls, [], "env=live 禁止任何下单（含 TP1 半仓）")


if __name__ == "__main__":
    unittest.main()
