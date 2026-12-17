# -*- coding: utf-8 -*-
"""QQ 官方互动卡片构造 + 降级 + 按钮回调路由。

四类核心卡片（QQ 开放平台 Markdown 模板 / Keyboard 按钮）：
  1. 进化优胜策略推送：[✅ 晋升至实盘] [📝 查看详情]
  2. 风控熔断告警：    [🛑 一键全平清仓] [⏸️ 暂停开仓] [🔓 解除熔断]
  3. 每日战报/状态：   [📈 7 日净值图] [💼 当前持仓] [📝 近 5 笔成交]
  4. 高危动作二次确认： [⚠️ 确认执行] [取消]（15 秒有效期）

免模板自定义 Markdown 卡片（msg_type=2, "markdown": {"content": ...}）：
  build_md_card() 统一输出 QQ 官方免模板负载，带 sanitize_qq_markdown()
  安全清洗与三级降级（Markdown+按钮 → 纯 Markdown → msg_type=0 纯文本）。
  布局采用手机端最美观的 标题 + > 引用高亮块 + 紧凑列表 + --- 分割线，
  不使用易错位的多列 Markdown 表格。

优雅降级：未配置 button_template_id 或 enable_buttons=False 时，
build_card 返回纯文本（带快捷指令提示），确保消息必达。
"""
from __future__ import annotations

import re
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
# v2 新增：实盘晋升高危确认
ACT_PROMOTE_CONFIRM = "promote_confirm"

# 卡片底部中文快捷提示（数字快捷接力 60 秒）
SHORTCUT_HINT = "回复：1 查持仓 ｜ 2 净值图 ｜ 3 进化进度"

# QQ 官方 Markdown 渲染器敏感字符（未闭合的 * _ ~ ` < > 等）
_MD_SPECIAL = re.compile(r"([*_~`<>])")
# 外部 HTTP/HTTPS 链接：脱敏去链（防止 QQ 外链拦截导致拒收）
_URL_RE = re.compile(r"https?://[^\s)]+")
# Markdown 块级标签（降级纯文本时剥除）
_MD_BLOCK_RE = re.compile(
    r"(^|\n)\s*(#{1,6}\s|>\s*|\*{3,}|-{3,}|```|`{1,3})", re.MULTILINE)


def sanitize_qq_markdown(text: str) -> str:
    """清洗 QQ 官方 Markdown 安全字符 + 脱敏外链。

    - 未闭合的 `*`/`_`/`~`/反引号/尖括号：成对保留，单个自动转义为字面量；
    - 外部 HTTP/HTTPS 链接：替换为脱敏占位（保留域名摘要），避免触发 QQ
      官方 Markdown 外链拦截导致消息拒收；
    - 连续多个空行压缩为单个，避免渲染错位。
    """
    if not text:
        return ""
    s = str(text)
    # 1) 外部链接脱敏/去链：http(s)://... -> [链接: 域名]
    def _mask_link(m: re.Match) -> str:
        url = m.group(0)
        domain = url.split("/")[2] if url.count("/") >= 2 else url
        domain = domain.split(":")[0]
        return f"[链接: {domain}]"
    s = _URL_RE.sub(_mask_link, s)
    # 2) 未闭合的 Markdown 强调符：逐字符平衡，奇数个转义
    for ch in ("*", "_", "~", "`"):
        if ch in s:
            count = s.count(ch)
            if count % 2 == 1:
                s = s.replace(ch, "\\" + ch)
    # 3) 尖括号：< 转全角防 HTML 注入；> 保留（QQ Markdown 引用块语法需要）
    s = s.replace("<", "＜")
    # 4) 压缩多余空行（>2 连续换行 → 单个空行）
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s[:4000]


def _quote_block(quote: str) -> str:
    """标题下的 > 引用高亮块（手机端美观）。

    先剥除调用方已带的前缀（> / - / 空白），再加单层 "> "，
    避免出现 "> > " 双重引用（渲染错位且降级纯文本时残留）。
    """
    if not quote:
        return ""
    lines = []
    for ln in str(quote).splitlines():
        t = ln.strip()
        while t.startswith(">"):
            t = t[1:].lstrip()
        t = re.sub(r"^[-*]\s+", "", t)
        if t:
            lines.append("> " + t)
    return "\n".join(lines)


