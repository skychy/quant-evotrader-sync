"""挂单热力图（订单簿）+ 成交量分布。币安 U 本位永续公开接口，无需 key。

挂单热力图
  每 DEPTH_SEC 秒取一次对应市场的订单簿，按价位格子聚合：
  记下每个格子里的买单量、卖单量。按"分钟"存，页面再按当前周期折成列。
  币安不给历史挂单，只能从服务启动那刻开始攒。深度只覆盖现价附近
  （XAUUSDT 约 ±16 点），超出范围的价位没有数据，不画。
成交量分布
  取最近 VP_HOURS 小时的 1 分钟 K 线，把每根的成交量按 [最低, 最高] 平摊到价位格子里。
  给出 POC（成交量最大的价位）和 70% 价值区。这是按 K 线估的，不是逐笔成交。

给 AI 的文本只有数字和中性描述，不下结论。取不到的部分自动跳过。
"""
from __future__ import annotations
import json
import math
import os
import statistics
import threading
import time
from collections import defaultdict
from pathlib import Path

from . import binance_feed as F
from microstructure.profile import VP_HOURS, _fl, nice_bin, dynamic_profile, vp_calc

CACHE_FILE = Path(__file__).resolve().parent / ".heat_cache.jsonl"   # 挂单分钟桶存盘（已 gitignore）

DEPTH_SEC = 10            # 取挂单快照的间隔（秒）
KLINE_SEC = 30            # 刷新 1 分钟 K 线的间隔（秒）
HEAT_KEEP_H = 48          # 热力图保留多少小时
WALL_WINDOW_SEC = 300     # 给 AI 的挂单墙：取最近几秒的平均


# ---------------- 小工具 ----------------

def _dec(b: float) -> int:
    """格子大小需要几位小数。"""
    return 0 if b >= 1 else min(8, max(0, -math.floor(math.log10(b) + 1e-9)))


def _r3(x: float) -> float:
    return float(f"{x:.3g}")


def _rng(i: int, b: float, d: int) -> str:
    return f"{i * b:.{d}f}-{(i + 1) * b:.{d}f}"



# ---------------- 数据源 ----------------

