# -*- coding: utf-8 -*-
"""E7 分页拉取验证（mock 币安 klines，不触网）。

验证 fetch_binance_klines() 在 limit > BINANCE_MAX_BARS 时：
  - 多次翻页请求、startTime 向前推进
  - 结果去重、按时间升序、根数 = limit
  - 单页路径（limit <= BINANCE_MAX_BARS）行为不变
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from evolve import market as M


def _mock_server(pages_per_start: dict, step_sec: int = 900):
    """构造币安 klines 的 mock：给定 startTime 返回升序 K 线行。

    模拟服务端按 startTime 向后取 limit 根；数据起点有下界。
    """
    now_ms = int(__import__("time").time() * 1000)
    step_ms = step_sec * 1000
    # 数据下界：now - 60 天
    lo_ms = now_ms - int(60 * 86400 * 1000)

    def handler(url, params):
        nonlocal now_ms
        req = int(params.get("limit"))
        start = int(params.get("startTime", now_ms - req * step_ms))
        if start < lo_ms:
            start = lo_ms
        rows = []
        t = start - (start % step_ms)
        while len(rows) < req:
            close_ms = t + step_ms
            if close_ms >= now_ms:
                break
            rows.append([t, "100", "101", "99", "100.5", "10", close_ms])
            t += step_ms
            if t > now_ms:
                break
        return rows

    return handler


class PaginationTest(unittest.TestCase):
    def test_single_page_path(self):
        calls = []

        def fake(url, params, timeout=15.0, seed_host="", seed_ips=None):
            calls.append(dict(params))
            return _mock_server({})(url, params)

        M._http_get_json = fake
        bars = M.fetch_binance_klines("BTCUSDT", "15m", limit=1000)
        self.assertEqual(len(calls), 1, "单页路径应只请求一次")
        self.assertEqual(bars[-1]["t"] > bars[0]["t"], True)
        self.assertTrue(all("o" in b for b in bars))

    def test_paginated_path_reaches_limit(self):
        calls = []

        def fake(url, params, timeout=15.0, seed_host="", seed_ips=None):
            calls.append(dict(params))
            return _mock_server({})(url, params)

        M._http_get_json = fake
        bars = M.fetch_binance_klines("BTCUSDT", "15m", limit=3500)
        self.assertGreater(len(calls), 1, "分页应产生多次请求")
        self.assertEqual(len(bars), 3500, f"分页后根数应为 3500，实际 {len(bars)}")
        # 去重 + 升序
        ts = [b["t"] for b in bars]
        self.assertEqual(len(set(ts)), len(ts), "不应有重复时间戳")
        self.assertEqual(ts, sorted(ts), "应按时间升序")
        # startTime 必须严格向前推进
        starts = [c.get("startTime") for c in calls if c.get("startTime")]
        for i in range(1, len(starts)):
            self.assertLess(starts[i], starts[i - 1], "startTime 应递减")

    def test_dedup_across_pages(self):
        # 模拟分页有重叠返回（服务端返回边界 bar）
        calls = []

        def fake(url, params, timeout=15.0, seed_host="", seed_ips=None):
            calls.append(dict(params))
            return _mock_server({})(url, params)

        M._http_get_json = fake
        bars = M.fetch_binance_klines("ETHUSDT", "15m", limit=2600)
        ts = [b["t"] for b in bars]
        self.assertEqual(len(set(ts)), len(ts), "去重后无重复时间戳")
        self.assertEqual(ts, sorted(ts), "按时间升序")


if __name__ == "__main__":
    unittest.main()
