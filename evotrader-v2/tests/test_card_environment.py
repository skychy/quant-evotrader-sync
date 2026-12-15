from copy import deepcopy
import pandas as pd
from sim import cards as K
from sim.card_features import features, similarity
from sim.environment_stats import environment_stats


CYCLE = '震荡区间'
CTX = {'symbol': 'BTCUSDT', 'flow': {'imbalance': .65, 'delta': 32},
       'profile': {'location': 'above_vah'}, 'events': ['breakout'],
       'options': {'expiries': [{'atm_iv': .4, 'rr25': -.08, 'hours_to_expiry': 12}]},
       'book': {'quality': 'live', 'obi': .3}}


def episode():
    return {'episode_id': 'a', 'cycle': CYCLE, 'real_time_start': 1000,
            'gross_R': 2, 'cost_R': .1, 'net_R': 1.9, 'result_R': 1.9,
            'steps': [
                {'bar_index': 0, 'decision': {'action': 'place_limit'}, 'extra': {'applied': False}},
                {'bar_index': 1, 'decision': {'action': 'place_stop', 'side': 'buy',
                  'flow_effect': '等待确认', 'market_context': deepcopy(CTX)},
                 'extra': {'counterfactual': {'delta_R': 1.5}}},
                {'bar_index': 2, 'decision': {'action': 'filled'}},
                {'bar_index': 3, 'decision': {'action': 'modify'},
                 'extra': {'counterfactual': {'delta_R': -.3}}}]}


def test_extract_and_render(monkeypatch):
    monkeypatch.setattr(K.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    df = pd.DataFrame({'time': [1000, 1900, 2800, 3700], 'open': 3, 'high': 4, 'low': 2, 'close': 3})
    ep = episode()
    cards = K.extract_cards_from_episode(ep, df)
    ep['steps'][1]['decision']['market_context'].clear()
    entry, modify = cards
    assert entry['market_context'] == CTX and entry['flow_effect'] == '等待确认'
    assert entry['result']['net_R'] == 1.9 and entry['result']['cost_R'] == .1
    assert modify['counterfactual']['delta_R'] == -.3 and not modify['market_context']
    assert K._split_win_loss(cards) == ([entry], [modify], [])
    assert entry['credit_R'] == 1.5 and modify['credit_R'] == -.3
    monkeypatch.setattr(K, 'load_cards', lambda _: cards)
    text = K.make_provider()(CYCLE, None, CTX)
    assert '等待确认' in text and 'above_vah' in text and '-0.3R' in text
    assert '动作恶化' in text and '动作改善' in text


def test_cancel_without_actual_fill_and_legacy_fallback(monkeypatch):
    monkeypatch.setattr(K.D, 'h1_closed_before', lambda *args: pd.DataFrame())
    df = pd.DataFrame({'time': [1000, 1900], 'open': 3, 'high': 4, 'low': 2, 'close': 3})
    ep = {'episode_id': 'cancel', 'cycle': CYCLE, 'result_R': None, 'steps': [
        {'bar_index': 0, 'decision': {'action': 'cancel'}, 'extra': {'applied': True,
         'counterfactual': {'action_R': 0, 'hold_R': -1, 'delta_R': 1, 'bars': 1},
         'reaction': {'through': 2800, 'next_high_change': 1, 'next_low_change': -1, 'next_close_change': 0}}}]}
    card, = K.extract_cards_from_episode(ep, df)
    assert card['result']['R'] is None and card['credit_R'] == 1
    assert card['meta']['end_time'] == 2800
    old = dict(card, fmt=2, result={'R': 5, 'outcome': '止盈'}, counterfactual=None)
    neutral = dict(old, fmt=4, counterfactual={'delta_R': 0})
    unknown = dict(old, fmt=4)
    monkeypatch.setattr(K, 'load_cards', lambda _: [old, neutral, unknown, card])
    assert K.pick_cards(CYCLE, 2800) == []
    assert K.pick_cards(CYCLE, 2801) == [card, old]
    text = K.pick_cards_text(CYCLE, 2801)
    assert '动作贡献未知' in text and '无成交收益' in text and '下一根' in text


def test_ranking_legacy_and_time_guards(monkeypatch):
    monkeypatch.setattr(K.C, 'CARDS_PER_SIDE', 1)
    now = 1_700_000_000
    def card(r, ctx, end=now-500000):
        return {'meta': {'real_time_start': end-2000, 'end_time': end}, 'result': {'R': r}, 'market_context': ctx}
    old = card(15, {})
    del old['market_context']
    near, loss = card(1, CTX), card(-1, CTX)
    pool = [old, card(2, {'flow': {'imbalance': -.9}}), card(3, dict(CTX, symbol='ETHUSDT')),
            card(4, CTX, now+500000), card(5, CTX, now-1), near, loss]
    monkeypatch.setattr(K, 'load_cards', lambda _: pool)
    # 时间窗排除已关闭：刚结束的卡也参与排序；结束时间在未来的卡仍然不发。
    picked = K.pick_cards(CYCLE, now, CTX)
    assert picked == [card(5, CTX, now-1), loss]
    assert card(4, CTX, now+500000) not in picked
    assert K.pick_cards(CYCLE, now) == [old, loss]
    assert similarity(features(CTX), features(CTX)) == 1
    assert not features({'book': {'quality': 'stale', 'obi': 1}, 'flow': {'available': False, 'delta': 1}})


def test_raw_episode_stats_deduplicate_and_use_filled_entry():
    a, b = episode(), episode()
    b.update(episode_id='b', result_R=-1, net_R=-1)
    b['steps'][:0] = [{'decision': {'action': 'place_limit'}}, {'decision': {'action': 'cancel'}}]
    stats = environment_stats([a, b, a, dict(a, episode_id='c', steps=[])])
    assert all(row['count'] == 2 and row['win_rate'] == .5 and row['mean_R'] == .45 for row in stats)
    assert ('profile.location', 'above_vah') in {(r['dimension'], r['value']) for r in stats}
    assert ('options.rr25', 'negative') in {(r['dimension'], r['value']) for r in stats}
