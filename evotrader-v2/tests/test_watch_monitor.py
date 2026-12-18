# -*- coding: utf-8 -*-
"""看盘页只读联动数据源聚焦测试。纯函数，不触网、不下单、不调用大模型。"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from web import watch_monitor as WM


def test_champion_view_reads_train_valid_and_gate():
    state = {"champion": {
        "gene": {"name": "seed-ema-fast"},
        "generation": 42,
        "fitness": 3.5,
        "metrics": {"trades": 18},
        "valid": {"fitness": 0.0, "metrics": {"trades": 3}},
        "valid_passed": False,
        "valid_reason": "验证段 fitness <= 0",
    }}
    view = WM.champion_view(state)
    assert view["name"] == "seed-ema-fast"
    assert view["train_trades"] == 18
    assert view["valid_trades"] == 3
    assert view["valid_gate"] == {"passed": False, "reason": "验证段 fitness <= 0"}


def test_champion_view_empty_state_safe():
    view = WM.champion_view({})
    assert view["name"] == ""
    assert view["train_trades"] == 0
    assert view["valid_gate"] == {"passed": False, "reason": "暂无冠军"}


def test_sim_positions_view_direction_and_unrealized():
    payload = {"positions": [
        {"symbol": "BTC/USDT:USDT", "position_side": "long", "qty": 0.5,
         "entry": 100.0, "mark": 110.0, "unrealized": 0.0, "leverage": 5},
        {"symbol": "ETH/USDT:USDT", "position_side": "short", "qty": 2.0,
         "entry": 200.0, "mark": 190.0, "unrealized": None, "leverage": 3},
    ]}
    rows = WM.sim_positions_view(payload)
    assert rows[0]["side"] == "long"
    assert rows[0]["unrealized"] == 5.0
    assert rows[1]["side"] == "short"
    assert rows[1]["unrealized"] == 20.0
    assert WM.sim_positions_view({"positions": "bad"}) == []


def test_paper_ledger_view_keeps_latest_and_actions():
    recs = [
        {"ts": 1, "generation": 1, "gene": "a", "return_pct": 1.0,
         "n_trades": 2, "broker": {"eligible": True,
                                  "orders": [{"action": "open", "qty": 1}]}},
        {"ts": 2, "generation": 2, "gene": "b", "return_pct": -0.5,
         "n_trades": 1, "broker": {"eligible": False,
                                  "orders": [{"action": "tp1_partial", "qty": 0.5}]}},
    ]
    rows = WM.paper_ledger_view(recs, limit=1)
    assert len(rows) == 1
    assert rows[0]["gene"] == "b"
    assert rows[0]["actions"][0]["action"] == "tp1_partial"
    assert rows[0]["eligible"] is False


def test_watch_service_starts_with_ai_paused(monkeypatch):
    """服务启动默认暂停看盘 AI；不自动调用本地/在线大模型。"""
    import web.server as WS

    eng = SimpleNamespace(paused=False)
    monkeypatch.setattr(WS, "manager", SimpleNamespace(engines={"m1": eng}), raising=False)
    monkeypatch.setattr(WS, "engine", None, raising=False)
    WS._force_watch_paused()
    assert eng.paused is True


def test_build_payload_is_readonly_and_llm_free():
    payload = WM.build_payload({}, [], {}, sim_error="")
    assert payload["ok"] is True
    assert payload["llm_free"] is True
    assert payload["champion"]["name"] == ""
    assert payload["sim_positions"] == []
    assert payload["paper_ledger"] == []
