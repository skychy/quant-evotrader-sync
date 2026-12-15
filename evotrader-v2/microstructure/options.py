"""币安线性期权：按到期日计算，不推断交易方向或 Dealer 净头寸。

时间均为 UTC 毫秒，IV 和 RR 用小数。Gamma 为原始 Gamma × OI，非美元 GEX。
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from statistics import mean


def number(value):
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if math.isfinite(x) else None


def records(rows):
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def expirations(info, prefix, now_ms):
    """优先交易所实际到期时间；旧数据仅有日期时按 08:00 UTC。"""
    result = {}
    for row in records(info.get('optionSymbols') if isinstance(info, dict) else None):
        parts = str(row.get('symbol')).split('-')
        if len(parts) != 4 or parts[0] != prefix or len(parts[1]) != 6:
            continue
        try:
            date = datetime.strptime(parts[1], '%y%m%d').replace(hour=8, tzinfo=timezone.utc)
        except ValueError:
            continue
        end = int(number(row.get('expiryDate')) or date.timestamp() * 1000)
        if end > now_ms:
            result[parts[1]] = end
    return sorted(result.items(), key=lambda x: x[1])[:3]


def max_pain(call_oi, put_oi):
    """同期限、同乘数：到期总内在价值最小的行权价，平局取低。"""
    strikes = sorted(set(call_oi) | set(put_oi))
    if not strikes or not (sum(call_oi.values()) + sum(put_oi.values())):
        return None
    # 分段线性总赔付的斜率从负变为非负处。
    slope = -sum(put_oi.values())
    for k in strikes:
        slope += call_oi.get(k, 0) + put_oi.get(k, 0)
        if slope >= 0:
            return k
    return strikes[-1]


def _iv25(points):
    """在 |Delta| 上线性插值，不做外推。"""
    prev = None
    for delta, iv in sorted(points):
        if delta == .25:
            return iv
        if delta > .25:
            if prev:
                d, v = prev
                return v + (iv - v) * (.25 - d) / (delta - d)
            return None
        prev = delta, iv
    return None


def profile(prefix, expiry, end_ms, now_ms, index, oi_rows, marks):
    """按同一合约代码连接 OI 和标记行情。缺失 OI 不填成零。"""
    contracts = {}
    for rows, fields in ((oi_rows, {'sumOpenInterest': 'oi', 'sumOpenInterestUsd': 'oi_usd',
                                    'timestamp': 'oi_time_ms'}),
                         (marks, {'markIV': 'iv', 'delta': 'delta', 'gamma': 'gamma'})):
        for row in records(rows):
            symbol = str(row.get('symbol'))
            parts = symbol.split('-')
            if len(parts) != 4 or parts[:2] != [prefix, expiry] or parts[3] not in ('C', 'P'):
                continue
            strike = number(parts[2])
            if not strike or strike <= 0:
                continue
            item = contracts.setdefault(symbol, {'strike': strike, 'side': parts[3]})
            for key, name in fields.items():
                v = number(row.get(key))
                if v is not None and (v >= 0 or name == 'delta'):
                    item[name] = v

    oi = {'C': {}, 'P': {}}
    wings = {'C': [], 'P': []}
    ivs = {}
    gamma = {}
    times = []
    uncovered = 0
    for item in contracts.values():
        k, side = item['strike'], item['side']
        if item.get('iv'):
            ivs.setdefault(k, {})[side] = item['iv']
            if 'delta' in item:
                d = item['delta'] * (1 if side == 'C' else -1)
                if 0 <= d <= 1:
                    wings[side].append((d, item['iv']))
        if 'oi' in item:
            oi[side][k] = item['oi']
            if item.get('oi_time_ms'):
                times.append(int(item['oi_time_ms']))
            if item['oi'] > 0:
                if 'gamma' in item:
                    gamma[k] = gamma.get(k, 0) + item['oi'] * item['gamma']
                else:
                    uncovered += 1

    atm = None
    if index and index > 0 and contracts:
        # 不用远离平值的有效报价替代缺失的最近档。
        nearest = min({c['strike'] for c in contracts.values()}, key=lambda k: (abs(k-index), k))
        if len(ivs.get(nearest, {})) == 2:
            atm = nearest
    call, put = _iv25(wings['C']), _iv25(wings['P'])
    c, p = oi['C'], oi['P']
    gross = sum(gamma.values())
    peak = max(gamma, key=gamma.get) if gross else None
    result = {
        'expiry': expiry, 'expiry_ms': end_ms, 'hours_to_expiry': (end_ms-now_ms)/3600000,
        'oi_time_ms': min(times, default=None), 'contracts': contracts,
        'pcr_oi': sum(p.values())/sum(c.values()) if p and sum(c.values()) else None,
        'max_pain': max_pain(c, p) if c and p else None,
        'atm_strike': atm, 'atm_iv': mean(ivs[atm].values()) if atm else None,
        'call_iv25': call, 'put_iv25': put,
        'rr25': call-put if call is not None and put is not None else None,
        'gross_gamma_by_strike': {str(k): v for k, v in gamma.items()},
        'gamma_missing_count': uncovered, 'gamma_peak_strike': peak,
        'gamma_peak_share': gamma[peak]/gross if peak else None,
        'net_gex': None, 'position_sign_known': False,
    }
    for side, name in [('C', 'call'), ('P', 'put')]:
        items = [x for x in contracts.values() if x['side'] == side and 'oi' in x]
        walls = sorted((x for x in items if x['oi']), key=lambda x: (-x['oi'], x['strike']))[:3]
        result[name+'_walls'] = [{k: x.get(k) for k in ('strike', 'oi', 'oi_usd')} for x in walls]
        result[name+'_wall'] = walls[0]['strike'] if walls else None
        result[name+'_oi'] = sum(oi[side].values()) if items else None
        result[name+'_oi_usd'] = (sum(x['oi_usd'] for x in items)
                                  if items and all('oi_usd' in x for x in items) else None)
        result[name+'_wall_distance_pct'] = ((walls[0]['strike']/index-1)*100
                                             if walls and index and index > 0 else None)
    result['missing'] = [k for k in ('call_oi', 'put_oi', 'oi_time_ms', 'atm_iv', 'rr25',
                                      'gamma_peak_strike', 'pcr_oi') if result[k] is None]
    return result


def save_history(path, data):
    """按观测时刻持久化。只比较同一合约，不拿别的到期日或未来记录补缺。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    now = data['observed_at_ms']
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS oi (market TEXT, ts INTEGER, payload TEXT, PRIMARY KEY(market, ts))')
        for term in data['options']['expiries']:
            values = {s: x['oi'] for s, x in term['contracts'].items() if 'oi' in x}
            if not values:
                continue
            market = data['options']['underlying'] + '-' + term['expiry']
            prev = db.execute('SELECT ts,payload FROM oi WHERE market=? AND ts<? ORDER BY ts DESC LIMIT 1',
                              (market, now)).fetchone()
            term['previous_observed_at_ms'] = prev[0] if prev else None
            before = json.loads(prev[1]) if prev else {}
            for symbol, value in values.items():
                term['contracts'][symbol]['oi_change'] = value-before[symbol] if symbol in before else None
            for name, suffix in [('call', '-C'), ('put', '-P')]:
                current = {s for s in values if s.endswith(suffix)}
                prior = {s for s in before if s.endswith(suffix)}
                # 合约集合变化或部分缺失时，不把缺失当作平仓。
                term[name+'_oi_change'] = (sum(values[s]-before[s] for s in current)
                                            if current and current == prior else None)
            db.execute('INSERT OR IGNORE INTO oi VALUES(?,?,?)', (market, now, json.dumps(values)))
        futures = data['futures']
        if futures.get('oi_history'):
            db.execute('INSERT OR IGNORE INTO oi VALUES(?,?,?)',
                       ('perp:'+futures['symbol']+':'+data['period'], now, json.dumps(futures['oi_history'])))