def _bullet_list(bullets: list[str] | None) -> str:
    """紧凑列表：- 条目。"""
    if not bullets:
        return ""
    out = []
    for b in bullets:
        if not b:
            continue
        out.append("- " + str(b))
    return "\n".join(out)


def build_md_card(*, title: str = "", env_tag: str = "",
                  summary_quote: str = "", bullets: list[str] | None = None,
                  footer_hint: str = "", buttons: list[dict] | None = None,
                  markdown_only: bool = False) -> dict:
    """构建 QQ 官方免模板 Markdown 卡片负载。

    统一输出 {"msg_type": 2, "markdown": {"content": ...}}（免模板），
    buttons 非空且非 markdown_only 时附带 keyboard（自定义按钮）。

    布局（手机端最美观）：
      **<env_tag> <title>**
      > <summary_quote>
      - <bullets...>
      ---
      <footer_hint>
    """
    buttons = buttons or []
    tag = f"{env_tag} " if env_tag else ""
    lines: list[str] = []
    if title:
        lines.append(f"**{sanitize_qq_markdown(tag + title)}**")
    if summary_quote:
        lines.append(_quote_block(sanitize_qq_markdown(summary_quote)))
    bullets = bullets or []
    bl = _bullet_list([sanitize_qq_markdown(b) for b in bullets])
    if bl:
        lines.append(bl)
    if footer_hint:
        lines.append("---")
        lines.append(sanitize_qq_markdown(footer_hint))
    content = "\n\n".join(lines) or sanitize_qq_markdown(title or "通知")
    # 各段已分别清洗，此处不再整体 sanitize（避免破坏引用块 > 与已转义字符）
    payload: dict[str, Any] = {"msg_type": 2,
                               "markdown": {"content": content[:4000]}}
    # 三级降级第一级：Markdown + 自定义 Keyboard 按钮（enable_buttons 时）
    if buttons and not markdown_only:
        keyboard = [_keyboard(buttons)]
        payload["markdown"]["keyboard"] = keyboard
    return payload


def strip_markdown_to_text(md_content: str) -> str:
    """降级纯文本：剥除 Markdown 标签（msg_type=0 兜底）。"""
    if not md_content:
        return ""
    s = str(md_content)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)      # **bold** -> bold
    s = re.sub(r"__([^_]+)__", r"\1", s)          # __bold__ -> bold
    s = re.sub(r"~~([^~]+)~~", r"\1", s)          # ~~strike~~ -> strike
    s = re.sub(r"`([^`]+)`", r"\1", s)            # `code` -> code
    for _ in range(3):                              # 引用块前缀（防御多重引用）
        s2 = re.sub(r"(^|\n)[ \t]*> ?", r"\1", s)
        if s2 == s:
            break
        s = s2
    s = re.sub(r"(^|\n)[ \t]*-{3,}[ \t]*$", r"\1", s, flags=re.MULTILINE)  # 分割线
    s = re.sub(r"(^|\n)[ \t]*- ", r"\1", s)        # 列表前缀
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()[:1800]


def text_to_md_card(text: str, *, env_tag: str = "",
                    footer_hint: str = "") -> dict:
    """通用转换器：把任意纯文本消息转成免模板 Markdown 卡片。

    用于兜底覆盖所有消息出口（100% 卡片化）：首行作标题，其余行作
    紧凑列表；自动清洗敏感字符与外链。
    """
    raw = str(text or "").strip()
    if not raw:
        return build_md_card(title="通知", env_tag=env_tag,
                             footer_hint=footer_hint)
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    title = lines[0] if lines else "通知"
    rest = lines[1:]
    return build_md_card(title=title, env_tag=env_tag, bullets=rest,
                         footer_hint=footer_hint)


