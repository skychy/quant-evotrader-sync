# -*- coding: utf-8 -*-
"""AI 大模型接入：让模型对规则打分做一次"复核"，只出意见，不动分数。

设计上刻意做成**旁路**，不是主链路
--------------------------------
规则打分（scoring.py）是确定的、可复现的、零成本、离线可跑。它回答的是
「这个组合在历史上稳不稳」。AI 能补的是另一件事：把一堆数字和理由翻译成
「所以今天到底该不该信它」—— 比如识别出「3 个窗口里有 2 个样本不足」这种
规则打分自己不会说的问题。

所以：
  * AI 永远**不改分数、不改等级、不改推荐**
  * 没开开关 / 没填 key / 超时 / 返回垃圾 → 完全退回规则打分，标 degraded
  * AI 挂了绝不能让策略打分本身失败

为什么用 OpenAI 兼容协议
----------------------
DeepSeek / 通义 / Kimi / 智谱 / 本地 Ollama 全都提供 `/chat/completions`
兼容端点，一套请求体通吃。写四套 SDK 等于给自己造四个坏掉的理由，
而且这些 SDK 版本一升级就可能挂。

密钥从哪来
----------
优先 `AI_API_KEY` 环境变量（由 keystore 从 .env 载入，网页弹窗写入），
没有则读 config 里的明文 `api_key`（不推荐，但允许本地开发时直接写）。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

# 主流服务商的默认端点。填了 provider 就自动带出 base_url + model，
# 用户只需要贴 key —— 这是弹窗里最少字段的方案。
# 全部走 OpenAI 兼容路径，换 provider 只换域名和模型名。
PROVIDERS: dict[str, dict[str, Any]] = {
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "o4-mini"],
        "key_url": "https://platform.openai.com/api-keys",
    },
    "deepseek": {
        "label": "DeepSeek 深度求索",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-v4.1",
        "models": ["deepseek-v4.1", "deepseek-v4.1-flash"],
        "key_url": "https://platform.deepseek.com/api_keys",
    },
    "qwen": {
        "label": "阿里通义千问",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo", "qwen2.5-72b-instruct"],
        "key_url": "https://bailian.console.aliyun.com/?tab=model#/api-key",
    },
    "kimi": {
        "label": "月之暗面 Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k", "kimi-latest"],
        "key_url": "https://platform.moonshot.cn/console/api-keys",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "models": ["glm-4-flash", "glm-4-plus", "glm-4-air"],
        "key_url": "https://bigmodel.cn/usercenter/apikeys",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "model": "",
        "models": [],
        "key_url": "",
    },
}

PROVIDER_ORDER = ("deepseek", "qwen", "kimi", "zhipu", "openai", "custom")

DEFAULT_TIMEOUT = 30
DEFAULT_MAX_TOKENS = 1200


@dataclass
class AIConfig:
    """AI 复核配置。全部字段都能在个人中心弹窗里改，改完热生效。"""

    enabled: bool = False
    provider: str = "deepseek"
    base_url: str = ""
    model: str = ""
    # 明文 key 只在同时满足「没设 api_key_env」时才用。正常情况下 key 在 .env。
    api_key: str = ""
    api_key_env: str = "AI_API_KEY"
    timeout_sec: int = DEFAULT_TIMEOUT
    max_tokens: int = DEFAULT_MAX_TOKENS
    # 温度给 0.2：复核要的是稳定判断，不是创意。同一份打分问两次
    # 得到两个相反结论，比不接 AI 更糟。
    temperature: float = 0.2
    # ---- 快慢模型分级（收口自 evotrader-v2，见 profile_sync）----
    # fast=高频逐棒实时推演（低延迟）；reasoning=盘后复盘/基因变异（深推理）。
    # 空串 = 回退到主模型 model，兼容旧的单模型配置。
    fast_model: str = ""
    reasoning_model: str = ""
    # 本地推理节点（如 192.168.1.12:8080/v1）。留空 = 只用在线端点。
    local_base_url: str = ""
    local_model: str = ""
    # ---- 成本估算单价（每百万 token，USD）。默认 DeepSeek 量级，可在个人中心改。
    # 只用于累计"估算金额"展示，不影响任何交易判断；本地模型单价填 0 即可。
    price_prompt_per_mtok: float = 0.27
    price_completion_per_mtok: float = 1.10
    # 每根收盘 K 线自动复核开关（默认关闭，需用户确认后开启）
    bar_review_enabled: bool = False

    def resolved(self) -> dict[str, Any]:
        """补齐 provider 预设的空字段，返回最终生效的 (base_url, model)。"""
        preset = PROVIDERS.get(self.provider) or PROVIDERS["custom"]
        base = (self.base_url or preset.get("base_url") or "").rstrip("/")
        model = self.model or preset.get("model") or ""
        return {"base_url": base, "model": model, "label": preset.get("label", self.provider)}


def _cfg_from(obj: Any) -> AIConfig:
    """从 Config.ai（dict 或 dataclass）拿到规范化 AIConfig。

    允许 dict 是因为 config.yaml 里 ai 段可能是手写的；允许 dataclass
    是因为 Engine 里已经解析过一遍。两条路都能用，不用调用方关心。
    """
    if obj is None:
        return AIConfig()
    if isinstance(obj, AIConfig):
        return obj
    if isinstance(obj, dict):
        known = {f for f in AIConfig.__dataclass_fields__}
        return AIConfig(**{k: v for k, v in obj.items() if k in known})
    known = {f for f in AIConfig.__dataclass_fields__}
    data = {k: getattr(obj, k) for k in known if hasattr(obj, k)}
    return AIConfig(**data)


def api_key(cfg: AIConfig) -> str:
    """取密钥：环境变量优先，其次明文配置。"""
    import os

    env_name = (cfg.api_key_env or "AI_API_KEY").strip()
    val = os.environ.get(env_name) or ""
    if val:
        return val.strip()
    return (cfg.api_key or "").strip()


# --------------------------------------------------------------------------- #
# 全局 LLM 熔断器（Circuit Breaker）
# 目标：外部 LLM API 失效（401/403）、欠费、超时或未配置时，100% 不妨碍
# 网页访问与交易/进化执行。401/403/连续2次超时 → 冷却 30 分钟，冷却期
# 快速返回 None（走本地规则兜底）。保存新 Key 自动解锁。
# --------------------------------------------------------------------------- #
HARD_TIMEOUT_SEC = 8.0          # 单次请求硬超时（秒），禁用阻塞式重试
AUTH_DISABLED_SEC = 1800.0      # 401/403/连续失败熔断冷却（30 分钟）
FAIL_THRESHOLD = 2              # 连续失败/超时次数 → 熔断


class _AICircuitBreaker:
    """进程级 AI 熔断状态。线程安全。"""

    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._auth_disabled_until = 0.0     # 401/403 熔断截止时间戳
        self._consecutive_timeouts = 0      # 连续超时计数
        self._last_error = ""

    def _auth_disabled(self) -> bool:
        with self._lock:
            return self._clock() < self._auth_disabled_until

    def _timeout_open(self) -> bool:
        with self._lock:
            return self._consecutive_timeouts >= FAIL_THRESHOLD

    def allows(self) -> bool:
        """冷却期内快速拒绝（调用方走本地兜底）。"""
        return not (self._auth_disabled() or self._timeout_open())

    def remaining_sec(self) -> int:
        with self._lock:
            if self._auth_disabled_until > self._clock():
                return int(self._auth_disabled_until - self._clock())
            return 0

    def record_failure(self, error: str = "", *, timeout: bool = False,
                       auth: bool = False) -> None:
        now = self._clock()
        with self._lock:
            self._last_error = str(error)[:300]
            if auth:
                # 401/403：密钥失效/权限 → 立即熔断 30 分钟
                self._auth_disabled_until = now + AUTH_DISABLED_SEC
                self._consecutive_timeouts = 0
                log.warning("AI 密钥失效（401/403），熔断 %d 分钟：%s",
                            int(AUTH_DISABLED_SEC / 60), self._last_error)
                return
            if timeout:
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= FAIL_THRESHOLD:
                    self._auth_disabled_until = now + AUTH_DISABLED_SEC
                    log.warning("AI 连续 %d 次超时，熔断 %d 分钟：%s",
                                self._consecutive_timeouts,
                                int(AUTH_DISABLED_SEC / 60), self._last_error)
            else:
                # 非超时非鉴权的瞬时错误（如 5xx/网络闪断）只计数，不立即熔断
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= FAIL_THRESHOLD:
                    self._auth_disabled_until = now + AUTH_DISABLED_SEC
                    log.warning("AI 连续 %d 次失败，熔断 %d 分钟：%s",
                                self._consecutive_timeouts,
                                int(AUTH_DISABLED_SEC / 60), self._last_error)

    def record_success(self) -> None:
        with self._lock:
            self._auth_disabled_until = 0.0
            self._consecutive_timeouts = 0
            self._last_error = ""

    def unlock(self) -> None:
        """保存新 Key 时自动解锁（清除冷却）。"""
        with self._lock:
            self._auth_disabled_until = 0.0
            self._consecutive_timeouts = 0
            self._last_error = ""
        log.info("AI 熔断已手动解锁（新 Key 已保存）")


# 全局熔断器单例
_CIRCUIT = _AICircuitBreaker()


def circuit_breaker() -> _AICircuitBreaker:
    return _CIRCUIT


def unlock_circuit() -> None:
    """外部保存新 API Key 时调用，立即清除熔断冷却。"""
    _CIRCUIT.unlock()


def _post_json(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    """最小 HTTP 客户端：不引入 requests。

    代理跟着环境走（urllib 默认读 HTTP(S)_PROXY），这样和交易所那边
    共用同一套出网设置 —— 用户不需要为 AI 单独再配一个代理。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError(f"返回不是 JSON：{raw[:200]}") from None


