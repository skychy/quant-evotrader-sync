"""
交易所 Broker 适配层 — 纯 ccxt 统一驱动 WEEX/Gate，支持现货/永续合约切换
用途：把策略的 signal（1/-1/0）转换为实盘市价单，供自动交易网站对接

依赖：pip install ccxt python-dotenv
密钥配置：见 .env.template
"""

import os
import time
import logging
from enum import Enum
from typing import Optional, Dict, List, Tuple
from dataclasses import dataclass, field

import ccxt
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


# ============================================================
# 0. WEEX DNS 污染修复（容器内复用 tradeagent.dnsfix，本地用内置种子兜底）
# ============================================================
# WEEX 域名在国内被 DNS 污染（解析成 Facebook 段 face:b00c），IP 层未封。
# 用已知 CloudFront 真实 IP + 正确 SNI 直连即可，无需代理。
# IP 会随 CloudFront 变更，容器内优先读 config.yaml 的 dns_seed。
WEEX_DNS_SEED: Dict[str, List[str]] = {
    "api-contract.weex.com": ["52.85.132.108", "52.85.132.125"],
    "api-spot.weex.com": ["18.238.96.87", "18.238.96.100", "18.238.96.40", "18.238.96.43"],
    "api-sim.weex.com": ["52.85.132.24", "52.85.132.57", "52.85.132.88", "52.85.132.43"],
    "ws-spot.weex.com": ["18.155.173.118", "18.155.173.78", "18.155.173.99"],
    "ws-contract.weex.com": ["18.238.96.114", "18.238.96.74", "18.238.96.116"],
}


def install_dns_seed():
    """
    安装 WEEX DNS 种子直连（幂等）。
    - 容器内：复用 tradeagent.dnsfix（与现有 WeexBroker 共享缓存与配置）
    - 本地/独立运行：内置 WEEX_DNS_SEED 兜底，避免 DNS 污染导致超时
    返回 True 表示已启用 DNS 直连。
    """
    try:
        # 优先复用容器内 dnsfix（读 config.yaml 的 dns_seed + data/dns_cache.json）
        from tradeagent import dnsfix  # type: ignore
        dnsfix.install(dnsfix.merge(None))  # merge(None) 读缓存；种子由 config 提供
        # 兜底再 merge 一次内置种子，防止 config 缺失
        dnsfix.install(WEEX_DNS_SEED)
        logger.info("已启用 WEEX DNS 直连（复用 tradeagent.dnsfix）")
        return True
    except ImportError:
        # 非容器环境：直接用 socket patch 兜底
        try:
            from tradeagent import dnsfix  # noqa
        except Exception:
            pass
        # 内置轻量实现
        import socket
        _orig = socket.getaddrinfo
        active = {k.lower(): v for k, v in WEEX_DNS_SEED.items()}
        if getattr(socket, "_weex_dns_patched", False):
            return True
        def _patched(host, port, *a, **kw):
            ips = active.get(str(host or "").lower())
            if not ips:
                return _orig(host, port, *a, **kw)
            last = None
            for ip in ips:
                try:
                    return _orig(ip, port, *a, **kw)
                except OSError as e:
                    last = e
            if last:
                raise last
            return _orig(host, port, *a, **kw)
        socket.getaddrinfo = _patched
        socket._weex_dns_patched = True  # type: ignore
        logger.info("已启用 WEEX DNS 直连（内置种子）")
        return True


# ============================================================
# 1. 市场类型与交易所枚举
# ============================================================
class MarketType(str, Enum):
    """市场类型：现货 / USDT 永续合约"""
    SPOT = "spot"
    SWAP = "swap"   # USDT 本位永续


class Exchange(str, Enum):
    """支持的交易所"""
    WEEX = "weex"
    GATE = "gate"