# --------------------------------------------------------------------------- #
# 8 类场景专用卡片（全部输出免模板 msg_type=2）
# --------------------------------------------------------------------------- #
def _env_tag_str(env: str) -> str:
    return "🔵【模拟】" if env == "sim" else "🟢【实盘】"


# ── EvoTrader v2 三档模式徽章（QQ 中文指令）──
MODE_BADGE = {
    "learn": "🧠 纯学习",
    "sim": "🧪 模拟盘测试",
    "live": "🔒 实盘交易",
}


def mode_badge(simple_mode: str) -> str:
    """档位徽章：learn→🧠 纯学习 / sim→🧪 模拟盘测试 / live→🔒 实盘交易。"""
    return MODE_BADGE.get(str(simple_mode or "").strip().lower(), "🧠 纯学习")


def card_mode_md(*, mode: str = "learn", raw_mode: str = "",
                 ok: bool = True, footer_hint: str = "") -> dict:
    """EvoTrader 档位查询卡：顶部徽章 + 数字快捷（实盘不放数字防误触）。"""
    badge = mode_badge(mode)
    if footer_hint is None or footer_hint == "":
        footer_hint = "回复：1 切纯学习 ｜ 2 切模拟盘"
    bullets = [f"当前档位：{badge}"]
    if raw_mode:
        bullets.append(f"引擎原始模式：{raw_mode}")
    if not ok:
        summary = "无法连接进化引擎 8777，请稍后重试。"
    else:
        summary = "EvoTrader 三档模式：纯学习 / 模拟盘测试 / 实盘交易。"
    return build_md_card(title=f"{badge} · 当前档位", summary_quote=summary,
                         bullets=bullets, footer_hint=footer_hint)


def card_mode_receipt_md(*, mode: str, ok: bool = True, detail: str = "") -> dict:
    """档位切换回执卡（纯学习/模拟盘直切）。"""
    badge = mode_badge(mode)
    icon = "✅" if ok else "❌"
    bullets = []
    if mode == "sim":
        bullets.append("该档仅向 8788 模拟盘推策略，不动真钱。")
    elif mode == "learn":
        bullets.append("该档后台仅回测进化，不向任何盘下单。")
    if detail:
        bullets.append(detail)
    return build_md_card(title=f"{icon} 切换档位", summary_quote=f"目标档位：{badge}",
                         bullets=bullets, footer_hint="回复 模式 查看当前档位")


def card_live_warn_md(*, pin: str, ttl_sec: float = 30.0) -> dict:
    """实盘模式高危拦截卡：红色警示 + 4 位随机确认码（30 秒有效）。"""
    return build_md_card(
        title="🚨 实盘模式 · 高危拦截",
        summary_quote="默认拒绝直接切换到实盘档，需管理员二次确认。",
        bullets=[f"请在 **{ttl_sec:.0f} 秒**内精准回复确认码：**{pin}**",
                 "仅管理员本人回复有效，输入错误或不回复自动失效",
                 "即便切换成功，实盘下单仍受 8787 总开关"
                 "（dry_run=true / strategy_enabled=false / 硬风控）双重保护"],
        footer_hint="回复该 4 位数字执行，回复其他内容中止")