def _explain_http_error(exc: Exception) -> str:
    """把 HTTP 错误翻译成人能看懂的一句话。

    401/403/429 是最常见的三个，各自的原因和修法完全不同，
    统一报"请求失败"等于让用户自己猜。
    """
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        if code == 401:
            return f"密钥无效或已过期（401）。检查 API Key 是否复制完整，或是否在服务商后台被删除。{detail}"
        if code == 403:
            return f"密钥没有调用权限（403）。确认该 Key 已开通对应模型的访问权限。{detail}"
        if code == 404:
            return f"模型或端点不存在（404）。检查 base_url 与模型名是否匹配。{detail}"
        if code == 429:
            return f"触发限流或余额不足（429）。稍后重试，或到服务商后台查看额度。{detail}"
        if code >= 500:
            return f"服务商侧故障（{code}），与你填的配置无关。{detail}"
        return f"HTTP {code}：{detail}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", exc)
        return f"连不上服务商（{reason}）。检查网络/代理，或 base_url 是否写错。"
    if isinstance(exc, TimeoutError):
        return "请求超时。服务商响应慢或网络不通，可以调大超时时间再试。"
    return f"{type(exc).__name__}：{exc}"


def _chat(cfg: AIConfig, messages: list[dict], *, max_tokens: int | None = None) -> dict:
    """发一次 chat/completions，返回 {ok, text, usage, model, latency_ms, error}。"""
    res = cfg.resolved()
    base = res["base_url"]
    model = res["model"]
    key = api_key(cfg)

    if not cfg.enabled:
        return {"ok": False, "degraded": True, "error": "AI 复核未启用", "text": ""}
    if not base:
        return {"ok": False, "degraded": True, "error": "没有配置 base_url", "text": ""}
    if not model:
        return {"ok": False, "degraded": True, "error": "没有配置模型名", "text": ""}
    if not key:
        return {
            "ok": False, "degraded": True, "text": "",
            "error": f"没有 API Key（环境变量 {cfg.api_key_env}）。在个人中心的 AI 弹窗里填一次即可。",
        }

    # 熔断器：401/403/连续超时 → 30 分钟冷却，冷却期快速返回（本地规则兜底）
    if not _CIRCUIT.allows():
        return {
            "ok": False, "degraded": True, "text": "",
            "error": (f"AI 熔断冷却中（剩 {_CIRCUIT.remaining_sec()} 秒），"
                      f"已退回本地规则。保存新 Key 可立即解锁。"),
            "circuit_open": True,
        }

    url = base.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(cfg.temperature),
        "max_tokens": int(max_tokens or cfg.max_tokens),
        # 要求返回 JSON 对象，省掉从散文里抠 JSON 的那一堆正则。
        # 少数兼容端点不认这个字段，被忽略也不影响（提示词里也写了要 JSON）。
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {key}"}

    t0 = time.time()
    # 硬超时 8 秒：禁用阻塞式重试，外部 LLM 慢/挂绝不能拖慢网页与交易
    timeout = min(int(cfg.timeout_sec or DEFAULT_TIMEOUT), HARD_TIMEOUT_SEC)
    try:
        data = _post_json(url, payload, headers, timeout)
    except urllib.error.HTTPError as exc:
        lat = int((time.time() - t0) * 1000)
        auth = exc.code in (401, 403)
        _CIRCUIT.record_failure(f"HTTP {exc.code}", auth=auth)
        log.warning("AI 调用失败（%s/%s）：HTTP %s（熔断记录）",
                    res["label"], model, exc.code)
        return {
            "ok": False, "degraded": True, "text": "", "latency_ms": lat,
            "model": model, "provider": cfg.provider,
            "error": _explain_http_error(exc),
        }
    except TimeoutError:
        lat = int((time.time() - t0) * 1000)
        _CIRCUIT.record_failure("超时", timeout=True)
        log.warning("AI 调用超时（%s/%s，%ds），已熔断计数",
                    res["label"], model, timeout)
        return {
            "ok": False, "degraded": True, "text": "", "latency_ms": lat,
            "model": model, "provider": cfg.provider,
            "error": f"AI 请求超时（{timeout}s），已退回本地规则",
        }
    except Exception as exc:  # noqa: BLE001 - 任何失败都降级，不往上抛
        lat = int((time.time() - t0) * 1000)
        _CIRCUIT.record_failure(str(exc))
        log.warning("AI 调用失败（%s/%s）：%s", res["label"], model, exc)
        return {
            "ok": False, "degraded": True, "text": "", "latency_ms": lat,
            "model": model, "provider": cfg.provider,
            "error": _explain_http_error(exc),
        }
    _CIRCUIT.record_success()

    lat = int((time.time() - t0) * 1000)
    try:
        choices = data.get("choices") or []
        text = ""
        if choices:
            msg = choices[0].get("message") or {}
            text = msg.get("content") or ""
        if not text:
            return {
                "ok": False, "degraded": True, "text": "", "latency_ms": lat,
                "model": model, "provider": cfg.provider,
                "error": "模型返回了空内容", "usage": data.get("usage") or {},
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "degraded": True, "text": "", "latency_ms": lat,
            "model": model, "error": f"解析响应失败：{exc}",
        }

    return {
        "ok": True, "degraded": False, "text": text.strip(),
        "latency_ms": lat, "model": model, "provider": cfg.provider,
        "usage": data.get("usage") or {},
    }


