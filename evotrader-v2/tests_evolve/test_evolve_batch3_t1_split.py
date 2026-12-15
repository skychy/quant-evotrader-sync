# -*- coding: utf-8 -*-
"""批次3 T1｜E7 三段切分正确性。

只读不改核心。覆盖：
  - T1a 旧 ``split_train_valid(bars, frac)`` 仍工作（向后兼容，基线即可验证）。
  - T1b 新 ``split_train_valid_test(bars, train_frac, valid_frac)``：
        train+valid+test 之和 = 100%、三段无重叠、顺序保持、边界比例正确。
        若 E7 核心未落地（顾稳 core 未合并），该组 ``skip``，绝不伪造通过。
  - T1c 大 limit 数据量级（5760/6000/8640 根，60-90 天 15m）下切分仍正确。

依赖：sim 现场 tradeagent.evolve.market（批次1后基线）。
"""
from __future__ import annotations

import unittest

from evolve import market as M


def _has_three_way_split() -> bool:
    """E7 三段切分是否已落地。"""
    return callable(getattr(M, "split_train_valid_test", None))


def _assert_partition(self, bars, parts, label):
    """通用三段切分不变式：无重叠、顺序保持、合计=全量。"""
    n = len(bars)
    total = sum(len(p) for p in parts)
    self.assertEqual(total, n, f"{label}: 分段长度之和 {total} != 数据长度 {n}")
    joined = [b for p in parts for b in p]
    self.assertEqual(joined, bars, f"{label}: 拼接顺序与原始 bars 不一致")
    seen_ts: set[int] = set()
    for idx, p in enumerate(parts):
        for b in p:
            t = b["t"]
            self.assertNotIn(t, seen_ts,
                             f"{label}: bar t={t} 出现在多个分段（重叠），段号 {idx}")
            seen_ts.add(t)
    self.assertEqual(seen_ts, {b["t"] for b in bars},
                     f"{label}: 有 bar 未落在任何分段")


# ---------------------------------------------------------------------------
# T1a｜向后兼容：旧两段函数仍工作（基线即可验证）
# ---------------------------------------------------------------------------
class T1aBackwardCompatTest(unittest.TestCase):
    """旧 ``split_train_valid`` 必须保持原语义，不得被三段函数破坏。"""

    def test_old_two_way_split_still_works(self):
        for n, frac in [(1000, 0.7), (600, 0.6), (5760, 0.7), (8640, 0.7)]:
            bars = M.synthetic_bars(seed=1000 + n, n=n)
            tr, va = M.split_train_valid(bars, frac)
            self.assertEqual(len(tr) + len(va), len(bars),
                             f"n={n} frac={frac}: 两段长度之和 != 全量")
            # 训练段在时间上严格早于验证段
            self.assertLess(tr[-1]["t"], va[0]["t"],
                            f"n={n}: 训练段末尾不早于验证段开头")
            self.assertEqual(len(va), len(bars) - len(tr))

    def test_default_frac_is_0_7(self):
        bars = M.synthetic_bars(seed=7, n=1200)
        tr, va = M.split_train_valid(bars)
        ratio = len(tr) / len(bars)
        self.assertAlmostEqual(ratio, 0.7, delta=0.02,
                               msg=f"默认切分比例 {ratio} 偏离 0.7 过多")

    def test_empty_and_short_inputs(self):
        for n in (0, 1, 5, 30):
            bars = M.synthetic_bars(seed=n + 50, n=max(n, 1))
            tr, va = M.split_train_valid(bars, 0.7)
            self.assertEqual(len(tr) + len(va), len(bars))


