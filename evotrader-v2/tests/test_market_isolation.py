"""不联网、不启动真实交易服务，验证独立模拟局和跨线程上下文。"""
import threading
from unittest.mock import Mock

import pandas as pd
import pytest

from sim import config as C, data as D
from sim.engine import BarDecision, ZonePlan
from web import live, live_checkpoint


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(live, 'LIVE_EP_DIR', tmp_path / 'episodes')
    monkeypatch.setattr(live, 'LIVE_CARDS_DIR', tmp_path / 'cards')
    for name in ('BASE_TF_SEC', 'BASE_TF_LABEL', 'HIGH_TF_SEC', 'HIGH_TF_LABEL'):
        monkeypatch.setattr(C, name, getattr(C, name))
    monkeypatch.setattr(D, 'H1_PROVIDER', D.H1_PROVIDER)
    monkeypatch.setattr(live.AIDecider, 'plan', Mock(return_value=ZonePlan('震荡区间', 120, 80)))
    monkeypatch.setattr(live.AIDecider, 'decide', Mock(return_value=BarDecision(
        'place_stop', 'buy', 102, 98, 106, 110)))

    def engine(mid, interval):
        e = live.LiveEngine('BTCUSDT', interval, instance_id=mid, heat_cache=tmp_path / 'cache.jsonl',
                            settings_path=None)
        e.m15 = pd.DataFrame(dict(time=[i*e.tf_sec for i in range(210)], open=100.,
                                  high=101., low=99., close=100., atr=2., tick_volume=1))
        e.h1 = pd.DataFrame(dict(time=[0], close=[e.tf_sec]))
        e.orderflow_on = e.heat_ai_on = False
        return e
    return engine


def test_two_saved_positions_and_context(make):
    a, b = make('m1', '5m'), make('m2', '1h')
    for e in (a, b):
        with e._context_lock:
            e._activate_context()
            e._worker_step()
            e._decision_requested = True
            e._worker_step()
            e.m15.loc[210] = [210*e.tf_sec, 100., 103., 99., 102., 2., 1]
            e.queue.append(210)
            e._worker_step()
            assert e.runner.state.position.entry == 102
            assert e._pending_file().name == f'.pending_labels_{e.instance_id}.json'
            assert e.heat.cache_path.name == f'.heat_{e.instance_id}_spot_cache.jsonl'
    assert a._checkpoint_path != b._checkpoint_path
    for e in (b, a):
        other = make(e.instance_id, e.interval)
        other.m15 = live_checkpoint.restore(other, other._checkpoint_path, e.m15)
        assert other.runner.episode_id == f'live_{e.instance_id}_0001'
        assert other.runner.state.position.entry == 102 and not other.queue
        assert other.runner._reviews[0][1] is other.runner.ep.steps[1]
    with pytest.raises(ValueError, match='校验失败'):
        live_checkpoint.restore(make('m3', '1h'), b._checkpoint_path, b.m15)


def test_workers_serialize_without_blocking_new_engine_or_leaking_context(make):
    a, b = make('m1', '5m'), make('m2', '1h')
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    observations = []

    def sample():
        observations.append((C.BASE_TF_LABEL, C.HIGH_TF_LABEL, C.BASE_TF_SEC,
                             D.H1_PROVIDER(100000, 1).close.iloc[0]))

    def first():
        sample()
        entered.set()
        release.wait(5)
        sample()
        return 30

    def second():
        sample()
        completed.set()
        return 30

    a._worker_step, b._worker_step = first, second
    for e in (a, b):
        e._poll_loop = e._capture_loop = lambda: None
    try:
        a.start()
        assert entered.wait(3)
        b.start()
        make('m3', '30m')  # 添加另一路不能改写正在运行的上下文
        assert not completed.wait(.05)
        release.set()
        assert completed.wait(3)
    finally:
        release.set()
        a.stop()
        b.stop()
    assert observations == [('5m', '30m', 300, 300)] * 2 + [('1h', '4h', 3600, 3600)]
    assert not any(t.is_alive() for e in (a, b) for t in e._threads)


def test_single_mode_checkpoint_transfers_only_once(make):
    old = make(None, '15m')
    old._checkpoint_path = live.LIVE_EP_DIR / '.active.json.gz'
    old._worker_step()
    old._decision_requested = True
    old._worker_step()
    old.pending_labels.append('live_0001')
    old._save_pending()
    a = make('m1', '15m')
    a.import_single_checkpoint()
    a.import_single_checkpoint()
    assert not old._checkpoint_path.exists()
    assert a.pending_labels == old.pending_labels
    live_checkpoint.restore(a, a._checkpoint_path, a.m15)
    assert a.runner.state.pending.entry == 102
    assert a.runner.episode_id == old.runner.episode_id
    assert a._next_id() == 'live_m1_0001'
    assert old._next_id() != a.runner.episode_id