# --------------------------------------------------------------------------- #
# 提示词
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """你是一名量化交易风控复核员。你会收到一份策略打分结果（每个"策略 × 标的 × 周期"组合的分数、等级、历史统计和规则评分器的理由）。

规则打分器已经用多窗口回测算好了分数，你要做的是**复核**，不是重算：
1. 指出哪些高分组合可能不可信（样本太少、靠单笔极端值、窗口之间互相矛盾）
2. 指出哪些低分组合可能被埋没（规则打分器会因"笔数<5强制降D"，这类值得小仓试探）
3. 结合当前行情状态（趋势/震荡/波动分位）判断今天该偏向哪一类策略
4. 给出明确的启用建议

严格输出 JSON，不要任何 markdown 代码块、不要前后缀说明：
{
  "verdict": "一句总判断，40字以内",
  "confidence": 0-100 的整数，表示你对这份打分可信度的判断,
  "approve": [{"strategy": "策略英文名", "reason": "为什么认可，30字内"}],
  "reject": [{"strategy": "策略英文名", "reason": "为什么可疑，30字内"}],
  "warnings": ["最多3条风险提示，每条40字内"],
  "advice": "给操作者的建议，120字以内，要具体到做什么"
}"""


def _fmt_pct(v: Any, digits: int = 1) -> str:
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return "--"


