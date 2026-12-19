# -*- coding: utf-8 -*-
"""看盘页联动数据源（8777 冠军 + 8788 模拟盘持仓 + paper 账本）。

硬性约束：
  - 读路径全部只读：本地 evolve_state.json / paper_ledger.jsonl，8788 GET /api/state，
    以及 8787 GET /api/state（只读状态快照，供看盘页展示实盘策略开关状态）；
  - 绝不调用任何大模型，不产生任何 token 开销；
  - 写操作仅两处，均须经浏览器二次确认：
    * market_close()：向 8788 下发 close_all（broker.reduceOnly，dry_run 下拒绝）；
    * live_toggle()：向 8787 下发 enable_strategy / disable_strategy（仅策略总开关，
      绝不修改 dry_run、风控阈值、state.json）。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("web.watch_monitor")

SIM_STATE_URL = "http://127.0.0.1:8788/api/state"
SIM_COMMAND_URL = "http://127.0.0.1:8788/api/command"  # 写路径：市价全平（需二次确认）
# 8787 实盘：只读 GET /api/state + 仅 enable_strategy/disable_strategy 写。
# 默认回环地址，可用环境变量覆盖（便于非标准部署），但绝不覆盖为 8788/8777。
LIVE_BASE_URL = os.environ.get("WATCH_LIVE_BASE_URL", "http://127.0.0.1:8787").rstrip("/")
LIVE_STATE_URL = LIVE_BASE_URL + "/api/state"
LIVE_COMMAND_URL = LIVE_BASE_URL + "/api/command"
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
    meta = position_meta_view(payload)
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
        sym = str(raw.get("symbol") or "")
        row = {
            "symbol": sym,
            "side": side,
            "entry": round(entry, 6),
            "qty": round(qty, 6),
            "mark": round(mark, 6),
            "unrealized": round(unrealized, 4),
            "leverage": raw.get("leverage"),
        }
        # 合并第1批只读展示字段（按 symbol 匹配），缺失不影响原有字段
        row.update(meta.get(sym, {}))
        out.append(row)
    return out


def ai_usage_view(payload: dict | None) -> dict:
    """透传第1批的 AI 累计成本（8788 顶层 ai_usage），仅供展示，不写不调用。"""
    payload = payload if isinstance(payload, dict) else {}
    u = payload.get("ai_usage")
    if not isinstance(u, dict):
        u = {}
    keys = ("calls_count", "prompt_tokens", "completion_tokens",
            "total_tokens", "estimated_cost_usd", "last_call_at")
    return {k: u.get(k) for k in keys}


def position_meta_view(payload: dict | None) -> dict:
    """从 slots[].position 提取四级状态 + TP1 净保本保护标识，按 symbol 归并。

    这些是第1批新增的只读展示字段；未开启开关时字段缺失，前端按空态处理。
    """
    payload = payload if isinstance(payload, dict) else {}
    out: dict[str, dict] = {}
    for slot in payload.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        rec = slot.get("position")
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("symbol") or "")
        if not sym:
            continue
        meta: dict[str, Any] = {}
        ps = rec.get("position_state")
        if isinstance(ps, dict):
            meta["position_state"] = {
                "level": ps.get("level"),
                "action": ps.get("action"),
                "score": ps.get("score"),
                "reason": ps.get("reason"),
            }
        tb = rec.get("tp1_net_breakeven")
        if isinstance(tb, dict):
            net = tb.get("expected_net_usdt")
            meta["tp1"] = {
                "weex_sl_verified": bool(tb.get("weex_sl_verified", False)),
                "be_price": tb.get("be_price"),
                "expected_net_usdt": net,
            }
        if meta:
            out[sym] = meta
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


def ai_review_view(payload: dict | None) -> dict:
    """透传 8788 的收盘复核正文（仅展示，不写不调用）。

    8788 顶层 ai_review 已由引擎侧做安全白名单；这里再过滤一次，
    缺字段不下发，前端按空态处理。
    """
    payload = payload if isinstance(payload, dict) else {}
    raw = payload.get("ai_review")
    if not isinstance(raw, dict):
        return {}
    keys = ("model", "provider", "summary", "text", "ok", "bar_ts")
    return {k: raw[k] for k in keys if k in raw}


def live_status_view(payload: dict | None, *, online: bool = True, error: str = "") -> dict:
    """从 8787 GET /api/state 提取只读策略开关状态（白名单，缺字段返回 null）。

    8787 跑旧代码时 position_state_enabled / tp1_net_breakeven_enabled / ai_usage
    字段缺失 → 如实返回 null，不伪造。断连时 online=False 并带 error，前端禁用按钮。
    """
    payload = payload if isinstance(payload, dict) else {}
    breaker = payload.get("breaker") if isinstance(payload.get("breaker"), dict) else {}
    tripped = breaker.get("tripped") if "tripped" in breaker else payload.get("breaker_tripped")
    slots = [s for s in (payload.get("slots") or []) if isinstance(s, dict)]
    return {
        "online": bool(online),
        "strategy_enabled": payload.get("strategy_enabled"),
        "dry_run": payload.get("dry_run"),
        "breaker_tripped": (bool(tripped) if tripped is not None else None),
        "positions_count": len(payload.get("positions") or []),
        "position_state_enabled": payload.get("position_state_enabled"),
        "tp1_net_breakeven_enabled": payload.get("tp1_net_breakeven_enabled"),
        "ai_usage": payload.get("ai_usage"),
        "error": str(error or ""),
    }


def fetch_live_state(url: str = LIVE_STATE_URL) -> tuple[dict, str]:
    """GET 8787 /api/state（只读）；失败返回空 dict + 简短原因，绝不影响 8788 监控。"""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
        return (doc if isinstance(doc, dict) else {}), ""
    except Exception as exc:  # noqa: BLE001 - 只读展示失败降级
        return {}, f"{type(exc).__name__}: {str(exc)[:120]}"


def live_toggle(enabled: bool, url: str = LIVE_COMMAND_URL) -> dict:
    """向 8787 /api/command 下发 enable_strategy / disable_strategy（唯一实盘写操作）。

    安全红线：
      - 仅这两个指令；绝不碰 dry_run / 风控阈值 / state.json；
      - 需浏览器二次确认后才由 server 层调用；回环免 token（引擎 _auth_ok 恒 True）。
    8787 是异步队列指令：受理返回 ok=True 表示下个 tick 执行，实际状态以 /api/state 为准。
    """
    cmd = "enable_strategy" if enabled else "disable_strategy"
    try:
        body = json.dumps({"cmd": cmd, "confirmed": True}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
        return doc if isinstance(doc, dict) else {"ok": False, "error": "响应格式异常"}
    except Exception as exc:  # noqa: BLE001 - 如实回传，不吞异常
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def trade_stats_view(payload: dict | None) -> dict:
    """透传 8788 的 trade_stats（真实聚合）；字段白名单，缺字段不下发。"""
    payload = payload if isinstance(payload, dict) else {}
    raw = payload.get("trade_stats")
    if not isinstance(raw, dict):
        return {}
    keys = (
        "execution", "close_reasons", "by_side",
        "orders_placed", "orders_filled", "orders_cancelled", "orders_unfilled",
        "orders_invalidated", "close_reverse_n", "close_reverse_pnl",
        "close_timeout_n", "close_timeout_pnl", "close_stop_n", "close_stop_pnl",
        "long_n", "long_winrate", "long_avg_pnl",
        "short_n", "short_winrate", "short_avg_pnl",
    )
    return {k: raw[k] for k in keys if k in raw}


def market_close(url: str = SIM_COMMAND_URL) -> dict:
    """向 8788 下发 close_all 市价全平（唯一写操作；须经浏览器二次确认后调用）。

    8788 /api/command 的 close_all 走 broker.close_position(reduce_only=True)，
    dry_run 为真时 8788 会拒绝执行；回环调用免 token（服务端 _is_loopback）。
    绝不碰 8787 实盘，绝不直接写 state.json。
    """
    try:
        body = json.dumps({"cmd": "close_all", "confirmed": True}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            doc = json.loads(resp.read().decode("utf-8", "replace"))
        return doc if isinstance(doc, dict) else {"ok": False, "error": "响应格式异常"}
    except Exception as exc:  # noqa: BLE001 - 平仓失败要如实回传，不吞异常
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def build_payload(state: dict | None, ledger: list[dict] | None,
                  sim: dict | None, *, sim_error: str = "",
                  live: dict | None = None, live_error: str = "") -> dict:
    _live = live if isinstance(live, dict) else {}
    return {
        "ok": True,
        "ts": int(time.time()),
        "llm_free": True,
        "champion": champion_view(state),
        "sim_positions": sim_positions_view(sim),
        "paper_ledger": paper_ledger_view(ledger),
        "sim_error": str(sim_error or ""),
        "ai_usage": ai_usage_view(sim),
        "ai_review": ai_review_view(sim),
        "bar_review_last_ts": (sim or {}).get("bar_review_last_ts"),
        "position_state_enabled": bool((sim or {}).get("position_state_enabled", False)),
        # 执行概览 / 平仓方式 / 按方向统计：8788 快照的 trade_stats（真实聚合）透传。
        # 字段白名单；未开启/缺字段时为空 dict → 前端显示空态，不伪造数据。
        "trade_stats": trade_stats_view(sim),
        # 8787 实盘策略开关状态（只读快照）；与 8788 模拟盘监控相互独立，断连降级不影响对方。
        "live_status": live_status_view(
            _live, online=(not bool(live_error)), error=live_error
        ),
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


def read_monitor(workdir: str | Path, url: str = SIM_STATE_URL,
                 live_url: str = LIVE_STATE_URL) -> dict:
    """从磁盘 + 8788/8787 只读接口聚合看盘联动数据（供后端线程池调用）。

    8787 拉取失败只影响 live_status.online，不影响 8788 模拟盘监控主流程。
    """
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
    live, live_err = fetch_live_state(live_url)
    return build_payload(state, ledger, sim, sim_error=err, live=live, live_error=live_err)