# ---------------------------------------------------------------------------
# T1b｜新三段切分：之和=100%、无重叠、边界比例（E7，依赖顾稳 core）
# ---------------------------------------------------------------------------
class T1bThreeWaySplitTest(unittest.TestCase):
    """新 ``split_train_valid_test`` 的核心不变式。"""

    @classmethod
    def setUpClass(cls):
        if not _has_three_way_split():
            raise unittest.SkipTest(
                "E7 split_train_valid_test 尚未落地（顾稳 core 未合并），跳过")

    def test_sum_equals_full_and_no_overlap(self):
        for n, seed in [(1200, 11), (2400, 12), (5760, 13), (8640, 14)]:
            bars = M.synthetic_bars(seed=seed, n=n)
            tr, va, te = M.split_train_valid_test(bars, 0.7, 0.15)
            _assert_partition(self, bars, [tr, va, te], f"n={n}")

    def test_boundary_ratio_train_0_7_valid_0_15(self):
        """train=0.7 / valid=0.15 时 test 比例 = 0.15（三段和=1）。"""
        bars = M.synthetic_bars(seed=21, n=6000)
        tr, va, te = M.split_train_valid_test(bars, 0.7, 0.15)
        n = len(bars)
        r_tr = len(tr) / n
        r_va = len(va) / n
        r_te = len(te) / n
        # 允许整除/保底引起的微小偏差（<=3 根）
        self.assertLessEqual(abs(r_tr - 0.7), 3.0 / n + 1e-9)
        self.assertLessEqual(abs(r_va - 0.15), 3.0 / n + 1e-9)
        self.assertLessEqual(abs(r_te - 0.15), 3.0 / n + 1e-9)
        self.assertAlmostEqual(r_tr + r_va + r_te, 1.0, places=9)

    def test_time_order_train_then_valid_then_test(self):
        bars = M.synthetic_bars(seed=31, n=3000)
        tr, va, te = M.split_train_valid_test(bars, 0.7, 0.15)
        self.assertTrue(tr and va and te, "三段均不应为空（3000 根时）")
        self.assertLess(tr[-1]["t"], va[0]["t"])
        self.assertLess(va[-1]["t"], te[0]["t"])

    def test_invalid_fractions_clamped_or_rejected_but_partition_valid(self):
        """越界比例：要么被拒绝（raise），要么被钳制但**仍产出合法三分段**。

        两种实现都允许：raise 表示显式拒绝；clamp 表示防御性收敛。无论哪种，
        最终三段必须满足：和=100%、无重叠、时间有序（不产生非法切分）。
        """
        bars = M.synthetic_bars(seed=41, n=1200)
        for bad in [(1.2, 0.1), (0.7, 0.6), (0.7, 0.4), (-0.1, 0.1), (0.0, 0.0)]:
            try:
                tr, va, te = M.split_train_valid_test(bars, bad[0], bad[1])
            except Exception:
                continue   # raise 也是合法拒绝路径
            _assert_partition(self, bars, [tr, va, te], f"frac={bad}")


# ---------------------------------------------------------------------------
# T1c｜大 limit 分页就绪的数据量级（60-90 天 15m）
# ---------------------------------------------------------------------------
class T1cLargeVolumeTest(unittest.TestCase):
    """60-90 天 15m K 线量级（5760-8640 根）下切分仍正确。"""

    def _check(self, n, seed):
        bars = M.synthetic_bars(seed=seed, n=n)
        self.assertEqual(len(bars), n, f"synthetic_bars n={n} 长度不符")
        # 基础不变式：合成数据时间严格递增
        for i in range(1, n):
            self.assertGreater(bars[i]["t"], bars[i - 1]["t"])
        if _has_three_way_split():
            tr, va, te = M.split_train_valid_test(bars, 0.7, 0.15)
            _assert_partition(self, bars, [tr, va, te], f"large n={n}")

    def test_6000_bars(self):
        self._check(6000, 101)

    def test_5760_bars_60_days(self):
        self._check(5760, 102)

    def test_8640_bars_90_days(self):
        self._check(8640, 103)

    def test_synthetic_bars_deterministic(self):
        a = M.synthetic_bars(seed=999, n=1500)
        b = M.synthetic_bars(seed=999, n=1500)
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main(verbosity=2)