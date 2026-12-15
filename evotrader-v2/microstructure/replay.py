"""Point-in-time market replay and offline import of Binance raw klines.

python -m microstructure.replay bars.zip --source binance_spot --symbol BTCUSDT --interval 15m
Use TRADER_SNAPSHOT_DB to isolate datasets. Imported bars assume availability at
exclusive close + delay, not actual exchange delivery. Only live captures supply book/options.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import operator
from pathlib import Path
import time
import zipfile

import pandas as pd
from . import storage, tradeflow, profile


def lookup(source, symbol, interval, asof_ms) -> dict:
    """Return the last available snapshot, never forward-fill a future observation."""
    asof_ms = operator.index(asof_ms)
    live = storage.latest(source, symbol, interval, asof_ms)
    step = tradeflow._PERIODS.get(interval)
    if not step:
        return live
    rows = storage.read_bars(source, symbol, interval, asof_ms, max(256, 259200 // step))
    if not rows:
        return live
    latest = max(row[-1] for row in rows)
    df = pd.DataFrame(rows, columns=storage.BAR_COLUMNS)
    out = {'available_ms': latest, 'flow': tradeflow.features(df, interval),
           'profile': profile.from_frame(df), 'options': {}, 'book': {}, 'bar_available_ms': latest}
    if live:
        stamp = live['available_ms']
        if stamp - latest >= step * 1000:
            return live
        if stamp >= latest:
            out.update(live)
        elif asof_ms - stamp < step * 1000:
            for key in ('profile', 'options', 'book'):
                if live.get(key):
                    out[key] = live[key]
            out['live_available_ms'] = stamp
    return out


def load_bars(source, symbol, interval):
    """Full OHLCV history for sim; callers must slice at decision time before use."""
    df = pd.DataFrame(storage.read_bars(source, symbol, interval), columns=storage.BAR_COLUMNS)
    if not df.empty or interval != '1h':
        return df
    sub = load_bars(source, symbol, '15m')
    if sub.empty:
        return df
    groups = sub.groupby(sub.time // 3600)
    hourly = groups.agg({'time': 'first', 'open': 'first', 'high': 'max', 'low': 'min',
                         'close': 'last', 'tick_volume': 'sum', 'taker_buy_volume': 'sum',
                         'trade_count': 'sum', 'available_ms': 'max'})
    return hourly.loc[groups.size() == 4].reset_index(drop=True)


def _read(file, name):
    if name.lower().endswith('.json'):
        yield from json.load(file)
    else:
        for row in csv.reader(file):
            if row and row[0].strip().lower() not in ('open_time', 'opentime', 'open time'):
                yield row


def _file_rows(path):
    path = Path(path)
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.lower().endswith(('.csv', '.json')):
                    with archive.open(name) as raw, io.TextIOWrapper(raw, encoding='utf-8-sig') as f:
                        yield from _read(f, name)
    else:
        with path.open(encoding='utf-8-sig', newline='') as f:
            yield from _read(f, path.name)


def import_klines(path, source, symbol, interval, delay_ms=0):
    """Read Binance REST arrays or public archives (ms or µs), ignoring forming bars."""
    delay_ms = operator.index(delay_ms)
    if delay_ms < 0 or interval not in tradeflow._PERIODS:
        raise ValueError('invalid delay or interval')
    step_ms = tradeflow._PERIODS[interval] * 1000
    now_ms = time.time_ns() // 1_000_000

    def bars():
        for i, k in enumerate(_file_rows(path), 1):
            if not isinstance(k, list) or len(k) < 10:
                raise ValueError(f'row {i}: expected raw Binance kline fields')
            start, end = int(k[0]), int(k[6]) + 1
            scale = 1000 if end - start == step_ms * 1000 else 1
            if start < 0 or start % (step_ms * scale) or end - start != step_ms * scale:
                raise ValueError(f'row {i}: inconsistent interval or timestamps')
            if end // scale > now_ms:
                continue
            op, hi, lo, close, volume = map(float, k[1:6])
            count, buy = int(k[8]), float(k[9])
            if (not all(map(math.isfinite, (op, hi, lo, close, volume, buy))) or count < 0
                    or not 0 <= buy <= volume or not 0 < lo <= min(op, close) <= max(op, close) <= hi):
                raise ValueError(f'row {i}: invalid OHLC or trade volume')
            yield (start // scale // 1000, op, hi, lo, close, volume, buy, count, end // scale + delay_ms)

    return storage.save_bars(source, symbol, interval, bars())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path')
    parser.add_argument('--source', choices=['binance', 'binance_spot'], required=True)
    parser.add_argument('--symbol', required=True)
    parser.add_argument('--interval', choices=tradeflow._PERIODS, default='15m')
    parser.add_argument('--delay-ms', type=int, default=0)
    print('Imported closed bars:', import_klines(**vars(parser.parse_args())))
