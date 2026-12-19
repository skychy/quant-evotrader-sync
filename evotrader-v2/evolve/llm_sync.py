# -*- coding: utf-8 -*-
"""统一 LLM 配置源：个人中心 / /watch → evolve（主 API + 兜底 API）。

真值源是 ``sim.llm.model_config()``：它每次读取都会先 ``sync_from_profile()``，
把个人中心 ``state.json`` 的 ai 段（**只读**）与 /watch 设置页保存的
``web/.model_cfg.json`` 合并成当前生效配置。

本模块负责把这个生效值：
  1. 持久化到 evolve 工作目录的 ``evolve_config.json``（主 API + 兜底 API），
     保证重启后不丢失、不回退到旧地址；
  2. 热更新进程内共享引擎的 ``LLMCfg``，让 /watch 点「保存模型」立即生效；
  3. 在启动 / 状态读取时做 reconcile，个人中心改配置后也能自动对齐。

安全边界：本模块只读个人中心（8788 的 state.json 绝不写入），只写 evolve
自己的 evolve_config.json；不触碰任何交易参数或实盘/模拟盘开关。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from . import config as C

log = logging.getLogger("tradeagent.evolve.llm_sync")

ROOT = Path(__file__).resolve().parent.parent
WATCH_CFG_FILE = ROOT / "web" / ".model_cfg.json"

# 本机 llama.cpp 统一网关（OpenAI 兼容），模型 Qwen3:14B。
DEFAULT_LLM_BASE_URL = C.DEFAULT_LLM_BASE_URL
DEFAULT_LLM_MODEL = C.DEFAULT_LLM_MODEL
# 只用本地主模型：与 config_sync 保持一致，关闭在线兜底持久化/内存应用。
EVOLVE_ONLINE_FALLBACK_ENABLED = False


def resolve_main_config() -> Path:
    """与 web/server.py::_resolve_evo_config 相同的规则，避免循环导入。"""
    env_path = os.environ.get("EVOLVE_CONSOLE_CONFIG", "").strip()
    if env_path and Path(env_path).exists():
        return Path(env_path)
    for cand in ("/etc/trade-agent/config-sim.yaml",
                 "/etc/trade-agent/config.yaml"):
        if Path(cand).exists():
            return Path(cand)
    return ROOT / "config.yaml"


def workdir_for(main_config: str | Path | None = None) -> Path:
    """evolve 工作目录（evolve_config.json 所在目录）。"""
    from .server import workdir_for_main_config  # 延迟导入，避免包初始化循环
    return workdir_for_main_config(main_config or resolve_main_config())


def watch_config() -> dict:
    """返回当前生效的真值源配置（不含明文密钥）。

    优先走 sim.llm.model_config()（内含个人中心联动），失败时直接读
    /watch 保存的 .model_cfg.json 作为回退。
    """
    try:
        from sim import llm as SL
        cfg = SL.model_config()
        fb = cfg.get("fallback") if isinstance(cfg.get("fallback"), dict) else {}
        return {
            "base": str(cfg.get("base") or "").strip(),
            "model": str(cfg.get("model") or "").strip(),
            "fallback_base": str(fb.get("base") or "").strip(),
            "fallback_model": str(fb.get("model") or "").strip(),
            "fallback_enabled": bool(fb.get("enabled")),
        }
    except Exception as exc:  # noqa: BLE001 - 联动失败不该影响服务
        log.debug("读取生效大模型配置失败，回退 .model_cfg.json：%s", exc)
    try:
        d = json.loads(WATCH_CFG_FILE.read_text(encoding="utf-8"))
        fb = d.get("fallback") if isinstance(d.get("fallback"), dict) else {}
        return {
            "base": str(d.get("base") or "").strip(),
            "model": str(d.get("model") or "").strip(),
            "fallback_base": str(fb.get("base") or "").strip(),
            "fallback_model": str(fb.get("model") or "").strip(),
            "fallback_enabled": bool(fb.get("base") and fb.get("model")),
        }
    except (OSError, json.JSONDecodeError):
        return {"base": "", "model": "", "fallback_base": "",
                "fallback_model": "", "fallback_enabled": False}


def _fb_signature(llm_doc: dict, cfg: C.EvolveCfg | None = None) -> tuple:
    if cfg is not None:
        fb = cfg.llm.fallback
        return ((fb.base_url if fb else ""), (fb.model if fb else ""),
                bool(fb.enabled if fb else False))
    fb = llm_doc.get("fallback")
    if not isinstance(fb, dict):
        fb = {}
    return (str(fb.get("base_url") or ""), str(fb.get("model") or ""),
            bool(fb.get("enabled")))


def apply_to_cfg(cfg: C.EvolveCfg, w: dict) -> bool:
    """把真值源应用到内存 LLMCfg（主 API + 兜底），返回是否发生变化。"""
    llm = cfg.llm
    changed = False
    if w.get("base") and llm.base_url != w["base"]:
        llm.base_url = w["base"]
        changed = True
    if w.get("model") and llm.model != w["model"]:
        llm.model = w["model"]
        changed = True

    want_fb = bool(EVOLVE_ONLINE_FALLBACK_ENABLED
                   and w.get("fallback_base") and w.get("fallback_model"))
    if want_fb:
        if llm.fallback is None:
            llm.fallback = C.LLMProviderCfg(name="fallback", enabled=True)
            changed = True
        fb = llm.fallback
        if fb.base_url != w["fallback_base"]:
            fb.base_url = w["fallback_base"]
            changed = True
        if fb.model != w["fallback_model"]:
            fb.model = w["fallback_model"]
            changed = True
        if not fb.enabled:
            fb.enabled = True
            changed = True
    # 真值源没有 /watch 在线兜底时**保留** evolve 已有 fallback：
    # 该栏位可能由 config_sync 从个人中心在线大模型同步而来，不能被清空。
    return changed


def persist(workdir: str | Path, w: dict) -> dict:
    """把真值源写进 evolve_config.json（保留其它字段，原子写）。

    只在值真的变化时写盘，避免每次状态请求都产生磁盘写入。
    """
    path = Path(workdir) / "evolve_config.json"
    doc: dict = {}
    if path.is_file():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            doc = {}
    if not isinstance(doc, dict):
        doc = {}
    llm = doc.get("llm")
    if not isinstance(llm, dict):
        llm = {}
        doc["llm"] = llm
    fb = llm.get("fallback")
    if not isinstance(fb, dict):
        fb = {}
        llm["fallback"] = fb

    before = (str(llm.get("base_url") or ""), str(llm.get("model") or ""),
              _fb_signature(llm))
    if w.get("base"):
        llm["base_url"] = w["base"]
    if w.get("model"):
        llm["model"] = w["model"]
    want_fb = bool(EVOLVE_ONLINE_FALLBACK_ENABLED
                   and w.get("fallback_base") and w.get("fallback_model"))
    if want_fb:
        fb["base_url"] = w["fallback_base"]
        fb["model"] = w["fallback_model"]
        fb["enabled"] = True
    # 真值源没有 /watch 在线兜底时保留 evolve 已有 fallback（可能来自
    # config_sync 同步的个人中心在线大模型），不做清空覆盖。
    after = (str(llm.get("base_url") or ""), str(llm.get("model") or ""),
             _fb_signature(llm))
    changed = before != after
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        log.info("evolve_config.json 已同步大模型配置：base=%s model=%s fallback=%s",
                 llm.get("base_url"), llm.get("model"),
                 fb.get("base_url") or "-")
    return {"ok": True, "path": str(path), "changed": changed,
            "base_url": str(llm.get("base_url") or ""),
            "model": str(llm.get("model") or ""),
            "fallback_base_url": str(fb.get("base_url") or ""),
            "fallback_model": str(fb.get("model") or ""),
            "fallback_enabled": bool(fb.get("enabled"))}


def sync(*, main_config: str | Path | None = None, w: dict | None = None) -> dict:
    """持久化真值源到 evolve_config.json。"""
    w = w or watch_config()
    if not w.get("base"):
        return {"ok": False, "skipped": "真值源未配置 base_url", "watch": w}
    try:
        res = persist(workdir_for(main_config), w)
    except Exception as exc:  # noqa: BLE001 - 同步失败不该阻断 /watch 保存
        log.warning("同步 LLM 配置到 evolve 失败：%s", exc)
        return {"ok": False, "error": str(exc)[:200], "watch": w}
    res["watch"] = w
    return res


def sync_and_hot_apply(*, main_config: str | Path | None = None,
                       w: dict | None = None) -> dict:
    """/watch「保存模型」调用：持久化 + 立即热更新已加载的共享引擎。"""
    res = sync(main_config=main_config, w=w)
    if not res.get("ok"):
        return res
    w = res["watch"]
    res["engine_updated"] = False
    try:
        from . import server as S
        eng = S._SHARED.get("engine")   # 只更新已存在的引擎，不触发懒加载
        if eng is not None and apply_to_cfg(eng.cfg, w):
            # 端点变了，丢弃旧客户端，下一次 _llm_build 会按新地址重建
            eng._llm_client = None
            eng._llm_profile_fp = None
            res["engine_updated"] = True
    except Exception as exc:  # noqa: BLE001
        res["engine_warning"] = str(exc)[:200]
    return res


def reconcile(cfg: C.EvolveCfg, *, main_config: str | Path | None = None) -> bool:
    """启动 / 状态读取时对齐：个人中心或 /watch 改了配置也能实时同步。

    返回内存 LLMCfg 是否发生变化；持久化由 persist 负责（仅变化时写盘）。
    """
    try:
        w = watch_config()
        if not w.get("base"):
            return False
        changed = apply_to_cfg(cfg, w)
        sync(main_config=main_config, w=w)
        return changed
    except Exception as exc:  # noqa: BLE001
        log.warning("evolve LLM 配置 reconcile 失败：%s", exc)
        return False
