# -*- coding: utf-8 -*-
"""看盘页只读联动数据源（8777 冠军 + 8788 模拟盘持仓 + paper 账本）。

硬性约束：
  - 全部只读；只读取本地 evolve_state.json / paper_ledger.jsonl 与 8788 GET /api/state；
  - 绝不调用任何大模型，不产生任何 token 开销；
  - 绝不下单，绝不触碰 8787 实盘与 8788 state.json。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("web.watch_monitor")

SIM_STATE_URL = "http://127.0.0.1:8788/api/state"
HTTP_TIMEOUT_SEC = 8.0
LEDGER_LIMIT = 8


def champion_view(state: dict | None) -> dict:
    """从 evolve_state.json 提取冠军摘要。"""
    state = state if isinstance(state, dict) else {}
    ch = state.get("champion") if isinstance(state.get("champion"), dict) else {}
    gene = ch.get("gene") if isinstance(ch.get("gene"), dict) else {}
    metrics = ch.get("metrics") if isinstance(ch.get("metrics"), dict) else {}
    valid = ch.get("valid") if isinstance(ch.get("valid"), dict) else {}
    vm = valid.get("metrics") if isinstance(valid.get("metrics"), dict) else {}
    return {
        "name": str(gene.get("name") or ""),
        "generation": ch.get("generation"),
        "fitness": ch.get("fitness"),
        "train_trades": int(metrics.get("trades") or 0),
        "valid_trades": int(vm.get("trades") or 0),
        "valid_gate": {
            "passed": bool(ch.get("valid_passed", False)),
            "reason": str(ch.get("valid_reason") or "") if ch else "暂无冠军",
        },
    }


def sim_positions_view(payload: dict | None) -> list[dict]:
    """从 8788 GET /api/state 提取真实 api-sim 持仓（只读）。"""
    payload = payload if isinstance(payload, dict) else {}
    out: list[dict] = []
    for raw in payload.get("positions") or []:
        if not isinstance(raw, dict):
            continue
        side = str(raw.get("position_side") or raw.get("side") or "").lower()
        try:
            qty = float(raw.get("qty") or 0.0)
            entry = float(raw.get("entry") or 0.0)
            mark = float(raw.get("mark") or raw.get("mark_price") or 0.0)
            up = raw.get("unrealized")
            unrealized = float(up) if up is not None else 0.0
        except (TypeError, ValueError):
            continue
        if not unrealized and entry and mark:
            unrealized = ((mark - entry) if side == "long" else (entry - mark)) * qty
        out.append({
            "symbol": str(raw.get("symbol") or ""),
            "side": side,
            "entry": round(entry, 6),
            "qty": round(qty, 6),
            "mark": round(mark, 6),
            "unrealized": round(unrealized, 4),
            "leverage": raw.get("leverage"),
        })
    return out


def paper_ledger_view(records: list[dict] | None, limit: int = LEDGER_LIMIT) -> list[dict]:
    """压缩 paper_ledger 最近 N 条，供时间线只读展示。"""
    items = [r for r in (records or []) if isinstance(r, dict)][-max(1, limit):]
    out: list[dict] = []
    for rec in items:
        broker = rec.get("broker") if isinstance(rec.get("broker"), dict) else {}
        orders = broker.get("orders") if isinstance(broker.get("orders"), list) else []
        actions = []
        for o in orders:
            if isinstance(o, dict):
                actions.append({
                    "action": str(o.get("action") or ""),
                    "qty": o.get("qty"),
                    "price": o.get("price"),
                    "side": o.get("side"),
                })
        out.append({
            "ts": rec.get("ts"),
            "generation": rec.get("generation"),
            "gene": rec.get("gene"),
            "equity": rec.get("equity"),
            "return_pct": rec.get("return_pct"),
            "n_trades": rec.get("n_trades"),
            "win_rate_pct": rec.get("win_rate_pct"),
            "actions": actions,
            "eligible": bool(broker.get("eligible", False)),
        })
    return out


def build_payload(state: dict | None, ledger: list[dict] | None,
                  sim: dict | None, *, sim_error: str = "") -> dict:
    return {
        "ok": True,
        "ts": int(time.time()),
        "llm_free": True,
        "champion": champion_view(state),
        "sim_positions": sim_positions_view(sim),
        "paper_ledger": paper_ledger_view(ledger),
        "sim_error": str(sim_error or ""),
    }


def fetch_sim_state(url: str = SIM_STATE_URL) -> tuple[dict, str]:
    """GET 8788 只读快照；失败返回空 dict + 简短原因，绝不影响页面。"""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
        return (doc if isinstance(doc, dict) else {}), ""
    except Exception as exc:  # noqa: BLE001 - 只读展示失败降级
        return {}, f"{type(exc).__name__}: {str(exc)[:120]}"


def read_monitor(workdir: str | Path, url: str = SIM_STATE_URL) -> dict:
    """从磁盘 + 8788 只读接口聚合看盘联动数据（供后端线程池调用）。"""
    from evolve import store as ES

    wd = Path(workdir)
    try:
        state = ES.load_state(wd)
    except Exception as exc:  # noqa: BLE001
        state = {}
        log.warning("读取 evolve_state 失败：%s", exc)
    try:
        ledger = ES.load_paper(wd, limit=LEDGER_LIMIT)
    except Exception as exc:  # noqa: BLE001
        ledger = []
        log.warning("读取 paper_ledger 失败：%s", exc)
    sim, err = fetch_sim_state(url)
    return build_payload(state, ledger, sim, sim_error=err)
