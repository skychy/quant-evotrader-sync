# -*- coding: utf-8 -*-
"""统一配置源 / 下单配置热生效 / 权益自动同步 单测。

覆盖：
  1. sync_yaml_ai 只改 ai 段白名单键，红线字段与其它段逐字节不变，且 cp -p 备份；
  2. sync_evolve_llm 把主 LLM 固定为 .11、在线大模型写入兜底、解锁熔断；
  3. equity_sync.account_snapshot 的 paper / live / learning 分支；
  4. effective_notional 模拟盘按权益比例、实盘用固定名义额；
  5. update_live 在运行中(phase=running)可热更新并持久化 evolve_config.json；
  6. live_status() 暴露 account 自动同步字段。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import config as C
from evolve import config_sync as CS
from evolve import equity_sync as EQ
from evolve import llm as EL
from evolve import llm_sync
from evolve.engine import EvolutionEngine

LOCAL = "http://192.168.1.11:8080/v1"
STALE = "http://192.168.1.12:8080/v1"
ONLINE = "https://api.deepseek.com/v1"
ONLINE_MODEL = "deepseek-v4.1"

PROFILE = {
    "enabled": True, "provider": "deepseek", "base_url": ONLINE,
    "model": ONLINE_MODEL, "timeout_sec": 30, "max_tokens": 1200,
    "key_set": True, "api_key_env": "AI_API_KEY",
}

# 与线上结构一致的最小 yaml（含红线字段，用于证明它们绝不被改动）
YAML = """exchange:
  sandbox: true
risk:
  max_leverage: 10
  max_open_positions: 10
runtime:
  dry_run: false
  strategy_enabled: true
live:
  order_enabled: false
  notional_usdt: 50.0
ai:
  enabled: false
  provider: deepseek
  base_url: ''
  model: ''
  api_key_env: AI_API_KEY
  timeout_sec: 30
  max_tokens: 1200
  temperature: 0.2
qq:
  enabled: false