# ============================================================
# 2. Broker 配置（密钥从 .env 读取，绝不硬编码）
# ============================================================
@dataclass
class BrokerConfig:
    """Broker 配置"""
    exchange: Exchange
    market_type: MarketType
    api_key: str
    api_secret: str
    # WEEX 可选 passphrase（Gate 不需要）
    api_password: Optional[str] = None
    # 模拟盘标记（WEEX 支持 sandbox）
    sandbox: bool = False
    # 杠杆（仅永续，1-100）
    leverage: int = 1
    # 单笔下单的标的数量（如 BTC 数量，不是 USDT 数额）
    default_amount: Optional[float] = None
    # 单笔下单的 USDT 名义金额（与 default_amount 二选一，优先生效）
    notional_usdt: Optional[float] = None
    # 滑点保护：市价单价格偏离中位价的容忍度（0.01 = 1%）
    max_slippage_pct: float = 0.01
    # 重试配置
    max_retries: int = 3
    retry_delay_sec: float = 1.0

    @classmethod
    def from_env(cls, exchange: Exchange, market_type: MarketType, env_path: Optional[str] = None) -> "BrokerConfig":
        """
        从 .env 加载配置。对齐容器 tradeagent 密钥命名规范：
          WEEX  → EX_API_KEY / EX_API_SECRET / EX_PASSPHRASE
          Gate  → GATE_API_KEY / GATE_API_SECRET / GATE_PASSPHRASE
        另读全局: TRADING_MARKET_TYPE / TRADING_LEVERAGE / TRADING_NOTIONAL_USDT

        env_path: 指定 .env 文件路径（容器内为 data/.env，默认 CWD/.env）
        """
        if env_path:
            load_dotenv(env_path)
        else:
            load_dotenv()

        # 对齐容器规范：WEEX 用 EX_API_*（引擎当前交易所），Gate 用 GATE_API_*
        if exchange == Exchange.WEEX:
            api_key = os.getenv("EX_API_KEY", "") or os.getenv("WEEX_API_KEY", "")
            api_secret = os.getenv("EX_API_SECRET", "") or os.getenv("WEEX_API_SECRET", "")
            api_password = os.getenv("EX_PASSPHRASE", "") or os.getenv("WEEX_API_PASSWORD", "") or None
            sandbox = os.getenv("EX_SANDBOX", "false").lower() == "true"
        else:
            api_key = os.getenv("GATE_API_KEY", "")
            api_secret = os.getenv("GATE_API_SECRET", "")
            api_password = os.getenv("GATE_PASSPHRASE", "") or None
            sandbox = os.getenv("GATE_SANDBOX", "false").lower() == "true"

        market_str = os.getenv("TRADING_MARKET_TYPE", market_type.value)
        market_type = MarketType(market_str)
        leverage = int(os.getenv("TRADING_LEVERAGE", "1"))
        notional_usdt = float(os.getenv("TRADING_NOTIONAL_USDT", "0")) or None

        if not api_key or not api_secret:
            raise ValueError(f"{exchange.value} API key/secret 缺失，请检查 .env")

        return cls(
            exchange=exchange,
            market_type=market_type,
            api_key=api_key,
            api_secret=api_secret,
            api_password=api_password if exchange == Exchange.WEEX else None,
            sandbox=sandbox,
            leverage=leverage if market_type == MarketType.SWAP else 1,
            notional_usdt=notional_usdt,
        )


