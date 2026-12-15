"""python -m sim.environment_stats：直接从原始局统计入场环境，不读取压缩后的经验卡。

按实际成交的挂单分组，每局在每个维度只计一次。各维度有重叠，不能跨行相加。
无净收益字段的历史记录分开标为 result_R，避免与显式计费局混合。
"""
from __future__ import annotations
import json
from collections import defaultdict
from . import config as C
from .card_features import features


def _entry(ep):
    pending = None
    for step in ep.get('steps', []):
        decision = step.get('decision') or {}
        action = decision.get('action')
        if action == 'filled':
            return pending
        if (step.get('extra') or {}).get('applied') is False:
            continue
        if action in ('place_limit', 'place_stop'):
            pending = decision
        elif action == 'cancel':
            pending = None
    return None


def environment_stats(episodes) -> list[dict]:
    groups = defaultdict(list)
    seen = set()
    for ep in episodes:
        d = _entry(ep)
        measure = 'net_R' if ep.get('net_R') is not None else 'result_R'
        if not d or ep.get(measure) is None:
            continue
        ctx = d.get('market_context') or {}
        meta = ep.get('meta') or {}
        source = meta.get('source') or ctx.get('source') or 'simulation'
        symbol = ep.get('symbol') or ctx.get('symbol') or meta.get('symbol') or 'unknown'
        interval = meta.get('interval') or ctx.get('interval') or C.BASE_TF_LABEL
        identity = (source, symbol, ep.get('episode_id'))
        if ep.get('episode_id') and identity in seen:
            continue
        seen.add(identity)
        cycle = d.get('cycle') or ep.get('cycle') or 'unknown'
        labels = {'all': 'all', 'action': d['action'], 'side': d.get('side') or 'unknown'}
        if d.get('flow_effect'):
            labels['flow_effect'] = 'none' if d['flow_effect'] == 'none' else 'reported'
        for key, value in features(ctx).items():
            if isinstance(value, (str, bool)):
                labels[key] = str(value)
            elif key in ('flow.imbalance', 'book.obi', 'options.rr25', 'futures.oi_change_pct'):
                labels[key] = 'positive' if value > 0 else 'negative' if value < 0 else 'flat'
            elif key == 'options.hours_to_expiry':
                labels[key] = '<24h' if value < 24 else '24h-7d' if value < 168 else '>=7d'
        for name, level in labels.items():
            groups[source, symbol, interval, cycle, measure, name, level].append(ep[measure])
    return [dict(source=source, symbol=symbol, interval=interval, cycle=cycle,
                 measure=measure, dimension=name, value=level, count=len(rs),
                 win_rate=round(sum(r > 0 for r in rs) / len(rs), 6), mean_R=round(sum(rs) / len(rs), 6))
            for (source, symbol, interval, cycle, measure, name, level), rs in sorted(groups.items())]


def _episodes():
    for folder, pattern in ((C.EPISODES_DIR, 'ep_*.json'), (C.ROOT / 'episodes_live', 'live_*.json')):
        for path in sorted(folder.glob(pattern)):
            yield json.loads(path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    print(json.dumps(environment_stats(_episodes()), ensure_ascii=False, indent=2))