def build_review_messages(scores: list[dict], measure: dict | None = None) -> list[dict]:
    """把打分结果压成一段紧凑的文本，喂给模型。

    为什么不直接把完整 JSON 丢进去：54 个组合的完整结构有几十 KB，
    既费 token 又会让模型抓不住重点。这里只保留判断需要的字段，
    并把"窗口明细"压成一行摘要 —— 模型不需要看每个窗口的 sharpe，
    它需要看的是"三个窗口是不是一个赚两个亏"。
    """
    lines: list[str] = []
    if measure:
        bits = []
        for tf, r in (measure or {}).items():
            bits.append(
                f"{tf}: {r.get('label', '?')}"
                f"（ER={float(r.get('er') or 0):.2f}，波动分位={_fmt_pct(r.get('vol_pct'), 0)}）"
            )
        if bits:
            lines.append("【当前行情状态】" + "；".join(bits))
            lines.append("")

    lines.append("【策略打分结果】按分数降序，格式：策略名 | 标的/周期 | 分数 等级 | 笔数 | 平均R | 最差回撤 | 分数构成 | 规则理由")
    for s in scores[:30]:
        parts = s.get("parts") or {}
        part_txt = "/".join(f"{k}{v:g}" for k, v in parts.items()) if parts else "-"
        reasons = "；".join((s.get("reasons") or [])[:2])[:120]
        lines.append(
            f"- {s.get('strategy')} | {s.get('symbol')} {s.get('timeframe')} | "
            f"{float(s.get('score') or 0):.1f} {s.get('grade') or '-'} | "
            f"{int(s.get('trades') or 0)}笔 | "
            f"{float(s.get('r_mean') or 0):+.2f}R | "
            f"{_fmt_pct(s.get('worst_dd_pct'))} | "
            f"{part_txt} | {reasons}"
        )
    if len(scores) > 30:
        lines.append(f"（另有 {len(scores) - 30} 个组合因分数较低未列出）")

    picks = [s.get("strategy") for s in scores[:30]
             if s.get("grade") in ("A", "B") and not s.get("error")]
    lines.append("")
    lines.append(f"【规则打分器的推荐候选】{('、'.join(picks)) if picks else '无（没有 A/B 级组合）'}")

    return [
        {"role": "system", "content": SYSTEM_PROMPT.strip()},
        {"role": "user", "content": "\n".join(lines) + "\n\n仅输出合法 JSON，禁止任何开场白、总结或冗余解释。"},
    ]


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _parse_review(text: str) -> dict:
    """从模型输出里抠出 JSON。

    三层兜底，因为"要求返回 JSON"从来不保证真的只返回 JSON：
      1. 直接 json.loads（理想情况）
      2. 抠 ```json ... ``` 代码块
      3. 找第一个 { 到最后一个 }（模型加了前后缀说明时）
    三层都失败才算真失败 —— 这种情况下让用户看到"模型答非所问"
    比看到"AI 复核失败"更有信息量。
    """
    raw = (text or "").strip()
    for candidate in (
        raw,
        (_JSON_BLOCK.search(raw).group(1) if _JSON_BLOCK.search(raw) else ""),
        (raw[raw.find("{"): raw.rfind("}") + 1] if "{" in raw and "}" in raw else ""),
    ):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    raise ValueError("模型没有返回可解析的 JSON")