# ============================================================
# 3. CCXT Broker 基类 — 统一 WEEX/Gate 驱动
# ============================================================
class CCXTBroker:
    """
    纯 ccxt 统一 broker。
    - 现货：只做多（买入/卖出平仓）
    - 永续：多/空双向（开多/开空/平多/平空），带杠杆
    """

    def __init__(self, config: BrokerConfig):
        self.config = config
        self.exchange = self._init_exchange()
        self._market_cache: Dict[str, dict] = {}
        self._last_price_cache: Dict[str, float] = {}

    # ---------- 初始化 ----------
    def _init_exchange(self) -> ccxt.Exchange:
        """初始化 ccxt 交易所实例"""
        ex_id = self.config.exchange.value

        # WEEX 域名被 DNS 污染，加载市场前必须先装种子直连
        if self.config.exchange == Exchange.WEEX:
            install_dns_seed()

        ex_class = getattr(ccxt, ex_id)

        params = {
            "apiKey": self.config.api_key,
            "secret": self.config.api_secret,
            "enableRateLimit": True,
            "options": {
                "defaultType": self.config.market_type.value,  # 'spot' or 'swap'
            },
        }
        # WEEX 需要 password
        if self.config.api_password:
            params["password"] = self.config.api_password

        ex = ex_class(params)

        # 模拟盘
        if self.config.sandbox:
            if self.config.exchange == Exchange.WEEX:
                # ccxt weex 原生不支持 sandboxMode，用 base_url 替换：
                # 实盘 api-contract.weex.com → 模拟盘 api-sim.weex.com（与引擎 _pick_base 一致）
                self._apply_weex_sandbox(ex)
            elif ex.has.get("sandboxMode"):
                ex.set_sandbox_mode(True)

        # 加载市场元数据
        ex.load_markets()
        return ex

    def _apply_weex_sandbox(self, ex: ccxt.Exchange):
        """
        WEEX 模拟盘：只把合约端点 contract/contractPrivate 换成 api-sim，
        保留现货公共端点（public/private）不变——load_markets 用它读市场元数据，
        模拟盘不提供现货 /api/v3/coins，替换会导致 404。
        """
        urls = getattr(ex, "urls", {})
        api = urls.get("api", {})
        if isinstance(api, dict):
            for key in ("contract", "contractPrivate"):
                url = api.get(key)
                if isinstance(url, str) and "api-contract.weex.com" in url:
                    api[key] = url.replace("api-contract.weex.com", "api-sim.weex.com")
        logger.info("WEEX 合约端点已切到模拟盘 api-sim.weex.com（现货公共端点保留）")

    # ---------- 符号处理 ----------
    def _normalize_symbol(self, raw_symbol: str) -> str:
        """
        把裸代码归一化成 ccxt unified symbol。
        - 现货：BTCUSDT → BTC/USDT
        - 永续：BTCUSDT → BTC/USDT:USDT
        """
        raw = raw_symbol.upper().replace("-", "").replace("_", "")
        # 已是 ccxt unified
        if "/" in raw_symbol:
            return raw_symbol

        # 尝试从 markets 查
        for unified, market in self.exchange.markets.items():
            if market.get("id", "").upper() == raw:
                if self.config.market_type == MarketType.SWAP and market.get("swap"):
                    return unified
                if self.config.market_type == MarketType.SPOT and market.get("spot"):
                    return unified

        # fallback：按主流 quote 拆分（USDT/USDC/BUSD/BTC/ETH）
        for quote in ["USDT", "USDC", "BUSD", "BTC", "ETH"]:
            if raw.endswith(quote):
                base = raw[: -len(quote)]
                if self.config.market_type == MarketType.SWAP:
                    return f"{base}/{quote}:{quote}"
                return f"{base}/{quote}"

        raise ValueError(f"无法归一化符号: {raw_symbol}（请传 ccxt unified 如 BTC/USDT）")

    def _market(self, unified_symbol: str) -> dict:
        if unified_symbol not in self._market_cache:
            self._market_cache[unified_symbol] = self.exchange.market(unified_symbol)
        return self._market_cache[unified_symbol]

    # ---------- 行情 ----------
    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1h",
        limit: int = 500,
        since: Optional[int] = None,
    ):
        """拉 K 线，返回 ccxt 标准 OHLCV 列表 [[ts, o, h, l, c, v], ...]"""
        unified = self._normalize_symbol(symbol)
        return self.exchange.fetch_ohlcv(unified, timeframe, since=since, limit=limit)

    def fetch_last_price(self, symbol: str) -> float:
        """实时最新价（用于市价单滑点保护）"""
        unified = self._normalize_symbol(symbol)
        ticker = self.exchange.fetch_ticker(unified)
        price = ticker.get("last") or ticker.get("mark") or ticker.get("close")
        if not price:
            raise RuntimeError(f"无法获取 {unified} 最新价")
        self._last_price_cache[unified] = float(price)
        return float(price)

    # ---------- 账户 ----------
    def fetch_balance(self) -> Dict[str, float]:
        """
        查余额。现货返回 {BASE: free, USDT: free, ...}；
        永续返回 {USDT: total_margin, BTC: available_position_size, ...}。
        """
        bal = self.exchange.fetch_balance(params={"type": self.config.market_type.value})
        result = {}
        for asset, info in bal.get("total", {}).items():
            if isinstance(info, (int, float)) and info > 0:
                result[asset] = float(info)
        return result

    def fetch_positions(self, symbol: Optional[str] = None) -> List[dict]:
        """查持仓（永续有效，现货返回空）"""
        if self.config.market_type != MarketType.SWAP:
            return []
        unified = self._normalize_symbol(symbol) if symbol else None
        positions = self.exchange.fetch_positions([unified] if unified else None)
        return [
            {
                "symbol": p["symbol"],
                "side": p["side"],           # 'long' or 'short'
                "contracts": float(p["contracts"] or 0),
                "entry_price": float(p["entryPrice"] or 0),
                "mark_price": float(p["markPrice"] or 0),
                "unrealized_pnl": float(p["unrealizedPnl"] or 0),
                "leverage": float(p.get("leverage", 1)),
            }
            for p in positions
            if float(p["contracts"] or 0) != 0
        ]

    # ---------- 下单 ----------
    def _calc_amount(self, symbol: str, side: str) -> float:
        """
        计算下单数量：
        - 如果配置了 default_amount，直接用
        - 否则用 notional_usdt / 当前价 = base 数量
        - 永续做多用余额的 notional_usdt / price，做空同理
        """
        if self.config.default_amount:
            return float(self.config.default_amount)

        price = self._last_price_cache.get(self._normalize_symbol(symbol)) or self.fetch_last_price(symbol)
        if not self.config.notional_usdt:
            raise ValueError("必须配置 default_amount 或 notional_usdt")

        # 现货买入：USDT → base
        if self.config.market_type == MarketType.SPOT and side == "buy":
            usdt_balance = self.fetch_balance().get("USDT", 0)
            usable = min(self.config.notional_usdt, usdt_balance * 0.95)  # 留 5% 缓冲
            return usable / price

        # 永续：notional_usdt / price，考虑杠杆
        if self.config.market_type == MarketType.SWAP:
            margin_usdt = self.config.notional_usdt
            return (margin_usdt * self.config.leverage) / price

        # 现货卖出：直接用现有持仓（见 place_market）
        return 0.0

    def _apply_leverage(self, unified_symbol: str):
        """永续下单前设置杠杆（幂等，失败忽略）"""
        if self.config.market_type != MarketType.SWAP:
            return
        try:
            self.exchange.set_leverage(self.config.leverage, unified_symbol)
        except ccxt.ExchangeError as e:
            logger.warning(f"设置杠杆失败（可能已设置）: {e}")

    def place_market_order(
        self,
        symbol: str,
        side: str,   # 'buy' or 'sell'
        amount: Optional[float] = None,
        reduce_only: bool = False,
    ) -> Dict:
        """
        市价单。
        - 现货买入：amount 可省略，自动用 notional_usdt / price
        - 现货卖出：amount 可省略，自动平掉全部 base 持仓
        - 永续开仓：amount 必填或自动算
        - 永续平仓：reduce_only=True，自动平掉对应方向持仓
        """
        unified = self._normalize_symbol(symbol)
        market = self._market(unified)
        precision = market.get("precision", {}).get("amount", 0.0001)

        # 自动算 amount
        if amount is None:
            if self.config.market_type == MarketType.SPOT and side == "sell":
                # 平掉全部 base 持仓
                base_asset = market["base"]
                balance = self.fetch_balance().get(base_asset, 0)
                amount = balance * 0.999  # 留 0.1% 缓冲
            else:
                amount = self._calc_amount(symbol, side)

        # 精度对齐
        amount = float(self.exchange.amount_to_precision(unified, amount))
        if amount <= 0:
            raise ValueError(f"下单数量过小: {amount}")

        # 永续：设杠杆
        self._apply_leverage(unified)

        # 下单参数
        params = {}
        if self.config.market_type == MarketType.SWAP and reduce_only:
            params["reduceOnly"] = True

        logger.info(f"下单 {unified} {side.upper()} amount={amount} reduce={reduce_only}")
        order = self.exchange.create_order(
            unified, type="market", side=side, amount=amount, params=params
        )
        logger.info(f"下单成功: {order['id']} status={order.get('status')}")
        return order

    def close_position(self, symbol: str) -> Optional[Dict]:
        """
        平掉指定标的的所有持仓（永续）；现货：卖出全部 base。
        自动判断方向（有 long → 卖出平仓；有 short → 买入平仓）。
        """
        unified = self._normalize_symbol(symbol)
        if self.config.market_type == MarketType.SPOT:
            # 现货：卖出全部 base
            market = self._market(unified)
            base_asset = market["base"]
            balance = self.fetch_balance().get(base_asset, 0)
            if balance > 0:
                return self.place_market_order(unified, "sell", amount=balance * 0.999)
            return None

        # 永续：查持仓方向
        positions = self.fetch_positions(unified)
        if not positions:
            logger.info(f"{unified} 无持仓，跳过平仓")
            return None

        pos = positions[0]
        side = "sell" if pos["side"] == "long" else "buy"
        amount = pos["contracts"]
        return self.place_market_order(unified, side, amount=amount, reduce_only=True)

    # ---------- 重试包装 ----------
    def _with_retry(self, func, *args, **kwargs):
        """网络错误重试（TRANSIENT 类）"""
        for attempt in range(self.config.max_retries):
            try:
                return func(*args, **kwargs)
            except (ccxt.NetworkError, ccxt.RequestTimeout) as e:
                logger.warning(f"网络错误 {attempt+1}/{self.config.max_retries}: {e}")
                if attempt < self.config.max_retries - 1:
                    time.sleep(self.config.retry_delay_sec * (attempt + 1))
                else:
                    raise
            except ccxt.RateLimitExceeded:
                logger.warning("触发限流，等待 5s")
                time.sleep(5)
                if attempt == self.config.max_retries - 1:
                    raise
            except ccxt.AuthenticationError as e:
                logger.error(f"认证失败（不重试）: {e}")
                raise
            except ccxt.InsufficientFunds as e:
                logger.error(f"余额不足（不重试）: {e}")
                raise

    # 包装公开方法
    def place_market(self, *a, **kw): return self._with_retry(self.place_market_order, *a, **kw)
    def close(self, *a, **kw): return self._with_retry(self.close_position, *a, **kw)


