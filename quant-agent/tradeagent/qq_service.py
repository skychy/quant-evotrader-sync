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
        intents = botpy.Intents.none()
        intents.public_messages = True
        self.client = self._make_client(botpy.Client, intents)
        self.processor = CommandProcessor(
            agent_url=q.agent_url, token=q.token,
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
        self.ids_file = Path("data/qqbot_ids.json")
        self._push_task: asyncio.Task | None = None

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

            async def on_c2c_message_create(self, message: Any) -> None:
                oid = str((getattr(message.author, "user_openid", None)
                           or getattr(message.author, "id", "")) or "")
                text = str(getattr(message, "content", "") or "").strip()
                owner._remember_id("user", oid)
                # 未配置白名单时自动绑定首个私聊用户
                bind = owner.processor.bind_owner(oid)
                if bind:
                    await message.reply(content=bind)
                log.info("收到 QQ 单聊：user_openid=%s content=%r", oid, text[:80])
                reply = await asyncio.to_thread(owner.processor.handle, text, oid)
                if reply == "__CHART__":
                    await owner._reply_chart("user", oid, message)
                    return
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
                    await interaction.reply(content="无权限：仅白名单可操作")
                    return
                reply = await asyncio.to_thread(owner.router.route, action, key, oid)
                if reply == "__CHART__":
                    await owner._reply_chart("user", oid, interaction)
                    return
                if reply:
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
            await message.reply(
                content=f"净值图生成失败：{err or '权益历史不足'}（已降级为文本）")
            return
        try:
            await asyncio.to_thread(self.sender.send_image,
                                    target_type, openid, png)
        except Exception as exc:  # noqa: BLE001
            log.warning("发送净值图失败：%s", exc)
            await message.reply(content=f"净值图发送失败：{exc}")

    def _load_cursor(self) -> dict[str, Any]:
        try:
            return json.loads(self.cursor_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"alert_id": 0, "news": {}, "alert_initialized": False}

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
        while True:
            try:
                if self.cfg.qq.push_alerts:
                    await asyncio.to_thread(self._push_alerts)
                now = time.time()
                if self.cfg.qq.push_gate_news and now - last_news >= self.cfg.qq.news_interval_sec:
                    await asyncio.to_thread(self._push_news)
                    last_news = now
            except Exception as exc:  # noqa: BLE001
                log.warning("QQ 推送循环异常：%s", exc)
            await asyncio.sleep(15)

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
            env_tag = "🟢【实盘】" if self._env_kind() == "live" else "🔵【模拟】"
            if card:
                # 平仓记录带结构化数据 → 绘制图片卡片推送
                self._push_card(card)
            text = f"{env_tag} [{item.get('level','info').upper()}] {item.get('text','')}"
            sent_card = False
            q = self.cfg.qq
            if getattr(q, "enable_buttons", True):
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
        data = self.processor.get("/api/news?source=all&limit=20")
        seen = self.cursor.setdefault("news", {})
        for item in data.get("fresh") or []:
            key = f"{item.get('source')}:{item.get('id')}"
            if seen.get(key):
                continue
            text = f"【{item.get('source')} 资讯】{item.get('title')}\n{item.get('url')}"
            for target in self.targets:
                self.sender.send(target["type"], target["id"], text)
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
        """
        backoff = 5.0
        max_backoff = 300.0
        while True:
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
    TradeQQBot(cfg).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
