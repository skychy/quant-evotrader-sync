# -*- coding: utf-8 -*-
"""WEEX / Gate 资讯聚合。

WEEX  走官方 Content Articles API（需签名鉴权，由 engine 传入 broker）。
Gate  走公告 API POST /api/v4/ann/list_article（公开无需鉴权），lang="cn" 取中文标题。
"""
from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

WEEX_NEWS_URL = "https://api-spot.weex.com/api/v3/content/articles/list"
GATE_NEWS_URL = "https://www.gate.com/zh/announcements/newlisted"
# Gate 公告 API（公开、无需鉴权、api.gateio.ws 国内可达）
GATE_ANN_API = "https://api.gateio.ws/api/v4/ann/list_article"
_UA = "Mozilla/5.0 (compatible; TradeQuant/1.0; +https://localhost)"


def _direct_opener() -> urllib.request.OpenerDirector:
    """绕过系统代理直连。WEEX broker 启动时已把 DNS 种子装进进程。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _proxy_opener(proxy: str) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )


def _candidate_proxies() -> list[str]:
    """候选代理：显式环境变量优先，再系统代理。"""
    try:
        from .broker import detect_proxy
        got = detect_proxy("")
        return [got] if got else []
    except Exception:  # noqa: BLE001
        return []


def _get_text(url: str, *, timeout: float = 12) -> str:
    """抓取文本。先直连（DNS 种子生效），失败再依次尝试探活过的代理。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": _UA, "Accept": "text/html,application/json"}
    )
    last_err: Exception | None = None
    try:
        with _direct_opener().open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        last_err = exc
    for proxy in _candidate_proxies():
        try:
            with _proxy_opener(proxy).open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if last_err:
        raise last_err
    raise RuntimeError("新闻抓取失败：没有可用的出网通道")


def _send(req: urllib.request.Request, *, timeout: float = 12) -> str:
    """发请求。先直连（DNS 种子生效），失败再走探活过的代理。"""
    try:
        with _direct_opener().open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        pass
    last: Exception | None = None
    for proxy in _candidate_proxies():
        try:
            with _proxy_opener(proxy).open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            last = exc
    if last:
        raise last
    raise RuntimeError("请求失败：没有可用的出网通道")


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


# ── WEEX ────────────────────────────────────────────────────────────────────

def fetch_weex_news(limit: int = 20, *, timeout: float = 12,
                    broker: Any = None) -> list[dict]:
    """WEEX 新闻。公开接口需签名鉴权（401 Invalid ACCESS_KEY），
    首选 broker._request 带签名；无 broker 时降级到无签名直连（返 401 得空列表）。

    broker 由 engine.fetch_news 传入，避免循环 import。
    模拟盘 broker._spot_base() 返回 None，回退到生产现货 origin。
    """
    params = {"section": "news", "page": "1", "pageSize": str(max(1, min(limit, 50)))}
    data: Any = None

    # 首选：broker 带签名请求
    if broker is not None and hasattr(broker, "_request"):
        try:
            spot_base = broker._spot_base() or "https://api-spot.weex.com"
            data = broker._request(
                "GET", "/api/v3/content/articles/list",
                params=params, base=spot_base, timeout=timeout,
            )
        except Exception:  # noqa: BLE001 - 新闻故障不影响交易
            data = None

    # 降级：无签名直连（会被 401 拒，返回空）
    if data is None:
        query = urllib.parse.urlencode(params)
        try:
            raw = _get_text(WEEX_NEWS_URL + "?" + query, timeout=timeout)
            data = json.loads(raw or "{}")
        except Exception:  # noqa: BLE001
            return []

    if isinstance(data, list):
        rows = data
    else:
        rows = (data.get("items") if isinstance(data, dict) else None) \
            or (data.get("data") if isinstance(data, dict) else None) \
            or (data.get("list") if isinstance(data, dict) else None) or []
        if isinstance(rows, dict):
            rows = rows.get("list") or rows.get("items") or []

    out: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("title") or row.get("name") or row.get("headline"))
        if not title:
            continue
        aid = str(row.get("id") or row.get("articleId") or title)
        slug = str(row.get("slug") or row.get("link") or row.get("url") or "")
        url = slug if slug.startswith("http") else f"https://www.weex.com/news/{aid}"
        out.append({
            "source": "WEEX", "id": aid, "title": title, "url": url,
            "published_at": row.get("publishedAt") or row.get("date")
            or row.get("publishTime") or row.get("createdAt") or "",
        })
    return out[:limit]


