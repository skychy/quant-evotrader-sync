# -*- coding: utf-8 -*-
"""底层硬风控熔断器（Hard Risk Guard）。

设计原则
--------
1. **不可绕过**：挂载在 ``WeexBroker._request`` 发单唯一漏斗上。无论上层是
   策略引擎、AI 决策、还是手动/QQ 指令，只要走 broker 发单，就必须先过这里。
   上层风控（``risk.plan_entry``）是「事前计算」，本模块是「最后一道闸门」。
2. **失败即拒绝**：任何校验异常（权益取不到、配置缺失）都按拒绝处理，
   绝不因为「拿不到数据」就放行 —— 那是风控最典型的失效方式。
3. **熔断不可自愈**：日内回撤触发后，写入内存 + 状态文件双份标志，
   当天所有新开仓一律拒绝；只有显式 ``reset()``（人工复位）才能解除。
4. **平仓不受限**：熔断后仍允许 ``close_position`` / ``close_all``，
   否则会出现「熔断了但仓位平不掉」的死局。

为什么不做在 engine 层
----------------------
engine 层已有 ``_update_breaker``，但它只在「轮询到权益」时判定，
且依赖 engine 正常运转。若 engine 崩溃、或用别的入口（如 evotrader 的
执行器）直接调 broker，engine 的熔断完全不生效。底层闸门才是兜底。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

# 状态文件：与 broker 同工作根，sim/live 各自独立（由调用方传路径）
DEFAULT_STATE_NAME = "hard_risk_state.json"


class HardRiskRejected(RuntimeError):
    """底层硬风控拒绝下单。属于正常业务路径（不是程序错误）。"""

    def __init__(self, reason: str, *, code: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass
class GuardStatus:
    tripped: bool = False
    reason: str = ""
    tripped_at: float = 0.0
    day_key: str = ""
    day_start_equity: float = 0.0
    current_equity: float = 0.0
    drawdown: float = 0.0
    rejected_count: int = 0
    last_reject: str = ""

    def as_dict(self) -> dict:
        return {
            "tripped": self.tripped, "reason": self.reason,
            "tripped_at": self.tripped_at, "day_key": self.day_key,
            "day_start_equity": round(self.day_start_equity, 2),
            "current_equity": round(self.current_equity, 2),
            "drawdown": round(self.drawdown, 6),
            "rejected_count": self.rejected_count,
            "last_reject": self.last_reject,
        }


class HardRiskGuard:
    """不可绕过的发单前校验 + 日内回撤熔断。

    挂载方式（broker 侧）::

        broker.attach_guard(HardRiskGuard(cfg=risk_cfg, state_path=..., notifier=...))

    每次 ``check_order`` 失败抛 ``HardRiskRejected``，broker 直接拒绝发单。
    """

    #: 单笔最大名义额（USDT）；0 = 不限制
    max_notional_usdt: float = 0.0
    #: 最大杠杆；0 = 不限制
    max_leverage: int = 0
    #: 日内回撤熔断比例（0.06 = 6%）；0 = 关闭
    max_daily_drawdown: float = 0.0
    #: 日内回撤熔断金额（USDT）；0 = 关闭（与比例取先到者）
    max_daily_drawdown_usdt: float = 0.0
    #: 权益采样异常上限：单次跌幅超过该值视为数据问题，不熔断
    sane_dd_ceiling: float = 0.5

    def __init__(self, *, max_notional_usdt: float = 0.0, max_leverage: int = 0,
                 max_daily_drawdown: float = 0.0,
                 max_daily_drawdown_usdt: float = 0.0,
                 state_path: str | Path | None = None,
                 notifier: Callable[[str], Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 enabled: bool = True):
        self.max_notional_usdt = max(0.0, float(max_notional_usdt or 0.0))
        self.max_leverage = max(0, int(max_leverage or 0))
        self.max_daily_drawdown = max(0.0, float(max_daily_drawdown or 0.0))
        self.max_daily_drawdown_usdt = max(0.0, float(max_daily_drawdown_usdt or 0.0))
        self.state_path = Path(state_path) if state_path else None
        self.notifier = notifier
        self._clock = clock
        self.enabled = bool(enabled)
        self._lock = threading.RLock()
        self._status = GuardStatus()
        self._load_state()

    # ------------------------------------------------------------------ 状态
    @staticmethod
    def _today(ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(ts))

    def _load_state(self) -> None:
        """从状态文件恢复熔断标志。跨进程重启后仍保持锁定。"""
        if self.state_path is None:
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        today = self._today(self._clock())
        if str(raw.get("day_key") or "") != today:
            # 跨日：熔断自动复位（日内熔断的语义就是「当天」）
            log.info("硬风控：进入新交易日 %s，熔断标志复位", today)
            return
        self._status = GuardStatus(
            tripped=bool(raw.get("tripped")),
            reason=str(raw.get("reason") or ""),
            tripped_at=float(raw.get("tripped_at") or 0.0),
            day_key=today,
            day_start_equity=float(raw.get("day_start_equity") or 0.0),
            rejected_count=int(raw.get("rejected_count") or 0),
        )
        if self._status.tripped:
            log.warning("硬风控：从状态文件恢复熔断（%s）", self._status.reason)

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "tripped": self._status.tripped,
                "reason": self._status.reason,
                "tripped_at": self._status.tripped_at,
                "day_key": self._status.day_key,
                "day_start_equity": self._status.day_start_equity,
                "rejected_count": self._status.rejected_count,
            }
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            # 写盘失败不能阻断交易主流程，但必须留痕：这意味着重启后会丢熔断
            log.error("硬风控状态写入失败（重启后熔断标志会丢失）：%s", exc)

    def status(self) -> dict:
        with self._lock:
            return self._status.as_dict()

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._status.tripped

    def reset(self, *, reason: str = "人工复位") -> dict:
        """人工复位熔断（仅当天有效；次日自动复位）。"""
        with self._lock:
            was = self._status.tripped
            self._status.tripped = False
            self._status.reason = ""
            self._status.tripped_at = 0.0
            self._save_state()
        log.warning("硬风控：熔断已复位（%s，此前 tripped=%s）", reason, was)
        return self.status()

    # ------------------------------------------------------------------ 校验
    def _roll_day(self, equity: float) -> None:
        """跨日重置日初权益（调用方已持锁）。"""
        today = self._today(self._clock())
        if self._status.day_key != today:
            self._status.day_key = today
            self._status.day_start_equity = float(equity)
            self._status.tripped = False
            self._status.reason = ""
            self._status.tripped_at = 0.0
            self._save_state()

    def _reject(self, reason: str, code: str) -> None:
        with self._lock:
            self._status.rejected_count += 1
            self._status.last_reject = reason[:300]
            self._save_state()
        log.error("[硬风控拒绝] %s（%s）", reason, code)
        raise HardRiskRejected(reason, code=code)

    def check_leverage(self, leverage: int) -> None:
        """杠杆上限校验。"""
        if not self.enabled or self.max_leverage <= 0:
            return
        try:
            lev = int(leverage)
        except (TypeError, ValueError):
            self._reject(f"杠杆参数非法：{leverage!r}", "LEVERAGE_INVALID")
        if lev > self.max_leverage:
            self._reject(
                f"杠杆 {lev}x 超出硬上限 {self.max_leverage}x，拒绝设置",
                "LEVERAGE_EXCEEDED")

    def check_order(self, *, notional: float | None, leverage: int = 0,
                    reduce_only: bool = False) -> None:
        """发单前校验：熔断状态 + 单笔名义额 + 杠杆。

        ``notional=None`` 表示「无法确认名义额」——按失败即拒绝处理
        （拿不到数据就放行，是风控最典型的失效方式）。

        reduce_only（平仓/减仓）只受熔断标志约束：否则熔断后连平仓都会被拒，
        形成「熔断了却平不掉」的死局。
        """
        if not self.enabled:
            return
        # 平仓/减仓必须永远放行（放在熔断判定之前）：
        # reduceOnly 单在交易所侧不会反向开仓，放行它不可能增加风险；
        # 反之若被熔断拦住，就会出现「熔断了却平不掉仓」的死局 ——
        # 熔断的初衷是止血，不是把仓位焊死。
        if reduce_only:
            return
        with self._lock:
            if self._status.tripped:
                self._reject(
                    f"日内熔断已触发（{self._status.reason}），当天拒绝任何新开仓",
                    "CIRCUIT_TRIPPED")
        if self.max_notional_usdt > 0:
            if notional is None:
                self._reject(
                    f"无法确认订单名义额（硬上限 {self.max_notional_usdt:.2f} USDT），"
                    f"按失败即拒绝处理", "NOTIONAL_UNKNOWN")
            try:
                n = abs(float(notional))
            except (TypeError, ValueError):
                self._reject(f"名义额非法：{notional!r}", "NOTIONAL_INVALID")
            if n > self.max_notional_usdt:
                self._reject(
                    f"单笔名义额 {n:.2f} USDT 超出硬上限 {self.max_notional_usdt:.2f} USDT，"
                    f"拒绝下单", "NOTIONAL_EXCEEDED")
        if self.max_leverage > 0 and leverage:
            self.check_leverage(leverage)

    # ------------------------------------------------------------------ 熔断
    def update_equity(self, equity: float) -> dict:
        """喂入当前权益（已实现+浮动后的账户权益），判定日内回撤。

        返回 ``{"tripped": bool, "just_tripped": bool, "drawdown": float}``。
        调用方在 ``just_tripped=True`` 时应执行全平。
        """
        if not self.enabled or self.max_daily_drawdown <= 0 \
                and self.max_daily_drawdown_usdt <= 0:
            return {"tripped": False, "just_tripped": False, "drawdown": 0.0}
        try:
            eq = float(equity)
        except (TypeError, ValueError):
            return {"tripped": False, "just_tripped": False, "drawdown": 0.0}
        # 权益 <= 0：接口失败或空账户，不参与回撤计算（否则会误报 100% 熔断）
        if eq <= 0:
            return {"tripped": self.tripped, "just_tripped": False, "drawdown": 0.0}

        with self._lock:
            self._roll_day(eq)
            self._status.current_equity = eq
            start = self._status.day_start_equity
            if start <= 0:
                self._status.day_start_equity = eq
                self._save_state()
                return {"tripped": False, "just_tripped": False, "drawdown": 0.0}
            dd = (start - eq) / start
            dd_usdt = start - eq
            self._status.drawdown = dd
            if self._status.tripped:
                return {"tripped": True, "just_tripped": False, "drawdown": dd}

            if dd >= self.sane_dd_ceiling:
                # 单次采样腰斩：数据异常特征，只告警不熔断
                log.warning("硬风控：权益采样异常 %s → %s（%.2f%%），"
                            "疑似接口数据问题，本次不计入回撤", start, eq, dd * 100)
                self._save_state()
                return {"tripped": False, "just_tripped": False, "drawdown": dd}

            hit_pct = self.max_daily_drawdown > 0 and dd >= self.max_daily_drawdown
            hit_usdt = (self.max_daily_drawdown_usdt > 0
                        and dd_usdt >= self.max_daily_drawdown_usdt)
            if not (hit_pct or hit_usdt):
                self._save_state()
                return {"tripped": False, "just_tripped": False, "drawdown": dd}

            parts = []
            if hit_pct:
                parts.append(f"日回撤 {dd:.2%} ≥ {self.max_daily_drawdown:.2%}")
            if hit_usdt:
                parts.append(f"日亏损 {dd_usdt:.2f} USDT ≥ {self.max_daily_drawdown_usdt:.2f}")
            reason = "；".join(parts) + f"（日初 {start:.2f} → 当前 {eq:.2f}）"
            self._status.tripped = True
            self._status.reason = reason
            self._status.tripped_at = self._clock()
            self._save_state()

        log.error("[硬风控熔断] %s —— 已锁定当天所有新开仓", reason)
        return {"tripped": True, "just_tripped": True, "drawdown": dd}

    # ------------------------------------------------------------------ 全平
    def trip_and_flatten(self, broker: Any, *, reason: str) -> dict:
        """熔断 + 立即全平 + 通知。供上层在 ``just_tripped`` 时调用。

        优先用 broker 的 ``close_all()``（逐仓容错、带明细）；没有则退化为
        遍历 ``positions()`` 逐个平。平仓失败不阻断：能平一个是一个。
        """
        closed: list[str] = []
        failed: list[str] = []
        if hasattr(broker, "close_all"):
            try:
                res = broker.close_all() or {}
                closed = [str(x) for x in (res.get("closed") or [])]
                failed = [str(x) for x in (res.get("failed") or [])]
            except Exception as exc:  # noqa: BLE001
                log.error("熔断全平失败（请人工处理仓位）：%s", exc)
                failed = [f"close_all: {exc}"]
        else:
            try:
                positions = list(broker.positions() or [])
            except Exception as exc:  # noqa: BLE001
                log.error("熔断全平：拉取持仓失败 %s", exc)
                positions = []
            for p in positions:
                sym = getattr(p, "symbol", "") or ""
                if not sym:
                    continue
                try:
                    broker.close_position(sym)
                    closed.append(sym)
                except Exception as exc:  # noqa: BLE001
                    log.error("熔断全平：%s 平仓失败 %s", sym, exc)
                    failed.append(f"{sym}({exc})")
        text = (f"【硬风控熔断】{reason}\n"
                f"已自动全平 {len(closed)} 个仓位：{', '.join(closed) or '无'}"
                + (f"\n平仓失败 {len(failed)} 个：{', '.join(failed)}" if failed else "")
                + "\n当天后续新开仓一律拒绝，需人工复位。")
        self.notify(text)
        log.error(text.replace("\n", " | "))
        return {"closed": closed, "failed": failed}

    def notify(self, text: str) -> None:
        """发送紧急通知。notifier 未配置时退回内置 qqbot（懒加载）。"""
        if self.notifier is not None:
            try:
                self.notifier(text)
                return
            except Exception as exc:  # noqa: BLE001
                log.error("硬风控通知发送失败（自定义 notifier）：%s", exc)
        # 内置 QQ 兜底：需要配置路径（TRADEAGENT_CONFIG 指向控制台 config.yaml）
        try:
            from . import qqbot as qq_mod
            cfg_path = os.environ.get("TRADEAGENT_CONFIG", "").strip()
            if not cfg_path:
                log.warning("硬风控：未配置 TRADEAGENT_CONFIG，紧急通知未发送（仅写日志）")
                return
            from .config import load
            cfg = load(cfg_path)
            qq = getattr(cfg, "qq", None)
            if qq is None or not getattr(qq, "enabled", False):
                log.warning("硬风控：QQ 通知未启用，紧急通知未发送（仅写日志）")
                return
            targets = qq_mod.parse_targets(getattr(qq, "push_targets", "") or "")
            if not targets:
                log.warning("硬风控：未配置 QQ 推送目标，紧急通知未发送")
                return
            client = qq_mod.QQClient(getattr(qq, "app_id", ""),
                                     getattr(qq, "secret", ""))
            # parse_targets 返回 [{"type": "user"|"group", "id": OPENID}]
            for t in targets:
                try:
                    client.send(t.get("type", "user"), t.get("id", ""), text)
                except Exception as exc:  # noqa: BLE001 - 单个目标失败不阻断其余
                    log.error("硬风控 QQ 推送失败（%s）：%s", t.get("id"), exc)
        except Exception as exc:  # noqa: BLE001 - 通知失败绝不影响熔断本身
            log.error("硬风控内置 QQ 通知失败：%s", exc)


def guard_from_config(risk_cfg: Any, *, state_path: str | Path | None = None,
                      notifier: Callable[[str], Any] | None = None,
                      **overrides) -> HardRiskGuard:
    """从控制台 ``RiskCfg`` 构建护栏（配置缺失时用安全默认值）。

    ``risk_cfg.hard_risk_enabled=False`` 时返回一个 ``enabled=False`` 的护栏：
    仍然可被挂载与查询状态，但不拦截任何下单（用于联调/排障）。
    """
    def _get(name: str, default: Any = 0) -> Any:
        v = getattr(risk_cfg, name, default)
        return default if v is None else v

    enabled = bool(_get("hard_risk_enabled", True))
    return HardRiskGuard(
        max_notional_usdt=float(overrides.get("max_notional_usdt",
                                              _get("max_notional_usdt", 0.0))),
        max_leverage=int(overrides.get("max_leverage", _get("max_leverage", 0))),
        max_daily_drawdown=float(overrides.get("max_daily_drawdown",
                                               _get("max_daily_drawdown", 0.0))),
        max_daily_drawdown_usdt=float(overrides.get(
            "max_daily_drawdown_usdt", _get("max_daily_drawdown_usdt", 0.0))),
        state_path=state_path,
        notifier=notifier,
        enabled=enabled,
    )
