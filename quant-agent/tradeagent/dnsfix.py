# -*- coding: utf-8 -*-
"""绕过 DNS 污染：用已知 IP + 正确 SNI 直连，并做多 IP 测速池与自动故障转移。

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

多 IP 测速池（本轮升级）
------------------------
同一域名往往有多个候选 IP（CloudFront 边缘节点），其中一部分可能已失效。
``install()`` 会在装种子时对候选做**并发 TCP 探活**：

  * 并发（线程池）而非串行 —— N 个 IP 串行探测会让启动多等 N×timeout；
  * 按 TCP 握手延迟**从低到高**排序，最快的排最前；
  * 超时/不可达的节点剔除（但保留在「全部失败」的兜底里，
    因为探测失败有时只是探活窗口内的抖动）。

运行时故障转移：
  * ``_patched()`` 逐个尝试池内 IP，连不上就换下一个（原有行为，保留）；
  * ``report_failure(host, ip)`` / ``report_success(host, ip)`` 由上层
    （broker 捕获到连接异常时）调用，把失败节点临时降权、成功节点提到最前，
    实现**跨请求**的自愈，而不只是单次请求内的重试。

装法
----
    from tradeagent import dnsfix
    dnsfix.install({"api-contract.weex.com": ["52.85.132.108", "..."]})

install() 只替换 socket.getaddrinfo 里**指定域名**的解析结果，其它域名
原样透传，不影响同一进程里任何别的网络调用。
"""
from __future__ import annotations

import json
import logging
import pathlib
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

log = logging.getLogger(__name__)

_ORIG = socket.getaddrinfo
_ACTIVE: dict[str, list[str]] = {}
_INSTALLED = False

#: 探活默认超时（秒）。CloudFront 正常握手 0.2s 内，3s 足够区分死活。
PROBE_TIMEOUT = 3.0
#: 探活并发度上限（避免几十个 IP 时打满线程）
PROBE_WORKERS = 8

#: 每个 IP 的运行时健康记录：{"ip": {"fails": int, "last_fail": ts, "latency_ms": float}}
_HEALTH: dict[str, dict[str, dict]] = {}
_HEALTH_LOCK = threading.Lock()
#: 最近一次解析成功的 (host -> ip)。上层连接失败时用它精确归因到 IP。
_LAST_IP: dict[str, str] = {}
#: 连续失败达到该次数后，该 IP 被降到池尾（不直接删除，留作最后兜底）
DEMOTE_AFTER_FAILS = 2

CACHE_FILE = pathlib.Path("data") / "dns_cache.json"


# ---------------------------------------------------------------- 探活
def probe_tcp(host_ip: str, port: int = 443, timeout: float = PROBE_TIMEOUT) -> float | None:
    """TCP 握手测延迟。成功返回毫秒数，失败返回 None。"""
    t0 = time.perf_counter()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host_ip, port))
        return (time.perf_counter() - t0) * 1000.0
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def probe_pool(ips: list[str], port: int = 443, timeout: float = PROBE_TIMEOUT,
               workers: int = PROBE_WORKERS) -> list[tuple[str, float]]:
    """并发探测一批 IP，返回按延迟升序的 [(ip, latency_ms)]（已剔除不可达）。

    并发而非串行：串行会让 N 个失效 IP 把启动时间拖成 N×timeout。
    """
    clean: list[str] = []
    for ip in ips or []:
        ip = str(ip).strip()
        if ip and ip not in clean:
            clean.append(ip)
    if not clean:
        return []
    if len(clean) == 1:
        ms = probe_tcp(clean[0], port, timeout)
        return [(clean[0], ms)] if ms is not None else []

    results: list[tuple[str, float]] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(clean)),
                            thread_name_prefix="dnsprobe") as pool:
        futures = {pool.submit(probe_tcp, ip, port, timeout): ip for ip in clean}
        for fut in as_completed(futures):
            ip = futures[fut]
            try:
                ms = fut.result()
            except Exception:  # noqa: BLE001 - 探测异常等同不可达
                ms = None
            if ms is not None:
                results.append((ip, ms))
    results.sort(key=lambda x: x[1])
    dead = [ip for ip in clean if ip not in {r[0] for r in results}]
    if dead:
        log.warning("DNS 测速池：剔除 %d 个不可达节点：%s", len(dead), ", ".join(dead))
    if results:
        log.info("DNS 测速池：%s", ", ".join(f"{ip}({ms:.0f}ms)" for ip, ms in results))
    return results


# ---------------------------------------------------------------- 健康状态
def _health_of(host: str, ip: str) -> dict:
    with _HEALTH_LOCK:
        bucket = _HEALTH.setdefault(str(host).lower(), {})
        return bucket.setdefault(ip, {"fails": 0, "last_fail": 0.0, "latency_ms": 0.0})


def report_failure(host: str, ip: str) -> None:
    """上层报告某个 IP 连接失败：累计计数，达阈值则降到池尾。"""
    host = str(host or "").lower()
    if not host or not ip:
        return
    rec = _health_of(host, ip)
    with _HEALTH_LOCK:
        rec["fails"] += 1
        rec["last_fail"] = time.time()
        fails = rec["fails"]
    log.warning("DNS 节点 %s → %s 连接失败（连续 %d 次）", host, ip, fails)
    if fails >= DEMOTE_AFTER_FAILS:
        _demote(host, ip)


