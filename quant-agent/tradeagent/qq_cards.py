# -*- coding: utf-8 -*-
"""QQ 官方互动卡片构造 + 降级 + 按钮回调路由。

四类核心卡片（QQ 开放平台 Markdown 模板 / Keyboard 按钮）：
  1. 进化优胜策略推送：[✅ 晋升至实盘] [📝 查看详情]
  2. 风控熔断告警：    [🛑 一键全平清仓] [⏸️ 暂停开仓] [🔓 解除熔断]
  3. 每日战报/状态：   [📈 7 日净值图] [💼 当前持仓] [📝 近 5 笔成交]
  4. 高危动作二次确认： [⚠️ 确认执行] [取消]（15 秒有效期）

优雅降级：未配置 button_template_id 或 enable_buttons=False 时，
build_card 返回纯文本（带快捷指令提示），确保消息必达。
"""
from __future__ import annotations

from typing import Any

# 按钮 action 枚举：回调路由按 action 分派
ACT_PROMOTE = "promote"
ACT_DETAIL = "detail"
ACT_PANIC = "panic"
ACT_PAUSE = "pause"
ACT_UNLOCK = "unlock"
ACT_CHART = "chart"
ACT_POS = "positions"
ACT_TRADES = "trades"
ACT_CONFIRM = "confirm"
ACT_CANCEL = "cancel"


def _btn(label: str, action: str, key: str) -> dict:
    """单个按钮。key 是回调里回传的自定义标识（action 用）。"""
    return {
        "data": {"label": {"template": "{label}"}, "action": action, "key": key},
        "action_type": 1,      # 1 = 按钮（触发 INTERACTION_CREATE）
        "label": label,
    }


def _keyboard(buttons: list[dict]) -> dict:
    return {
        "rows": [{"buttons": buttons}],
    }


def build_card(*, enable_buttons: bool = True, button_template_id: str = "",
               title: str = "", desc: str = "", buttons: list[dict] | None = None,
               env_tag: str = "") -> dict:
    """构造互动卡片；不满足条件时降级为纯文本。

    返回 {"kind": "ark", "ark": {...}} 或 {"kind": "text", "content": str}。
    """
    buttons = buttons or []
    # ── 降级判定 ──
    if not enable_buttons or not button_template_id:
        return {"kind": "text",
                "content": _fallback_text(title, desc, buttons, env_tag)}

    content: dict[str, Any] = {}
    tag = f"{env_tag} " if env_tag else ""
    if title:
        content["text"] = {"template": "{}", "elements": [
            {"tag": "markdown", "data": {"text": f"**{tag}{title}**\n{desc}"[:1500]}}]}
    keyboard = []
    if buttons:
        keyboard = [_keyboard(buttons)]
    ark = {"template": button_template_id, "content": content}
    if keyboard:
        ark["keyboard"] = keyboard
    return {"kind": "ark", "ark": ark}


def _fallback_text(title: str, desc: str, buttons: list[dict], env_tag: str) -> str:
    """降级纯文本：带快捷指令提示，确保消息必达。"""
    lines = []
    if env_tag:
        lines.append(env_tag)
    if title:
        lines.append(f"【{title}】")
    if desc:
        lines.append(desc[:1200])
    if buttons:
        cmds = [f"- [{b.get('key', '')}] {b.get('label', '')}" for b in buttons]
        lines.append("\n可用指令：\n" + "\n".join(cmds))
    lines.append("\n（互动按钮不可用，已降级为文本指令）")
    return "\n".join(lines)[:1800]


# --------------------------------------------------------------------------- #
# 四类核心卡片
# --------------------------------------------------------------------------- #
def card_evo_strategy(*, strategy_name: str, metrics: dict, env: str,
                      enable_buttons: bool = True, template_id: str = "") -> dict:
    """1. 进化优胜策略推送卡片。"""
    win = float(metrics.get("win_rate") or 0) * 100
    sharpe = float(metrics.get("sharpe") or 0)
    ret = float(metrics.get("avg_return") or 0)
    tag = "🔵【模拟】" if env == "sim" else "🟢【实盘】"
    buttons = [
        _btn("✅ 晋升至实盘", ACT_PROMOTE, strategy_name),
        _btn("📝 查看详情", ACT_DETAIL, strategy_name),
    ]
    return build_card(
        enable_buttons=enable_buttons, button_template_id=template_id,
        title=f"进化优胜策略 {strategy_name}",
        desc=(f"胜率 {win:.0f}% · Sharpe {sharpe:.2f} · 平均收益 {ret:.1f}%\n"
              f"来源：EvoTrader 遗传算法（仅推模拟盘，实盘需人工晋升）"),
        buttons=buttons, env_tag=tag,
    )