# ============================================================
# 4. 信号执行器 — 把策略 signal 转换为订单
# ============================================================
@dataclass
class SignalExecutor:
    """
    逐K线新信号 → 市价单执行器。
    输入：策略的 signal 序列（1/-1/0）
    行为：
      - signal 从非1变1：开多（永续）/ 买入（现货）
      - signal 从非-1变-1：开空（永续）/ 平多（现货）
      - signal 从非0变0：平掉所有仓位
      - 去重：同一方向的连续 signal 只下单一次
    """
    broker: CCXTBroker
    # 已执行的最后方向（long/short/flat），避免重复下单
    _last_direction: str = field(default="flat", init=False)

    def process_signals(self, df_with_signal, symbol: str, dry_run: bool = False):
        """
        处理 DataFrame（含 signal 列），执行最新一行的 signal。
        df_with_signal: 策略输出的 DataFrame（含 signal 列）
        symbol: 交易对（ccxt unified 如 BTC/USDT 或裸代码 BTCUSDT）
        dry_run: True 只打印不实际下单
        """
        if "signal" not in df_with_signal.columns:
            raise ValueError("DataFrame 必须包含 signal 列")

        latest_signal = int(df_with_signal["signal"].iloc[-1])
        logger.info(f"最新 signal={latest_signal}，上次方向={self._last_direction}")

        # 无变化，跳过
        if latest_signal == 0 and self._last_direction == "flat":
            return None
        if latest_signal == 1 and self._last_direction == "long":
            return None
        if latest_signal == -1 and self._last_direction == "short":
            return None

        is_swap = self.broker.config.market_type == MarketType.SWAP
        orders = []

        # 开多 / 现货买入
        if latest_signal == 1 and self._last_direction != "long":
            # 先平空（永续）
            if is_swap and self._last_direction == "short":
                if dry_run:
                    logger.info(f"[DRY] 平空 {symbol}")
                else:
                    orders.append(self.broker.close(symbol))
            # 开多 / 现货买入
            if dry_run:
                logger.info(f"[DRY] 开多 {symbol}")
            else:
                orders.append(self.broker.place_market(symbol, "buy"))
            self._last_direction = "long"

        # 开空 / 现货平多卖出
        elif latest_signal == -1 and self._last_direction != "short":
            # 先平多
            if is_swap and self._last_direction == "long":
                if dry_run:
                    logger.info(f"[DRY] 平多 {symbol}")
                else:
                    orders.append(self.broker.close(symbol))
            # 永续开空
            if is_swap:
                if dry_run:
                    logger.info(f"[DRY] 开空 {symbol}")
                else:
                    orders.append(self.broker.place_market(symbol, "sell"))
            # 现货只卖出（无做空）
            else:
                if dry_run:
                    logger.info(f"[DRY] 平多（现货卖出） {symbol}")
                else:
                    orders.append(self.broker.close(symbol))
            self._last_direction = "short" if is_swap else "flat"  # 现货卖出后空仓

        # 平仓（signal 归零）
        elif latest_signal == 0 and self._last_direction != "flat":
            if dry_run:
                logger.info(f"[DRY] 平仓 {symbol}")
            else:
                orders.append(self.broker.close(symbol))
            self._last_direction = "flat"

        return orders


