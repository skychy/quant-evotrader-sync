# -*- coding: utf-8 -*-
"""个人中心 → 进化交易 配置单向联动测试。

验证：个人中心（state.json 的 ai 段 + .env 密钥）是外部设置的唯一真值源，
evolve 侧只读不写，改了个人中心下一轮即生效，不再依赖重复的独立表单。

覆盖：
  P1. profile_llm：从 state.json 读出 base_url / model / fast / reasoning / 本地节点
  P2. 密钥解析：个人中心 .env > 进程环境 > 明文兜底
  P3. apply_to_llm_cfg：个人中心配置覆盖 evolve LLMCfg；未配置时不动
  P4. profile_view：只读摘要不含密钥明文
  P5. sim/llm.sync_from_profile：运行时覆盖值随个人中心变化
  P6. EvolutionEngine：个人中心变更后 _llm_build 自动重建客户端（热生效）
  P7. 缺省容错：state.json 缺失 / 损坏时不影响启动
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evolve import profile_sync as PS


def _write_console(tmp: Path, *, ai: dict | None = None,
                   env: dict | None = None) -> Path:
    """构造一个最小控制台主配置 + state.json + .env。"""
    state_path = tmp / "data" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if ai is not None:
        state_path.write_text(json.dumps({"ai": ai}, ensure_ascii=False),
                              encoding="utf-8")
    if env:
        lines = [f"{k}={v}" for k, v in env.items()]
        (state_path.parent / ".env").write_text("\n".join(lines) + "\n",
                                                encoding="utf-8")
    cfg = tmp / "config.yaml"
    cfg.write_text(
        "runtime:\n"
        f"  state_file: {state_path.as_posix()}\n"
        "exchange:\n  sandbox: true\n", encoding="utf-8")
    return cfg


class TestProfileRead(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_p1_read_llm_fields(self):
        cfg = _write_console(self.tmp, ai={
            "enabled": True, "provider": "custom",
            "base_url": "https://api.example.com/v1", "model": "main-m",
            "fast_model": "fast-m", "reasoning_model": "reason-m",
            "local_base_url": "http://192.168.1.12:8080/v1",
            "local_model": "qwen2.5:14b",
            "timeout_sec": 45, "max_tokens": 2048,
            "api_key_env": "AI_API_KEY",
        })
        prof = PS.profile_llm(cfg)
        self.assertTrue(prof["configured"])
        self.assertEqual(prof["base_url"], "https://api.example.com/v1")
        self.assertEqual(prof["model"], "main-m")
        self.assertEqual(prof["fast_model"], "fast-m")
        self.assertEqual(prof["reasoning_model"], "reason-m")
        self.assertEqual(prof["local_base_url"], "http://192.168.1.12:8080/v1")
        self.assertEqual(prof["local_model"], "qwen2.5:14b")
        self.assertTrue(prof["enabled"])

    def test_p2_secret_resolution_order(self):
        cfg = _write_console(self.tmp,
                             ai={"base_url": "https://x/v1", "model": "m",
                                 "api_key": "plain-key", "api_key_env": "AI_API_KEY"},
                             env={"AI_API_KEY": "env-file-key"})
        # .env 优先
        prof = PS.profile_llm(cfg)
        self.assertEqual(prof["api_key"], "env-file-key")
        self.assertTrue(prof["api_key_set"])
        # .env 无该键 → 明文兜底
        (self.tmp / "data" / ".env").write_text("OTHER=1\n", encoding="utf-8")
        prof2 = PS.profile_llm(cfg)
        self.assertEqual(prof2["api_key"], "plain-key")

    def test_p4_view_never_leaks_key(self):
        cfg = _write_console(self.tmp,
                             ai={"enabled": True, "base_url": "https://x/v1",
                                 "model": "m", "fast_model": "f",
                                 "reasoning_model": "r", "api_key_env": "AI_API_KEY"},
                             env={"AI_API_KEY": "sk-supersecret-abcdefghij"})
        view = PS.profile_view(cfg)
        self.assertTrue(view["linked"])
        self.assertEqual(view["effective_fast"], "f")
        self.assertEqual(view["effective_reasoning"], "r")
        self.assertEqual(view["profile_url"], "/profile")
        blob = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("sk-supersecret-abcdefghij", blob)

    def test_p7_missing_state_is_safe(self):
        cfg = self.tmp / "config.yaml"
        cfg.write_text("runtime:\n  state_file: %s\n" % (self.tmp / "nope.json"),
                       encoding="utf-8")
        prof = PS.profile_llm(cfg)
        self.assertFalse(prof["configured"])
        self.assertEqual(PS.read_profile_state(cfg), {})
        # 损坏的 JSON 也不该抛
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        cfg2 = self.tmp / "c2.yaml"
        cfg2.write_text("runtime:\n  state_file: %s\n" % bad.as_posix(),
                        encoding="utf-8")
        self.assertEqual(PS.read_profile_state(cfg2), {})


class TestApplyToLlmCfg(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def _cfg_obj(self):
        from evolve.config import LLMCfg
        return LLMCfg(enabled=False, base_url="http://old/v1", model="old",
                      fast_model="", reasoning_model="",
                      api_key_env="EVOLVE_LLM_API_KEY")

    def test_p3_overrides_when_profile_configured(self):
        cfg = _write_console(self.tmp, ai={
            "enabled": True, "base_url": "https://new/v1", "model": "new-main",
            "fast_model": "new-fast", "reasoning_model": "new-reason",
            "api_key_env": "AI_API_KEY"})
        llm = self._cfg_obj()
        self.assertTrue(PS.apply_to_llm_cfg(llm, main_config=cfg))
        self.assertEqual(llm.base_url, "https://new/v1")
        self.assertEqual(llm.model, "new-main")
        self.assertEqual(llm.fast_model, "new-fast")
        self.assertEqual(llm.reasoning_model, "new-reason")
        self.assertTrue(llm.enabled)

    def test_p3_keeps_local_when_profile_empty(self):
        cfg = _write_console(self.tmp)          # 无 ai 段
        llm = self._cfg_obj()
        self.assertFalse(PS.apply_to_llm_cfg(llm, main_config=cfg))
        self.assertEqual(llm.base_url, "http://old/v1")
        self.assertEqual(llm.model, "old")

    def test_incomplete_profile_does_not_override(self):
        cfg = _write_console(self.tmp, ai={"enabled": True, "model": "only-model"})
        llm = self._cfg_obj()
        self.assertFalse(PS.apply_to_llm_cfg(llm, main_config=cfg))
        self.assertEqual(llm.base_url, "http://old/v1")


class TestSimLlmSync(unittest.TestCase):
    """sim/llm 的运行时覆盖值随个人中心变化（不再依赖独立的 .model_cfg.json）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = _write_console(self.tmp, ai={
            "enabled": True, "base_url": "https://sim-new/v1", "model": "sim-main",
            "fast_model": "sim-fast", "reasoning_model": "sim-reason",
            "local_base_url": "http://192.168.1.12:8080/v1",
            "local_model": "local-m", "api_key_env": "AI_API_KEY"},
            env={"AI_API_KEY": "sim-key"})
        os.environ["EVOLVE_CONSOLE_CONFIG"] = str(self.cfg)
        from sim import llm as SL
        self.SL = SL

    def tearDown(self):
        os.environ.pop("EVOLVE_CONSOLE_CONFIG", None)

    def test_p5_sync_applies_profile_values(self):
        SL = self.SL
        self.assertTrue(SL.sync_from_profile())
        # 配了本地节点 → 本地优先
        self.assertEqual(SL.OVERRIDE_BASE, "http://192.168.1.12:8080/v1")
        self.assertEqual(SL.OVERRIDE_MODEL, "local-m")
        self.assertEqual(SL.FAST_MODEL, "sim-fast")
        self.assertEqual(SL.REASONING_MODEL, "sim-reason")
        self.assertEqual(SL.OVERRIDE_KEY, "sim-key")

    def test_p5_follows_profile_changes(self):
        SL = self.SL
        SL.sync_from_profile()
        # 个人中心改成新端点 → 再同步应跟着变
        _write_console(self.tmp, ai={
            "enabled": True, "base_url": "https://changed/v1",
            "model": "changed-main", "fast_model": "cf",
            "reasoning_model": "cr", "api_key_env": "AI_API_KEY"},
            env={"AI_API_KEY": "k2"})
        self.assertTrue(SL.sync_from_profile())
        self.assertEqual(SL.OVERRIDE_BASE, "https://changed/v1")
        self.assertEqual(SL.OVERRIDE_MODEL, "changed-main")
        self.assertEqual(SL.FAST_MODEL, "cf")
        self.assertEqual(SL.REASONING_MODEL, "cr")
        self.assertEqual(SL.OVERRIDE_KEY, "k2")

    def test_model_config_carries_circuit(self):
        SL = self.SL
        cfg = SL.model_config()
        self.assertIn("circuit", cfg)
        self.assertIn("base", cfg)


