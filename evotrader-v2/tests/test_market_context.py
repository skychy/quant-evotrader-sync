from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from microstructure import storage, context
from sim import ai_decider, card_features


def test_replay_decision_and_retrieval(tmp_path, monkeypatch):
    monkeypatch.setenv('TRADER_SNAPSHOT_DB', str(tmp_path / 'snapshot.db'))
    monkeypatch.setenv('TRADER_REPLAY_SOURCE', 'binance_spot')
    monkeypatch.setenv('TRADER_REPLAY_SYMBOL', 'BTCUSDT')
    market = ('binance_spot', 'BTCUSDT', '15m')
    storage.save(*market, 899000, {
        'flow': {'available': True, 'text': '主动成交差', 'delta': 2},
        'book': {'quality': 'live', 'text': '实时深度', 'events': ['candidate']},
        'profile': {'text': '历史价值区', 'event': 'reject_above'},
        'options': {'text': '期权波动', 'options': {'expiries': [{'rr25': -.03}]},
                    'futures': {'oi_change_pct': 2}}})
    storage.save(*market, 900001, {'flow': {'text': '未来数据'}})
    seen = []
    def provider(cycle, around_time, market_context=None):
        seen.append(card_features.features(market_context))
    ai = ai_decider.AIDecider(card_provider=provider)
    monkeypatch.setattr(ai_decider.P, 'state_to_text', lambda s: '')
    monkeypatch.setattr(ai_decider.P, 'build_decide_prompt', lambda *a, **kw: ('', kw['extra']))
    ai._chat = Mock(return_value=('{"action":"hold","flow_effect":"等待"}', {}))
    frame = pd.DataFrame([{'time': 0, 'atr': 1}])
    action = ai.decide(frame, SimpleNamespace(position=True))
    assert action.flow_effect == '等待'
    assert action.market_context['events'] == ['candidate', 'reject_above']
    assert seen[0]['options.rr25'] == -.03 and seen[0]['futures.oi_change_pct'] == 2
    assert '持仓依据' in ai.last_trace['user'] and '实时深度' in ai.last_trace['user']
    assert '未来数据' not in ai.last_trace['user']
    plan = context.describe(action.market_context, 'plan')
    assert '期权波动' in plan and '实时深度' not in plan
    assert 'book' not in context.at_close(*market, 900000, 900, flow=False)
    assert 'profile' not in context.at_close(*market, 900000, 900, heat=False)


def test_stale_fast_signals_are_not_used(monkeypatch):
    monkeypatch.setattr(context.replay, 'lookup', lambda *a: {
        'available_ms': 800000, 'book': {'quality': 'live'},
        'options': {'observed_at_ms': 500000}, 'flow': {'interval': '1m', 'as_of': 600},
        'profile': {'text': 'VP'}})
    out = context.at_close('binance', 'BTCUSDT', '15m', 900000, 900)
    assert not {'book', 'flow', 'options'}.intersection(out)
    assert out['profile']['text'] == 'VP'
