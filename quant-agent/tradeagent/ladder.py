# -*- coding: utf-8 -*-
"""50U 棘轮滚雪球阶梯状态机（Ladder Guard）。

规则（**仅实盘生效**，模拟盘完全跳过）
--------------------------------------
作战上限 ``cap`` 从 ``base_cap_usdt``（默认 50U）起步。每当**空仓**且
账户权益达到 ``cap + step_usdt``（默认 +50U）时，完成「一轮」：

    奇数轮（第 1、3、5… 次）
        → 把 step_usdt 划转到 to_account（FUNDING 资金账户）保本抽水
        → 作战上限不变（合约仍只用 cap 作战）
        → 初始本金已 100% 收回，此后即便亏光也只亏浮盈

    偶数轮（第 2、4、6… 次）
        → 不划转
        → cap += step_usdt（扩容），并联动放大底层硬风控名义额上限
          = cap × 杠杆 × (1 − fee_buffer_pct)

设计要点
--------
1. **空仓才动作**：有持仓时划走保证金会触发强平，必须等全部平掉。
2. **划转失败不进位**：交易所划转失败（网络/接口 404/余额不足）时，
   ``rounds`` 不增加、cap 不变，并锁死 ``sizing_equity <= cap``，
   避免「以为保本了、其实钱还在合约里」的错觉。
3. **幂等**：每次判定都先读状态文件，跨进程重启后轮次不丢。
4. **与 profit_lock 互斥**：ladder 启用时上层跳过旧 profit_lock，
   防止同一笔盈利被重复划转（由 engine 保证，本模块不感知）。

为什么单独一个模块
------------------
``hardrisk.py`` 管「单笔/日内」的硬闸门，本模块管「跨天跨轮的资金阶梯」。
两者状态文件并列（``hard_risk_<env>.json`` / ``ladder_state_<env>.json``），
职责不混。engine 只做编排：喂权益 → 拿 cap → 调 plan_entry。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)


@dataclass
class LadderStatus:
    rounds: int = 0                    # 已完成轮数（0=还没赚过第一轮）
    cap_usdt: float = 50.0             # 当前作战本金上限
    transferred_usdt: float = 0.0      # 累计划转（保本抽水）
    last_round_at: float = 0.0
    last_action: str = ""              # transfer / expand
    last_error: str = ""
    locked: bool = False               # 划转失败锁死（sizing 不得超 cap）

    def as_dict(self) -> dict:
        return {
            "rounds": self.rounds,
            "cap_usdt": round(self.cap_usdt, 2),
            "transferred_usdt": round(self.transferred_usdt, 2),
            "last_round_at": self.last_round_at,
            "last_action": self.last_action,
            "last_error": self.last_error,
            "locked": self.locked,
        }


class LadderGuard:
    """棘轮滚雪球阶梯状态机。

    用法（engine 侧）::

        lg = LadderGuard(cfg.ladder, state_path=..., leverage=10,
                         notifier=self.alert)
        # 每个 tick 空仓时调用
        res = lg.step(equity=equity, has_positions=False, broker=broker)
        # 开仓规划时用 lg.cap_usdt 代替 equity 做仓位上限
    """

    def __init__(self, cfg: Any, *, state_path: str | Path | None = None,
                 leverage: int = 10,
                 notifier: Callable[[str], Any] | None = None,
                 clock: Callable[[], float] = time.time):
        self.enabled = bool(getattr(cfg, "enabled", False))
        self.base = max(1.0, float(getattr(cfg, "base_cap_usdt", 50.0) or 50.0))
        self.step_usdt = max(1.0, float(getattr(cfg, "step_usdt", 50.0) or 50.0))
        self.to_account = str(getattr(cfg, "to_account", "FUNDING") or "FUNDING").upper()
        if self.to_account not in ("SPOT", "FUNDING"):
            self.to_account = "FUNDING"
        self.fee_buffer = min(0.5, max(0.0, float(getattr(cfg, "fee_buffer_pct", 0.05) or 0.05)))
        self.leverage = max(1, int(leverage or 10))
        self.state_path = Path(state_path) if state_path else None
        self.notifier = notifier
        self._clock = clock
        self._lock = threading.RLock()
        self._status = LadderStatus(cap_usdt=self.base)
        self._load_state()

    # ------------------------------------------------------------------ 状态
    def _load_state(self) -> None:
        if self.state_path is None:
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        rounds = int(raw.get("rounds") or 0)
        self._status = LadderStatus(
            rounds=rounds,
            cap_usdt=float(raw.get("cap_usdt") or self._cap_for(rounds)),
            transferred_usdt=float(raw.get("transferred_usdt") or 0.0),
            last_round_at=float(raw.get("last_round_at") or 0.0),
            last_action=str(raw.get("last_action") or ""),
            last_error=str(raw.get("last_error") or ""),
            locked=bool(raw.get("locked")),
        )
        log.info("阶梯状态已恢复：第 %d 轮，作战上限 %.2fU，累计划转 %.2fU",
                 rounds, self._status.cap_usdt, self._status.transferred_usdt)

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._status.as_dict(), ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError as exc:
            log.error("阶梯状态写入失败（重启后轮次会丢）：%s", exc)

    def status(self) -> dict:
        with self._lock:
            out = self._status.as_dict()
        out.update({
            "enabled": self.enabled,
            "base_cap_usdt": self.base,
            "step_usdt": self.step_usdt,
            "to_account": self.to_account,
            "leverage": self.leverage,
            # 自适应钳位目标（含 5% 缓冲）
            "notional_cap_usdt": round(self.notional_cap(), 2),
            # 硬风控绝对上限（不含缓冲）= cap × 杠杆
            "hard_notional_cap_usdt": round(self.hard_notional_cap(), 2),
            "next_trigger_equity": round(self.next_trigger_equity(), 2),
        })
        return out

    # ------------------------------------------------------------------ 计算
    def _cap_for(self, rounds: int) -> float:
        """第 n 轮完成后的作战上限：base + step × ⌊n/2⌋。"""
        return self.base + self.step_usdt * (rounds // 2)

    @property
    def cap_usdt(self) -> float:
        """当前作战本金上限（开仓规划用）。"""
        with self._lock:
            return float(self._status.cap_usdt)

    @property
    def rounds(self) -> int:
        with self._lock:
            return int(self._status.rounds)

    def next_trigger_equity(self) -> float:
        """下一轮触发所需的账户权益。"""
        with self._lock:
            return float(self._status.cap_usdt) + self.step_usdt

    def notional_cap(self) -> float:
        """**自适应钳位**用的名义额上限 = cap × 杠杆 × (1 − 手续费缓冲)。

        这是策略侧主动缩量的目标值（预留 5% 给手续费/滑点），
        略低于硬风控的绝对上限，让正常单不会被硬拒。
        """
        with self._lock:
            cap = float(self._status.cap_usdt)
        return cap * self.leverage * (1.0 - self.fee_buffer)

    def hard_notional_cap(self) -> float:
        """**硬风控**用的名义额绝对上限 = cap × 杠杆（不含缓冲）。

        阶梯扩容时同步给 ``hardrisk.max_notional_usdt``：
        50U→500U，扩容至 100U 后自动升为 1000U。
        留出的 5% 差额正好是自适应钳位的工作区间。
        """
        with self._lock:
            cap = float(self._status.cap_usdt)
        return cap * self.leverage

    def sizing_equity(self, equity: float) -> float:
        """喂给 ``risk.plan_entry`` 的权益口径。

        阶梯启用时以作战上限为准（不拿整个账户权益放大仓位）；
        划转失败锁死时同样不超过 cap。
        """
        if not self.enabled:
            return float(equity)
        cap = self.cap_usdt
        return min(float(equity), cap)

    # ------------------------------------------------------------------ 推进
    def step(self, *, equity: float, has_positions: bool,
             broker: Any) -> dict:
        """判定并推进一轮。返回动作描述。

        ``has_positions=True`` 时不做任何动作（划走保证金会强平）。
        非实盘 / 未启用时直接返回 ``{"acted": False}``。
        """
        if not self.enabled:
            return {"acted": False, "reason": "ladder disabled"}
        try:
            eq = float(equity)
        except (TypeError, ValueError):
            return {"acted": False, "reason": "equity invalid"}
        if eq <= 0:
            return {"acted": False, "reason": "equity non-positive"}

        with self._lock:
            cap = float(self._status.cap_usdt)
            trigger = cap + self.step_usdt
            if has_positions:
                return {"acted": False, "reason": "has positions",
                        "equity": eq, "trigger": trigger}
            if eq < trigger:
                return {"acted": False, "reason": "not reached",
                        "equity": eq, "trigger": trigger,
                        "progress": round(min(1.0, max(0.0, (eq - cap) / self.step_usdt)), 4)}

        # 下一轮序号（1 起）：奇数轮划转、偶数轮扩容
        next_round = self.rounds + 1
        is_transfer_round = (next_round % 2 == 1)

        if is_transfer_round:
            return self._do_transfer(next_round, broker, eq)
        return self._do_expand(next_round, eq)

    def _do_transfer(self, round_no: int, broker: Any, equity: float) -> dict:
        """奇数轮：划转 step_usdt 到 to_account 保本。失败则不进位 + 锁死。"""
        amount = self.step_usdt
        fn = getattr(broker, "transfer_to_spot", None)
        if not callable(fn):
            return self._fail(round_no, "当前交易所不支持资金划转（transfer_to_spot 缺失）")
        try:
            res = fn(amount, from_account="UNIMARGIN", to_account=self.to_account)
        except Exception as exc:  # noqa: BLE001 - 划转失败绝不能进位
            return self._fail(round_no, f"划转异常：{exc}")
        if not isinstance(res, dict) or not res.get("ok"):
            msg = (res or {}).get("message") if isinstance(res, dict) else str(res)
            return self._fail(round_no, f"划转未成功：{msg}")

        with self._lock:
            self._status.rounds = round_no
            self._status.cap_usdt = self._cap_for(round_no)   # 奇数轮：cap 不变
            self._status.transferred_usdt += amount
            self._status.last_round_at = self._clock()
            self._status.last_action = "transfer"
            self._status.last_error = ""
            self._status.locked = False
            self._save_state()
            st = self._status.as_dict()
        text = (f"【棘轮第 {round_no} 轮·保本抽水】已划转 {amount:.2f} USDT 到"
                f"{'资金账户' if self.to_account == 'FUNDING' else '现货'}，"
                f"初始本金已全额收回。作战上限维持 {st['cap_usdt']:.2f} USDT，"
                f"累计划转 {st['transferred_usdt']:.2f} USDT。")
        self._notify(text)
        log.info(text)
        return {"acted": True, "action": "transfer", "round": round_no,
                "amount": amount, "status": st, "equity": equity}

    def _do_expand(self, round_no: int, equity: float) -> dict:
        """偶数轮：不划转，扩容作战上限并联动放大硬风控名义额。"""
        with self._lock:
            self._status.rounds = round_no
            self._status.cap_usdt = self._cap_for(round_no)
            self._status.last_round_at = self._clock()
            self._status.last_action = "expand"
            self._status.last_error = ""
            self._status.locked = False
            self._save_state()
            st = self._status.as_dict()
        text = (f"【棘轮第 {round_no} 轮·扩容】作战上限提升至 {st['cap_usdt']:.2f} USDT，"
                f"单笔名义额上限同步放大至 {self.notional_cap():.2f} USDT。")
        self._notify(text)
        log.info(text)
        return {"acted": True, "action": "expand", "round": round_no,
                "cap_usdt": st["cap_usdt"], "notional_cap_usdt": round(self.notional_cap(), 2),
                "status": st, "equity": equity}

    def _fail(self, round_no: int, reason: str) -> dict:
        """划转失败：不进位、cap 不变，锁死 sizing 不超过 cap。"""
        with self._lock:
            self._status.last_error = reason[:300]
            self._status.locked = True
            self._status.last_action = "failed"
            self._save_state()
            st = self._status.as_dict()
        text = (f"【棘轮第 {round_no} 轮划转失败】{reason}\n"
                f"本轮未进位，作战上限维持 {st['cap_usdt']:.2f} USDT；"
                f"请人工核对合约/资金账户余额后重试。")
        self._notify(text)
        log.error(text.replace("\n", " | "))
        return {"acted": False, "action": "failed", "round": round_no,
                "reason": reason, "status": st}

    def _notify(self, text: str) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier(text)
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响状态机
            log.error("阶梯通知发送失败：%s", exc)

    def reset(self, *, rounds: int = 0) -> dict:
        """人工复位阶梯（仅运维用）。"""
        with self._lock:
            self._status = LadderStatus(rounds=rounds, cap_usdt=self._cap_for(rounds))
            self._save_state()
            return self._status.as_dict()
