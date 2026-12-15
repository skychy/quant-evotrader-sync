# -*- coding: utf-8 -*-
"""绕过 DNS 污染：用已知 IP + 正确 SNI 直连。

为什么需要这个
--------------
本机到 WEEX 的链路实测结论（2026-12-03）：

    nslookup api-contract.weex.com  → 31.13.73.9      Facebook 段，典型污染
    curl https://api-contract.weex.com/...            connect 超时

    走 DoH 查到真实地址 → 52.85.132.108（CloudFront 下挂）
    curl --resolve api-contract.weex.com:443:52.85.132.108    → 200，0.19s

也就是说：**IP 层没被封，只是 DNS 答错了**。既然这样，就不需要代理 ——
把解析结果换成真实 IP 即可，TLS 的 SNI 和证书校验仍然用域名，完全正常。

为什么不改 hosts
----------------
1. 要管理员权限；
2. CloudFront 的 IP 会变，写死之后哪天变了会以"连不上"的形式炸掉，
   而改 hosts 的人早就忘了这回事；
3. 本工具只在进程内生效，随程序生命周期存在，随配置更新而更新。

怎么拿到 IP
-----------
* 首选：config.yaml 的 exchange.dns_seed（手工/安装脚本写入）
* 次选：上次连成功时记下的缓存（data/dns_cache.json，自动维护）
* 兜底：走代理或系统 DNS 正常解析（如果那台机器本来就能通，这里什么都不做）

装法
----
    from tradeagent import dnsfix
    dnsfix.install({"api-contract.weex.com": ["52.85.132.108"]})

install() 只替换 socket.getaddrinfo 里**指定域名**的解析结果，其它域名
原样透传，不影响同一进程里任何别的网络调用。
"""
from __future__ import annotations

import json
import logging
import pathlib
import socket
import time

log = logging.getLogger(__name__)

_ORIG = socket.getaddrinfo
_ACTIVE: dict[str, list[str]] = {}
_INSTALLED = False

CACHE_FILE = pathlib.Path("data") / "dns_cache.json"


def _patched(host, port, family=0, type=socket.SOCK_STREAM, proto=0, flags=0):
    """只劫持指定域名的解析，其它一律走系统。"""
    key = str(host or "").lower()
    ips = _ACTIVE.get(key)
    if not ips:
        return _ORIG(host, port, family, type, proto, flags)

    last: OSError | None = None
    for ip in list(ips):
        try:
            return _ORIG(ip, port, family, type, proto, flags)
        except OSError as exc:  # 这个 IP 挂了，换下一个
            last = exc
            log.warning("DNS 种子 %s → %s 连接失败，换下一个", host, ip)
    if last:
        raise last
    return _ORIG(host, port, family, type, proto, flags)


def install(mapping: dict[str, list[str]] | None) -> bool:
    """把域名→IP 映射装进进程。返回是否真的改了解析。"""
    global _INSTALLED
    clean = {
        str(k).lower(): [str(x).strip() for x in v if str(x).strip()]
        for k, v in (mapping or {}).items()
        if v
    }
    if not clean:
        return False
    _ACTIVE.update(clean)
    if not _INSTALLED:
        socket.getaddrinfo = _patched
        _INSTALLED = True
        log.info(
            "已启用 DNS 种子直连：%s",
            ", ".join(f"{k}→{len(v)} 个 IP" for k, v in clean.items()),
        )
    return True


def uninstall() -> None:
    global _INSTALLED
    if _INSTALLED:
        socket.getaddrinfo = _ORIG
        _INSTALLED = False
    _ACTIVE.clear()


def active() -> dict[str, list[str]]:
    return {k: list(v) for k, v in _ACTIVE.items()}


# ---------------------------------------------------------------- 缓存维护
def load_cache(path: pathlib.Path | None = None) -> dict[str, list[str]]:
    """读上次成功的解析结果。格式：{host: {"ips": [...], "ts": 1700000000}}"""
    p = path or CACHE_FILE
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, list[str]] = {}
    for host, node in (raw or {}).items():
        ips = node.get("ips") if isinstance(node, dict) else node
        if isinstance(ips, list) and ips:
            out[str(host).lower()] = [str(x) for x in ips]
    return out


def remember(host: str, ip: str, path: pathlib.Path | None = None) -> None:
    """记一次成功连接的 IP，下次优先用。写到 data/ 下，不进版本库。"""
    if not host or not ip:
        return
    p = path or CACHE_FILE
    data = load_cache(p)
    key = host.lower()
    ips = data.get(key) or []
    if ip in ips:
        ips.remove(ip)
    ips.insert(0, ip)          # 最近的排最前
    data[key] = ips[:6]        # 最多记 6 个，防止无限增长
    payload = {h: {"ips": v, "ts": int(time.time())} for h, v in data.items()}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        log.debug("DNS 缓存写入失败（不影响交易）：%s", exc)


def merge(config_map: dict[str, list[str]] | None) -> dict[str, list[str]]:
    """配置里的种子优先，缓存补在后面，去重。"""
    out: dict[str, list[str]] = {}
    for src in (load_cache(), config_map or {}):
        for host, ips in (src or {}).items():
            key = str(host).lower()
            bucket = out.setdefault(key, [])
            for ip in ips or []:
                ip = str(ip).strip()
                if ip and ip not in bucket:
                    bucket.append(ip)
    return out