"""


class SyncYamlTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.p = Path(self.td.name) / "config-sim.yaml"
        self.p.write_text(YAML, encoding="utf-8")
        self.view = CS._ai_yaml_view(PROFILE)

    def tearDown(self):
        self.td.cleanup()

    def test_only_ai_whitelist_keys_change(self):
        res = CS.sync_yaml_ai(self.p, self.view)
        self.assertTrue(res["ok"] and res["changed"])
        txt = self.p.read_text(encoding="utf-8")
        # 红线与其它段完全不变
        for line in ("  dry_run: false", "  strategy_enabled: true",
                     "  order_enabled: false", "  max_leverage: 10",
                     "  max_open_positions: 10", "  sandbox: true",
                     "  notional_usdt: 50.0", "  enabled: false"):
            self.assertIn(line, txt, line)
        ai = txt.split("ai:\n", 1)[1].split("qq:\n", 1)[0]
        self.assertIn("base_url: " + ONLINE, ai)
        self.assertIn("model: " + ONLINE_MODEL, ai)
        self.assertIn("enabled: true", ai)
        self.assertNotIn("dry_run", ai)
        self.assertNotIn("api_key: sk-", ai)   # 明文密钥绝不落盘

    def test_backup_created_and_idempotent(self):
        r1 = CS.sync_yaml_ai(self.p, self.view)
        self.assertTrue(Path(r1["backup"]).is_file())
        r2 = CS.sync_yaml_ai(self.p, self.view)
        self.assertFalse(r2["changed"])      # 值相同 → 不再写盘/备份

    def test_missing_file_is_noop(self):
        self.assertFalse(CS.sync_yaml_ai(Path(self.td.name) / "nope.yaml",
                                        self.view)["ok"])


class SyncEvolveLlmTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.wd = Path(self.td.name)
        self.doc = {"mode": "live", "llm": {
            "enabled": True, "base_url": STALE, "model": "Qwen3:14B",
            "fallback": {"enabled": False, "base_url": "", "model": ""}}}
        (self.wd / "evolve_config.json").write_text(
            json.dumps(self.doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self):
        self.td.cleanup()

    def test_primary_fixed_to_11_and_online_fallback_written(self):
        with patch.object(llm_sync, "workdir_for", return_value=self.wd), \
             patch.object(CS, "profile_config", return_value=PROFILE), \
             patch("evolve.server._SHARED", {"engine": None}):
            res = CS.sync_evolve_llm(PROFILE)
        self.assertTrue(res["ok"])
        doc = json.loads((self.wd / "evolve_config.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["llm"]["base_url"], LOCAL)
        self.assertEqual(doc["llm"]["model"], "Qwen3:14B")
        fb = doc["llm"]["fallback"]
        self.assertEqual(fb["base_url"], ONLINE)
        self.assertEqual(fb["model"], ONLINE_MODEL)
        self.assertTrue(fb["enabled"])
        self.assertEqual(fb["api_key_env"], "AI_API_KEY")
        self.assertTrue(res.get("circuit_unlocked"))
        self.assertTrue(EL.circuit_breaker().allows())

    def test_engine_hot_applied(self):
        eng = type("FakeEng", (), {})()
        eng.cfg = C.EvolveCfg()
        eng.cfg.llm.base_url = STALE
        eng._llm_client = object()
        eng._llm_profile_fp = "x"
        with patch.object(llm_sync, "workdir_for", return_value=self.wd), \
             patch("evolve.server._SHARED", {"engine": eng}):
            res = CS.sync_evolve_llm(PROFILE)
        self.assertTrue(res.get("engine_updated"))
        self.assertEqual(eng.cfg.llm.base_url, LOCAL)
        self.assertIsNone(eng._llm_client)
        self.assertTrue(eng.cfg.llm.fallback.enabled)


class EquitySyncTests(unittest.TestCase):
    def setUp(self):
        EQ._CACHE.update({"ts": 0.0, "value": None})

    def test_paper_syncs_from_8788_profile(self):
        prof = {"asset": {"total": 16205.81, "available": 16000.0}}
        with patch.object(EQ, "_get", side_effect=lambda u, timeout=3.0:
                          prof if "/api/profile" in u else {}):
            snap = EQ.account_snapshot("paper", sandbox=True, force=True)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["equity"], 16205.81)
        self.assertEqual(snap["available"], 16000.0)
        self.assertEqual(snap["source"], "8788 模拟盘")

    def test_paper_falls_back_to_state(self):
        with patch.object(EQ, "_get", side_effect=lambda u, timeout=3.0:
                          {"equity": 99.5} if "/api/state" in u else {}):
            snap = EQ.account_snapshot("paper", sandbox=True, force=True)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["equity"], 99.5)

    def test_live_real_syncs_from_8787(self):
        with patch.object(EQ, "_get", side_effect=lambda u, timeout=3.0:
                          {"equity": 40.90458984} if "8787" in u else {}):
            snap = EQ.account_snapshot("live", sandbox=False, force=True)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["source"], "8787 实盘账户")

    def test_learning_offline_allows_editable_fallback_only(self):
        with patch.object(EQ, "_get", return_value={}):
            snap = EQ.account_snapshot("learning", sandbox=True, force=True)
        self.assertFalse(snap["ok"])
        self.assertTrue(snap["fallback_allowed"])
        self.assertEqual(snap["fallback_equity"], 1000.0)
        with patch.object(EQ, "_get", return_value={}):
            snap2 = EQ.account_snapshot("live", sandbox=True, force=True)
        self.assertFalse(snap2["fallback_allowed"])

    def test_effective_notional(self):
        self.assertAlmostEqual(
            EQ.effective_notional("paper", sandbox=True, notional_usdt=50.0,
                                  max_notional_pct=0.2, equity=1000.0), 200.0)
        self.assertAlmostEqual(
            EQ.effective_notional("live", sandbox=False, notional_usdt=50.0,
                                  max_notional_pct=0.2, equity=1000.0), 50.0)


class OrderConfigHotApplyTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.wd = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def _engine(self):
        cfg = C.EvolveCfg()
        eng = EvolutionEngine(self.wd, cfg)
        return eng

    def test_update_live_allowed_while_running_and_persists(self):
        eng = self._engine()
        eng.phase = "running"        # 持续挂机进化运行中
        self.assertEqual(C.LiveCfg().notional_usdt, 50.0)   # 实盘默认 50U
        with patch.object(eng, "_build_broker", return_value=eng._broker) as build:
            res = eng.update_live(notional_usdt=80.0, max_positions=3,
                                  max_daily_loss_pct=0.06)
        self.assertTrue(res["ok"])
        self.assertEqual(eng.cfg.live.notional_usdt, 80.0)
        self.assertEqual(eng.cfg.live.max_positions, 3)
        doc = json.loads((self.wd / "evolve_config.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["live"]["notional_usdt"], 80.0)  # 已持久化
        build.assert_called_once_with()                        # 已热重建 broker
        self.assertEqual(eng.cfg.live.symbol, "BTC/USDT:USDT")

    def test_live_status_exposes_account(self):
        eng = self._engine()
        fake = {"ok": True, "equity": 16205.81, "available": 16205.81,
                "source": "8788 模拟盘", "label": "自动同步自 8788 模拟盘账户",
                "fallback_allowed": False, "error": ""}
        with patch.object(EQ, "account_snapshot", return_value=fake):
            lv = eng.live_status()
        self.assertIn("account", lv)
        self.assertEqual(lv["account"]["equity"], 16205.81)
        self.assertEqual(lv["account"]["source"], "8788 模拟盘")


if __name__ == "__main__":
    unittest.main()