def report_success(host: str, ip: str, latency_ms: float = 0.0) -> None:
    """上层报告某个 IP 连接成功：清零失败计数并提到池首（跨请求自愈）。"""
    host = str(host or "").lower()
    if not host or not ip:
        return
    rec = _health_of(host, ip)
    with _HEALTH_LOCK:
        rec["fails"] = 0
        if latency_ms > 0:
            rec["latency_ms"] = float(latency_ms)
    _promote(host, ip)


def _demote(host: str, ip: str) -> None:
    with _HEALTH_LOCK:
        pool = _ACTIVE.get(host)
        if pool and ip in pool:
            pool.remove(ip)
            pool.append(ip)          # 留作最后兜底，但排到最后
    log.error("DNS 节点 %s → %s 已降权到池尾（连续失败）", host, ip)


def _promote(host: str, ip: str) -> None:
    with _HEALTH_LOCK:
        pool = _ACTIVE.get(host)
        if pool and ip in pool and pool[0] != ip:
            pool.remove(ip)
            pool.insert(0, ip)


def health() -> dict[str, list[dict]]:
    """当前各域名的节点健康快照（供状态接口/日志排查）。"""
    with _HEALTH_LOCK:
        snap: dict[str, list[dict]] = {}
        for host, pool in _ACTIVE.items():
            rows = []
            for idx, ip in enumerate(pool):
                rec = (_HEALTH.get(host) or {}).get(ip) or {}
                rows.append({"ip": ip, "order": idx,
                             "fails": int(rec.get("fails") or 0),
                             "latency_ms": round(float(rec.get("latency_ms") or 0), 1)})
            snap[host] = rows
        return snap


def note_result(host: str, ok: bool, latency_ms: float = 0.0) -> None:
    """上层报告一次真实连接的结果（跨请求自愈的入口）。

    broker 在 ``_request`` 捕获到超时/断连时调 ``note_result(host, False)``，
    成功时调 ``note_result(host, True)``。归因对象是「最近一次解析到的 IP」，
    若尚未记录则回退到当前池首（最可能是被用到的那个）。
    """
    host = str(host or "").lower()
    if not host:
        return
    with _HEALTH_LOCK:
        ip = _LAST_IP.get(host, "") or (list(_ACTIVE.get(host) or []) or [""])[0]
    if not ip:
        return
    if ok:
        report_success(host, ip, latency_ms)
    else:
        report_failure(host, ip)


# ---------------------------------------------------------------- 解析劫持
def _patched(host, port, family=0, type=socket.SOCK_STREAM, proto=0, flags=0):
    """只劫持指定域名的解析，其它一律走系统。

    池内逐个尝试；失败时上报健康状态（下次请求自动换到健康节点）。
    """
    key = str(host or "").lower()
    with _HEALTH_LOCK:
        ips = list(_ACTIVE.get(key) or [])
    if not ips:
        return _ORIG(host, port, family, type, proto, flags)

    last: OSError | None = None
    for ip in ips:
        t0 = time.perf_counter()
        try:
            res = _ORIG(ip, port, family, type, proto, flags)
            # 解析成功不等于可连，但这是最快的一层；真正连不上由上层 report_failure
            report_success(key, ip, (time.perf_counter() - t0) * 1000.0)
            with _HEALTH_LOCK:
                _LAST_IP[key] = ip
            return res
        except OSError as exc:  # 这个 IP 挂了，换下一个
            last = exc
            report_failure(key, ip)
            log.warning("DNS 种子 %s → %s 解析失败，换下一个", host, ip)
    if last:
        raise last
    return _ORIG(host, port, family, type, proto, flags)


def last_ip(host: str) -> str:
    """该域名最近一次解析到的 IP（broker 连接失败时用于精确归因）。"""
    with _HEALTH_LOCK:
        return str(_LAST_IP.get(str(host or "").lower(), "") or "")


def install(mapping: dict[str, list[str]] | None, *, probe: bool = True,
            port: int = 443, timeout: float = PROBE_TIMEOUT) -> bool:
    """把域名→IP 映射装进进程。返回是否真的改了解析。

    probe=True（默认）时先并发测速并按延迟排序，剔除不可达节点；
    全部不可达时退回「原始顺序」，不让一次探测抖动把直连彻底关掉。
    """
    global _INSTALLED
    clean = {
        str(k).lower(): [str(x).strip() for x in v if str(x).strip()]
        for k, v in (mapping or {}).items()
        if v
    }
    if not clean:
        return False

    if probe:
        ranked: dict[str, list[str]] = {}
        for host, ips in clean.items():
            ordered = [ip for ip, _ms in probe_pool(ips, port=port, timeout=timeout)]
            if not ordered:
                log.error("DNS 测速池：%s 的 %d 个候选 IP 全部不可达，保留原顺序兜底",
                          host, len(ips))
                ordered = list(ips)
            elif len(ordered) < len(ips):
                # 把不可达节点接在后面：主池是健康的，但保留最后的兜底
                dead = [ip for ip in ips if ip not in ordered]
                ordered = ordered + dead
            ranked[host] = ordered
        clean = ranked

    with _HEALTH_LOCK:
        _ACTIVE.update(clean)
    if not _INSTALLED:
        socket.getaddrinfo = _patched
        _INSTALLED = True
    log.info("已启用 DNS 种子直连：%s",
             ", ".join(f"{k}→{len(v)} 个 IP" for k, v in clean.items()))
    return True


def uninstall() -> None:
    global _INSTALLED
    if _INSTALLED:
        socket.getaddrinfo = _ORIG
        _INSTALLED = False
    with _HEALTH_LOCK:
        _ACTIVE.clear()
        _HEALTH.clear()


def active() -> dict[str, list[str]]:
    with _HEALTH_LOCK:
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
