"""实时模拟局的本地检查点。只序列化数据，不保存客户端、回调或凭据。"""
import gzip
import json
import os
import re
from dataclasses import asdict

import pandas as pd

from sim.engine import Episode, EpisodeState, ExecutionCosts, Order, Position, ZonePlan


FIELDS = ('episode_id', 'done', 'skip_events', 'skip_count', 'skip_left', 'active',
          'i0', 'step', 'rezone_count', 'engaged', 'atr', 'upper_band', 'lower_band', '_bars')


def write(path, data):
    raw = json.dumps(data, ensure_ascii=False, default=lambda x: x.item()).encode('utf-8')
    if path.suffix == '.gz':
        raw = gzip.compress(raw, compresslevel=1)
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('wb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def snapshot(engine):
    r = engine.runner
    end = engine.queue[0] if engine.queue else len(engine.m15)
    # 只保存已消费的主图，未处理的收盘线重启后从行情源重新取。
    frame = engine.m15.iloc[:end]
    indices = {id(step): n for n, step in enumerate(r.ep.steps)} if r.ep else {}
    return dict(version=1, market=[engine.source, engine.symbol, engine.interval],
                frame=frame.to_dict('list'), cursor=int(frame.time.iloc[-1]),
                order_window=engine._order_window, last_action=engine._last_action_time,
                ai={k: getattr(engine.ai, k) for k in ('around_time', 'last_cycle', 'usage')},
                runner={k: getattr(r, k) for k in FIELDS}, costs=asdict(r.costs),
                plan=asdict(r.plan), state=asdict(r.state), ep=asdict(r.ep) if r.ep else None,
                reviews=[[offset, indices[id(step)], asdict(before), asdict(after)]
                         for offset, step, before, after in r._reviews])


def _state(d):
    return EpisodeState(Order(**d['pending']) if d['pending'] else None,
                        Position(**d['position']) if d['position'] else None, d['risk'])


def restore(engine, path, fresh):
    with gzip.open(path, 'rt', encoding='utf-8') as f:
        data = json.load(f)
    if data['version'] != 1 or data['market'] != [engine.source, engine.symbol, engine.interval]:
        raise ValueError('存档与当前数据源、品种或周期不匹配，已保留原存档')
    old = pd.DataFrame(data['frame'])
    cursor = data['cursor']
    ident = engine.instance_id
    prefix = 'live_' if ident == 'default' else f'live_{ident}_'
    episode_id = data['runner']['episode_id']
    valid_id = re.fullmatch(prefix + r'\d+', episode_id)
    if ident == 'm1':  # 首次从单市场迁入时可接续未完成的旧局
        valid_id = valid_id or re.fullmatch(r'live_\d+', episode_id)
    if int(old.time.iloc[-1]) != cursor or not valid_id:
        raise ValueError('模拟局存档校验失败')
    if not fresh.time.is_monotonic_increasing or not fresh.time.is_unique:
        raise ValueError('行情时间重复或乱序')
    newer = fresh[fresh.time > cursor]
    if not data['runner']['done']:
        if int(fresh.time.iloc[-1]) < cursor or (cursor not in fresh.time.values and
                int(fresh.time.iloc[0]) != cursor + engine.tf_sec):
            raise ValueError('停机期间的行情未覆盖上次收盘，已保护原局，不能跳过缺失行情')
        if engine.source in ('binance', 'binance_spot') and any(
                int(t) != cursor + i * engine.tf_sec for i, t in enumerate(newer.time, 1)):
            raise ValueError('停机期间币安行情不连续，已保护原局')
    merged = pd.concat([old, newer], ignore_index=True)
    engine._prepare_ai(old, len(old) - 1)
    r = engine.runner
    for k in FIELDS:
        setattr(r, k, data['runner'][k])
    r.state, r.plan = _state(data['state']), ZonePlan(**data['plan'])
    r.costs = ExecutionCosts(**data['costs'])
    r.ep = Episode(**data['ep']) if data['ep'] else None
    if r.ep and r.ep.episode_id != r.episode_id:
        raise ValueError('模拟局编号不一致')
    r._reviews = [(offset, r.ep.steps[n], _state(before), _state(after))
                  for offset, n, before, after in data['reviews']]
    for k in ('around_time', 'last_cycle', 'usage'):
        setattr(engine.ai, k, data['ai'][k])
    if r.ep:
        engine.ai.last_trace = next((s['extra']['trace'] for s in reversed(r.ep.steps)
                                     if (s.get('extra') or {}).get('trace')), None)
    engine._order_window, engine._last_action_time = data['order_window'], data['last_action']
    engine.queue.clear()
    engine.queue.extend(range(len(old), len(merged)))
    engine._offline_end = len(merged) - 1
    return merged