# ============================================================
# 5. 工厂函数
# ============================================================
def create_broker(
    exchange: Exchange,
    market_type: MarketType = MarketType.SWAP,
    use_env: bool = True,
    env_path: Optional[str] = None,
    **overrides,
) -> CCXTBroker:
    """
    创建 broker 实例。
    use_env=True 从 .env 读密钥；False 时需在 overrides 里传 api_key/api_secret。
    env_path: 指定 .env 文件路径（容器内 data/.env，默认 CWD/.env）。
    """
    if use_env:
        config = BrokerConfig.from_env(exchange, market_type, env_path=env_path)
    else:
        config = BrokerConfig(exchange=exchange, market_type=market_type, **overrides)

    # 应用 overrides
    for k, v in overrides.items():
        if hasattr(config, k):
            setattr(config, k, v)

    return CCXTBroker(config)


# ============================================================
# 6. 命令行自检（python exchange_broker.py weex swap）
# ============================================================
if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if len(sys.argv) < 3:
        print("用法: python exchange_broker.py <weex|gate> <spot|swap>")
        sys.exit(1)

    ex = Exchange(sys.argv[1])
    mt = MarketType(sys.argv[2])

    logger.info(f"初始化 {ex.value} {mt.value} broker...")
    broker = create_broker(ex, mt)

    # 测试 1: 余额
    logger.info(f"余额: {broker.fetch_balance()}")

    # 测试 2: 最新价
    symbol = "BTC/USDT" if mt == MarketType.SPOT else "BTC/USDT:USDT"
    price = broker.fetch_last_price(symbol)
    logger.info(f"{symbol} 最新价: {price}")

    # 测试 3: 持仓（永续）
    if mt == MarketType.SWAP:
        positions = broker.fetch_positions(symbol)
        logger.info(f"持仓: {positions}")

    logger.info("自检通过")
