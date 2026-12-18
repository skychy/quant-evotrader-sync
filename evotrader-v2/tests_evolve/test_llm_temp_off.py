# -*- coding: utf-8 -*-
"""零 LLM 临时开关 .llm_temp_off 聚焦单测。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve.engine import EvolutionEngine


def _make_engine(tmp_path, *, off: bool):
    if off:
        (tmp_path / ".llm_temp_off").write_text("", encoding="utf-8")
    cfg = type("C", (), {})()
    # 用最小可用配置构造：仅验证 __init__ 中开关钩子对 llm.enabled 的作用
    from evolve import config as C
    real = C.EvolveCfg()
    real.llm.base_url = "http://192.168.1.11:8080/v1"
    real.llm.model = "Qwen3:14B"
    real.llm.enabled = True
    eng = EvolutionEngine(tmp_path, real)
    return eng


def test_temp_off_disables_llm(tmp_path):
    eng = _make_engine(tmp_path, off=True)
    assert eng.cfg.llm.enabled is False
    assert eng._llm_client is None
    assert eng._advisor is None
    assert eng._metric_guided_enabled() is True


def test_no_switch_keeps_llm_config(tmp_path):
    eng = _make_engine(tmp_path, off=False)
    # 无个人中心配置时沿用本地 LLMCfg（enabled 保持 True；客户端可能因无 key 未构建）
    assert eng.cfg.llm.enabled is True
