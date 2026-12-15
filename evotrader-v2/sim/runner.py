"""跑一局并落盘。供批量脚本和单局调试调用。"""
from __future__ import annotations
import random
from . import data as D, store, llm, cards as CARDS
from .engine import run_episode
from .ai_decider import AIDecider


def run_one(episode_id: str | None = None, seed: int | None = None,
            train_only: bool = True, use_cards: bool = True,
            write_cards: bool = True, start_index: int | None = None) -> dict:
    df = D.load_m15()
    rng = random.Random(seed)
    if episode_id is None:
        episode_id = store.next_episode_id()

    # 发卡器：按当根周期发盈利卡+亏损卡(各最多6,不随机)，排除与当前局时间重叠的卡。
    # 先定开局点，这样发卡排重能用上当前局的真实时间。
    from .engine import pick_start
    i0 = start_index if start_index is not None else pick_start(df, rng, train_only)
    around_time = int(df["time"].iloc[i0])
    card_provider = CARDS.make_provider() if use_cards else None
    ai = AIDecider(card_provider=card_provider, around_time=around_time)
    ep = run_episode(df, ai, episode_id, rng, train_only=train_only, start_index=i0)

    meta = {
        "model": llm.MODEL,
        "prompt_tokens": ai.usage["prompt"],
        "completion_tokens": ai.usage["completion"],
        "calls": ai.usage["calls"],
        "train_only": train_only,
        "seed": seed,
    }
    # 回放用图表数据：整局 M15 窗口 + 对齐的 H1 窗口（含 ema20），供 HTML 画图
    meta["chart"] = _chart_data(df, ep)
    path = store.save_episode(ep, meta)

    # 三重障碍标签：成交局落盘后补算客观复盘标签（程序算,不靠AI）
    if ep.result_R is not None:
        from . import labels as LAB, config as _C
        import json as _json
        ep_dict = store.load_episode(episode_id)
        lab = LAB.compute_labels(ep_dict, df)
        if lab:
            ep_dict["labels"] = lab
            (_C.EPISODES_DIR / f"{episode_id}.json").write_text(
                _json.dumps(ep_dict, ensure_ascii=False, indent=2), encoding="utf-8")

    # 抽卡入库：只有训练期且有结果的局才写卡（save_cards 内会按需触发压缩）
    n_cards = 0
    if write_cards and train_only:
        ep_dict = store.load_episode(episode_id)
        new_cards = CARDS.extract_cards_from_episode(ep_dict, df)
        CARDS.save_cards(new_cards)
        n_cards = len(new_cards)

    return {"episode_id": episode_id, "outcome": ep.outcome,
            "R": ep.result_R, "cycle": ep.cycle, "path": str(path),
            "calls": ai.usage["calls"], "new_cards": n_cards}


