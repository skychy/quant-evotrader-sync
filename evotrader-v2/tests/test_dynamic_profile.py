import json
import unittest
from unittest.mock import patch

import pandas as pd
from microstructure.profile import dynamic_profile, from_frame, from_trades, nice_bin, vp_calc
from web.heat import HeatFeed


def bar(price, volume=1):
    return price, price, volume, price


class ProfileTest(unittest.TestCase):
    def test_frozen(self):
        for a, b, expected in [(102, 103, 'accept_above'), (102, 100, 'reject_above'),
                               (98, 97, 'accept_below'), (98, 100, 'reject_below')]:
            bars = [bar(100)] * 20 + [bar(a, 500), bar(b, 500)]
            p = dynamic_profile(bars, b, 1, 1)
            self.assertEqual((p['frozen_val'], p['frozen_vah']), (100, 101))
            self.assertEqual(p['event'], expected)
            bars[-1] = (5000, 1, 1e6, b)
            self.assertEqual(dynamic_profile(bars, b, 1, 1)['event'], expected)

    def test_shift(self):
        p = dynamic_profile([bar(100)] * 12 + [bar(105)] * 10, 107, 2, 1)
        self.assertEqual(p['poc_migration'], 'up')
        self.assertEqual(p['value_area_shift'], 'up')
        self.assertEqual(p['distance_poc_atr'], .75)
        self.assertIn('估算', p['text'])
        json.dumps(p, allow_nan=False)

    def test_trade_vs_estimated(self):
        p = from_trades([(100, 1), (102, 9), (102, .12345)], 1)
        self.assertEqual(p['method'], 'trade')
        self.assertEqual(p['rows'], [[100, 1], [102, 9.12345]])
        self.assertEqual(p['poc'], 102.5)
        self.assertEqual(vp_calc([(102, 100, 10)], 1)['rows'], [[100, 5], [101, 5]])
        self.assertEqual(from_trades([], 1), {})

    @patch('web.heat.time.time', return_value=6000)
    def test_live_replay(self, _):
        feed = HeatFeed(None)
        feed.bin = nice_bin(100)
        feed.k1 = {t: bar(100) for t in range(4800, 6000, 60)}
        df = pd.DataFrame(feed.k1.values(), columns=['high', 'low', 'tick_volume', 'close'])
        df['time'] = list(feed.k1)
        feed.k1[6000] = bar(500, 999)  # forming
        live = feed.profile_data(100, None)
        self.assertEqual(live.pop('as_of'), 6000)
        self.assertEqual(live, from_frame(df))
        self.assertIsNone(live['distance_poc_atr'])
        self.assertEqual(from_frame(df.drop(index=17)), {})
        del feed.k1[5940], feed.k1[5880]
        self.assertEqual(feed.profile_data(100, None), {})