class TestEngineHotReload(unittest.TestCase):
    """个人中心改配置 → EvolutionEngine 下一轮 _llm_build 自动重建客户端。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.workdir = self.tmp / "evolve-sim"
        self.cfg = _write_console(self.tmp, ai={
            "enabled": True, "base_url": "https://p1/v1", "model": "m1",
            "fast_model": "f1", "reasoning_model": "r1",
            "api_key_env": "AI_API_KEY"}, env={"AI_API_KEY": "key1"})

    def _engine(self):
        from evolve.engine import EvolutionEngine
        return EvolutionEngine(self.workdir, main_config=self.cfg)

    def test_p6_rebuilds_on_profile_change(self):
        eng = self._engine()
        first = eng._llm_client
        self.assertIsNotNone(first, "个人中心已配置，应成功构建 LLM 客户端")
        self.assertEqual(eng.cfg.llm.base_url, "https://p1/v1")
        self.assertEqual(eng.cfg.llm.fast_model, "f1")

        # 模拟用户在个人中心改了配置
        _write_console(self.tmp, ai={
            "enabled": True, "base_url": "https://p2/v1", "model": "m2",
            "fast_model": "f2", "reasoning_model": "r2",
            "api_key_env": "AI_API_KEY"}, env={"AI_API_KEY": "key2"})
        self.assertTrue(eng._llm_refresh())
        self.assertEqual(eng.cfg.llm.base_url, "https://p2/v1")
        self.assertEqual(eng.cfg.llm.model, "m2")
        self.assertEqual(eng.cfg.llm.fast_model, "f2")
        self.assertIsNot(eng._llm_client, first, "应重建客户端而非复用旧连接")

    def test_no_change_keeps_client(self):
        eng = self._engine()
        first = eng._llm_client
        # 配置没变 → 指纹相同，不应重建
        eng._llm_build()
        self.assertIs(eng._llm_client, first)

    def test_profile_view_endpoint_shape(self):
        eng = self._engine()
        view = PS.profile_view(eng._main_config)
        self.assertTrue(view["linked"])
        self.assertEqual(view["effective_fast"], "f1")
        self.assertEqual(view["profile_url"], "/profile")
        self.assertTrue(view["api_key_set"])


if __name__ == "__main__":
    unittest.main()
