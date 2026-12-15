"""只读 MT5 终端行情；不连接交易接口，不要求币安模式安装 MT5。"""
from __future__ import annotations

import re
import threading
import pandas as pd

_terminal_lock = threading.Lock()

PRESETS = ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "XAGUSD"]
_TIMEFRAMES = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
               "1h": "H1", "2h": "H2", "4h": "H4", "1d": "D1"}
_COLUMNS = ["time", "open", "high", "low", "close", "tick_volume"]
_mt5 = None
_names = ()  # 仅行情线程读取终端；页面轮询使用最近一次成功读取的目录。


def _candidates(symbol, names):
    if symbol in names:
        return [symbol]
    exact = [name for name in names if name.casefold() == symbol.casefold()]
    if exact:
        return exact
    # 完整代码不可再拼后缀，避免经纪商切换后把已持仓品种映射到另一合约。
    if not re.fullmatch(r'[A-Za-z0-9]+', symbol):
        return []
    suffix = re.compile(re.escape(symbol) + r'(?:[._#-].*|[A-Za-z]+)', re.I | re.ASCII)
    return sorted(name for name in names if suffix.fullmatch(name))


def cached_symbol(symbol):
    matches = _candidates(symbol, _names)
    if len(matches) > 1:
        raise ValueError(f'MT5 品种 {symbol} 有多个匹配，请填写完整名称：' + '、'.join(matches))
    return matches[0] if matches else symbol


def presets():
    names = _names
    if not names:
        return PRESETS.copy()
    return [name for base in PRESETS for name in _candidates(base, names)] or PRESETS.copy()


def _resolve(mt5, symbol):
    global _names
    catalog = mt5.symbols_get()
    if not catalog:
        _names = ()
        if mt5.symbol_info(symbol) is not None:
            return symbol
        raise RuntimeError(f'MT5 无法读取品种列表，请检查终端登录状态：{mt5.last_error()}')
    _names = tuple(dict.fromkeys(item.name for item in catalog))
    name = cached_symbol(symbol)
    if name not in _names:
        raise RuntimeError(f'MT5 找不到品种 {symbol}，请填写经纪商终端中的完整名称（含后缀）')
    return name


def resolve(symbol):
    with _terminal_lock:
        return _resolve(_terminal(), symbol)


def _terminal():
    global _mt5, _names
    if _mt5 is not None:
        info = _mt5.terminal_info()
        if info is not None and info.connected:
            return _mt5
        _mt5.shutdown()
        _mt5 = None
        _names = ()
    try:
        import MetaTrader5 as mt5
    except ImportError as exc:
        raise RuntimeError("无法加载 MetaTrader5 Python 包，请使用启动脚本安装与当前 Python 匹配的版本") from exc
    if not mt5.initialize(timeout=3000):
        raise RuntimeError(f"MT5 终端连接失败，请打开终端并登录：{mt5.last_error()}")
    info = mt5.terminal_info()
    if info is None or not info.connected:
        mt5.shutdown()
        raise RuntimeError("MT5 终端未连接经纪商，请检查登录和网络")
    _mt5 = mt5
    return mt5


def klines(symbol: str, interval: str, limit: int) -> tuple[pd.DataFrame, dict]:
    # 初始化、断线重连及读取共享一个 MT5 终端会话。
    with _terminal_lock:
        return _klines(symbol, interval, limit)


def _klines(symbol, interval, limit):
    mt5 = _terminal()
    # 实时引擎已在开局时确定完整代码。后续读取失败不可偷偷换合约。
    if not mt5.symbol_select(symbol, True):
        raise RuntimeError(f'MT5 无法选择品种 {symbol}，请确认终端内的完整名称：{mt5.last_error()}')
    timeframe = getattr(mt5, "TIMEFRAME_" + _TIMEFRAMES[interval])
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, limit + 1)
    if rates is None or len(rates) < 2:
        raise RuntimeError(f"MT5 暂无足够行情：{symbol} {interval}（{mt5.last_error()}）")
    rows = [{"time": int(r["time"]), **{k: float(r[k]) for k in _COLUMNS[1:]}} for r in rates]
    # MT5 按旧到新返回，位置 0 的最新一根只用于显示，不交给 AI。
    return pd.DataFrame(rows[:-1], columns=_COLUMNS), rows[-1]
