# -*- coding: utf-8 -*-
"""状态与结果持久化。

workdir/
  evolve_state.json       当前模式、代际、冠军、种群快照（原子写）
  evolve_results.jsonl    每代结果追加一行（只追加，不覆盖）
  paper_ledger.jsonl      纸面推演成交记录（paper 模式）
  decision_cards.jsonl    AI 最近决策卡（每代一张，有上限）
  experience_cards.jsonl  经验卡库（自动生成，可标记）
  experience_marks.json   经验卡标记（有用/忽略/星标）
  klines/*.json           行情缓存（按 provider 命名空间隔离）
  .env                    LLM 密钥等（不在 JSON 中保存明文）
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

_lock = threading.Lock()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def state_path(workdir: Path) -> Path:
    return Path(workdir) / "evolve_state.json"


def results_path(workdir: Path) -> Path:
    return Path(workdir) / "evolve_results.jsonl"


def paper_path(workdir: Path) -> Path:
    return Path(workdir) / "paper_ledger.jsonl"


def decisions_path(workdir: Path) -> Path:
    return Path(workdir) / "decision_cards.jsonl"


def experience_path(workdir: Path) -> Path:
    return Path(workdir) / "experience_cards.jsonl"


def marks_path(workdir: Path) -> Path:
    return Path(workdir) / "experience_marks.json"


def load_state(workdir: Path) -> dict:
    path = state_path(workdir)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(workdir: Path, state: dict) -> None:
    with _lock:
        doc = dict(state)
        doc["updated_at"] = int(time.time())
        _atomic_write(state_path(workdir), json.dumps(doc, ensure_ascii=False, indent=2))


# ── 持续追加型 JSONL 的滚动上限 ──
# evolve_results.jsonl / paper_ledger.jsonl 历史上纯追加无上限（曾到 132MB/19899 行）。
# 用 stat 做体积快检：平时 O(1) 追加，只有超过 MAX_BYTES 才读盘原子重写，
# 只保留最近 MAX_RECORDS 行。避免每代都读全文件拖慢写入。
ROTATE_MAX_RECORDS = 5000
ROTATE_MAX_BYTES = 20 * 1024 * 1024   # 20 MiB
ROTATE_KEEP_RATIO = 0.8   # 体积截断保留目标占比，留余量避免写满后立刻再次触发


def _append_rotated(path: Path, record: dict,
                    max_records: int = ROTATE_MAX_RECORDS,
                    max_bytes: int = ROTATE_MAX_BYTES) -> None:
    """追加一行；体积超限时按「体积优先」原子截断。

    截断策略：从最新行往回累加字节，只保留累计字节 <= max_bytes*KEEP_RATIO
    的最近若干行，且不超过 max_records 上限。体积硬上限真正生效（不再出现
    5000 行 ≈ 66MB 的体积超标）。单行本身超过目标时至少保留最新 1 行。
    """
    line = json.dumps(record, ensure_ascii=False)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        # 体积快检：未超限直接返回，不读全文件
        try:
            if path.stat().st_size <= max_bytes:
                return
        except OSError:
            return
        # 超限：原子重写，体积优先保留最近行（空行/损坏行一并丢弃）
        try:
            lines = [x for x in path.read_text(encoding="utf-8").splitlines()
                     if x.strip()]
        except OSError:
            return
        cap = max(1, int(max_records or ROTATE_MAX_RECORDS))
        target = max(1, int(max_bytes * ROTATE_KEEP_RATIO))
        kept: list[str] = []
        total = 0
        for row in reversed(lines):
            size = len(row.encode("utf-8")) + 1  # + 换行符
            if kept and total + size > target:
                break
            kept.append(row)
            total += size
            if len(kept) >= cap:
                break
        kept.reverse()
        _atomic_write(path, "\n".join(kept) + "\n")


def slim_result(record: dict) -> dict:
    """首屏精简：保留前端淘汰榜渲染所需的嵌套骨架，剥掉冗余明细。

    剥掉：champion.gene 完整基因、champion.metrics.recent_trades 逐笔明细、
    individuals(20 条)、valid 明细与 population_* 等。保留 champion 的标量
    指标 + gene.meta.origin + valid.fitness + llm_provider，前端无需改动。
    完整明细走 results_view(detail=True) 或 find_result(workdir, generation)。
    """
    r = record if isinstance(record, dict) else {}
    ch = r.get("champion") if isinstance(r.get("champion"), dict) else {}
    m = ch.get("metrics") if isinstance(ch.get("metrics"), dict) else {}
    valid = ch.get("valid") if isinstance(ch.get("valid"), dict) else {}
    gene = ch.get("gene") if isinstance(ch.get("gene"), dict) else {}
    meta = gene.get("meta") if isinstance(gene.get("meta"), dict) else {}
    return {
        "generation": r.get("generation"),
        "ts": r.get("ts"),
        "mode": r.get("mode"),
        "llm_provider": r.get("llm_provider"),
        "champion": {
            "name": ch.get("name") or gene.get("name") or "",
            "fitness": ch.get("fitness"),
            "metrics": {
                "avg_return_pct": m.get("avg_return_pct"),
                "win_rate_pct": m.get("win_rate_pct"),
                "max_dd_pct": m.get("max_dd_pct"),
                "trades": m.get("trades"),
            },
            "valid": {"fitness": valid.get("fitness")},
            "gene": {"meta": {"origin": meta.get("origin") or ""}},
        },
    }


def find_result(workdir: Path, generation: int) -> dict | None:
    """倒序扫描 results.jsonl 找指定 generation 的完整记录（命中即停）。"""
    path = results_path(workdir)
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("generation") == generation:
            return rec
    return None


def append_result(workdir: Path, record: dict) -> None:
    _append_rotated(results_path(workdir), record)


def append_paper(workdir: Path, record: dict) -> None:
    _append_rotated(paper_path(workdir), record)


def load_results(workdir: Path, limit: int = 50) -> list[dict]:
    path = results_path(workdir)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines[-max(1, limit):]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def load_paper(workdir: Path, limit: int = 100) -> list[dict]:
    path = paper_path(workdir)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines[-max(1, limit):]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _append_bounded(path: Path, record: dict, max_records: int) -> None:
    """追加一行；超过上限时整体原子重写，只保留最新 N 条。"""
    line = json.dumps(record, ensure_ascii=False)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if path.is_file():
            try:
                lines = [x for x in path.read_text(encoding="utf-8").splitlines()
                         if x.strip()]
            except OSError:
                lines = []
        lines.append(line)
        cap = max(1, int(max_records or 500))
        if len(lines) > cap:
            lines = lines[-cap:]
        _atomic_write(path, "\n".join(lines) + "\n")


def _load_jsonl(path: Path, limit: int = 50, offset: int = 0) -> list[dict]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    start = max(0, int(offset or 0))
    end = start + max(1, min(int(limit or 50), 200))
    return rows[start:end]


def count_jsonl(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        return sum(1 for x in path.read_text(encoding="utf-8").splitlines()
                   if x.strip())
    except OSError:
        return 0


def append_decision(workdir: Path, card: dict, max_records: int = 500) -> None:
    _append_bounded(decisions_path(workdir), card, max_records)


def load_decisions(workdir: Path, limit: int = 20,
                   offset: int = 0) -> list[dict]:
    return _load_jsonl(decisions_path(workdir), limit, offset)


def append_experience(workdir: Path, card: dict, max_records: int = 500) -> None:
    _append_bounded(experience_path(workdir), card, max_records)


def load_experience(workdir: Path, limit: int = 20, offset: int = 0,
                    mark: str | None = None) -> list[dict]:
    rows = _load_jsonl(experience_path(workdir), 200, 0)
    marks = load_marks(workdir)
    for row in rows:
        row["mark"] = marks.get(str(row.get("id") or ""), "")
    if mark:
        rows = [x for x in rows if x.get("mark") == mark]
    start = max(0, int(offset or 0))
    end = start + max(1, min(int(limit or 20), 100))
    return rows[start:end]


def count_experience(workdir: Path, mark: str | None = None) -> int:
    if mark:
        return sum(1 for x in load_experience(workdir, 200, 0, mark))
    return count_jsonl(experience_path(workdir))


# ---------- E5：血统字段向后兼容 ----------
# 旧版记录没有 dataset_fingerprint / seed / code_version / run_id / lineage /
# gene.parents 展开。读取方统一走此归一化，缺字段补默认值，不抛错。

_LINEAGE_KEYS = ("dataset_fingerprint", "seed", "code_version", "run_id",
                 "lineage", "parents")


def normalize_lineage(record: dict | None) -> dict:
    """给记录补齐 E5 血统字段默认值；已是新数据则原样保留。

    纯读取侧函数：不写盘、不改原对象（返回新 dict）。
    """
    if not isinstance(record, dict):
        return {}
    out = dict(record)
    # 顶层字段
    for key in ("dataset_fingerprint", "code_version", "run_id"):
        if key not in out:
            out[key] = ""
    if "seed" not in out:
        out["seed"] = None
    if "lineage" not in out:
        out["lineage"] = None
    # gene 视图里的 parents 展开（旧数据可能是纯名字列表或缺失）
    gene = out.get("gene")
    if isinstance(gene, dict):
        gv = dict(gene)
        if "parents" not in gv:
            # 旧卡片 gene 视图无 parents：补空展开列表（不编造来源）
            gv["parents"] = []
        out["gene"] = gv
    return out


def normalize_results_lineage(records: list[dict]) -> list[dict]:
    """批量归一化（load_results / load_decisions 可选用，不改主流程）。"""
    return [normalize_lineage(r) for r in records]



def load_marks(workdir: Path) -> dict[str, str]:
    path = marks_path(workdir)
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(doc, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in doc.items():
        if isinstance(value, dict):
            value = value.get("mark", "")
        if isinstance(value, str) and value in ("useful", "ignored", "star"):
            out[str(key)] = value
    return out


def save_mark(workdir: Path, card_id: str, mark: str) -> dict[str, str]:
    mark = str(mark or "")
    if mark not in ("", "useful", "ignored", "star"):
        raise ValueError("mark 只能是 useful / ignored / star / 空字符串")
    with _lock:
        marks = load_marks(workdir)
        if mark:
            marks[str(card_id)] = mark
        else:
            marks.pop(str(card_id), None)
        doc = {key: {"mark": value, "updated_at": int(time.time())}
               for key, value in marks.items()}
        _atomic_write(marks_path(workdir),
                      json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        return marks