# ── Gate ────────────────────────────────────────────────────────────────────

class _GateAnnouncementParser(HTMLParser):
    """降级方案：解析 www.gate.com 公告页 HTML（可能被墙）。"""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict] = []
        self._href = ""
        self._text: list[str] = []
        self._in_anchor = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        if re.search(r"/announcements/article/\d+", href):
            self._in_anchor = True
            self._href = href
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._in_anchor:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self._in_anchor:
            return
        title = _clean(" ".join(self._text))
        if title:
            m = re.search(r"/announcements/article/(\d+)", self._href)
            if m:
                url = urllib.parse.urljoin("https://www.gate.com", self._href)
                self.items.append({"source": "Gate", "id": m.group(1), "title": title,
                                   "url": url, "published_at": ""})
        self._in_anchor = False
        self._href = ""
        self._text = []


def parse_gate_html(raw: str, limit: int = 20) -> list[dict]:
    parser = _GateAnnouncementParser()
    parser.feed(raw)
    seen: set[str] = set()
    out: list[dict] = []
    for item in parser.items:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        out.append(item)
        if len(out) >= limit:
            break
    return out


def fetch_gate_news(limit: int = 20, *, timeout: float = 12) -> list[dict]:
    """Gate 公告。优先 POST /api/v4/ann/list_article，lang="cn" 取中文标题。

    lang="cn" 是唯一有效的语言参数（"zh-CN"/"zh" 均无效）。
    API 故障时降级到解析公告页 HTML（可能被墙）。
    """
    # 1) 官方公告 API（POST，lang="cn" 取中文，公开无需鉴权）
    try:
        body = json.dumps({
            "lang": "cn",
            "page": "1",
            "size": str(max(1, min(limit, 50))),
        }).encode()
        req = urllib.request.Request(
            GATE_ANN_API, data=body,
            headers={"Content-Type": "application/json", "User-Agent": _UA},
            method="POST",
        )
        raw = _send(req, timeout=timeout)
        data = json.loads(raw or "{}")
        d = data.get("data", {})
        rows = d.get("list") if isinstance(d, dict) else d
        if isinstance(rows, list):
            out: list[dict] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = _clean(row.get("title"))
                if not title:
                    continue
                aid = str(row.get("id") or title)
                out.append({
                    "source": "Gate", "id": aid, "title": title,
                    "url": f"https://www.gate.com/zh/announcements/article/{aid}",
                    "published_at": row.get("release_time") or "",
                })
            if out:
                return out[:limit]
    except Exception:  # noqa: BLE001 - 降级到 HTML 解析
        pass

    # 2) 降级：解析 www.gate.com 公告页 HTML（可能被墙）
    try:
        return parse_gate_html(_get_text(GATE_NEWS_URL, timeout=timeout), limit)
    except Exception:  # noqa: BLE001
        return []


def fetch_news(source: str = "all", limit: int = 20, *, timeout: float = 12,
               broker: Any = None) -> dict:
    src = str(source or "all").lower()
    items: list[dict] = []
    errors: list[str] = []
    if src in ("all", "weex"):
        try:
            items.extend(fetch_weex_news(limit, timeout=timeout, broker=broker))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"WEEX：{exc}")
    if src in ("all", "gate"):
        try:
            items.extend(fetch_gate_news(limit, timeout=timeout))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Gate：{exc}")
    # 同 id 不同源保留；按标题去重，避免同一公告在页面多个入口重复出现。
    deduped: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        key = (item["source"], re.sub(r"\W+", "", item["title"].lower()))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return {"ok": bool(deduped), "items": deduped[:limit], "errors": errors,
            "message": "ok" if deduped else "新闻源暂未返回内容"}
