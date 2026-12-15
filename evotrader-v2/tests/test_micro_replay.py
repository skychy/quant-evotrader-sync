import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from microstructure import replay, storage


KEY = ('binance_spot', 'BTCUSDT', '15m')


def row(i, scale=1):
    return [i * 900000 * scale, 100, 103, 95, 101, 10, (i+1)*900000*scale-1, 1000, 3, i+3, 0, 0]


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'data.json'
        env = patch.dict(os.environ, TRADER_SNAPSHOT_DB=str(self.path.with_name('market #1.sqlite')))
        env.start()
        self.addCleanup(env.stop)

    def test_available_time_and_market_isolation(self):
        self.assertEqual(replay.lookup(*KEY, 100), {})
        storage.save(*KEY, 201, {'flow': {'delta': 9}})
        storage.save(*KEY, 100, {'flow': {'delta': -3}, 'available_ms': 1})
        for other in [('binance', *KEY[1:]), (KEY[0], 'ETHUSDT', '15m'), (*KEY[:2], '1m')]:
            storage.save(*other, 150, {'future': True})
        self.assertEqual(replay.lookup(*KEY, 99), {})
        self.assertEqual(replay.lookup(*KEY, 200), {'flow': {'delta': -3}, 'available_ms': 100})
        self.assertEqual(replay.lookup(*KEY, 201)['flow']['delta'], 9)

    def test_import_delay_and_complete_hours(self):
        self.path.write_text(json.dumps([row(i) for i in [6, 0, 1, 2, 3, 4, 7]]))
        self.assertEqual(replay.import_klines(self.path, *KEY, delay_ms=5), 7)
        self.assertEqual(replay.lookup(*KEY, 900004), {})
        self.assertEqual(replay.lookup(*KEY, 900005)['flow']['delta'], -4)
        self.assertEqual(replay.lookup(*KEY, 1800004)['flow']['cvd'], -4)
        self.assertEqual(replay.lookup(*KEY, 1800005)['flow']['cvd'], -6)
        h = replay.load_bars(*KEY[:2], '1h')
        self.assertEqual(h.time.tolist(), [0])
        self.assertEqual(h.tick_volume.tolist(), [40])
        self.assertEqual(h.available_ms.tolist(), [3600005])

    def test_archive_microseconds_and_coexistence(self):
        path = self.path.with_suffix('.zip')
        with zipfile.ZipFile(path, 'w') as z:
            z.writestr('bars.csv', 'open_time,open\n' + ','.join(map(str, row(1, 1000))))
        storage.save(*KEY, 1799000, {'book': {'ofi': 7}, 'options': {'iv': .3}})
        storage.save(*KEY, 3000000, {'book': {'ofi': 99}})
        replay.import_klines(path, *KEY)
        out = replay.lookup(*KEY, 1800000)
        self.assertEqual(out['live_available_ms'], 1799000)
        self.assertEqual(out['book']['ofi'], 7)
        self.assertEqual(out['options']['iv'], .3)
        self.assertEqual(out['flow']['delta'], -2)
        self.assertEqual(replay.lookup(*KEY, 2700000)['book'], {})

    def test_bad_input_rolls_back(self):
        self.path.write_text(json.dumps([row(0), row(12)]))
        with self.assertRaises(ValueError):
            replay.import_klines(self.path, *KEY)
        self.assertTrue(replay.load_bars(*KEY).empty)
        with self.assertRaises(ValueError):
            replay.import_klines(self.path, *KEY, delay_ms=-1)
