# -*- coding: utf-8 -*-
"""执行后端抽象：纸面成交（PaperExecutor）与 WEEX 沙盒实盘（WeexBrokerExecutor）。

设计原则
--------
1. **零协议重复实现**：``WeexBrokerExecutor`` 只桥接控制台已经验证过的
   ``tradeagent.broker.WeexBroker``（含 DNS 种子直连、签名、api-sim 域名切换），
   本模块不碰 HTTP 细节。
2. **精度对齐是硬约束**：下单数量必须过 ``round_qty``、止盈止损价格必须过
   ``round_price`` 再发单。WEEX 对 ``1e-04`` 这种科学计数法与超精度数量
   一律 400 拒绝，本地先对齐能避免整单失败。
3. **双锁安全（严守 AGENTS.md 红线）**：
   - ``order_enabled=True`` 时默认只允许 ``sandbox=True``（WEEX 模拟环境）；
   - 切真金白银实盘必须 **同时** 满足 ``sandbox=False`` 且
     ``live_confirm == "LIVE_WEEX_CONFIRMED"``，否则抛 ``LiveSafetyError``。
4. **对账优先**：``reconcile()`` 以交易所真实状态为准，发现「本地有仓、
   交易所没仓」立刻判定为外部止损/手动平仓，交给上层清理本地状态。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("tradeagent.evo.executor")

# 实盘二次确认的魔法串（缺一不可，避免误配置直接开真盘）
LIVE_CONFIRM_TOKEN = "LIVE_WEEX_CONFIRMED"


class ExecutorError(RuntimeError):
    """执行后端不可用或下单失败。"""


class LiveSafetyError(ExecutorError):
    """双锁校验未通过：拒绝初始化实盘执行器。"""


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class FillResult:
    ok: bool
    qty: float = 0.0
    price: float = 0.0
    order_id: str = ""
    client_id: str = ""
    reason: str = ""


@dataclass
class PositionSnapshot:
    """交易所真实持仓（与本地内存仓位对账用）。"""
    symbol: str
    side: str          # long / short
    qty: float
    entry: float
    mark: float = 0.0

    @property
    def key(self) -> tuple[str, str]:
        return (_norm_symbol(self.symbol), self.side)


@dataclass
class ReconcileResult:
    """一次对账的结果。"""
    local_positions: int = 0
    exchange_positions: int = 0
    externally_closed: list[PositionSnapshot] = field(default_factory=list)
    adopted: list[PositionSnapshot] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.externally_closed)


def _norm_symbol(symbol: str) -> str:
    """ccxt 写法 → 裸代码，仅用于对账时的键归一（不用于发单）。"""
    s = str(symbol or "").strip().upper()
    for sep in ("/", "-", "_", ":"):
        s = s.replace(sep, "")
    return s


# --------------------------------------------------------------------------- #
# 抽象接口
# --------------------------------------------------------------------------- #
class BaseExecutor:
    """统一执行接口。子类实现四个动作 + 一个对账。"""

    name = "base"

    # ---------- 能力声明 ----------
    @property
    def touches_exchange(self) -> bool:
        """是否真正触达交易所（纸面成交为 False）。"""
        return False

    @property
    def available(self) -> bool:
        return True

    def status(self) -> dict:
        return {"backend": self.name, "available": self.available,
                "touches_exchange": self.touches_exchange}

    # ---------- 交易动作 ----------
    def place_entry(self, *, side: str, qty: float, kind: str, entry: float,
                    stop: float, tp1: float, tp2: float,
                    client_id: str) -> FillResult:
        raise NotImplementedError

    def place_stop(self, *, position_side: str, qty: float, trigger: float,
                   client_id: str) -> FillResult:
        raise NotImplementedError

    def close_position(self, *, position_side: str, qty: float,
                       client_id: str) -> FillResult:
        raise NotImplementedError

    # ---------- 只读查询 ----------
    def positions(self) -> list[PositionSnapshot]:
        return []

    def open_orders(self, symbol: str) -> list[dict]:
        return []

    # ---------- 对账 ----------
    def reconcile(self, local: list[PositionSnapshot]) -> ReconcileResult:
        """以交易所真实持仓为准，找出「本地有、交易所没有」的外部平仓。"""
        res = ReconcileResult(local_positions=len(local))
        try:
            exchange = self.positions()
        except Exception as exc:  # noqa: BLE001 - 拉不到持仓不能误判平仓
            res.notes.append(f"交易所持仓查询失败，本次跳过对账：{exc}")
            log.warning("对账跳过：%s", exc)
            return res
        res.exchange_positions = len(exchange)
        ex_map = {p.key: p for p in exchange}
        for lp in local:
            if lp.key not in ex_map:
                res.externally_closed.append(lp)
        for ep in exchange:
            if ep.key not in {lp.key for lp in local}:
                res.adopted.append(ep)
        if res.externally_closed:
            log.warning("对账发现 %d 个本地仓位在交易所已不存在（外部平仓/止损）",
                        len(res.externally_closed))
        return res


# --------------------------------------------------------------------------- #
# 纸面成交：保持原有行为，不触达交易所
# --------------------------------------------------------------------------- #
class PaperExecutor(BaseExecutor):
    """纸面成交。挂单/成交/止盈止损全部由 sim.engine 按收盘 K 线模拟。

    本执行器只做「记账占位」，不发送任何网络请求；保留它是为了让 live.py
    不必在 paper 模式下写 if/else。
    """

    name = "paper"

    def __init__(self, *, symbol: str = "BTC/USDT:USDT"):
        self.symbol = symbol
        self._fills: list[FillResult] = []

    @property
    def touches_exchange(self) -> bool:
        return False

    def place_entry(self, *, side: str, qty: float, kind: str, entry: float,
                    stop: float, tp1: float, tp2: float,
                    client_id: str) -> FillResult:
        # 纸面：不改价格、不做步长对齐，成交由 sim.engine 的 _fill_pending 判定。
        out = FillResult(ok=True, qty=float(qty), price=float(entry),
                         client_id=client_id, reason="paper")
        self._fills.append(out)
        return out

    def place_stop(self, *, position_side: str, qty: float, trigger: float,
                   client_id: str) -> FillResult:
        out = FillResult(ok=True, qty=float(qty), price=float(trigger),
                         client_id=client_id, reason="paper")
        self._fills.append(out)
        return out

    def close_position(self, *, position_side: str, qty: float,
                       client_id: str) -> FillResult:
        out = FillResult(ok=True, qty=float(qty), client_id=client_id, reason="paper")
        self._fills.append(out)
        return out


# --------------------------------------------------------------------------- #
# WEEX 沙盒实盘：桥接控制台 WeexBroker
# --------------------------------------------------------------------------- #
class WeexBrokerExecutor(BaseExecutor):
    """桥接 ``tradeagent.broker.WeexBroker``，带精度对齐与双锁校验。

    精度对齐（硬约束）：
      - 数量 → ``broker.round_qty(symbol, qty)``（开仓向下取整，平仓向上取整）
      - 止损/止盈/触发价 → ``broker.round_price(symbol, price)``
    取整后为 0 的数量直接本地拒绝，不发请求（避免 -1054 错误被当成瞬时故障重试）。
    """

    name = "weex_broker"

    def __init__(self, broker: Any, *, symbol: str, sandbox: bool = True,
                 live_confirm: str = "", risk_per_trade_usdt: float = 0.0,
                 max_notional_usdt: float = 0.0):
        # ---- 双锁：先校验，再赋值（失败即抛，不留下半初始化实例） ----
        if not sandbox and str(live_confirm or "") != LIVE_CONFIRM_TOKEN:
            raise LiveSafetyError(
                "拒绝初始化实盘执行器：sandbox=false 时必须同时显式声明 "
                f'live_confirm="{LIVE_CONFIRM_TOKEN}"。'
                "当前 sandbox=false 且 live_confirm 未匹配，为避免误开真金白银实盘，已拦截。")
        if broker is None:
            raise ExecutorError("WeexBrokerExecutor 需要可用的 WeexBroker 实例")
        self.broker = broker
        self.symbol = symbol
        self.sandbox = bool(sandbox)
        self.live_confirm = str(live_confirm or "")
        # 等风险仓位：risk_per_trade_usdt>0 时按「风险额/止损距离」定仓位
        self.risk_per_trade_usdt = max(0.0, float(risk_per_trade_usdt or 0.0))
        # 单笔最大名义额上限（USDT）；0=不限制（由底层硬风控兜底）
        self.max_notional_usdt = max(0.0, float(max_notional_usdt or 0.0))
        self._error = ""

    # ---------- 能力声明 ----------
    @property
    def touches_exchange(self) -> bool:
        return True

    @property
    def available(self) -> bool:
        return self.broker is not None

    def status(self) -> dict:
        out = {"backend": self.name, "available": self.available,
               "touches_exchange": True, "sandbox": self.sandbox,
               "env": getattr(self.broker, "env", "") if self.broker else "",
               "symbol": self.symbol, "error": self._error}
        return out

    # ---------- 精度对齐小工具 ----------
    def _rq(self, qty: float, *, up: bool = False) -> float:
        """数量按品种步长取整；round_qty 支持 up 参数时透传（平仓向上）。"""
        try:
            return float(self.broker.round_qty(self.symbol, qty, up=up))
        except TypeError:
            # 某些 Broker 实现的签名没有 up 关键字
            return float(self.broker.round_qty(self.symbol, qty))

    def _rp(self, price: float) -> float:
        return float(self.broker.round_price(self.symbol, price))

    def _size_by_risk(self, qty: float, entry: float, stop: float) -> float:
        """等风险仓位：risk_per_trade_usdt>0 且止损有效时按风险额定仓。

        公式：qty = risk_per_trade_usdt / abs(entry - stop)
        结果再受 max_notional_usdt 封顶（名义额 = qty × entry），
        最后交给 round_qty 向下取整。
        不满足条件（risk<=0 或止损无效）时返回原 qty（沿用固定名义额模式）。
        """
        if self.risk_per_trade_usdt <= 0:
            return qty
        try:
            e = abs(float(entry or 0.0))
            s = abs(float(stop or 0.0))
        except (TypeError, ValueError):
            return qty
        if e <= 0 or s <= 0 or abs(e - s) <= 0:
            return qty
        q = self.risk_per_trade_usdt / abs(e - s)
        # 名义额上限封顶
        if self.max_notional_usdt > 0 and e > 0:
            cap_qty = self.max_notional_usdt / e
            q = min(q, cap_qty)
        return q

    # ---------- 交易动作 ----------
    def place_entry(self, *, side: str, qty: float, kind: str, entry: float,
                    stop: float, tp1: float, tp2: float,
                    client_id: str) -> FillResult:
        """开仓：市价（市价单不需要 entry 价），随后由上层挂止损。

        数量优先走等风险仓位（risk_per_trade_usdt>0 且止损有效），
        否则沿用固定名义额换算的 qty。均过 round_qty（向下），
        止损/止盈价格过 round_price 后回传给调用方
        （本方法返回对齐后的 qty/price，供上层写日志与挂保护单）。
        """
        q = self._rq(self._size_by_risk(qty, entry, stop), up=False)
        if q <= 0:
            reason = (f"{self.symbol} 数量 {qty} 按步长取整后为 0（低于最小下单量），"
                      "已本地拒绝，未发送请求")
            log.warning(reason)
            return FillResult(ok=False, qty=0.0, reason=reason, client_id=client_id)
        try:
            resp = self.broker.place_market(
                self.symbol,
                "BUY" if str(side).lower() in ("buy", "long", "1") else "SELL",
                q, client_id)
        except Exception as exc:  # noqa: BLE001 - 下单失败交由上层记录
            self._error = str(exc)[:300]
            log.warning("开仓失败：%s", self._error)
            return FillResult(ok=False, qty=q, reason=self._error, client_id=client_id)
        # 精度对齐后的止损/止盈（供上层落账与挂保护单）
        stop_p = self._rp(stop) if stop else 0.0
        tp1_p = self._rp(tp1) if tp1 else 0.0
        tp2_p = self._rp(tp2) if tp2 else 0.0
        oid = _pick_order_id(resp)
        log.info("开仓已发：%s qty=%s stop=%s tp1=%s tp2=%s id=%s",
                 self.symbol, q, stop_p, tp1_p, tp2_p, oid)
        return FillResult(ok=True, qty=q, price=float(entry or 0.0),
                          order_id=oid, client_id=client_id, reason="weex")

    def place_stop(self, *, position_side: str, qty: float, trigger: float,
                   client_id: str) -> FillResult:
        """挂止损条件单：数量向上取整（少一个 step 会剩尾巴），触发价过 round_price。"""
        q = self._rq(qty, up=True)
        if q <= 0:
            reason = f"{self.symbol} 止损数量 {qty} 取整后为 0，已本地拒绝"
            log.warning(reason)
            return FillResult(ok=False, qty=0.0, reason=reason, client_id=client_id)
        tp = self._rp(trigger)
        try:
            resp = self.broker.place_stop(
                self.symbol, str(position_side).lower(), q, tp, client_id)
        except Exception as exc:  # noqa: BLE001
            self._error = str(exc)[:300]
            log.warning("止损挂单失败：%s", self._error)
            return FillResult(ok=False, qty=q, price=tp, reason=self._error,
                              client_id=client_id)
        oid = _pick_order_id(resp)
        log.info("止损已挂：%s qty=%s trigger=%s id=%s", self.symbol, q, tp, oid)
        return FillResult(ok=True, qty=q, price=tp, order_id=oid,
                          client_id=client_id, reason="weex")

    def close_position(self, *, position_side: str, qty: float,
                       client_id: str) -> FillResult:
        """市价平仓（reduceOnly）。数量向上取整，确保平干净。"""
        q = self._rq(qty, up=True)
        if q <= 0:
            return FillResult(ok=False, qty=0.0, client_id=client_id,
                              reason="平仓数量取整后为 0")
        is_long = str(position_side).lower() in ("long", "buy", "1")
        try:
            resp = self.broker.place_market(
                self.symbol, "SELL" if is_long else "BUY", q, client_id,
                reduce_only=True)
        except Exception as exc:  # noqa: BLE001
            self._error = str(exc)[:300]
            log.warning("平仓失败：%s", self._error)
            return FillResult(ok=False, qty=q, reason=self._error, client_id=client_id)
        return FillResult(ok=True, qty=q, order_id=_pick_order_id(resp),
                          client_id=client_id, reason="weex")

    # ---------- 只读查询 ----------
    def positions(self) -> list[PositionSnapshot]:
        rows = self.broker.positions() or []
        out: list[PositionSnapshot] = []
        for p in rows:
            # 控制台 Position 是 dataclass；兼容 dict 便于测试 mock
            sym = _attr(p, "symbol", self.symbol)
            if _norm_symbol(sym) != _norm_symbol(self.symbol):
                continue
            out.append(PositionSnapshot(
                symbol=sym,
                side=str(_attr(p, "position_side", "long")).lower(),
                qty=float(_attr(p, "qty", 0.0) or 0.0),
                entry=float(_attr(p, "entry", 0.0) or 0.0),
                mark=float(_attr(p, "mark", 0.0) or 0.0),
            ))
        return out

    def open_orders(self, symbol: str) -> list[dict]:
        try:
            return list(self.broker.open_orders(symbol) or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("挂单查询失败：%s", exc)
            return []


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _pick_order_id(resp: Any) -> str:
    """从交易所响应里挑出订单号（不同接口字段名不一致）。"""
    if not isinstance(resp, dict):
        return ""
    for key in ("orderId", "order_id", "algoId", "algo_id", "clientOrderId",
                "newClientOrderId", "clientAlgoId"):
        v = resp.get(key)
        if v:
            return str(v)
    # 有些接口把结果裹在 data 里
    data = resp.get("data")
    if isinstance(data, dict):
        return _pick_order_id(data)
    return ""


# --------------------------------------------------------------------------- #
# 工厂：双锁校验 + 后端选择
# --------------------------------------------------------------------------- #
def build_executor(*, backend: str = "paper", symbol: str = "BTC/USDT:USDT",
                   order_enabled: bool = False, sandbox: bool = True,
                   live_confirm: str = "", broker: Any = None,
                   risk_per_trade_usdt: float = 0.0,
                   max_notional_usdt: float = 0.0) -> BaseExecutor:
    """按配置构建执行后端。

    backend:
      - "paper"      → PaperExecutor（默认，永不触达交易所）
      - "weex" / "weex_broker" → WeexBrokerExecutor

    双锁规则（仅当 order_enabled=True 时才可能进入 weex 分支）：
      - sandbox=True  → 放行（WEEX 模拟环境）
      - sandbox=False → 必须 live_confirm == LIVE_CONFIRM_TOKEN，否则 LiveSafetyError

    等风险仓位：
      - risk_per_trade_usdt>0 → 按「风险额/止损距离」定仓（再受 max_notional_usdt 封顶）
      - 否则沿用固定名义额（notional_usdt / entry）
    """
    b = str(backend or "paper").lower()
    if b in ("paper", "paperexecutor", ""):
        return PaperExecutor(symbol=symbol)
    if b in ("weex", "weex_broker", "weexbroker"):
        if not order_enabled:
            # 未开总开关时静默降级为纸面，避免误下单
            log.info("order_enabled=False，WEEX 后端降级为纸面成交")
            return PaperExecutor(symbol=symbol)
        return WeexBrokerExecutor(broker, symbol=symbol, sandbox=sandbox,
                                  live_confirm=live_confirm,
                                  risk_per_trade_usdt=risk_per_trade_usdt,
                                  max_notional_usdt=max_notional_usdt)
    raise ExecutorError(f"未知执行后端：{backend!r}（支持 paper / weex）")