def card_status_md(*, state: dict, ladder: dict | None = None,
                   strategies: dict | None = None, env: str = "sim") -> dict:
    """1. 账户概览与战报卡：环境徽章 + 权益/棘轮引用块 + 胜率/槽位/信号列表。"""
    tag = _env_tag_str(env)
    eq = state.get("equity")
    day0 = state.get("day_start_equity")
    slots = state.get("slots") or []
    running = sum(1 for x in slots if x.get("enabled"))
    mode = "DRY-RUN" if state.get("dry_run") else "实盘"
    breaker = "熔断" if (state.get("breaker") or {}).get("tripped") else "链路正常"
    lg = (ladder or {}).get("ladder") or {}
    if lg.get("enabled"):
        quote = (f"权益 {eq} USDT · 日初 {day0}\n"
                 f"棘轮第 {lg.get('rounds')} 轮 · 作战上限 {lg.get('cap_usdt')} USDT")
    else:
        quote = f"权益 {eq} USDT · 日初 {day0}\n棘轮未启用（{mode}）"
    bullets = [f"槽位 {running}/{len(slots)} 运行 · {mode} · {breaker}"]
    # 胜率 / 盈亏比
    stats = state.get("stats") or {}
    if stats.get("win_rate") is not None:
        bullets.append(f"胜率 {float(stats.get('win_rate') or 0):.1f}% · "
                       f"盈亏比 {float(stats.get('payoff') or 0):.2f}")
    # 槽位信号
    sigs = []
    for it in ((strategies or {}).get("items") or []):
        badge = (it.get("signal") or {}).get("badge")
        if badge:
            sigs.append(f"{it.get('title') or it.get('name')}={badge}")
    if sigs:
        bullets.append("最新信号：" + " · ".join(sigs[:5]))
    return build_md_card(title="账户概览", env_tag=tag, summary_quote=quote,
                         bullets=bullets,
                         footer_hint="回复 1 查持仓 ｜ 2 净值图 ｜ 3 进化进度")


def card_positions_md(*, state: dict, env: str = "sim") -> dict:
    """2. 实时持仓卡：逐笔浮盈（U 与 R 倍数）、保本/吊灯止损位。"""
    tag = _env_tag_str(env)
    pos = state.get("positions") or []
    if not pos:
        return build_md_card(title="当前持仓", env_tag=tag,
                             summary_quote="暂无持仓，等待信号",
                             footer_hint="发送 /status 看账户概览")
    bullets: list[str] = []
    for p in pos:
        side = str(p.get("position_side") or "").upper()
        entry = float(p.get("entry") or 0)
        mark = float(p.get("mark") or entry)
        upnl = float(p.get("unrealized") or 0)
        stop = p.get("stop")
        r_txt = ""
        if stop and entry:
            risk = abs(entry - float(stop))
            if risk > 0:
                rr = (mark - entry) / risk * (1 if side == "LONG" else -1)
                r_txt = f"（{rr:+.2f}R）"
        stop_txt = f"止损 {float(stop):.4f}" if stop else "止损 —"
        bullets.append(f"{side} {p.get('symbol')} 均价 {entry:.4f} "
                       f"浮盈 {upnl:+.2f}U{r_txt} {stop_txt}")
    return build_md_card(title=f"当前持仓 {len(pos)} 个", env_tag=tag,
                         bullets=bullets,
                         footer_hint="回复 2 看净值图 ｜ 3 看进化进度")


def card_trades_md(*, data: dict, limit: int = 5, env: str = "sim") -> dict:
    """2. 成交明细卡：逐笔盈亏、退出原因。"""
    tag = _env_tag_str(env)
    trades = (data.get("trades") or [])[:limit]
    if not trades:
        return build_md_card(title="成交明细", env_tag=tag,
                             summary_quote="暂无成交记录",
                             footer_hint="发送 /status 看账户概览")
    bullets: list[str] = []
    for t in trades:
        pnl = float(t.get("pnl_net") or t.get("net") or 0)
        r = t.get("r_multiple") or t.get("r")
        r_txt = f" {float(r):+.2f}R" if r is not None else ""
        reason = str(t.get("exit_reason") or t.get("reason") or "")[:24]
        bullets.append(f"{t.get('symbol')} {str(t.get('side') or '').upper()} "
                       f"{pnl:+.2f}U{r_txt}"
                       + (f" · {reason}" if reason else ""))
    return build_md_card(title=f"最近 {len(trades)} 笔成交", env_tag=tag,
                         bullets=bullets,
                         footer_hint="回复 1 查持仓 ｜ 2 看净值图")


