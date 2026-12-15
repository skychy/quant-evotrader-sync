"""离线合约及期权测试，不访问币安或用户数据。"""
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from microstructure import options as opt
from web import orderflow as flow


@pytest.fixture
def market(monkeypatch, tmp_path):
    state = {'now': 1800000000, 'size': 10, 'calls': []}
    monkeypatch.setattr(flow, '_CACHE', {})
    monkeypatch.setattr(flow, '_HISTORY', tmp_path/'oi.db')
    monkeypatch.setattr(flow, 'time', SimpleNamespace(time=lambda: state['now']))
    expiries = ['290101', '290202', '290303', '290404']

    def fake(path, **params):
        state['calls'].append(path)
        endpoint = path.split('/')[-1]
        if endpoint == 'exchangeInfo':
            return {'optionSymbols': [{'symbol': f'BTC-{e}-100-C'} for e in expiries]}
        if endpoint == 'index':
            return {'indexPrice': '101'}
        if endpoint == 'mark':
            return [{'symbol': f'BTC-{e}-100-{s}', 'delta': d, 'markIV': iv, 'gamma': '.01'}
                    for e in expiries for s, d, iv in [('C', .25, .3), ('P', -.25, .4)]]
        if endpoint == 'openInterest':
            e = params['expiration']
            k = 100 if e == expiries[0] else 120
            return [{'symbol': f'BTC-{e}-{k}-{s}', 'sumOpenInterest': v, 'sumOpenInterestUsd': v*100,
                     'timestamp': state['now']*1000} for s, v in [('C', state['size']), ('P', 5)]]
        if endpoint == 'openInterestHist':
            return [{'sumOpenInterest': 110, 'timestamp': 2}, {'sumOpenInterest': 100, 'timestamp': 1}]
        if endpoint == 'globalLongShortAccountRatio':
            return [{'longShortRatio': '1.4', 'timestamp': 2}]
        return [{'buySellRatio': '1.6', 'timestamp': 2}]
    monkeypatch.setattr(flow, '_get', fake)
    return state


def test_expiry_isolation_and_cache(market):
    result = flow.snapshot_data('btcusdt', '1m')
    json.dumps(result, allow_nan=False)
    assert result['period'] == '15m'
    assert result['futures']['oi_change_pct'] == pytest.approx(10)
    assert '全市场账户多空比' in result['text'] and '散户' not in result['text']
    terms = result['options']['expiries']
    assert [x['max_pain'] for x in terms] == [100, 120, 120]
    first = terms[0]
    assert first['call_oi_usd'] == 1000 and first['pcr_oi'] == .5
    assert first['atm_iv'] == pytest.approx(.35)
    assert first['rr25'] == pytest.approx(-.1)
    assert first['gross_gamma_by_strike']['100.0'] == pytest.approx(.15)
    assert first['net_gex'] is None
    terms.clear()
    assert flow.snapshot('BTCUSDT', '1m') == result['text']
    assert len(flow.snapshot_data('BTCUSDT', '1m')['options']['expiries']) == 3
    assert market['calls'].count('/eapi/v1/openInterest') == 3


def test_history(market):
    previous = flow.snapshot_data('BTCUSDT', '15m')
    market['now'] += 100
    market['size'] = 13
    result = flow.snapshot_data('BTCUSDT', '15m')
    first = result['options']['expiries'][0]
    assert first['previous_observed_at_ms'] == previous['observed_at_ms']
    assert first['contracts']['BTC-290101-100-C']['oi_change'] == 3
    with closing(sqlite3.connect(flow._HISTORY)) as db:
        assert db.execute('SELECT COUNT(*) FROM oi').fetchone()[0] == 8


def test_missing(market, monkeypatch):
    assert flow.snapshot('XAUTUSDT', '15m') == ''
    assert not market['calls']
    monkeypatch.setattr(flow, '_get', lambda *a, **kw: [{'sumOpenInterest': 'nan'}, None])
    result = flow.snapshot_data('BTCUSDT', '1h')
    assert result['text'] == '' and 'options.expiries' in result['missing']
    json.dumps(result, allow_nan=False)


def test_interpolation_and_absent_quotes():
    assert opt._iv25([(.2, .2), (.3, .4)]) == pytest.approx(.3)
    assert opt._iv25([(.4, .4)]) is None
    term = opt.profile('BTC', '290101', 10, 1, 99, [{'symbol': 'BTC-290101-100-C',
                       'sumOpenInterest': 5}], None)
    assert term['gamma_missing_count'] == 1
    assert term['atm_iv'] is term['rr25'] is term['pcr_oi'] is term['max_pain'] is None
    assert opt.max_pain({90: 5, 100: 2}, {100: 10, 110: 2}) == 100
