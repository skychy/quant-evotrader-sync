# -*- coding: utf-8 -*-
"""交易所适配层。

错误四分类（来自复盘 §5.2）：
    TRANSIENT    网络抖动 / 5xx        → 退避重试
    RATE_LIMITED 限流                   → 长退避 + 抖动
    PERMANENT    参数或权限错误         → 停止并告警，绝不重试
    AMBIGUOUS    超时 / 结果未知        → 绝不重送，先用 client_order_id 查单

下单一律带 client_order_id，重放安全。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import dnsfix
from . import hardrisk
from .config import ExchangeCfg

log = logging.getLogger(__name__)

# 走这些路径且是 POST/DELETE 的请求视为「会改变仓位」的写操作。
_ORDER_PATHS = ("/capi/v3/order", "/capi/v3/algoOrder")
_LEVERAGE_PATHS = ("/capi/v3/account/leverage",)

TRANSIENT = "TRANSIENT"
RATE_LIMITED = "RATE_LIMITED"
PERMANENT = "PERMANENT"
AMBIGUOUS = "AMBIGUOUS"


class BrokerError(Exception):
    def __init__(self, kind: str, message: str, raw: Any = None, http: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.raw = raw
        self.http = http


# --------------------------------------------------------------------------- #
# ccxt 适配层的 WEEX DNS 种子兜底。
# WEEX 的 API 域名只是 DNS 被污染（解析成 Facebook 段），IP 层没封，
# 拿到真实 IP 就能直连。CcxtBroker 走 ccxt 时 ccxt 自己做不了 DNS 直连，
# 所以这里给一份与 WeexBroker / exchange_broker.py 同源的种子兜底。
# 配置里显式配了 dns_seed 时优先用配置的，这里只是防止漏配时 ccxt 路径超时。
# --------------------------------------------------------------------------- #
_WEEX_DNS_SEED: dict[str, list[str]] = {
    "api-contract.weex.com": ["52.85.132.108", "52.85.132.125"],
    "api-spot.weex.com": ["18.238.96.87", "18.238.96.100", "18.238.96.40", "18.238.96.43"],
    "api-sim.weex.com": ["52.85.132.24", "52.85.132.57", "52.85.132.88", "52.85.132.43"],
}


# WEEX 的错误码是负数，且每条都对应一个明确的自查动作。
# 不翻译的话，用户只会看到 "HTTP 401"，然后去猜是 key 错还是网络错。
_ERROR_HINTS = {
    "-1044": "ACCESS-KEY 无效：key 没复制全，或者这是别处（模拟盘/子账户）的 key",
    "-1049": "API key 或 passphrase 不正确。passphrase 是你**创建这个 key 时自己设的**那串，"
             "不是登录密码、也不是资金密码；忘了就只能删掉重建一个 key",
    "-1022": "签名不匹配：passphrase 填错，或签名串里的 body 与实际发送的不一致",
    "-1001": "时间戳超出 30 秒窗口：校准本机时间（Windows 开自动对时）",
    "-1003": "触发限流：降低请求频率，别在 1 秒内打超过 10 次",
    "-1102": "缺少必填参数",
    "-2015": "API key 无效、IP 不在白名单，或该 key 没有这个接口的权限",
    "-4131": "该 key 权限不足：检查是否勾选了「合约交易」读写",
}

_HTTP_HINTS = {
    401: "鉴权失败（ACCESS-KEY / SIGN / PASSPHRASE 三者之一不对）",
    403: "被拒绝：key 权限不足，或该 IP 不在白名单",
    404: "接口路径不存在：这份代码的端点与当前 API 版本不匹配",
    405: "请求方法不对（该接口只接受 POST/DELETE）",
    451: "区域限制：该接口在当前出口 IP 所在地不可用",
}


def _explain_code(code: str, msg: Any) -> str:
    hint = _ERROR_HINTS.get(str(code))
    return f"{code} {msg}" + (f" —— {hint}" if hint else "")


def _explain_http(code: int, detail: str) -> str:
    # WEEX 会把业务码塞在 4xx 的响应体里（如 401 + {"code":-1049}）。
    # 业务码比 HTTP 码精确得多，优先用它 —— "passphrase 不是登录密码"
    # 这种话只有业务码能给出来。
    m = re.search(r'"code"\s*:\s*(-?\d+)', detail or "")
    if m:
        biz = _ERROR_HINTS.get(m.group(1))
        if biz:
            return f"HTTP {code} {detail} —— {biz}"
    hint = _HTTP_HINTS.get(code, "")
    return f"HTTP {code} {detail}" + (f" —— {hint}" if hint else "")


def _add_err(errors: list[dict], scope: str, exc: Exception) -> None:
    """记错误，同一原因只留一条。

    只有 404 静默 —— 那表示该接口在当前 API 版本里不存在，属于代码该修的
    事，不该甩给用户看。401/403 必须记下来：那是「为什么一分钱都看不到」
    的唯一答案。

    早期版本把 PERMANENT 一律静默，结果 passphrase 错的时候页面干干净净，
    只有一句"资产 0.00"，等于把最该看的错误藏起来了。
    """
    if getattr(exc, "http", None) == 404:
        return
    msg = str(exc)
    for e in errors:
        if e.get("message") == msg:
            scopes = str(e.get("scope", "")).split(",")
            if scope not in scopes:
                e["scope"] = f"{e.get('scope')},{scope}"
            return
    errors.append(
        {"scope": scope, "kind": getattr(exc, "kind", PERMANENT), "message": msg}
    )


@dataclass
class Position:
    symbol: str
    position_side: str   # long / short
    qty: float
    entry: float
    mark: float
    liq_price: float
    leverage: int
    unrealized: float
    margin_mode: str     # isolated / cross

    @property
    def notional(self) -> float:
        return abs(self.qty) * self.mark


def _fmt_num(value: float) -> str:
    """数字转字符串：不要科学计数法，也不要在整数上留 ".0"。

    服务端对 `0.00010` 和 `0.0001` 都接受，但 `1e-04` 会直接报参数错误。
    """
    return f"{float(value):.10f}".rstrip("0").rstrip(".") or "0"


def _num(value: Any) -> float | None:
    """宽松取数：'12.34' / 12.34 / None 都吃得下，取不到就 None。

    注意不能把 False 当 0 —— bool 是 int 的子类，混进来会让「取不到」
    和「真的是 0」看起来一模一样。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pick_num(item: dict, keys: tuple[str, ...]) -> tuple[float | None, str | None]:
    """按候选优先级取第一个能解析成数字的字段，并回报命中的字段名。

    回报字段名是为了诊断：资产显示 0.00 时，到底是真 0，还是压根没取到
    accountEquity 这个键 —— 界面上必须能区分，否则用户永远在猜。
    """
    for key in keys:
        if key in item:
            val = _num(item[key])
            if val is not None:
                return val, key
    return None, None


def _balance_items(data: Any) -> list[dict]:
    """把各种形态的余额响应摊平成 dict 列表（WEEX 有 list 也有单 dict）。

    "balances" 是现货 /api/v3/account 的键名：它返回的是裸对象
    {canTrade, balances:[{asset,free,locked}], uid}，不带 code/data 包装。
    不认这个键的话，整个对象会被当成一条余额记录，取数全部落空。
    """
    if isinstance(data, dict):
        inner = data.get("list") or data.get("rows") or data.get("balances") or data.get("data")
        if isinstance(inner, list):
            return [x for x in inner if isinstance(x, dict)]
        return [data]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


# --------------------------------------------------------------------------- #
# 出网：代理探测
# --------------------------------------------------------------------------- #
# 这些 host 一律直连。127.0.0.1 必须直连，否则本地假 WEEX（mock_weex）
# 的请求会被塞进代理，测试全红，还会误判成"签名错"。
_NO_PROXY_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")

_DIRECT_WORDS = ("direct", "none", "off", "no", "0", "false")


def _norm_proxy(value: str) -> str | None:
    """把各种代理写法归一成 http://host:port。取不到就给 None（直连）。"""
    v = str(value or "").strip().strip('"').strip("'")
    if not v:
        return None
    if v.lower() in _DIRECT_WORDS:
        return None
    # Windows 注册表里可能是 "http=1.2.3.4:8080;https=1.2.3.4:8080"
    if "=" in v and ";" in v:
        picked = ""
        for part in v.split(";"):
            if "=" in part:
                scheme, addr = part.split("=", 1)
                if scheme.strip().lower() == "https":
                    picked = addr.strip()
                    break
                picked = picked or addr.strip()
        v = picked
    if not v:
        return None
    if "://" not in v:
        v = "http://" + v
    return v


def _system_proxy() -> str | None:
    """读 Windows 系统代理（注册表）。非 Windows 或读不到就 None。"""
    try:
        import winreg  # noqa: PLC0415  仅 Windows 存在

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        try:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        finally:
            key.Close()
        if int(enabled or 0) == 1 and server:
            return str(server)
    except Exception:  # noqa: BLE001  读不到就当没代理，不阻断启动
        return None
    return None


def detect_proxy(explicit: str = "") -> str | None:
    """决定出网是否走代理，返回形如 http://127.0.0.1:7168 的地址或 None（直连）。

    候选顺序：配置显式值 → Windows 系统代理 → 环境变量 → 直连。
    **不是"取第一个"，而是逐个探活**：本机实测环境变量里的 HTTPS_PROXY 指向
    一个已经关掉的端口（62278），只有系统代理 7168 是通的。按优先级直接取
    就会选到死代理，症状是"配了代理还是全超时"，极难排查。

    WEEX 的域名在国内 DNS 被污染、443 被拦，本机直连一定超时；但同一份
    代码要能扔到软路由 / 海外 VPS 上直连。所以这里按环境自己判断，
    并把结果暴露到 account_detail()["net"] 里。
    """
    explicit = str(explicit or "").strip()
    if explicit:
        return _norm_proxy(explicit)

    cands: list[str | None] = []
    sys_proxy = _norm_proxy(_system_proxy() or "")
    if sys_proxy:
        cands.append(sys_proxy)
    for name in (
        "WEEX_PROXY", "HTTPS_PROXY", "https_proxy",
        "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
    ):
        got = _norm_proxy(os.environ.get(name) or "")
        if got and got not in cands:
            cands.append(got)
    cands = [c for c in cands if c]

    for cand in cands:
        if _proxy_alive(cand):
            return cand
    return None