def card_trade_event_md(*, event: str, detail: str, env: str = "sim") -> dict:
    """3. 交易开平仓与风控里程碑卡（开仓/保本上移/半仓止盈/时间衰减/平仓）。"""
    tag = _env_tag_str(env)
    icon = {
        "开仓": "🚀", "1R 保本上移": "🛡️", "1.5R 半仓止盈": "💰",
        "时间衰减离场": "⏳", "最终平仓": "🏁",
    }.get(event, "📌")
    return build_md_card(title=f"{icon} {event}", env_tag=tag,
                         summary_quote=detail,
                         footer_hint="回复 1 查持仓 ｜ 3 看进化进度")


def card_risk_md(*, title: str, detail: str, env: str = "sim",
                 severity: str = "warn") -> dict:
    """4. 风控熔断与系统告警卡（连亏熔断/回撤保护/断线重连/划转保本）。"""
    tag = _env_tag_str(env)
    icon = "🚨" if severity == "error" else ("⚠️" if severity == "warn" else "ℹ️")
    buttons = [
        _btn("⏸️ 暂停开仓", ACT_PAUSE, "pause"),
        _btn("🔓 解除熔断", ACT_UNLOCK, "unlock"),
    ]
    return build_md_card(title=f"{icon} {title}", env_tag=tag,
                         summary_quote=detail, buttons=buttons,
                         footer_hint="高危动作需二次确认")


def card_evo_md(*, strategy_name: str, principle: str, metrics: dict,
                env: str = "sim", mode: str = "") -> dict:
    """5. 进化策略推荐卡：顶部档位徽章 + 中文原理 + 样本外指标。"""
    tag = _env_tag_str(env)
    badge = mode_badge(mode) if mode else ""
    win = float(metrics.get("win_rate") or 0) * 100
    payoff = float(metrics.get("payoff_ratio") or metrics.get("payoff") or 0)
    sharpe = float(metrics.get("sharpe") or 0)
    ret = float(metrics.get("avg_return_pct") or metrics.get("avg_return") or 0)
    oos = metrics.get("oos") or {}
    bullets = [f"样本外：胜率 {win:.0f}% · 盈亏比 {payoff:.2f} · "
               f"Sharpe {sharpe:.2f} · 平均收益 {ret:.1f}%"]
    if oos:
        bullets.append(f"OOS 验证：收益 {oos.get('avg_return_pct')}% · "
                       f"回撤 {oos.get('max_dd_pct')}%")
    buttons = [
        _btn("✅ 晋升至实盘", ACT_PROMOTE, strategy_name),
        _btn("📝 查看详情", ACT_DETAIL, strategy_name),
    ]
    if badge:
        bullets.insert(0, f"当前档位：{badge}")
    return build_md_card(title=f"进化优胜策略 {strategy_name}", env_tag=tag,
                         summary_quote=principle, bullets=bullets,
                         buttons=buttons,
                         footer_hint="仅推模拟盘，实盘需人工 4 位确认码晋升")


def card_receipt_md(*, command: str, result: str, ok: bool = True,
                    env: str = "sim") -> dict:
    """6. 指令操作回执卡（暂停/恢复/平仓/锁定/绑定成功）。"""
    tag = _env_tag_str(env)
    icon = "✅" if ok else "❌"
    return build_md_card(title=f"{icon} {command}", env_tag=tag,
                         summary_quote=result,
                         footer_hint="回复 帮助 查看全部指令")


def card_confirm_md(*, action: str, summary: str, env: str = "sim",
                    ttl_sec: float = 15.0) -> dict:
    """7. 高危动作二次确认卡（红色警示，全平/解锁/晋升实盘）。"""
    tag = _env_tag_str(env)
    buttons = [
        _btn("⚠️ 确认执行", ACT_CONFIRM, f"confirm:{action}"),
        _btn("取消", ACT_CANCEL, f"cancel:{action}"),
    ]
    return build_md_card(title="🚨 高危动作二次确认", env_tag=tag,
                         summary_quote=summary,
                         bullets=[f"有效期 {ttl_sec:.0f} 秒，过期需重新发起",
                                  "此操作不可撤销，请确认无误"],
                         buttons=buttons,
                         footer_hint="点击上方按钮或回复确认码")


