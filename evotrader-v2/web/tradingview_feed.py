"""TradingView 只读行情，沿用 PA_Agent 的匿名 tvDatafeed 和逐请求关闭 WebSocket。"""
from __future__ import annotations

import re
import time

import pandas as pd

from sim.config import TF_SECONDS
import threading

_client_lock = threading.Lock()

PRESETS = ["OANDA:XAUUSD", "OANDA:EURUSD", "TVC:GOLD", "BINANCE:BTCUSDT", "NASDAQ:AAPL", "SSE:600519"]
_TF_MAP = {"1m": "in_1_minute", "5m": "in_5_minute", "15m": "in_15_minute",
           "30m": "in_30_minute", "1h": "in_1_hour", "2h": "in_2_hour",
           "4h": "in_4_hour", "1d": "in_daily"}
_PAIR = re.compile(r"[A-Z0-9_]{1,20}:[A-Z0-9_.!&/@+-]{1,40}")
_ALIASES = {s.split(":")[1]: s for s in PRESETS}
_COLUMNS = ["time", "open", "high", "low", "close", "tick_volume"]
_tv = None
_probe_result: tuple[float, bool] | None = None
_PROBE = ("BINANCE", "BTCUSDT", "15m")


class FeedUnavailable(RuntimeError):
    """TradingView 的请求或已知品种连通性探测失败。"""


def normalize_symbol(symbol: str) -> str | None:
    symbol = symbol.strip().upper()
    symbol = _ALIASES.get(symbol, symbol)
    if ":" not in symbol and symbol.endswith("USDT"):
        symbol = "BINANCE:" + symbol
    return symbol if _PAIR.fullmatch(symbol) else None


def _fetch(exchange: str, ticker: str, interval, n_bars: int):
    from websocket import WebSocketException

    try:
        return _tv.get_hist(symbol=ticker, exchange=exchange, interval=interval, n_bars=n_bars)
    except (OSError, WebSocketException) as exc:
        raise FeedUnavailable(f"TradingView 连接异常（{type(exc).__name__}）") from exc
    finally:
        ws = getattr(_tv, "ws", None)
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass  # 不遮盖 get_hist 的原始错误
            finally:
                _tv.ws = None


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict | None]:
    # tvDatafeed 把每次请求的套接字保存在共享客户端上，不能并发覆盖。
    with _client_lock:
        return _klines(symbol, interval, limit)


def _klines(symbol, interval, limit):
    global _tv, _probe_result
    try:
        from tvDatafeed import Interval, TvDatafeed
    except ImportError as exc:
        raise RuntimeError("未安装 tvDatafeed：pip install git+https://github.com/rongardF/tvdatafeed.git") from exc
    pair = normalize_symbol(symbol)
    if not pair:
        raise RuntimeError("请用交易所:品种格式，例如 OANDA:XAUUSD")
    exchange, ticker = pair.split(":", 1)
    if _tv is None:
        _tv = TvDatafeed()
        setattr(_tv, "_TvDatafeed__ws_timeout", 10.0)
    frame = _fetch(exchange, ticker, getattr(Interval, _TF_MAP[interval]), limit + 1)
    if frame is None or frame.empty:
        # tvDatafeed 有时会吞掉 WebSocket 错误并返回空结果。另测已知品种，区分代码错误和服务不可达。
        now = time.monotonic()
        if (exchange, ticker, interval) == _PROBE:
            _probe_result = (now, False)
        elif _probe_result is None or now - _probe_result[0] >= 30:
            probe_exchange, probe_ticker, probe_interval = _PROBE
            try:
                result = _fetch(probe_exchange, probe_ticker, getattr(Interval, _TF_MAP[probe_interval]), 2)
                _probe_result = (time.monotonic(), result is not None and not result.empty)
            except FeedUnavailable:
                _probe_result = (time.monotonic(), False)
        if not _probe_result[1]:
            raise FeedUnavailable("TradingView 连通性检测失败，未能取得测试行情")
        raise RuntimeError(f"未获取到 {pair} {interval} 的行情，请检查品种或匿名行情权限")
    _probe_result = (time.monotonic(), True)
    rows = []
    for stamp, row in frame.sort_index().iterrows():
        # 上游 tvDatafeed 用 datetime.fromtimestamp 生成主机本地的 naive datetime。
        # 转回 Python datetime 后按同一主机时区还原 epoch；有时区的值亦可直接转换。
        t = int(pd.Timestamp(stamp).to_pydatetime().timestamp())
        vol = row.get("volume", 0)
        rows.append({"time": t, **{k: float(row[k]) for k in _COLUMNS[1:5]},
                     "tick_volume": float(vol) if pd.notna(vol) else 0.0})
    forming = rows.pop() if rows[-1]["time"] + TF_SECONDS[interval] > time.time() else None
    return pd.DataFrame(rows[-limit:], columns=_COLUMNS), forming