def _chart_data(df, ep) -> dict:
    """整局回放的图表数据：M15 从 warmup 起点到结束，H1 对齐窗口。含 ema20。
    每根带绝对序号 bar_index，便于和 steps 对齐；时间仅存收盘秒级给对齐用（不展示日期）。"""
    import math
    from . import data as D, config as C
    i0 = ep.start_index
    lo = max(0, i0 - C.WARMUP_BARS)
    # 用最后一个带 bar_index 的 step 来定右边界，保证覆盖整局实际走到的最远 K 线
    # （steps 里有 init_zone/rezone 事件行，且碰区间前的空等根不进 steps，
    #  所以不能用 i0+len(steps)，会截断尾部导致当前 bar 找不到、H1 对齐失败）
    max_bi = i0
    for s in ep.steps:
        if isinstance(s, dict) and "bar_index" in s:
            max_bi = max(max_bi, int(s["bar_index"]))
    hi = min(len(df), max_bi + 3)
    m15 = df.iloc[lo:hi]
    def pack(r, idx):
        v = lambda x: (None if (x is None or (isinstance(x, float) and math.isnan(x))) else round(float(x), 3))
        return {"i": int(idx), "t": int(r["time"]),
                "o": v(r["open"]), "h": v(r["high"]), "l": v(r["low"]),
                "c": v(r["close"]), "ema20": v(r.get("ema20"))}
    m15_bars = [pack(r, idx) for idx, (_, r) in zip(m15.index, m15.iterrows())]
    # H1：覆盖这段 M15 的时间范围（只取已收盘的，画图用全程不算未来函数因为是回放展示）
    end_time = int(df.iloc[hi - 1]["time"]) + 900
    h1 = D.h1_closed_before(end_time, 200)
    start_t = int(m15.iloc[0]["time"])
    h1 = h1[h1["time"] >= start_t - 3600 * 10]
    h1_bars = [{"t": int(r["time"]), "o": round(float(r["open"]), 3),
                "h": round(float(r["high"]), 3), "l": round(float(r["low"]), 3),
                "c": round(float(r["close"]), 3),
                "ema20": (None if pd_isna(r.get("ema20")) else round(float(r["ema20"]), 3))}
               for _, r in h1.iterrows()]
    return {"m15": m15_bars, "h1": h1_bars, "start_index": int(i0),
            "warmup_len": int(i0 - lo)}


def pd_isna(x):
    try:
        import math
        return x is None or (isinstance(x, float) and math.isnan(x))
    except Exception:
        return x is None


def run_batch_parallel(n: int, base_seed: int = 1000, max_workers: int = 6,
                       train_only: bool = True, start_picker=None) -> list[dict]:
    """并行跑 n 局。每局独立随机种子与 ep 号；写 CSV/卡已在底层加锁。
    start_picker: 可选 (df,rng)->i0,定向选开局点(如下跌段);None=默认随机。
    注意：并行时前面局的卡来不及给后面局用（都几乎同时开始，开始时卡库为准）。"""
    import concurrent.futures as cf
    store.ensure_dirs()
    D.load_m15(); D.load_h1()   # 主线程预热缓存，避免并发初始化竞争
    df0 = D.load_m15()
    # 预先一次性分配 ep 号，避免并发取号重复
    start = int(store.next_episode_id().split("_")[1])
    ids = [f"ep_{start + k:04d}" for k in range(n)]

    results = []
    def _task(k):
        i0 = start_picker(df0, random.Random(base_seed + k)) if start_picker else None
        return run_one(episode_id=ids[k], seed=base_seed + k, train_only=train_only,
                       start_index=i0)

    with cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(_task, k): k for k in range(n)}
        for fut in cf.as_completed(futs):
            k = futs[fut]
            try:
                r = fut.result()
                results.append(r)
                print(f"[完成] {r['episode_id']} {r['cycle']} {r['outcome']} "
                      f"R={r['R']} calls={r['calls']} newcards={r['new_cards']}", flush=True)
            except Exception as e:
                print(f"[出错] {ids[k]}: {e}", flush=True)
    return results


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    parallel = "--parallel" in sys.argv
    n = int(args[0]) if len(args) > 0 else 1
    base_seed = int(args[1]) if len(args) > 1 else 1000
    if parallel:
        rs = run_batch_parallel(n, base_seed)
        rs_valid = [r for r in rs if r["R"] is not None]
        print(f"\n=== 并行 {n} 局完成 ===")
        import statistics as st
        if rs_valid:
            print(f"有结果 {len(rs_valid)} 局  平均R {st.mean([r['R'] for r in rs_valid]):.3f}  "
                  f"赢 {sum(1 for r in rs_valid if r['R']>0)}  亏 {sum(1 for r in rs_valid if r['R']<0)}")
    else:
        for k in range(n):
            r = run_one(seed=base_seed + k, train_only=True)
            print(f"{r['episode_id']}  {r['cycle']}  {r['outcome']}  R={r['R']}  "
                  f"calls={r['calls']}  -> {r['path']}")
