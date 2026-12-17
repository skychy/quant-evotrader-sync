# -*- coding: utf-8 -*-
"""EvoTrader 控制台下单适配层。

设计原则
--------
1. **直接对接现有控制台 broker，不做任何域名/环境切换**：
   控制台的 ``build_broker(exchange_cfg)`` 已经管好了 api-sim/api-contract
   切换、DNS 种子直连、签名。本模块只是把控制台的 broker 暴露给进化引擎，
   加一层「配置护栏 + 失败降级」，零协议重复实现。
2. **环境跟随控制台运行实例**：sim 8788 进程里控制台 broker 就是模拟盘，
   live 8787 进程里就是实盘。evolve 不关心也不切换。
3. **默认关闭**：``order_enabled=False`` 时所有下单方法直接抛
   ``BrokerDisabled``；控制台不可用（缺 Key 等）时降级，绝不影响
   learning/paper 主流程。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("tradeagent.evolve.broker")


class BrokerDisabled(RuntimeError):
    """适配层未启用，或控制台 broker 不可用。"""


class BrokerBlocked(RuntimeError):
    """风控护栏拦截（越界，拒绝下单）。"""


@dataclass
class RiskGuard:
    """下单前的本地风控护栏（预检，不依赖交易所侧风控）。"""

    max_notional_pct: float = 0.20      # 单笔名义额占权益上限
    max_positions: int = 3              # 最大同时持仓数
    max_daily_loss_pct: float = 0.06    # 当日亏损占权益上限
    day_start_equity: float | None = None
    day_key: str = ""
    placed: int = 0
    rejected: int = 0
    last_reason: str = ""

    def _roll_day(self, equity: float) -> None:
        today = time.strftime("%Y-%m-%d", time.localtime())
        if self.day_key != today:
            self.day_key = today
            self.day_start_equity = float(equity)

    def check(self, *, equity: float, open_positions: int,
              notional: float) -> tuple[bool, str]:
        """返回 (放行?, 原因)。越界记 rejected 并拒绝。"""
        if not equity or equity <= 0:
            self.rejected += 1
            self.last_reason = "权益未知或非正，拒绝下单"
            return False, self.last_reason
        self._roll_day(equity)
        if self.day_start_equity and self.day_start_equity > 0:
            drawdown = (self.day_start_equity - equity) / self.day_start_equity
            if drawdown >= self.max_daily_loss_pct:
                self.rejected += 1
                self.last_reason = (f"当日亏损 {drawdown:.2%} 达上限 "
                                    f"{self.max_daily_loss_pct:.2%}，拒绝新开仓")
                return False, self.last_reason
        if open_positions >= self.max_positions:
            self.rejected += 1
            self.last_reason = (f"持仓 {open_positions} 达上限 "
                                f"{self.max_positions}，拒绝新开仓")
            return False, self.last_reason
        if notional > 0 and notional > equity * self.max_notional_pct:
            self.rejected += 1
            self.last_reason = (f"单笔名义额 {notional:.2f} 超权益 {equity:.2f} 的 "
                                f"{self.max_notional_pct:.0%}，拒绝下单")
            return False, self.last_reason
        return True, "ok"

    def mark_placed(self) -> None:
        self.placed += 1

    def snapshot(self) -> dict:
        return {
            "max_notional_pct": self.max_notional_pct,
            "max_positions": self.max_positions,
            "max_daily_loss_pct": self.max_daily_loss_pct,
            "placed": self.placed,
            "rejected": self.rejected,
            "last_reason": self.last_reason,
        }


class ConsoleBroker:
    """把控制台 broker 包成进化引擎可用的最小安全面。

    - ``console_cfg``：控制台 exchange 配置（``tradeagent.config.ExchangeCfg``），
      与控制台同一进程同一份配置，环境（sim/live）跟随控制台运行实例。
    - 控制台不可用时降级：``available=False``，下单抛 BrokerDisabled。
    """

    def __init__(self, *, enabled: bool, risk: RiskGuard,
                 notional_usdt: float, console_cfg: Any = None,
                 broker: Any = None):
        self.enabled = bool(enabled)
        self.risk = risk
        self.notional_usdt = float(notional_usdt)
        self._console_cfg = console_cfg
        self._broker = broker
        self._init_error = ""
        if not self.enabled:
            self._init_error = "真实下单未启用（live.order_enabled=false）"
            return
        if self._broker is None:
            self._broker = self._build_broker(console_cfg)
        if self._broker is None:
            self._init_error = (self._init_error
                                or "控制台 broker 不可用（缺 Key 或模块缺失）")

    @staticmethod
    def _build_broker(console_cfg: Any) -> Any:
        try:
            from tradeagent.broker import build_broker  # 控制台同包
        except Exception as exc:  # noqa: BLE001 - 独立进程无控制台 broker
            log.warning("evolve 下单适配层不可用（无控制台 broker）：%s", exc)
            return None
        if console_cfg is None:
            log.warning("evolve 下单适配层不可用：控制台 exchange 配置缺失")
            return None
        try:
            return build_broker(console_cfg)
        except Exception as exc:  # noqa: BLE001 - 缺 Key 等，降级
            log.warning("evolve 下单适配层构建失败（降级为不下单）：%s", exc)
            return None

    @property
    def available(self) -> bool:
        return self.enabled and self._broker is not None and not self._init_error

    @property
    def symbol(self) -> str:
        sym = getattr(self._console_cfg, "symbol", "")
        return str(sym or "BTC/USDT:USDT")

    @property
    def env(self) -> str:
        """跟随控制台 broker 的 env（sim/live），evolve 不切换。"""
        if self._broker is not None:
            return str(getattr(self._broker, "env", "") or "")
        return ""

    def status(self) -> dict:
        out = {"enabled": self.enabled, "available": self.available,
               "env": self.env, "symbol": self.symbol,
               "notional_usdt": self.notional_usdt,
               "init_error": self._init_error,
               "risk": self.risk.snapshot()}
        if self._broker is not None and hasattr(self._broker, "net_info"):
            try:
                out["net"] = self._broker.net_info()
            except Exception:  # noqa: BLE001
                pass
        return out

    # ---------- 只读 ----------
    def equity(self) -> float:
        if not self.available:
            return 0.0
        try:
            return float(self._broker.equity() or 0.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("evolve 查询权益失败：%s", exc)
            return 0.0

    def positions(self) -> list:
        if not self.available:
            return []
        try:
            return list(self._broker.positions() or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("evolve 查询持仓失败：%s", exc)
            return []

    # ---------- 写（下单） ----------
    def place_market(self, side: str, qty: float, *, client_id: str,
                     reduce_only: bool = False,
                     price_hint: float | None = None,
                     confirm: str = "",
                     skip_risk: bool = False) -> dict:
        """市价开/平仓（buy/sell）。下单前过护栏 + 实盘确认词。

        skip_risk 仅供 paper 模式 + env=sim 的模拟盘试错使用（由调用方双校验后传入）。
        硬红线：env=live 时无论 skip_risk 为何值都强制执行护栏，绝不跳过。
        live 路径不传该参数（默认 False），风控检查原封不动。
        """
        self._assert_writable(confirm)
        # 仅当显式 skip_risk 且 env=sim 时跳过本地护栏；live 环境永不跳过。
        if not (skip_risk and str(self.env).strip().lower() == "sim"):
            equity = self.equity()
            open_positions = len(self.positions())
            notional = abs(float(qty)) * float(price_hint or 0.0)
            ok, reason = self.risk.check(
                equity=equity, open_positions=open_positions, notional=notional)
            if not ok:
                log.warning("evolve 下单被风控拦截：%s", reason)
                raise BrokerBlocked(reason)
        else:
            log.info("evolve paper/sim 试错：跳过本地护栏（env=%s）", self.env)
        try:
            result = self._broker.place_market(
                self.symbol, side, qty, client_id, reduce_only=reduce_only)
        except Exception as exc:  # noqa: BLE001 - 交易所错误上抛记账
            log.warning("evolve 市价下单失败（%s %s %s）：%s",
                        self.symbol, side, qty, exc)
            raise
        self.risk.mark_placed()
        log.info("evolve 市价下单成功：%s %s %s（client_id=%s, env=%s）",
                 self.symbol, side, qty, client_id, self.env)
        return result if isinstance(result, dict) else {"ok": True}

    def close_position(self, *, confirm: str = "") -> dict:
        """全平当前 symbol 持仓。"""
        self._assert_writable(confirm)
        try:
            result = self._broker.close_position(self.symbol)
        except Exception as exc:  # noqa: BLE001
            log.warning("evolve 平仓失败（%s）：%s", self.symbol, exc)
            raise
        log.info("evolve 平仓成功：%s（env=%s）", self.symbol, self.env)
        return result if isinstance(result, dict) else {"ok": True}

    # ---------- 内部 ----------
    def _assert_writable(self, confirm: str) -> None:
        if not self.enabled:
            raise BrokerDisabled(self._init_error or "真实下单未启用")
        if not self.available:
            raise BrokerDisabled(self._init_error or "控制台 broker 不可用")
        # 实盘（控制台 env=live）双重批准：需显式确认词 LIVE
        if self.env == "live" and str(confirm or "").strip().upper() != "LIVE":
            raise BrokerBlocked("实盘下单需在 confirm 字段输入确认词 LIVE")


def build_console_broker(*, enabled: bool, risk: RiskGuard,
                         notional_usdt: float, console_cfg: Any = None,
                         broker: Any = None) -> ConsoleBroker:
    """工厂：给 engine 用。broker 参数仅供测试注入 mock。"""
    return ConsoleBroker(enabled=enabled, risk=risk,
                         notional_usdt=notional_usdt,
                         console_cfg=console_cfg, broker=broker)
