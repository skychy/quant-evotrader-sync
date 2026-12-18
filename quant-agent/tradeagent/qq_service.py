# -*- coding: utf-8 -*-
"""QQ 官方机器人常驻进程：WebSocket 收指令 + 主动推送告警/新闻。

启动：python -m tradeagent.qq_service --config config.yaml
需要：pip install qq-botpy
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from .config import load
from .qqbot import CommandProcessor, QQClient, parse_targets, parse_openids
from .run import load_dotenv

log = logging.getLogger("tradeagent.qq")


def _state_path(cfg: Any) -> Path:
    return Path(getattr(cfg.runtime, "state_file", "data/state.json"))


def _load_saved_qq(cfg: Any) -> None:
    """独立进程也读取网页保存的 QQ 非敏感配置。"""
    try:
        data = json.loads(_state_path(cfg).read_text(encoding="utf-8"))
        saved = data.get("qq") or {}
        for key, value in saved.items():
            if hasattr(cfg.qq, key):
                setattr(cfg.qq, key, value)
    except Exception:  # noqa: BLE001
        pass


class TradeQQBot:
    def __init__(self, cfg: Any):
        import botpy  # 延迟导入：只配置/测试时不需要安装 SDK

        self.cfg = cfg
        q = cfg.qq
        self._reload_evt = threading.Event()
        self._running = False
        intents = botpy.Intents.none()
        intents.public_messages = True
        self.client = self._make_client(botpy.Client, intents)
        self.processor = CommandProcessor(
            agent_url=q.agent_url, token=q.token,
            evolve_url=getattr(cfg, "evolve_base_url", "") or "http://192.168.1.101:8777",
            admin_openids=parse_openids(q.admin_openids),
            owner_openids=parse_openids(getattr(q, "owner_openids", "")),
        )
        from .qq_cards import InteractionRouter  # noqa: PLC0415
        self.router = InteractionRouter(
            self.processor,
            ttl_sec=float(getattr(q, "confirm_ttl_sec", 15.0) or 15.0),
        )
        self.sender = QQClient(q.app_id, q.secret)
        self.targets = parse_targets(q.push_targets)
        self.cursor_file = Path("data/qqbot_cursor.json")
        self.cursor = self._load_cursor()
        # 告警内容指纹冷却表：{指纹: 上次推送时间戳}，随 cursor 持久化
        try:
            self._alert_cd: dict[str, float] = dict(self.cursor.get("alert_cd") or {})
        except Exception:  # noqa: BLE001
            self._alert_cd = {}
        self.ids_file = Path("data/qqbot_ids.json")
        self._push_task: asyncio.Task | None = None
        # ── QQ 终极交互升级 v2 ──
        self.rich_media = bool(getattr(q, "rich_media", True))
        self.watchdog_interval = max(15, int(getattr(q, "watchdog_interval_sec", 60) or 60))
        self.watchdog_stale = max(30, int(getattr(q, "watchdog_stale_sec", 120) or 120))
        self.watchdog_cooldown = max(60, int(getattr(q, "watchdog_cooldown_sec", 900) or 900))
        self._watchdog_last_alert = 0.0
        self._watchdog_task: asyncio.Task | None = None
        # 55 分钟被动窗口配额保护：持久化 (last_msg_id,last_msg_ts,msg_seq)
        self.quota_file = Path("data/qqbot_quota.json")
        self._quota = self._load_quota()
        # 底部菜单注册（权限受限静默降级）
        if bool(getattr(q, "bot_menus", True)):
            try:
                self.sender.sync_bot_menus()
            except Exception as exc:  # noqa: BLE001
                log.info("底部菜单注册静默降级：%s", str(exc)[:100])

    def _remember_id(self, kind: str, openid: str) -> None:
        """记录用户主动发消息时产生的 OpenID，供个人中心排查使用。"""
        if not openid:
            return
        try:
            ids = json.loads(self.ids_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            ids = {}
        ids[kind] = {"openid": openid, "at": int(time.time())}
        self.ids_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ids_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(ids, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.ids_file)

    def _make_client(self, base: Any, intents: Any) -> Any:
        """botpy 1.x 通过重写方法监听事件，不使用装饰器注册。"""
        owner = self

        class OfficialClient(base):
            async def on_ready(self) -> None:
                log.info("QQ 官方机器人 WebSocket 已启动")
                owner._push_task = asyncio.create_task(owner._push_loop())
                owner._watchdog_task = asyncio.create_task(owner._watchdog_loop())

            async def on_c2c_message_create(self, message: Any) -> None:
                oid = str((getattr(message.author, "user_openid", None)
                           or getattr(message.author, "id", "")) or "")
                text = str(getattr(message, "content", "") or "").strip()
                owner._remember_id("user", oid)
                # 记录配额游标（55 分钟被动窗口）
                owner._record_quota(str(getattr(message, "id", "") or ""),
                                    str(getattr(message, "msg_seq", "") or ""))
                # 未配置白名单时自动绑定首个私聊用户
                bind = owner.processor.bind_owner(oid)
                if bind:
                    await message.reply(content=bind)
                log.info("收到 QQ 单聊：user_openid=%s content=%r", oid, text[:80])
                reply = await asyncio.to_thread(owner.processor.handle, text, oid)
                # 数字快捷接力：状态/战报/持仓等卡片底部提示，登记路由
                if reply and not reply.startswith("__"):
                    low = text.lower()
                    if low in ("状态", "战报", "账户", "账户战报"):
                        owner.processor.set_relay(oid, "持仓", 60.0)
                    elif low in ("持仓", "单子", "实时持仓"):
                        owner.processor.set_relay(oid, "净值图", 60.0)
                # ── 富媒体图文合一（净值图 / 进化看板）──
                if reply == "__CHART_RICH__":
                    await owner._reply_chart_rich("user", oid, message)
                    return
                if reply == "__EVO_DASH__":
                    await owner._reply_evo("user", oid, message)
                    return
                if reply == "__CHART__":
                    await owner._reply_chart("user", oid, message)
                    return
                # 全量卡片化：回复走免模板 Markdown 卡片（三级降级）
                if owner._card_enabled():
                    try:
                        owner._reply_md("user", oid, reply)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("卡片化回复失败，回退文本：%s", exc)
                        await message.reply(content=reply[:1800])
                else:
                    await message.reply(content=reply[:1800])

            async def on_interaction_create(self, interaction: Any) -> None:
                """互动按钮点击回调：路由动作 → 回执 → 回复结果。"""
                iid = str(getattr(interaction, "id", "") or "")
                oid = str(getattr(interaction, "user_openid", "")
                          or getattr(getattr(interaction, "user", None), "id", "") or "")
                data = getattr(interaction, "data", None)
                resolved = getattr(data, "resolved", None) or data
                action = str(getattr(resolved, "button_id", "")
                             or getattr(resolved, "action", "") or "")
                key = str(getattr(resolved, "button_data", "")
                          or getattr(resolved, "key", "") or "")
                # 兼容 "action:key" 打包形式
                if ":" in action and not key:
                    action, key = action.split(":", 1)
                log.info("QQ 按钮回调：event=%s openid=%s action=%s key=%s",
                         iid, oid, action, key)
                try:
                    await asyncio.to_thread(owner.sender.callback, iid)
                except Exception as exc:  # noqa: BLE001 - 回执失败不影响业务
                    log.warning("按钮回执失败：%s", exc)
                if not owner.processor._is_admin(oid):
                    if owner._card_enabled():
                        try:
                            owner._reply_md("user", oid, "无权限：仅白名单可操作")
                        except Exception as exc:  # noqa: BLE001
                            log.warning("卡片化回复失败：%s", exc)
                            await interaction.reply(content="无权限：仅白名单可操作")
                    else:
                        await interaction.reply(content="无权限：仅白名单可操作")
                    return
                reply = await asyncio.to_thread(owner.router.route, action, key, oid)
                if reply == "__CHART_RICH__":
                    await owner._reply_chart_rich("user", oid, interaction)
                    return
                if reply == "__EVO_DASH__":
                    await owner._reply_evo("user", oid, interaction)
                    return
                if reply == "__CHART__":
                    await owner._reply_chart("user", oid, interaction)
                    return
                if reply:
                    if owner._card_enabled():
                        try:
                            owner._reply_md("user", oid, reply)
                        except Exception as exc:  # noqa: BLE001
                            log.warning("卡片化回复失败：%s", exc)
                            await interaction.reply(content=reply[:1800])
                    else:
                        await interaction.reply(content=reply[:1800])

            async def on_group_at_message_create(self, message: Any) -> None:
                oid = str((getattr(message.author, "member_openid", None)
                           or getattr(message.author, "id", "")) or "")
                group_oid = str(getattr(message, "group_openid", "") or "")
                text = str(getattr(message, "content", "") or "").strip()
                owner._remember_id("member", oid)
                owner._remember_id("group", group_oid)
                log.info("收到 QQ 群消息：group_openid=%s member_openid=%s content=%r",
                         group_oid, oid, text[:80])
                if text.strip().lower() in ("群id", "/groupid", "groupid", "我的群id"):
                    await message.reply(content=f"本群 OpenID：\n{group_oid}\n\n群推送目标填写：group:{group_oid}")
                    return
                reply = await asyncio.to_thread(owner.processor.handle, text, oid)
                # 富媒体图文合一（群聊同样支持）
                if reply == "__CHART_RICH__":
                    await owner._reply_chart_rich("group", group_oid, message)
                    return
                if reply == "__EVO_DASH__":
                    await owner._reply_evo("group", group_oid, message)
                    return
                if owner._card_enabled():
                    try:
                        owner._reply_md("user", oid, reply)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("卡片化回复失败：%s", exc)
                        await message.reply(content=reply[:1800])
                else:
                    await message.reply(content=reply[:1800])

        return OfficialClient(intents=intents)

    async def _reply_chart(self, target_type: str, openid: str,
                           message: Any) -> None:
        """发送 7 日净值 PNG；失败降级纯文本。"""
        try:
            png = await asyncio.to_thread(self.processor.chart_png, days=7)
        except Exception as exc:  # noqa: BLE001
            png, err = None, str(exc)
        else:
            err = ""
        if not png:
            err_txt = f"净值图生成失败：{err or '权益历史不足'}（已降级为文本）"
            if self._card_enabled():
                try:
                    self._reply_md(target_type, openid, err_txt)
                except Exception as exc:  # noqa: BLE001
                    log.warning("图表降级回执卡片失败：%s", exc)
                    await message.reply(content=err_txt)
            else:
                await message.reply(content=err_txt)
            return
        try:
            await asyncio.to_thread(self.sender.send_image,
                                    target_type, openid, png)
        except Exception as exc:  # noqa: BLE001
            log.warning("发送净值图失败：%s", exc)
            err_txt = f"净值图发送失败：{exc}"
            if self._card_enabled():
                try:
                    self._reply_md(target_type, openid, err_txt)
                except Exception as exc2:  # noqa: BLE001
                    log.warning("图表降级回执卡片失败：%s", exc2)
                    await message.reply(content=err_txt)
            else:
                await message.reply(content=err_txt)

    async def _reply_chart_rich(self, target_type: str, openid: str,
                                message: Any) -> None:
        """7 日净值曲线 PNG 嵌入 Markdown 卡片顶部（图文合一，富媒体）。"""
        png = await asyncio.to_thread(self.processor.chart_png, days=7)
        if not png:
            err_txt = "净值图生成失败：权益历史不足（已降级为文本）"
            if self._card_enabled():
                try:
                    self._reply_md(target_type, openid, err_txt)
                except Exception as exc:  # noqa: BLE001
                    await message.reply(content=err_txt)
            else:
                await message.reply(content=err_txt)
            return
        try:
            status = await asyncio.to_thread(self.processor.get, "/api/state")
            env = self._env_kind()
            text = (f"7 日净值曲线\n"
                    f"权益 {status.get('equity')} USDT · 日初 {status.get('day_start_equity')} USDT\n"
                    f"回复 1 查持仓 ｜ 2 净值图 ｜ 3 进化进度")
            await asyncio.to_thread(self._reply_rich, target_type, openid, text,
                                    env=env, png=png, alt="7日净值曲线")
        except Exception as exc:  # noqa: BLE001
            log.warning("图文合一净值卡发送失败，降级纯文本：%s", exc)
            try:
                self._reply_md(target_type, openid,
                               f"净值图：权益 {status.get('equity')} USDT")
            except Exception:  # noqa: BLE001
                await message.reply(content="净值图已生成，但发送失败")

    async def _reply_evo(self, target_type: str, openid: str, message: Any) -> None:
        """进化策略暗色看板长图 + 图文合一卡片（失败降级纯文本卡片）。"""
        try:
            strategies = (await asyncio.to_thread(
                self.processor.get, "/api/evo/strategies?env=sim")).get("strategies") or []
        except Exception as exc:  # noqa: BLE001
            strategies = []
            log.warning("读取进化策略失败：%s", exc)
        if strategies:
            sent = await asyncio.to_thread(self._reply_evo_dashboard,
                                           target_type, openid, strategies)
            if sent:
                return
        # 降级：文本卡片
        text = "🧬 进化策略库：\n" + "\n".join(
            f"- {s.get('name')} 盈亏比 "
            f"{float((s.get('metrics') or {}).get('payoff_ratio') or 0):.2f}"
            for s in strategies[:5]) or "策略库暂无进化策略"
        if self._card_enabled():
            try:
                self._reply_md(target_type, openid, text)
            except Exception as exc:  # noqa: BLE001
                await message.reply(content=text[:1800])
        else:
            await message.reply(content=text[:1800])

    def _load_cursor(self) -> dict[str, Any]:
        try:
            return json.loads(self.cursor_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"alert_id": 0, "news": {}, "alert_initialized": False}

    # ---------------------------------------------------------- 55 分钟配额保护
    def _load_quota(self) -> dict[str, Any]:
        try:
            return json.loads(self.quota_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save_quota(self) -> None:
        try:
            self.quota_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.quota_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._quota, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.quota_file)
        except Exception as exc:  # noqa: BLE001
            log.warning("保存 QQ 配额游标失败：%s", exc)

    def _record_quota(self, msg_id: str, msg_seq: str) -> None:
        """记录管理员最近一次有效消息（被动窗口配额保护起点）。"""
        try:
            self._quota["last_msg_id"] = str(msg_id or "")
            self._quota["last_msg_ts"] = time.time()
            self._quota["msg_seq"] = str(msg_seq or "")
            self._save_quota()
        except Exception as exc:  # noqa: BLE001
            log.warning("记录 QQ 配额游标失败：%s", exc)

    def _within_passive_window(self) -> bool:
        """55 分钟内是否有管理员主动消息（被动窗口内优先走被动回复）。"""
        ts = float(self._quota.get("last_msg_ts") or 0)
        window_min = float(getattr(self.cfg.qq, "passive_window_min", 55.0) or 55.0)
        return bool(ts and time.time() - ts < window_min * 60)

    # ---------------------------------------------------------- 富媒体回复
    def _reply_rich(self, target_type: str, openid: str, text: str,
                    *, env: str = "", png: bytes | None = None,
                    alt: str = "图表") -> None:
        """富媒体图文合一回复：png 存在则上传并嵌入 qqbot-media://，失败降级文本卡片。"""
        from . import qq_cards  # noqa: PLC0415
        env_tag = ("🔵【模拟】" if env == "sim"
                   else "🟢【实盘】" if env == "live" else "")
        payload = qq_cards.text_to_md_card(text, env_tag=env_tag)
        if png and self.rich_media:
            try:
                ref = self.sender.upload_media(target_type, openid, png)
                self.sender.send_md_card_with_media(
                    target_type, openid, payload, media_ref=ref, alt=alt,
                    fallback_text=text)
                return
            except Exception as exc:  # noqa: BLE001 - 上传失败降级纯文本卡片
                log.warning("富媒体上传失败，降级纯文本卡片：%s", str(exc)[:120])
        self.sender.send_md_card(target_type, openid, payload,
                                 fallback_text=text)

    def _reply_evo_dashboard(self, target_type: str, openid: str,
                             strategies: list[dict]) -> bool:
        """进化策略暗色看板长图 + 图文合一卡片。返回是否已发送。"""
        if not self.rich_media:
            return False
        try:
            from . import qq_charts  # noqa: PLC0415
            png = qq_charts.strategy_dashboard_png(strategies)
        except Exception as exc:  # noqa: BLE001
            log.warning("暗色看板生成失败：%s", str(exc)[:100])
            return False
        if not png:
            return False
        try:
            ref = self.sender.upload_media(target_type, openid, png)
            # 顶部醒目展示 8777 当前档位徽章（纯学习/模拟盘测试/实盘交易）
            try:
                mode, _raw, _ok = self.processor.evo_current_mode()
                from . import qq_cards  # noqa: PLC0415
                badge = qq_cards.mode_badge(mode)
            except Exception:  # noqa: BLE001
                badge = "🧠 纯学习"
            text = (f"▎当前档位：{badge}\n"
                    "🧬 进化策略看板（前 5 名高盈亏比）\n"
                    "样本外 + 模拟盘实测 · 晋升实盘需人工确认码")
            from . import qq_cards  # noqa: PLC0415
            payload = qq_cards.text_to_md_card(text, env_tag="🔵【模拟】")
            self.sender.send_md_card_with_media(
                target_type, openid, payload, media_ref=ref, alt="进化策略看板",
                fallback_text=text)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("暗色看板发送失败，降级文本：%s", str(exc)[:100])
            return False

    # ---------------------------------------------------------- 心跳看门狗
    def _probe_port(self, port: int) -> bool:
        """只读探测单个端口：返回 True 表示数据新鲜（未断流）。

        8777 用 /api/evolve/status（含 ts）；8787/8788 用 /api/state（含 last_eval_at
        与 next_bar_at 佐证行情时效）。仅做只读 GET，绝不写。
        """
        import urllib.request  # noqa: PLC0415
        probe = ("http://127.0.0.1:{}/api/evolve/status".format(port)
                 if port == 8777 else
                 "http://127.0.0.1:{}/api/state".format(port))
        try:
            with urllib.request.urlopen(probe, timeout=6) as resp:
                import json  # noqa: PLC0415
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - 网络/HTTP 异常视为断流
            return False
        # 行情时效：state 带 last_eval_at / next_bar_at；evolve 带 ts
        ts = float(data.get("ts")
                   or data.get("last_eval_at")
                   or data.get("updated_at") or 0)
        if not ts:
            # 无时间戳字段：服务在线即视为新鲜（HTTP 200 已证明进程活着）
            return True
        return (time.time() - ts) < self.watchdog_stale

    async def _watchdog_loop(self) -> None:
        """每 60 秒只读轮询 8777/8787/8788 数据时效，断流超 120 秒告警（15 分钟防抖）。"""
        ports = (8777, 8787, 8788)
        while True:
            try:
                stale = [p for p in ports if not self._probe_port(p)]
                if stale and time.time() - self._watchdog_last_alert > self.watchdog_cooldown:
                    self._watchdog_last_alert = time.time()
                    msg = ("⚠️ 三端口心跳告警：端口 {} 数据断流超 {} 秒，"
                           "请检查对应服务".format("、".join(map(str, stale)),
                                                 self.watchdog_stale))
                    await asyncio.to_thread(self._send_all, msg)
            except Exception as exc:  # noqa: BLE001
                log.warning("心跳看门狗异常：%s", exc)
            await asyncio.sleep(self.watchdog_interval)

    def _save_cursor(self) -> None:
        try:
            self.cursor_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cursor_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cursor, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.cursor_file)
        except Exception as exc:  # noqa: BLE001
            log.warning("保存 QQ 推送游标失败：%s", exc)

    async def _send_all(self, text: str) -> None:
        for target in self.targets:
            try:
                await asyncio.to_thread(self.sender.send, target["type"], target["id"], text)
            except Exception as exc:  # noqa: BLE001
                log.warning("QQ 推送失败 %s:%s：%s", target["type"], target["id"], exc)

    async def _push_loop(self) -> None:
        last_news = 0.0
        last_digest_day = ""
        while True:
            try:
                if self.cfg.qq.push_alerts:
                    await asyncio.to_thread(self._push_alerts)
                now = time.time()
                if self.cfg.qq.push_gate_news and now - last_news >= self.cfg.qq.news_interval_sec:
                    await asyncio.to_thread(self._push_news)
                    last_news = now
                # 每日战报：到达 daily_report_hour 推送一次（同一天不重复）
                hour = int(getattr(self.cfg.qq, "daily_report_hour", 8) or 8)
                if hour > 0:
                    day_key = time.strftime("%Y-%m-%d")
                    if (day_key != last_digest_day
                            and int(time.strftime("%H")) >= hour):
                        await asyncio.to_thread(self._push_digest)
                        last_digest_day = day_key
            except Exception as exc:  # noqa: BLE001
                log.warning("QQ 推送循环异常：%s", exc)
            await asyncio.sleep(15)

    def _buffer_sim_alert(self, item: dict) -> None:
        """模拟盘 55 分钟窗口外：非紧急告警缓冲到每日战报汇总，不单独推。"""
        try:
            buf_file = Path("data/qqbot_sim_buffer.json")
            buf = json.loads(buf_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            buf = {"day": "", "items": []}
        day = time.strftime("%Y-%m-%d")
        if buf.get("day") != day:
            buf = {"day": day, "items": []}
        txt = str(item.get("text") or "")[:120]
        if txt and txt not in buf["items"]:
            buf["items"].append(txt)
        try:
            buf_file.parent.mkdir(parents=True, exist_ok=True)
            buf_file.write_text(json.dumps(buf, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log.warning("缓冲模拟盘告警失败：%s", exc)

    def _push_digest(self) -> None:
        """每日战报：状态 + 持仓 + 近 5 笔成交，按分级通知路由（卡片化）。"""
        if not self._notify_ok("digest"):
            return
        try:
            from . import qq_cards  # noqa: PLC0415
            status = self.processor.get("/api/state")
            env = self._env_kind()
            tag = "🟢【实盘】" if env == "live" else "🔵【模拟】"
            text = (f"每日战报 {time.strftime('%Y-%m-%d')}\n"
                    f"权益 {status.get('equity')} USDT · 日初 {status.get('day_start_equity')} USDT\n"
                    f"持仓 {len(status.get('positions') or [])} 个 · "
                    f"{'DRY-RUN' if status.get('dry_run') else '实盘'}")
            # 55 分钟窗口外模拟盘静默汇总：把缓冲的非紧急告警并入战报
            if env == "sim":
                try:
                    buf_file = Path("data/qqbot_sim_buffer.json")
                    buf = json.loads(buf_file.read_text(encoding="utf-8"))
                    if buf.get("day") == time.strftime("%Y-%m-%d") and buf.get("items"):
                        text += "\n汇总告警（被动窗口外）：\n" + "\n".join(
                            f"- {x}" for x in buf["items"][-8:])
                        buf["items"] = []
                        buf_file.write_text(json.dumps(buf, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
                except Exception as exc:  # noqa: BLE001
                    log.warning("读取模拟盘缓冲失败：%s", exc)
            payload = qq_cards.text_to_md_card(text, env_tag=tag)
            for target in self.targets:
                self.sender.send_md_card(target["type"], target["id"],
                                         payload, fallback_text=text)
        except Exception as exc:  # noqa: BLE001
            log.warning("每日战报推送失败：%s", exc)

    def _card_enabled(self) -> bool:
        """全局卡片开关：默认 true（所有消息走免模板 Markdown 卡片）。"""
        try:
            return bool(getattr(self.cfg.qq, "all_messages_card", True))
        except Exception:  # noqa: BLE001
            return True

    def _reply_md(self, target_type: str, openid: str, text: str,
                  *, env: str = "") -> None:
        """把任意文本回复/推送统一走免模板 Markdown 卡片（三级降级）。

        卡片化：text_to_md_card 首行作标题，其余作列表；含按钮的已由
        调用方用专用 card_*_md 生成。失败由 sender.send_md_card 三级降级。
        """
        from . import qq_cards  # noqa: PLC0415
        env_tag = ("🔵【模拟】" if env == "sim"
                   else "🟢【实盘】" if env == "live" else "")
        payload = qq_cards.text_to_md_card(text, env_tag=env_tag)
        self.sender.send_md_card(target_type, openid, payload,
                                 fallback_text=text)

    def _env_kind(self) -> str:
        """当前推送环境（sim/live）。按 state.data_source 判定并缓存 60 秒。"""
        now = time.time()
        if getattr(self, "_env_cache_ts", 0) and now - self._env_cache_ts < 60:
            return self._env_cache
        try:
            src = str(self.processor.get("/api/state").get("data_source") or "")
        except Exception:  # noqa: BLE001
            src = ""
        env = "live" if src in ("live", "paper") else "sim"
        self._env_cache, self._env_cache_ts = env, now
        return env

    def _notify_ok(self, category: str) -> bool:
        """分级通知路由：实盘全量，模拟盘只推 protection 与 digest。"""
        from .qqbot import notify_allowed  # noqa: PLC0415
        q = self.cfg.qq
        return notify_allowed(
            self._env_kind(), category,
            live_rule=str(getattr(q, "notify_live", "all") or "all"),
            sim_rule=str(getattr(q, "notify_sim", "protection,digest") or ""),
        )

    @staticmethod
    def _alert_category(item: dict) -> str:
        """按告警内容归类通知类别。"""
        text = str(item.get("text") or "")
        lvl = str(item.get("level") or "").lower()
        if any(k in text for k in ("熔断", "止损", "保护单", "点差", "冷却", "风控")):
            return "protection"
        if item.get("card"):
            return "exit"
        if "开仓" in text or "建仓" in text:
            return "entry"
        if "进化" in text or "策略推送" in text:
            return "evolve"
        return "protection" if lvl in ("warn", "error") else "entry"

    @staticmethod
    def _alert_cooldown_sec(cfg: Any) -> int:
        """同类告警内容冷却秒数，默认 30 分钟（qq.alert_cooldown_sec 可覆盖，0=关闭）。"""
        raw = getattr(getattr(cfg, "qq", None), "alert_cooldown_sec", 1800)
        try:
            val = 1800 if raw is None else int(raw)
        except Exception:  # noqa: BLE001
            val = 1800
        return max(0, val)

    @staticmethod
    def _alert_fingerprint(item: dict) -> str:
        """告警内容指纹：日期/时间/数字（价格、数量、金额、百分比等）归一化为 #，
        完全相同或仅数值微调的同类告警归到同一指纹，用于冷却去重。"""
        text = str(item.get("text") or "")
        norm = re.sub(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?", "#", text)
        norm = re.sub(r"[-+]?\d+(?:\.\d+)?%?", "#", norm)
        norm = re.sub(r"\s+", " ", norm).strip()
        return norm[:160]

    def _push_alerts(self) -> None:
        since = int(self.cursor.get("alert_id") or 0)
        data = self.processor.get(f"/api/alerts?since={since}")
        alerts = data.get("alerts") or []
        # 游标自愈：engine 每次重启后告警 id 若从 0 重排，持久化的游标（如 413）
        # 会永远大于新 id，于是「平仓卡片 + 告警文本」全部静默漏推。
        # 用 since=0 探当前最大 id，比游标小说明发生过重排，对齐后再继续推。
        if not alerts and since > 0:
            try:
                all_alerts = self.processor.get("/api/alerts?since=0").get("alerts") or []
                if all_alerts:
                    top = max(int(x.get("id") or 0) for x in all_alerts)
                    if top < since:
                        log.warning(
                            "QQ 推送游标 %d 大于当前最大告警 id %d（engine 重启重排过），已重置游标",
                            since, top,
                        )
                        self.cursor["alert_id"] = top
                        self._save_cursor()
                        since = top
                        data = self.processor.get(f"/api/alerts?since={since}")
                        alerts = data.get("alerts") or []
            except Exception as exc:  # noqa: BLE001
                log.warning("QQ 推送游标自愈失败：%s", exc)
        if alerts and not self.cursor.get("alert_initialized"):
            self.cursor["alert_id"] = max(int(x.get("id") or 0) for x in alerts)
            self.cursor["alert_initialized"] = True
            self._save_cursor()
            return
        for item in alerts:
            # 静默：每日亏损限额触发属于风控内部提示，不推 QQ（文本与卡片都跳过）
            _text0 = str(item.get("text") or "")
            if "每日亏损限额触发" in _text0:
                self.cursor["alert_id"] = max(int(self.cursor.get("alert_id") or 0), int(item.get("id") or 0))
                self._save_cursor()
                continue
            card = item.get("card")
            if not self._notify_ok(self._alert_category(item)):
                # 分级静默：模拟盘的普通开平仓不推，避免刷屏
                self.cursor["alert_id"] = max(int(self.cursor.get("alert_id") or 0), int(item.get("id") or 0))
                self._save_cursor()
                continue
            # 55 分钟被动窗口配额保护：模拟盘非紧急告警，超出窗口静默汇总至每日战报，
            # 主动配额优先留给实盘熔断与里程碑告警。
            if (self._env_kind() == "sim"
                    and not self._within_passive_window()
                    and self._alert_category(item) not in ("protection", "digest")):
                self._buffer_sim_alert(item)
                self.cursor["alert_id"] = max(int(self.cursor.get("alert_id") or 0), int(item.get("id") or 0))
                self._save_cursor()
                continue
            # 内容指纹冷却：同类告警（文本相同或仅数值变化）冷却期内只打本地日志，
            # 不再发 QQ；交易日切换、每日战报与带结构化平仓卡片的成交事件不受影响。
            fp = ""
            cd_sec = self._alert_cooldown_sec(self.cfg)
            cooldown_exempt = (bool(card) or "新交易日" in _text0
                               or "每日战报" in _text0)
            if cd_sec > 0 and not cooldown_exempt:
                fp = f"{self._env_kind()}|{self._alert_fingerprint(item)}"
                now_ts = time.time()
                last_ts = float(self._alert_cd.get(fp) or 0.0)
                if last_ts and now_ts - last_ts < cd_sec:
                    log.info(
                        "QQ 告警冷却跳过（同类内容 %d 秒冷却，剩余 %d 秒，仅本地记录）：%s",
                        cd_sec, max(0, int(cd_sec - (now_ts - last_ts))), _text0[:160],
                    )
                    self.cursor["alert_id"] = max(int(self.cursor.get("alert_id") or 0), int(item.get("id") or 0))
                    self._save_cursor()
                    continue
            env_tag = "🟢【实盘】" if self._env_kind() == "live" else "🔵【模拟】"
            if card:
                # 平仓记录带结构化数据 → 绘制图片卡片推送
                self._push_card(card)
            text = f"{env_tag} [{item.get('level','info').upper()}] {item.get('text','')}"
            sent_card = False
            q = self.cfg.qq
            # 全量卡片化：优先免模板 Markdown 卡片（风控/告警），带高危按钮
            if self._card_enabled():
                try:
                    from . import qq_cards  # noqa: PLC0415
                    cat = self._alert_category(item)
                    lvl = str(item.get("level") or "info")
                    sev = "error" if lvl in ("error", "critical") else (
                        "warn" if lvl == "warn" else "info")
                    payload = qq_cards.card_risk_md(
                        title=str(item.get("text") or "风控告警")[:40],
                        detail=str(item.get("text") or ""),
                        env=self._env_kind(), severity=sev)
                    for target in self.targets:
                        self.sender.send_md_card(target["type"], target["id"],
                                                 payload, fallback_text=text)
                    sent_card = True
                except Exception as exc:  # noqa: BLE001 - 卡片失败必须降级文本
                    log.warning("发送免模板卡片失败，降级为文本：%s", exc)
            elif getattr(q, "enable_buttons", True):
                try:
                    from . import qq_cards  # noqa: PLC0415
                    cat = self._alert_category(item)
                    if cat == "protection":
                        built = qq_cards.card_alert(
                            title="风控告警", desc=str(item.get("text") or ""),
                            env=self._env_kind(),
                            enable_buttons=True,
                            template_id=str(getattr(q, "button_template_id", "") or ""),
                        )
                    else:
                        built = qq_cards.card_digest(
                            title=item.get("level", "info"),
                            desc=str(item.get("text") or ""),
                            env=self._env_kind(),
                            enable_buttons=True,
                            template_id=str(getattr(q, "button_template_id", "") or ""),
                        )
                    if built.get("kind") == "ark":
                        for target in self.targets:
                            self.sender.send_card(target["type"], target["id"], built["ark"])
                        sent_card = True
                except Exception as exc:  # noqa: BLE001 - 卡片失败必须降级文本
                    log.warning("发送互动卡片失败，降级为文本：%s", exc)
            if not sent_card:
                for target in self.targets:
                    self.sender.send(target["type"], target["id"], text)
            if fp:
                now_ts = time.time()
                self._alert_cd[fp] = now_ts
                keep_sec = max(cd_sec * 4, 86400)
                self._alert_cd = {k: v for k, v in self._alert_cd.items()
                                  if now_ts - float(v or 0) < keep_sec}
                if len(self._alert_cd) > 500:
                    self._alert_cd = dict(sorted(self._alert_cd.items(),
                                                 key=lambda kv: kv[1])[-500:])
                self.cursor["alert_cd"] = self._alert_cd
            self.cursor["alert_id"] = max(int(self.cursor.get("alert_id") or 0), int(item.get("id") or 0))
            self._save_cursor()

    def _push_card(self, card: dict) -> None:
        """把平仓记录画成图片卡片，逐目标上传并发送。失败只记 warning。"""
        try:
            from . import card as card_mod
            png = card_mod.render_card(card)
        except Exception as exc:  # noqa: BLE001
            log.warning("生成交易卡片失败（回退文本推送）：%s", exc)
            return
        for target in self.targets:
            try:
                self.sender.send_image(target["type"], target["id"], png)
            except Exception as exc:  # noqa: BLE001
                log.warning("QQ 图片卡片推送失败 %s:%s：%s",
                            target["type"], target["id"], exc)

    def _push_news(self) -> None:
        from . import qq_cards  # noqa: PLC0415
        data = self.processor.get("/api/news?source=all&limit=20")
        seen = self.cursor.setdefault("news", {})
        for item in data.get("fresh") or []:
            key = f"{item.get('source')}:{item.get('id')}"
            if seen.get(key):
                continue
            text = f"【{item.get('source')} 资讯】{item.get('title')}\n{item.get('url')}"
            payload = qq_cards.text_to_md_card(text)
            for target in self.targets:
                self.sender.send_md_card(target["type"], target["id"], payload,
                                         fallback_text=text)
            seen[key] = int(time.time())
            self._save_cursor()
        # 只保留最近 500 条，长期运行不会无限增长。
        if len(seen) > 500:
            for key in sorted(seen, key=seen.get)[:len(seen) - 500]:
                seen.pop(key, None)
            self._save_cursor()

    def run(self) -> None:
        """WebSocket 长连接：主动外连官方网关（不开任何入站端口）。

        内置指数退避自动重连（5s → 300s 封顶），心跳由 botpy 维护；
        断线期间推送游标持久化在 cursor 文件，重连后从断点续推。
        reload() 置位 _reload_evt 以触发即时重连（个人中心保存后热更新）。
        """
        self._running = True
        backoff = 5.0
        max_backoff = 300.0
        while self._running:
            # 热重载信号：立即退出当前连接，下一轮用新配置重连
            if self._reload_evt.is_set():
                self._reload_evt.clear()
                log.info("QQ 配置已热更新，正在重连网关…")
                try:
                    self.client.close()
                except Exception:  # noqa: BLE001
                    pass
            started = time.time()
            try:
                log.info("QQ WebSocket 连接中…（appid=%s）", self.cfg.qq.app_id)
                self.client.run(appid=self.cfg.qq.app_id, secret=self.cfg.qq.secret)
                log.warning("QQ WebSocket 连接正常退出")
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - 任何异常都要重连
                log.warning("QQ WebSocket 异常断开：%s", exc)
            # 跑够 60 秒说明是真实稳定运行，重置退避；否则指数增长
            if time.time() - started > 60:
                backoff = 5.0
            log.warning("%.0f 秒后重连 QQ 网关…", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)

    def reload(self) -> None:
        """请求重连（个人中心保存 QQ 配置后调用）。"""
        self._reload_evt.set()
        log.info("QQ 机器人收到热重载请求")

    def stop(self) -> None:
        self._running = False
        self._reload_evt.set()


# --------------------------------------------------------------------------- #
# 模块级单例 + 同 AppID 防 WebSocket 互踢保护
# --------------------------------------------------------------------------- #
_QQ_BOT: "TradeQQBot | None" = None
_BOT_LOCK = threading.Lock()


class _WSLock:
    """同 AppID 的 WebSocket 租约锁：8787（实盘）优先，8788 让位。

    用 /tmp/qq_ws_<appid>.lock 文件 + 端口优先级做选举：
    低端口（8787）拥有 WebSocket 接收指令；高端口（8788）只走 HTTP
    主动推送（OpenAPI 不受单连接限制），不建 WebSocket，避免互踢。
    """

    def __init__(self, app_id: str, api_port: int):
        self.app_id = str(app_id or "").strip()
        self.api_port = int(api_port or 0)
        self.lock_path = Path(f"/tmp/qq_ws_{self.app_id or 'x'}.lock")

    def should_hold_ws(self) -> bool:
        """是否由本节点维护 WebSocket 接收指令。

        同 AppID 多个实例时，只让「最小端口」的节点建连（8787 优先）。
        其余节点返回 False，仅走 HTTP 推送。本机单实例时返回 True。
        """
        if not self.app_id:
            return False
        try:
            # 读已登记端口；若已有更小端口的存活节点，本节点让位
            existing = []
            if self.lock_path.exists():
                for line in self.lock_path.read_text(
                        encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line:
                        try:
                            existing.append(int(line))
                        except ValueError:
                            continue
            # 若没有登记，或本节点端口已是最小，则持有
            if not existing or self.api_port <= min(existing):
                # 登记本节点端口
                self.lock_path.write_text(
                    f"{self.api_port}\n", encoding="utf-8")
                return True
            return False
        except Exception:  # noqa: BLE001 - 锁文件失败则按本机单实例处理
            return True

    def release(self) -> None:
        try:
            if self.lock_path.exists():
                self.lock_path.unlink()
        except Exception:  # noqa: BLE001
            pass


def ensure_qq_bot(cfg: Any) -> "TradeQQBot | None":
    """确保 QQ 机器人守护线程在跑（个人中心保存后热重载入口）。

    返回正在运行的 bot；未启用/凭证缺失/非持有 WebSocket 节点返回 None。
    同 AppID 防冲突：仅持有 WebSocket 的节点建连，其余走 HTTP 推送。
    """
    global _QQ_BOT
    q = getattr(cfg, "qq", None)
    if q is None or not q.enabled:
        return None
    if not q.app_id or not q.secret:
        return None
    api_port = int(getattr(cfg, "api", None) and getattr(cfg.api, "port", 0) or 0)
    ws = _WSLock(q.app_id, api_port)
    if not ws.should_hold_ws():
        log.info("检测到同 AppID 的更低端口节点持有 WebSocket，"
                 "本节点（端口 %s）仅走 HTTP 主动推送，不建 WebSocket。",
                 api_port)
        return None
    with _BOT_LOCK:
        if _QQ_BOT is None or not getattr(_QQ_BOT, "_running", False):
            try:
                _QQ_BOT = TradeQQBot(cfg)
                threading.Thread(target=_QQ_BOT.run, name="qq-official",
                                 daemon=True).start()
                log.info("QQ 机器人守护线程已启动（appid=%s，端口=%s）",
                         q.app_id, api_port)
            except Exception as exc:  # noqa: BLE001
                log.error("QQ 机器人启动失败（交易继续运行）：%s", exc)
                return None
        else:
            # 已运行：更新配置并请求重连（热重载）
            _QQ_BOT.cfg = cfg
            _QQ_BOT.reload()
            log.info("QQ 机器人配置已热更新，请求重连")
        return _QQ_BOT


def reload_qq_bot(cfg: Any) -> bool:
    """强制重连（个人中心保存后调用）。"""
    bot = ensure_qq_bot(cfg)
    if bot is None:
        return False
    bot.reload()
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="QQ 官方机器人服务")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg_path = Path(args.config)
    load_dotenv(cfg_path.parent / ".env", Path(".env"))
    cfg = load(cfg_path)
    _load_saved_qq(cfg)
    if not cfg.qq.enabled:
        print("QQ 机器人未启用，请在个人中心保存配置后再启动。")
        return 2
    if not cfg.qq.app_id or not cfg.qq.secret:
        print("缺少 App ID 或 App Secret。")
        return 2
    try:
        import botpy  # noqa: F401
    except ImportError:
        print("缺少依赖，请先执行：pip install qq-botpy")
        return 2
    bot = ensure_qq_bot(cfg)
    if bot is None:
        print("本节点未持有 WebSocket（同 AppID 更低端口节点已接管），"
              "仅走 HTTP 主动推送；如需独占请关闭 8787 的 QQ 或改端口。")
        return 2
    bot.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