def card_pin_confirm_md(*, action: str, summary: str, env: str = "sim",
                        pin: str = "", ttl_sec: float = 30.0) -> dict:
    """7b. 高危动作 4 位随机确认码卡（一键清仓/解锁/晋升/单币平仓）。

    防误触：仅管理员精准回复该 4 位数字才执行。
    """
    tag = _env_tag_str(env)
    return build_md_card(title="🚨 高危操作 · 4 位确认码", env_tag=tag,
                         summary_quote=summary,
                         bullets=[f"请在 **{ttl_sec:.0f} 秒**内精准回复确认码",
                                  f"确认码：**{pin}**（仅本人可见，请勿外传）",
                                  "输入错误或不回复则自动失效"],
                         footer_hint="回复该 4 位数字执行，回复「取消」中止")


def card_promote_confirm_md(*, strategy_name: str, preview: dict,
                            env: str = "sim", pin: str = "",
                            ttl_sec: float = 30.0) -> dict:
    """7c. 晋升实盘高危确认卡：样本外 + 模拟实测 + 50U 棘轮 + 10x 红线。"""
    tag = _env_tag_str(env)
    m = preview.get("metrics") or {}
    oos = preview.get("oos") or m.get("oos") or {}
    sim = m.get("sim") or {}
    payoff = float(m.get("payoff_ratio") or m.get("payoff") or 0)
    win = float(m.get("win_rate") or 0) * 100
    bullets = [
        f"样本外：胜率 {float(oos.get('win_rate_pct', win) or 0):.1f}% · "
        f"回撤 {float(oos.get('max_dd_pct', 0) or 0):.1f}%",
        f"模拟实测：净盈亏 {float(sim.get('net', 0) or 0):+.2f}U · "
        f"盈亏比 {float(sim.get('payoff', payoff) or 0):.2f}",
        "实盘红线：50U 棘轮上限 · 10x 杠杆上限 · 单笔风险 ≤2% · 回撤 ≤6%",
        f"确认码：**{pin}**（{ttl_sec:.0f} 秒内有效）",
    ]
    return build_md_card(title=f"🚨 晋升实盘确认 · {strategy_name}", env_tag=tag,
                         summary_quote="仅管理员输入 4 位确认码后写入 8787 待命槽位",
                         bullets=bullets,
                         footer_hint="回复该 4 位数字执行，回复「取消」中止")


def card_help_md(*, help_text: str, env: str = "sim") -> dict:
    """8. 帮助菜单卡：全中文免斜杠指令手册。"""
    tag = _env_tag_str(env)
    lines = [ln.strip() for ln in str(help_text or "").splitlines() if ln.strip()]
    groups: list[str] = []
    cur = ""
    for ln in lines:
        if ln.startswith("📊") or ln.startswith("🔧") or ln.startswith("⚠️") \
                or ln.startswith("❓") or ln.startswith("【") or ln.startswith("🤖"):
            if cur:
                groups.append(cur)
            cur = ln
        elif cur:
            cur += "｜" + ln
        else:
            cur = ln
    if cur:
        groups.append(cur)
    return build_md_card(title="指令手册（纯中文免斜杠）", env_tag=tag,
                         bullets=groups or lines,
                         footer_hint="指令不区分大小写 · 卡片底部可回复 1/2/3 快捷路由")


def card_logs_md(*, logs: list[str], env: str = "sim",
                 limit: int = 15) -> dict:
    """8. 日志排障卡：脱敏转义后的错误日志（含堆栈与 URL 也不被拒收）。"""
    tag = _env_tag_str(env)
    picked = [str(x)[:120] for x in (logs or [])[:limit]]
    if not picked:
        return build_md_card(title="最近日志", env_tag=tag,
                             summary_quote="暂无日志",
                             footer_hint="回复 状态 看账户状态")
    return build_md_card(title=f"最近 {len(picked)} 条日志", env_tag=tag,
                         bullets=picked,
                         footer_hint="日志已脱敏转义，外链已去链")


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
        if action == ACT_PROMOTE_CONFIRM:
            # 晋升确认按钮：直接生成 4 位 PIN 确认卡（二次防误触）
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
