# -*- coding: utf-8 -*-
"""控制台只读聚合。

页面不直接请求控制台 API：令牌只在服务端环境变量（默认 AGENT_API_TOKEN），
浏览器拿不到；控制台不可达时逐项降级，页面仍能显示进化模块自身数据。

只读：固定 GET 五个现有接口，不转发任意 URL/查询，不调用任何写接口。
"""
from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

LINKS = {
    "positions": "/positions",
    "trades": "/trades",
    "pnl": "/pnl",
    "risk": "/risk",
    "profile": "/profile",
}

_ENDPOINTS = {
    "state": "/api/state",
    "pnl": "/api/pnl",
    "trades": "/api/trades?limit=50",
    "risk_budget": "/api/risk/budget",
    "risk_rules": "/api/risk/rules",
}


class ConsoleError(RuntimeError):
    pass


def _pick(doc: dict, keys: tuple[str, ...]) -> dict:
    return {key: doc.get(key) for key in keys if key in doc}


def _pct_points(value, digits: int = 2):
    """把控制台接口的比例值（0.04）换算成页面用的百分比数值（4.0）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value) * 100.0, digits)
    return None


def _gate_text(gate):
    """把 entry_gate 对象/字符串压成一句页面可读文案。"""
    if gate is None:
        return ""
    if isinstance(gate, str):
        return gate.strip()
    if isinstance(gate, bool):
        return "可开仓" if gate else "拦截"
    if not isinstance(gate, dict):
        return ""
    if not gate:
        return ""
    if gate.get("can_open") is True:
        return "可开仓"
    labels: list[str] = []
    for item in gate.get("blocked") or []:
        if isinstance(item, dict):
            label = item.get("label") or item.get("reason")
        else:
            label = item
        if label:
            labels.append(str(label))
    return "拦截：" + "、".join(labels) if labels else "拦截"


def _positions(rows) -> list[dict]:
    out: list[dict] = []
    for row in (rows or [])[:20]:
        if not isinstance(row, dict):
            continue
        out.append(_pick(row, ("symbol", "side", "qty", "entry", "mark",
                               "unrealized", "liq_price", "leverage")))
    return out


class ConsoleClient:
    def __init__(self, base_url: str = "", token: str = "",
                 timeout_sec: float = 10.0, cache_sec: float = 3.0):
        self.base_url = str(base_url or "").rstrip("/")
        if self.base_url:
            parsed = urllib.parse.urlparse(self.base_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ConsoleError("console.base_url 必须是 http(s)://host:port")
        self.token = str(token or "")
        self.timeout_sec = max(0.5, float(timeout_sec or 4.0))
        self.cache_sec = max(0.0, float(cache_sec or 0.0))
        self._lock = threading.Lock()
        self._cache: dict | None = None
        self._cache_at = 0.0

    def _url(self, path: str) -> str:
        base = self.base_url or "http://127.0.0.1:8788"
        return base + path

    def _get(self, path: str) -> dict:
        headers = {"Accept": "application/json",
                   "User-Agent": "tradeagent-evolve/1.0"}
        if self.token:
            headers["X-Agent-Token"] = self.token
        req = urllib.request.Request(self._url(path), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise ConsoleError(f"HTTP {exc.code}") from exc
        except (BrokenPipeError, ConnectionResetError, TimeoutError,
                urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            # 控制台慢响应/提前断开/超时统一降级为 ConsoleError：
            # 不向上抛，由 _fetch_all 记入 errors，页面仍展示 evolve 自身数据。
            raise ConsoleError(
                f"连接失败（{type(exc).__name__}）：{exc}") from exc
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConsoleError("返回不是 JSON") from exc
        if not isinstance(doc, dict):
            raise ConsoleError("返回结构不是对象")
        return doc

    def _fetch_all(self) -> tuple[dict[str, dict], dict[str, str]]:
        data: dict[str, dict] = {}
        errors: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=len(_ENDPOINTS)) as pool:
            futures = {pool.submit(self._get, path): key
                       for key, path in _ENDPOINTS.items()}
            for fut in as_completed(futures):
                key = futures[fut]
                try:
                    data[key] = fut.result()
                except ConsoleError as exc:
                    errors[key] = str(exc)[:160]
                except Exception as exc:  # noqa: BLE001
                    errors[key] = f"{type(exc).__name__}: {exc}"[:160]
        return data, errors

    def overview(self) -> dict:
        now = time.time()
        with self._lock:
            if self._cache is not None and now - self._cache_at < self.cache_sec:
                out = dict(self._cache)
                out["cached"] = True
                out["age_sec"] = round(now - self._cache_at, 1)
                return out

        data, errors = self._fetch_all()
        state = data.get("state") or {}
        pnl = data.get("pnl") or {}
        trades = data.get("trades") or {}
        budget = data.get("risk_budget") or {}
        rules = data.get("risk_rules") or {}

        state_view = _pick(state, (
            "symbol", "dry_run", "data_source", "degraded", "strategy_enabled",
            "equity", "day_start_equity", "peak_equity", "breaker",
            "limits", "uptime_sec",
        ))
        state_view["positions"] = _positions(state.get("positions"))
        state_view["slots"] = [
            _pick(s, ("id", "symbol", "strategy", "timeframe", "enabled"))
            for s in (state.get("slots") or [])[:8] if isinstance(s, dict)
        ]

        pnl_view = _pick(pnl, ("ok", "total", "realized", "unrealized", "pct",
                               "equity", "day_start_equity", "cached",
                               "age_sec", "error"))
        pnl_pct_points = _pct_points(pnl.get("pct"))
        if pnl_pct_points is not None:
            pnl_view["pct_points"] = pnl_pct_points
        stats_src = trades.get("stats") or {}
        stats_view = _pick(stats_src, (
            "count", "wins", "losses", "win_rate", "net", "gross_profit",
            "gross_loss", "avg_win", "avg_loss", "max_win", "max_loss",
            "day_net", "day_tag", "net_positive"))
        if "count" not in stats_view:
            count = stats_src.get("trades")
            if not isinstance(count, (int, float)):
                wins = stats_src.get("wins")
                losses = stats_src.get("losses")
                if isinstance(wins, (int, float)) or isinstance(losses, (int, float)):
                    count = (wins or 0) + (losses or 0)
            if isinstance(count, (int, float)):
                stats_view["count"] = count
        win_rate_pct = _pct_points(stats_src.get("win_rate"))
        if win_rate_pct is not None:
            stats_view["win_rate_pct"] = win_rate_pct
        trade_view = {
            "stats": stats_view,
            "recent": [
                _pick(t, ("slot", "symbol", "side", "qty", "entry", "exit",
                          "net", "win", "reason_label", "source_label",
                          "closed_at", "opened_at", "hold_sec"))
                for t in (trades.get("trades") or [])[:30] if isinstance(t, dict)
            ],
            "open_positions": len(trades.get("open_positions") or []),
        }
        budget_view = _pick(budget, ("ok", "amount", "pct", "equity",
                                     "overridden", "max_pct", "error"))
        budget_pct_points = _pct_points(budget.get("pct"))
        if budget_pct_points is not None:
            budget_view["pct_points"] = budget_pct_points
        rules_view = _pick(rules, ("ok", "master_switch", "entry_gate", "env",
                                   "sim_risk_bypass", "risk_effective",
                                   "auto_close_enabled", "error"))
        if rules:
            gate_text = _gate_text(rules.get("entry_gate"))
            if gate_text:
                rules_view["entry_gate_text"] = gate_text
            rules_view["rules"] = [
                _pick(r, ("key", "name", "value", "unit", "enabled"))
                for r in (rules.get("rules") or []) if isinstance(r, dict)
            ]

        out = {
            "ok": not errors,
            "degraded": bool(errors),
            "errors": errors,
            "base_url": self.base_url or "http://127.0.0.1:8788",
            "has_token": bool(self.token),
            "ts": int(now),
            "links": LINKS,
            "state": state_view,
            "pnl": pnl_view,
            "trades": trade_view,
            "risk_budget": budget_view,
            "risk_rules": rules_view,
        }
        with self._lock:
            self._cache = out
            self._cache_at = now
        result = dict(out)
        result["cached"] = False
        result["age_sec"] = 0.0
        return result

    def clear_cache(self) -> None:
        with self._lock:
            self._cache = None
            self._cache_at = 0.0