class HeatFeed:
    def __init__(self, cache_path: Path | None = CACHE_FILE, *, feed=F):
        self.feed = feed
        self.api_prefix = getattr(feed, "API_PREFIX", "/fapi/v1")
        self.kline_limit = getattr(feed, "KLINE_LIMIT", 1500)
        self.depth_limit = getattr(feed, "DEPTH_LIMIT", 1000)
        self.lock = threading.RLock()
        self.cache_path = cache_path          # None = 不存盘（测试用）
        self._file_lock = threading.Lock()
        self._persisted: set[int] = set()     # 已经写进文件的分钟
        self.symbol = ""
        self.bin = 1.0
        self.gen = 0
        self.started_at = 0.0
        # 分钟 -> {格子序号: [买单量和, 卖单量和, 次数]}
        self.minutes: dict[int, dict[int, list]] = {}
        # 1 分钟 K 线：开盘秒 -> (high, low, volume, close)
        self.k1: dict[int, tuple] = {}
        self.last_depth: dict | None = None
        self._need_backfill = False
        self._vp_cache: dict = {}
        self._threads: list[threading.Thread] = []
        self._lifecycle = threading.Lock()
        self._stop = threading.Event()
        self._stop.set()
        self.error = ""

    # ---- 启停 / 切换品种 ----
    def start(self, symbol: str, price: float):
        with self._lifecycle:
            if not self._stop.is_set():
                return
            self.set_symbol(symbol, price)
            # 每次启动都分配新事件。旧 HTTP 请求即使晚于重启返回，也不能复活旧线程。
            self._stop = threading.Event()
            self._threads = [t for t in self._threads if t.is_alive()]
            for fn, name in ((self._depth_loop, "heat-depth"), (self._kline_loop, "heat-k1")):
                t = threading.Thread(target=fn, args=(self._stop,), name=name, daemon=True)
                t.start()
                self._threads.append(t)

    def stop(self, timeout: float = 1.0) -> bool:
        """停止本实例。返回 False 表示仍有在途请求，结果作废，不关闭共享行情客户端。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._lifecycle:
            with self.lock:
                if not self._stop.is_set():
                    self._stop.set()
                    self.gen += 1
                    self.symbol = ""
            threads = list(self._threads)
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lifecycle:
            self._threads = [t for t in self._threads if t.is_alive()]
            return not any(t.is_alive() for t in threads)

    def set_symbol(self, symbol: str, price: float):
        """换品种：清空内存里的数据，再从存盘文件读回这个品种之前攒的。"""
        with self.lock:
            self.symbol = symbol
            self.bin = nice_bin(price) if price and price > 0 else 1.0
            self.gen += 1
            self.minutes = {}
            self.k1 = {}
            self.last_depth = None
            self.started_at = time.time()
            self._need_backfill = True
            self._vp_cache = {}
            self._persisted = set()
            self.error = ""
        try:
            self._load_cache(symbol)
        except Exception as e:                  # 读不出来不影响使用，只是重新攒
            self.error = f"读取存盘的挂单数据失败：{e}"

    # ---- 存盘 / 读回 ----
    def _load_cache(self, symbol: str):
        p = self.cache_path
        if p is None or not p.exists():
            return
        cut = time.time() - HEAT_KEEP_H * 3600
        now_min = int(time.time() // 60) * 60
        recs = []
        with self._file_lock:
            with p.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("s") == symbol and cut <= d.get("m", 0) < now_min:
                        recs.append(d)
        if not recs:
            return
        b_saved = float(recs[-1].get("b", 0) or 0)       # 用最近一次存的格子大小，免得价格变了格子对不上
        with self.lock:
            if b_saved <= 0 or not (0.25 <= b_saved / self.bin <= 4):
                return                                    # 差太多就不用，重新攒
            self.bin = b_saved
            for d in recs:
                if float(d.get("b", 0) or 0) != b_saved:
                    continue
                m = int(d["m"])
                if m in self.minutes:
                    continue
                self.minutes[m] = {int(i): [float(bq), float(aq), int(c)] for i, bq, aq, c in d["c"]}
                self._persisted.add(m)

    def _persist_new(self):
        """把已经走完的分钟桶追加写进文件（当前这一分钟还在攒，先不写）。"""
        p = self.cache_path
        if p is None:
            return
        cur = int(time.time() // 60) * 60
        with self.lock:
            gen, sym, b = self.gen, self.symbol, self.bin
            todo = sorted((m, [[i, round(v[0], 3), round(v[1], 3), v[2]] for i, v in row.items()])
                          for m, row in self.minutes.items()
                          if m < cur and m not in self._persisted)
        if not todo or not sym:
            return
        text = "".join(json.dumps({"s": sym, "b": b, "m": m, "c": c}, separators=(",", ":")) + "\n"
                       for m, c in todo)
        with self._file_lock:
            with p.open("a", encoding="utf-8") as f:
                f.write(text)
        with self.lock:
            if gen == self.gen:                           # 中途换了品种就别标记了
                self._persisted.update(m for m, _ in todo)

    def _compact_cache(self):
        """去掉文件里太老的行，免得文件一直变大。"""
        p = self.cache_path
        if p is None or not p.exists():
            return
        cut = time.time() - HEAT_KEEP_H * 3600
        with self._file_lock:
            keep = []
            with p.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        if json.loads(line).get("m", 0) >= cut:
                            keep.append(line)
                    except ValueError:
                        continue
            tmp = p.with_suffix(".tmp")
            tmp.write_text("".join(keep), encoding="utf-8")
            os.replace(tmp, p)

    # ---- 后台线程 ----
    def _depth_loop(self, stop: threading.Event):
        n = 0
        try:
            self._compact_cache()
        except Exception:
            pass
        while not stop.is_set():
            t0 = time.time()
            try:
                with self.lock:
                    if stop.is_set():
                        return
                    sym, gen = self.symbol, self.gen
                if sym:
                    d = self.feed._get(self.api_prefix + "/depth", {"symbol": sym, "limit": self.depth_limit})
                    if stop.is_set():
                        return
                    self._ingest_depth(d, t0, gen)
                    with self.lock:
                        if gen == self.gen:
                            self.error = ""
                if stop.is_set():
                    return
                n += 1
                if n % 6 == 0:
                    self._prune()
                    self._persist_new()
                if n % 2160 == 0:                         # 大约每 6 小时整理一次文件
                    self._compact_cache()
            except Exception as e:
                with self.lock:
                    if gen == self.gen:
                        self.error = f"挂单数据取不到：{e}"
            stop.wait(max(1.0, DEPTH_SEC - (time.time() - t0)))

    def _kline_loop(self, stop: threading.Event):
        while not stop.is_set():
            try:
                with self.lock:
                    if stop.is_set():
                        return
                    sym, gen, need = self.symbol, self.gen, self._need_backfill
                if sym:
                    if need:
                        self._backfill(sym, gen)
                    else:
                        self._refresh_k1(sym, gen)
            except Exception as e:
                with self.lock:
                    if gen == self.gen:
                        self.error = f"成交量数据取不到：{e}"
            stop.wait(KLINE_SEC)

    def _backfill(self, sym: str, gen: int):
        want = VP_HOURS * 60
        got: dict[int, tuple] = {}
        end_ms = None
        while len(got) < want:
            with self.lock:
                if gen != self.gen:
                    return
            params = {"symbol": sym, "interval": "1m", "limit": self.kline_limit}
            if end_ms is not None:
                params["endTime"] = end_ms
            raw = self.feed._get(self.api_prefix + "/klines", params)
            with self.lock:
                if gen != self.gen:
                    return
            if not raw:
                break
            for k in raw:
                if int(k[0]) // 1000 + 60 > time.time():
                    continue
                got[int(k[0]) // 1000] = (float(k[2]), float(k[3]), float(k[5]), float(k[4]))
            end_ms = int(raw[0][0]) - 1
            if len(raw) < self.kline_limit:
                break
        with self.lock:
            if gen != self.gen:
                return
            self.k1.update(got)
            self._need_backfill = False

    def _refresh_k1(self, sym: str, gen: int):
        with self.lock:
            if gen != self.gen:
                return
            newest = max(self.k1) if self.k1 else 0
        gap_min = int((time.time() - newest) // 60) + 2
        raw = self.feed._get(self.api_prefix + "/klines", {"symbol": sym, "interval": "1m",
                                         "limit": max(5, min(1000, gap_min))})
        with self.lock:
            if gen != self.gen:
                return
            for k in raw:
                if int(k[0]) // 1000 + 60 > time.time():
                    continue
                self.k1[int(k[0]) // 1000] = (float(k[2]), float(k[3]), float(k[5]), float(k[4]))
            cut = time.time() - VP_HOURS * 3600 - 120
            for t in [t for t in self.k1 if t < cut]:
                del self.k1[t]

    def _prune(self):
        cut = time.time() - HEAT_KEEP_H * 3600
        with self.lock:
            for m in [m for m in self.minutes if m < cut]:
                del self.minutes[m]

    # ---- 挂单快照入库 ----
    def _ingest_depth(self, d: dict, now: float, gen: int):
        bids = [(float(p), float(q)) for p, q in d.get("bids", [])]
        asks = [(float(p), float(q)) for p, q in d.get("asks", [])]
        if not bids or not asks:
            return
        with self.lock:
            if gen != self.gen:
                return
            b = self.bin
        # 最外层的格子只盖了一部分（再外面的档位没返回），不要，免得量被低估
        first = _fl(bids[-1][0], b) + 1
        last = _fl(asks[-1][0], b) - 1
        if last < first:
            return
        bid_q: dict[int, float] = defaultdict(float)
        ask_q: dict[int, float] = defaultdict(float)
        for p, q in bids:
            bid_q[_fl(p, b)] += q
        for p, q in asks:
            ask_q[_fl(p, b)] += q
        minute = int(now // 60) * 60
        with self.lock:
            if gen != self.gen:
                return
            row = self.minutes.setdefault(minute, {})
            for i in range(first, last + 1):
                cell = row.get(i)
                if cell is None:
                    cell = row[i] = [0.0, 0.0, 0]
                cell[0] += bid_q.get(i, 0.0)
                cell[1] += ask_q.get(i, 0.0)
                cell[2] += 1
            self.last_depth = {"t": int(now), "lo": bids[-1][0], "hi": asks[-1][0]}

    # ---- 给页面 ----
    def _columns(self, col_sec: int, since: int) -> list:
        """把分钟桶折成列。每个格子给一个带符号的数：正=买单为主，负=卖单为主，绝对值=平均挂单量。"""
        agg: dict[int, dict[int, list]] = {}
        with self.lock:
            for m, row in self.minutes.items():
                if m < since:
                    continue
                cs = m // col_sec * col_sec
                if cs < since:
                    continue
                tgt = agg.setdefault(cs, {})
                for i, (bq, aq, c) in row.items():
                    t = tgt.get(i)
                    if t is None:
                        tgt[i] = [bq, aq, c]
                    else:
                        t[0] += bq; t[1] += aq; t[2] += c
        out = []
        for cs in sorted(agg):
            cells = []
            for i, (bq, aq, c) in agg[cs].items():
                if c <= 0:
                    continue
                b_avg, a_avg = bq / c, aq / c
                tot = b_avg + a_avg
                if tot <= 0:
                    continue
                cells.append([i, _r3(tot) if b_avg >= a_avg else -_r3(tot)])
            out.append({"t": cs, "c": cells})
        return out

    def profile(self, hours: int | None = None) -> dict | None:
        hours = hours or VP_HOURS
        now = time.time()
        with self.lock:
            hit = self._vp_cache.get(hours)
            if hit and hit[1] == self.gen and now - hit[0] < 5:
                return hit[2]
            cut = now - hours * 3600
            bars = [v for t, v in self.k1.items() if t >= cut]
            b0, gen = self.bin, self.gen
        res = vp_calc(bars, b0, hours)
        with self.lock:
            if gen == self.gen:
                self._vp_cache[hours] = (now, gen, res)
        return res

    def profile_data(self, price: float | None, atr: float | None) -> dict:
        """仅使用已收盘的连续分钟线，阻断过期或缺口数据。"""
        end = int(time.time() // 60) * 60
        with self.lock:
            # 分钟线轮询与整点不一定同步，允许落后一次，并保留实际截止时刻。
            if end - 60 not in self.k1:
                end -= 60
            bars = []
            for t in range(end - 60, end - VP_HOURS * 3600 - 1, -60):
                row = self.k1.get(t)
                if not row or len(row) < 4:
                    break
                bars.append(row)
        result = dynamic_profile(bars[::-1], price, atr, seconds=60)
        if result:
            result["as_of"] = end
        return result

    def payload(self, tf_sec: int, since: int, price: float | None) -> dict:
        col_sec = max(60, tf_sec // 5)
        with self.lock:
            key = f"{self.symbol}:{tf_sec}:{self.gen}:{int(self.started_at)}"
            b, ld, err = self.bin, self.last_depth, self.error
        vp = self.profile()
        if vp:
            vp = {k: v for k, v in vp.items() if not k.startswith("_")}
        return {"key": key, "bin": b, "col_sec": col_sec, "step": tf_sec,
                "cols": self._columns(col_sec, since), "vp": vp, "price": price,
                "depth": ld, "ts": int(time.time()), "error": err}

    # ---- 给 AI：只给数字和中性描述 ----
    def _recent_minutes(self, since: float) -> dict[int, dict]:
        """拷出 since 之后的分钟桶（持锁拷贝，不和入库线程抢）。"""
        with self.lock:
            return {m: {i: (v[0], v[1], v[2]) for i, v in row.items()}
                    for m, row in self.minutes.items() if m >= since}

    @staticmethod
    def _avg_rows(rows) -> dict[int, tuple]:
        """多个分钟桶求平均：格子 -> (平均买单量, 平均卖单量)。"""
        agg: dict[int, list] = {}
        for row in rows:
            for i, (bq, aq, c) in row.items():
                t = agg.get(i)
                if t is None:
                    agg[i] = [bq, aq, c]
                else:
                    t[0] += bq; t[1] += aq; t[2] += c
        return {i: (v[0] / v[2], v[1] / v[2]) for i, v in agg.items() if v[2] > 0}

    def _wall_text(self, price: float, atr: float | None) -> str:
        now = time.time()
        W = WALL_WINDOW_SEC
        lo_m = int((now - W) // 60) * 60
        mins = self._recent_minutes(now - 2400)              # 最近 40 分钟，用来数"持续了多久"
        with self.lock:
            b, ld = self.bin, self.last_depth
        avg = self._avg_rows([r for m, r in mins.items() if m >= lo_m])
        tot = [x + y for x, y in avg.values() if x + y > 0]
        if len(tot) < 8:
            return ""
        med = statistics.median(tot)
        if med <= 0:
            return ""
        prev_rows = [r for m, r in mins.items() if lo_m - W <= m < lo_m]
        prev = self._avg_rows(prev_rows) if len(prev_rows) >= 3 else {}   # 前 5 分钟，没攒够就不比
        pi = _fl(price, b)
        d = _dec(b)
        # 实际攒了多少张快照（每个分钟桶取其中最多的一格的次数，再相加），据此说"平均了多久"
        n_snap = sum(max((c for _, _, c in row.values()), default=0)
                     for m, row in mins.items() if m >= lo_m)
        span = n_snap * DEPTH_SEC
        head = ("当前快照" if span < 30 else
                f"近{int(span)}秒平均" if span < 60 else f"近{span / 60:.0f}分钟平均")
        wmin = W // 60

        # 每个分钟桶的"普通档位"：用来判断某个格子是不是一直比别人高
        med_m = {}
        for m, row in mins.items():
            ts_ = [(bq + aq) / c for bq, aq, c in row.values() if c > 0 and bq + aq > 0]
            if len(ts_) >= 8:
                med_m[m] = statistics.median(ts_)
        order = sorted(mins, reverse=True)                   # 新 -> 旧

        def persist(i: int, side: int) -> int:               # side 0=买 1=卖；连续几分钟 >= 2 倍中位数
            n, last_m = 0, None
            for m in order:
                if last_m is not None and last_m - m > 120:  # 中间断档就不算连续
                    break
                cell, mm = mins[m].get(i), med_m.get(m)
                if not cell or not mm or cell[2] <= 0 or cell[side] / cell[2] < 2 * mm:
                    break
                n += 1
                last_m = m
            return n

        def one(q: float, i: int, side: int) -> str:
            mid = (i + 0.5) * b
            s = f"{_rng(i, b, d)}（量{q:.0f}，约为中位数的{q / med:.0f}倍，距现价{mid - price:+.{d}f}"
            n = persist(i, side)
            if n >= 40:
                s += "，40分钟以上高于中位数2倍"
            elif n >= 3:                                      # 不到 3 个分钟桶说明攒的时间不够，不写
                s += f"，已连续约{n}分钟高于中位数2倍"
            pq = prev.get(i, (0.0, 0.0))[side] if prev else 0.0
            if pq > 0:
                s += f"，较前{wmin}分钟{(q - pq) / pq * 100:+.0f}%"
            return s + "）"

        TH = 2.0                                             # 至少是中位数的几倍才算"墙"
        b_all = sorted(((bq, i) for i, (bq, aq) in avg.items() if i < pi and bq > 0), reverse=True)
        a_all = sorted(((aq, i) for i, (bq, aq) in avg.items() if i > pi and aq > 0), reverse=True)
        below = [x for x in b_all[:2] if x[0] >= TH * med]
        above = [x for x in a_all[:2] if x[0] >= TH * med]
        parts = []
        if below:
            parts.append("买单 " + "、".join(one(q, i, 0) for q, i in below))
        if above:
            parts.append("卖单 " + "、".join(one(q, i, 1) for q, i in above))
        lines = []
        if parts:
            lines.append(f"挂单墙({head}，每格{b:g})：" + "；".join(parts))
        else:
            mb = b_all[0][0] / med if b_all else 0.0
            ma = a_all[0][0] / med if a_all else 0.0
            lines.append(f"挂单墙({head}，每格{b:g})：没有超过中位数{TH:g}倍的价位"
                         f"（买方最大{mb:.1f}倍，卖方最大{ma:.1f}倍）")

        # 现价上下 1 个 ATR 内，买单总量 / 卖单总量
        if atr and atr > 0:
            lo_i, hi_i = _fl(price - atr, b), _fl(price + atr, b)

            def band(av):
                B = sum(av[i][0] for i in range(lo_i, pi) if i in av)
                A = sum(av[i][1] for i in range(pi + 1, hi_i + 1) if i in av)
                return B, A
            B, A = band(avg)
            if B > 0 and A > 0:
                s = f"现价±1ATR内挂单量：买{B:.0f}/卖{A:.0f}（买卖比{B / A:.2f}"
                if prev:
                    Bp, Ap = band(prev)
                    if Bp > 0 and Ap > 0:
                        s += f"，前{wmin}分钟{Bp / Ap:.2f}"
                s += "）"
                if ld and (ld["lo"] > price - atr or ld["hi"] < price + atr):
                    s += f"，快照只覆盖{ld['lo']:.{d}f}-{ld['hi']:.{d}f}"
                lines.append(s)
        return "\n".join(lines)

    def _vp_text(self, price: float, atr: float | None) -> str:
        vp = self.profile()
        if not vp:
            return ""
        vb = vp["bin"]
        d = _dec(vb)
        poc, val, vah = vp["poc"], vp["val"], vp["vah"]
        where = "在价值区上方" if price > vah else "在价值区下方" if price < val else "在价值区内"
        rows = vp["rows"]
        up = sum(v for i, v in rows if (i + 0.5) * vb > price)
        dn = sum(v for i, v in rows if (i + 0.5) * vb < price)
        s = (f"成交量分布(近{vp['hours']}小时，每格{vb:g}，按1分钟K线估算)："
             f"POC {poc:.{d}f}；价值区(70%成交量) {val:.{d}f}-{vah:.{d}f}；"
             f"现价{price:.2f}{where}，距POC {price - poc:+.2f}")
        if up + dn > 0:
            s += f"；现价上方成交量占{up / (up + dn) * 100:.0f}%、下方占{dn / (up + dn) * 100:.0f}%"
        lines = [s]

        p8 = self.profile(8)                                 # 再给一个短窗口，看最近重心有没有移动
        if p8:
            b8 = p8["bin"]
            d8 = _dec(b8)
            lines.append(f"近8小时分布(每格{b8:g})：POC {p8['poc']:.{d8}f}；"
                         f"价值区 {p8['val']:.{d8}f}-{p8['vah']:.{d8}f}")

        det = []
        hv = vp.get("_hvn") or []
        if atr and atr > 0:
            hv = [h for h in hv if abs((h[0] + 0.5) * vb - price) <= 3 * atr]
        else:
            hv = sorted(hv, key=lambda h: abs((h[0] + 0.5) * vb - price))
        hv = hv[:3]
        if hv:
            det.append("高成交量价位 " + "、".join(f"{_rng(i, vb, d)}(占{pct:.1f}%)" for i, pct in hv))
        if atr and atr > 0 and rows:
            rd = {i: v for i, v in rows}
            mean_nz = sum(rd.values()) / len(rd)
            lo_i = max(min(rd), _fl(price - 3 * atr, vb))
            hi_i = min(max(rd), _fl(price + 3 * atr, vb))
            runs, cur = [], None
            for i in range(lo_i, hi_i + 1):                  # 连续几格成交量都很低 = 价格很少在这里停留
                if rd.get(i, 0.0) <= 0.3 * mean_nz:
                    cur = [i, i] if cur is None else [cur[0], i]
                elif cur is not None:
                    runs.append(cur)
                    cur = None
            if cur is not None:
                runs.append(cur)
            runs = [r for r in runs if r[1] - r[0] + 1 >= 2]
            runs.sort(key=lambda r: abs((r[0] + r[1] + 1) / 2 * vb - price))
            if runs:
                det.append("低成交量带(量≤均值30%) " + "、".join(
                    f"{r[0] * vb:.{d}f}-{(r[1] + 1) * vb:.{d}f}" for r in runs[:2]))
        if det:
            lines.append("现价上下3ATR内：" + "；".join(det))
        return "\n".join(lines)

    def ai_text(self, price: float | None, atr: float | None) -> str:
        if not price:
            return ""
        parts = []
        for fn in (lambda: self._wall_text(price, atr), lambda: self._vp_text(price, atr)):
            try:
                t = fn()
            except Exception:
                t = ""
            if t:
                parts.append(t)
        return "\n".join(parts)