def card_alert(*, title: str, desc: str, env: str,
              enable_buttons: bool = True, template_id: str = "") -> dict:
    """2. 风控熔断 / 异常告警卡片。"""
    tag = "🔵【模拟】" if env == "sim" else "🟢【实盘】"
    buttons = [
        _btn("🛑 一键全平清仓", ACT_PANIC, "panic"),
        _btn("⏸️ 暂停开仓", ACT_PAUSE, "pause"),
        _btn("🔓 解除熔断", ACT_UNLOCK, "unlock"),
    ]
    return build_card(
        enable_buttons=enable_buttons, button_template_id=template_id,
        title=title, desc=desc, buttons=buttons, env_tag=tag,
    )


def card_digest(*, title: str, desc: str, env: str,
                enable_buttons: bool = True, template_id: str = "") -> dict:
    """3. 每日战报 / 状态卡片。"""
    tag = "🔵【模拟】" if env == "sim" else "🟢【实盘】"
    buttons = [
        _btn("📈 7 日净值图", ACT_CHART, "chart"),
        _btn("💼 当前持仓", ACT_POS, "positions"),
        _btn("📝 近 5 笔成交", ACT_TRADES, "trades"),
    ]
    return build_card(
        enable_buttons=enable_buttons, button_template_id=template_id,
        title=title, desc=desc, buttons=buttons, env_tag=tag,
    )


def card_confirm(*, action: str, summary: str, env: str,
                ttl_sec: float = 15.0,
                enable_buttons: bool = True, template_id: str = "") -> dict:
    """4. 高危动作二次确认卡片（15 秒有效期）。"""
    tag = "🔵【模拟】" if env == "sim" else "🟢【实盘】"
    buttons = [
        _btn("⚠️ 确认执行", ACT_CONFIRM, f"confirm:{action}"),
        _btn("取消", ACT_CANCEL, f"cancel:{action}"),
    ]
    return build_card(
        enable_buttons=enable_buttons, button_template_id=template_id,
        title="高危动作二次确认",
        desc=f"{summary}\n（有效期 {ttl_sec:.0f} 秒，过期需重新发起）",
        buttons=buttons, env_tag=tag,
    )


# --------------------------------------------------------------------------- #
# 回调路由
# --------------------------------------------------------------------------- #
CONFIRM_TTL_SEC = 15.0


class InteractionRouter:
    """INTERACTION_CREATE 回调路由。

    按钮点击 → 按 action 分派为对应的 Agent 指令或回复文本。
    高危动作（panic/unlock）必须先经过二次确认卡片。
    """

    def __init__(self, processor: Any, *, ttl_sec: float = CONFIRM_TTL_SEC):
        self.proc = processor
        self.ttl = float(ttl_sec)

    def route(self, action: str, key: str, openid: str) -> str:
        """返回给用户的回复文本；空串表示无需回复。"""
        import time  # noqa: PLC0415
        now = time.time()
        # 高危动作：发二次确认
        if action in (ACT_PANIC, ACT_UNLOCK):
            label = {"panic": "一键全平清仓", "unlock": "解除熔断"}.get(key, key)
            return self.proc.begin_confirm(action, {
                "label": label, "opened_at": now,
                "expiry": now + self.ttl, "openid": openid,
            })
        # 二次确认
        if action == ACT_CONFIRM and key.startswith("confirm:"):
            return self.proc.execute_pending(key.split(":", 1)[1], openid)
        if action == ACT_CANCEL:
            return "已取消。"
        # 普通动作
        if action == ACT_PROMOTE:
            return self.proc.handle(f"晋升 {key}", openid)
        if action == ACT_DETAIL:
            return self.proc.handle(f"明细 {key}", openid)
        if action == ACT_CHART:
            return self.proc.handle("净值图", openid)
        if action == ACT_POS:
            return self.proc.handle("持仓", openid)
        if action == ACT_TRADES:
            return self.proc.handle("明细 5", openid)
        return ""
