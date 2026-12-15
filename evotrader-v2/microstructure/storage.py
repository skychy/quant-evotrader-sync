"""Local snapshots and imported bars, keyed by UTC availability in milliseconds."""
from __future__ import annotations

from contextlib import contextmanager, closing
import json
import operator
import os
from pathlib import Path
import sqlite3

_DEFAULT = Path(__file__).resolve().parents[1] / 'data' / 'market_snapshots.sqlite3'
BAR_COLUMNS = ['time', 'open', 'high', 'low', 'close', 'tick_volume',
               'taker_buy_volume', 'trade_count', 'available_ms']


def _key(source, symbol, interval):
    if not all(isinstance(s, str) and s.strip() for s in (source, symbol, interval)):
        raise ValueError('source, symbol and interval are required')
    return source.strip(), symbol.strip().upper(), interval.strip()


@contextmanager
def _connect(write=False):
    path = Path(os.environ.get('TRADER_SNAPSHOT_DB') or _DEFAULT).expanduser()
    if not write and not path.is_file():
        yield None
        return
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    uri = path.resolve().as_uri() + ('?mode=rwc' if write else '?mode=ro')
    with closing(sqlite3.connect(uri, timeout=10, uri=True)) as db, db:
        if write:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS snapshots (
                source TEXT, symbol TEXT, interval TEXT, available_ms INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(source, symbol, interval, available_ms)) WITHOUT ROWID''')
            db.execute('''CREATE TABLE IF NOT EXISTS bars (
                source TEXT, symbol TEXT, interval TEXT, time INTEGER,
                open REAL, high REAL, low REAL, close REAL, tick_volume REAL,
                taker_buy_volume REAL, trade_count INTEGER, available_ms INTEGER,
                PRIMARY KEY(source, symbol, interval, time)) WITHOUT ROWID''')
        yield db


def save(source, symbol, interval, available_ms, data):
    """Store a complete snapshot at receipt time. Same key + ms: last write wins."""
    if not isinstance(data, dict):
        raise TypeError('snapshot must be a dictionary')
    payload = json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(',', ':'))
    with _connect(write=True) as db:
        db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?)',
                   (*_key(source, symbol, interval), operator.index(available_ms), payload))


def latest(source, symbol, interval, asof_ms):
    with _connect() as db:
        if db is None:
            return {}
        row = db.execute('''SELECT available_ms, payload FROM snapshots
            WHERE source=? AND symbol=? AND interval=? AND available_ms<=?
            ORDER BY available_ms DESC LIMIT 1''',
                         (*_key(source, symbol, interval), operator.index(asof_ms))).fetchone()
    return {**json.loads(row[1]), 'available_ms': row[0]} if row else {}


def save_bars(source, symbol, interval, bars):
    """An invalid row rolls back the entire import. Never overwrite live snapshots."""
    key = _key(source, symbol, interval)
    with _connect(write=True) as db:
        cur = db.executemany('INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                             ((*key, *bar) for bar in bars))
        return cur.rowcount


def read_bars(source, symbol, interval, asof_ms=None, limit=256):
    query = 'SELECT ' + ','.join(BAR_COLUMNS) + ' FROM bars WHERE source=? AND symbol=? AND interval=?'
    params = _key(source, symbol, interval)
    if asof_ms is not None:
        # Bound the indexed time scan too, so early historical decisions do not scan all later bars.
        query += ' AND time<=? AND available_ms<=? ORDER BY time DESC LIMIT ?'
        params += (asof_ms // 1000, operator.index(asof_ms), limit)
    else:
        query += ' ORDER BY time'
    with _connect() as db:
        if db is None:
            return []
        rows = db.execute(query, params).fetchall()
    return rows if asof_ms is None else rows[::-1]
