from collections import deque
from threading import RLock
from unittest.mock import Mock

import pandas as pd
import pytest

from sim.engine import BarDecision, EpisodeRunner, ZonePlan
from web.live import LiveEngine, _compact


def bar(t, high=47730., close=47710.):
    return dict(time=t, open=47710., high=high, low=47690., close=close, atr=50.)


@pytest.fixture
def live():
    e = LiveEngine.__new__(LiveEngine)
    e.lock, e.queue = RLock(), deque()
    e.source, e.symbol, e.interval, e.tf_sec = 'binance_spot', 'BTCUSDT', '15m', 900
    e.paused, e.switch_req, e._decision_requested = False, None, True
    e._last_action_time = e._order_window = None
    e.m15 = pd.DataFrame([bar(0)])
    e.forming, e.price = bar(900, high=47800.), 47710.
    e.ai = Mock(last_trace={'phase': 'manual'})
    e.ai.plan.return_value = ZonePlan('下跌通道', 48046.55, 47405.13)
    e.ai.decide.return_value = BarDecision('place_limit', side='sell', entry=47780.,
                                           sl=48180., tp1=47320., tp2=47000.)
    e.runner = EpisodeRunner(e.ai, 'test', use_ticks=False)
    e.runner.begin(e.m15, 0)
    e.feishu_webhook_url = ''
    return e


def test_manual_pending_then_fill(live):
    e = live
    e._worker_step()
    r = e.runner
    assert r.phase == 'engaged' and r.state.pending.entry == 47780 and not r.state.position
    assert r.step == 0 and _compact(r.ep.steps[-1], 'test')['manual']
    assert not e._view_pos_pend(r.state)[2]  # 挂单前的 47800 不能算成交
    e._decision_requested = True
    e._worker_step()
    assert e.ai.decide.call_count == 1
    e._observe_after_order(bar(900, high=47800., close=47785.))
    assert e._view_pos_pend(r.state)[2]
    e.m15 = pd.DataFrame([bar(0), e.forming])
    e.queue.append(1)
    e._worker_step()
    assert r.state.position.side == 'sell' and r.state.pending is None
    assert r.ep.steps[-1]['decision']['action'] == 'filled'
    assert r.step == 1 and len(r._reviews) == 1


def test_no_retroactive_fill_and_no_double_decision(live):
    e = live
    e._worker_step()
    e.m15 = pd.DataFrame([bar(0), e.forming])
    e.queue.append(1)
    e.ai.decide.return_value = BarDecision('hold')
    e._decision_requested = True
    e._worker_step()
    e._worker_step()
    assert e.runner.state.pending and not e.runner.state.position
    assert e.ai.decide.call_count == 2


def test_rejected_order_and_duplicate(live):
    e = live
    e.ai.decide.return_value.sl = 0
    e._worker_step()
    assert not e.runner.state.pending and e.runner.phase == 'waiting'
    assert not e.runner.ep.steps[-1]['extra']['applied']
    e._decision_requested = True
    e._worker_step()
    e.ai.decide.assert_called_once()


def test_pause_skip_and_stale(live):
    e = live
    e.paused = True
    e._worker_step()
    e.paused, e._decision_requested, e.runner.skip_left = False, True, 1
    e._worker_step()
    e.ai.decide.assert_not_called()
    e.runner.skip_left, e._decision_requested = 0, True
    def advance(*args, **kwargs):
        e.queue.append(1)
        return e.ai.decide.return_value
    e.ai.decide.side_effect = advance
    e._worker_step()
    assert not e.runner.state.pending and not e.ai_busy
