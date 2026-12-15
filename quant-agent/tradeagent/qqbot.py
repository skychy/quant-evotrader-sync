# -*- coding: utf-8 -*-
"""QQ 官方机器人 OpenAPI v2 客户端与交易指令解析。

这里只依赖 Python 标准库，个人中心「测试连接」和主动推送不要求安装
botpy；真正接收 WebSocket 消息由 qq_service.py 按需加载官方 SDK。
"""
from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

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


@dataclass
class CommandProcessor:
    """把 QQ 文本映射到 Agent HTTP API；所有控制类指令先本地确认。"""

    agent_url: str
    token: str = ""
    admin_openids: list[str] = field(default_factory=list)
    timeout: float = 12
    _pending: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.agent_url = self.agent_url.rstrip("/")
        self.admin_openids = parse_openids(",".join(self.admin_openids))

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

    @staticmethod
    def help() -> str:
        return (
            "TradeQuant QQ 指令：\n"
            "状态 / 持仓 / 余额\n策略\n新闻\n预算 [金额USDT]\n盈利倍数 [数字]\n"
            "战绩 [按策略分组]\n每日 [N天]\n"
            "改 <槽位> fast=20 slow=60\n切换 <槽位> <策略名>\n"
            "启用 <槽位|全部>\n停用 <槽位|全部>\n"
            "平仓 <槽位|全部>\n开仓 <槽位> <long|short> [风险金额USDT]\n"
            "我的ID / 群ID（获取填表用的 OpenID）\n"
            "控制类指令需要回复确认码。"
        )

    def handle(self, text: str, openid: str) -> str:
        text = str(text or "").strip()
        if not text:
            return self.help()
        confirmed = self._confirmed(text)
        if confirmed is not None:
            return confirmed
        admin = openid in self.admin_openids
        try:
            if text in ("帮助", "help", "/help", "？", "?"):
                return self.help()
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
