"""完整记录落盘：每局一个 JSON + episodes.csv 追加一行汇总。

JSON 存尽可能完整的一局（每步决策、理由、状态、区间、结果），方便复盘找问题。
CSV 只存一行汇总，方便批量统计。
两者都是纯文本，容易搬迁。
"""
from __future__ import annotations
import csv
import dataclasses
import datetime as dt
import json
import threading
from pathlib import Path
from . import config as C
from .engine import Episode

_csv_lock = threading.Lock()


def ensure_dirs():
    C.EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    C.CARDS_DIR.mkdir(parents=True, exist_ok=True)


def _episode_to_dict(ep: Episode) -> dict:
    d = dataclasses.asdict(ep)
    # real_time_start 转一个只给人看的可读时间（UTC），不参与模型输入
    try:
        d["real_time_readable"] = dt.datetime.fromtimestamp(
            ep.real_time_start, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        d["real_time_readable"] = ""
    return d


def save_episode(ep: Episode, extra_meta: dict | None = None) -> Path:
    """写 episodes/ep_XXXX.json，返回路径。"""
    ensure_dirs()
    d = _episode_to_dict(ep)
    if extra_meta:
        d["meta"] = extra_meta
    path = C.EPISODES_DIR / f"{ep.episode_id}.json"
    path.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    append_csv(ep, extra_meta)
    return path


CSV_FIELDS = ["episode_id", "real_time_start", "real_time_readable",
              "cycle", "upper", "lower", "atr", "outcome", "result_R",
              "n_steps", "n_orders", "n_fills", "model", "prompt_tokens",
              "completion_tokens", "calls"]


def append_csv(ep: Episode, extra_meta: dict | None = None):
    extra_meta = extra_meta or {}
    row = {
        "episode_id": ep.episode_id,
        "real_time_start": ep.real_time_start,
        "real_time_readable": dt.datetime.fromtimestamp(
            ep.real_time_start, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if ep.real_time_start else "",
        "cycle": ep.cycle,
        "upper": round(ep.upper, 3),
        "lower": round(ep.lower, 3),
        "atr": round(ep.atr, 3),
        "outcome": ep.outcome,
        "result_R": "" if ep.result_R is None else round(ep.result_R, 4),
        "n_steps": len(ep.steps),
        "n_orders": sum(1 for s in ep.steps if "decision" in s and s["decision"]["action"] in ("place_stop", "place_limit")),
        "n_fills": sum(1 for s in ep.steps if "decision" in s and s["decision"]["action"] == "filled"),
        "model": extra_meta.get("model", ""),
        "prompt_tokens": extra_meta.get("prompt_tokens", ""),
        "completion_tokens": extra_meta.get("completion_tokens", ""),
        "calls": extra_meta.get("calls", ""),
    }
    new_file = not C.EPISODES_CSV.exists()
    with _csv_lock:
        new_file = not C.EPISODES_CSV.exists()
        with C.EPISODES_CSV.open("a", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new_file:
                w.writeheader()
            w.writerow(row)


def load_episode(episode_id: str) -> dict:
    path = C.EPISODES_DIR / f"{episode_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def next_episode_id() -> str:
    """扫 episodes 目录，给出下一个连号 ep_XXXX。"""
    ensure_dirs()
    nums = []
    for p in C.EPISODES_DIR.glob("ep_*.json"):
        try:
            nums.append(int(p.stem.split("_")[1]))
        except (IndexError, ValueError):
            pass
    nxt = (max(nums) + 1) if nums else 1
    return f"ep_{nxt:04d}"
