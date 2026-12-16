# -*- coding: utf-8 -*-
"""个人中心 → 进化交易的配置单向联动（Single Source of Truth）。

背景
----
外部集成设置（大模型 URL / Key / 分级模型、交易所凭据、QQ 通知、数据源与
DNS 种子）此前在 quant-agent 控制台的「个人中心」和 evotrader-v2 的
``/evolve`` 页面各存一份，两边都要填，改一边另一边不生效 —— 典型的分裂。

本模块把「个人中心」定为唯一真值源，evolve 侧只读不写：

    个人中心 (state.json: ai / qq)  ──只读──▶  evolve LLMCfg
    config.yaml (exchange/qq/ai)   ──只读──▶  evolve 其它外部配置

为什么读 state.json 而不是 config.yaml
--------------------------------------
个人中心的弹窗保存落在两处：
  * ``state.json`` 的 ``ai`` 段 —— 开关、provider、base_url、model 等非敏感项；
  * ``.env``                      —— 只有 API Key（state.json 会整个返回给前端，
                                      密钥写进去等于公开）。

``state.json`` 的位置由主配置的 ``runtime.state_file`` 决定，所以
``EVOLVE_CONSOLE_CONFIG`` → 主配置 → state_file → state.json 这条链就是
「个人中心当前生效的配置」。evolve 启动时与每次读取配置时都重新读它，
个人中心一改，进化交易立刻跟着变，不需要重启、也不需要重复填写。

密钥解析顺序
------------
1. ``.env`` 中 ``api_key_env`` 指向的变量（个人中心写入的位置）；
2. 进程环境变量（systemd EnvironmentFile / 容器 env）；
3. ``ai.api_key`` 明文兜底（旧配置兼容）。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger("tradeagent.evo.profile_sync")


# --------------------------------------------------------------------------- #
# 主配置 → state.json 路径
# --------------------------------------------------------------------------- #
def _read_yaml(path: Path) -> dict:
    try:
        import yaml
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return doc if isinstance(doc, dict) else {}
    except Exception:  # noqa: BLE001 - 配置读不到不该让调用方崩
        return {}


def _parse_env_file(path: Path) -> dict[str, str]:
    """极简 .env 解析：KEY=VALUE，忽略注释与空行。

    不依赖 python-dotenv（evolve 可能独立部署，不想多一个依赖）。
    """
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


def console_config_path(main_config: str | Path | None = None) -> Path | None:
    """定位控制台主配置。参数优先，其次 EVOLVE_CONSOLE_CONFIG，最后候选路径。"""
    if main_config:
        p = Path(main_config)
        if p.exists():
            return p
    env = os.environ.get("EVOLVE_CONSOLE_CONFIG", "").strip()
    if env and Path(env).exists():
        return Path(env)
    for cand in ("/etc/trade-agent/config-sim.yaml",
                 "/etc/trade-agent/config-live.yaml"):
        if Path(cand).exists():
            return Path(cand)
    # 项目内自带（handover/quant-agent/config.yaml）
    here = Path(__file__).resolve().parent          # evotrader-v2/evolve
    for cand in (here.parent.parent / "quant-agent" / "config.yaml",
                 here.parent / "config.yaml"):
        if cand.exists():
            return cand
    return None


def state_file_for(main_config: str | Path | None = None) -> Path | None:
    """主配置 → runtime.state_file（个人中心持久化位置）。"""
    p = console_config_path(main_config)
    if p is None:
        return None
    doc = _read_yaml(p)
    runtime = doc.get("runtime") if isinstance(doc.get("runtime"), dict) else {}
    got = str(runtime.get("state_file") or "").strip()
    if not got:
        return None
    sp = Path(got)
    # 相对路径按主配置所在目录解析（与控制台一致）
    return sp if sp.is_absolute() else (p.resolve().parent / sp)


def read_profile_state(main_config: str | Path | None = None) -> dict:
    """读取个人中心持久化的 state.json（只读）。读不到返回空 dict。"""
    import json
    sp = state_file_for(main_config)
    if sp is None or not sp.exists():
        return {}
    try:
        doc = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def env_file_for(main_config: str | Path | None = None) -> Path | None:
    """个人中心写密钥用的 .env：与 state.json 同目录。"""
    sp = state_file_for(main_config)
    if sp is None:
        return None
    return sp.parent / ".env"


def resolve_secret(env_name: str, *, main_config: str | Path | None = None,
                   plain_fallback: str = "") -> str:
    """密钥解析：个人中心 .env → 进程环境 → 明文兜底。"""
    name = (env_name or "").strip()
    if name:
        env_path = env_file_for(main_config)
        if env_path is not None:
            val = _parse_env_file(env_path).get(name, "")
            if val:
                return val
        val = os.environ.get(name, "")
        if val:
            return val
    return (plain_fallback or "").strip()


# --------------------------------------------------------------------------- #
# 个人中心 ai 段 → evolve LLMCfg 字段
# --------------------------------------------------------------------------- #
def profile_llm(main_config: str | Path | None = None) -> dict:
    """把个人中心的 AI 配置投影成 evolve 需要的字段（只读快照）。

    返回的键与 ``LLMCfg`` 对齐：
        enabled / base_url / model / fast_model / reasoning_model
        api_key / timeout_sec / max_tokens / temperature
        local_base_url / local_model
        source（human-readable 来源，供页面显示）
    """
    st = read_profile_state(main_config)
    ai = st.get("ai") if isinstance(st.get("ai"), dict) else {}
    if not ai:
        return {"configured": False, "source": "个人中心未配置大模型"}

    base_url = str(ai.get("base_url") or "").strip()
    model = str(ai.get("model") or "").strip()
    fast_model = str(ai.get("fast_model") or "").strip()
    reasoning_model = str(ai.get("reasoning_model") or "").strip()
    local_base = str(ai.get("local_base_url") or "").strip()
    local_model = str(ai.get("local_model") or "").strip()

    key_env = str(ai.get("api_key_env") or "AI_API_KEY").strip()
    api_key = resolve_secret(key_env, main_config=main_config,
                             plain_fallback=str(ai.get("api_key") or ""))

    out: dict[str, Any] = {
        "configured": True,
        "enabled": bool(ai.get("enabled", False)),
        "provider": str(ai.get("provider") or ""),
        "base_url": base_url,
        "model": model,
        "fast_model": fast_model,
        "reasoning_model": reasoning_model,
        "local_base_url": local_base,
        "local_model": local_model,
        "api_key": api_key,
        "api_key_env": key_env,
        "api_key_set": bool(api_key),
        "timeout_sec": int(ai.get("timeout_sec") or 30),
        "max_tokens": int(ai.get("max_tokens") or 4096),
        "temperature": float(ai.get("temperature") or 0.8),
        "source": "个人中心 → AI 大模型",
    }
    # 页面展示用的打码值（绝不明文回显）
    if api_key:
        out["api_key_masked"] = (api_key[:4] + "…" + api_key[-4:]) \
            if len(api_key) > 12 else "已设置"
    return out


def profile_view(main_config: str | Path | None = None) -> dict:
    """给 /evolve 页面用的只读摘要（不含密钥明文）。"""
    cfg = profile_llm(main_config)
    if not cfg.get("configured"):
        return {
            "linked": False,
            "message": cfg.get("source", "个人中心未配置大模型"),
            "hint": "前往个人中心填写在线大模型 API URL / Key / 分级模型",
            "profile_url": "/profile",
        }
    eff_fast = cfg.get("fast_model") or cfg.get("model") or ""
    eff_reason = cfg.get("reasoning_model") or cfg.get("model") or ""
    return {
        "linked": True,
        "enabled": cfg["enabled"],
        "provider": cfg.get("provider", ""),
        "base_url": cfg.get("base_url", ""),
        "model": cfg.get("model", ""),
        "fast_model": cfg.get("fast_model", ""),
        "reasoning_model": cfg.get("reasoning_model", ""),
        "effective_fast": eff_fast,
        "effective_reasoning": eff_reason,
        "local_base_url": cfg.get("local_base_url", ""),
        "local_model": cfg.get("local_model", ""),
        "api_key_masked": cfg.get("api_key_masked", ""),
        "api_key_set": cfg.get("api_key_set", False),
        "message": "已联动个人中心大模型配置",
        "profile_url": "/profile",
    }


def apply_to_llm_cfg(llm_cfg: Any, *, main_config: str | Path | None = None) -> bool:
    """把个人中心的在线大模型配置**覆盖**到 evolve 的 LLMCfg 上。

    个人中心有配置时以其为准（单向联动，evolve 侧不再独立维护）；
    个人中心没配时保持 LLMCfg 原值（独立运行/旧配置仍可用）。

    返回是否真的覆盖了。
    """
    prof = profile_llm(main_config)
    if not prof.get("configured"):
        log.info("个人中心未配置大模型，沿用 evolve 本地 LLMCfg")
        return False
    if not prof.get("base_url") or not prof.get("model"):
        log.info("个人中心大模型配置不完整（缺 base_url/model），沿用本地 LLMCfg")
        return False

    llm_cfg.enabled = bool(prof["enabled"])
    llm_cfg.base_url = prof["base_url"]
    llm_cfg.model = prof["model"]
    llm_cfg.fast_model = prof.get("fast_model") or ""
    llm_cfg.reasoning_model = prof.get("reasoning_model") or ""
    if prof.get("api_key_set"):
        # 密钥不能写进 LLMCfg 字段（会落盘到 evolve_config.json），
        # 只把环境变量名指过去；LLMClient 构建时再实时 resolve。
        llm_cfg.api_key_env = prof.get("api_key_env") or llm_cfg.api_key_env
    log.info("evolve 大模型配置已从个人中心同步：base=%s model=%s fast=%s reasoning=%s",
             llm_cfg.base_url, llm_cfg.model,
             llm_cfg.fast_model or "-", llm_cfg.reasoning_model or "-")
    return True


def llm_client_kwargs(main_config: str | Path | None = None) -> dict:
    """构建 LLMClient 时需要的实时密钥与分级模型。

    engine._llm_build 每次调用它，所以个人中心一改，下一轮就生效。
    """
    prof = profile_llm(main_config)
    if not prof.get("configured"):
        return {}
    return {
        "api_key": prof.get("api_key", ""),
        "fast_model": prof.get("fast_model", ""),
        "reasoning_model": prof.get("reasoning_model", ""),
    }