def _normalize(data: dict) -> dict:
    """把模型输出规整成固定形状。

    模型经常做的事：approve 里塞字符串而不是对象、confidence 给 "85"、
    warnings 给一个字符串。前端不该为这些差异写防御代码，
    所以在边界上统一收口。
    """
    def as_list(key: str) -> list[dict]:
        v = data.get(key)
        if not isinstance(v, list):
            return []
        out = []
        for item in v[:8]:
            if isinstance(item, dict):
                out.append({
                    "strategy": str(item.get("strategy") or "").strip(),
                    "reason": str(item.get("reason") or "").strip()[:200],
                })
            elif isinstance(item, str) and item.strip():
                out.append({"strategy": item.strip()[:60], "reason": ""})
        return [x for x in out if x["strategy"]]

    conf = data.get("confidence")
    try:
        conf = max(0, min(100, int(float(conf))))
    except (TypeError, ValueError):
        conf = None

    warns = data.get("warnings")
    if isinstance(warns, str):
        warns = [warns]
    if not isinstance(warns, list):
        warns = []

    return {
        "verdict": str(data.get("verdict") or "").strip()[:200],
        "confidence": conf,
        "approve": as_list("approve"),
        "reject": as_list("reject"),
        "warnings": [str(w).strip()[:200] for w in warns[:3] if str(w).strip()],
        "advice": str(data.get("advice") or "").strip()[:600],
    }


