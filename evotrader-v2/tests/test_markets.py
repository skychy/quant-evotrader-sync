"""多路管理和 ASGI 路由测试；不启动服务、不连接行情或模型。"""
import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from sim import config as C
from web import live, markets


@pytest.fixture
def factory(tmp_path, monkeypatch):
    monkeypatch.setattr(live, 'LIVE_EP_DIR', tmp_path / 'episodes')
    monkeypatch.setattr(live, 'LIVE_CARDS_DIR', tmp_path / 'cards')
    monkeypatch.setattr(live.LiveEngine, 'start', Mock())
    monkeypatch.setattr(live.LiveEngine, 'stop', Mock())
    for attr, *_ in markets._RULES.values():
        monkeypatch.setattr(C, attr, getattr(C, attr))
    monkeypatch.setattr(live.SPOT, 'price', Mock(return_value=100))
    monkeypatch.setattr(live.F, 'price', Mock(return_value=100))
    single = tmp_path / '.live_settings.json'
    single.write_text(json.dumps(dict(source='binance_spot', symbol='BTCUSDT', interval='15m',
                                      atr_mult=.3, orderflow=False)), encoding='utf-8')
    path = tmp_path / '.multi_settings.json'
    return lambda: markets.MarketManager(path, single_settings_path=single)


def batch(symbols='BTCUSDT, ethusdt', intervals=('5m', '15m', '1h'), source='binance_spot'):
    return dict(source=source, symbols=symbols, intervals=list(intervals))


def test_migrate_checkpoint_and_restore_correct_market(factory):
    old = live.LIVE_EP_DIR / '.active.json.gz'
    old.parent.mkdir()
    live.checkpoint.write(old, {'version': 1, 'market': ['mt5', 'XAUUSD', '5m']})
    m = factory()
    assert not old.exists() and m.engines['m1']._checkpoint_path.exists()
    assert markets._target(m.engines['m1']) == ('mt5', 'XAUUSD', '5m')
    assert m.set_config({'interval': '1h'})['config']['interval'] == '1h'
    old.write_bytes(b'new single checkpoint')
    restarted = factory()
    assert restarted.read('get_config')['interval'] == '5m'
    assert old.read_bytes() == b'new single checkpoint'


def test_cartesian_limit_and_resume(factory):
    m = factory()
    assert m.active == 'm1' and not m.engines['m1'].orderflow_on and C.ATR_MULT == .3
    assert not m.remove('m1')['ok']
    m.start()
    result = m.add(batch('btcusdt， ethusdt  BTCUSDT'))
    assert result['ok'] and result['added'] == 5 and result['skipped'] == 4
    assert result['active'] == 'm2' and len(result['markets']) == 6
    assert live.LiveEngine.start.call_count == 6
    assert m.add(batch())['added'] == 0
    assert m.add(batch(source='binance'))['added'] == 6
    assert not m.add(batch('XAUUSD', ['1h'], 'mt5'))['ok']
    assert len(m.engines) == 12
    m.toggle()
    restored = factory()
    assert restored.list_markets() == m.list_markets()
    assert restored.engines['m7'].paused and not restored.engines['m1'].paused
    assert restored.remove('m7')['active'] == 'm8'
    assert restored.remove('m12')['ok']
    assert live.LiveEngine.stop.call_count == 2
    assert factory().add(batch('XAUUSD', ['1h'], 'mt5'))['active'] == 'm13'


