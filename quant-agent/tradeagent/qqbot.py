# -*- coding: utf-8 -*-
"""QQ 官方机器人 OpenAPI v2 客户端与交易指令解析。

这里只依赖 Python 标准库，个人中心「测试连接」和主动推送不要求安装
botpy；真正接收 WebSocket 消息由 qq_service.py 按需加载官方 SDK。
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

API_BASE = "https://api.bot.qq.com"
TOKEN_URL = API_BASE + "/app/getAppAccessToken"


def _json_request(url: str, payload: dict | None = None, *, headers: dict | None = None,
                  timeout: float = 10) -> dict:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdr = {"Content-Type": "application/json; charset=utf-8", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdr,
                                 method="GET" if payload is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        try:
            obj = json.loads(detail)
            detail = str(obj.get("message") or obj.get("err_desc") or detail)
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"QQ OpenAPI HTTP {exc.code}：{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"QQ OpenAPI 网络错误：{exc}") from exc
    try:
        out = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("QQ OpenAPI 返回的不是 JSON") from exc
    if isinstance(out, dict) and (out.get("code") or out.get("err_code")):
        code = out.get("code") or out.get("err_code")
        message = str(out.get("message") or out.get("msg") or "未知错误")
        hints = {
            100016: "AppID 或 AppSecret 不正确。请在 QQ 开放平台该机器人的「开发设置」中重新复制，"
                    "确认两者属于同一个机器人；AppSecret 不是 AppID，也不要用星号打码值。",
            100007: "AppID 无效，或机器人已被封禁/删除。请检查 AppID 和机器人状态。",
            10004: "该 AppID 对应的机器人不存在，请确认复制的是 QQ 机器人 AppID。",
            100001: "请求过于频繁，请等待几秒后重试。",
        }
        try:
            numeric_code = int(code)
        except (TypeError, ValueError):
            numeric_code = 0
        hint = hints.get(numeric_code, "")
        raise RuntimeError(f"QQ OpenAPI 错误 {code}：{message}" + (f"。{hint}" if hint else ""))
    return out if isinstance(out, dict) else {}


class QQClient:
    """Access Token 单飞刷新 + C2C/群主动消息发送。"""

    def __init__(self, app_id: str, app_secret: str, *, timeout: float = 10):
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.timeout = timeout
        self._token = ""
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def access_token(self, *, force: bool = False) -> str:
        if not self.app_id or not self.app_secret:
            raise ValueError("请先填写 App ID 和 App Secret")
        with self._lock:
            if self._token and not force and time.time() < self._expires_at - 90:
                return self._token
            out = _json_request(TOKEN_URL, {"appId": self.app_id, "clientSecret": self.app_secret},
                                timeout=self.timeout)
            token = str(out.get("access_token") or "")
            if not token:
                raise RuntimeError("QQ 未返回 access_token，请检查 App ID / App Secret")
            try:
                ttl = int(float(out.get("expires_in") or 7200))
            except (TypeError, ValueError):
                ttl = 7200
            self._token = token
            self._expires_at = time.time() + max(60, ttl)
            return token

    def _authorized(self, path: str, payload: dict | None = None, *, timeout: float = 10) -> dict:
        token = self.access_token()
        return _json_request(API_BASE + path, payload,
                             headers={"Authorization": f"QQBot {token}"}, timeout=timeout)

    def test_connection(self) -> dict:
        t0 = time.time()
        try:
            me = self._authorized("/users/@me", timeout=self.timeout)
            return {
                "ok": True,
                "latency_ms": int((time.time() - t0) * 1000),
                "bot_name": me.get("username") or me.get("name") or "",
                "bot_id": str(me.get("id") or me.get("union_openid") or ""),
                "message": "QQ 官方机器人连接正常",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "latency_ms": int((time.time() - t0) * 1000), "error": str(exc)}

    def send(self, target_type: str, openid: str, content: str) -> dict:
        kind = str(target_type or "user").lower()
        if kind not in ("user", "group"):
            raise ValueError("推送目标类型必须是 user 或 group")
        if not openid:
            raise ValueError("推送目标 OpenID 为空")
        if kind == "user":
            path = f"/v2/users/{urllib.parse.quote(openid, safe='')}/messages"
        else:
            path = f"/v2/groups/{urllib.parse.quote(openid, safe='')}/messages"
        text = str(content or "")[:1800]
        return self._authorized(path, {"msg_type": 0, "content": text}, timeout=self.timeout)

    # ------------------------------------------------------------------ 图片
    def send_image(self, target_type: str, openid: str, png_bytes: bytes) -> dict:
        """发送一张图片（富媒体）。png_bytes 为 PNG 字节流。

        链路：先调 /files 上传（file_type=1, file_data=base64, srv_send_msg=false）
        拿到 file_info，再发 msg_type=7 的富媒体消息。
        注意：单聊/群聊的 file_info 不通用，必须按目标端分别上传。
        """
        kind = str(target_type or "user").lower()
        if kind not in ("user", "group"):
            raise ValueError("推送目标类型必须是 user 或 group")
        if not openid:
            raise ValueError("推送目标 OpenID 为空")
        if not png_bytes:
            raise ValueError("图片内容为空")
        if len(png_bytes) > 5 * 1024 * 1024:
            raise ValueError("图片超过 5MB 上限，请缩小尺寸")

        esc = urllib.parse.quote(openid, safe="")
        if kind == "user":
            upload_path = f"/v2/users/{esc}/files"
            send_path = f"/v2/users/{esc}/messages"
        else:
            upload_path = f"/v2/groups/{esc}/files"
            send_path = f"/v2/groups/{esc}/messages"

        import base64
        b64 = base64.b64encode(png_bytes).decode("ascii")
        up = self._authorized(upload_path, {
            "file_type": 1,
            "file_name": f"trade_{int(time.time() * 1000)}.png",
            "file_data": b64,
            "srv_send_msg": False,
        }, timeout=self.timeout)
        file_info = str(up.get("file_info") or "")
        if not file_info:
            raise RuntimeError(f"QQ 图片上传未返回 file_info：{up}")
        # 上传后立即发送（file_info 有 ttl，不能复用，即时用掉）
        return self._authorized(send_path, {
            "msg_type": 7,
            "media": {"file_info": file_info},
        }, timeout=self.timeout)

    # ---------------------------------------------------------- 富媒体上传
    def upload_media(self, target_type: str, openid: str, png_bytes: bytes) -> str:
        """上传图片到单聊/群聊富媒体接口，返回 ``qqbot-media://`` 引用。

        对接 ``POST /v2/users/{openid}/files``（file_type=1, srv_send_msg=false）。
        仅上传，不发送；引用供 Markdown 卡片内嵌（``![alt](qqbot-media://<ref>)``）。
        失败抛 RuntimeError，由调用方降级纯文本。
        """
        kind = str(target_type or "user").lower()
        if kind not in ("user", "group"):
            raise ValueError("推送目标类型必须是 user 或 group")
        if not openid:
            raise ValueError("推送目标 OpenID 为空")
        if not png_bytes:
            raise ValueError("图片内容为空")
        if len(png_bytes) > 5 * 1024 * 1024:
            raise ValueError("图片超过 5MB 上限，请缩小尺寸")
        esc = urllib.parse.quote(openid, safe="")
        upload_path = (f"/v2/users/{esc}/files" if kind == "user"
                       else f"/v2/groups/{esc}/files")
        import base64  # noqa: PLC0415
        b64 = base64.b64encode(png_bytes).decode("ascii")
        up = self._authorized(upload_path, {
            "file_type": 1,
            "file_name": f"rich_{int(time.time() * 1000)}.png",
            "file_data": b64,
            "srv_send_msg": False,
        }, timeout=self.timeout)
        file_info = str(up.get("file_info") or "")
        if not file_info:
            raise RuntimeError(f"QQ 富媒体上传未返回 file_info：{up}")
        return file_info

    def send_md_card_with_media(self, target_type: str, openid: str, payload: dict,
                                *, media_ref: str = "", alt: str = "图表",
                                fallback_text: str = "") -> dict:
        """发送 Markdown 卡片，顶部嵌入 ``qqbot-media://`` 图片（图文合一）。

        在卡片 content 最前面插入 ``![alt](qqbot-media://<ref>)``。
        上传或发送失败时由调用方降级纯文本卡片（send_md_card 三级降级）。
        """
        from . import qq_cards  # noqa: PLC0415
        md = dict(payload.get("markdown") or {})
        content = str(md.get("content") or "")
        if media_ref:
            img = f"![{alt}](qqbot-media://{media_ref})"
            content = img + "\n\n" + content
        merged = {"msg_type": 2, "markdown": dict(md)}
        merged["markdown"]["content"] = content[:4000]
        return self.send_md_card(target_type, openid, merged,
                                 fallback_text=fallback_text)

    def sync_bot_menus(self) -> bool:
        """尝试注册 4 个底部持久化快捷菜单（权限受限时静默降级）。

        返回 True 表示已注册，False 表示静默降级（不抛错）。
        """
        menus = [
            {"name": "📊 账户战报", "data": "状态", "type": 1, "icon": ""},
            {"name": "💼 实时持仓", "data": "持仓", "type": 1, "icon": ""},
            {"name": "📈 净值曲线", "data": "净值图", "type": 1, "icon": ""},
            {"name": "🧬 进化进度", "data": "进化", "type": 1, "icon": ""},
        ]
        try:
            token = self.access_token()
            # POST /v2/commands（菜单注册）—— 若无权限 QQ 返回错误，静默降级
            _json_request(API_BASE + "/v2/commands",
                          {"commands": menus},
                          headers={"Authorization": f"QQBot {token}"},
                          timeout=self.timeout)
            log.info("QQ 底部菜单已注册（4 项）")
            return True
        except Exception as exc:  # noqa: BLE001 - 权限受限/接口不支持都静默降级
            log.info("QQ 底部菜单注册降级（不报错）：%s", str(exc)[:120])
            return False

    # -------------------------------------------------------------- 互动卡片
    def send_card(self, target_type: str, openid: str, ark: dict) -> dict:
        """发送官方互动卡片（msg_type=2, ark 含 keyboard 按钮）。

        ark 是 QQ 开放平台的 Markdown 卡片结构：
          {"template": <模板ID>, "content": {"text":..., "keyboard":[...]}}
        未配置模板 ID 时由调用方降级为纯文本（见 cards.build_card）。
        """
        kind = str(target_type or "user").lower()
        if kind not in ("user", "group"):
            raise ValueError("推送目标类型必须是 user 或 group")
        if not openid:
            raise ValueError("推送目标 OpenID 为空")
        esc = urllib.parse.quote(openid, safe="")
        path = (f"/v2/users/{esc}/messages" if kind == "user"
                else f"/v2/groups/{esc}/messages")
        return self._authorized(path, {"msg_type": 2, "ark": ark},
                                timeout=self.timeout)

    def send_md_card(self, target_type: str, openid: str, payload: dict,
                     *, fallback_text: str = "") -> dict:
        """发送 QQ 官方免模板 Markdown 卡片（msg_type=2）。

        三级平滑降级（保证消息必达）：
          1. 带 keyboard 的 Markdown 卡片（按钮权限受限时 QQ 会返回错误）
          2. 剥离 keyboard → 纯自定义 Markdown 卡片（msg_type=2）
          3. 剥除 Markdown 标签 → msg_type=0 纯文本兜底
        payload 形如 {"msg_type": 2, "markdown": {"content": ...[, "keyboard": ...]}}。
        """
        from . import qq_cards  # noqa: PLC0415
        kind = str(target_type or "user").lower()
        if kind not in ("user", "group"):
            raise ValueError("推送目标类型必须是 user 或 group")
        if not openid:
            raise ValueError("推送目标 OpenID 为空")
        esc = urllib.parse.quote(openid, safe="")
        path = (f"/v2/users/{esc}/messages" if kind == "user"
                else f"/v2/groups/{esc}/messages")
        md = dict(payload.get("markdown") or {})
        content = str(md.get("content") or "")

        # ── 第 1 级：Markdown + Keyboard 按钮 ──
        if md.get("keyboard"):
            try:
                return self._authorized(path, {"msg_type": 2,
                                               "markdown": {"content": content,
                                                            "keyboard": md["keyboard"]}},
                                        timeout=self.timeout)
            except Exception as exc:  # noqa: BLE001 - 按钮权限受限 → 剥离重发
                log.warning("Markdown 卡片带按钮发送失败，剥离 keyboard 重发：%s",
                            str(exc)[:160])

        # ── 第 2 级：纯自定义 Markdown 卡片（msg_type=2）──
        try:
            return self._authorized(path, {"msg_type": 2,
                                           "markdown": {"content": content}},
                                    timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - Markdown 校验失败 → 纯文本兜底
            log.warning("Markdown 卡片发送失败，降级 msg_type=0 纯文本：%s",
                        str(exc)[:160])

        # ── 第 3 级：剥除格式标签，msg_type=0 纯文本兜底 ──
        text = (fallback_text
                or qq_cards.strip_markdown_to_text(content))[:1800]
        return self._authorized(path, {"msg_type": 0, "content": text},
                                timeout=self.timeout)

    def callback(self, event_id: str) -> dict:
        """回调确认：INTERACTION_CREATE 处理后必须回执，否则 QQ 重推 3 次。"""
        if not event_id:
            raise ValueError("缺少 event_id")
        return self._authorized("/v2/events/callback",
                                {"event_id": event_id}, timeout=self.timeout)


def parse_targets(raw: str) -> list[dict[str, str]]:
    """解析 user:OPENID,group:OPENID；去重且保持顺序。"""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for part in str(raw or "").replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"推送目标格式错误：{item}（应为 user:OPENID 或 group:OPENID）")
        kind, oid = item.split(":", 1)
        kind, oid = kind.strip().lower(), oid.strip()
        if kind not in ("user", "group") or not oid:
            raise ValueError(f"推送目标格式错误：{item}")
        if (kind, oid) not in seen:
            seen.add((kind, oid))
            out.append({"type": kind, "id": oid})
    return out


def parse_openids(raw: str) -> list[str]:
    return [x.strip() for x in str(raw or "").replace("\n", ",").split(",") if x.strip()]


# 通知类别
NOTIFY_CATEGORIES = ("entry", "milestone", "exit", "protection", "evolve", "digest")


def notify_allowed(env: str, category: str, *, live_rule: str = "all",
                   sim_rule: str = "protection,digest") -> bool:
    """分级通知路由：实盘全量推送，模拟盘只推 protection 告警与每日 digest。

    规则串为逗号分隔的类别名或 "all"/"none"。
    """
    cat = str(category or "").lower()
    rule = str(live_rule if env == "live" else sim_rule).strip().lower()
    if rule in ("all", "*"):
        return True
    if rule in ("none", ""):
        return False
    return cat in {x.strip() for x in rule.split(",") if x.strip()}


@dataclass
class CommandProcessor:
    """把 QQ 文本映射到 Agent HTTP API；所有控制类指令先本地确认。

    v2 升级：
      - 纯中文免斜杠主指令（帮助/状态/持仓/净值图/成交/进化/策略对比/暂停/恢复/
        平仓/全部平仓/锁定/解锁/日志/晋升）；后台静默保留 /help、/status 英文别名。
      - 数字快捷接力：卡片底部提示「回复 1/2/3」，管理员 60 秒内回复数字自动路由。
      - 高危操作 4 位随机确认码：一键清仓/解锁/晋升实盘/单币平仓生成 30 秒有效 PIN。
    """

    agent_url: str
    # EvoTrader v2（8777）模式控制接口地址：GET /api/evolve/status、POST /api/evolve/mode。
    # 默认指向局域网可达地址；与本盘（8787/8787）的 /api/command 完全隔离，避免触碰实盘总开关。
    evolve_url: str = "http://192.168.1.101:8777"
    token: str = ""
    admin_openids: list[str] = field(default_factory=list)
    owner_openids: list[str] = field(default_factory=list)
    timeout: float = 12
    _pending: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 数字快捷接力：{openid: (expire, route_cmd)}
    _relay: dict[str, tuple[float, str]] = field(default_factory=dict)
    # 数字快捷分路（同一用户不同数字跳不同指令）：{openid: (expire, {"1": cmd, "2": cmd})}
    _relay_map: dict[str, tuple[float, dict[str, str]]] = field(default_factory=dict)
    # 4 位 PIN 确认：{pin: {cmd,payload,expire,summary,openid}}
    _pin: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 55 分钟被动窗口配额保护
    _quota: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 实盘待命槽位（晋升后写入 8787，受 11 项硬红线与总开关保护）
    live_standby: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 晋升通道开关：仅管理员显式确认才写入 live 待命
    promote_enabled: bool = True

    def __post_init__(self) -> None:
        self.agent_url = self.agent_url.rstrip("/")
        self.evolve_url = (self.evolve_url or "http://192.168.1.101:8777").rstrip("/")
        self.admin_openids = parse_openids(",".join(self.admin_openids))
        self.owner_openids = parse_openids(",".join(self.owner_openids))

    # ---------------------------------------------------------- 数字快捷接力
    def set_relay(self, openid: str, route_cmd: str, ttl: float = 60.0) -> None:
        """为某管理员登记一个数字快捷路由（60 秒内回复 1/2/3 触发）。"""
        if not openid or not route_cmd:
            return
        self._relay[openid] = (time.time() + float(ttl), route_cmd)

    def set_relay_map(self, openid: str, mapping: dict[str, str], ttl: float = 60.0) -> None:
        """登记按数字分路的快捷路由（如 1→纯学习、2→模拟盘，实盘不放数字防误触）。"""
        if not openid or not mapping:
            return
        self._relay_map[openid] = (time.time() + float(ttl), dict(mapping))

    def pop_relay_for(self, openid: str, digit: str) -> str | None:
        """按数字读取并消费分路路由；未命中则回退旧的单路由；过期返回 None。"""
        item = self._relay_map.pop(openid, None)
        if item:
            expire, mapping = item
            if time.time() <= expire and digit in mapping:
                return mapping[digit]
        return self.pop_relay(openid)

    def pop_relay(self, openid: str) -> str | None:
        """读取并消费该管理员的快捷路由；过期返回 None。"""
        item = self._relay.pop(openid, None)
        if not item:
            return None
        expire, route_cmd = item
        if time.time() > expire:
            return None
        return route_cmd

    def relay_hint(self, openid: str) -> str:
        """生成卡片底部「回复 1/2/3」提示；无登记返回空串。"""
        route_cmd = self.pop_relay(openid)
        if not route_cmd:
            return ""
        # 由调用方在卡片 footer 渲染；此处只返回提示文本
        return "回复：1 查持仓 ｜ 2 净值图 ｜ 3 进化进度"

    # ---------------------------------------------------------- 4 位 PIN 确认
    def _pin_begin(self, cmd: str, payload: dict, summary: str, *,
                   openid: str = "", ttl: float = 30.0) -> str:
        """生成 30 秒有效的 4 位随机数字确认码（高危操作防误触）。"""
        pin = f"{random.randint(0, 9999):04d}"
        now = time.time()
        for k in [k for k, v in self._pin.items() if v["expire"] < now]:
            self._pin.pop(k, None)
        self._pin[pin] = {"cmd": cmd, "payload": payload,
                          "expire": now + float(ttl),
                          "summary": summary, "openid": openid}
        return (f"{summary}\n"
                f"⚠️ 高危操作，请精准回复确认码 **{pin}**（{ttl:.0f} 秒内有效）")

    def _pin_consume(self, pin: str, openid: str = "") -> str | None:
        """校验并消费 PIN；返回待执行指令的执行结果或错误文本。

        发送 confirmed=True 让 server 直接执行（本地 PIN 已二次确认，
        无需再走 server 的确认码，避免双重确认死循环）。
        """
        item = self._pin.pop(pin, None)
        if not item:
            return None
        if item.get("openid") and openid and item["openid"] != openid:
            return "确认码与发起人不一致，已拒绝。"
        if time.time() > item["expire"]:
            return "确认码已过期，请重新发起指令。"
        cmd = item["cmd"]
        payload = item["payload"]
        # 实盘模式切换：PIN 通过后直接写 8777 的 evolve mode（不经过 8787 的 /api/command）
        if cmd == "evo_live_mode":
            ok, info = self.evo_switch_mode("live")
            badge = self.MODE_BADGE.get("live", "🔒 实盘交易")
            if ok:
                return (f"✅ 已切换到 {badge}\n"
                        f"8777 当前档位：{info}\n"
                        "提示：实盘下单仍受 8787 总开关（dry_run / strategy_enabled / 硬风控）双重保护。")
            return f"❌ 实盘模式切换失败：{info}"
        try:
            first = self.post("/api/command", {"cmd": cmd, "payload": payload,
                                               "confirmed": True})
            server_code = first.get("code")
            if server_code:
                done = self.post("/api/command", {"cmd": cmd, "code": server_code,
                                                  "payload": payload})
                return self._format_result(done)
            return self._format_result(first)
        except Exception as exc:  # noqa: BLE001
            return f"执行失败：{exc}"

    # ---------------------------------------------------------- 实盘隔离晋升
    def _promote_preview(self, name: str) -> dict | None:
        """读取 sim 库策略 + 模拟实测 + 50U 棘轮 + 10x 红线预览（供确认卡）。"""
        try:
            strategies = self.get("/api/evo/strategies?env=sim").get("strategies") or []
        except Exception:  # noqa: BLE001
            strategies = []
        for it in strategies:
            if str(it.get("name") or "") == name or str(it.get("id") or "") == name:
                return it
        return None

    def _cmd_promote(self, name: str, openid: str) -> str:
        """晋升 <策略编号>：仅管理员，生成高危确认码后写 live 待命槽位。

        二次确认卡展示：样本外 + 模拟实测 + 实盘 50U 棘轮上限与 10x 红线。
        仅在管理员输入 4 位随机确认码后才写入 8787 实盘待命槽位。
        """
        if not self._is_admin(openid):
            return "只有白名单管理员可以晋升策略至实盘。"
        if not self.promote_enabled:
            return "实盘晋升通道已锁定（需人工在 Web 控制台解锁）。"
        item = self._promote_preview(name)
        if item is None:
            return f"策略「{name}」不在模拟盘库，无法晋升。"
        # 样本外 + 模拟实测摘要
        metrics = item.get("metrics") or {}
        oos = item.get("oos") or metrics.get("oos") or {}
        sim = metrics.get("sim") or {}
        summary = (
            f"策略 {item.get('name')}\n"
            f"样本外：胜率 {float(oos.get('win_rate_pct', metrics.get('win_rate', 0)) or 0):.1f}% · "
            f"回撤 {float(oos.get('max_dd_pct', 0) or 0):.1f}%\n"
            f"模拟实测：净盈亏 {float(sim.get('net', 0) or 0):+.2f}U · "
            f"盈亏比 {float(sim.get('payoff', metrics.get('payoff_ratio', 0)) or 0):.2f}\n"
            f"实盘红线：50U 棘轮上限 · 10x 杠杆上限 · 单笔风险 ≤2%"
        )
        return self._pin_begin("promote_to_live", {"name": item.get("name")},
                               summary, openid=openid, ttl=30.0)

    def _is_admin(self, openid: str) -> bool:
        """白名单鉴权：admin_openids ∪ owner_openids 才可执行控制指令。"""
        return openid in self.admin_openids or openid in self.owner_openids

    def bind_owner(self, openid: str) -> str:
        """未配置白名单时，自动记录首个私聊用户 OpenID（便于绑定）。"""
        if not openid:
            return ""
        if not self.admin_openids and not self.owner_openids:
            self.owner_openids = [openid]
            return (f"已绑定你为本机控制主人：\n{openid}\n"
                    "（请把该 OpenID 填入配置 owner_openids 以便重启后保持）")
        return ""

    def _headers(self) -> dict:
        return {"X-Agent-Token": self.token} if self.token else {}

    def get(self, path: str) -> dict:
        req = urllib.request.Request(self.agent_url + path, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.agent_url + path,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **self._headers()}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # ------------------------------------------------ 8777 三档模式（EvoTrader v2）------------------------------------------------
    # 档位语义映射：QQ 侧 simple_mode(learn/sim/live) → evolve 引擎 mode(learning/paper/live)。
    #  - learn → learning：后台仅回测进化，不向任何盘下单
    #  - sim   → paper   ：仅向 8788 模拟盘推策略（confirm=PAPER），不动真钱
    #  - live  → live    ：需 confirm=LIVE（配置级 live_enabled 总闸已移除）；另受 8787 总开关双重保护
    MODE_TO_EVOLVE = {"learn": "learning", "sim": "paper", "live": "live"}
    EVOLVE_TO_MODE = {"learning": "learn", "paper": "sim", "live": "live"}
    MODE_BADGE = {
        "learn": "🧠 纯学习",
        "sim": "🧪 模拟盘测试",
        "live": "🔒 实盘交易",
    }

    def _evo_get(self, path: str) -> dict:
        req = urllib.request.Request(self.evolve_url + path, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _evo_post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.evolve_url + path,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **self._headers()}, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def evo_current_mode(self) -> tuple[str, str, bool]:
        """读取 8777 当前档位。返回 (simple_mode, 原始 mode, 查询是否成功)。"""
        try:
            data = self._evo_get("/api/evolve/status")
            raw = str(data.get("mode") or "learning").strip().lower()
            return self.EVOLVE_TO_MODE.get(raw, "learn"), raw, True
        except Exception:  # noqa: BLE001
            return "learn", "", False

    def evo_switch_mode(self, simple_mode: str) -> tuple[bool, str]:
        """把 8777 切到目标档位。返回 (是否成功, 说明文本)。

        仅向 8777 的 /api/evolve/mode 写入，绝不触碰 8787/8788 的 state/dry_run/strategy_enabled。
        """
        target = str(simple_mode or "").strip().lower()
        evolve_mode = self.MODE_TO_EVOLVE.get(target)
        if not evolve_mode:
            return False, "未知档位，仅支持 learn/sim/live。"
        body: dict[str, Any] = {"mode": evolve_mode}
        if evolve_mode == "paper":
            body["confirm"] = "PAPER"
        elif evolve_mode == "live":
            body["confirm"] = "LIVE"
        try:
            data = self._evo_post("/api/evolve/mode", body)
            if data.get("ok"):
                return True, data.get("mode", evolve_mode)
            return False, str(data.get("error") or data.get("message") or "切换失败")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            return False, f"8777 返回 HTTP {exc.code} {detail}".strip()
        except Exception as exc:  # noqa: BLE001
            return False, f"连接 8777 失败：{exc}"

    def _confirm(self, cmd: str, payload: dict, summary: str) -> str:
        code = f"{random.randint(0, 9999):04d}"
        now = time.time()
        for key in [k for k, v in self._pending.items() if v["expire"] < now]:
            self._pending.pop(key, None)
        self._pending[code] = {"cmd": cmd, "payload": payload, "expire": now + 60, "summary": summary}
        return f"{summary}\n回复「确认 {code}」执行（60 秒内有效）。"

    def _confirmed(self, text: str) -> str | None:
        m = re.fullmatch(r"(?:确认|confirm)\s+(\d{4})", text.strip(), re.I)
        if not m:
            return None
        code = m.group(1)
        item = self._pending.pop(code, None)
        if not item or item["expire"] < time.time():
            return "确认码无效或已过期，请重新发起指令。"
        try:
            first = self.post("/api/command", {"cmd": item["cmd"], "payload": item["payload"]})
            server_code = first.get("code")
            if server_code:
                done = self.post("/api/command", {"cmd": item["cmd"], "code": server_code,
                                                   "payload": item["payload"]})
                return self._format_result(done)
            return self._format_result(first)
        except Exception as exc:  # noqa: BLE001
            return f"执行失败：{exc}"

    # ---------------------------------------------------- 按钮回调二次确认
    def begin_confirm(self, action: str, payload: dict) -> str:
        """卡片点击高危动作 → 登记一个 15 秒待确认项（供确认按钮回调）。"""
        now = time.time()
        for key in [k for k, v in self._pending.items() if v["expire"] < now]:
            self._pending.pop(key, None)
        self._pending[action] = {**payload, "action": action,
                                 "expire": now + float(payload.get("ttl", 15.0))}
        label = payload.get("label") or action
        return f"⚠️ 即将执行「{label}」，请在 15 秒内点【确认执行】。"

    def execute_pending(self, action: str, openid: str) -> str:
        """确认按钮回调 → 执行待确认动作。"""
        item = self._pending.pop(action, None)
        if not item or item.get("expire", 0) < time.time():
            return "确认已过期，请重新点击对应按钮。"
        if item.get("openid") and item["openid"] != openid:
            return "确认人与发起人不一致，已拒绝。"
        cmd = {"panic": "close_all", "unlock": "reset_breaker"}.get(action, action)
        try:
            first = self.post("/api/command", {"cmd": cmd, "payload": {}})
            server_code = first.get("code")
            if server_code:
                done = self.post("/api/command", {"cmd": cmd, "code": server_code,
                                                   "payload": {}})
                return self._format_result(done)
            return self._format_result(first)
        except Exception as exc:  # noqa: BLE001
            return f"执行失败：{exc}"

    @staticmethod
    def _format_result(data: dict) -> str:
        if data.get("need_confirm"):
            return str(data.get("message") or "需要确认")
        result = data.get("result")
        if isinstance(result, dict):
            slot = result
            return (f"已执行：{slot.get('id') or ''} {slot.get('title') or slot.get('name') or ''}"
                    f" · {slot.get('timeframe') or ''} · 风险 {slot.get('risk_pct') or ''}")
        return str(result or ("已执行" if data.get("ok") else data.get("error") or "未知结果"))

    def _slots(self) -> list[dict]:
        return list(self.get("/api/slots").get("slots") or [])

    # ------------------------------------------------------------ 新指令实现
    def _env_tag(self, data: dict) -> str:
        return "🟢【实盘】" if data.get("data_source") == "live" else "🔵【模拟】"

    def _cmd_status(self) -> str:
        s = self.get("/api/state")
        tag = self._env_tag(s)
        lad = self.get("/api/ladder")
        lg = (lad.get("ladder") or {})
        slots = s.get("slots") or []
        running = sum(1 for x in slots if x.get("enabled"))
        lines = [f"{tag} 权益 {s.get('equity')} USDT · 日初 {s.get('day_start_equity')}",
                 f"槽位 {running}/{len(slots)} 运行 · "
                 f"{'DRY-RUN' if s.get('dry_run') else '实盘'} · "
                 f"{'熔断' if (s.get('breaker') or {}).get('tripped') else '链路正常'}"]
        if lg.get("enabled"):
            lines.append(f"棘轮：第 {lg.get('rounds')} 轮 · 上限 {lg.get('cap_usdt')} USDT")
        else:
            lines.append(f"棘轮：未启用 · 硬风控 {s.get('limits', {}).get('risk_per_trade')}")
        # 最新多空信号
        try:
            strat = self.get("/api/strategies")
            sigs = [(i.get("title") or i.get("name"), (i.get("signal") or {}).get("badge"))
                    for i in (strat.get("items") or []) if (i.get("signal") or {}).get("badge")]
            if sigs:
                lines.append("最新信号：" + " · ".join(f"{t}={b}" for t, b in sigs[:5]))
        except Exception:  # noqa: BLE001
            pass
        return "\n".join(lines)

    def _cmd_pos(self) -> str:
        s = self.get("/api/state")
        tag = self._env_tag(s)
        pos = s.get("positions") or []
        if not pos:
            return f"{tag} 当前无持仓"
        lines = [f"{tag} 当前持仓 {len(pos)} 个"]
        for p in pos:
            side = str(p.get("position_side") or "").upper()
            entry = float(p.get("entry") or 0)
            mark = float(p.get("mark") or entry)
            qty = abs(float(p.get("qty") or 0))
            upnl = float(p.get("unrealized") or 0)
            stop = p.get("stop")
            r = ""
            if stop and entry:
                risk = abs(entry - float(stop))
                if risk > 0:
                    rr = (mark - entry) / risk * (1 if side == "LONG" else -1)
                    r = f" ({rr:+.2f}R)"
            lines.append(f"{side} {p.get('symbol')} 均价 {entry:.4f} 浮盈 "
                         f"{upnl:+.2f}U{r} 止损 {stop or '-'}")
        return "\n".join(lines)

    def _cmd_pnl(self) -> str:
        data = self.get("/api/trades?limit=500")
        st = data.get("stats") or {}
        trades = data.get("trades") or []
        wins = sum(1 for t in trades if float(t.get("pnl_net") or t.get("net") or 0) > 0)
        n = len(trades)
        wr = (wins / n * 100) if n else 0
        gw = sum(float(t.get("pnl_net") or 0) for t in trades
                 if float(t.get("pnl_net") or 0) > 0)
        gl = -sum(float(t.get("pnl_net") or 0) for t in trades
                  if float(t.get("pnl_net") or 0) < 0)
        payoff = (gw / wins) / ((gl / (n - wins)) if (n - wins) else 1) if wins and n > wins else 0
        return (f"战绩：{n} 笔 · 胜率 {wr:.0f}% · 盈亏比 {payoff:.2f}\n"
                f"累计净盈亏 {st.get('net', 0)} USDT · 已划转保本 "
                f"{st.get('principal_moved', 0)} USDT")

    def _cmd_trades(self, n: int) -> str:
        data = self.get(f"/api/trades?limit={n}")
        trades = (data.get("trades") or [])[-n:]
        if not trades:
            return "暂无平仓记录"
        lines = [f"最近 {len(trades)} 笔成交："]
        for t in trades:
            kind = t.get("exit_kind") or t.get("reason") or "-"
            rm = t.get("r_multiple")
            rm_txt = f" {float(rm):+.2f}R" if isinstance(rm, (int, float)) else ""
            lines.append(f"{t.get('symbol')} {t.get('side')} "
                         f"{float(t.get('pnl_net') or 0):+.2f}U{rm_txt} · {kind}")
        return "\n".join(lines)

    def _cmd_chart(self) -> str:
        """净值图：返回占位文本，实际 PNG 由上层 chart_png() 取回并发送。
        富媒体模式返回 __CHART_RICH__，由 qq_service 走图文合一卡片。
        """
        return "__CHART_RICH__"

    def chart_png(self, *, days: int = 7) -> bytes | None:
        """取最近 N 天权益曲线 PNG（拿不到返回 None，上层降级为文本）。"""
        try:
            return self.get_bytes(f"/api/chart/equity?days={days}")
        except Exception:  # noqa: BLE001
            return None

    def _cmd_logs(self, n: int) -> str:
        data = self.get(f"/api/logs?limit={n}")
        rows = data.get("lines") or []
        return "\n".join(rows[-n:]) if rows else "暂无 WARNING/ERROR 日志"

    def _cmd_evo(self) -> str:
        data = self.get("/api/evo/strategies?env=sim")
        items = data.get("strategies") or []
        if not items:
            return "策略库暂无进化策略。"
        # 有策略 → 返回看板标记，由 qq_service 生成暗色看板长图 + 图文合一
        return "__EVO_DASH__"

    def _cmd_close(self, token: str) -> str:
        slots = self._slots()
        sid = self._slot(token, slots)
        return self._format_result(self.post("/api/command",
                                             {"cmd": "close_slot", "payload": {"slot": sid}}))

    def _cmd_close_pin(self, symbol: str, openid: str) -> str:
        """单币种手动平仓：高危 PIN（30 秒有效），防误触。"""
        if not self._is_admin(openid):
            return "只有白名单管理员可以平仓。"
        return self._pin_begin("close_slot", {"symbol": symbol},
                               f"⚠️ 将市价平仓 {symbol}", openid=openid, ttl=30.0)

    def _cmd_compare(self) -> str:
        """策略对比：前 5 名高盈亏比进化策略的暗色看板预览。"""
        try:
            data = self.get("/api/evo/strategies?env=sim")
        except Exception:  # noqa: BLE001
            data = {}
        items = data.get("strategies") or []
        if not items:
            return "策略库暂无进化策略，无法对比。"
        # 有策略 → 返回看板标记，由 qq_service 生成暗色看板长图 + 图文合一
        return "__EVO_DASH__"

    def _cmd_lock(self, token: str, mins: float) -> str:
        slots = self._slots()
        sid = self._slot(token, slots)
        return self._format_result(self.post("/api/command",
                                             {"cmd": "lock_symbol",
                                              "payload": {"slot": sid, "minutes": mins}}))

    def get_bytes(self, path: str) -> bytes:
        req = urllib.request.Request(self.agent_url + path, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read()

    def _slot(self, token: str, slots: list[dict]) -> str:
        if token and token not in ("全部", "all"):
            if token not in {x.get("id") for x in slots}:
                raise ValueError(f"未知槽位 {token}；可用：{'、'.join(x.get('id','') for x in slots)}")
            return token
        if len(slots) == 1:
            return slots[0]["id"]
        if not slots:
            raise ValueError("当前没有槽位")
        raise ValueError("多槽位模式必须指定槽位")

    def _cmd_mode(self, openid: str = "") -> str:
        """模式查询：返回 8777 当前档位 + 数字快捷提示（实盘不放进快捷数字防误触）。"""
        mode, raw, ok = self.evo_current_mode()
        badge = self.MODE_BADGE.get(mode, "🧠 纯学习")
        # 数字快捷分路：1→纯学习、2→模拟盘；刻意不把实盘放进数字防误触
        if openid:
            self.set_relay_map(openid, {"1": "纯学习", "2": "模拟盘"},
                               ttl=float(getattr(self, "numeric_relay_sec", 60.0) or 60.0))
        if not ok:
            return (f"{badge} · 模式查询失败\n"
                    "无法连接进化引擎 8777，请稍后重试。\n"
                    "回复：1 切纯学习 ｜ 2 切模拟盘")
        return (f"{badge} · 当前 EvoTrader 档位\n"
                f"当前档位：{badge}（{mode}）\n"
                f"引擎原始模式：{raw or '-'}\n"
                "回复：1 切纯学习 ｜ 2 切模拟盘")

    def _cmd_mode_switch(self, target: str, openid: str = "") -> str:
        """纯学习 / 模拟盘直切（低危，管理员可执行）。"""
        if target not in ("learn", "sim"):
            return "不支持的档位直切。"
        ok, info = self.evo_switch_mode(target)
        badge = self.MODE_BADGE.get(target, "")
        if ok:
            extra = ("该档仅向 8788 模拟盘推策略，不动真钱。" if target == "sim"
                     else "该档后台仅回测进化，不向任何盘下单。")
            return (f"✅ 已切换到 {badge}\n8777 当前档位：{info}\n{extra}")
        return f"❌ 切换到 {badge} 失败：{info}"

    def _cmd_live_guard(self, openid: str) -> str:
        """实盘模式高危拦截：默认拒绝，生成 30 秒有效的 4 位随机确认码。"""
        pin = self._pin_begin("evo_live_mode", {"mode": "live"},
                              "🚨 实盘交易模式：默认拒绝直接切换。",
                              openid=openid, ttl=float(getattr(self, "pin_ttl_sec", 30.0) or 30.0))
        return (pin + "\n"
                "仅管理员精准回复该 4 位数字才会切换到实盘档；\n"
                "即便切换成功，实盘下单仍受 8787 总开关"
                "（dry_run=true / strategy_enabled=false / 硬风控）双重保护。")

    @staticmethod
    def help() -> str:
        return (
            "🤖 QQ 机器人指令（纯中文免斜杠，/命令 亦兼容）：\n"
            "【模式】EvoTrader 三档（8777）\n"
            "模式 / 当前模式 — 查询当前档位（回复1切纯学习｜2切模拟盘）\n"
            "纯学习 / 切纯学习 / 仅学习 — 仅回测进化，不下单\n"
            "模拟盘 / 模拟测试 — 仅向 8788 模拟盘推策略，不动真钱\n"
            "实盘模式 — 高危！需管理员 4 位确认码，仍受 8787 总开关保护\n"
            "【查看】\n"
            "状态 / 战报 — 权益·棘轮轮次·槽位·最新信号\n"
            "持仓 / 单子 — 币种/方向/均价/浮盈/R倍数/止损位\n"
            "净值图 / 曲线 — 7日权益曲线图片\n"
            "成交 [N] — 最近 N 笔（默认5）退出原因与R\n"
            "战绩 — 胜率·盈亏比·划转保本\n"
            "日志 [N] — 最近N行告警（默认15）\n"
            "进化 / 进化进度 — 策略库进化策略\n"
            "策略对比 — 前5名高盈亏比基因\n"
            "【操作】需白名单 + 4位确认码\n"
            "平仓 <币种> — 市价平仓（平大饼/平以太/平索尔 别名）\n"
            "全部平仓 / 一键清仓 — 平掉当前环境全部持仓（高危PIN）\n"
            "锁定 <币种> <分钟> — 临时禁止该币开仓\n"
            "暂停 / 恢复 — 暂停或恢复开仓\n"
            "解锁 — 解除熔断（高危PIN）\n"
            "晋升 <策略编号> — 模拟盘策略人工晋升实盘（高危PIN）\n"
            "【其他】\n"
            "我的ID / 群ID（获取 OpenID）\n"
            "卡片底部可回复 1/2/3 快速路由（60秒内有效）\n"
            "高危操作需精准回复4位确认码（30秒内有效）。"
        )

    def handle(self, text: str, openid: str) -> str:
        text = str(text or "").strip()
        if not text:
            return self.help()
        admin = self._is_admin(openid)
        # ── 数字快捷接力：卡片底部「回复 1/2/3」，60 秒内自动路由 ──
        # 模式卡片按数字分路（1→纯学习/2→模拟盘）；其余卡片仍走单路由
        if text in ("1", "2", "3") and admin:
            route = self.pop_relay_for(openid, text)
            if route:
                return self.handle(route, openid)
        # ── 4 位 PIN 精准回复（高危操作二次确认）──
        if re.fullmatch(r"\d{4}", text):
            out = self._pin_consume(text, openid)
            if out is not None:
                return out
        confirmed = self._confirmed(text)
        if confirmed is not None:
            return confirmed
        try:
            # ── 全中文免斜杠主指令（后台保留英文斜杠别名兼容）──
            low = text.lower()
            if low in ("帮助", "菜单", "help", "/help", "？", "?"):
                return self.help()
            # ── EvoTrader 三档模式（8777）──
            # 模式查询（实盘不放进数字快捷，防误触）
            if low in ("模式", "当前模式", "当前档位", "档位", "/mode"):
                return self._cmd_mode(openid)
            # 纯学习（低危直切）
            if low in ("纯学习", "切纯学习", "仅学习", "学习模式", "learn"):
                return self._cmd_mode_switch("learn", openid)
            # 模拟盘测试（低危直切）
            if low in ("模拟盘", "模拟测试", "切模拟盘", "模拟盘测试", "切模拟测试", "sim"):
                return self._cmd_mode_switch("sim", openid)
            # 实盘模式（高危拦截：默认拒绝 + 4 位 PIN，仅管理员可发起）
            if low in ("实盘模式", "切实盘", "实盘交易", "切实盘", "live"):
                if not admin:
                    return "⛔ 实盘模式切换仅限管理员操作。"
                return self._cmd_live_guard(openid)
            # 状态 / 战报
            if low in ("/status", "状态", "战报", "账户战报", "账户", "状态战报"):
                return self._cmd_status()
            # 持仓 / 单子
            if low in ("/pos", "持仓", "单子", "我的持仓", "实时持仓"):
                return self._cmd_pos()
            # 净值图 / 曲线
            if low in ("/chart", "净值图", "曲线", "净值曲线", "7日净值"):
                return self._cmd_chart()
            # 成交
            if low.startswith(("/trades", "成交", "明细")):
                parts = text.split()
                n = 5
                if len(parts) > 1:
                    try:
                        n = max(1, min(50, int(parts[1])))
                    except ValueError:
                        pass
                return self._cmd_trades(n)
            # 战绩
            if low in ("/pnl", "战绩", "绩效"):
                return self._cmd_pnl()
            # 进化 / 进化进度
            if low in ("/evo", "进化", "进化进度", "🧬 进化进度"):
                return self._cmd_evo()
            # 策略对比
            if low in ("策略对比", "策略", "对比", "📊 策略对比"):
                return self._cmd_compare()
            # 暂停
            if low in ("/pause", "暂停", "暂停开仓", "⏸ 暂停"):
                if not admin:
                    return "只有白名单管理员可以暂停开仓。"
                return self._format_result(self.post("/api/command",
                                                     {"cmd": "disable_strategy", "payload": {}}))
            # 恢复
            if low in ("/resume", "恢复", "恢复开仓", "▶ 恢复"):
                if not admin:
                    return "只有白名单管理员可以恢复开仓。"
                return self._format_result(self.post("/api/command",
                                                     {"cmd": "enable_strategy", "payload": {}}))
            # 平仓 <币种>（支持中文别名 平大饼/平以太/平索尔）
            if low.startswith(("/close", "平仓")) or text.startswith(("平大饼", "平以太", "平索尔")):
                if not admin:
                    return "只有白名单管理员可以平仓。"
                alias = {"平大饼": "BTC/USDT:USDT", "平以太": "ETH/USDT:USDT",
                         "平索尔": "SOL/USDT:USDT"}
                sym = ""
                for k, v in alias.items():
                    if text.startswith(k):
                        sym = v
                        break
                parts = text.split()
                if not sym and len(parts) < 2:
                    return "用法：平仓 BTC（平掉该币种持仓）或「平大饼/平以太/平索尔」"
                sym = sym or parts[1]
                return self._cmd_close_pin(sym, openid)
            # 全部平仓 / 一键清仓（高危 PIN）
            if low.startswith(("/panic", "全部平仓", "一键清仓", "一键全部平仓")):
                if not admin:
                    return "只有白名单管理员可以一键清仓。"
                return self._pin_begin("close_all", {}, "🚨 一键清仓：将平掉当前环境全部持仓",
                                        openid=openid, ttl=30.0)
            # 锁定
            if low.startswith(("/lock", "锁定")):
                if not admin:
                    return "只有白名单管理员可以锁定币种。"
                parts = text.split()
                if len(parts) < 3:
                    return "用法：锁定 BTC 30（锁定该币种开仓 N 分钟）"
                try:
                    mins = float(parts[2])
                except ValueError:
                    return "分钟数必须是数字，例如：锁定 BTC 30"
                return self._cmd_lock(parts[1], mins)
            # 解锁（高危 PIN）
            if low.startswith(("/unlock", "解锁")):
                if not admin:
                    return "只有白名单管理员可以解锁。"
                return self._pin_begin("reset_breaker", {}, "🚨 解除熔断：恢复开仓链路",
                                        openid=openid, ttl=30.0)
            # 日志
            if low.startswith(("/logs", "日志")):
                parts = text.split()
                n = 15
                if len(parts) > 1:
                    try:
                        n = max(1, min(100, int(parts[1])))
                    except ValueError:
                        pass
                return self._cmd_logs(n)
            # 晋升 <策略编号>（高危 PIN）
            if text.startswith(("晋升 ", "晋升")) or low.startswith("/promote"):
                if not admin:
                    return "只有白名单管理员可以晋升策略至实盘。"
                parts = text.split()
                name = parts[1] if len(parts) > 1 else ""
                if not name:
                    return "用法：晋升 <策略编号>（或点卡片「晋升至实盘」按钮）"
                return self._cmd_promote(name, openid)
            if text in ("我的ID", "我的id", "/myid", "myid"):
                return (f"你的用户 OpenID：\n{openid}\n\n"
                        "单聊推送目标填写：user:" + openid)
            if text in ("状态", "持仓", "余额", "收益", "strategy"):
                s = self.get("/api/state")
                slots = s.get("slots") or []
                running = sum(1 for x in slots if x.get("enabled"))
                lines = [f"权益 {s.get('equity')} USDT · 日初 {s.get('day_start_equity')}",
                         f"槽位 {running}/{len(slots)} 运行 · "
                         f"{'DRY-RUN' if s.get('dry_run') else '实盘'} · "
                         f"{'熔断' if (s.get('breaker') or {}).get('tripped') else '链路正常'}"]
                for x in slots:
                    lines.append(f"{'●' if x.get('enabled') else '○'} {x.get('id')} "
                                 f"{x.get('symbol')} {x.get('title')} {x.get('timeframe')}")
                return "\n".join(lines)
            if text == "策略":
                slots = self._slots()
                return "\n".join(f"{x.get('id')} · {x.get('title')} · {x.get('symbol')} "
                                 f"{x.get('timeframe')} · 风险 {x.get('risk_pct')}" for x in slots)
            if text in ("新闻", "资讯", "news"):
                data = self.get("/api/news?source=all&limit=8")
                return "\n".join(f"[{x.get('source')}] {x.get('title')}\n{x.get('url')}"
                                 for x in data.get("items", [])) or "暂无新闻"
            if text.startswith("预算"):
                if not admin:
                    return "只有管理员可以修改预算。"
                parts = text.split()
                if len(parts) == 1:
                    b = self.get("/api/risk/budget")
                    return f"当前风险预算 {b.get('amount')} USDT（{b.get('pct')}）"
                amount = float(parts[1])
                return self._confirm("set_risk_budget", {"amount": amount},
                                     f"将组合风险预算设为 {amount:.2f} USDT")
            if text.startswith(("取回本金", "取回 ", "提现 ")):
                if not admin:
                    return "只有管理员可以取回本金。"
                parts = text.split()
                if len(parts) == 1:
                    pl = self.get("/api/profit-lock")
                    equity = pl.get("equity", 0)
                    return (f"利润锁定：{'已开启' if pl.get('enabled') else '未开启'}\n"
                            f"本金 {pl.get('principal', 0)} USDT，目标利润 {pl.get('target', 0)} USDT\n"
                            f"本金已划回：{'是' if pl.get('principal_moved') else '否'}\n"
                            f"累计划回：{pl.get('withdrawn', 0)} USDT\n"
                            f"合约权益：{equity} USDT\n"
                            f"\n用法：取回本金 <金额>（例如：取回本金 100）")
                amount = float(parts[1])
                return self._confirm(
                    "withdraw_principal", {"amount": amount},
                    f"将手动取回 {amount:.2f} USDT 本金到现货/理财",
                )
            if text.startswith(("盈利倍数", "倍率", "通知倍数")):
                if not admin:
                    return "只有管理员可以修改盈利通知倍率。"
                parts = text.split()
                if len(parts) == 1:
                    r = self.get("/api/risk/profit-notify")
                    return (f"当前盈利通知倍率：{r.get('multiple', 27)}x\n"
                            f"默认：{r.get('default', 27)}x\n"
                            f"（浮盈超过手续费 {r.get('multiple', 27)} 倍时 QQ 通知是否卖出）\n"
                            f"\n用法：盈利倍数 <数字>（例如：盈利倍数 30）")
                try:
                    multiple = float(parts[1])
                except ValueError:
                    return "倍率必须是数字，例如：盈利倍数 30"
                return self._confirm(
                    "set_profit_notify", {"multiple": multiple},
                    f"将盈利通知倍率设为 {multiple:g}x",
                )
            if text.startswith(("战绩", "策略战绩", "绩效")):
                data = self.get("/api/trades?limit=500")
                st = data.get("stats") or {}
                by = st.get("by_slot") or {}
                if not by:
                    return "暂无已平仓交易记录。"
                lines = [f"策略战绩（共 {st.get('trades', 0)} 笔平仓）"]
                for slot, v in sorted(by.items(), key=lambda kv: kv[1].get("net", 0)):
                    wr = v.get("win_rate", 0)
                    lines.append(
                        f"{slot}: {v.get('trades')}笔 · 胜率 {wr*100:.0f}% "
                        f"· 净 {v.get('net',0):+.2f} USDT · R {v.get('r_sum',0):+.2f}R"
                    )
                # 按方向统计（多/空），对标 Freqtrade /profit_long /profit_short
                ln = {"trades": 0, "wins": 0, "net": 0.0}
                sh = {"trades": 0, "wins": 0, "net": 0.0}
                for t in data.get("trades") or []:
                    side = str(t.get("side") or "").lower()
                    g = ln if side == "long" else sh if side == "short" else None
                    if g is None:
                        continue
                    g["trades"] += 1
                    g["wins"] += 1 if float(t.get("pnl_net") or t.get("pnl") or 0) > 0 else 0
                    g["net"] += float(t.get("pnl_net") or t.get("pnl") or 0)
                lines.append("")
                lines.append(
                    f"多单 {ln['trades']}笔 · 胜率 {(ln['wins']/ln['trades']*100 if ln['trades'] else 0):.0f}% "
                    f"· 净 {ln['net']:+.2f} USDT"
                )
                lines.append(
                    f"空单 {sh['trades']}笔 · 胜率 {(sh['wins']/sh['trades']*100 if sh['trades'] else 0):.0f}% "
                    f"· 净 {sh['net']:+.2f} USDT"
                )
                return "\n".join(lines)
            if text.startswith(("每日", "日盈亏", "日收益")):
                data = self.get("/api/trades?limit=500")
                trades = data.get("trades") or []
                st = data.get("stats") or {}
                n = 7
                parts = text.split()
                if len(parts) > 1:
                    try:
                        n = int(parts[1])
                    except ValueError:
                        n = 7
                n = max(1, min(n, 30))
                # 按北京时间日期分组
                from datetime import datetime, timezone, timedelta
                tz8 = timezone(timedelta(hours=8))
                byday: dict[str, dict] = {}
                for t in trades:
                    ts = t.get("closed_at")
                    if not ts:
                        continue
                    day = datetime.fromtimestamp(int(ts), tz8).strftime("%m-%d")
                    g = byday.setdefault(day, {"trades": 0, "net": 0.0})
                    g["trades"] += 1
                    g["net"] += float(t.get("pnl_net") or t.get("pnl") or 0)
                if not byday:
                    return "暂无平仓记录。"
                lines = [f"每日盈亏（近 {n} 天，共 {st.get('trades',0)} 笔）"]
                for day in sorted(byday.keys(), reverse=True)[:n]:
                    g = byday[day]
                    lines.append(f"{day}: {g['net']:+.2f} USDT（{g['trades']}笔）")
                return "\n".join(lines)
            if text.startswith(("改 ", "修改 ")):
                if not admin:
                    return "只有管理员可以修改策略。"
                parts = text.split()
                slot = self._slot(parts[1] if len(parts) > 1 else "", self._slots())
                params: dict[str, Any] = {}
                for item in parts[2:]:
                    if "=" not in item:
                        raise ValueError("参数格式应为 key=value")
                    key, value = item.split("=", 1)
                    try:
                        value = json.loads(value)
                    except json.JSONDecodeError:
                        pass
                    params[key] = value
                if not params:
                    raise ValueError("没有要修改的参数")
                return self._confirm("update_slot", {"slot": slot, "params": params},
                                     f"将修改 {slot} 参数：{params}")
            if text.startswith(("切换 ", "换策略 ")):
                if not admin:
                    return "只有管理员可以切换策略。"
                parts = text.split()
                slot = self._slot(parts[1] if len(parts) > 1 else "", self._slots())
                if len(parts) < 3:
                    raise ValueError("用法：切换 <槽位> <策略名>")
                return self._confirm("switch_strategy", {"slot": slot, "name": parts[2]},
                                     f"将 {slot} 切换为 {parts[2]}")
            m = re.fullmatch(r"(启用|停用|平仓)\s+(\S+)?", text)
            if m:
                if not admin:
                    return "只有管理员可以执行控制指令。"
                action, token = m.group(1), m.group(2) or ""
                slots = self._slots()
                if token in ("全部", "all"):
                    payload = {}
                    summary = f"{action}全部槽位"
                    cmd = {"启用": "enable_strategy", "停用": "disable_strategy", "平仓": "close_all"}[action]
                else:
                    slot = self._slot(token, slots)
                    payload = {"slot": slot}
                    summary = f"{action} {slot}"
                    cmd = {"启用": "enable_slot", "停用": "disable_slot", "平仓": "close_slot"}[action]
                return self._confirm(cmd, payload, summary)
            m = re.fullmatch(r"开仓\s+(\S+)\s+(long|short|多|空)(?:\s+(\d+(?:\.\d+)?))?", text, re.I)
            if m:
                if not admin:
                    return "只有管理员可以手动开仓。"
                slot = self._slot(m.group(1), self._slots())
                side = "long" if m.group(2).lower() in ("long", "多") else "short"
                payload: dict[str, Any] = {"slot": slot, "side": side}
                if m.group(3):
                    payload["risk_amount"] = float(m.group(3))
                return self._confirm("open_manual", payload,
                                     f"手动开仓 {slot} {'做多' if side == 'long' else '做空'}"
                                     + (f" · 风险 {payload['risk_amount']} USDT" if m.group(3) else ""))
            return self.help()
        except ValueError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            return f"Agent 请求失败：{exc}"