_REVIEW_CACHE: dict[str, tuple[float, dict]] = {}
_REVIEW_TTL = 1800.0   # 同一份打分 30 分钟内不重复复核（省 Token）

# ---- 累计成本统计（进程内；engine 负责快照到 state.json 做持久化）----------
# 只在真正打了 /chat/completions 且拿到 usage 时累加；缓存命中零调用不计费。
# 进程重启后由 engine 调 set_usage_baseline 从 state 恢复，避免金额归零。
_USAGE_LOCK = threading.Lock()
_USAGE_STATS: dict[str, Any] = {
    "calls_count": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
    "estimated_cost_usd": 0.0,
    "last_call_at": 0.0,
}


def usage_stats() -> dict[str, Any]:
    """返回累计用量快照（只读拷贝）。供 engine 写入 state 并经状态 API 暴露。"""
    with _USAGE_LOCK:
        return dict(_USAGE_STATS)


def set_usage_baseline(stats: dict | None) -> None:
    """从持久化 state 恢复累计基线；只在 engine 启动/加载时调用一次。"""
    if not isinstance(stats, dict):
        return
    with _USAGE_LOCK:
        for k in ("calls_count", "prompt_tokens", "completion_tokens",
                  "total_tokens", "estimated_cost_usd", "last_call_at"):
            try:
                _USAGE_STATS[k] = stats.get(k, _USAGE_STATS[k])
            except (TypeError, ValueError):
                pass