def test_validation_and_pending_reservations(factory, monkeypatch):
    m = factory()
    for body in (None, {}, batch(''), batch('A$'), batch('BTCUSDT', []), batch('BTCUSDT', ['3m']),
                 batch('BTCUSDT', ['1h'], 'invalid'), batch('BAD!', ['5m'], 'tradingview')):
        assert not m.add(body)['ok'], body
    assert list(m.engines) == ['m1']
    assert m.add(batch('ETHUSDT', ['15m']))['ok']
    assert not m.set_config({'symbol': 'BTCUSDT', 'heat_ai': False})['ok']
    assert m.engines['m2'].heat_ai_on
    assert m.set_config({'interval': '1h'})['ok']
    assert m.set_config({'symbol': 'BTCUSDT'})['config']['interval'] == '1h'
    assert m.list_markets()['markets'][1]['symbol'] == 'BTCUSDT'
    assert m.add(batch('ETHUSDT', ['15m']))['added'] == 0  # 原市场尚未释放
    assert m.add(batch('BTCUSDT', ['1h']))['added'] == 0  # 目标已预留
    assert m.select('m1')['ok']
    assert not m.set_config({'interval': '1h'})['ok']
    assert not m.toggle('m2')['ok']
    assert not m.set_config({'symbol': 'SOLUSDT'}, 'm2')['ok']
    assert m.engines['m1'].switch_req is None
    assert not m.select('missing')['ok'] and not m.remove('missing')['ok']
    before = m.list_markets()
    monkeypatch.setattr(m, '_save', Mock(side_effect=OSError('disk full')))
    assert not m.add(batch('ETHUSDT', ['1h']))['ok']
    assert not m.remove('m1')['ok'] and not m.select('m2')['ok'] and not m.toggle()['ok']
    assert not m.set_config({'interval': '5m', 'orderflow': True, 'atr_mult': .9})['ok']
    assert not m.engines['m1'].orderflow_on and not m.engines['m1'].switch_req and C.ATR_MULT == .3
    assert m.list_markets() == before


def test_shared_settings_do_not_leak_webhook(factory, monkeypatch):
    manager = factory()
    manager.add(batch('ETHUSDT', ['1h']))
    override = Mock()
    monkeypatch.setattr(live.LLM, 'set_overrides', override)
    url = 'https://open.feishu.cn/open-apis/bot/v2/hook/abc-123'
    result = manager.set_config(dict(feishu_webhook_url=url, model={'model': 'test'},
                                     orderflow=True, heat_ai=False, cards_per_side=3,
                                     min_tp1_atr=2.5, atr_mult=.7))
    override.assert_called_once()
    assert result['ok'] and result['config']['market_id'] == 'm2'
    for mgr in (manager, factory()):
        for e in mgr.engines.values():
            assert e.feishu_webhook_url == url and e.orderflow_on and not e.heat_ai_on
            assert e.settings_path is None
        assert C.ATR_MULT == .7 and C.CARDS_PER_SIDE == 3 and C.MIN_TP1_ATR == 2.5
        assert url not in json.dumps([result, mgr.read('get_config'), mgr.list_markets()])
    assert not manager.set_config({'atr_mult': .5, 'cards_per_side': None})['ok'] and C.ATR_MULT == .7
    assert not manager.set_config({'feishu_webhook_url': 'http://example.org'})['ok']


@pytest.mark.parametrize('enabled', [False, True])
def test_http_routes_without_lifespan(factory, monkeypatch, enabled):
    m = factory()
    monkeypatch.setattr(C, 'MULTI_MARKET_ENABLED', enabled)
    monkeypatch.setattr(markets, 'MarketManager', lambda: m)
    if not enabled:
        monkeypatch.setattr(live, 'LiveEngine', lambda *args, **kwargs: m.engines['m1'])
    spec = importlib.util.spec_from_file_location('market_test_server', Path(live.__file__).with_name('server.py'))
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            for endpoint in ('state', 'config'):
                data = (await client.get('/api/' + endpoint)).json()
                assert data['multi_market'] is enabled
                assert data.get('market_id') == ('m1' if enabled else None)
            if not enabled:
                assert (await client.get('/api/markets')).status_code == 404
                assert (await client.post('/api/markets', json=batch())).status_code == 404
                return
            assert (await client.post('/api/markets', json=batch())).json()['active'] == 'm2'
            for endpoint in ('bars', 'heat', 'trace', 'state', 'config'):
                assert (await client.get('/api/' + endpoint)).json()['market_id'] == 'm2'
            for endpoint in ('toggle', 'config', 'switch'):
                result = await client.post('/api/' + endpoint, json={}, headers={'X-Market-Id': 'm1'})
                assert not result.json()['ok']
            assert (await client.post('/api/markets/m1/select')).json()['active'] == 'm1'
            assert (await client.delete('/api/markets/m1')).json()['active'] == 'm2'
    asyncio.run(run())
