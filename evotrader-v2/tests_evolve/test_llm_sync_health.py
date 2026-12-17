# -*- coding: utf-8 -*-
"""统一 LLM 配置源 + 健康探测单测。

覆盖：
  1. 默认 base_url 修正为 192.168.1.11 本机网关，不再是 .12。
  2. 「保存模型」后把主 API + 兜底 API 同步并持久化到 evolve_config.json。
  3. 热更新共享引擎 LLMCfg（端点变化后丢弃旧客户端）。
  4. 启动/status 的 reconcile 能纠正陈旧的 .12 地址。
  5. /api/llm/health 探测返回 online / offline / unconfigured + 延迟 + 错误 + 检测时间。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import config as C
from evolve import llm_sync, server as S
from web import llm_health as H

LOCAL = "http://192.168.1.11:8080/v1"
STALE = "http://192.168.1.12:8080/v1"
FB_BASE = "https://api.example.com/v1"

WATCH = {"base": LOCAL, "model": "Qwen3:14B",
         "fallback_base": FB_BASE, "fallback_model": "deepseek-v4.1-flash",
         "fallback_enabled": True}


def _write_evolve_config(workdir: Path, base: str = STALE) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    p = workdir / "evolve_config.json"
    p.write_text(json.dumps({
        "mode": "live",
        "llm": {"enabled": True, "base_url": base, "model": "Qwen3:14B",
                "api_key_env": "EVOLVE_LLM_API_KEY", "timeout_sec": 180,
                "fallback": {"name": "fallback", "enabled": False,
                             "base_url": "", "model": ""}},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _n=0):
        return b'{"data":[]}'


class DefaultAndPersistTests(unittest.TestCase):
    def test_default_base_url_is_local_gateway(self):
        self.assertEqual(C.DEFAULT_LLM_BASE_URL, LOCAL)
        self.assertEqual(C.EvolveCfg().llm.base_url, LOCAL)
        self.assertEqual(C.EvolveCfg().llm.model, "Qwen3:14B")
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(C.load_config(Path(d)).llm.base_url, LOCAL)

    def test_persist_writes_primary_and_fallback_and_keeps_other_fields(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            p = _write_evolve_config(wd)
            res = llm_sync.persist(wd, WATCH)
            doc = _read(p)
            self.assertTrue(res["changed"])
            self.assertEqual(res["path"], str(p))
            self.assertEqual(doc["llm"]["base_url"], LOCAL)
            self.assertEqual(doc["llm"]["model"], "Qwen3:14B")
            self.assertEqual(doc["llm"]["fallback"]["base_url"], FB_BASE)
            self.assertEqual(doc["llm"]["fallback"]["model"], "deepseek-v4.1-flash")
            self.assertTrue(doc["llm"]["fallback"]["enabled"])
            self.assertEqual(doc["mode"], "live")            # 其它字段保留
            self.assertEqual(doc["llm"]["timeout_sec"], 180)
            # 幂等：值没变不写盘
            self.assertFalse(llm_sync.persist(wd, WATCH)["changed"])

    def test_persist_preserves_fallback_when_watch_unconfigured(self):
        """/watch 未配在线兜底时，保留 evolve 已有 fallback（个人中心同步的在线大模型）。"""
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            p = _write_evolve_config(wd)
            llm_sync.persist(wd, WATCH)
            none_watch = {"base": LOCAL, "model": "Qwen3:14B",
                          "fallback_base": "", "fallback_model": "", "fallback_enabled": False}
            self.assertFalse(llm_sync.persist(wd, none_watch)["changed"])
            fb = _read(p)["llm"]["fallback"]
            self.assertTrue(fb["enabled"])
            self.assertEqual(fb["base_url"], FB_BASE)
            self.assertEqual(fb["model"], "deepseek-v4.1-flash")


class SyncToEvolveTests(unittest.TestCase):
    """「保存模型」→ evolve 统一配置源（主 API + 兜底 API）。"""

    def test_save_model_syncs_to_evolve_and_hot_applies(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            p = _write_evolve_config(wd)
            cfg = C.load_config(wd)
            self.assertEqual(cfg.llm.base_url, STALE)   # 前置：陈旧地址
            fake_engine = SimpleNamespace(cfg=cfg, _llm_client=object(),
                                          _llm_profile_fp=("old",))
            # 模拟 /watch「保存模型」后真值源（sim.llm.model_config）返回的新生效值
            with patch.object(llm_sync, "watch_config", return_value=WATCH), \
                 patch.object(llm_sync, "workdir_for", return_value=wd), \
                 patch.dict(S._SHARED, {"engine": fake_engine}):
                res = llm_sync.sync_and_hot_apply()
            self.assertTrue(res["ok"])
            self.assertTrue(res["changed"])
            self.assertTrue(res["engine_updated"])
            self.assertEqual(res["base_url"], LOCAL)
            self.assertEqual(res["fallback_base_url"], FB_BASE)
            # evolve_config.json 已持久化且重启不会回退
            self.assertEqual(_read(p)["llm"]["base_url"], LOCAL)
            self.assertEqual(C.load_config(wd).llm.base_url, LOCAL)
            # 共享引擎热更新，旧客户端被丢弃以按新地址重建
            self.assertEqual(fake_engine.cfg.llm.base_url, LOCAL)
            self.assertEqual(fake_engine.cfg.llm.fallback.base_url, FB_BASE)
            self.assertTrue(fake_engine.cfg.llm.fallback.enabled)
            self.assertIsNone(fake_engine._llm_client)
            self.assertIsNone(fake_engine._llm_profile_fp)

    def test_watch_config_uses_sim_llm_effective_values(self):
        view = {"base": LOCAL, "model": "Qwen3:14B",
                "fallback": {"enabled": True, "base": FB_BASE, "model": "fb-model"}}
        fake = SimpleNamespace(model_config=lambda: view)
        import sim
        # sim 包可能已绑定真实 llm 模块，两个入口都要替换才稳定
        with patch.object(sim, "llm", fake, create=True), \
             patch.dict(sys.modules, {"sim.llm": fake}):
            w = llm_sync.watch_config()
        self.assertEqual(w["base"], LOCAL)
        self.assertEqual(w["fallback_base"], FB_BASE)
        self.assertTrue(w["fallback_enabled"])

    def test_reconcile_corrects_stale_url(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            p = _write_evolve_config(wd)
            cfg = C.load_config(wd)
            with patch.object(llm_sync, "watch_config", return_value=WATCH), \
                 patch.object(llm_sync, "workdir_for", return_value=wd):
                changed = llm_sync.reconcile(cfg)
            self.assertTrue(changed)
            self.assertEqual(cfg.llm.base_url, LOCAL)
            self.assertEqual(_read(p)["llm"]["base_url"], LOCAL)
            self.assertEqual(cfg.llm.fallback.base_url, FB_BASE)

    def test_sync_without_base_is_skipped(self):
        res = llm_sync.sync(w={"base": "", "model": ""})
        self.assertFalse(res["ok"])
        self.assertIn("真值源未配置", res["skipped"])


class HealthProbeTests(unittest.TestCase):
    def test_probe_unconfigured(self):
        d = H.probe("")
        self.assertEqual(d["status"], "unconfigured")
        self.assertIsNone(d["latency_ms"])
        self.assertEqual(d["error"], "")
        self.assertTrue(d["checked_at"])

    def test_probe_online_returns_latency_and_checked_at(self):
        with patch("urllib.request.urlopen", return_value=_Resp()):
            d = H.probe(LOCAL, timeout=1.0)
        self.assertEqual(d["status"], "online")
        self.assertIsInstance(d["latency_ms"], int)
        self.assertEqual(d["url"], LOCAL + "/models")
        self.assertEqual(d["base_url"], LOCAL)
        self.assertEqual(d["error"], "")
        self.assertTrue(d["checked_at"])

    def test_probe_offline_timeout(self):
        with patch("urllib.request.urlopen", side_effect=socket.timeout()):
            d = H.probe(STALE, timeout=1.0)
        self.assertEqual(d["status"], "offline")
        self.assertIn("超时", d["error"])
        self.assertIsInstance(d["latency_ms"], int)
        self.assertTrue(d["checked_at"])

    def test_probe_offline_connection_refused(self):
        err = urllib.error.URLError(ConnectionRefusedError())
        with patch("urllib.request.urlopen", side_effect=err):
            d = H.probe(STALE)
        self.assertEqual(d["status"], "offline")
        self.assertEqual(d["error"], "连接拒绝")

    def test_health_snapshot_returns_both_providers(self):
        eff = ({"base": LOCAL, "model": "Qwen3:14B", "key": ""},
               {"base": "", "model": "", "enabled": False, "key": ""})
        with patch.object(H, "_effective", return_value=eff), \
             patch("urllib.request.urlopen", return_value=_Resp()):
            snap = H.health_snapshot(timeout=1.0)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["primary"]["status"], "online")
        self.assertEqual(snap["primary"]["role"], "primary")
        self.assertEqual(snap["primary"]["base_url"], LOCAL)
        self.assertEqual(snap["fallback"]["status"], "unconfigured")
        self.assertEqual(snap["fallback"]["role"], "fallback")
        for role in ("primary", "fallback"):
            for k in ("status", "latency_ms", "error", "checked_at"):
                self.assertIn(k, snap[role])


if __name__ == "__main__":
    unittest.main()
