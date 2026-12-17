# -*- coding: utf-8 -*-
"""轻量大模型端点健康探测：GET /api/llm/health 的数据来源。

只探测 OpenAI 兼容端点的 ``/models``（不发起 chat、不消耗 token、不产生交易），
返回 online / offline / unconfigured、延迟毫秒、最近错误原因与检测时间。
主 API 与在线兜底 API 分别探测；配置读取复用 sim.llm 的生效值（含个人中心联动）。
"""
from __future__ import annotations

import logging
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

log = logging.getLogger("web.llm_health")

DEFAULT_TIMEOUT_SEC = 3.0


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _short_error(exc: BaseException, timeout: float) -> str:
    """把底层异常压成给用户看的简短原因。"""
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"请求超时（>{timeout:g}s）"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return "连接拒绝"
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return f"请求超时（>{timeout:g}s）"
        if isinstance(reason, socket.gaierror):
            return "域名解析失败"
        return str(reason)[:80] or "连接失败"
    if isinstance(exc, ConnectionRefusedError):
        return "连接拒绝"
    return f"{type(exc).__name__}: {str(exc)[:70]}"


def probe(base_url: str, *, key: str = "", timeout: float = DEFAULT_TIMEOUT_SEC) -> dict:
    """探测单个端点的 /models 连通性与响应延迟。

    返回：status=online/offline/unconfigured、latency_ms、error、checked_at、
    base_url、url。密钥只用于请求头，绝不出现在返回值里。
    """
    base = str(base_url or "").strip().rstrip("/")
    out = {"status": "unconfigured", "latency_ms": None, "error": "",
           "checked_at": _now(), "base_url": base, "url": ""}
    if not base:
        return out
    url = base + "/models"
    out["url"] = url
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, headers=headers, method="GET")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(4096)  # 只读一小段，确认是合法 JSON 端点即可
            code = getattr(resp, "status", 200) or 200
        out["latency_ms"] = round((time.monotonic() - t0) * 1000)
        if 200 <= int(code) < 300:
            out["status"] = "online"
        else:
            out["status"] = "offline"
            out["error"] = f"HTTP {code}"
    except Exception as exc:  # noqa: BLE001 - 探测失败要转成结构化状态
        out["status"] = "offline"
        out["error"] = _short_error(exc, timeout)
        out["latency_ms"] = round((time.monotonic() - t0) * 1000)
        log.debug("LLM 端点探测失败 %s：%s", url, exc)
    return out


def _effective() -> tuple[dict, dict]:
    """读取主/兜底的当前生效配置（含个人中心联动），不回显密钥。

    /watch 自己的「在线兜底 API」未配置时，回退到 evolve_config.json 的
    ``llm.fallback`` —— 该栏位由 config_sync 从个人中心在线大模型同步而来，
    避免兜底红框区域空着让人摸不着头脑。
    """
    primary = {"base": "", "model": "", "key": ""}
    fb = {"base": "", "model": "", "enabled": False, "key": "", "source": ""}
    try:
        from sim import llm as SL
        cfg = SL.model_config()      # 内含 sync_from_profile()
        wfb = SL.fallback_config()
        primary = {"base": str(cfg.get("base") or "").strip(),
                   "model": str(cfg.get("model") or "").strip(),
                   "key": str(getattr(SL, "OVERRIDE_KEY", "") or "")}
        fb = {"base": str(wfb.get("base") or "").strip(),
              "model": str(wfb.get("model") or "").strip(),
              "enabled": bool(wfb.get("enabled")),
              "key": str(getattr(SL, "FALLBACK_KEY", "") or ""),
              "source": "/watch 在线兜底 API"}
    except Exception as exc:  # noqa: BLE001
        log.warning("读取生效模型配置失败：%s", exc)

    if not fb["base"]:
        try:
            import json
            from evolve import llm_sync
            doc = json.loads((llm_sync.workdir_for() / "evolve_config.json")
                             .read_text(encoding="utf-8"))
            e = (doc.get("llm") or {}).get("fallback") or {}
            if e.get("enabled") and e.get("base_url"):
                key = ""
                env_name = str(e.get("api_key_env") or "")
                if env_name:
                    try:
                        from evolve import profile_sync as PS
                        key = PS.resolve_secret(
                            env_name, main_config=llm_sync.resolve_main_config())
                    except Exception:  # noqa: BLE001
                        key = ""
                fb = {"base": str(e["base_url"]), "model": str(e.get("model") or ""),
                      "enabled": True, "key": key,
                      "source": "evolve_config.json（个人中心同步）"}
        except Exception as exc:  # noqa: BLE001
            log.debug("读取 evolve 在线兜底配置失败：%s", exc)
    return primary, fb


def health_snapshot(*, timeout: float = DEFAULT_TIMEOUT_SEC) -> dict:
    """主 API + 兜底 API 的健康快照，供 /api/llm/health 直接返回。"""
    primary, fb = _effective()
    p = probe(primary["base"], key=primary["key"], timeout=timeout)
    p["model"] = primary["model"]
    p["role"] = "primary"

    if not fb["base"]:
        f = {"status": "unconfigured", "latency_ms": None, "error": "",
             "checked_at": _now(), "base_url": "", "url": "",
             "model": fb["model"], "role": "fallback", "source": ""}
    else:
        f = probe(fb["base"], key=fb["key"], timeout=timeout)
        f["model"] = fb["model"]
        f["role"] = "fallback"
        f["source"] = fb.get("source", "")
    return {"ok": True, "checked_at": _now(), "timeout_sec": timeout,
            "primary": p, "fallback": f}
