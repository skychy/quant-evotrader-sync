from threading import Event
from unittest.mock import Mock

from web.heat import HeatFeed


class FakeFeed:
    KLINE_LIMIT = 1

    def __init__(self, blocked=False):
        self.depth = Event()
        self.kline = Event()
        self.release = Event()
        self.calls = []
        self.close = Mock()
        if not blocked:
            self.release.set()

    def _get(self, path, params):
        depth = path.endswith('/depth')
        self.calls.append((path, params.copy()))
        (self.depth if depth else self.kline).set()
        if params['symbol'] == 'OLD':
            assert self.release.wait(5)
            if depth:
                raise OSError('late error')
            return [[60000, 0, 102, 98, 99, 2]]
        return {} if depth else []

    def ready(self):
        assert self.depth.wait(2) and self.kline.wait(2)


def test_stop_wakes_only_own_threads_and_can_restart():
    shared = FakeFeed()
    first, second = HeatFeed(None, feed=shared), HeatFeed(None, feed=shared)
    try:
        assert first.stop()
        first.start('BTCUSDT', 100)
        shared.ready()
        workers = list(first._threads)
        first.start('BTCUSDT', 100)
        assert first._threads == workers
        shared.depth.clear()
        shared.kline.clear()
        second.start('BTCUSDT', 100)
        shared.ready()
        assert first.payload(900, 0, 100)['col_sec'] == 180
        assert second.payload(3600, 0, 100)['col_sec'] == 720
        assert first.stop() and first.stop()
        assert all(not t.is_alive() for t in workers)
        assert all(t.is_alive() for t in second._threads)
        assert second.symbol == 'BTCUSDT'
        shared.close.assert_not_called()
        shared.depth.clear()
        shared.kline.clear()
        first.start('ETHUSDT', 100)
        shared.ready()
        assert first.symbol == 'ETHUSDT'
    finally:
        first.stop()
        second.stop()


def test_late_http_cannot_pollute_restart_or_issue_backfill_page():
    source = FakeFeed(blocked=True)
    heat = HeatFeed(None, feed=source)
    try:
        heat.start('OLD', 100)
        source.ready()
        old_workers = list(heat._threads)
        assert not heat.stop(timeout=0)
        source.depth.clear()
        source.kline.clear()
        heat.start('NEW', 100)
        source.ready()
        source.release.set()
        for worker in old_workers:
            worker.join(2)
            assert not worker.is_alive()
        assert heat.symbol == 'NEW' and not heat.k1 and not heat.error
        assert len(source.calls) == 4
        assert all('endTime' not in params for _, params in source.calls)
    finally:
        source.release.set()
        heat.stop()
