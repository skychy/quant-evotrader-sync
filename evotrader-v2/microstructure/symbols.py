"""币安 USDT 品种的显式参考映射，不代表实时可交易状态。"""

SPOT_PRESETS = ("XAUTUSDT", "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "PAXGUSDT")
_OPTIONS = {base + "USDT": base for base in ("BTC", "ETH", "BNB", "SOL", "XRP", "DOGE", "XAU", "XAG")}


def resolve(symbol: str) -> dict:
    """不把黄金代币、经纪商黄金或其他未知标的自动映射到 XAU。"""
    name = symbol.strip().upper()
    return {"symbol": name, "futures": name if name in _OPTIONS else None,
            "options": _OPTIONS.get(name)}
