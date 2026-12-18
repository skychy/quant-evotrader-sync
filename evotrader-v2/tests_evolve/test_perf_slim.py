# -*- coding: utf-8 -*-
"""首屏瘦身 + 体积优先滚动 + 单条详情 聚焦单测。"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import store


def test_volume_first_truncate_recent_within_bytes(tmp_path):
    """体积超限按字节保留最近行，文件体积压回目标内（保留余量）。"""
    path = tmp_path / "x.jsonl"
    pad = "x" * 200
    # 每行约 220 字节，max_bytes=1000，KEEP_RATIO=0.8 -> 目标 800B，约留 3~4 行
    for i in range(30):
        store._append_rotated(path, {"i": i, "pad": pad},
                              max_records=5000, max_bytes=1000)
    data = path.read_bytes()
    rows = [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]
    assert len(data) <= 1000
    assert rows[-1]["i"] == 29                 # 最新行必留
    assert [r["i"] for r in rows] == list(range(29 - len(rows) + 1, 30))


def test_single_huge_row_kept_at_least_one(tmp_path):
    """单行本身超过目标字节时至少保留最新 1 行，不把文件清空。"""
    path = tmp_path / "x.jsonl"
    store._append_rotated(path, {"pad": "y" * 5000}, max_records=5000, max_bytes=100)
    rows = [x for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 1
    assert json.loads(rows[0])["pad"] == "y" * 5000


def test_slim_result_strips_bullet_keeps_render_fields(tmp_path):
    full = {
        "generation": 42, "ts": 111, "mode": "paper", "llm_provider": "primary",
        "population_diversity": {"unique": 0.5},
        "individuals": [{"name": "a"}] * 20,
        "champion": {
            "name": "ema", "fitness": 1.2,
            "gene": {"name": "ema", "meta": {"origin": "seed"}, "entry": {"params": {}}},
            "metrics": {"avg_return_pct": 2.5, "win_rate_pct": 55.0,
                        "max_dd_pct": 8.0, "trades": 30,
                        "recent_trades": [{"pnl": 1}] * 40},
            "valid": {"fitness": 0.3, "metrics": {"recent_trades": [{"pnl": 2}] * 40}},
        },
    }
    slim = store.slim_result(full)
    assert slim["generation"] == 42
    assert slim["llm_provider"] == "primary"
    assert slim["champion"]["name"] == "ema"
    assert slim["champion"]["fitness"] == 1.2
    assert slim["champion"]["metrics"]["trades"] == 30
    assert slim["champion"]["valid"]["fitness"] == 0.3
    assert slim["champion"]["gene"]["meta"]["origin"] == "seed"
    assert "recent_trades" not in slim["champion"]["metrics"]
    assert "individuals" not in slim
    assert "population_diversity" not in slim
    assert len(json.dumps(slim)) < len(json.dumps(full)) / 5


def test_find_result_by_generation(tmp_path):
    for gen in (10, 20, 30):
        store.append_result(tmp_path, {"generation": gen, "champion": {"name": str(gen)}})
    assert store.find_result(tmp_path, 20)["champion"]["name"] == "20"
    assert store.find_result(tmp_path, 99) is None


def test_results_view_slim_and_detail(monkeypatch, tmp_path):
    from evolve import engine as E
    rec = {"generation": 7, "ts": 1, "llm_provider": "primary",
           "champion": {"name": "ema", "fitness": 1.0,
                        "gene": {"name": "ema", "meta": {"origin": "seed"}},
                        "metrics": {"trades": 5, "recent_trades": [{"pnl": 1}] * 30},
                        "valid": {"fitness": 0.2}}}
    store.append_result(tmp_path, rec)
    eng = object.__new__(E.EvolutionEngine)
    eng.workdir = tmp_path
    slim_view = eng.results_view(limit=10)
    assert slim_view["detail"] is False
    assert "recent_trades" not in json.dumps(slim_view)
    detail_view = eng.results_view(limit=10, detail=True, generation=7)
    assert detail_view["detail"] is True
    assert len(detail_view["result"]["champion"]["metrics"]["recent_trades"]) == 30
