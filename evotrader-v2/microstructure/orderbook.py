"""Binance diff-depth reconstruction. Quantities are absolute, never order counts."""
from __future__ import annotations

from collections import deque
from heapq import nlargest, nsmallest
from math import isfinite


class OutOfSync(ValueError):
    """Discard the book and re-bootstrap from a fresh snapshot."""


def _merge(side, levels):
    for price, size in levels:
        p, q = float(price), float(size)
        if not isfinite(p) or not isfinite(q) or p <= 0 or q < 0:
            raise OutOfSync('invalid level')
        if q:
            side[p] = q
        else:
            side.pop(p, None)


class OrderBook:
    def __init__(self, snapshot: dict, spot: bool):
        self.spot = spot
        self.last = int(snapshot['lastUpdateId'])
        self.bids, self.asks = {}, {}
        _merge(self.bids, snapshot['bids'])
        _merge(self.asks, snapshot['asks'])
        if not self.bids or not self.asks:
            raise OutOfSync('empty snapshot')
        self.floor = min(self.bids) if len(self.bids) >= 1000 else 0
        self.ceiling = max(self.asks) if len(self.asks) >= 1000 else float('inf')
        self._min_bids = 5 if self.floor else 1
        self._min_asks = 5 if isfinite(self.ceiling) else 1
        self.top = self._top()
        self.samples = deque(maxlen=5000)
        self.synced = False
        self.since = None

    def _top(self):
        if not self.bids or not self.asks:
            raise OutOfSync('empty side')
        bids = nlargest(5, self.bids)
        asks = nsmallest(5, self.asks)
        # Outside initial coverage, not all resting levels are known.
        if bids[0] >= asks[0] or bids[-1] < self.floor or asks[-1] > self.ceiling:
            raise OutOfSync('crossed or outside snapshot')
        return (bids[0], self.bids[bids[0]], asks[0], self.asks[asks[0]],
                sum(self.bids[p] for p in bids), sum(self.asks[p] for p in asks))

    def update(self, event: dict) -> bool:
        first, last = int(event['U']), int(event['u'])
        if last < self.last or (last == self.last and (self.spot or self.synced)):
            return False
        if self.spot:
            ok = first <= self.last + 1 <= last
        elif not self.synced:
            ok = first <= self.last <= last
        else:
            ok = int(event['pu']) == self.last
        if first > last or not ok:
            raise OutOfSync('depth sequence gap')
        ts = int(event['E']) / 1000
        if self.samples and ts < self.samples[-1][0]:
            raise OutOfSync('depth clock regression')
        b0, qb0, a0, qa0, _, _ = self.top
        # Ignore deep updates outside the initialized range; re-bootstrap before
        # these unknown levels can enter top-five metrics.
        _merge(self.bids, (x for x in event['b'] if float(x[0]) >= self.floor))
        _merge(self.asks, (x for x in event['a'] if float(x[0]) <= self.ceiling))
        if len(self.bids) < self._min_bids or len(self.asks) < self._min_asks:
            raise OutOfSync('snapshot coverage exhausted')
        self.top = self._top()
        b, qb, a, qa, bd, ad = self.top
        # Best-quote OFI per exchange batch, not per individual order.
        ofi = (qb * (b >= b0) - qb0 * (b <= b0)
               - qa * (a <= a0) + qa0 * (a >= a0))
        if not self.synced:
            self.since = ts
        self.samples.append((ts, ofi, bd, ad))
        while self.samples[0][0] < ts - 300:
            self.samples.popleft()
        self.synced, self.last = True, last
        return True

    def features(self, now: float) -> dict:
        b, _, a, _, bd, ad = self.top
        recent = [s for s in self.samples if s[0] > now - 60]
        result = dict(bid=b, ask=a, spread_bps=(a - b) * 20000 / (a + b),
                      bid_depth=bd, ask_depth=ad, obi=(bd - ad) / (bd + ad),
                      ofi_1m=sum(s[1] for s in recent),
                      ofi_5m=sum(s[1] for s in self.samples if s[0] > now - 300))
        for i, side in ((2, 'bid'), (3, 'ask')):
            # Fraction of a prior top-five depth drawdown subsequently recovered.
            recovery = None
            if len(recent) >= 3:
                low_idx = min(range(len(recent)), key=lambda j: recent[j][i])
                low = recent[low_idx][i]
                peak = max(s[i] for s in recent[:low_idx + 1])
                if low <= 0.8 * peak:
                    recovery = (recent[-1][i] - low) / (peak - low)
            result[side + '_recovery'] = recovery
        return result
