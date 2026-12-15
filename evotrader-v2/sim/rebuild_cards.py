"""用已有的回测局 episodes/ep_*.json，按当前的经验卡格式重新抽卡。不调用 AI，不花钱。

    python -m sim.rebuild_cards            # 只统计，不写
    python -m sim.rebuild_cards --write    # 写入 knowledge/cards（卡库必须是空的）
    python -m sim.rebuild_cards --write --force   # 卡库不空也覆盖（先自己备份）

每个周期、盈利/亏损各留 COMPRESS_KEEP 张；多出来的按 |R| 从大到小留（和压缩失败时的兜底一样）。
"""
from __future__ import annotations
import glob
import json
import sys

from . import config as C, data as D, cards as K


def main(write: bool, force: bool):
    df = D.load_m15()
    all_cards: list[dict] = []
    files = sorted(glob.glob(str(C.EPISODES_DIR / "ep_*.json")))
    for p in files:
        ep = json.loads(open(p, encoding="utf-8").read())
        all_cards.extend(K.extract_cards_from_episode(ep, df))
    print(f"回测局 {len(files)} 个，抽出卡 {len(all_cards)} 张")

    by_cycle: dict[str, list] = {}
    for c in all_cards:
        by_cycle.setdefault(c["cycle"], []).append(c)
    final: dict[str, list] = {}
    for cyc in C.CYCLES:
        wins, losses, _ = K._split_win_loss(by_cycle.get(cyc, []))
        kw, _, _ = K._fallback_keep(wins, C.COMPRESS_KEEP)
        kl, _, _ = K._fallback_keep(losses, C.COMPRESS_KEEP)
        final[cyc] = kw + kl
        print(f"  {cyc}: 盈利 {len(wins)}→{len(kw)}  亏损 {len(losses)}→{len(kl)}")
    total = sum(len(v) for v in final.values())
    print(f"最终写入 {total} 张")
    if not write:
        print("（只统计。加 --write 才会写入）")
        return
    if not force:
        busy = [K._card_file(c) for c in C.CYCLES if K._card_file(c).exists()
                and K._card_file(c).stat().st_size > 0]
        if busy:
            print("卡库不是空的，已停止：", [b.name for b in busy], "（要覆盖请加 --force，并先备份）")
            return
    with K._cards_lock:
        for cyc, cs in final.items():
            if cs:
                K._write(K._card_file(cyc), cs)
    print("已写入 knowledge/cards")


if __name__ == "__main__":
    main("--write" in sys.argv, "--force" in sys.argv)
