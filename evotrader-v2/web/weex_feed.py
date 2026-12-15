"""WEEX 合约公开 K 线数据源，供看盘页 /watch 使用。

复用 evolve/market.fetch_weex_klines（无 Key、无签名），返回与 binance_feed
一致的 (pd.DataFrame, forming) 接口，让 live.py 无感接入。
"""
from __future__ import annotations

import time
import pandas as pd

from .binance_feed import FeedError  # noqa: F401  复用异常类型

# WEEX 支持的周期与预设合约（USDT 本位永续）
WEEX_INTERVALS = frozenset({"1m", "5m", "15m", "30m", "1h", "4h",
                            "12h", "1d", "1w"})
PRESETS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]

# 供 heat.py 复用：WEEX 合约公开行情前缀（无 Key 无签名）
API_PREFIX = "/capi/v3/market"


def _get(path: str, params: dict):
    """GET WEEX 合约公开接口（heat.py 的挂单/成交量分布用）。

    与 K 线同链路：直连失败用 DNS 种子重试。返回 dict（如 {"asks":[...],"bids":[...]}）。
    WEEX depth 的 limit 只接受 200，其余值（50/100/500/1000）都返回 400，这里强制钳到 200。
    """
    m = _market()
    from pathlib import Path
    import os as _os
    base = str(_os.environ.get("WEEX_BASE_URL") or "https://api-contract.weex.com").rstrip("/")
    seed = _seed_ips()
    host = "api-contract.weex.com"
    url = base + path
    p = dict(params or {})
    if path.rstrip("/").endswith("/depth") and p.get("limit") is not None:
        p["limit"] = 200
    try:
        return m._http_get_json(url, p, 15.0,
                                seed_host=host, seed_ips=seed)
    except Exception as exc:  # noqa: BLE001
        raise FeedError(f"WEEX {path} 获取失败：{exc}") from exc

# 延迟导入，避免看盘引擎因缺少 evolve 包而整体不可用
def _market():
    from evolve import market as M
    return M


def normalize_symbol(symbol: str) -> str | None:
    m = _market()
    try:
        s = m._norm_weex_symbol(symbol)
    except Exception:
        s = "".join(ch for ch in str(symbol or "").upper() if ch.isalnum())
    return s or None


_SEED_CACHE: list[str] | None | object = None   # None=未初始化, list=已读, object=失败


def _seed_ips() -> list[str] | None:
    """从控制台 config 读 WEEX 合约域名的 DNS 种子 IP（服务器 IPv4 常被墙）。

    优先环境变量 EVOLVE_CONSOLE_CONFIG，再回退固定路径（服务同机），结果缓存。
    """
    global _SEED_CACHE
    if _SEED_CACHE is not None:
        return _SEED_CACHE if isinstance(_SEED_CACHE, list) else None
    candidates = []
    _os = __import__("os")
    cfg = _os.environ.get("EVOLVE_CONSOLE_CONFIG", "")
    if cfg:
        candidates.append(cfg)
    candidates.append("/etc/trade-agent/config-sim.yaml")
    for path in candidates:
        try:
            from pathlib import Path
            import yaml
            p = Path(path)
            if not p.exists():
                continue
            d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            seed = ((d.get("exchange") or {}).get("dns_seed") or {})                 .get("api-contract.weex.com")
            if isinstance(seed, list):
                out = [str(x) for x in seed if str(x).strip()]
                if out:
                    _SEED_CACHE = out
                    return out
        except Exception:
            continue
    # 不缓存失败：config 可能因时序未就绪，下次重读。
    return None


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict | None]:
    """返回 (已收盘 K 线 DataFrame, 正在走的那根 dict 或 None)。time=开盘UTC秒。"""
    m = _market()
    interval = str(interval or "").strip()
    if interval not in WEEX_INTERVALS:
        raise FeedError(f"WEEX 不支持周期 {interval!r}")
    sym = normalize_symbol(symbol)
    if not sym:
        raise FeedError(f"WEEX 非法标的 {symbol!r}")
    seed = _seed_ips()
    want = min(int(limit) + 2, 1000)
    bars = []
    last_exc = None
    # WEEX 出网不稳定（服务器 IPv4 常被墙），冷启动常只成功部分：
    # 逐次等待并重试，直到拿到足够根数或次数用尽。
    import time as _time
    min_ok = max(50, min(want - 1, 200))
    for attempt in range(5):
        try:
            bars = m.fetch_weex_klines(sym, interval, want, seed_ips=seed)
            if len(bars) >= min_ok:
                break
            last_exc = None
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        if attempt < 4:
            _time.sleep(1.5 * (attempt + 1))
    if not bars:
        raise FeedError(f"WEEX 行情获取失败：{last_exc or '无数据'}")
    # fetch_weex_klines 只返回已收盘 bar，无 forming；forming 取最后一根近似
    forming = None
    now_ms = int(time.time() * 1000)
    step_ms = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600,
               "4h": 14400, "12h": 43200, "1d": 86400, "1w": 604800}.get(interval, 900) * 1000
    rows = []
    for b in bars[-limit:]:
        close_ms = (int(b["t"]) + step_ms) * 1000
        rows.append({"time": int(b["t"]), "open": float(b["o"]), "high": float(b["h"]),
                     "low": float(b["l"]), "close": float(b["c"]),
                     "tick_volume": float(b.get("v", 0) or 0)})
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "tick_volume"])
    return df, forming


def price(symbol: str) -> float:
    """WEEX 最新价：取最近一根收盘价（无 Key 无法走 ticker 私有接口）。"""
    df, _ = klines(symbol, "15m", 1)
    if df.empty:
        raise FeedError(f"WEEX 无最新价：{symbol}")
    return float(df.iloc[-1]["close"])


def open_interest(symbol: str) -> dict | None:
    """WEEX 当前合约持仓量（订单流辅助用）。

    GET /capi/v3/market/openInterest?symbol=BTCUSDT → {"openInterest": "...", "time": ...}
    只取当前值，WEEX 无历史/多空比接口（币安专属）。
    """
    m = _market()
    sym = normalize_symbol(symbol)
    if not sym:
        return None
    try:
        raw = m._http_get_json(
            "https://api-contract.weex.com/capi/v3/market/openInterest",
            {"symbol": sym}, 15.0,
            seed_host="api-contract.weex.com", seed_ips=_seed_ips())
        data = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(data, dict):
            data = raw if isinstance(raw, dict) else {}
        oi = data.get("openInterest")
        if oi is None:
            return None
        return {"oi": float(oi), "time_ms": int(data.get("time") or 0)}
    except Exception:  # noqa: BLE001
        return None
