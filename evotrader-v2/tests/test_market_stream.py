import json
import threading
import unittest
from unittest.mock import patch

from microstructure.orderbook import OrderBook, OutOfSync
from microstructure.stream import MarketStream, _events


def make_book(spot=True):
    return OrderBook({'lastUpdateId': 10, 'bids': [['100', '4'], ['99', '1']],
                      'asks': [['101', '4'], ['102', '1']]}, spot)


def depth(first, last, ts=100, bids=(), asks=(), pu=None):
    return dict(s='BTCUSDT', U=first, u=last, E=ts * 1000, b=bids, a=asks, pu=pu)


def trade(i, ts, maker=False):
    return dict(s='BTCUSDT', T=ts * 1000, a=i, q='3', p='100', m=maker)


class MarketStreamTests(unittest.TestCase):
    def test_spot_overlap_and_gap(self):
        book = make_book()
        self.assertFalse(book.update(depth(9, 10)))
        self.assertTrue(book.update(depth(10, 12, bids=[[100, 7]], asks=[[101, 2]])))
        self.assertEqual(book.features(100)['ofi_1m'], 5)
        self.assertFalse(book.update(depth(11, 12)))
        book.update(depth(13, 13, asks=[[101, 0]]))
        self.assertEqual(book.features(100)['ask'], 102)
        self.assertEqual(book.features(100)['ofi_1m'], 7)
        with self.assertRaises(OutOfSync):
            book.update(depth(15, 16))

    def test_perpetual_bridge_then_pu(self):
        book = make_book(False)
        self.assertFalse(book.update(depth(5, 9)))
        self.assertTrue(book.update(depth(8, 10)))
        self.assertTrue(book.update(depth(20, 21, pu=10)))
        with self.assertRaises(OutOfSync):
            book.update(depth(22, 24, pu=20))
        with self.assertRaises(OutOfSync):
            make_book(False).update(depth(11, 15))

    def test_recovery_and_cross(self):
        book = make_book()
        book.update(depth(11, 11))
        book.update(depth(12, 12, bids=[[100, 1]]))
        book.update(depth(13, 13, bids=[[100, 4]]))
        self.assertEqual(book.features(100)['bid_recovery'], 1)
        self.assertEqual(book.features(100)['obi'], 0)
        with self.assertRaises(OutOfSync):
            book.update(depth(14, 14, bids=[[101, 1]]))

    def test_window_freshness_aggressors_and_profile(self):
        s = MarketStream('btcusdt', True)
        s._book = make_book()
        s._book.update(depth(11, 11, ts=100))
        s._trade(trade(1, 100))
        with patch('microstructure.stream.time.time', return_value=101):
            self.assertEqual(s.snapshot()['quality'], 'warming')
        s._book.update(depth(12, 12, ts=400))
        for i in (2, 3, 4, 4):
            s._trade(trade(i, 400, i != 2))
        with patch('microstructure.stream.time.time', return_value=401):
            snap = s.snapshot()
            json.dumps(snap, allow_nan=False)
            self.assertEqual(snap['quality'], 'live')
            self.assertEqual(snap['delta_1m'], -3)
            self.assertEqual(snap['profile']['total'], 9)
            self.assertIn('现货', snap['text'])
        with patch('microstructure.stream.time.time', return_value=420):
            self.assertEqual(s.snapshot()['quality'], 'stale')
            self.assertEqual(s.snapshot()['text'], '')
        with self.assertRaises(OutOfSync):
            s._trade(trade(6, 401))
        s.stop()
        self.assertEqual(s.snapshot()['quality'], 'stopped')

    def test_event_candidates(self):
        tape = [(i, 100, 1) for i in range(10)] + [(100+i, p, 1) for i, p in enumerate([100,101,102,101,100])]
        book = dict(bid=100, ask=101, ask_recovery=1, bid_recovery=None)
        self.assertEqual(_events(tape, book, 110), ['BUY_BREAKOUT_REJECTION', 'BUY_ABSORPTION_CANDIDATE'])
        self.assertIn('BUY_BREAKOUT_CANDIDATE', _events(tape + [(110,102,1)] * 3, book, 110))

    def test_stream_paths_and_shutdown(self):
        s = MarketStream('BTCUSDT', False)
        self.assertIn('/market/ws/btcusdt@aggTrade', s._url('trade'))
        self.assertIn('/public/ws/btcusdt@depth@100ms', s._url('depth'))
        ready = threading.Barrier(3, timeout=3)
        end = threading.Event()

        class Socket:
            def settimeout(self, timeout):
                pass

            def recv(self):
                ready.wait()
                end.wait(3)
                return ''

            def shutdown(self):
                end.set()

            def close(self, timeout):
                end.set()

        with patch('websocket.create_connection', side_effect=lambda *a, **kw: Socket()) as connect:
            s.start()
            s.start()
            ready.wait()
            s.stop()
            self.assertEqual(connect.call_count, 2)
            self.assertFalse(any(t.is_alive() for t in s._threads))

    def test_reconnect_reboots_after_gap(self):
        s = MarketStream('BTCUSDT', True)
        calls = []

        class Socket:
            def settimeout(self, timeout):
                pass

            def recv(self):
                if calls:
                    s._stop.set()
                    return json.dumps(depth(11, 11))
                return json.dumps(depth(20, 21))

            def close(self, timeout):
                calls.append(True)

        with patch.object(s, '_bootstrap', side_effect=make_book) as boot, patch.object(s._stop, 'wait'):
            s._worker('depth', lambda *a, **kw: Socket())
            self.assertEqual(boot.call_count, 2)
            self.assertFalse(s._errors)
            self.assertIsNone(s._book)
