# -*- coding: utf-8 -*-
"""个人中心保存 → QQ 热重载 & 同 AppID 防 WebSocket 互踢 测试。

覆盖：
  H1. set_qq_config 持久化全部新字段（button_template_id/enable_buttons/
      owner_openids/notify_sim/daily_report_hour/confirm_ttl_sec）
  H2. set_qq_config 接受 sim_notify_mode 别名
  H3. set_qq_config 保存后触发 ensure_qq_bot 热重载（拉起/重连）
  H4. _WSLock：同一 AppID 只允许最小端口节点持有 WebSocket
  H5. _WSLock：单实例（无其他登记）时持有
  H6. 禁用或凭证缺失时不启动 bot
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from types import SimpleNamespace
from tradeagent.config import QQCfg
from tradeagent import qq_service as QS


def _engine():
    from tradeagent.engine import Engine
    eng = Engine.__new__(Engine)
    eng.cfg = SimpleNamespace(
        qq=QQCfg(enabled=False, app_id="", app_secret=""),
        api=SimpleNamespace(port=8788),
        risk=SimpleNamespace(),
        exchange=SimpleNamespace(),
        runtime=SimpleNamespace(),
    )
    eng.state = {}
    eng._state_lock = threading.Lock()
    eng._lock = threading.Lock()
    eng._alert_seq = 0
    eng._alerts = __import__("collections").deque(maxlen=200)
    eng._save_state = lambda: None
    eng._env_path = lambda: Path(tempfile.mkdtemp())
    return eng


class TestHotReload(unittest.TestCase):
    def test_h1_persist_new_fields(self):
        os.environ["QQ_APP_SECRET"] = "s3cret"   # 注入 secret，避免 keystore 写文件
        eng = _engine()
        eng.cfg.qq.enabled = True
        eng.cfg.qq.app_id = "app_123"
        # 直接调用底层 set_qq_config，绕过 ensure_qq_bot（避免真建 WebSocket）
        eng._reload_qq_hot = lambda new: None
        res = eng.set_qq_config({
            "app_id": "app_123",
            "button_template_id": "tpl_x", "enable_buttons": False,
            "owner_openids": "owner1,owner2",
            "notify_sim": "protection,digest",
            "daily_report_hour": 9,
            "confirm_ttl_sec": 30,
        })
        self.assertTrue(res["ok"])
        cfg = eng.cfg.qq
        self.assertEqual(cfg.button_template_id, "tpl_x")
        self.assertFalse(cfg.enable_buttons)
        self.assertEqual(cfg.owner_openids, "owner1,owner2")
        self.assertEqual(cfg.notify_sim, "protection,digest")
        self.assertEqual(cfg.daily_report_hour, 9)
        self.assertEqual(cfg.confirm_ttl_sec, 30)
        # state 持久化包含新字段
        self.assertEqual(eng.state["qq"]["button_template_id"], "tpl_x")
        self.assertEqual(eng.state["qq"]["daily_report_hour"], 9)

    def test_h2_sim_notify_alias(self):
        os.environ["QQ_APP_SECRET"] = "s3cret"
        eng = _engine()
        eng.cfg.qq.enabled = True
        eng.cfg.qq.app_id = "app_123"
        eng._reload_qq_hot = lambda new: None
        eng.set_qq_config({"sim_notify_mode": "all"})
        self.assertEqual(eng.cfg.qq.notify_sim, "all")

    def test_h3_triggers_hot_reload(self):
        os.environ["QQ_APP_SECRET"] = "s3cret"
        eng = _engine()
        eng.cfg.qq.enabled = True
        eng.cfg.qq.app_id = "app_123"
        calls = []
        eng._reload_qq_hot = lambda new: calls.append(new.app_id)
        eng.set_qq_config({"app_id": "app_123"})
        self.assertEqual(calls, ["app_123"])

    def test_h4_ws_lock_lower_port_wins(self):
        import tempfile
        import os
        app = "app_test_ws"
        lockdir = Path(tempfile.mkdtemp())
        lock = QS._WSLock.__new__(QS._WSLock)
        lock.app_id = app
        lock.api_port = 8787
        lock.lock_path = lockdir / f"qq_ws_{app}.lock"
        # 8787 先登记 → 持有
        self.assertTrue(lock.should_hold_ws())
        # 8788 同 AppID → 让位（更小端口已存在）
        lock2 = QS._WSLock.__new__(QS._WSLock)
        lock2.app_id = app
        lock2.api_port = 8788
        lock2.lock_path = lockdir / f"qq_ws_{app}.lock"
        self.assertFalse(lock2.should_hold_ws())

    def test_h5_ws_lock_single_holds(self):
        import tempfile
        app = "app_test_solo"
        lock = QS._WSLock.__new__(QS._WSLock)
        lock.app_id = app
        lock.api_port = 8788
        lock.lock_path = Path(tempfile.mkdtemp()) / f"qq_ws_{app}.lock"
        self.assertTrue(lock.should_hold_ws())

    def test_h6_no_bot_when_disabled(self):
        eng = _engine()
        eng.cfg.qq.enabled = False
        self.assertIsNone(QS.ensure_qq_bot(eng.cfg))


if __name__ == "__main__":
    unittest.main()
