import json
import unittest
from unittest.mock import patch

from microstructure.symbols import resolve
from microstructure.tradeflow import features
from web import binance_feed, binance_spot


def bars(n=21):
    return [[i*60000, '100', '130', '90', str(101+i), '10', (i+1)*60000-1,
             '1000', 3, '6', '600', '0'] for i in range(n)]


class TradeFlowTests(unittest.TestCase):
    def test_closed_only_and_windows(self):
        with patch.object(binance_spot, '_get', return_value=bars()), patch('time.time', return_value=1201):
            df, forming = binance_spot.klines('BTCUSDT', '1m', 20)
        self.assertEqual(forming['time'], 1200)
        self.assertEqual(df.iloc[-1].taker_buy_quote_volume, 600)
        result = features(df, '1m')
        self.assertEqual(result['as_of'], 1200)
        self.assertEqual(result['cvd'], 40)
        self.assertEqual(result['windows']['15m']['trade_count'], 45)
        self.assertEqual(result['windows']['5m']['delta'], 10)
        self.assertEqual(result['windows']['5m']['imbalance'], 0.2)
        self.assertEqual(result['windows']['5m']['efficiency'], 2)
        self.assertNotIn('1h', result['windows'])
        self.assertIsNone(result['divergence'])
        self.assertIn('CVD', result['text'])
        json.dumps(result, allow_nan=False)

    def test_divergence_and_gap(self):
        df, _ = binance_feed.decode_klines(bars(), 21)
        df.loc[20, 'taker_buy_volume'] = 3
        self.assertEqual(features(df, '1m')['divergence'], 'bearish')
        df.loc[20, 'close'] = 90
        df.loc[20, 'taker_buy_volume'] = 7
        self.assertEqual(features(df, '1m')['divergence'], 'bullish')
        r = features(df.drop(index=19), '1m')
        self.assertEqual(r['cvd'], 4)
        self.assertNotIn('5m', r['windows'])
        self.assertFalse(features(df.iloc[::-1], '1m')['available'])

    def test_missing_zero_and_no_up_sampling(self):
        df, _ = binance_feed.decode_klines([bars(1)[0][:7]], 1)
        self.assertFalse(features(df, '15m')['available'])
        df.loc[0, ['taker_buy_volume', 'tick_volume']] = 0
        r = features(df, '15m')
        self.assertIsNone(r['imbalance'])
        self.assertEqual(list(r['windows']), ['15m'])
        self.assertIsNone(r['windows']['15m']['efficiency'])
        json.dumps(r, allow_nan=False)

    def test_symbols(self):
        self.assertEqual(resolve(' btcusdt ')['options'], 'BTC')
        self.assertEqual(resolve('XAUUSDT')['futures'], 'XAUUSDT')
        for name in ['XAUTUSDT', 'PAXGUSDT', 'XAUUSD']:
            self.assertIsNone(resolve(name)['options'])
            self.assertIsNone(resolve(name)['futures'])
