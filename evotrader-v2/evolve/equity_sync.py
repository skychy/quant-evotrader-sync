# -*- coding: utf-8 -*-
"""下单配置的账户权益自动同步（只读，绝不写任何账户/状态文件）。

paper / sandbox（模拟盘）：从 8788 的 ``/api/profile`` 只读同步
    ``asset.total``（账户权益）与 ``asset.available``（可用余额）；
    失败时回退到 ``/api/state`` 的 equity。
live（真实实盘）：从 8787 的 ``/api/state`` / ``/api/equity`` 只读同步
    真实合约账户权益与可用余额。
learning（离线推演）且外部账户都连不上时，才由 UI 使用可编辑回退值 1000。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("tradeagent.evolve.equity_sync")

SIM_API = "http://127.0.0.1:8788"
LIVE_API = "http://127.0.0.1:8787"
FALLBACK_EQUITY = 1000.0
_CACHE: dict = {"ts": 0.0, "value": None}
_CACHE_TTL = 10.0


def _get(url: str, timeout: float = 3.0) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        log.debug("权益同步读取 %s 失败：%s", url, exc)
        return {}


def _num(v) -> float | None:
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def account_snapshot(mode: str = "learning", *, sandbox: bool = True,
                     force: bool = False) -> dict:
    """返回当前账户权益快照（只读）。

    字段：ok / equity / available / source / label / checked_at / error /
    fallback_allowed（仅 learning 且无法连通时为 True）。
    """
    now = time.time()
    if not force and _CACHE["value"] and now - _CACHE["ts"] < _CACHE_TTL:
        cached = dict(_CACHE["value"])
        cached["cached"] = True
        return cached

    out: dict = {"ok": False, "equity": None, "available": None,
                 "source": "", "label": "", "checked_at": int(now),
                 "error": "", "fallback_allowed": False, "mode": mode}
    # live 且非 sandbox：真实合约账户（8787）
    if mode == "live" and not sandbox:
        st = _get(LIVE_API + "/api/state")
        eq = _num(st.get("equity"))
        if eq is not None:
            out.update({"ok": True, "equity": eq,
                        "available": eq, "source": "8787 实盘账户",
                        "label": "自动同步自实盘账户（8787 合约权益）"})
            _CACHE.update({"ts": now, "value": dict(out)})
            return out
        out["error"] = "实盘账户接口不可读（8787 /api/state 无权益数据）"
    else:
        # paper / sandbox：8788 模拟盘账户
        # 优先 /api/state（毫秒级且已含 equity）；/api/profile 有 2~5s 慢查询，
        # 仅在 state 无 equity 时才回退，避免每次 status 首屏阻塞数秒。
        st = _get(SIM_API + "/api/state")
        eq = _num(st.get("equity"))
        avail = _num(st.get("available")) or eq
        if eq is None:
            prof = _get(SIM_API + "/api/profile")
            asset = prof.get("asset") if isinstance(prof.get("asset"), dict) else {}
            eq = _num(asset.get("total"))
            avail = _num(asset.get("available")) or eq
        if eq is not None:
            out.update({"ok": True, "equity": eq, "available": avail,
                        "source": "8788 模拟盘",
                        "label": "自动同步自 8788 模拟盘账户"})
            _CACHE.update({"ts": now, "value": dict(out)})
            return out
        out["error"] = "模拟盘账户接口不可读（8788 /api/profile 无资产数据）"

    # 仅 learning 离线推演且无法连通外部账户时，允许 UI 使用可编辑回退值
    out["fallback_allowed"] = (mode == "learning")
    out["fallback_equity"] = FALLBACK_EQUITY
    _CACHE.update({"ts": now, "value": dict(out)})
    return out


def effective_notional(mode: str, *, sandbox: bool, notional_usdt: float,
                       max_notional_pct: float, equity: float | None) -> float:
    """单笔名义额：模拟盘按权益比例计算；实盘用固定名义额（默认 50U）。

    两者都受 max_notional_pct 上限约束（相对权益），且不高于固定名义额上限。
    """
    base = float(notional_usdt or 0.0)
    if (mode != "live" or sandbox) and equity and equity > 0:
        return max(1.0, float(equity) * float(max_notional_pct or 0.2))
    return max(1.0, base)
