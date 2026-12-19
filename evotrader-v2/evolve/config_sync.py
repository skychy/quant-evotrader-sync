# -*- coding: utf-8 -*-
"""统一配置同步：个人中心（8788）→ 8787 实盘 / 8788 模拟盘 / 8777 进化引擎。

真值源是个人中心「在线大模型配置」（8788 ``/api/ai/config``，即
``state.json`` 的 ai 段 + .env 密钥）与 /watch 的模型设置。本模块把其中的
**模型与通用非红线配置** 广播到三个系统：

  1. 8787 实盘服务配置 ``/etc/trade-agent/config-live.yaml`` 的 ``ai:`` 段
  2. 8788 模拟盘服务配置 ``/etc/trade-agent/config-sim.yaml`` 的 ``ai:`` 段
  3. 8777 ``evolve_config.json`` 的 ``llm`` 段：
       - 主 LLM ``base_url`` 固定为本机 ``http://192.168.1.11:8080/v1``
         （模型 Qwen3:14B），绝不回退到旧地址 .12；
       - ``llm.fallback`` 写入个人中心的「在线兜底大模型」（URL/模型名/Key 环境名），
         主 API 失败时自动切换。

安全边界（硬约束）：
  * 两个 yaml 只逐行替换 ``ai:`` 段内的**白名单键**，其它段（runtime /
    risk / live / ladder / portfolio / slots / exchange / qq…）一个字节都不动；
    特别地 ``runtime.dry_run``、``runtime.strategy_enabled``、资金红线绝不触碰。
  * 写任何 yaml 前先 ``cp -p`` 备份（保留属主与时间戳）。
  * **绝不写** 8788 的 ``state.json``，也绝不写 8787 的任何状态文件。
  * 密钥只写环境变量名（``api_key_env``），明文 Key 永不落盘到 yaml。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
import urllib.request
from pathlib import Path

from . import config as C
from . import llm_sync

log = logging.getLogger("tradeagent.evolve.config_sync")

# 本机 llama.cpp 统一网关（主 LLM，OpenAI 兼容）
LOCAL_BASE_URL = C.DEFAULT_LLM_BASE_URL       # http://192.168.1.11:8080/v1
LOCAL_MODEL = C.DEFAULT_LLM_MODEL             # Qwen3:14B
# 只用本地主模型：关闭在线兜底广播。个人中心仍可配置在线大模型供 8787/8788
# 看盘端使用（待官方 Key 到位后统一切换），但 8777 进化引擎不消费该兜底，
# 避免在线端点 401/402 污染熔断导致 rule_fallback（每代 0 分）。
EVOLVE_ONLINE_FALLBACK_ENABLED = False

CONSOLE_SIM = "http://127.0.0.1:8788"
LIVE_YAML = Path("/etc/trade-agent/config-live.yaml")
SIM_YAML = Path("/etc/trade-agent/config-sim.yaml")

# 允许同步到控制台 yaml 的 ai 段键白名单（绝不扩大到红线/资金字段）。
AI_YAML_KEYS = ("enabled", "provider", "base_url", "model",
                "api_key_env", "timeout_sec", "max_tokens", "temperature")

# 个人中心在线大模型作为 evolve 兜底时的密钥环境名（只读 .env，不写明文）
FALLBACK_KEY_ENV = "AI_API_KEY"


def _http_json(url: str, timeout: float = 3.0) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        log.debug("读取 %s 失败：%s", url, exc)
        return {}


def profile_config() -> dict:
    """读个人中心在线大模型配置（只读，绝不含明文 Key）。

    /api/ai/config 返回的是「弹窗保存后」的生效值：provider / base_url /
    model / timeout_sec / max_tokens；``key_set`` 只表示 .env 里有无密钥。
    """
    d = _http_json(CONSOLE_SIM + "/api/ai/config")
    if not d:
        return {}
    base = str(d.get("base_url") or "").strip().rstrip("/")
    # provider 自带标准 OpenAI 兼容端点（如 deepseek → https://api.deepseek.com/v1）。
    # 个人中心 state.json 的自定义 base_url 常缺 /v1（如 https://api.deepseek.com），
    # 直接拿去拼 /chat/completions 会 404，这里按 provider 默认端点补全。
    provider_default = ""
    for p in (d.get("providers") or []):
        if isinstance(p, dict) and str(p.get("id") or "") == str(d.get("provider") or ""):
            provider_default = str(p.get("base_url") or "").strip().rstrip("/")
            break
    if not base:
        base = provider_default
    elif provider_default and not base.endswith("/v1") \
            and provider_default.startswith(base):
        base = provider_default
    model = str(d.get("model") or "").strip()
    return {
        "enabled": bool(d.get("enabled")),
        "provider": str(d.get("provider") or "").strip(),
        "base_url": base,
        "model": model,
        "timeout_sec": int(d.get("timeout_sec") or 30),
        "max_tokens": int(d.get("max_tokens") or 1200),
        "key_set": bool(d.get("key_set")),
        "api_key_env": str(d.get("api_key_env") or FALLBACK_KEY_ENV),
    }


def _ai_yaml_view(p: dict) -> dict:
    """个人中心在线配置 → 控制台 yaml ai 段白名单值（不含明文 Key）。"""
    return {
        "enabled": bool(p.get("enabled")),
        "provider": str(p.get("provider") or "deepseek"),
        "base_url": str(p.get("base_url") or ""),
        "model": str(p.get("model") or ""),
        "api_key_env": str(p.get("api_key_env") or FALLBACK_KEY_ENV),
        "timeout_sec": int(p.get("timeout_sec") or 30),
        "max_tokens": int(p.get("max_tokens") or 1200),
        "temperature": 0.2,
    }


def _render_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    # yaml 简单标量：空串用 ''，含特殊字符用单引号包裹并转义
    if s == "":
        return "''"
    # URL（http/https://…）里的冒号后不跟空格，是合法的普通标量，无需引号
    if "://" in s and not any(ch in s for ch in (" ", "#", "'", '"')):
        return s
    if any(ch in s for ch in (":", "#", "{", "}", "[", "]", ",", "&", "*", "!", "|", ">", "'", '"', "%", "@", "`")) or s.strip() != s:
        return "'" + s.replace("'", "''") + "'"
    return s


def sync_yaml_ai(path: str | Path, view: dict) -> dict:
    """只替换 yaml 的 ai: 段白名单键，其它内容原样保留；改前 cp -p 备份。

    逐行处理：进入 ``ai:`` 顶层段后，遇到白名单键就替换该行的值；遇到下一个
    顶层段（非空格/注释开头）立即退出。绝不新增/删除行，绝不触碰其它段。
    """
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "path": str(p), "skipped": "文件不存在"}
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "path": str(p), "error": str(exc)}

    lines = raw.splitlines(keepends=True)
    out: list[str] = []
    in_ai = False
    hits: dict[str, str] = {}
    for line in lines:
        stripped = line.rstrip("\r\n")
        if not in_ai:
            if stripped == "ai:" or stripped.startswith("ai: "):
                in_ai = True
            out.append(line)
            continue
        # 顶层新段（顶格、非空、非注释）→ ai 段结束
        if stripped and not stripped[0].isspace() and not stripped.startswith("#"):
            in_ai = False
            out.append(line)
            continue
        key = ""
        body = stripped.strip()
        if body and not body.startswith("#") and ":" in body:
            key = body.split(":", 1)[0].strip()
        if key in AI_YAML_KEYS and key in view:
            nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            indent = line[:len(line) - len(line.lstrip())]
            new = f"{indent}{key}: {_render_value(view[key])}{nl}"
            if new != line:
                hits[key] = f"{_render_value(view[key])}"
            out.append(new)
        else:
            out.append(line)
    new_raw = "".join(out)
    if new_raw == raw:
        return {"ok": True, "path": str(p), "changed": False, "hits": hits,
                "backup": ""}
    # cp -p 等价备份（保留属主/权限/时间戳）。/etc/trade-agent 对服务用户
    # trader 只读，备份改放 evolve 工作目录（同样持久、属主 trader）。
    ts = time.strftime("%Y%m%d-%H%M%S")
    name = p.name + f".bak-configsync-{ts}"
    try:
        if os.access(p.parent, os.W_OK):
            bak = p.with_name(name)
        else:
            wd = llm_sync.workdir_for()
            wd.mkdir(parents=True, exist_ok=True)
            bak = wd / name
        shutil.copy2(p, bak)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "path": str(p), "error": f"备份失败：{exc}"}
    # 原地覆写（ai 段很小且有备份可回滚）；保留原属主/权限
    try:
        p.write_text(new_raw, encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "path": str(p), "backup": str(bak),
                "error": f"写入失败（需 yaml 属主为服务用户 trader）：{exc}"}
    log.info("已同步 %s 的 ai 段：%s（备份 %s）", p, hits, bak)
    return {"ok": True, "path": str(p), "changed": True, "hits": hits,
            "backup": str(bak)}


def sync_evolve_llm(p: dict, *, main_config: str | Path | None = None) -> dict:
    """把主 LLM 固定为 .11、在线大模型写入 evolve 兜底，并热更新引擎。"""
    res: dict = {"ok": True, "base_url": LOCAL_BASE_URL, "model": LOCAL_MODEL}
    try:
        wd = llm_sync.workdir_for(main_config)
        path = wd / "evolve_config.json"
        doc: dict = {}
        if path.is_file():
            try:
                doc = json.loads(path.read_text(encoding="utf-8")) or {}
            except (OSError, json.JSONDecodeError):
                doc = {}
        llm = doc.get("llm") if isinstance(doc.get("llm"), dict) else {}
        doc["llm"] = llm
        fb = llm.get("fallback") if isinstance(llm.get("fallback"), dict) else {}
        llm["fallback"] = fb
        before = json.dumps({"base_url": llm.get("base_url"), "model": llm.get("model"),
                             "fb": fb}, ensure_ascii=False, sort_keys=True)
        # 主 LLM 恒为本机 .11，禁止回退 .12
        llm["base_url"] = LOCAL_BASE_URL
        if not str(llm.get("model") or "").strip():
            llm["model"] = LOCAL_MODEL
        # 在线兜底大模型：个人中心同步过来的 URL / 模型名 / Key 环境名
        online_ok = bool(EVOLVE_ONLINE_FALLBACK_ENABLED
                         and p.get("base_url") and p.get("model"))
        if online_ok:
            fb["base_url"] = str(p["base_url"])
            fb["model"] = str(p["model"])
            fb["enabled"] = True
            fb["api_key_env"] = str(p.get("api_key_env") or FALLBACK_KEY_ENV)
            fb["timeout_sec"] = int(p.get("timeout_sec") or 30)
        else:
            fb["base_url"], fb["model"], fb["enabled"] = "", "", False
        after = json.dumps({"base_url": llm.get("base_url"), "model": llm.get("model"),
                            "fb": fb}, ensure_ascii=False, sort_keys=True)
        changed = before != after
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        res.update({"changed": changed, "fallback_base_url": fb.get("base_url", ""),
                    "fallback_model": fb.get("model", ""),
                    "fallback_enabled": bool(fb.get("enabled"))})
    except Exception as exc:  # noqa: BLE001
        log.warning("同步 evolve LLM 配置失败：%s", exc)
        return {"ok": False, "error": str(exc)[:200]}

    # 热更新引擎内存态 + 解锁熔断（个人中心保存即代表配置已变更）
    try:
        from . import server as S
        eng = S._SHARED.get("engine")
        if eng is not None:
            llmc = eng.cfg.llm
            llmc.base_url = LOCAL_BASE_URL
            if online_ok:
                if llmc.fallback is None:
                    llmc.fallback = C.LLMProviderCfg(name="fallback", enabled=True)
                fbc = llmc.fallback
                fbc.base_url, fbc.model = str(p["base_url"]), str(p["model"])
                fbc.enabled = True
                if not fbc.api_key_env:
                    fbc.api_key_env = str(p.get("api_key_env") or FALLBACK_KEY_ENV)
            elif llmc.fallback is not None:
                llmc.fallback.base_url, llmc.fallback.model = "", ""
                llmc.fallback.enabled = False
            eng._llm_client = None
            eng._llm_profile_fp = None
            # 立即按新主备配置重建 LLMRouter，让「已就绪」与连通测试马上可用
            try:
                eng._llm_build()
                res["llm_rebuilt"] = True
            except Exception as exc:  # noqa: BLE001
                res["llm_rebuild_warning"] = str(exc)[:200]
            res["engine_updated"] = True
    except Exception as exc:  # noqa: BLE001
        res["engine_warning"] = str(exc)[:200]
    # 配置变更 → 立即解锁 evolve LLM 熔断冷却（历史 .12 超时遗留）
    try:
        from . import llm as EL
        EL.unlock_circuit()
        res["circuit_unlocked"] = True
    except Exception as exc:  # noqa: BLE001
        res["circuit_warning"] = str(exc)[:200]
    return res


def sync_all(*, main_config: str | Path | None = None,
             do_yaml: bool = True) -> dict:
    """完整广播：个人中心 → 8787 / 8788 yaml ai 段 + 8777 evolve LLM。

    由三处触发：/watch「保存模型」、个人中心``/api/ai/config`` 的 HTTP 回调、
    8777 ``POST /api/evolve/config_sync``；启动时也会做一次轻量对齐。
    """
    p = profile_config()
    out: dict = {"ok": True, "profile": {k: v for k, v in p.items()
                                         if k not in ("key_set", "api_key_env")}}
    view = _ai_yaml_view(p) if p else {}
    if do_yaml and p:
        out["live_yaml"] = sync_yaml_ai(LIVE_YAML, view)
        out["sim_yaml"] = sync_yaml_ai(SIM_YAML, view)
    else:
        out["yaml_skipped"] = "个人中心在线配置不可读，跳过 yaml 同步"
    out["evolve"] = sync_evolve_llm(p, main_config=main_config)
    # /watch 侧真值源也顺带对齐（主 API + 兜底持久化，不触发重复写盘）
    try:
        out["llm_sync"] = llm_sync.sync(main_config=main_config)
    except Exception as exc:  # noqa: BLE001
        out["llm_sync_warning"] = str(exc)[:200]
    out["ok"] = bool(out["evolve"].get("ok"))
    return out
