"""只向模型提供当时可见的摘要；完整观测留给经验卡和审计。"""
from __future__ import annotations

from . import replay


def at_close(source, symbol, interval, cutoff_ms, period_s, *, flow=True, heat=True):
    if not (flow or heat):
        return {}
    snap = replay.lookup(source, symbol, interval, cutoff_ms)
    if not snap:
        return {}
    age = cutoff_ms - snap['available_ms']
    if not 0 <= age <= period_s * 1000:
        return {}
    out = dict(source=source, symbol=symbol, interval=interval,
               available_ms=snap['available_ms'], age_s=age // 1000)
    live_age = cutoff_ms - snap.get('live_available_ms', snap['available_ms'])
    if heat and snap.get('profile') and ('live_available_ms' not in snap or live_age <= 180000):
        out['profile'] = snap['profile']
    if flow:
        trades = snap.get('flow') or {}
        age_flow = cutoff_ms - trades.get('as_of', cutoff_ms / 1000) * 1000
        if trades and 0 <= age_flow <= (120000 if trades.get('interval') == '1m' else period_s * 1000):
            out['flow'] = trades
        derivatives = snap.get('options') or {}
        observed = derivatives.get('observed_at_ms', cutoff_ms - live_age)
        if derivatives and 0 <= cutoff_ms - observed <= 180000:
            out['options'] = derivatives
        book = snap.get('book') or {}
        book_age = cutoff_ms - book.get('timestamp', (cutoff_ms - live_age) / 1000) * 1000
        if 0 <= book_age <= 90000 and book.get('quality') == 'live':
            out['book'] = book
    out['events'] = [event for key in ('flow', 'book', 'profile')
                     for event in out.get(key, {}).get('events', [])]
    event = out.get('profile', {}).get('event')
    if event and event != 'none':
        out['events'].append(event)
    return out


def describe(data, phase):
    if not data:
        return ''
    parts = []
    order = ('options', 'profile') if phase == 'plan' else ('flow', 'book', 'profile', 'options')
    for key in order:
        item = data.get(key) or {}
        text = item.get('text', '')
        if not text:
            continue
        if key == 'options':
            if phase != 'plan':
                text = '；'.join(text.split('；')[:6])
            text = '合约/期权参考，非现货订单流：' + text
        parts.append(text)
    if not parts:
        return ''
    purpose = {'plan': '规划关键区域与波动风险，不按期权墙定方向。',
               'decide': '检查突破、回踩与挂单依据是否仍成立。',
               'manage': '检查持仓依据、反向压力与价格推进是否衰减，不放宽风险限制。'}
    parts.insert(0, f"{data['source']}，快照距决策 {data['age_s']} 秒。" + purpose[phase])
    parts.append('PA为主；缺失不等于零，相关指标不要重复计票；吸收仅是候选，OI不代表方向。')
    return '\n'.join(parts)
