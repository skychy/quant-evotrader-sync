"""币安只读现货行情：默认直连官方公共市场数据端点，不读取系统代理。"""
from __future__ import annotations

import os

import httpx

from microstructure.symbols import SPOT_PRESETS
from .binance_feed import FeedError, decode_klines

PRESETS = list(SPOT_PRESETS)
API_PREFIX = "/api/v3"
KLINE_LIMIT = 1000
DEPTH_LIMIT = 500
_DEFAULT_BASES = (
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api-gcp.binance.com",
    "https://api1.binance.com",
)
_client = httpx.Client(timeout=httpx.Timeout(8, connect=4), trust_env=False)
_active_base = None


def _get(path: str, params: dict):
    global _active_base
    override = os.environ.get("BINANCE_API_BASE", "").strip().rstrip("/")
    bases = tuple(dict.fromkeys(([override] if override else []) + list(_DEFAULT_BASES)))
    # 成功的端点继续用，避免每次轮询重复等待不可达的域名。
    ordered = list(dict.fromkeys(([override] if override else []) +
                                 ([_active_base] if _active_base in bases else []) + list(bases)))
    last = "无可用端点"
    for base in ordered:
        try:
            response = _client.get(base + path, params=params)
        except httpx.HTTPError as exc:
            last = type(exc).__name__
            continue
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                last = "响应不是 JSON"
                continue
            _active_base = base
            return data
        last = f"HTTP {response.status_code}"
        if response.status_code in (418, 429):
            raise FeedError(f"币安现货接口限流（{last}）")
        if response.status_code == 400:
            raise FeedError(f"币安现货拒绝了请求（{last}）")
    raise FeedError(f"币安现货公共行情端点不可用（{last}）")


def klines(symbol: str, interval: str, limit: int):
    raw = _get(API_PREFIX + "/klines", {"symbol": symbol, "interval": interval,
                                       "limit": min(limit + 1, KLINE_LIMIT)})
    return decode_klines(raw, limit)


def price(symbol: str) -> float:
    data = _get(API_PREFIX + "/ticker/price", {"symbol": symbol})
    return float(data["price"])
