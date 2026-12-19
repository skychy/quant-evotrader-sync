# -*- coding: utf-8 -*-
"""OpenAI 兼容 LLM 客户端（纯标准库）。

适配任何提供 /chat/completions 的本地推理服务：
  Ollama        base_url=http://127.0.0.1:11434/v1   （ollama serve 后即兼容）
  vLLM          base_url=http://127.0.0.1:8000/v1
  LM Studio     base_url=http://127.0.0.1:1234/v1
  llama.cpp     base_url=http://127.0.0.1:8080/v1

api_key 可选（本地服务一般不需要）；不硬编码任何云厂商端点。
只发送 POST /chat/completions，不依赖第三方 SDK。
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("tradeagent.evolve.llm")


# --------------------------------------------------------------------------- #
# 全局 LLM 熔断器：外部 LLM 失效（401/403）、超时 → 30 分钟冷却，快速返回
# 走本地规则兜底，绝不阻塞进化引擎主循环与 Web 响应。
# --------------------------------------------------------------------------- #
# 单次请求硬超时（秒）。本机 Qwen3:14B 开启 reasoning 后单次推理常需 10~25s，
# 旧的 8s/30s 会把健康的主 API 误判为超时并连锁触发 30 分钟熔断，最终长期
# rule_fallback（进化每代 0 分）。90s 给本地模型充足推理时间、减少偶发
# ReadTimeout 误熔断；主 API 仍失败时由 LLMRouter 自动切到在线兜底。
HARD_TIMEOUT_SEC = 60.0
AUTH_DISABLED_SEC = 1800.0      # 401/403/连续失败熔断冷却（30 分钟）
FAIL_THRESHOLD = 2


class _EvolveCircuitBreaker:
    def __init__(self, *, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._auth_disabled_until = 0.0
        self._consecutive_failures = 0
        self._last_error = ""

    def allows(self) -> bool:
        with self._lock:
            return self._clock() >= self._auth_disabled_until

    def remaining_sec(self) -> int:
        with self._lock:
            if self._auth_disabled_until > self._clock():
                return int(self._auth_disabled_until - self._clock())
            return 0

    def record_failure(self, error: str = "", *, auth: bool = False) -> None:
        now = self._clock()
        with self._lock:
            self._last_error = str(error)[:300]
            if auth:
                self._auth_disabled_until = now + AUTH_DISABLED_SEC
                self._consecutive_failures = 0
                log.warning("LLM 密钥失效（401/403），熔断 %d 分钟：%s",
                            int(AUTH_DISABLED_SEC / 60), self._last_error)
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= FAIL_THRESHOLD:
                self._auth_disabled_until = now + AUTH_DISABLED_SEC
                log.warning("LLM 连续 %d 次失败，熔断 %d 分钟：%s",
                            self._consecutive_failures,
                            int(AUTH_DISABLED_SEC / 60), self._last_error)

    def record_success(self) -> None:
        with self._lock:
            self._auth_disabled_until = 0.0
            self._consecutive_failures = 0
            self._last_error = ""

    def unlock(self) -> None:
        with self._lock:
            self._auth_disabled_until = 0.0
            self._consecutive_failures = 0
            self._last_error = ""
        log.info("LLM 熔断已手动解锁（新 Key 已保存）")


_CIRCUIT = _EvolveCircuitBreaker()


def circuit_breaker() -> _EvolveCircuitBreaker:
    return _CIRCUIT


def unlock_circuit() -> None:
    _CIRCUIT.unlock()


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str = "",
                 timeout_sec: float = 60.0, retries: int = 2,
                 fast_model: str = "", reasoning_model: str = ""):
        if not base_url or not model:
            raise LLMError("LLM 未配置：需要 base_url 与 model")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fast_model = fast_model or model
        self.reasoning_model = reasoning_model or model
        self.api_key = api_key
        self.timeout_sec = float(timeout_sec)
        self.retries = max(0, int(retries))

    def resolve_model(self, tier: str = "") -> str:
        """按任务级别解析模型名：fast/reasoning；空=主模型。"""
        t = str(tier or "").lower()
        if t == "fast":
            return self.fast_model
        if t == "reasoning":
            return self.reasoning_model
        return self.model

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def chat(self, system: str, user: str, *, max_tokens: int = 1200,
             temperature: float = 0.8, tier: str = "") -> str:
        """返回助手消息正文。网络错误与 5xx 重试，4xx 直接抛。

        省 Token：system 消息做前缀缓存归一化（静态指令固定顶部，
        折叠空行），确保上游 Prefix Cache 命中；max_tokens 统一收口。

        熔断保护：401/403/连续失败 → 30 分钟冷却，冷却期快速抛 LLMError
        （调用方回退纯本地规则），绝不阻塞进化引擎主循环。
        """
        # 熔断器：冷却期快速失败（调用方走本地兜底）
        if not _CIRCUIT.allows():
            raise LLMError(f"LLM 熔断冷却中（剩 {_CIRCUIT.remaining_sec()} 秒），"
                           "已退回本地规则。保存新 Key 可立即解锁。")

        from . import token_guard as TG
        system = TG.build_system(system)
        # 本地 reasoning 上限调大到 2048：关闭思考后正文需要足够空间写完 2 个基因 JSON。
        cap = 2048 if tier == "reasoning" else TG.FAST_MAX_TOKENS
        mt = min(int(max_tokens) or 1200, cap)
        payload = {
            "model": self.resolve_model(tier),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": mt,
            "stream": False,
            # Herdsman/llama.cpp 的 Qwen3：关闭思考，避免 reasoning 占满 token
            # 导致 content 为空（实测 enable_thinking=false 时 content 立即返回）。
            "chat_template_kwargs": {"enable_thinking": False},
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = self.base_url + "/chat/completions"
        last = ""
        # 硬超时（见 HARD_TIMEOUT_SEC）：外部 LLM 慢/挂绝不拖慢进化主循环
        timeout = min(float(self.timeout_sec or 60.0), HARD_TIMEOUT_SEC)
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=body, headers=self._headers(),
                                         method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    doc = json.loads(resp.read().decode("utf-8", "replace"))
                try:
                    content = doc["choices"][0]["message"].get("content") or ""
                except (KeyError, IndexError, TypeError) as exc:
                    raise LLMError(f"响应结构异常：{str(doc)[:200]}") from exc
                if not content.strip():
                    raise LLMError("模型返回空内容")
                _CIRCUIT.record_success()
                return content
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = f"HTTP {exc.code}: {detail}"
                if exc.code in (401, 403):
                    _CIRCUIT.record_failure(last, auth=True)
                    raise LLMError(last) from exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                _CIRCUIT.record_failure(last)
                raise LLMError(last) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = f"网络错误：{exc}"
                if attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                _CIRCUIT.record_failure(last)
                raise LLMError(last) from exc
        _CIRCUIT.record_failure(last or "调用失败")
        raise LLMError(last or "调用失败")

    def chat_json(self, system: str, user: str, *, max_tokens: int = 1200,
                  temperature: float = 0.8, tier: str = "") -> dict | list:
        """要求模型输出 JSON；容忍 Markdown 代码块包裹与尾部截断。"""
        text = self.chat(system, user, max_tokens=max_tokens,
                         temperature=temperature, tier=tier)
        return extract_json(text)

    def test_connection(self) -> dict:
        t0 = time.time()
        try:
            # Qwen3 等带 thinking 的模型会先消耗 reasoning token；
            # 16 太小会导致 content 为空、被误判为连接失败。256 实测可稳定返回。
            text = self.chat("你是一个连通性测试助手。",
                             "只回复两个字：正常", max_tokens=256, temperature=0.0)
            return {"ok": True, "latency_ms": int((time.time() - t0) * 1000),
                    "reply": text.strip()[:60]}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                    "error": str(exc)[:300]}


def ai_mode_for_provider(name: str, index: int = 0) -> str:
    """把 provider 名称映射为展示用 ai_mode。

    当前部署：primary = 本地主模型（.11 Qwen3:14B）→ local_ollama；
    fallback = 在线兜底大模型（deepseek）→ online。
    兼容旧命名（online 主 / ollama 备）与未知自定义名（按位置 0/1 兜底）。
    """
    low = str(name or "").strip().lower()
    if low in ("fallback", "online"):
        return "online"
    if low in ("primary", "ollama", "local_ollama"):
        return "local_ollama"
    return "local_ollama" if index == 0 else "online"


class LLMRouter:
    """多 provider 路由：按顺序尝试，第一个成功即返回。

    主备模型链（当前部署）：本地主模型 → 在线兜底大模型 → 纯本地规则。
    三级兜底（0 毫秒返回，绝不阻塞进化主循环）：
      local_ollama 本地主模型成功
      online       在线兜底大模型成功
      rule_fallback 全部失败/熔断冷却，调用方走纯本地规则
    ai_mode 状态供 /api/status、决策卡与 QQ 机器人展示。
    """

    def __init__(self, providers: list[tuple[str, LLMClient]]):
        if not providers:
            raise LLMError("LLM 未配置：至少需要一个 provider")
        self.providers = [(str(name or f"provider-{i + 1}"), client)
                          for i, (name, client) in enumerate(providers)]
        self.last_provider = ""
        self.last_errors: dict[str, str] = {}
        self.last_attempts: list[str] = []
        self.ai_mode = "rule_fallback"   # online / local_ollama / rule_fallback

    def _call(self, method: str, *args, **kwargs):
        """按序尝试；全部失败返回 None（调用方走纯本地规则兜底）。

        返回 None 而非抛错，让 advisor 拿到 None 时用指标驱动定向变异器，
        绝不阻塞进化主循环。ai_mode 记录当前生效链路。
        """
        self.last_attempts = []
        failures: list[str] = []
        for i, (name, client) in enumerate(self.providers):
            self.last_attempts.append(name)
            try:
                out = getattr(client, method)(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 任何 provider 故障都应尝试兜底
                self.last_errors[name] = str(exc)[:300]
                failures.append(f"{name}: {str(exc)[:120]}")
                log.warning("LLM provider %s 失败，尝试下一个：%s",
                            name, str(exc)[:200])
                continue
            self.last_provider = name
            self.ai_mode = ai_mode_for_provider(name, i)
            return out
        # 全部失败：0 毫秒返回 None，进入 rule_fallback（纯本地规则兜底）
        self.last_provider = ""
        self.ai_mode = "rule_fallback"
        log.warning("LLM 主备均不可用，进入 rule_fallback（%s）",
                    "；".join(failures) or "未配置")
        return None

    def chat(self, *args, **kwargs):
        return self._call("chat", *args, **kwargs)

    def chat_json(self, *args, **kwargs):
        return self._call("chat_json", *args, **kwargs)

    def test_connection(self) -> dict:
        """逐个测试 provider；顶层 ok 表示至少一个可用。"""
        t0 = time.time()
        items: list[dict] = []
        for name, client in self.providers:
            t = time.time()
            try:
                res = dict(client.test_connection() or {})
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": str(exc)[:300]}
            res["name"] = name
            res["base_url"] = getattr(client, "base_url", "")
            res.setdefault("ok", False)
            res.setdefault("latency_ms", int((time.time() - t) * 1000))
            items.append(res)
        ok = any(bool(x.get("ok")) for x in items)
        # 依据首个可用 provider 推断 ai_mode
        first_ok = next((x["name"] for x in items if x.get("ok")), "")
        if first_ok:
            idx = next((i for i, (n, _) in enumerate(self.providers)
                        if n == first_ok), 0)
            self.ai_mode = ai_mode_for_provider(first_ok, idx)
        else:
            self.ai_mode = "rule_fallback"
        out = {"ok": ok, "latency_ms": int((time.time() - t0) * 1000),
               "providers": items, "ai_mode": self.ai_mode}
        reply = next((x.get("reply") for x in items
                      if x.get("ok") and x.get("reply")), "")
        if reply:
            out["reply"] = reply
        if not ok:
            out["error"] = "；".join(
                f"{x['name']}: {x.get('error') or '未知错误'}" for x in items)
        return out


def extract_json(text: str) -> dict | list:
    """从正文里截取第一个 { 或 [ 到对应结尾，带最小修补。

    思考模型（Qwen3:14B）在 max_tokens 用尽时常把 JSON 数组截断在半途，
    例如 ``[{"name":"a",...},{"name":"b","entry":``。此时整体解析与
    ``_repair`` 补括号都救不回来，但**前面已完整写出的基因对象仍然可用**。
    本函数最后一步逐个抢救完整顶层元素，避免一次截断就退回 rule_fallback。
    """
    if not text:
        raise LLMError("模型返回空内容")
    from . import token_guard as TG
    try:
        text = TG.strip_prompt_noise(text)
    except Exception:  # noqa: BLE001 - 归一化失败不影响后续解析
        pass
    text = text.replace("```json", "```")
    starts = [(text.find("{"), "{", "}"), (text.find("["), "[", "]")]
    starts = [(i, o, c) for i, o, c in starts if i != -1]
    if not starts:
        raise LLMError(f"输出中没有 JSON：{text[:200]}")
    i, open_ch, close_ch = min(starts, key=lambda x: x[0])
    e = text.rfind(close_ch)
    frag = text[i:e + 1] if e > i else text[i:]
    frag = frag.replace("```", "")
    for candidate in (frag, _repair(frag, open_ch, close_ch)):
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    salvaged = _salvage(frag, open_ch)
    if salvaged is not None:
        return salvaged
    raise LLMError(f"JSON 解析失败：{text[:200]}")


def _salvage(frag: str, open_ch: str) -> dict | list | None:
    """尾部截断时，逐个取出已完整写出的顶层 JSON 元素。

    数组：跳过逗号/空白，用 raw_decode 依次取元素，遇到半截元素即停止；
    对象：尝试从开头解析出一个完整对象（尾部说明文字/半截字段被忽略）。
    至少拿到 1 个元素才算抢救成功，绝不返回空壳骗过调用方。
    """
    dec = json.JSONDecoder()
    if open_ch == "[":
        body = frag[1:]
        out: list = []
        i = 0
        while i < len(body):
            while i < len(body) and body[i] in " \t\r\n,":
                i += 1
            if i >= len(body) or body[i] == "]":
                break
            try:
                obj, end = dec.raw_decode(body, i)
            except (ValueError, json.JSONDecodeError, IndexError, TypeError):
                # 尾部半截元素：保留前面已完整救回的对象，不要连坐丢弃
                break
            out.append(obj)
            i = end
        return out or None
    if open_ch == "{":
        try:
            obj, _ = dec.raw_decode(frag, 0)
            return obj
        except (ValueError, json.JSONDecodeError, IndexError, TypeError):
            return None
    return None


def _repair(frag: str, open_ch: str, close_ch: str) -> str:
    f = frag.rstrip().rstrip(",")
    if f.count('"') % 2 == 1:
        f += '"'
    opens = f.count(open_ch) - f.count(close_ch)
    if opens > 0:
        f += close_ch * opens
    return f