def _accumulate_usage(cfg: AIConfig, usage: dict | None) -> float:
    """把一次真实调用的 usage 计入累计器，返回本次估算金额（USD）。"""
    usage = usage or {}
    try:
        pt = int(float(usage.get("prompt_tokens") or 0))
    except (TypeError, ValueError):
        pt = 0
    try:
        ct = int(float(usage.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        ct = 0
    try:
        tt = int(float(usage.get("total_tokens") or 0))
    except (TypeError, ValueError):
        tt = 0
    if tt <= 0:
        tt = pt + ct
    try:
        pp = float(cfg.price_prompt_per_mtok)
    except (TypeError, ValueError):
        pp = 0.0
    try:
        cp = float(cfg.price_completion_per_mtok)
    except (TypeError, ValueError):
        cp = 0.0
    cost = pt / 1_000_000.0 * max(pp, 0.0) + ct / 1_000_000.0 * max(cp, 0.0)
    with _USAGE_LOCK:
        _USAGE_STATS["calls_count"] += 1
        _USAGE_STATS["prompt_tokens"] += pt
        _USAGE_STATS["completion_tokens"] += ct
        _USAGE_STATS["total_tokens"] += tt
        _USAGE_STATS["estimated_cost_usd"] = round(
            float(_USAGE_STATS["estimated_cost_usd"]) + cost, 6
        )
        _USAGE_STATS["last_call_at"] = time.time()
    return cost


def _review_fingerprint(scores: list[dict], measure: dict | None,
                        cfg: AIConfig) -> str:
    """打分结果 + 行情状态 + 模型配置 的指纹。相同则复用上次复核结论。"""
    import hashlib
    import json as _json
    key_rows = [[s.get("strategy"), s.get("symbol"), s.get("timeframe"),
                 s.get("score"), s.get("grade"), s.get("trades")]
                for s in (scores or [])[:30]]
    raw = _json.dumps({
        "rows": key_rows,
        "measure": measure or {},
        "model": cfg.model,
        "provider": cfg.provider,
        "base_url": cfg.base_url,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def review(scores: list[dict], cfg: Any, measure: dict | None = None) -> dict:
    """对打分结果做一次 AI 复核。

    返回一定是这个形状，永远不会抛异常：
        {
          "ok": bool,          # AI 是否真的给出了可用意见
          "degraded": bool,    # true = 退回规则打分，页面该提示"AI 未生效"
          "review": {...},     # ok=True 时有内容
          "error": "...",      # ok=False 时的原因
          "model": "...", "latency_ms": int, "usage": {...}
        }

    **降级是硬要求**：任何失败都返回 ok=False + degraded=True，
    调用方直接忽略 review 字段，规则打分结果照常返回。
    """
    c = _cfg_from(cfg)
    if not c.enabled:
        return {
            "ok": False, "degraded": True, "review": None,
            "error": "AI 复核未启用（个人中心可开启）",
        }
    if not scores:
        return {"ok": False, "degraded": True, "review": None, "error": "没有可复核的打分结果"}

    messages = build_review_messages(scores, measure)
    # 省 Token：同一份打分（+同行情+同模型）30 分钟内直接复用上次结论，零调用
    fp = _review_fingerprint(scores, measure, c)
    _hit = _REVIEW_CACHE.get(fp)
    if _hit and _hit[0] > time.time():
        cached = dict(_hit[1])
        cached["cached"] = True
        cached["estimated_cost_usd"] = 0.0  # 缓存命中零调用，本次不计费
        return cached
    # 省 Token：复核属 reasoning 深度任务，封顶 1600（原默认可能拉到几千）
    res = _chat(c, messages, max_tokens=min(c.max_tokens or 1600, 1600))
    if not res.get("ok"):
        return {
            "ok": False, "degraded": True, "review": None,
            "error": res.get("error") or "AI 调用失败",
            "model": res.get("model", ""), "latency_ms": res.get("latency_ms", 0),
        }

    try:
        parsed = _parse_review(res["text"])
        norm = _normalize(parsed)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "degraded": True, "review": None,
            "error": f"AI 返回内容无法解析：{exc}",
            "raw": res["text"][:800],
            "model": res.get("model", ""), "latency_ms": res.get("latency_ms", 0),
        }

    if not norm["verdict"] and not norm["advice"] and not norm["approve"]:
        return {
            "ok": False, "degraded": True, "review": None,
            "error": "AI 返回了空复核结果",
            "raw": res["text"][:800],
            "model": res.get("model", ""), "latency_ms": res.get("latency_ms", 0),
        }

    # 真实调用成功：累计 token 用量与估算金额（缓存命中路径在上方已提前 return，
    # 不会走到这里，因此不会重复计费）
    usage = res.get("usage") or {}
    est_cost = _accumulate_usage(c, usage)
    out = {
        "ok": True, "degraded": False,
        "review": norm,
        "model": res.get("model", ""),
        "provider": res.get("provider", ""),
        "latency_ms": res.get("latency_ms", 0),
        "usage": usage,
        "estimated_cost_usd": round(est_cost, 6),
        "error": "",
    }
    # 写入缓存（只缓存成功结果；失败下次仍重试）
    if fp:
        _REVIEW_CACHE[fp] = (time.time() + _REVIEW_TTL, dict(out))
        if len(_REVIEW_CACHE) > 16:
            for k in sorted(_REVIEW_CACHE, key=lambda k: _REVIEW_CACHE[k][0])[:4]:
                _REVIEW_CACHE.pop(k, None)
    return out


def test_connection(cfg: Any) -> dict:
    """连通性测试：发一个最小请求，验证 key / base_url / 模型名三件事。

    为什么不用 /models 列表接口：不少兼容端点没实现它（返回 404），
    会让人以为 key 填错了。真正要验证的是"能不能完成一次对话"，
    所以直接打 /chat/completions。推理模型会先把额度用在 reasoning_tokens
    上，16 太小会让正文永远为空；给 256 才能覆盖推理 + 回复。
    """
    c = _cfg_from(cfg)
    res = c.resolved()
    if not api_key(c):
        return {
            "ok": False, "error": f"没有 API Key（环境变量 {c.api_key_env}）",
            "base_url": res["base_url"], "model": res["model"],
        }
    if not res["base_url"]:
        return {"ok": False, "error": "没有配置 base_url", "model": res["model"]}

    # 测试时不管 enabled 开关：用户点"测试"就是想验证配置对不对，
    # 此时开关还没打开很正常。临时造一个 enabled=True 的副本。
    probe = AIConfig(**{**{f: getattr(c, f) for f in AIConfig.__dataclass_fields__},
                        "enabled": True})
    out = _chat(
        probe,
        [{"role": "user", "content": '只回复两个字：可用'}],
        max_tokens=max(256, c.max_tokens),
    )
    return {
        "ok": bool(out.get("ok")),
        "error": out.get("error") or "",
        "reply": (out.get("text") or "")[:60],
        "base_url": res["base_url"],
        "model": res["model"],
        "label": res["label"],
        "latency_ms": out.get("latency_ms", 0),
        "usage": out.get("usage") or {},
    }
