from collections import deque
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from sim import config as C, llm, prompt, request_policy
from sim.ai_decider import AIDecider
from sim.engine import ZonePlan
from web import live


def bars(*times):
    return pd.DataFrame({"time": list(times), "open": 100.0, "high": 105.0,
                         "low": 95.0, "close": 100.0, "tick_volume": 1, "atr": 1.0})


@pytest.mark.parametrize("failure", ["exception", "empty"])
def test_high_timeframe_failure_never_advances_queue_cursor(monkeypatch, failure):
    main = bars(0, 900)
    high = bars(0)
    attempts = 0

    def klines(symbol, interval, limit):
        nonlocal attempts
        if interval == "1h":
            attempts += 1
            if attempts == 1:
                if failure == "exception":
                    raise RuntimeError("temporary outage")
                return high.iloc[:0], None
            return high, None
        return main, None

    monkeypatch.setattr(live.F, "add_indicators", lambda df, interval: df)
    e = SimpleNamespace(_feed=SimpleNamespace(klines=klines), lock=RLock(),
                        m15=bars(0), h1=high, forming=None, price=100.0,
                        queue=deque(), tf_sec=900, symbol="TEST", interval="15m",
                        high_interval="1h", source="binance_spot", _check_labels=Mock())
    with pytest.raises(RuntimeError):
        live.LiveEngine._poll_market(e, 10)
    assert e.m15["time"].tolist() == [0]
    assert list(e.queue) == []

    main = bars(0, 900, 1800)
    tick = live.LiveEngine._poll_market(e, 10)
    assert e.m15["time"].tolist() == [0, 900, 1800]
    assert list(e.queue) == [1, 2]
    live.LiveEngine._poll_market(e, tick)
    assert list(e.queue) == [1, 2]
    e._check_labels.assert_called_once()


def test_failed_opening_plan_retries_and_keeps_new_candles(monkeypatch):
    e = live.LiveEngine.__new__(live.LiveEngine)
    e.lock, e.queue, e.runner, e.ai = RLock(), deque(), None, None
    e._plan_retry_index = None
    e.m15 = bars(*(900 * i for i in range(C.WARMUP_BARS)))
    e.switch_req, e._decision_requested, e.paused = None, False, False
    e._next_id = lambda: "test"
    e.source, e.interval = "binance", "15m"
    plan = Mock(side_effect=[RuntimeError("temporary outage"), ZonePlan("震荡区间", 110, 90)])
    monkeypatch.setattr(AIDecider, "plan", plan)
    with pytest.raises(RuntimeError, match="temporary outage"):
        e._worker_step()
    assert e.runner is None and e.ai is None and not e.ai_busy

    j = len(e.m15)
    e.m15 = bars(*(900 * i for i in range(j + 1)))
    e.queue.append(j)
    assert e._worker_step() == 0
    assert e.runner.active and list(e.queue) == [j]
    assert [call.args[0]["time"].iloc[-1] for call in plan.call_args_list] == [(j - 1) * 900] * 2
    assert e.runner.use_ticks is False


@pytest.mark.parametrize("stream", [False, True])
def test_opening_routes_past_empty_json(monkeypatch, stream):
    import json
    from contextlib import nullcontext
    # 隔离本地密钥和动态免费池；流式链路也必须模拟，不能向外发送测试请求。
    monkeypatch.setattr(llm.free_pool, 'try_free_pool', lambda *a, **kw: None)
    monkeypatch.setattr(llm.free_pool, 'try_free_pool_stream', lambda *a, **kw: None)
    monkeypatch.setattr(llm, '_key', Mock(side_effect=RuntimeError('primary offline')))
    monkeypatch.setattr(request_policy, '_config', lambda: dict(base='https://mock.invalid', models=['a','b','c'], paid_from=2))
    a = AIDecider()
    if stream:
        a.stream_sink = Mock()
    monkeypatch.setattr(a, "_extra", lambda phase: "")
    monkeypatch.setattr(prompt, "build_plan_prompt", lambda *a, **kw: ("s", "u"))
    monkeypatch.setattr(request_policy, "matches", lambda base: True)
    monkeypatch.setattr(request_policy, "credential", lambda: "mock-credential")
    paid = Mock(side_effect=AssertionError("must not claim a paid slot"))
    monkeypatch.setattr(request_policy, "claim_paid", paid)

    def reply(text):
        if stream:
            chunk = json.dumps({'choices': [{'delta': {'content': text}, 'finish_reason': 'stop'}]})
            return nullcontext(Mock(status_code=200, **{'iter_lines.return_value': ['data: ' + chunk, 'data: [DONE]']}))
        return Mock(**{"json.return_value": {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}})

    send = Mock(side_effect=[reply("{}"), reply('{"upper":110,"lower":90}')])
    monkeypatch.setattr(llm.httpx, "post", send if not stream else Mock(side_effect=AssertionError('unexpected post')))
    monkeypatch.setattr(llm.httpx, "stream", send if stream else Mock(side_effect=AssertionError('unexpected stream')))
    result = a.plan(bars(0))
    assert (result.upper, result.lower) == (110, 90)
    assert send.call_count == 2
    paid.assert_not_called()


def test_opening_retries_invalid_primary_reply(monkeypatch):
    a = AIDecider()
    monkeypatch.setattr(prompt, "build_plan_prompt", lambda *a, **kw: ("s", "u"))
    chat = Mock(side_effect=[('{"upper":"NaN","lower":90}', {}), ('{"upper":110,"lower":90}', {})])
    monkeypatch.setattr(a, "_chat", chat)
    end = Mock()
    a.stream_end = end
    result = a.plan(bars(0))
    assert (result.upper, result.lower) == (110, 90)
    assert [item["json_parsed"] for item in a.last_trace["attempts"]] == [False, True]
    end.assert_called_once()
