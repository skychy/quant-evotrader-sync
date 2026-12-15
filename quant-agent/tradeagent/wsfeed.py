# -*- coding: utf-8 -*-
"""WEEX 公共行情 WebSocket 客户端（纯标准库，零依赖）。

为什么要自己写而不装 websocket-client
--------------------------------------
这个项目只依赖 ccxt + PyYAML，扔到 VPS / 软路由上不能临时 pip install。
RFC 6455 的客户端侧其实只有三件事：握手、发掩码帧、解掩码帧，一百多行足够，
而且能把「为什么连不上」的每一层都打出来 —— 第三方库的异常信息往往只有一句
"handshake failed"。

核对官方文档后必须踩准的四个点
------------------------------
1. 地址：wss://ws-spot.weex.com/v3/ws/public（现货）/ wss://ws-contract.weex.com/v3/ws/public（合约）
   V3 是新版，V2 已停止维护（2026-03-18 公告）。
2. 公共频道建议带 User-Agent（文档：合约侧缺 UA 会被防火墙 403）。
   实测现货公共频道不带也能握手成功，但浏览器里永远测不出这个差异
   （浏览器一定会发 UA），所以代码里默认还是带上，别赌服务端哪天收紧。
3. K 线频道格式是 `<symbol>@kline_<interval>_<priceType>`，
   priceType 取 LAST_PRICE / MARK_PRICE。文档没说能省；实测现货
   `BTCUSDT@kline_1m`（省略 priceType）目前也能收到推送、回执同样是 result:true，
   但既然服务端在"省略"和"写错"时给的是同一个真回执，就不能靠回执判断订阅是否有效
   —— channel_kline() 强制校验 priceType 就是为了不在这种地方留隐患。
4. 服务端心跳是**文本消息** {"event":"ping","time":"..."}，不是 WebSocket 的
   ping 控制帧，要回 {"method":"PONG","id":1}。连续 10 次不回就断线。

连接限额（按 IP 算，超过就是 403/断连）
----------------------------------------
    300 次连接 / IP / 5 分钟，最多 20 并发连接
    100 个频道 / 单连接，240 次订阅操作 / 小时 / 连接

所以重连必须带退避，绝对不能 while True 里裸重连 —— 那会把自己打进
"5 分钟内 300 次"的墙里，之后正常连接也会被拒。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse
from typing import Any, Callable

log = logging.getLogger("tradeagent.ws")

# 现货 / 合约公共行情
SPOT_PUBLIC = "wss://ws-spot.weex.com/v3/ws/public"
SPOT_PRIVATE = "wss://ws-spot.weex.com/v3/ws/private"
CONTRACT_PUBLIC = "wss://ws-contract.weex.com/v3/ws/public"
CONTRACT_PRIVATE = "wss://ws-contract.weex.com/v3/ws/private"

# 合法的价格类型，写错这个订阅会"成功"但没数据
PRICE_TYPES = ("LAST_PRICE", "MARK_PRICE")

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WsError(Exception):
    pass


def channel_kline(symbol: str, interval: str = "1m", price_type: str = "LAST_PRICE") -> str:
    """拼 K 线频道名。price_type 非法直接抛，别让它静默订阅失败。"""
    pt = str(price_type or "").upper()
    if pt not in PRICE_TYPES:
        raise ValueError(f"priceType 只能是 {PRICE_TYPES}，收到 {price_type!r}")
    return f"{symbol.upper()}@kline_{interval}_{pt}"


def channel_ticker(symbol: str) -> str:
    return f"{symbol.upper()}@ticker"


def channel_depth(symbol: str, level: int = 15) -> str:
    if level not in (15, 200):
        raise ValueError("depth 只支持 15 / 200")
    return f"{symbol.upper()}@depth{level}"


def channel_trade(symbol: str) -> str:
    return f"{symbol.upper()}@trade"


class WsClient:
    """最小可用的 WebSocket 客户端：握手 → 订阅 → 收消息 → 心跳 → 断线退避重连。

    on_message(channel_hint, payload) 在**接收线程**里调用，不要在里面做重活。
    """

    def __init__(
        self,
        url: str = SPOT_PUBLIC,
        *,
        user_agent: str = "tradeagent/1.0",
        on_message: Callable[[str, dict], None] | None = None,
        on_event: Callable[[str, str], None] | None = None,
        ping_timeout: float = 60.0,
        connect_timeout: float = 12.0,
    ):
        self.url = url
        self.user_agent = user_agent
        self.on_message = on_message
        self.on_event = on_event or (lambda kind, msg: None)
        self.ping_timeout = ping_timeout
        self.connect_timeout = connect_timeout

        self._sock: socket.socket | None = None
        self._buf = b""
        self._send_lock = threading.RLock()   # subscribe 会在持锁时调 _send_sub
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._want: list[str] = []
        self._sent: set[str] = set()   # 本连接内已发出的频道
        self._req_id = 0
        self.connected_at: float = 0.0
        self.last_msg_at: float = 0.0
        self.stats = {"recv": 0, "ping": 0, "pong": 0, "reconnects": 0, "errors": 0}
        self.last_error: str = ""

    # -- 连接 ---------------------------------------------------------------
    def connect(self) -> None:
        u = urllib.parse.urlsplit(self.url)
        if u.scheme != "wss":
            raise WsError(f"只支持 wss，收到 {u.scheme}")
        host = u.hostname or ""
        port = u.port or 443
        path = (u.path or "/") + (("?" + u.query) if u.query else "")

        # 注意：这里直接 create_connection，会走 socket.getaddrinfo ——
        # dnsfix 的 monkey patch 对它是生效的，所以 api 域名的种子 IP 同样适用于 ws。
        raw = socket.create_connection((host, port), timeout=self.connect_timeout)
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(raw, server_hostname=host)   # SNI + 证书校验都用域名
        sock.settimeout(self.ping_timeout)

        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: {self.user_agent}\r\n"   # 公共频道也校验这个，漏了就 403
            "\r\n"
        )
        sock.sendall(req.encode())

        # 读完整个响应头
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise WsError("握手阶段连接被关闭（多半是 UA / 域名 / 限流）")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        text = head.decode(errors="replace")
        status_line = text.split("\r\n", 1)[0]
        if "101" not in status_line:
            raise WsError(f"握手失败：{status_line}｜{text[-300:]}")
        expect = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if expect.lower() not in text.lower():
            raise WsError("Sec-WebSocket-Accept 不匹配，不是合法 WS 服务端")

        self._sock = sock
        self._buf = rest
        self.connected_at = time.time()
        self.last_msg_at = time.time()

    def close(self) -> None:
        self._stop.set()
        s = self._sock
        self._sock = None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    # -- 帧编解码 -----------------------------------------------------------
    @staticmethod
    def _mask(payload: bytes, key: bytes) -> bytes:
        return bytes(b ^ key[i % 4] for i, b in enumerate(payload))

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        if not self._sock:
            raise WsError("未连接")
        # 客户端发的帧必须掩码，否则服务端会直接断开（RFC 6455 §5.3）
        key = os.urandom(4)
        n = len(payload)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        masked = self._mask(payload, key)
        with self._send_lock:
            self._sock.sendall(bytes(header) + key + masked)

    def send_json(self, obj: dict) -> None:
        self._send_frame(json.dumps(obj, separators=(",", ":")).encode())

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WsError("连接被服务端关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._read_exact(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._read_exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._read_exact(8))[0]
        key = self._read_exact(4) if masked else b""
        data = self._read_exact(n) if n else b""
        if masked and key:
            data = self._mask(data, key)
        return opcode, data

    # -- 订阅 ---------------------------------------------------------------
    def subscribe(self, channels: list[str]) -> None:
        """登记频道并（若已连接）立刻发送。

        未连接时只登记不发 —— 调用方通常在 start() 之后马上 subscribe，
        那一刻握手还没结束，直接 send 会踩到 self._sock is None。
        连接建立后 _run 会把 _want 全量重发一次，所以两边不会重复订阅。
        """
        if len(self._want) + len([c for c in channels if c not in self._want]) > 100:
            raise WsError("单连接最多 100 个频道")
        with self._send_lock:
            for c in channels:
                if c not in self._want:
                    self._want.append(c)
            if self._sock is not None:
                pending = [c for c in channels if c not in self._sent]
                if pending:
                    self._send_sub(pending)
                    self._sent.update(pending)

    def _send_sub(self, chans: list[str]) -> None:
        self._req_id += 1
        self.send_json({"method": "SUBSCRIBE", "params": chans, "id": self._req_id})

    def unsubscribe(self, channels: list[str]) -> None:
        self._want = [c for c in self._want if c not in channels]
        if self._sock is not None:
            self._req_id += 1
            self.send_json({"method": "UNSUBSCRIBE", "params": channels, "id": self._req_id})

    def wait_connected(self, timeout: float = 10.0) -> bool:
        """等到握手完成。探针/单测里比 sleep 猜时间靠谱。"""
        end = time.time() + timeout
        while time.time() < end:
            if self._sock is not None:
                return True
            if self._stop.is_set():
                return False
            time.sleep(0.05)
        return False

    # -- 收包循环 -----------------------------------------------------------
    def _pump_once(self) -> None:
        opcode, data = self._read_frame()
        if opcode == 0x8:      # close
            raise WsError("服务端要求关闭连接")
        if opcode == 0x9:      # ws ping 控制帧
            self._send_frame(data, opcode=0xA)
            return
        if opcode == 0xA:
            return
        if opcode not in (0x1, 0x2):
            return
        self.last_msg_at = time.time()
        try:
            msg: Any = json.loads(data.decode(errors="replace"))
        except ValueError:
            self.on_event("raw", data[:200].decode(errors="replace"))
            return

        # 服务端心跳是文本消息，不是控制帧 —— 回 PONG 文本，回错格式会 10 次后断线
        if isinstance(msg, dict) and msg.get("event") in ("connected", "pong"):
            self.on_event(str(msg.get("event")), json.dumps(msg, ensure_ascii=False))
            return
        if isinstance(msg, dict) and msg.get("event") == "ping":
            self.stats["ping"] += 1
            self.send_json({"method": "PONG", "id": 1})
            self.stats["pong"] += 1
            self.on_event("ping", str(msg.get("time", "")))
            return
        if isinstance(msg, dict) and ("result" in msg and "id" in msg):
            self.on_event("ack", json.dumps(msg, ensure_ascii=False))
            return

        self.stats["recv"] += 1
        channel = ""
        if isinstance(msg, dict):
            channel = str(msg.get("e") or msg.get("channel") or msg.get("stream") or "")
        if self.on_message:
            self.on_message(channel, msg)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self.connect()
                backoff = 1.0
                self.on_event("open", self.url)
                with self._send_lock:
                    self._sent.clear()
                    pending = [c for c in self._want if c not in self._sent]
                    if pending:
                        # 重连后必须重新订阅，服务端不记状态
                        self._send_sub(pending)
                        self._sent.update(pending)
                while not self._stop.is_set():
                    self._pump_once()
            except Exception as exc:  # noqa: BLE001 网络层什么都可能抛
                # stop() 主动 close 会让 recv 抛 WinError 10038，那不是故障
                if self._stop.is_set():
                    break
                self.stats["errors"] += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.on_event("error", self.last_error)
                self.close()
                self._stop.wait(backoff)
                # 指数退避封顶 30s：限额是 300 次/IP/5 分钟，裸重连必然触墙
                backoff = min(backoff * 2, 30.0)
                self.stats["reconnects"] += 1

    def start(self) -> "WsClient":
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ws-feed", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.close()
        if self._thread:
            self._thread.join(timeout=3)
