# -*- coding: utf-8 -*-
"""P0-1 / P0-2 的安全回归测试。

只使用 fake broker / fake QQ sender / 临时目录，不连交易所、不发 QQ。
标准库 unittest，避免依赖 pytest：
  python -m unittest discover -s tests -p "test_p0_safety.py" -v

覆盖：
  P0-1 停用只停开仓，不平仓；确认后的「停用并平仓」才平仓；
       后端 /api/command 不再允许任何危险指令免确认。
  P0-2 动态止盈全平保留 closing 记录并由 reconcile 归档；
       部分止盈写 journal + 卡片但不写 closed_trades；
       全平后残仓先补记已成交切片。
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tradeagent import api as API
from tradeagent import card as card_mod
from tradeagent import qq_service
from tradeagent import tradelog
from tradeagent.broker import Position
from tradeagent.config import (
    ApiCfg,
    Config,
    ExchangeCfg,
    PortfolioCfg,
    RiskCfg,
    RuntimeCfg,
    SlotCfg,
    StrategyCfg,
)
from tradeagent.engine import Engine


class FakeBroker:
    env = "sim"

    def __init__(self, positions: list[Position] | None = None, mark: float = 100.0):
        self._positions = list(positions or [])
        self._mark = float(mark)
        self.close_calls: list[str] = []
        self.reduce_calls: list[tuple[str, float]] = []

    def positions(self) -> list[Position]:
        return list(self._positions)

    def close_position(self, symbol: str) -> None:
        self.close_calls.append(str(symbol))
        self._positions = [p for p in self._positions if p.symbol != symbol]

    def reduce_position(self, symbol: str, qty: float) -> None:
        self.reduce_calls.append((str(symbol), float(qty)))

    def mark_price(self, symbol: str) -> float:
        return self._mark

    def taker_fee_bps(self, symbol: str | None = None) -> float:
        return 8.0

    def commission_rate(self, symbol: str) -> dict:
        return {"takerCommissionRate": 0.0008}

    def user_trades(self, symbol: str, **kwargs) -> list[dict]:
        return []

    def open_orders(self, symbol: str | None = None) -> list[dict]:
        return []

    def cancel_order(self, *args, **kwargs) -> None:
        return None

    def place_stop(self, symbol: str, side: str, qty: float, trigger: float, cid: str) -> dict:
        return {"orderId": cid}


def make_engine(
    root: Path,
    *,
    tp_roi: list[dict] | None = None,
    broker: FakeBroker | None = None,
    r_exit: bool = False,
    fee_aware: bool = False,
    tp_r: list[dict] | None = None,
) -> Engine:
    roi = tp_roi or []
    cfg = Config(
        exchange=ExchangeCfg(sandbox=True),
        risk=RiskCfg(
            auto_close_enabled=True,
            take_profit_roi=roi,
            r_exit_enabled=r_exit,
            fee_aware_exit_enabled=fee_aware,
            exit_min_net_profit_usdt=0.0,
            exit_slippage_bps=0.0,
        ),
        runtime=RuntimeCfg(
            state_file=str(root / "state.json"),
            heartbeat_file=str(root / "heartbeat"),
            trade_log=str(root / "trades.log"),
            trade_jsonl=str(root / "trades.jsonl"),
            dry_run=False,
        ),
        api=ApiCfg(),
        strategy=StrategyCfg(),
        portfolio=PortfolioCfg(),
        slots=[
            SlotCfg(
                id="s1",
                symbol="BTC/USDT:USDT",
                enabled=True,
                risk_pct=0.01,
                strategy=StrategyCfg(
                    name="ema_cross",
                    timeframe="1h",
                    stop_pct=0.01,
                    tp_roi=roi,
                    tp_r=tp_r,
                ),
            )
        ],
    )
    return Engine(cfg, broker or FakeBroker(mark=101.0))


def make_position(qty: float, mark: float) -> Position:
    return Position(
        symbol="BTCUSDT",
        position_side="long",
        qty=float(qty),
        entry=100.0,
        mark=float(mark),
        liq_price=0.0,
        leverage=10,
        unrealized=0.0,
        margin_mode="cross",
    )


def seed_position(engine: Engine, *, qty: float = 100.0, mark: float = 101.0) -> dict:
    rec = {
        "symbol": "BTC/USDT:USDT",
        "position_side": "long",
        "qty": float(qty),
        "entry": 100.0,
        "mark": float(mark),
        "stop": 98.0,
        "risk": 200.0,
        "leverage": 10,
        "strategy": "ema_cross",
        "opened_at": int(time.time()) - 3600,
        "tp_base_qty": 100.0,
        "stop_client_id": "STOP-1",
    }
    engine.state.setdefault("env_positions", {}).setdefault("sim", {})["s1"] = rec
    return rec


def journal_rows(engine: Engine) -> list[dict]:
    path = engine.journal.jsonl_path
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def cards(engine: Engine) -> list[dict]:
    return [a["card"] for a in engine.alerts_since(0) if a.get("card")]


class P0SafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    # ------------------------------------------------------------ P0-1
    def test_disable_slot_does_not_close_position(self) -> None:
        broker = FakeBroker([make_position(100.0, 101.0)])
        engine = make_engine(self.root, broker=broker)

        engine.set_slot_enabled("s1", False, source="test")

        self.assertFalse(engine.slot_by_id("s1").enabled)
        self.assertEqual(broker.close_calls, [])
        self.assertEqual(broker.reduce_calls, [])

    def test_disable_and_close_does_close_position(self) -> None:
        broker = FakeBroker([make_position(100.0, 101.0)])
        engine = make_engine(self.root, broker=broker)

        engine._disable_and_close_slot("s1")

        self.assertEqual(broker.close_calls, ["BTCUSDT"])
        self.assertFalse(engine.slot_by_id("s1").enabled)

    def test_api_command_requires_confirmation_even_for_disable_and_close(self) -> None:
        engine = FakeCommandEngine()
        handler = API.make_handler(engine, SimpleNamespace(api=SimpleNamespace(token="")))
        server = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            first = _post_command(
                port, {"cmd": "disable_and_close_slot", "payload": {"slot": "s1"}}
            )
            self.assertTrue(first.get("need_confirm"))
            self.assertEqual(engine.commands, [])

            second = _post_command(
                port,
                {
                    "cmd": "disable_and_close_slot",
                    "payload": {"slot": "s1"},
                    "code": first["code"],
                },
            )
            self.assertTrue(second.get("ok"))
            self.assertEqual(len(engine.commands), 1)
            self.assertEqual(engine.commands[0]["cmd"], "disable_and_close_slot")

            third = _post_command(port, {"cmd": "disable_slot", "payload": {"slot": "s1"}})
            self.assertTrue(third.get("need_confirm"))
            self.assertEqual(len(engine.commands), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_slot_card_toggle_uses_disable_slot_and_separate_close_action(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "tradeagent" / "webui" / "app.js"
        ).read_text(encoding="utf-8")
        self.assertIn('slot.slot_enabled ? "disable_slot" : "enable_slot"', source)
        self.assertIn('data-act="disable-close"', source)
        self.assertIn('await slotCommand("disable_and_close_slot", id);', source)
        self.assertNotIn('cmd === "disable_and_close_slot"', source)

    # ------------------------------------------------------------ P0-2
    def test_tradelog_labels_tp_sources(self) -> None:
        self.assertEqual(tradelog.close_label("tp", "take_profit"), "策略止盈")
        self.assertEqual(
            tradelog.close_label("tp_partial", "take_profit_partial"),
            "策略止盈减仓",
        )
    def test_partial_tp_writes_journal_and_card_not_closed_trades(self) -> None:
        broker = FakeBroker(mark=101.0)
        engine = make_engine(self.root, tp_roi=TP_ROI, broker=broker)
        rec = seed_position(engine)

        engine._check_take_profit([make_position(100.0, 101.0)])

        self.assertEqual(broker.reduce_calls, [("BTCUSDT", 50.0)])
        self.assertEqual(rec["qty"], 50.0)
        self.assertEqual(rec["tp_archived_qty"], 50.0)
        self.assertEqual(engine.state["closed_trades"], [])

        rows = journal_rows(engine)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["qty"], 50.0)
        self.assertEqual(rows[0]["source"], "take_profit_partial")
        self.assertEqual(rows[0]["reason"], "tp_partial")

        got_cards = cards(engine)
        self.assertEqual(len(got_cards), 1)
        self.assertEqual(got_cards[0]["qty"], 50.0)
        self.assertEqual(got_cards[0]["source"], "take_profit_partial")

    def test_full_tp_keeps_closing_record_then_reconcile_archives_once(self) -> None:
        broker = FakeBroker(mark=102.0)
        engine = make_engine(self.root, tp_roi=TP_ROI, broker=broker)
        rec = seed_position(engine)

        engine._check_take_profit([make_position(100.0, 101.0)])
        self.assertEqual(rec["qty"], 50.0)

        engine._check_take_profit([make_position(50.0, 102.0)])

        # 全平后记录必须保留 closing 信息，不能 pop。
        store = engine._open_positions_rec()
        self.assertIs(store["s1"], rec)
        self.assertEqual(rec["qty"], 0.0)
        self.assertEqual(rec["closed_qty"], 100.0)
        self.assertEqual(rec["close_reason"], "tp")
        self.assertGreater(rec["closing_at"], 0)

        engine._reconcile_positions([])

        self.assertNotIn("s1", engine._open_positions_rec())
        closed = engine.state["closed_trades"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["qty"], 100.0)
        self.assertEqual(closed[0]["source"], "take_profit")
        self.assertEqual(closed[0]["reason"], "tp")

        rows = journal_rows(engine)
        self.assertEqual([r["qty"] for r in rows], [50.0, 100.0])
        self.assertEqual(rows[-1]["source"], "take_profit")
        self.assertEqual(rows[-1]["reason"], "tp")
        self.assertTrue(any(c["qty"] == 100.0 for c in cards(engine)))

    def test_r_tp_partial_then_full_archives_once(self) -> None:
        broker = FakeBroker(mark=104.0)
        engine = make_engine(self.root, r_exit=True, tp_r=R_TP, broker=broker)
        rec = seed_position(engine)
        rec["stop0"] = 98.0

        with mock.patch.object(engine, "_lock_breakeven", lambda *a, **k: None), \
             mock.patch.object(engine, "_replace_protective_stop", lambda *a, **k: None):
            engine._check_take_profit_r([make_position(100.0, 102.0)])
            self.assertEqual(broker.reduce_calls, [("BTCUSDT", 50.0)])
            self.assertEqual(rec["qty"], 50.0)
            self.assertEqual(rec["tp_archived_qty"], 50.0)
            self.assertEqual(engine.state["closed_trades"], [])

            engine._check_take_profit_r([make_position(50.0, 104.0)])

        self.assertEqual(rec["qty"], 0.0)
        self.assertEqual(rec["closed_qty"], 100.0)
        self.assertEqual(rec["close_reason"], "tp_r")
        self.assertGreater(rec["closing_at"], 0)

        engine._reconcile_positions([])

        closed = engine.state["closed_trades"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["qty"], 100.0)
        self.assertEqual(closed[0]["source"], "take_profit")
        self.assertEqual(closed[0]["reason"], "tp")

        rows = journal_rows(engine)
        self.assertEqual([r["qty"] for r in rows], [50.0, 100.0])
        self.assertEqual(rows[0]["source"], "take_profit_partial")
        self.assertEqual(rows[0]["reason"], "tp_partial")
        self.assertEqual(rows[-1]["source"], "take_profit")
        self.assertEqual(rows[-1]["reason"], "tp")
        self.assertTrue(any(c["qty"] == 100.0 for c in cards(engine)))

    def test_fee_aware_full_tp_keeps_closing_record_before_reconcile(self) -> None:
        broker = FakeBroker(mark=102.0)
        engine = make_engine(
            self.root,
            tp_roi=[{"pct": 1.0, "close": 1.0}],
            fee_aware=True,
            broker=broker,
        )
        rec = seed_position(engine)

        engine._check_take_profit([make_position(100.0, 101.0)])

        self.assertEqual(rec["qty"], 0.0)
        self.assertEqual(rec["closed_qty"], 100.0)
        self.assertEqual(rec["close_reason"], "tp")
        self.assertGreater(rec["closing_at"], 0)
        self.assertIn("s1", engine._open_positions_rec())

        engine._reconcile_positions([])

        self.assertNotIn("s1", engine._open_positions_rec())
        closed = engine.state["closed_trades"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["qty"], 100.0)
        self.assertEqual(closed[0]["source"], "take_profit")
        self.assertEqual(closed[0]["reason"], "tp")
        rows = journal_rows(engine)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["qty"], 100.0)
        self.assertEqual(rows[0]["source"], "take_profit")

    def test_residual_after_full_tp_records_filled_slice_before_clearing(self) -> None:
        broker = FakeBroker(mark=102.0)
        engine = make_engine(self.root, tp_roi=TP_ROI, broker=broker)
        rec = seed_position(engine, qty=50.0, mark=102.0)
        rec.update({
            "tp_stage": 2,
            "tp_archived_qty": 50.0,
            "closed_qty": 100.0,
            "closing_at": int(time.time()) - 1,
            "close_reason": "tp",
        })

        engine._reconcile_positions([make_position(20.0, 102.0)])

        # 已成交 100 - 残仓 20 - 已归档 50 = 30，先补记这一段。
        rows = journal_rows(engine)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["qty"], 30.0)
        self.assertEqual(rows[0]["source"], "take_profit_partial")
        self.assertEqual(rec["tp_archived_qty"], 80.0)
        self.assertEqual(rec["qty"], 20.0)
        self.assertNotIn("closing_at", rec)
        self.assertEqual(engine.state["closed_trades"], [])

    def test_qq_disabled_card_is_queued_locally_and_fake_sender_delivers(self) -> None:
        broker = FakeBroker(mark=101.0)
        engine = make_engine(self.root, tp_roi=TP_ROI, broker=broker)
        seed_position(engine)

        engine._check_take_profit([make_position(100.0, 101.0)])

        self.assertFalse(engine.cfg.qq.enabled)
        queued = cards(engine)
        self.assertEqual(len(queued), 1)

        sender = FakeSender()
        bot = qq_service.TradeQQBot.__new__(qq_service.TradeQQBot)
        bot.sender = sender
        bot.targets = [{"type": "user", "id": "fake-openid"}]
        with mock.patch.object(card_mod, "render_card", lambda _card: b"PNG"):
            bot._push_card(queued[0])

        self.assertEqual(sender.images, [("user", "fake-openid", b"PNG")])


TP_ROI = [{"pct": 1.0, "close": 0.5}, {"pct": 2.0, "close": 1.0}]
R_TP = [{"r": 1.0, "close": 0.5}, {"r": 2.0, "close": 1.0}]


class FakeCommandEngine:
    def __init__(self):
        self.commands: list[dict] = []

    def submit_command(self, payload: dict) -> None:
        self.commands.append(payload)


class FakeSender:
    def __init__(self):
        self.images: list[tuple[str, str, bytes]] = []

    def send_image(self, target_type: str, openid: str, png: bytes) -> None:
        self.images.append((target_type, openid, png))


def _post_command(port: int, body: dict) -> dict:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            "/api/command",
            body=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()
