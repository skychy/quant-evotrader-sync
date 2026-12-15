# -*- coding: utf-8 -*-
"""批次3 T4｜E7 分页拉取（fetch_binance_klines limit>1500 分页拼接）。

只读不改核心。E7 把 limit 从 1200 扩到 5760-8640（60-90 天 15m），
单次 Binance 上限 1500，因此必须分页。本测试用 mock 的 ``_fetch_binance_page``
（不触网）验证分页逻辑：

  - T4a 分页拼接：limit>1500 时按 startTime 回翻多页，拼接后去重、
        总长 >= 请求量、无重复 bar、时间严格递增。
  - T4b 单页限制：limit<=1500 时保持原单次拉取（向后兼容）。
  - T4c 若 E7 分页尚未落地（当前 clamps 到 1500），则 ``skip`` 而非伪造。
  - T4d 分页回翻时用 startTime 参数递减（每页都请求到更早时间），且不丢 bar。

实现：monkeypatch ``market._fetch_binance_page`` 为假函数，按 startTime
参数返回确定性的「Binance 原始 K 线」页。用真实 ``fetch_binance_klines`` 跑。

E7 候选核心（顾稳 iso）：分页通过 ``BINANCE_MAX_BARS``(1000) + ``BINANCE_MAX_PAGES``(100)
+ ``_fetch_binance_page(symbol, interval, limit, timeout, base_url, start_ms)``
实现。检测分页是否落地：``_fetch_binance_page`` 可接受 start_ms 且
``BINANCE_MAX_BARS < 1500``。
"""
from __future__ import annotations

import inspect
import time
import unittest
from unittest import mock

from evolve import market as M


def _binance_raw_kline(t_ms: int, o=100.0, c=101.0, h=102.0, l=99.0,
                       v=1000.0, n=0):
    """构造一条 Binance 原始 K 线（openTime, ..., closeTime, ...）。"""
    return [t_ms, str(o), str(h), str(l), str(c), str(v), t_ms + 59_000,
            str(v), n, "0", "0", "0"]


def _make_page(start_ms, count, step_ms=900_000, n=0):
    """生成 count 根连续的原始 K 线，时间从 start_ms 起。"""
    return [_binance_raw_kline(start_ms + i * step_ms, n=n + i)
            for i in range(count)]


def _has_pagination() -> bool:
    """E7 分页是否落地：_fetch_binance_page 接受 start_ms，且 BINANCE_MAX_BARS < 1500。"""
    page = getattr(M, "_fetch_binance_page", None)
    if not callable(page):
        return False
    try:
        sig = inspect.signature(page)
    except (ValueError, TypeError):
        return False
    has_start = "start_ms" in sig.parameters or "startTime" in sig.parameters
    max_bars = int(getattr(M, "BINANCE_MAX_BARS", 1500))
    return has_start and max_bars < 1500


class T4aPaginationTest(unittest.TestCase):
    """limit>1500 时分页拼接、去重、时间有序（E7）。"""

    @classmethod
    def setUpClass(cls):
        if not _has_pagination():
            raise unittest.SkipTest(
                "E7 分页拉取尚未落地（fetch_binance_klines 仍单页/夹 1500），跳过")

    def test_pagination_concatenates_and_dedup(self):
        """分页拼接：总长>=请求量、无重复、时间有序。"""
        page_size = int(M.BINANCE_MAX_BARS)
        total_want = page_size * 3  # 3 页
        now_ms = int(time.time() * 1000)
        # 造足够的历史：从 90 天前开始
        start_ms = now_ms - total_want * 900_000
        all_raw = _make_page(start_ms, total_want + page_size)

        def fake_page(symbol, interval, limit, timeout, base_url, start_ms_arg):
            if start_ms_arg is None:
                # 最新一页 = 时间最晚的一页（按 limit 取最近的）
                return all_raw[-limit:]
            # 回翻：从 start_ms_arg 起取 limit 根
            return [k for k in all_raw
                    if int(k[0]) >= int(start_ms_arg)][:limit]

        with mock.patch.object(M, "_fetch_binance_page", side_effect=fake_page):
            bars = M.fetch_binance_klines("BTCUSDT", "15m", limit=total_want)
        self.assertGreaterEqual(len(bars), total_want,
                                f"分页后 bars 数 {len(bars)} < 请求 {total_want}")
        ts = [b["t"] for b in bars]
        self.assertEqual(len(ts), len(set(ts)), "分页拼接存在重复 bar")
        for i in range(1, len(ts)):
            self.assertGreater(ts[i], ts[i - 1],
                               f"bar {i} 时间未递增：{ts[i]} <= {ts[i-1]}")
        # 全部已收盘
        for b in bars:
            self.assertLess(b["t"] * 1000, now_ms, "混入了未收盘 bar")

    def test_pagination_uses_start_time_to_rewind(self):
        """分页必须用 startTime 向过去回翻（每页请求更早时间）。"""
        page_size = int(M.BINANCE_MAX_BARS)
        now_ms = int(time.time() * 1000)
        total_want = page_size * 3
        start_ms = now_ms - total_want * 900_000
        all_raw = _make_page(start_ms, total_want + page_size)

        call_starts: list = []

        def fake_page(symbol, interval, limit, timeout, base_url, start_ms_arg):
            call_starts.append(start_ms_arg)
            if start_ms_arg is None:
                return all_raw[-limit:]
            return [k for k in all_raw
                    if int(k[0]) >= int(start_ms_arg)][:limit]

        with mock.patch.object(M, "_fetch_binance_page", side_effect=fake_page):
            M.fetch_binance_klines("BTCUSDT", "15m", limit=total_want)
        # 首次请求 start_ms 为 None（最新页），随后必须出现非 None 的回翻
        non_null = [s for s in call_starts if s is not None]
        self.assertGreaterEqual(len(non_null), 1,
                                "分页未用 startTime 回翻（无后续请求）")
        # 回翻请求的 startTime 应严格递减（向过去推进）
        for i in range(1, len(non_null)):
            self.assertLess(non_null[i], non_null[i - 1],
                            "分页 startTime 未向过去递减")


class T4bSinglePageCompatTest(unittest.TestCase):
    """limit<=1500 时保持单页行为（向后兼容）。"""

    def test_limit_within_single_page(self):
        now_ms = int(time.time() * 1000)
        raw = _make_page(now_ms - 1000 * 900_000, 1000, n=0)

        def fake_page(symbol, interval, limit, timeout, base_url, start_ms_arg):
            return raw

        with mock.patch.object(M, "_fetch_binance_page", side_effect=fake_page):
            bars = M.fetch_binance_klines("BTCUSDT", "15m", limit=1000)
        self.assertGreaterEqual(len(bars), 50)
        ts = [b["t"] for b in bars]
        self.assertEqual(len(ts), len(set(ts)))


class T4cPaginationNotLandedTest(unittest.TestCase):
    """分页未落地时明确标记（不伪造绿），已落地则通过。"""

    def test_pagination_support_detected(self):
        if not _has_pagination():
            self.skipTest("E7 分页未落地")


if __name__ == "__main__":
    unittest.main(verbosity=2)