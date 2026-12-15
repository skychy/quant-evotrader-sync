# -*- coding: utf-8 -*-
"""ASSIST · AI 辅助问答（只读解释）。

边界：
  - 只解释进化模块自身的状态、冠军、决策卡与经验卡；不接触账户、不下单；
  - 上下文显式剔除密钥、账户与交易凭证；
  - 问题与回答不落盘、不写入事件流；日志只记长度/耗时/provider；
  - 与进化主循环分离：独立路由与独立锁，不污染 champion 的 provider 状态。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Callable

from . import config as C
from .llm import LLMClient, LLMError, LLMRouter

log = logging.getLogger("tradeagent.evolve.assist")

SYSTEM_PROMPT = """你是「进化交易员 EvoTrader」模块的只读解释助手。
你的职责：解释当前进化状态、冠军策略参数、最近决策卡与经验卡的含义。
硬性规则：
1. 只根据用户消息里提供的上下文回答；上下文没有的数字不要编造。
2. 不提供投资建议、不预测收益、不承诺盈利，不鼓励实盘操作。
3. 不请求、不输出任何密钥、令牌、账户信息；你也没有账户访问能力。
4. 回答用中文，简洁、可核对；不确定时直接说“上下文里没有这个信息”。
"""


def _build_router(llm: C.LLMCfg) -> LLMRouter:
    providers: list[tuple[str, LLMClient]] = []
    primary = llm.primary_provider()
    if primary.base_url and primary.model:
        providers.append((primary.name, LLMClient(
            primary.base_url, primary.model,
            api_key=os.environ.get(primary.api_key_env, "").strip(),
            timeout_sec=primary.timeout_sec)))
    fb = llm.fallback
    if fb is not None and fb.enabled and fb.base_url and fb.model:
        providers.append((fb.name or "fallback", LLMClient(
            fb.base_url, fb.model,
            api_key=os.environ.get(fb.api_key_env, "").strip(),
            timeout_sec=fb.timeout_sec)))
    return LLMRouter(providers)


class AssistService:
    def __init__(self, cfg_provider: Callable[[], C.EvolveCfg],
                 context_provider: Callable[[], dict],
                 *, router_factory: Callable[[C.LLMCfg], object] | None = None):
        self._cfg_provider = cfg_provider
        self._context_provider = context_provider
        self._router_factory = router_factory or _build_router
        self._lock = threading.Lock()

    def ask(self, question: str) -> dict:
        cfg = self._cfg_provider()
        if not cfg.assist.enabled:
            return {"ok": False, "error": "ASSIST 已在配置中关闭"}
        text = str(question or "").strip()
        if not text:
            return {"ok": False, "error": "问题不能为空"}
        if len(text) > cfg.assist.max_question_chars:
            return {"ok": False,
                    "error": f"问题过长（最多 {cfg.assist.max_question_chars} 字）"}
        if not cfg.llm.enabled:
            return {"ok": False, "error": "LLM 未启用，无法使用 ASSIST"}
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "error": "上一条回答还在生成，请稍后再试"}
        t0 = time.time()
        try:
            try:
                router = self._router_factory(cfg.llm)
            except LLMError as exc:
                return {"ok": False, "error": f"LLM 未配置：{exc}"}
            ctx = self._context_provider()
            user = (
                "以下是进化模块当前上下文（JSON，已剔除密钥与账户信息）：\n"
                + json.dumps(ctx, ensure_ascii=False)[:12000]
                + "\n\n用户问题：\n" + text
            )
            try:
                answer = router.chat(
                    SYSTEM_PROMPT, user,
                    max_tokens=min(2048, max(512, int(cfg.llm.max_tokens))),
                    temperature=0.3)
            except Exception as exc:  # noqa: BLE001
                log.warning("ASSIST 调用失败：%s", str(exc)[:200])
                return {"ok": False, "error": str(exc)[:300]}
            provider = str(getattr(router, "last_provider", "") or "")
            log.info("ASSIST 回答完成：%d 字，provider=%s，耗时 %dms",
                     len(answer), provider or "-", int((time.time() - t0) * 1000))
            return {"ok": True, "answer": answer,
                    "provider": provider,
                    "latency_ms": int((time.time() - t0) * 1000),
                    "stored": False}
        finally:
            self._lock.release()
