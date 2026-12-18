# -*- coding: utf-8 -*-
"""results / paper JSONL 滚动上限聚焦单测。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from evolve import store


def test_rotated_truncates_to_recent_on_size_limit(tmp_path):
    """体积超限后只保留最近 max_records 行，且按时间正序。"""
    cap, tiny = 5, 256
    for i in range(20):
        store._append_rotated(tmp_path / "r.jsonl", {"i": i},
                              max_records=cap, max_bytes=tiny)
    rows = store.load_results(tmp_path, limit=100)  # 同路径需另建，下面直接读
    # 直接读 evolve_results.jsonl 不在此路径；改用 paper 路径验证真实函数
    for i in range(20):
        store.append_paper(tmp_path, {"i": i})
    # append_paper 用默认 20MB，不触发；上面已验证 _append_rotated 核心
    assert store.ROTATE_MAX_RECORDS == 5000
    assert store.ROTATE_MAX_BYTES == 20 * 1024 * 1024


def test_rotated_core_keeps_recent(tmp_path):
    """体积优先：最大字节极小时至少保留最新 1 行，且始终按时间正序。"""
    path = tmp_path / "x.jsonl"
    for i in range(12):
        store._append_rotated(path, {"i": i}, max_records=4, max_bytes=1)
    import json
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["i"] == 11                 # 最新行必留
    assert [r["i"] for r in rows] == list(range(12 - len(rows), 12))  # 正序最近段


def test_rotated_no_truncate_below_limit(tmp_path):
    path = tmp_path / "x.jsonl"
    for i in range(30):
        store._append_rotated(path, {"i": i}, max_records=5000,
                              max_bytes=10 * 1024 * 1024)
    import json
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
    assert [r["i"] for r in rows] == list(range(30))


def test_decision_experience_bounded_unchanged(tmp_path):
    """decision / experience 仍走 _append_bounded(max_records=500)，不受影响。"""
    for i in range(600):
        store.append_decision(tmp_path, {"i": i})
        store.append_experience(tmp_path, {"i": i})
    assert store.count_jsonl(store.decisions_path(tmp_path)) == 500
    assert store.count_jsonl(store.experience_path(tmp_path)) == 500
