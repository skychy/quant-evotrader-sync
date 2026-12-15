# -*- coding: utf-8 -*-
"""行情数据：币安 U 本位永续公开 K 线（无需 API Key）+ 本地缓存 + 合成数据。

只调用公开 GET 行情接口，任何模式下都不会触达账户/下单接口。
数据下载后缓存为 JSON，盘中反复进化不重复拉取。

合成数据用于离线测试与无外网环境的冒烟验证：
确定性随机游走 + 趋势段 + 波动聚集，仅用于验证流程，不代表真实行情。
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("tradeagent.evolve.market")

BINANCE_FAPI = "https://data-api.binance.vision"   # 默认现货公开镜像（无 Key、支持分页）
# 公开现货镜像（无需 Key、支持 startTime 分页，国内/服务器环境更易直连）
BINANCE_SPOT = "https://data-api.binance.vision"
WEEX_CONTRACT = "https://api-contract.weex.com"
_INTERVAL_SEC = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
                 "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
                 "8h": 28800, "12h": 43200, "1d": 86400}
WEEX_INTERVALS = frozenset({"1m", "5m", "15m", "30m", "1h", "4h",
                            "12h", "1d", "1w"})
WEEX_MAX_BARS = 1000
# WEEX 翻页安全上限：limit 超过单页上限时用 endTime 向前翻页（1000 根/页 × 12 = 1.2 万根）
WEEX_MAX_PAGES = 12
# E7：币安单次 K 线请求上限（fapi/v1/klines 硬上限 1500，实际取 1000 留余量）。
# 超过该上限时 fetch_binance_klines() 用 startTime 向前翻页拼接。
BINANCE_MAX_BARS = 1000
# 翻页安全上限：防止服务端异常导致无限循环（1000 根/页 × 100 = 10 万根）
BINANCE_MAX_PAGES = 100


class MarketError(RuntimeError):
    pass


def _install_dns_seed(host: str, ips: list[str]) -> bool:
    """仅对指定 WEEX 域名注入种子 IP；复用控制台 dnsfix，失败不影响其它域名。"""
    if not host or not ips:
        return False
    try:
        from tradeagent import dnsfix          # 部署在控制台内时可用
        return dnsfix.install({host: [str(x) for x in ips if str(x).strip()]})
    except Exception as exc:  # noqa: BLE001
        log.warning("WEEX DNS 种子安装失败（继续用系统 DNS）：%s", exc)
        return False


def _http_get_json(url: str, params: dict, timeout: float = 15.0,
                   *, seed_host: str = "", seed_ips: list[str] | None = None) -> object:
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": "tradeagent-evolve/1.0"})

    def _get() -> object:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        return _get()
    except (urllib.error.URLError, TimeoutError, OSError) as first:
        # 直连失败后再装种子重试一次：DNS 污染时第一次必然超时/解析错。
        if not (seed_host and seed_ips and str(url).startswith("https://")):
            raise MarketError(f"行情请求失败：{first}") from first
        if not _install_dns_seed(seed_host, list(seed_ips)):
            raise MarketError(f"行情请求失败：{first}") from first
        try:
            return _get()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MarketError(f"行情请求失败（DNS 种子重试后）：{exc}") from exc


def _parse_binance_raw(raw: list, now_ms: int) -> list[dict]:
    """把币安 klines 原始行解析成统一 bar dict，只保留已收盘 bar。"""
    bars: list[dict] = []
    for k in raw:
        close_ms = int(k[6])
        if close_ms >= now_ms:      # 还没收盘的 bar 不参与进化
            continue
        bars.append({
            "t": int(k[0]) // 1000,
            "o": float(k[1]), "h": float(k[2]),
            "l": float(k[3]), "c": float(k[4]),
            "v": float(k[5]),
        })
    return bars


def _fetch_binance_page(symbol: str, interval: str, limit: int,
                        timeout: float, base_url: str,
                        start_ms: int | None) -> list:
    """单页请求。start_ms 非空时用 startTime 从该时刻起向后取。"""
    params: dict = {"symbol": symbol.upper(), "interval": interval,
                    "limit": limit}
    if start_ms is not None:
        params["startTime"] = start_ms
    base = str(base_url).rstrip("/")
    path = "/api/v3/klines" if "data-api.binance.vision" in base else "/fapi/v1/klines"
    raw = _http_get_json(
        base + path,
        params, timeout=timeout)
    if not isinstance(raw, list):
        raise MarketError(f"行情返回非列表：{symbol} {interval}")
    return raw


def fetch_binance_klines(symbol: str, interval: str, limit: int = 1500,
                         timeout: float = 15.0,
                         base_url: str = BINANCE_FAPI) -> list[dict]:
    """拉取币安合约公开 K 线，只保留已收盘的 bar。

    E7：支持 limit > BINANCE_MAX_BARS 的分页拉取。Binance 单次硬上限 1500 根，
    limit 超过该值时用 startTime 向过去翻页：每页取 BINANCE_MAX_BARS 根，
    拼接到凑够 limit 或拉满 BINANCE_MAX_PAGES 页为止。结果按时间升序去重，
    并只保留最近 limit 根。
    base_url 可在配置中覆盖（部署环境如需走可用镜像/域名时使用）。
    """
    limit = max(50, min(int(limit), BINANCE_MAX_BARS * BINANCE_MAX_PAGES))
    now_ms = int(time.time() * 1000)

    # 单页即可满足：走原有路径（行为与旧实现一致）
    if limit <= BINANCE_MAX_BARS:
        raw = _fetch_binance_page(symbol, interval, limit, timeout, base_url, None)
        if not raw:
            raise MarketError(f"行情返回为空：{symbol} {interval}")
        bars = _parse_binance_raw(raw, now_ms)
        if len(bars) < 50:
            raise MarketError(f"已收盘 K 线不足：{symbol} {interval}")
        return bars

    # E7 分页：先取最新一页，再以「上一页最早一根再往前」为 startTime 回翻。
    step_ms = _INTERVAL_SEC.get(interval, 900) * 1000
    latest_raw = _fetch_binance_page(symbol, interval, BINANCE_MAX_BARS,
                                     timeout, base_url, None)
    if not latest_raw:
        raise MarketError(f"行情返回为空：{symbol} {interval}")
    collected: list[dict] = _parse_binance_raw(latest_raw, now_ms)
    earliest_ms = min(int(k[0]) for k in latest_raw)
    pages = 1
    while len(collected) < limit and pages < BINANCE_MAX_PAGES:
        next_start = earliest_ms - BINANCE_MAX_BARS * step_ms
        if next_start <= 0:
            break
        page_raw = _fetch_binance_page(symbol, interval, BINANCE_MAX_BARS,
                                       timeout, base_url, next_start)
        if not isinstance(page_raw, list) or not page_raw:
            break
        page_earliest = min(int(k[0]) for k in page_raw)
        if page_earliest >= earliest_ms:
            break   # 未向前推进（服务端异常/已到上市起点），防死循环
        collected.extend(_parse_binance_raw(page_raw, now_ms))
        earliest_ms = page_earliest
        pages += 1

    by_t: dict[int, dict] = {b["t"]: b for b in collected}
    ordered = [by_t[t] for t in sorted(by_t)]
    if len(ordered) < 50:
        raise MarketError(f"已收盘 K 线不足：{symbol} {interval}"
                          f"（分页后 {len(ordered)} 根）")
    return ordered[-limit:]


def _norm_weex_symbol(symbol: str) -> str:
    s = str(symbol or "").upper().split(":")[0]
    return "".join(ch for ch in s if ch.isalnum())


def _parse_weex_raw(raw, now_ms: int, step_ms: int) -> list[dict]:
    """WEEX 返回解析：统一升序、筛掉未收盘那根。"""
    def _pick(row, index: int, keys: tuple[str, ...]):
        if isinstance(row, dict):
            for key in keys:
                if row.get(key) is not None:
                    return row[key]
            return None
        return row[index] if len(row) > index else None

    out: list[dict] = []
    for row in raw or []:
        try:
            t = int(float(_pick(row, 0, ("t", "time", "openTime", "ts"))))
            o = float(_pick(row, 1, ("o", "open")))
            h = float(_pick(row, 2, ("h", "high")))
            l = float(_pick(row, 3, ("l", "low")))
            c = float(_pick(row, 4, ("c", "close")))
            v = float(_pick(row, 5, ("v", "volume", "vol")) or 0.0)
            close_ms = int(float(_pick(row, 6, ("closeTime", "close_time")) or
                                 (t + step_ms)))
        except (TypeError, ValueError):
            continue
        if close_ms >= now_ms:
            continue
        out.append({"t": t // 1000, "o": o, "h": h, "l": l, "c": c, "v": v})
    out.sort(key=lambda x: x["t"])
    dedup: list[dict] = []
    for bar in out:
        if dedup and bar["t"] == dedup[-1]["t"]:
            dedup[-1] = bar
        else:
            dedup.append(bar)
    return dedup


def _fetch_weex_page(symbol: str, interval: str, limit: int, timeout: float,
                     base_url: str, seed_ips: list[str] | None,
                     end_ms: int | None) -> list:
    """单页 WEEX 请求。end_ms 非空时用 endTime 向过去翻页。"""
    url = str(base_url or WEEX_CONTRACT).rstrip("/") + "/capi/v3/market/klines"
    parsed = urllib.parse.urlparse(url)
    params = {"symbol": _norm_weex_symbol(symbol), "interval": interval,
              "limit": str(limit)}
    if end_ms is not None:
        params["endTime"] = str(int(end_ms))
    raw = _http_get_json(url, params, timeout=timeout,
                         seed_host=parsed.hostname or "", seed_ips=seed_ips)
    if isinstance(raw, dict):
        raw = raw.get("data") or raw.get("result") or raw.get("rows") or []
    return raw if isinstance(raw, list) else []


def fetch_weex_klines(symbol: str, interval: str, limit: int = 1000,
                      timeout: float = 15.0,
                      base_url: str = WEEX_CONTRACT,
                      seed_ips: list[str] | None = None) -> list[dict]:
    """WEEX 合约公开 K 线（无 Key、无签名），只保留已收盘 bar。

    WEEX 返回时间倒序、数值为字符串；这里统一升序并筛掉未收盘那根。
    直连失败时对 api-contract.weex.com 注入种子 IP 再试一次。
    limit 超过单页上限（1000）时用 endTime 向过去翻页拼接；若服务端不支持
    endTime（页面未向前推进）则自动停止，返回已取到的部分，不报错。
    """
    interval = str(interval or "").strip()
    if interval not in WEEX_INTERVALS:
        raise MarketError(
            f"WEEX 不支持周期 {interval!r}，可选：{', '.join(sorted(WEEX_INTERVALS))}")
    limit = max(50, min(int(limit), WEEX_MAX_BARS * WEEX_MAX_PAGES))
    now_ms = int(time.time() * 1000)
    step_ms = _INTERVAL_SEC.get(interval, 900) * 1000

    raw = _fetch_weex_page(symbol, interval, min(limit + 1, WEEX_MAX_BARS),
                           timeout, base_url, seed_ips, None)
    if not raw:
        raise MarketError(f"WEEX 行情返回为空：{symbol} {interval}")
    collected = _parse_weex_raw(raw, now_ms, step_ms)
    earliest_ms = min(int(float(r[0] if not isinstance(r, dict)
                                else (r.get("t") or r.get("time") or 0)))
                      for r in raw) if raw else 0
    pages = 1
    # 分页：以「上一页最早一根再往前」为 endTime 回翻。
    # 注意：WEEX 的 klines 实测忽略 startTime/endTime，翻页通常拿回同一批数据，
    # 下面的 page_earliest >= earliest_ms 会立刻 break，不会死循环也不会浪费请求。
    while (limit > WEEX_MAX_BARS and len(collected) < limit
           and pages < WEEX_MAX_PAGES and earliest_ms > 0):
        next_end = earliest_ms - step_ms
        page_raw = _fetch_weex_page(symbol, interval, WEEX_MAX_BARS,
                                    timeout, base_url, seed_ips, next_end)
        if not page_raw:
            break
        try:
            page_earliest = min(int(float(r[0] if not isinstance(r, dict)
                                          else (r.get("t") or r.get("time") or 0)))
                                for r in page_raw)
        except (TypeError, ValueError):
            break
        if page_earliest >= earliest_ms:
            break   # 未向前推进（服务端不支持 endTime），防死循环
        collected.extend(_parse_weex_raw(page_raw, now_ms, step_ms))
        earliest_ms = page_earliest
        pages += 1

    by_t: dict[int, dict] = {b["t"]: b for b in collected}
    ordered = [by_t[t] for t in sorted(by_t)]
    # 阈值放宽到 45：WEEX 单页常回 50 根、滤掉最新未收盘那根后恰 49，
    # 若按 50 判定会误报"不足"。45 留出余量，45 根已足够回测/实盘判周期。
    if len(ordered) < 45:
        raise MarketError(f"WEEX 已收盘 K 线不足：{symbol} {interval}"
                          f"（{len(ordered)} 根）")
    return ordered[-limit:]


def _console_dirs(console_data_dir: str, cache_dir: Path) -> list[Path]:
    out: list[Path] = []
    for raw in (console_data_dir, os.environ.get("TRADE_BACKTEST_DIR", "")):
        if raw:
            out.append(Path(raw))
    out.extend([
        Path.cwd() / "backtest_data",
        Path(cache_dir).parent / "backtest_data",
        Path(cache_dir).parent.parent / "backtest_data",
    ])
    seen: set[str] = set()
    uniq: list[Path] = []
    for path in out:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            uniq.append(path)
    return uniq


def _console_file(symbol: str, interval: str, console_data_dir: str,
                  cache_dir: Path) -> tuple[Path, list[Path]]:
    raw_symbol = str(symbol or "").upper()
    joined = "".join(ch for ch in raw_symbol.split(":")[0] if ch.isalnum())
    base = joined[:-4] if joined.endswith("USDT") and len(joined) > 4 else joined
    stems = [joined, f"{base}_USDT", base]
    names: list[str] = []
    for stem in stems:
        for suffix in (".csv", ".json"):
            for candidate in (f"{stem}_{interval}{suffix}",
                              f"{stem.upper()}_{interval}{suffix}",
                              f"{stem.lower()}_{interval}{suffix}"):
                if candidate not in names:
                    names.append(candidate)
    dirs = _console_dirs(console_data_dir, cache_dir)
    for directory in dirs:
        if not directory.is_dir():
            continue
        for name in names:
            path = directory / name
            if path.is_file():
                return path, dirs
        wanted = {n.lower() for n in names}
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.name.lower() in wanted:
                return path, dirs
    raise MarketError(
        "控制台历史数据文件不存在："
        f"{raw_symbol} {interval}；已查找 {', '.join(str(d) for d in dirs)}；"
        "可在数据源设置里指定 console_data_dir")


def _bar_from_mapping(row: dict) -> dict | None:
    def pick(*keys):
        for key in keys:
            if row.get(key) is not None:
                return row[key]
        return None
    try:
        t = pick("t", "time", "ts", "timestamp", "openTime", "open_time")
        o = pick("o", "open")
        h = pick("h", "high")
        l = pick("l", "low")
        c = pick("c", "close")
        v = pick("v", "volume", "vol") or 0.0
        t = float(t)
        if t < 1e11:            # 秒 → 毫秒，统一按毫秒处理
            t *= 1000.0
        return {"t": int(t) // 1000, "o": float(o), "h": float(h),
                "l": float(l), "c": float(c), "v": float(v)}
    except (TypeError, ValueError):
        return None


def fetch_console_klines(symbol: str, interval: str, limit: int,
                         console_data_dir: str = "",
                         cache_dir: Path | None = None) -> list[dict]:
    """读控制台本地历史数据（backtest_data/*.csv|json），只读、不触网。"""
    if interval not in _INTERVAL_SEC:
        raise MarketError(f"不支持的周期 {interval!r}")
    path, _ = _console_file(symbol, interval,
                            console_data_dir,
                            Path(cache_dir or Path.cwd() / "klines"))
    try:
        if path.suffix.lower() == ".json":
            doc = json.loads(path.read_text(encoding="utf-8"))
            rows = doc.get("bars") or doc.get("data") or doc.get("candles") or [] \
                if isinstance(doc, dict) else doc
        else:
            rows = []
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                for row in csv.reader(fh):
                    if not row:
                        continue
                    try:
                        float(row[0])
                    except (TypeError, ValueError):
                        continue      # 表头
                    rows.append(row)
    except (OSError, json.JSONDecodeError) as exc:
        raise MarketError(f"控制台数据文件读取失败：{path}：{exc}") from exc
    if not isinstance(rows, list) or not rows:
        raise MarketError(f"控制台数据文件为空：{path}")

    now = int(time.time())
    step = _INTERVAL_SEC.get(interval, 900)
    bars: list[dict] = []
    for row in rows:
        if isinstance(row, dict):
            bar = _bar_from_mapping(row)
        elif isinstance(row, (list, tuple)) and len(row) >= 5:
            try:
                t = float(row[0])
                if t < 1e11:
                    t *= 1000.0
                bar = {"t": int(t) // 1000, "o": float(row[1]),
                       "h": float(row[2]), "l": float(row[3]),
                       "c": float(row[4]),
                       "v": float(row[5]) if len(row) > 5 else 0.0}
            except (TypeError, ValueError):
                bar = None
        else:
            bar = None
        if not bar or bar["t"] <= 0 or bar["t"] + step > now:
            continue
        bars.append(bar)
    if len(bars) < 50:
        raise MarketError(f"控制台数据已收盘 K 线不足：{symbol} {interval}"
                          f"（{len(bars)} 根，文件 {path.name}）")
    bars.sort(key=lambda x: x["t"])
    dedup: list[dict] = []
    for bar in bars:
        if dedup and bar["t"] == dedup[-1]["t"]:
            dedup[-1] = bar
        else:
            dedup.append(bar)
    return dedup[-max(50, int(limit)):]


def cache_path(cache_dir: Path, symbol: str, interval: str,
               source: str = "binance") -> Path:
    safe = "".join(ch for ch in symbol.upper() if ch.isalnum())
    prefix = "" if str(source or "binance") == "binance" else f"{source}_"
    return Path(cache_dir) / f"{prefix}{safe}_{interval}.json"


def load_cached(cache_dir: Path, symbol: str, interval: str,
                min_bars: int, freshness_sec: int,
                source: str = "binance") -> list[dict] | None:
    path = cache_path(cache_dir, symbol, interval, source)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        bars = doc.get("bars") or []
        fetched_at = float(doc.get("fetched_at") or 0)
        if len(bars) < min_bars:
            return None
        bar_sec = _INTERVAL_SEC.get(interval, 900)
        if time.time() - fetched_at > freshness_sec and (
                time.time() - float(bars[-1]["t"]) > bar_sec * 2):
            return None   # 缓存过旧且行情已推进，需要刷新
        return bars
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None


def save_cache(cache_dir: Path, symbol: str, interval: str,
               bars: list[dict], source: str = "binance") -> None:
    path = cache_path(cache_dir, symbol, interval, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(
        {"symbol": symbol, "interval": interval, "source": source,
         "fetched_at": time.time(), "bars": bars}, ensure_ascii=False),
        encoding="utf-8")
    tmp.replace(path)


def load_bars(cache_dir: Path, symbol: str, interval: str, limit: int,
              *, source: str = "binance", freshness_sec: int = 1800,
              base_url: str = BINANCE_FAPI,
              weex_base: str = WEEX_CONTRACT,
              weex_seed_ips: list[str] | None = None,
              console_data_dir: str = "") -> list[dict]:
    """统一入口：按 source 取行情。

    binance / weex 先读各自命名空间的缓存（新鲜则直接用），否则拉取并写缓存；
    console 读控制台本地 backtest_data（只读、不触网），同样走缓存；
    下载/读取失败但有旧缓存时降级使用旧缓存（日志标注）。
    synthetic 直接返回确定性合成数据，仅用于离线冒烟。
    """
    source = str(source or "binance").lower()
    if source == "synthetic":
        return synthetic_bars(seed=hash(symbol) % 10000 + len(interval), n=limit)
    if source not in ("binance", "weex", "console"):
        raise MarketError(f"未知行情源 {source!r}（可选 binance / weex / console）")
    cached = load_cached(cache_dir, symbol, interval, min_bars=50,
                         freshness_sec=freshness_sec, source=source)
    if cached is not None and len(cached) >= limit:
        return cached[-limit:]
    try:
        if source == "weex":
            bars = fetch_weex_klines(symbol, interval, limit,
                                     base_url=weex_base,
                                     seed_ips=weex_seed_ips)
        elif source == "console":
            bars = fetch_console_klines(symbol, interval, limit,
                                        console_data_dir=console_data_dir,
                                        cache_dir=cache_dir)
        else:
            bars = fetch_binance_klines(symbol, interval, limit,
                                        base_url=base_url)
        save_cache(cache_dir, symbol, interval, bars, source=source)
        return bars[-limit:]
    except MarketError as exc:
        if cached:
            log.warning("行情获取失败，使用旧缓存 %s %s（%s）：%s",
                        symbol, interval, source, exc)
            return cached[-limit:]
        raise


def synthetic_bars(seed: int, n: int = 7200, start_price: float = 100.0) -> list[dict]:
    """确定性合成行情：随机游走 + 交替趋势/震荡段 + 波动聚集。"""
    rng = random.Random(int(seed))
    bars: list[dict] = []
    price = start_price
    t0 = 1_700_000_000
    vol = 0.004
    trend = 0.0
    seg_left = 0
    for i in range(n):
        if seg_left <= 0:
            seg_left = rng.randint(60, 240)
            trend = rng.choice([-1, -1, 0, 1, 1]) * rng.uniform(0.0002, 0.0012)
            vol = rng.uniform(0.002, 0.008)
        seg_left -= 1
        drift = trend + rng.gauss(0, 1) * vol
        o = price
        c = max(0.5, o * (1 + drift))
        wick = abs(rng.gauss(0, 1)) * vol * o
        h = max(o, c) + wick * rng.uniform(0.2, 1.0)
        l = max(0.1, min(o, c) - wick * rng.uniform(0.2, 1.0))
        bars.append({"t": t0 + i * 900, "o": round(o, 4), "h": round(h, 4),
                     "l": round(l, 4), "c": round(c, 4),
                     "v": round(abs(rng.gauss(100, 40)), 1)})
        price = c
    return bars


def split_train_valid(bars: list[dict], frac: float = 0.7) -> tuple[list[dict], list[dict]]:
    """按时间前 frac 训练、后段验证。

    向后兼容（旧两段调用不破坏）：等价于 split_train_valid_test(bars, frac, 1-frac)，
    其中「验证段」= 三段切分的 valid+test 合并（即旧语义的整段后段）。
    """
    tr, va, te = split_train_valid_test(bars, frac, 1.0 - frac)
    return tr, va + te


def split_train_valid_test(bars: list[dict], train_frac: float,
                           valid_frac: float) -> tuple[list[dict], list[dict], list[dict]]:
    """E7：按时间三段切分 train / valid / test。

    前 train_frac 为训练，中间 valid_frac 为验证，剩余 (1-train-valid) 为测试。
    切分点基于全量数据长度，三段互不重叠且合计恒等于全量。
    最小保护：train >= 60 根、valid >= 30 根、test >= 30 根；数据过短时按
    可用段收紧（保证三段和恒等、非空）。
    """
    n = len(bars)
    train_frac = max(0.0, min(1.0, float(train_frac)))
    valid_frac = max(0.0, min(1.0 - train_frac, float(valid_frac)))
    t1 = int(round(n * train_frac))
    t2 = int(round(n * (train_frac + valid_frac)))
    # 保护最小段长（train>=60、valid>=30、test>=30），只往允许的方向收紧
    t1 = max(60, min(t1, n - 60))
    t2 = max(t1 + 30, min(t2, n - 30))
    if t1 >= t2:                       # 极端短数据下退化为仅 train + test
        t2 = t1 + 30
    return bars[:t1], bars[t1:t2], bars[t2:]


def walk_forward_folds(bars: list[dict], folds: int,
                       train_frac: float = 0.7,
                       valid_frac: float = 0.2) -> list[dict]:
    """E6：多折 walk-forward 切分。

    把全量 bars 等分成 ``folds`` 个时间窗；对第 i 折，训练段取该折起点之前
    的全部数据（含更早各折，但不超过扩历史上限），验证段取该折后紧邻的
    一段，测试段取该折之后更远的一段。返回 list[dict]，每项含：
      fold, train, valid, test（均为 list[dict] 或空列表）

    仅用于展示各折稳定性；主进化流程仍走 split_train_valid_test() 的单次切分。
    """
    folds = max(2, min(int(folds), 8))
    n = len(bars)
    if n < 200:
        return []
    # 每折长度（不含重叠），按时间顺序切 windows
    win = n // folds
    out: list[dict] = []
    for i in range(folds):
        start = i * win
        end = start + win
        if i == folds - 1:
            end = n
        # 训练段：该折起点之前的全部（更早历史），至少保底 120 根
        # 第一折没有历史，取它自身前 70% 作为训练（保底 120 根），避免训练为空
        if i == 0:
            train_start = 0
            train_end = max(120, int(start * 0.7))
            train = bars[train_start:train_end]
        else:
            train_start = max(0, start - max(120, int(n * 0.8)))
            train = bars[train_start:start]
        # 验证段：紧邻该折之后的 1 折（但不超过下一折起点）
        v_end = min(n, end + win)
        valid = bars[end:v_end]
        # 测试段：验证段之后
        t_end = min(n, v_end + win)
        test = bars[v_end:t_end]
        out.append({
            "fold": i + 1,
            "train": train,
            "valid": valid,
            "test": test,
            "train_bars": len(train),
            "valid_bars": len(valid),
            "test_bars": len(test),
        })
    return out