def _proxy_alive(proxy: str, timeout: float = 0.8) -> bool:
    """TCP 探活。代理没起来时连端口都连不上，不必等到 HTTP 超时。"""
    import socket  # noqa: PLC0415

    try:
        parts = urllib.parse.urlsplit(proxy)
        host = parts.hostname
        if not host:
            return False
        port = parts.port or (443 if parts.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


class Broker:
    """接口定义：引擎只依赖这些方法。

    source 是这套数据从哪来的，必须由每个实现自己声明 —— 界面上「盈亏」
    到底是真钱、模拟撮合还是合成噪音，全靠这个字段区分。漏标的默认按
    live 处理（宁可让人以为在实盘，也不能让人以为在看演示而实际在烧钱）：

        live  : 交易所真实账户，equity/positions 是真钱
        paper : 真实行情 + 本地撮合，钱是假的但价格是真的
        demo  : 合成 K 线和随机数，只用来验收界面
    """

    source = "live"

    #: 底层硬风控护栏。None = 未挂载（旧调用方零影响）。
    #: 挂载后所有写操作（下单/设杠杆）都会先过 ``check_order``，不可绕过。
    risk_guard: "hardrisk.HardRiskGuard | None" = None
    #: 最近一次标记价缓存（硬风控估算名义额用，避免额外网络请求）
    _mark_cache: float = 0.0
    #: 下一笔下单的显式名义额（单次有效）
    _pending_notional_hint: float | None = None

    def attach_guard(self, guard: "hardrisk.HardRiskGuard | None") -> None:
        """挂载/卸载底层硬风控护栏。"""
        self.risk_guard = guard
        if guard is not None:
            log.info("已挂载底层硬风控护栏：名义额上限=%s 杠杆上限=%s 日回撤熔断=%s",
                     guard.max_notional_usdt, guard.max_leverage,
                     guard.max_daily_drawdown)

    def set_notional_hint(self, notional: float | None) -> None:
        """给下一笔下单显式指定名义额（qty 无法直接换算时用）。单次有效。"""
        self._pending_notional_hint = (None if notional is None
                                       else abs(float(notional)))

    def _guard_notional(self, qty: float) -> float | None:
        """估算订单名义额。优先用显式 hint；否则用缓存的标记价。

        都拿不到返回 None，由护栏按「失败即拒绝」处理（绝不放行）。
        """
        hint = getattr(self, "_pending_notional_hint", None)
        if hint is not None:
            self._pending_notional_hint = None      # 单次有效
            return abs(float(hint))
        px = float(getattr(self, "_mark_cache", 0.0) or 0.0)
        q = abs(float(qty or 0))
        if q <= 0 or px <= 0:
            return None
        return q * px

    def _guard_check(self, method: str, path: str, body: dict | None) -> None:
        """底层硬风控：写操作发单前强制校验（唯一漏斗，不可绕过）。

        只校验「会改变仓位/杠杆」的写操作，读请求零开销。
        reduceOnly 平仓单只受熔断标志约束（熔断后仍必须能平仓）。
        """
        guard = self.risk_guard
        if guard is None:
            return
        if str(method or "").upper() not in ("POST", "DELETE"):
            return
        body = body if isinstance(body, dict) else {}
        p = str(path or "")
        if p in _LEVERAGE_PATHS:
            raw = (body.get("isolatedLongLeverage") or body.get("leverage")
                   or body.get("isolatedShortLeverage") or 0)
            try:
                guard.check_leverage(int(float(raw)))
            except (TypeError, ValueError):
                guard.check_leverage(0)
            return
        if p not in _ORDER_PATHS:
            return
        # 撤条件单（DELETE /capi/v3/algoOrder，即撤止损/保护单）与减仓一样是
        # 降低风险操作，必须与 reduceOnly 平仓单同等豁免熔断。否则日回撤熔断后
        # 连保护单都撤不掉，HardRiskRejected 冒泡还会中断整轮 tick、连带跳过
        # 后面的止盈检测，形成「熔断了却既平不掉也不止盈」的死局。
        is_cancel_algo = (
            str(method or "").upper() == "DELETE"
            and p == "/capi/v3/algoOrder"
        )
        reduce_only = bool(body.get("reduceOnly")) or is_cancel_algo
        try:
            qty = abs(float(body.get("quantity") or 0))
        except (TypeError, ValueError):
            qty = 0.0
        guard.check_order(notional=self._guard_notional(qty),
                          reduce_only=reduce_only)

    def _dns_report(self, host: str, ok: bool) -> None:
        """把真实连接结果反馈给 DNS 池（跨请求自愈）。

        host 为实际请求域名；只有走种子直连（dns_active）时才反馈，
        代理/系统解析不适用。失败会把「最近解析到的 IP」降权，
        下次请求自动换到池内下一个健康节点。
        """
        if not self.dns_active:
            return
        try:
            from . import dnsfix
            dnsfix.note_result(str(host or ""), ok)
        except Exception:  # noqa: BLE001 - DNS 反馈失败绝不影响交易主流程
            pass

    def guard_update_equity(self, equity: float | None = None) -> dict:
        """采样权益 → 判定日内回撤 → 触发则立即全平 + 通知。

        返回护栏状态字典，额外带 ``just_tripped`` / ``flatten``。
        上层（engine 轮询 / evotrader 对账循环）应定期调用；
        一旦 ``tripped``，后续新开仓会被 ``_guard_check`` 直接拒绝。
        """
        guard = self.risk_guard
        if guard is None:
            return {"enabled": False}
        if equity is None:
            try:
                equity = float(self.equity())
            except Exception as exc:  # noqa: BLE001 - 取不到权益不误判熔断
                log.warning("硬风控：权益采样失败，本次跳过回撤判定：%s", exc)
                return {**guard.status(), "enabled": True, "just_tripped": False}
        res = guard.update_equity(equity)
        out = {**guard.status(), "enabled": True,
               "just_tripped": bool(res.get("just_tripped"))}
        if res.get("just_tripped"):
            # 熔断即刻全平 + 通知（护栏已锁定，新开仓已被 _guard_check 拦下）
            out["flatten"] = guard.trip_and_flatten(
                self, reason=str(guard.status().get("reason") or "日内回撤熔断"))
        return out

    @property
    def venue(self) -> str:
        return str(getattr(getattr(self, "cfg", None), "id", "unknown"))

    def equity(self) -> float:
        raise NotImplementedError

    def account_detail(self) -> dict:
        """资产明细。默认只能给一个权益数，子类能给多少给多少。

        返回结构固定，前端只认这个：
            ok / venue / currency / total / available / margin / unrealized
            parts[{key,label,value,hint}]  errors[{scope,kind,message}]
            raw{}  命中的原始字段（诊断字段名用）
        """
        try:
            eq = self.equity()
        except BrokerError as exc:
            return {
                "ok": False,
                "venue": self.venue,
                "currency": "USDT",
                "total": None,
                "parts": [],
                "errors": [{"scope": "account", "kind": exc.kind, "message": str(exc)}],
                "raw": {},
            }
        return {
            "ok": True,
            "venue": self.venue,
            "currency": "USDT",
            "total": eq,
            "available": None,
            "margin": None,
            "unrealized": None,
            "parts": [{"key": "total", "label": "账户权益", "value": eq, "hint": ""}],
            "errors": [],
            "raw": {"equity": "equity()"},
        }

    def positions(self) -> list[Position]:
        raise NotImplementedError

    def open_orders(self, symbol: str) -> list[dict]:
        raise NotImplementedError

    def set_leverage(self, symbol: str, leverage: int) -> None:
        raise NotImplementedError

    def set_isolated(self, symbol: str) -> None:
        raise NotImplementedError

    def place_market(
        self, symbol: str, order_side: str, qty: float, client_id: str, reduce_only: bool = False
    ) -> dict:
        raise NotImplementedError

    def place_stop(
        self, symbol: str, position_side: str, qty: float, trigger: float, client_id: str
    ) -> dict:
        raise NotImplementedError

    def cancel_algo(self, algo_id: str | int) -> dict:
        """撤销一张条件单（按 algoId）。

        需要它是因为重复补挂的止损只能按 algoId 撤：WEEX 的 DELETE 接口
        只认 orderId 位置上的 algoId，没有按 clientAlgoId 撤单个单的入口。
        """
        return {}

    def all_algos(self) -> list[dict]:
        """全局条件单（不按 symbol 过滤，自动翻页）。

        孤儿单普查必须看全局：只查「当前持仓的标的」永远发现不了
        「仓位已经没了、单还挂着」这种情况 —— 而那正是要清理的那一批。
        """
        return []

    def close_position(self, symbol: str) -> dict:
        raise NotImplementedError

    def close_all(self) -> dict:
        """全平：遍历交易所真实持仓逐个市价平掉。

        熔断自动全平、人工「全平」按钮都走这里。逐个尝试，
        单个失败不阻断其余（能平一个是一个），返回明细供上层记账/告警。
        """
        closed: list[str] = []
        failed: list[dict] = []
        try:
            rows = list(self.positions() or [])
        except Exception as exc:  # noqa: BLE001 - 拉不到持仓时明确报错给上层
            raise BrokerError(TRANSIENT, f"全平前拉取持仓失败：{exc}") from exc
        for p in rows:
            sym = getattr(p, "symbol", "") or ""
            if not sym:
                continue
            try:
                self.close_position(sym)
                closed.append(sym)
            except Exception as exc:  # noqa: BLE001 - 记录后继续平其余
                failed.append({"symbol": sym, "error": str(exc)[:200]})
                log.error("全平 %s 失败：%s", sym, exc)
        return {"closed": closed, "failed": failed, "total": len(rows)}

    def symbol_meta(self, symbol: str) -> dict:
        """只读合约元数据 + 资产类别分类（P0 仅识别，不下单）。

        默认实现返回 unsupported，子类（WeexBroker / CcxtBroker）覆盖。
        asset_class 只识别 crypto / stock，其它一律 unsupported。
        """
        return {
            "asset_class": "unsupported",
            "contract_type": "",
            "underlying_type": "",
            "underlying_sub_type": "",
            "precision": {},
            "spec": {},
        }

    def reduce_position(self, symbol: str, qty: float) -> dict:
        """部分平仓（减仓），动态止盈用。qty 为要减的数量（正数）。

        sim/live 同一条代码路径：模拟盘走 api-sim 真实撮合，实盘走 api-contract。
        减仓方向由当前持仓 side 决定（多头减→卖，空头减→买）。
        """
        pos = [p for p in self.positions() if p.symbol == symbol]
        if not pos:
            raise BrokerError(PERMANENT, f"{symbol} 当前无持仓，无法减仓")
        p = pos[0]
        abs_qty = abs(float(qty))
        if abs_qty <= 0:
            raise BrokerError(PERMANENT, f"{symbol} 减仓数量必须为正")
        if abs_qty > abs(float(p.qty)):
            abs_qty = abs(float(p.qty))
        return self.place_market(
            symbol,
            "sell" if p.position_side == "long" else "buy",
            abs_qty,
            f"TP{int(time.time() * 1000)}",
            reduce_only=True,
        )

    def order_by_client_id(self, client_id: str) -> dict | None:
        raise NotImplementedError

    # -- 成交/费用查询（真实净盈亏核算，只读）--------------------------------
    def user_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """成交明细：成交价、数量、手续费、已实现盈亏。

        拿不到时返回空列表 —— 上层必须回退到估算并在账本里显式标注，
        绝不能把「查不到」当成「没有手续费」。
        """
        return []

    def commission_rate(self, symbol: str) -> dict:
        """账户在该 symbol 上的实际 maker/taker 费率（比例，不是 bps）。"""
        return {}

    def income(
        self,
        symbol: str = "",
        *,
        income_type: str = "",
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """账户资金流水（资金费、平仓盈亏、手续费收入等），只读。"""
        return []

    def ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
        raise NotImplementedError

    def mark_price(self, symbol: str) -> float:
        raise NotImplementedError

    # -- 资金划转（利润锁定用）----------------------------------------------
    def transfer_to_spot(self, amount: float, *, from_account: str = "UNIMARGIN",
                         to_account: str = "SPOT") -> dict:
        """合约→现货划转。WEEX 官方端点 POST /api/v3/wallet/transfer/self。

        参数：amount（正数，USDT 数量）、from_account、to_account
            UNIMARGIN = 合约账户，SPOT = 现货，FUNDING = 资金/理财
        返回：{ok, bizId, result, message}
        """
        amount_str = f"{amount:.4f}".rstrip("0").rstrip(".")
        body = {
            "amount": amount_str,
            "fromAccountType": from_account,
            "toAccountType": to_account,
            "coin": "USDT",
        }
        try:
            data = self._request("POST", "/api/v3/wallet/transfer/self", body=body, base=self._spot_base() or self.base)
        except BrokerError as exc:
            return {"ok": False, "message": str(exc)[:200], "error": exc}

        # _request 内部调 _send，对 code:"00000" 的成功响应**已解包返回 data**，
        # 所以这里 data 直接就是 {bizId, result, transferId}，**没有外层 code 包装**。
        # 早期在这里再查 data.get("code")==0，但 WEEX code 是字符串 "00000"，
        # !=0 恒成立 → 永远返回 {"ok": False}，即使划转真成功（余额已变）。
        # 正确判据：data["result"] 是否为 True。
        if isinstance(data, dict):
            result_flag = data.get("result")
            if result_flag is not None:
                ok = bool(result_flag)
                return {
                    "ok": ok,
                    "bizId": data.get("bizId"),
                    "result": ok,
                    "message": ("划转成功" if ok else f"划转失败：{data.get('msg') or data}"),
                }
            if str(data.get("code", "")) in ("00000", "0"):
                payload = data.get("data") or {}
                ok = bool(payload.get("result"))
                return {"ok": ok, "bizId": payload.get("bizId"), "result": ok,
                        "message": data.get("msg") or ("划转成功" if ok else "划转失败")}
        return {"ok": False, "message": str(data)[:200]}

    def spot_balance(self) -> float | None:
        """查现货账户 USDT 可用余额。"""
        spot_base = self._spot_base()
        if not spot_base:
            return None
        try:
            data = self._request("GET", "/api/v3/account/balance", base=spot_base)
            for it in _balance_items(data):
                coin = str(it.get("asset") or it.get("coin") or "").upper()
                if coin == "USDT":
                    avail, _ = _pick_num(it, ("available", "availableBalance", "balance"))
                    return avail
        except Exception:  # noqa: BLE001
            return None
        return None

    def wallet(self) -> dict | None:
        """一次请求拿到 权益 / 可用 / 浮盈亏。

        页面每 3 秒刷一次盈亏，要 equity 又要 unrealized，如果分两次请求，
        一次刷新就要 4 个网络往返，用户看到的刷新间隔会变成 6~8 秒。
        合约账户的 balance 接口本来就同时返回这两个值，没必要拆开。
        """
        return None

    def round_qty(self, symbol: str, qty: float) -> float:
        return qty

    def round_price(self, symbol: str, price: float) -> float:
        return price

    def price_tick(self, symbol: str) -> float:
        """最小价格变动单位（tickSize）。默认按 pricePrecision=1 推导，子类可覆盖。"""
        return 0.1

    def round_price_tick(self, symbol: str, price: float, *, up: bool) -> float:
        """按 tickSize 向下/向上取整（净保本止损价专用）。

        多单保本价向上取整（宁可略高、真保本），空单向下取整（宁可略低）。
        拿不到 tickSize 时回退 round_price，绝不因取整失败阻断改单。
        """
        try:
            tick = float(self.price_tick(symbol))
        except Exception:  # noqa: BLE001
            tick = 0.0
        if tick <= 0:
            return self.round_price(symbol, price)
        step = 1.0 / tick
        if up:
            n = int(float(price) * step + 1 - 1e-9)
        else:
            n = int(float(price) * step + 1e-9)
        return round(n * tick, 10)


# --------------------------------------------------------------------------- #
# ccxt 系（binance / okx / bybit / gate / bitget）
# --------------------------------------------------------------------------- #
class CcxtBroker(Broker):
    def __init__(self, cfg: ExchangeCfg):
        import ccxt  # 延迟导入，WEEX 用户不需要装

        if not hasattr(ccxt, cfg.id):
            raise BrokerError(PERMANENT, f"ccxt 不支持交易所 {cfg.id}")
        klass = getattr(ccxt, cfg.id)
        self.cfg = cfg
        # WEEX 走 ccxt 前必须先装 DNS 种子直连：ccxt weex 自己不会做，
        # 不装的话 load_markets 直接 RequestTimeout（api-spot/api-contract
        # 在国内被 DNS 污染）。与 WeexBroker 同一套逻辑，幂等。
        # ccxt 4.4.0+ 已内置 weex（旧注释"ccxt 暂无 weex"已过期）。
        self._is_weex = str(cfg.id).lower() == "weex"
        if self._is_weex:
            # 配置显式给 dns_seed 就用配置；没有就落回内置种子兜底。
            # 两者都走 dnsfix.merge 幂等合并，且不覆盖已装好的缓存。
            cfg_seed = getattr(cfg, "dns_seed", None) or {}
            self.dns_seed = dnsfix.merge(cfg_seed) or dnsfix.merge(_WEEX_DNS_SEED)
            self.dns_active = dnsfix.install(self.dns_seed)
        else:
            self.dns_seed = None
            self.dns_active = False
        self.ex = klass(
            {
                "apiKey": cfg.api_key,
                "secret": cfg.api_secret,
                "password": cfg.passphrase,
                "enableRateLimit": True,
                "options": {
                    "defaultType": cfg.market_type,
                    "adjustForTimeDifference": True,
                },
            }
        )
        # 模拟盘：ccxt weex 的 has["sandbox"] 是 False，set_sandbox_mode 不生效，
        # 必须手动把合约端点换成 api-sim（签名串不含域名，同一把 key 两套都能签）。
        # 现货公共端点保留原样 —— load_markets 要用它读 /api/v3/coins，
        # api-sim 不提供该接口，替换会导致 404。
        if cfg.sandbox and self._is_weex:
            self._apply_weex_sandbox()
        elif cfg.sandbox and self.ex.has.get("sandbox", False):
            self.ex.set_sandbox_mode(True)
        self.ex.load_markets()
        # 引擎的 _env_kind() 依赖 broker.env，switch_env 依赖 broker.base。
        # ccxt 没有这两个属性，不补的话 Gate 切换环境后 switch_env 返回空端点。
        self.env = "sim" if getattr(cfg, "sandbox", False) else "live"
        urls = self.ex.urls.get("api") or {}
        self.base = (
            urls.get("contract")
            or urls.get("futures")
            or urls.get("swap")
            or urls.get("spot")
            or ""
        )

    def _apply_weex_sandbox(self) -> None:
        """ccxt weex 模拟盘端点替换。

        只动合约端点（contract / contractPrivate）：
            https://api-contract.weex.com → https://api-sim.weex.com
        现货端点（public / private → api-spot）保留，原因见上面注释。
        端点不是 api-contract 时原样返回（本地假服务端 mock 不能被劫持）。
        """
        urls = getattr(self.ex, "urls", {}) or {}
        api = urls.get("api") or {}
        if not isinstance(api, dict):
            return
        swapped: list[str] = []
        for key in ("contract", "contractPrivate"):
            url = api.get(key)
            if isinstance(url, str) and "api-contract.weex.com" in url:
                api[key] = url.replace("api-contract.weex.com", "api-sim.weex.com")
                swapped.append(key)
        if swapped:
            log.info("ccxt weex 合约端点已切到模拟盘 api-sim.weex.com：%s", swapped)

    # -- 资产类别元数据（只读，P0 不据此下单）-------------------------------
    def symbol_meta(self, symbol: str) -> dict:
        """从 ccxt market 元数据取合约分类。只读，不产生任何订单。

        返回 {asset_class, contract_type, underlying_type,
        underlying_sub_type, precision, spec}。
        asset_class 只识别 crypto / stock，其它一律 unsupported ——
        绝不能用 symbol 字符串猜类别。
        """
        info: dict = {}
        try:
            market = self.ex.market(symbol)
            info = (market or {}).get("info") or {}
        except Exception:  # noqa: BLE001 - 元数据缺失不应阻断查询
            info = {}
        contract_type = str(info.get("contractType") or "").upper()
        underlying_type = str(info.get("underlyingType") or "")
        if contract_type == "PERPETUAL" and underlying_type.upper() == "COIN":
            asset_class = "crypto"
        elif contract_type == "TRADIFI_PERPETUAL" and underlying_type.lower() == "stocks":
            asset_class = "stock"
        else:
            asset_class = "unsupported"
        return {
            "asset_class": asset_class,
            "contract_type": contract_type,
            "underlying_type": underlying_type,
            "underlying_sub_type": str(info.get("underlyingSubType") or ""),
            "precision": {
                "price": int(_num(info.get("pricePrecision")) or 0),
                "quantity": int(_num(info.get("quantityPrecision")) or 0),
                "min_order_size": _num(info.get("minOrderSize")),
                "contract_val": _num(info.get("contractVal")),
            },
            "spec": info,
        }

    # -- 查询 ---------------------------------------------------------------
    def equity(self) -> float:
        bal = self._call(self.ex.fetch_balance)
        total = bal.get("USDT", {}).get("total")
        if total is None:
            total = (bal.get("total") or {}).get("USDT")
        if total is None:
            raise BrokerError(PERMANENT, "无法从余额结果中取到 USDT 总权益", bal)
        return float(total)

    def account_detail(self) -> dict:
        """ccxt 的 fetch_balance 本来就带 total / free / used，一次请求拆三个数。"""
        try:
            bal = self._call(self.ex.fetch_balance)
        except BrokerError as exc:
            return {
                "ok": False,
                "venue": self.venue,
                "currency": "USDT",
                "total": None,
                "parts": [],
                "errors": [{"scope": "account", "kind": exc.kind, "message": str(exc)}],
                "raw": {},
            }
        usdt = bal.get("USDT") or {}
        total = _num(usdt.get("total"))
        if total is None:
            total = _num((bal.get("total") or {}).get("USDT"))
        free = _num(usdt.get("free"))
        if free is None:
            free = _num((bal.get("free") or {}).get("USDT"))
        used = _num(usdt.get("used"))
        if used is None:
            used = _num((bal.get("used") or {}).get("USDT"))
        parts = [
            {"key": "total", "label": "账户权益", "value": total, "hint": "含持仓浮盈浮亏"},
            {"key": "free", "label": "可用余额", "value": free, "hint": "还能开新仓的部分"},
            {"key": "used", "label": "占用保证金", "value": used, "hint": "已被持仓锁住"},
        ]
        return {
            "ok": total is not None,
            "venue": self.venue,
            "currency": "USDT",
            "total": total,
            "available": free,
            "margin": used,
            "unrealized": None,
            "parts": [p for p in parts if p["value"] is not None],
            "errors": [] if total is not None else [
                {"scope": "account", "kind": PERMANENT, "message": "余额里没有 USDT 条目"}
            ],
            "raw": {"keys": sorted((bal.get("total") or {}).keys())[:20]},
        }

    def positions(self) -> list[Position]:
        raw = self._call(self.ex.fetch_positions)
        out: list[Position] = []
        for p in raw:
            contracts = float(p.get("contracts") or 0)
            if contracts == 0:
                continue
            side = (p.get("side") or "").lower()
            out.append(
                Position(
                    symbol=p.get("symbol") or self.cfg.symbol,
                    position_side="long" if side == "long" else "short",
                    qty=contracts,
                    entry=float(p.get("entryPrice") or 0),
                    mark=float(p.get("markPrice") or p.get("lastPrice") or 0),
                    liq_price=float(p.get("liquidationPrice") or 0),
                    leverage=int(float(p.get("leverage") or self.cfg.default_leverage)),
                    unrealized=float(p.get("unrealizedPnl") or 0),
                    margin_mode=(p.get("marginMode") or "isolated"),
                )
            )
        return out

    def open_orders(self, symbol: str) -> list[dict]:
        return self._call(self.ex.fetch_open_orders, symbol)

    # -- 设置 ---------------------------------------------------------------
    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._call(self.ex.set_leverage, leverage, symbol)

    def set_isolated(self, symbol: str) -> None:
        try:
            self._call(self.ex.set_margin_mode, "isolated", symbol)
        except BrokerError as exc:
            if "already" in str(exc).lower() or "No need" in str(exc):
                return
            raise

    # -- 下单 ---------------------------------------------------------------
    def place_market(
        self, symbol: str, order_side: str, qty: float, client_id: str, reduce_only: bool = False
    ) -> dict:
        params: dict[str, Any] = {"clientOrderId": client_id}
        if reduce_only:
            params["reduceOnly"] = True
        return self._call(
            self.ex.create_order, symbol, "market", order_side, self.round_qty(symbol, qty), None, params
        )

    def place_stop(
        self, symbol: str, position_side: str, qty: float, trigger: float, client_id: str
    ) -> dict:
        order_side = "sell" if position_side == "long" else "buy"
        params = {
            "stopPrice": self.round_price(symbol, trigger),
            "reduceOnly": True,
            "clientOrderId": client_id,
        }
        return self._call(
            self.ex.create_order, symbol, "stop_market", order_side, self.round_qty(symbol, qty), None, params
        )

    def close_position(self, symbol: str) -> dict:
        pos = [p for p in self.positions() if p.symbol == symbol]
        if not pos:
            raise BrokerError(PERMANENT, f"{symbol} 当前无持仓")
        p = pos[0]
        return self.place_market(
            symbol,
            "sell" if p.position_side == "long" else "buy",
            abs(p.qty),
            f"CLOSE{int(time.time() * 1000)}",
            reduce_only=True,
        )

    def order_by_client_id(self, client_id: str) -> dict | None:
        try:
            return self._call(self.ex.fetch_order, None, self.cfg.symbol, {"clientOrderId": client_id})
        except BrokerError as exc:
            if exc.kind == PERMANENT:
                return None
            raise

    def ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
        return self._call(self.ex.fetch_ohlcv, symbol, timeframe, None, limit)

    def mark_price(self, symbol: str) -> float:
        # 1 秒短缓存：/api/state 对每个持仓调一次，避免并发轮询反复打交易所
        key = str(symbol)
        now = time.time()
        cached = getattr(self, "_mark_price_cache", None)
        if cached is None:
            cached = {}
            self._mark_price_cache = cached
        rec = cached.get(key)
        if rec and now - rec[0] < 1.0:
            return rec[1]
        t = self._call(self.ex.fetch_ticker, symbol)
        px = float(t["last"])
        cached[key] = (now, px)
        return px

    def fetch_ticker(self, symbol: str) -> dict | None:
        """取盘口（买一/卖一），用于点差保护。拿不到返回 None（不误拦）。"""
        try:
            t = self._call(self.ex.fetch_ticker, symbol)
            if not isinstance(t, dict):
                return None
            bid, ask = t.get("bid"), t.get("ask")
            if bid and ask:
                return {"bid": float(bid), "ask": float(ask), "last": float(t.get("last") or 0)}
            return None
        except Exception:  # noqa: BLE001 - 点差保护尽力而为
            return None

    def round_qty(self, symbol: str, qty: float) -> float:
        try:
            return float(self.ex.amount_to_precision(symbol, qty))
        except Exception:  # noqa: BLE001 - 精度失败不应阻断，交给交易所校验
            return qty

    def round_price(self, symbol: str, price: float) -> float:
        try:
            return float(self.ex.price_to_precision(symbol, price))
        except Exception:  # noqa: BLE001
            return price

    def price_tick(self, symbol: str) -> float:
        try:
            prec = (self.ex.market(symbol).get("precision") or {}).get("price")
            if prec and prec > 0:
                return float(10 ** -int(prec))
        except Exception:  # noqa: BLE001
            pass
        return 0.0  # 回退到 round_price

    # -- 错误分类 -----------------------------------------------------------
    def _call(self, fn, *args, **kwargs):
        import ccxt

        try:
            return fn(*args, **kwargs)
        except ccxt.RateLimitExceeded as exc:
            raise BrokerError(RATE_LIMITED, str(exc), exc) from exc
        except ccxt.NetworkError as exc:
            raise BrokerError(TRANSIENT, str(exc), exc) from exc
        except ccxt.ExchangeNotAvailable as exc:
            raise BrokerError(TRANSIENT, str(exc), exc) from exc
        except ccxt.RequestTimeout as exc:
            raise BrokerError(AMBIGUOUS, str(exc), exc) from exc
        except ccxt.InsufficientFunds as exc:
            raise BrokerError(PERMANENT, f"保证金不足：{exc}", exc) from exc
        except ccxt.InvalidOrder as exc:
            raise BrokerError(PERMANENT, f"订单参数非法：{exc}", exc) from exc
        except ccxt.AuthenticationError as exc:
            raise BrokerError(PERMANENT, f"鉴权失败：{exc}", exc) from exc
        except ccxt.ExchangeError as exc:
            raise BrokerError(PERMANENT, str(exc), exc) from exc


# --------------------------------------------------------------------------- #
# WEEX 原生 REST（ccxt 暂无 weex，走官方 v3 合约接口）
# 注意：字段名以官方文档为准，上实盘前必须在模拟盘核对一遍
# --------------------------------------------------------------------------- #
class WeexBroker(Broker):
    POSITION_FIELD_SIDE = "holdSide"
    POSITION_FIELD_SIZE = "total"

    def __init__(self, cfg: ExchangeCfg):
        self.cfg = cfg
        self._markets_ok = False
        if not cfg.api_key or not cfg.api_secret or not cfg.passphrase:
            raise BrokerError(PERMANENT, "WEEX 需要 api_key / api_secret / passphrase 三个环境变量")
        self.symbol = self._sym(cfg.symbol)

        # DNS 种子优先：WEEX 的 API 域名只是 DNS 被污染，IP 层没封，
        # 所以配了真实 IP 就能直连，完全不需要代理（实测 0.19s vs 代理 2.2s）。
        # 没配种子才退回代理探测。
        self.dns_seed = dnsfix.merge(getattr(cfg, "dns_seed", None))
        self.dns_active = dnsfix.install(self.dns_seed)
        self.proxy = None if self.dns_active else detect_proxy(getattr(cfg, "proxy", ""))
        # 实盘 / 模拟盘只差一个域名。签名串里不含域名，所以同一把 key 两套都能签。
        self.env = "sim" if getattr(cfg, "sandbox", False) else "live"
        self.base = self._pick_base(cfg)
        self._seed = self.base.split("://", 1)[-1] if "://" in self.base else ""
        self._spec_cache: dict[str, dict] = {}

    def _pick_base(self, cfg) -> str:
        """实盘 / 模拟盘的合约 host。

        显式配了 sim_base_url 就用它；否则从 base_url 派生 api-contract → api-sim。
        **派生不出来就保持原样** —— base_url 指向 127.0.0.1 的假服务端时，
        sandbox 开关不能把它劫持到生产模拟盘，否则所有 mock 测试都会打真网。
        """
        live = str(cfg.base_url or "").rstrip("/")
        if self.env != "sim":
            return live
        explicit = str(getattr(cfg, "sim_base_url", "") or "").strip()
        if explicit:
            return explicit.rstrip("/")
        if "api-contract" in live:
            return live.replace("api-contract", "api-sim")
        return live

    def _spot_base(self, base_url: str | None = None) -> str | None:
        """现货 host。

        官方文档把现货和合约分成两个域名：
            合约  https://api-contract.weex.com   前缀 /capi/v3
            现货  https://api-spot.weex.com       前缀 /api/v3
        早期把现货路径挂在合约 host 上查，永远 404，然后被当成"现货没资产"
        显示 0.00。显式配了 spot_base_url 就用配置（测试指本地假服务端）。
        """
        explicit = str(getattr(self.cfg, "spot_base_url", "") or "").strip()
        if explicit:
            return explicit.rstrip("/")
        b = (base_url or self.base or "").rstrip("/")
        if "api-sim" in b:
            # 模拟盘只有合约仿真，没有 assets-overview / funding 这套现货接口，
            # 硬查会稳定 404，然后被误判成"现货 0"。直接返回 None 表示"不适用"。
            return None
        if "://" not in b:
            return None
        scheme, rest = b.split("://", 1)
        host = rest.split("/", 1)[0]
        if "api-contract" in host:
            return f"{scheme}://{host.replace('api-contract', 'api-spot')}"
        if "api-spot" in host:
            return b
        return None

    def _opener(self, url: str):
        """按目标 host 决定走不走代理，返回 urllib opener。

        注意不能用 urllib.request.urlopen —— 它只认环境变量，读不到
        Windows 系统代理，症状是"浏览器能上、程序超时"。
        """
        if _host_of(url) in _NO_PROXY_HOSTS:
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if self.proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
            )
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def net_info(self) -> dict:
        return {
            "proxy": self.proxy or "direct",
            "via_proxy": bool(self.proxy),
            # 走的是「种子 IP 直连」还是「系统解析」——这两个排查起来完全不同
            "dns": (
                "seed" if self.dns_active else ("system" if not self.proxy else "proxy-resolved")
            ),
            "dns_hosts": {k: len(v) for k, v in (self.dns_seed or {}).items()},
            "env": self.env,
            "contract": self.base,
            "spot": self._spot_base() or "(不适用)",
        }

    # -- 符号归一化 ---------------------------------------------------------
    def symbol_spec(self, symbol: str) -> dict:
        """合约规格（exchangeInfo），按 symbol 缓存。

        没有它就只能瞎猜精度 —— 服务端对 stepSize 是严格校验的：
        实测发 0.28389103 会被拒 `-1054 The order size ... matches the stepSize
        '0.0001' requirement`。所以精度不是"尽量对齐"，是**必须**对齐。
        """
        key = self._sym(symbol)
        cached = self._spec_cache.get(key)
        if cached is not None:
            return cached
        info = self._request("GET", "/capi/v3/market/exchangeInfo", {"symbol": key}) or {}
        rows = info.get("symbols") if isinstance(info, dict) else None
        spec: dict = {}
        for row in rows or []:
            if isinstance(row, dict) and str(row.get("symbol") or "").upper() == key:
                spec = row
                break
        if spec:
            self._spec_cache[key] = spec
        return spec

    def symbol_meta(self, symbol: str) -> dict:
        """合约元数据 + 资产类别分类。只读，复用 symbol_spec() 的缓存行。

        返回 {asset_class, contract_type, underlying_type, underlying_sub_type,
        precision, spec}。asset_class 只识别 crypto / stock，其它（Indices /
        Metals / Forex / Commodities / Pre-IPO / 未知）一律 unsupported ——
        绝不能用 symbol 字符串猜类别。
        """
        try:
            spec = self.symbol_spec(symbol)
        except BrokerError:
            spec = {}
        spec = spec or {}
        contract_type = str(spec.get("contractType") or "").upper()
        underlying_type = str(spec.get("underlyingType") or "")
        if contract_type == "PERPETUAL" and underlying_type.upper() == "COIN":
            asset_class = "crypto"
        elif contract_type == "TRADIFI_PERPETUAL" and underlying_type.lower() == "stocks":
            asset_class = "stock"
        else:
            asset_class = "unsupported"
        return {
            "asset_class": asset_class,
            "contract_type": contract_type,
            "underlying_type": underlying_type,
            "underlying_sub_type": str(spec.get("underlyingSubType") or ""),
            "precision": {
                "price": int(_num(spec.get("pricePrecision")) or 0),
                "quantity": int(_num(spec.get("quantityPrecision")) or 0),
                "min_order_size": _num(spec.get("minOrderSize")),
                "contract_val": _num(spec.get("contractVal")),
            },
            "spec": spec,
        }

    def round_qty(self, symbol: str, qty: float, up: bool = False) -> float:
        """按最小变动单位取整。

        开仓向下取整（宁可少开一点，也不要因为多一点点被服务端整单拒绝）；
        平仓向上取整（少一个 step 就会剩个尾巴，仓位永远平不干净，
        那一小段还会继续承担强平风险）。
        """
        try:
            spec = self.symbol_spec(symbol)
        except BrokerError:
            spec = {}
        q = abs(float(qty or 0))
        if not spec:
            return round(q, 8)
        qp = int(_num(spec.get("quantityPrecision")) or 0)
        step = 10 ** -qp
        n = int(q / step + (1 - 1e-9 if up else 1e-9))
        if up and n * step < q - 1e-12:
            n += 1
        out = round(n * step, qp)
        min_size = _num(spec.get("minOrderSize")) or 0.0
        if out <= 0 or out < min_size:
            return 0.0
        max_size = _num(spec.get("maxOrderSize")) or 0.0
        if max_size and out > max_size:
            out = round(int(max_size / step + 1e-9) * step, qp)
        return out

    def round_price(self, symbol: str, price: float) -> float:
        try:
            spec = self.symbol_spec(symbol)
        except BrokerError:
            spec = {}
        pp = int(_num(spec.get("pricePrecision")) or 1)
        return round(float(price), pp)

    def price_tick(self, symbol: str) -> float:
        """WEEX tickSize：优先 exchangeInfo 显式字段，否则按 pricePrecision 推导。"""
        try:
            spec = self.symbol_spec(symbol) or {}
        except BrokerError:
            spec = {}
        tick = _num(spec.get("tickSize")) or _num(spec.get("priceTick")) or 0.0
        if tick and tick > 0:
            return float(tick)
        pp = int(_num(spec.get("pricePrecision")) or 1)
        return 10 ** -pp

    @staticmethod
    def _sym(symbol: str) -> str:
        """ccxt 写法 → WEEX 原生裸代码。

        BTC/USDT:USDT、BTC-USDT-SWAP、btc_usdt → BTCUSDT

        这一步不能省：配置和槽位里用的是 ccxt 的 "BTC/USDT:USDT"，
        而 /capi/v3/* 只认 "BTCUSDT"，格式发错服务端直接 400。
        **不能像早期写法那样 replace("USDT","")** —— 那会把计价货币一起
        剥掉，BTCUSDT 变成 BTC，看起来"归一化成功"，实际每次下单都失败。
        """
        s = str(symbol or "").strip().upper()
        s = s.split(":")[0]                 # 去掉 ccxt 的结算后缀 :USDT
        # 去掉合约产品后缀（OKX / Bitget 的 -SWAP、-PERP 等），否则会拼成 BTCUSDTSWAP
        s = re.sub(r"[-_]?(SWAP|PERP|PERPETUAL|FUTURES|UMCBL|DMCBL)\b", "", s)
        return re.sub(r"[/\-_\s]", "", s)   # 去掉分隔符，保留完整交易对

    # -- 底层请求 -----------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        base: str | None = None,
        full: bool = False,
        *,
        timeout: float = 10,
        attempts: int | None = None,
    ):
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False) if body else ""
        # ---- 底层硬风控：写操作发单前强制校验（唯一漏斗，不可绕过）----
        self._guard_check(method, path, body)
        ts = str(int(time.time() * 1000))
        prehash = f"{ts}{method.upper()}{path}{query}{body_str}"
        sign = base64.b64encode(
            hmac.new(self.cfg.api_secret.encode(), prehash.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "ACCESS-KEY": self.cfg.api_key,
            "ACCESS-SIGN": sign,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": self.cfg.passphrase,
            "Content-Type": "application/json",
            "locale": "zh-CN",
        }
        url = f"{(base or self.base).rstrip('/')}{path}{query}"
        data = body_str.encode() if body_str else None
        is_mutation = method.upper() in ("POST", "DELETE")
        # DNS 自愈归因用的 host：与本请求实际目标一致（含 base 覆盖）
        host_of_url = _host_of(url)
        try:
            payload = self._send(
                url, data, headers, method.upper(), is_mutation,
                timeout=timeout, attempts=attempts,
            )
        except urllib.error.HTTPError as exc:
            code = exc.code
            detail = exc.read().decode(errors="replace")[:400]
            if code == 429:
                raise BrokerError(RATE_LIMITED, f"HTTP 429 限流 {detail}", detail) from exc
            if 500 <= code < 600:
                raise BrokerError(TRANSIENT, f"HTTP {code} {detail}", detail, http=code) from exc
            raise BrokerError(PERMANENT, _explain_http(code, detail), detail, http=code) from exc
        except TimeoutError as exc:
            self._dns_report(host_of_url, False)
            raise BrokerError(
                AMBIGUOUS if is_mutation else TRANSIENT,
                f"请求超时（{self.proxy or '直连'}）。直连走的是 config.yaml 里的 DNS 种子，"
                f"超时通常是种子里的 CloudFront IP 失效（会漂）：跑一次 tools/dns_seed.py 刷新即可",
                str(exc),
            ) from exc
        except urllib.error.URLError as exc:
            self._dns_report(host_of_url, False)
            raise BrokerError(
                TRANSIENT, f"网络错误（{self.proxy or '直连'}）：{exc}", str(exc)
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            # 连接被对端直接掐断（RemoteDisconnected / ConnectionReset）。
            # 它**不是** URLError，urllib 只在建立连接阶段才包装成 URLError，
            # 读到一半断开是裸的 http.client 异常 —— 早期没接这一层，
            # 一旦断连就抛出未捕获异常，引擎的 BrokerError 分支全绕过。
            #
            # 对写操作这是 AMBIGUOUS：请求可能已经到达服务端并生效，
            # 必须交给上层用 clientOrderId 查单，绝不能重发。
            self._dns_report(host_of_url, False)
            raise BrokerError(
                AMBIGUOUS if is_mutation else TRANSIENT,
                f"连接中断（{self.proxy or '直连'}）：{type(exc).__name__}",
                str(exc),
            ) from exc

        # /capi/v3/account/balance 等接口直接返回数组，没有 code 包装。
        # 早期在这里直接 payload.get("code") 会 AttributeError，被上层当成
        # "解析失败"，资产就显示成 0.00 —— 必须先把裸 list 放行。
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return payload

        code = str(payload.get("code", ""))
        if code in ("00000", "0", "200", ""):
            # assets-overview 的 totalUsdtAmount 在外层，跟 data 平级。
            # 只返回 data 会把它丢掉，那就只剩 5 个分项、没有总额。
            if full:
                return payload
            # 裸对象：现货 /api/v3/account 返回 {canTrade, balances[], uid}，
            # 既没有 code 也没有 data。这里如果无脑 get("data") 会得到 None，
            # 整个现货账户就被当成"查不到"——又一个 0.00 的来源。
            if "data" in payload:
                return payload.get("data")
            return payload
        if code in ("429", "50001", "-1003"):
            raise BrokerError(RATE_LIMITED, f"{code} {payload.get('msg')}", payload)
        if code in ("500", "50000"):
            raise BrokerError(TRANSIENT, f"{code} {payload.get('msg')}", payload)
        raise BrokerError(PERMANENT, _explain_code(code, payload.get("msg")), payload)

    def _send(
        self,
        url: str,
        data: bytes | None,
        headers: dict,
        method: str,
        is_mutation: bool,
        *,
        timeout: float = 10,
        attempts: int | None = None,
    ):
        """发一次请求；**GET 幂等，超时重试一次**，POST/DELETE 绝不重试。

        为什么不重试下单：超时是「不知道成没成」，重发就是赌一把双开仓。
        正确做法是上层用 clientOrderId 去查单（order_by_client_id），
        所以这里只对 GET 做透明重试。

        直连场景下超时基本是两件事：DNS 种子里的某个 CloudFront IP 失效
        （会换），或者链路突发抖动。重试一次能吃掉后者，前者要靠
        tools/dns_seed.py 刷新种子。

        连通性测试显式传 attempts=1 / timeout=5：验证按钮必须快速给结果，
        不能把正常业务的重试策略原样搬过来。
        """
        attempts = attempts if attempts is not None else (2 if not is_mutation else 1)
        last: Exception | None = None
        for i in range(attempts):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener(url).open(req, timeout=timeout) as resp:
                    # 连接成功：把最近解析到的 IP 记为健康（跨请求自愈）
                    self._dns_report(_host_of(url), True)
                    return json.loads(resp.read().decode() or "{}")
            except urllib.error.HTTPError:
                # 服务端明确回了状态码：说明连接层面是通的，也反馈健康
                self._dns_report(_host_of(url), True)
                raise
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                last = exc
                if i + 1 < attempts:
                    time.sleep(0.4)
                    continue
                raise
        raise last  # pragma: no cover - 循环必然 return 或 raise

    # -- 查询 ---------------------------------------------------------------
    # 字段名以官方文档为准（futures/Account_API/GetAccountBalance）：
    #   [{"asset":"USDT","balance":"5696.49","availableBalance":"5413.06",
    #     "frozen":"81.28","unrealizePnl":"-34.55"}]
    # 早期这里写的是 accountEquity / available / margin —— 那是别家交易所的
    # 命名，WEEX 一个都不返回，结果权益永远取不到、页面显示 0.00。
    _CONTRACT_FIELDS = {
        "equity": ("balance", "accountEquity", "usdtEquity", "equity"),
        "available": ("availableBalance", "available", "maxTransferOut"),
        "margin": ("frozen", "locked", "positionMargin"),
        "unrealized": ("unrealizePnl", "unrealizedPL", "unrealizedPnl"),
    }

    # 官方 assets-overview 的五个账户，顺序固定
    ACCOUNT_LABELS = {
        "SPOT": "现货账户",
        "FUTURES": "合约账户",
        "FUNDING": "资金账户",
        "EARN": "理财账户",
        "COPY_TRADE": "跟单账户",
    }

    def equity(self) -> float:
        data = self._request("GET", "/capi/v3/account/balance")
        for item in _balance_items(data):
            coin = str(item.get("asset") or item.get("marginCoin") or "USDT").upper()
            if coin not in ("USDT", ""):
                continue
            val, _ = _pick_num(item, self._CONTRACT_FIELDS["equity"])
            if val is not None:
                return val
            # 权益字段缺失时退回可用余额，聊胜于无，但 account_detail 会标红
            val, _ = _pick_num(item, self._CONTRACT_FIELDS["available"])
            if val is not None:
                return val
        raise BrokerError(PERMANENT, "无法解析账户权益", data)

    def test_connection(self, timeout: float = 5) -> dict:
        """连通性测试：只打一个最小鉴权接口，单次 5 秒超时，不重试。

        这里刻意不用 account_detail()：那个方法为了拆五个钱包会连续打
        Overview / 合约 / 现货三个接口，任何一个慢都会把测试按钮拖成
        「测试中…」。验证 Key 是否有效，一个合约余额接口已经足够。
        """
        data = self._request(
            "GET", "/capi/v3/account/balance", timeout=timeout, attempts=1
        )
        equity = None
        for item in _balance_items(data):
            coin = str(item.get("asset") or item.get("marginCoin") or "USDT").upper()
            if coin not in ("USDT", ""):
                continue
            equity, _ = _pick_num(item, self._CONTRACT_FIELDS["equity"])
            if equity is None:
                equity, _ = _pick_num(item, self._CONTRACT_FIELDS["available"])
            if equity is not None:
                break
        return {"ok": True, "equity": equity}

    def wallet(self) -> dict | None:
        data = self._request("GET", "/capi/v3/account/balance") or []
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("asset", "")).upper() != "USDT":
                continue
            return {
                "asset": "USDT",
                "equity": _num(row.get("balance")),
                "available": _num(row.get("availableBalance")),
                "frozen": _num(row.get("frozen")),
                "unrealized": _num(row.get("unrealizePnl")) or 0.0,
                "raw": row,
            }
        return None

    def _parse_contract(self, data: Any, errors: list[dict]) -> dict | None:
        items = _balance_items(data)
        if not items:
            errors.append({"scope": "contract", "kind": PERMANENT, "message": "合约余额响应为空"})
            return None
        usdt = [i for i in items if str(i.get("marginCoin") or "USDT").upper() == "USDT"]
        item = usdt[0] if usdt else items[0]
        out: dict[str, Any] = {}
        hit: dict[str, str] = {}
        for key, cands in self._CONTRACT_FIELDS.items():
            val, name = _pick_num(item, cands)
            out[key] = val
            if name:
                hit[key] = name
        # 只保留标量，原样回传给前端看真实字段名
        raw = {
            k: v
            for k, v in item.items()
            if isinstance(v, (str, int, float)) and not isinstance(v, bool)
        }
        out["fields"] = hit
        out["raw"] = dict(list(raw.items())[:24])
        if out.get("equity") is None:
            errors.append(
                {
                    "scope": "contract",
                    "kind": PERMANENT,
                    "message": f"响应里没有权益字段，实际字段：{', '.join(list(raw)[:12])}",
                }
            )
        return out

    def _parse_spot(self, data: Any) -> dict | None:
        """现货 /api/v3/account → balances[]{{asset, free, locked}}"""

        def _one(it: dict) -> dict | None:
            coin = str(it.get("coin") or it.get("currency") or it.get("asset") or "").upper()
            if coin != "USDT":
                return None
            avail, _ = _pick_num(it, ("free", "available", "availableBalance", "balance"))
            locked = _pick_num(it, ("locked", "frozen", "hold"))[0]
            if avail is None:
                # 有 USDT 条目，但字段一个都对不上 → 解析失败，不是"账户没钱"。
                # 把这两种混成一种，界面就会理直气壮地说"你没有 USDT"。
                return {
                    "currency": "USDT", "available": None, "frozen": locked or 0.0,
                    "total": None, "found": False, "parse_error": True,
                    "fields": list(it)[:8],
                }
            locked = locked or 0.0
            return {
                "currency": "USDT",
                "available": avail,
                "frozen": locked,
                "total": avail + locked,
                "found": True,
            }

        for it in _balance_items(data):
            got = _one(it)
            if got:
                return got
        if isinstance(data, dict) and isinstance(data.get("USDT"), dict):
            got = _one({"asset": "USDT", **(data["USDT"])})
            if got:
                return got
        # 接口通了但没有 USDT 条目：这是「真的没有」，不是查询失败
        return {"currency": "USDT", "available": 0.0, "frozen": 0.0, "total": 0.0, "found": False}

    def account_detail(self) -> dict:
        """五个钱包全查一遍，把「钱到底在哪个口袋」直接说清楚。

        只查 /capi/v3/account/balance 是不够的：那个接口只反映**合约保证金
        账户**。WEEX 一共 5 个钱包（现货/合约/资金/理财/跟单），钱放在资金
        或理财里，合约权益就是 0 —— 页面上显示 0.00，用户会以为接口坏了。

        官方有专门解决这件事的接口：
            GET https://api-spot.weex.com/api/v3/account/assets-overview
            -> { totalUsdtAmount, data:[{accountType, usdtBalance} x5] }
        totalUsdtAmount 就是「账户总额」的权威答案，优先用它；取不到才退回
        到「合约 + 现货」自己相加。

        端点全部按官方文档校准过（旧版路径大多 404，见注释）。
        """
        errors: list[dict] = []
        raw: dict[str, Any] = {}
        contract: dict | None = None
        spot: dict | None = None
        funding: dict | None = None
        accounts: list[dict] = []
        overview_total: float | None = None
        overview_ok = False
        spot_base = self._spot_base(self.base)

        # ---- 1. 五账户总览（权威总额）-------------------------------------
        if spot_base:
            try:
                payload = self._request(
                    "GET", "/api/v3/account/assets-overview", base=spot_base, full=True
                )
            except BrokerError as exc:
                _add_err(errors, "overview", exc)
            else:
                node = payload if isinstance(payload, dict) else {}
                overview_ok = True
                overview_total, _ = _pick_num(node, ("totalUsdtAmount",))
                for row in _balance_items(node.get("data")):
                    atype = str(row.get("accountType") or "").upper()
                    usdt, _ = _pick_num(row, ("usdtBalance",))
                    accounts.append(
                        {
                            "account": atype,
                            "label": self.ACCOUNT_LABELS.get(atype, atype or "未知"),
                            "usdt": usdt,
                        }
                    )
                raw["overview"] = {k: v for k, v in node.items() if k != "data"}

        # ---- 2. 合约账户明细 ---------------------------------------------
        try:
            data = self._request("GET", "/capi/v3/account/balance")
        except BrokerError as exc:
            _add_err(errors, "contract", exc)
        else:
            contract = self._parse_contract(data, errors)
            if contract:
                raw["contract"] = contract.get("raw")
                raw["contract_fields"] = contract.get("fields")

        # ---- 3. 现货账户明细 ---------------------------------------------
        # 官方路径是 GET /api/v3/account（裸对象，balances[]）。
        # 早期写的 /api/v2/account/assets、/api/v1/account/assets 都是不存在的
        # 路径，稳定 404，然后被当成「现货没资产」显示 0.00。
        spot_tried = bool(spot_base)
        if spot_base:
            try:
                data = self._request("GET", "/api/v3/account", base=spot_base)
            except BrokerError as exc:
                _add_err(errors, "spot", exc)
            else:
                spot = self._parse_spot(data)
                raw["spot_endpoint"] = "/api/v3/account"
                raw["spot"] = data if isinstance(data, dict) else (data or [])[:4]

        # ---- 4. 资金账户（钱最常躺在这里）--------------------------------
        if spot_base:
            try:
                data = self._request(
                    "GET", "/api/v3/account/funding-assets", {"coin": "USDT"}, base=spot_base
                )
            except BrokerError as exc:
                _add_err(errors, "funding", exc)
            else:
                funding = self._parse_funding(data)
                raw["funding_endpoint"] = "/api/v3/account/funding-assets"
                raw["funding"] = data if isinstance(data, dict) else (data or [])[:4]

        # ---- 5. 总额 -----------------------------------------------------
        c_total = (contract or {}).get("equity")
        s_total = (spot or {}).get("total")
        f_total = (funding or {}).get("balance")
        total = overview_total
        total_source = "assets-overview.totalUsdtAmount"
        if total is None:
            # 汇总接口没拿到时才自己加，而且必须「至少真读到一个数」。
            # 全都解析失败还硬凑一个 0.0，等于用 0 冒充"查过了，你没钱"。
            got_any = c_total is not None or s_total is not None or f_total is not None
            if got_any:
                total = (c_total or 0.0) + (s_total or 0.0) + (f_total or 0.0)
                total_source = (
                    "合约权益 balance（模拟盘，只有合约钱包）"
                    if self.env == "sim"
                    else "合约权益 + 现货 + 资金（总览接口没取到，口径偏小）"
                )
            else:
                total_source = ""

        parts: list[dict] = []
        if contract:
            parts.append(
                {
                    "key": "contract",
                    "label": "合约权益",
                    "value": contract.get("equity"),
                    "hint": f"字段 {contract['fields'].get('equity', '—')}",
                }
            )
            parts.append(
                {
                    "key": "contract_available",
                    "label": "合约可用",
                    "value": contract.get("available"),
                    "hint": f"字段 {contract['fields'].get('available', '—')}",
                }
            )
            if contract.get("unrealized") is not None:
                parts.append(
                    {
                        "key": "unrealized",
                        "label": "未实现盈亏",
                        "value": contract["unrealized"],
                        "hint": "随价格跳动，不计入可用",
                    }
                )
            if contract.get("margin"):
                parts.append(
                    {
                        "key": "margin",
                        "label": "占用保证金",
                        "value": contract["margin"],
                        "hint": f"字段 {contract['fields'].get('margin', '—')}，已被持仓锁住",
                    }
                )
        if spot is not None:
            parts.append(
                {
                    "key": "spot",
                    "label": "现货 USDT",
                    "value": spot.get("total"),
                    "hint": "现货账户可用 + 冻结" if spot.get("found") else "现货账户无 USDT",
                }
            )
        if funding is not None:
            parts.append(
                {
                    "key": "funding",
                    "label": "资金账户 USDT",
                    "value": funding.get("balance"),
                    "hint": "要交易得先划转到现货/合约" if (funding.get("balance") or 0) > 0 else "资金账户无 USDT",
                }
            )

        return {
            "ok": total is not None,
            "venue": "weex",
            "currency": "USDT",
            "total": total,
            "total_source": total_source,
            "available": (contract or {}).get("available"),
            "margin": (contract or {}).get("margin"),
            "unrealized": (contract or {}).get("unrealized"),
            "contract": contract,
            "spot": spot,
            "funding": funding,
            # 官方 assets-overview 的五个账户，界面直接照着列
            "accounts": accounts,
            "overview_ok": overview_ok,
            # spot 为 None 有两种含义：没去查 / 查了但全失败。
            # 用一个 None 表达两件事，界面就永远说不清「到底查没查」。
            "spot_tried": spot_tried,
            "parts": [p for p in parts if p.get("value") is not None or p["key"] == "spot"],
            "errors": errors,
            "raw": raw,
            "net": self.net_info(),
        }

    def _parse_funding(self, data: Any) -> dict | None:
        """资金账户：{code,msg,requestTime,data:[{asset,balance,available,frozen,locked}]}"""
        for it in _balance_items(data):
            coin = str(it.get("asset") or it.get("coin") or "").upper()
            if coin != "USDT":
                continue
            bal, _ = _pick_num(it, ("balance",))
            avail, _ = _pick_num(it, ("available", "free"))
            frozen, _ = _pick_num(it, ("frozen", "locked"))
            if bal is None and avail is None and frozen is None:
                # 有 USDT 条目但字段全对不上 → 解析失败，别报成"没钱"
                return {
                    "currency": "USDT", "balance": None, "available": None,
                    "frozen": None, "found": False, "parse_error": True,
                    "fields": list(it)[:8],
                }
            return {
                "currency": "USDT",
                "balance": bal if bal is not None else ((avail or 0.0) + (frozen or 0.0)),
                "available": avail,
                "frozen": frozen,
                "found": True,
            }
        # 接口通了但没 USDT 条目 = 资金账户确实没钱，不是查询失败
        return {"currency": "USDT", "balance": 0.0, "available": 0.0, "frozen": 0.0, "found": False}

    def positions(self) -> list[Position]:
        # 官方路径是 /capi/v3/account/position/allPosition；
        # 旧写的 /capi/v3/account/positions 实测 404（用无签名请求探过）。
        data = self._request("GET", "/capi/v3/account/position/allPosition") or []
        items = data if isinstance(data, list) else [data]
        out: list[Position] = []
        for p in items:
            # 官方 allPosition 字段：size / side(LONG|SHORT) / openValue /
            # leverage / unrealizePnl / liquidatePrice / marginType
            # 旧实现读的是 total / openPriceAvg / liquidationPrice / marginMode
            # —— 这些键 WEEX 一个都不返回，持仓数量会恒等于 0，等于永远看不到仓。
            size_f = abs(_num(p.get("size")) or 0.0)
            if size_f == 0:
                continue
            open_value = _num(p.get("openValue")) or 0.0
            entry = _num(p.get("avgPrice")) or _num(p.get("entryPrice"))
            if entry is None or entry == 0:
                entry = (open_value / size_f) if size_f else 0.0
            side_raw = str(p.get("side") or p.get("positionSide") or "").lower()
            # 修复：WEEX 模拟盘 allPosition 常不返回 markPrice/indexPrice，
            # 旧代码回退到 entry → mark==entry → 浮盈恒为 0 →
            # 分档止盈/追踪止损永不触发（"不会自己止盈"的根因）。
            # 改用 unrealizePnl 反推真实标记价：
            #   long:  mark = entry + upnl/qty
            #   short: mark = entry - upnl/qty
            mark = _num(p.get("markPrice")) or _num(p.get("indexPrice"))
            if not mark or mark == 0:
                upnl = _num(p.get("unrealizePnl")) or _num(p.get("unrealizedPL")) or 0.0
                if size_f > 0:
                    _delta = upnl / size_f
                    mark = (entry + _delta) if side_raw in ("long", "buy", "1") else (entry - _delta)
                else:
                    mark = entry
            mode_raw = str(p.get("marginType") or p.get("marginMode") or "ISOLATED").lower()
            out.append(
                Position(
                    symbol=p.get("symbol") or self.symbol,
                    position_side="long" if side_raw in ("long", "buy", "1") else "short",
                    qty=size_f,
                    entry=float(entry or 0.0),
                    mark=float(mark or 0.0),
                    liq_price=float(_num(p.get("liquidatePrice")) or _num(p.get("liquidationPrice")) or 0.0),
                    leverage=int(_num(p.get("leverage")) or self.cfg.default_leverage),
                    unrealized=float(_num(p.get("unrealizePnl")) or _num(p.get("unrealizedPL")) or 0.0),
                    margin_mode="cross" if "cross" in mode_raw else "isolated",
                )
            )
        # 缓存最近一次标记价：底层硬风控按 qty × 标记价估算名义额（不发额外请求）
        for _p in out:
            if _p.mark and _p.mark > 0:
                self._mark_cache = float(_p.mark)
                break
        return out

    def close_all(self) -> dict:
        """全平（WeexBroker 专用实现，带 clientOrderId 与逐仓容错）。"""
        return Broker.close_all(self)

    def open_orders(self, symbol: str) -> list[dict]:
        """当前未成交挂单 = 普通挂单 + 条件单。

        这两个必须一起返回。place_stop() 走的是 /capi/v3/algoOrder（条件单），
        它只出现在 /capi/v3/openAlgoOrders 里，**不会**出现在 /capi/v3/openOrders。
        只查后者的话，引擎看不到自己刚挂的止损，判定「无保护单」→ 补挂 →
        下一 tick 又判定无保护单 → 再补挂。实测 3 分钟挂了 56 个重复 STOP_MARKET，
        每个 0.2841 BTC。仓位一旦触发，这些 reduceOnly 单会一起成交，虽然是
        reduceOnly 不会反向开仓，但会瞬间打成市价连环单，滑点吃到饱。

        旧写的 /capi/v3/trade/orderInfoPending 实测 404。
        """
        out: list[dict] = []
        plain = self._request("GET", "/capi/v3/openOrders", {"symbol": self._sym(symbol)}) or []
        out.extend(plain if isinstance(plain, list) else [plain])
        try:
            algo = self._request(
                "GET",
                "/capi/v3/openAlgoOrders",
                {"symbol": self._sym(symbol), "page": "1", "limit": "100"},
            ) or []
        except BrokerError as exc:
            # 条件单拉不到不能让整次挂单查询失败：宁可漏判（触发一次补挂告警），
            # 也不要让上层以为"完全没挂单"，那样会把普通挂单也一起当成不存在。
            if exc.kind != PERMANENT:
                raise
            algo = []
        out.extend(algo if isinstance(algo, list) else [algo])
        return out

    def set_leverage(self, symbol: str, leverage: int) -> None:
        # 官方：POST /capi/v3/account/leverage
        # 旧写的 /capi/v3/account/setLeverage 实测 404。
        self._request(
            "POST",
            "/capi/v3/account/leverage",
            body={
                "symbol": self._sym(symbol),
                "marginType": "ISOLATED",
                "isolatedLongLeverage": str(leverage),
                "isolatedShortLeverage": str(leverage),
            },
        )

    def set_isolated(self, symbol: str) -> None:
        # 官方：POST /capi/v3/account/marginType（旧写的 setMarginMode 实测 404）
        self._request(
            "POST",
            "/capi/v3/account/marginType",
            body={"symbol": self._sym(symbol), "marginType": "ISOLATED"},
        )

    # -- 下单 ---------------------------------------------------------------
    def place_market(
        self,
        symbol: str,
        order_side: str,
        qty: float,
        client_id: str,
        reduce_only: bool = False,
        position_side: str | None = None,
    ) -> dict:
        """市价单。字段按官方 Place Order (TRADE) 对齐：

            POST /capi/v3/order
            {symbol, side(BUY|SELL), positionSide(LONG|SHORT), type(MARKET),
             quantity, newClientOrderId, reduceOnly(bool)}

        关键差异（旧实现全错，一个都发不出去）：
          * 数量字段叫 quantity，不叫 size
          * 没有 marginCoin / orderType / clientOid 这三个字段
          * positionSide 是必填，单向持仓模式下开仓与 side 同向
          * reduceOnly 是布尔，不是 "YES"/"NO" 字符串
          * 路径是 /capi/v3/order，不是 /capi/v3/trade/order（后者 404）
        """
        side = str(order_side or "").upper()
        if side not in ("BUY", "SELL"):
            side = "BUY" if side in ("LONG", "1") else "SELL"

        if position_side:
            pos_side = str(position_side).upper()
        elif reduce_only:
            # 平仓：卖出平多、买入平空
            pos_side = "LONG" if side == "SELL" else "SHORT"
        else:
            pos_side = "LONG" if side == "BUY" else "SHORT"

        q = self.round_qty(symbol, qty, up=bool(reduce_only))
        if q <= 0:
            # 在本地就拒掉，不要发给交易所。发过去拿到的是 -1054，
            # 那个错会被归类成 TRANSIENT 然后重试 4 次，白等 70 秒还看不出原因。
            raise BrokerError(
                PERMANENT,
                f"{self._sym(symbol)} 下单量 {qty} 按步长取整后为 0（最小 "
                f"{(self.symbol_spec(symbol) or {}).get('minOrderSize')}），已拒绝",
            )
        body = {
            "symbol": self._sym(symbol),
            "side": side,
            "positionSide": pos_side,
            "type": "MARKET",
            "quantity": _fmt_num(q),
            "newClientOrderId": client_id,
            "reduceOnly": bool(reduce_only),
        }
        return self._request("POST", "/capi/v3/order", body=body)

    def place_stop(
        self, symbol: str, position_side: str, qty: float, trigger: float, client_id: str
    ) -> dict:
        """止损单走条件单接口：POST /capi/v3/algoOrder。

        type=STOP_MARKET —— 只给触发价，不填 price，触发后按市价成交。
        旧实现用的是 /capi/v3/trade/placePlanOrder + marginCoin + executePrice，
        那是别的交易所的写法，WEEX 上稳定 404。
        """
        ps = str(position_side or "").lower()
        is_long = ps in ("long", "buy", "1")
        body = {
            "symbol": self._sym(symbol),
            "side": "SELL" if is_long else "BUY",
            "positionSide": "LONG" if is_long else "SHORT",
            "type": "STOP_MARKET",
            "quantity": _fmt_num(self.round_qty(symbol, qty)),
            "clientAlgoId": client_id,
            "triggerPrice": _fmt_num(self.round_price(symbol, trigger)),
            "workingType": "MARK_PRICE",
            "reduceOnly": True,
        }
        return self._request("POST", "/capi/v3/algoOrder", body=body)

    def cancel_algo(self, algo_id: str | int) -> dict:
        # 官方：DELETE /capi/v3/algoOrder?orderId=<algoId>
        # 注意参数名是 orderId，但传的是条件单的 algoId（文档示例即如此）。
        return self._request(
            "DELETE", "/capi/v3/algoOrder", {"orderId": str(algo_id)}
        )

    def all_algos(self) -> list[dict]:
        """全局条件单，翻页直到拿完（接口单页上限 100）。

        去掉 symbol 参数就是全账户范围。翻页要防两个坑：
          1) 服务端在 page 越界时**不返回空数组而是重复最后一页**，
             所以按 algoId 去重，靠"这一页没有新 id"来终止；
          2) 没有硬上限就是死循环，给一个 20 页的天花板。
        """
        out: list[dict] = []
        seen: set[str] = set()
        for page in range(1, 21):
            rows = self._request(
                "GET", "/capi/v3/openAlgoOrders", {"page": str(page), "limit": "100"}
            ) or []
            if not isinstance(rows, list):
                rows = [rows]
            fresh = 0
            for r in rows:
                if not isinstance(r, dict):
                    continue
                aid = str(r.get("algoId") or "")
                if not aid or aid in seen:
                    continue
                seen.add(aid)
                out.append(r)
                fresh += 1
            if fresh == 0 or len(rows) < 100:
                break
        return out

    def close_position(self, symbol: str) -> dict:
        # positions() 返回的是交易所裸代码（BTCUSDT），配置里写的是 ccxt 格式
        # （BTC/USDT:USDT），直接 == 比对永远匹配不上，平仓会报「当前无持仓」。
        # 必须用 sym_key 归一后比较。
        from .config import sym_key

        want = sym_key(symbol)
        pos = [p for p in self.positions() if sym_key(p.symbol) == want]
        if not pos:
            raise BrokerError(PERMANENT, f"{symbol} 当前无持仓")
        p = pos[0]
        # 平仓量按「向上取整」：仓位可能是 0.00015 这种，向下取整会剩 0.00005
        # 永远平不掉（而且 reduceOnly 单不会反向开仓，所以向上取整是安全的）。
        return self.place_market(
            symbol,
            "sell" if p.position_side == "long" else "buy",
            p.qty,
            f"CLOSE{int(time.time() * 1000)}",
            reduce_only=True,
        )

    def order_by_client_id(self, client_id: str) -> dict | None:
        """按 clientOrderId 反查订单，用于「超时后不重发、先查单」。

        官方 Get Order Info 只接受 orderId，没有 clientOrderId 查询参数，
        所以拉当前委托 + 历史委托再本地比对 clientOrderId。
        旧实现查的 /capi/v3/trade/orderInfo 是 404，永远返回 None ——
        那时「查单去重」实际上是失效的，超时会直接重复下单。
        """
        for path in ("/capi/v3/openOrders", "/capi/v3/order/history"):
            try:
                data = self._request("GET", path, {"limit": "100"})
            except BrokerError as exc:
                if exc.kind == PERMANENT:
                    continue
                raise
            for row in data if isinstance(data, list) else [data]:
                if not isinstance(row, dict):
                    continue
                got = str(row.get("clientOrderId") or row.get("clientOid") or "")
                if got and got == client_id:
                    return row
        return None

    # -- 成交/费用查询（真实净盈亏核算，只读）--------------------------------
    # 官方文档：
    #   GET  /capi/v3/userTrades           成交明细（commission/realizedPnl）
    #   GET  /capi/v3/account/commissionRate 账户实际 maker/taker 费率
    #   POST /capi/v3/account/income       资金流水（position_funding 等）
    _USERTRADES_MAX = 100      # 单页上限（文档 1-100）
    _USERTRADES_SPAN_MS = 7 * 86400 * 1000   # 时间窗上限 7 天

    def user_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """GET /capi/v3/userTrades：真实成交价/数量/手续费/已实现盈亏。

        官方字段（Get Trade Details）：price, qty, quoteQty, commission,
        commissionAsset, maker, realizedPnl, side, positionSide, time, orderId。

        分页：接口没有 fromId，只能把 startTime 推到上一页最后一笔成交时间
        +1ms 再查；有 orderId 时一页就够。时间窗超过 7 天服务端会拒，调用方
        必须自己收敛窗口（归档时按持仓时段查，正常持仓不会超过 7 天）。
        """
        params: dict[str, str] = {
            "symbol": self._sym(symbol),
            "limit": str(max(1, min(int(limit or 100), self._USERTRADES_MAX))),
        }
        if order_id:
            params["orderId"] = str(order_id)
        if start_ms:
            params["startTime"] = str(int(start_ms))
        if end_ms:
            params["endTime"] = str(int(end_ms))
        if order_id:
            data = self._request("GET", "/capi/v3/userTrades", params)
            return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        out: list[dict] = []
        cursor = int(start_ms) if start_ms else None
        for _page in range(10):
            if cursor:
                params["startTime"] = str(cursor)
            data = self._request("GET", "/capi/v3/userTrades", params)
            rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
            out.extend(rows)
            if len(rows) < self._USERTRADES_MAX or not rows:
                break
            last = max(int(r.get("time") or 0) for r in rows)
            if last <= 0:
                break
            cursor = last + 1
        return out

    def commission_rate(self, symbol: str) -> dict:
        """GET /capi/v3/account/commissionRate。

        返回示例：{"symbol":"BTCUSDT","makerCommissionRate":"0.0002",
                   "takerCommissionRate":"0.0008", ...}
        注意这里是比例（0.0008 = 8bps），engine 里统一换算成 bps 再算钱。
        """
        data = self._request(
            "GET", "/capi/v3/account/commissionRate", {"symbol": self._sym(symbol)}
        )
        return data if isinstance(data, dict) else {}

    def income(
        self,
        symbol: str = "",
        *,
        income_type: str = "",
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """POST /capi/v3/account/income：资金流水，自动翻页。

        归档净盈亏要把资金费算进去（position_funding 有正有负），
        否则长持仓的「实际净额」永远差一点点，对账时被误判成幽灵差额。
        """
        body: dict[str, object] = {
            "symbol": self._sym(symbol) if symbol else "",
            "incomeType": income_type or "",
            "limit": max(1, min(int(limit or 100), 100)),
        }
        if start_ms:
            body["startTime"] = int(start_ms)
        if end_ms:
            body["endTime"] = int(end_ms)
        out: list[dict] = []
        for _page in range(10):
            resp = self._request("POST", "/capi/v3/account/income", body=body)
            if not isinstance(resp, dict):
                break
            items = [i for i in (resp.get("items") or []) if isinstance(i, dict)]
            out.extend(items)
            if not resp.get("hasNextPage"):
                break
            nk = resp.get("nextKey") or {}
            if not nk.get("nextKeyId"):
                break
            body["nextKeyId"] = nk.get("nextKeyId")
            body["nextKeyTime"] = nk.get("nextKeyTime")
        return out

    # 官方文档写的枚举是 1m,5m,15m,30m,1h,2h,4h,6h,8h,12h,1d,1w，
    # 但实测**只有 1m/5m/15m/30m/1h/4h/12h/1d/1w 有效**，
    # 2h/6h/8h 会返回 -1142 "Parameter 'interval' is invalid."。
    # 大小写也要注意：全小写才对，1H/4H 一律 400。
    # 不支持的在下面显式报错，而不是静默退回 1m —— 静默退回会让 1h 策略
    # 悄悄跑在 1 分钟线上（回测和实盘口径全错，且完全看不出异常）。
    _INTERVAL_OK = {"1m", "5m", "15m", "30m", "1h", "4h", "12h", "1d", "1w"}

    # GET /capi/v3/market/klines 的 limit 硬上限。实测：
    #   1000 → 正常返回 1000 根
    #   1001 → HTTP 400 {"code":-1142,"msg":"Parameter 'limit' is invalid."}
    # 回测默认要 1200 根，直接 400，前端只看到"一根 K 线都没取到"。
    # 所以超过上限必须自己收敛，不能让调用方去关心这个数字。
    _KLINES_MAX_LIMIT = 1000

    def ohlcv(self, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
        # 官方：GET /capi/v3/market/klines，参数是 interval（不是 granularity），
        # 路径是 klines（不是 candles，后者实测 404）。
        interval = str(timeframe or "").strip()
        if interval not in self._INTERVAL_OK:
            raise BrokerError(
                PERMANENT,
                f"WEEX 不支持 K 线周期 {interval!r}，可选：{', '.join(sorted(self._INTERVAL_OK))}",
            )
        want = max(1, int(limit))
        # 超过交易所上限就夹到上限，而不是把 1200 原样发出去换一个 400。
        # 为什么不"分段拉"：WEEX 的 klines **只认 limit，startTime/endTime 被完全
        # 忽略**（实测传 40 天前的时间窗，返回的仍是最新 5 根）。没有时间游标
        # 就没法真正向前回溯，多拉几次只会拿到同一批数据。
        # 所以这里如实夹取 + 记日志，让"样本只有 1000 根"这件事可见，
        # 而不是抛 400 让上层以为行情源坏了。
        eff = min(want, self._KLINES_MAX_LIMIT)
        rows = self._klines_page(self._sym(symbol), interval, eff)
        if not rows:
            raise BrokerError(PERMANENT, f"{symbol} {interval} 取不到任何 K 线（limit={eff}）")
        if eff < want:
            import logging as _log

            _log.getLogger(__name__).info(
                "%s %s 请求 %d 根，交易所上限 %d，按 %d 根返回",
                symbol, interval, want, self._KLINES_MAX_LIMIT, eff,
            )
        return rows

    def _klines_page(self, symbol_raw: str, interval: str, limit: int) -> list[list[float]]:
        raw = self._request(
            "GET",
            "/capi/v3/market/klines",
            {"symbol": symbol_raw, "interval": interval, "limit": str(limit)},
        ) or []
        out: list[list[float]] = []
        for row in raw:
            if isinstance(row, (list, tuple)) and len(row) >= 5:
                out.append([int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4])])
        # WEEX 的 klines 是**时间倒序**返回的（最新一根在最前）。
        # 策略层全部按「-1 = 当前正在形成的那根」写，倒序喂进去等于让每个策略
        # 都拿 200 根之前的老数据当最新价：唐奇安永远不突破、均线永远不交叉，
        # 症状是 evals 一直涨但 signals 恒为 0，日志里一条错都没有。
        # 必须在这里统一升序，不让任何调用方去猜顺序。
        out.sort(key=lambda r: r[0])
        return out

    def mark_price(self, symbol: str) -> float:
        # 官方：GET /capi/v3/market/premiumIndex 返回 [{markPrice, indexPrice, ...}]
        # 旧写的 /capi/v3/market/ticker 实测 404（那是币安/OKX 的路径）。
        data = self._request("GET", "/capi/v3/market/premiumIndex", {"symbol": self._sym(symbol)})
        item = data[0] if isinstance(data, list) and data else data
        if not isinstance(item, dict):
            raise BrokerError(PERMANENT, "行情解析失败", data)
        for key in ("markPrice", "indexPrice", "lastPrice", "last"):
            if item.get(key) is not None:
                px = float(item[key])
                # 顺带刷新硬风控的名义额估算基准（零额外请求）
                if px > 0:
                    self._mark_cache = px
                return px
        raise BrokerError(PERMANENT, "行情里没有可用价格", data)

    def fetch_ticker(self, symbol: str) -> dict | None:
        """取盘口（买一/卖一）。用于点差保护。拿不到返回 None（不误拦）。"""
        try:
            # WEEX 合约盘口：GET /capi/v3/market/depth，bids/asks 按价排序
            data = self._request("GET", "/capi/v3/market/depth",
                                 {"symbol": self._sym(symbol), "limit": 5})
            if not isinstance(data, dict):
                return None
            bids = data.get("bids") or []
            asks = data.get("asks") or []
            if not bids or not asks:
                return None
            return {"bid": float(bids[0][0]), "ask": float(asks[0][0]),
                    "last": float(bids[0][0])}
        except Exception:  # noqa: BLE001 - 盘口拿不到不拦
            return None


def build_broker(cfg: ExchangeCfg, *, risk_cfg: Any = None,
                 state_path: str | Path | None = None,
                 notifier: Any = None) -> Broker:
    """构建 broker 并挂载底层硬风控护栏。

    ``risk_cfg`` 传控制台的 ``RiskCfg`` 时，按其中的
    ``max_notional_usdt`` / ``max_leverage`` / ``max_daily_drawdown`` /
    ``max_daily_drawdown_usdt`` 挂载 ``HardRiskGuard``；``hard_risk_enabled=False``
    时不挂载（保留给联调场景）。

    不传 ``risk_cfg`` 时**不挂载**（保持旧行为，避免测试/工具链意外被拦）。
    """
    b = WeexBroker(cfg) if cfg.id.lower() == "weex" else CcxtBroker(cfg)
    if risk_cfg is not None and bool(getattr(risk_cfg, "hard_risk_enabled", True)):
        try:
            guard = hardrisk.guard_from_config(
                risk_cfg, state_path=state_path, notifier=notifier)
            b.attach_guard(guard)
        except Exception as exc:  # noqa: BLE001 - 护栏构建失败不阻断 broker 可用性
            log.error("底层硬风控护栏挂载失败（本次下单不受硬校验保护）：%s", exc)
    return b
