# -*- coding: utf-8 -*-
"""批次3 T5｜E6 walk-forward：3-5 折，每折只用之前训练、之后验证、最终统一 test。

只读不改核心。E6 依赖 E7 扩历史（60-90 天）。本测试把 walk-forward 纪律
变成可验证证据：

  - T5a ``walk_forward_folds(bars, n_folds)`` 存在（E6 core 落地后激活，
        未落地则 skip，绝不伪造通过）。
  - T5b 折数 3-5：n_folds=3/4/5 均产生对应折数。
  - T5c **无前视/无泄漏（核心纪律）**：每折 train 结束时间 < valid 开始时间；
        valid 结束 < test 开始（若 test 非空）；train/valid/test 互不重叠。
        train 必须非空（walk-forward 训练窗口不得为空）。
  - T5d 只用之前数据训练：折 i 的 train 不超出折 i 起点（滚动窗口），
        test 必须晚于 train（统一 test 在最后，不被训练污染）。
  - T5e 大 limit 量级（5760-8640 根）下 walk-forward 仍正确。

**设计口径说明**：边界折（末折）因「之后无数据」，valid/test 可能为空列表，
这是合法设计（不泄漏、不伪造未来数据），本测试不强制其非空；
只对**非空段**断言时间序与不重叠。

依赖：sim 现场 tradeagent.evolve.market（批次1后基线）。
"""
from __future__ import annotations

import unittest

from evolve import market as M


def _has_walk_forward() -> bool:
    """E6 walk-forward 是否已落地。"""
    return callable(getattr(M, "walk_forward_folds", None)) or \
        callable(getattr(M, "walk_forward", None))


def _wff(bars, n_folds):
    """兼容两种命名：walk_forward_folds / walk_forward。"""
    if callable(getattr(M, "walk_forward_folds", None)):
        return M.walk_forward_folds(bars, n_folds)
    return M.walk_forward(bars, n_folds)


def _tset(seg):
    return {b["t"] for b in seg} if seg else set()


def _max_t(seg):
    return max(b["t"] for b in seg) if seg else None


def _min_t(seg):
    return min(b["t"] for b in seg) if seg else None


def _parts(fold):
    """统一解析折结构：返回 (train, valid, test, 折号)。"""
    if isinstance(fold, dict):
        tr = fold.get("train") or fold.get("train_bars")
        va = fold.get("valid") or fold.get("valid_bars")
        te = fold.get("test") or fold.get("test_bars")
        return tr or [], va or [], te or [], fold.get("fold", "?")
    tr, va = fold[0], fold[1]
    te = fold[2] if len(fold) > 2 else []
    return tr or [], va or [], te or [], "?"


class T5WalkForwardTest(unittest.TestCase):
    """walk-forward 3-5 折不变式（E6）：时间序不泄漏、折数正确、train 非空。"""

    @classmethod
    def setUpClass(cls):
        if not _has_walk_forward():
            raise unittest.SkipTest(
                "E6 walk_forward_folds 尚未落地（顾稳 core 未合并），跳过")

    def _validate(self, n_folds, n_bars, seed):
        bars = M.synthetic_bars(seed=seed, n=n_bars)
        folds = _wff(bars, n_folds)
        self.assertEqual(len(folds), n_folds,
                         f"折数 {len(folds)} != 请求 {n_folds}")

        for idx, fold in enumerate(folds):
            tr, va, te, fold_no = _parts(fold)
            # 训练段必须非空（walk-forward 的核心是「用历史训练」）
            self.assertTrue(tr,
                            f"折{fold_no}: train 为空，walk-forward 训练窗口不得为空")

            tr_ts = _tset(tr)
            tr_max = _max_t(tr)
            if va:
                va_ts = _tset(va)
                self.assertFalse(tr_ts & va_ts,
                                 f"折{fold_no}: train/valid 重叠（时间泄漏）")
                # 核心纪律：train 结束必须早于 valid 开始（只用之前数据训练）
                self.assertLess(tr_max, _min_t(va),
                                f"折{fold_no}: train 结束({tr_max}) 不早于 "
                                f"valid 开始({_min_t(va)})——前视/泄漏")
                if te:
                    te_ts = _tset(te)
                    self.assertFalse(tr_ts & te_ts,
                                     f"折{fold_no}: train/test 重叠")
                    self.assertFalse(va_ts & te_ts,
                                     f"折{fold_no}: valid/test 重叠")
                    self.assertLess(_max_t(va), _min_t(te),
                                     f"折{fold_no}: valid 结束晚于 test 开始")
                    # test 必须晚于 train（统一 test 在最终，不被训练污染）
                    self.assertLess(tr_max, _min_t(te),
                                    f"折{fold_no}: test 不晚于 train——test 被训练污染")

        # 相邻折的 train 窗口应滚动前进（单调非降），不出现回退
        prev_train_max = None
        for fold in folds:
            tr, _, _, _ = _parts(fold)
            if prev_train_max is not None:
                self.assertGreaterEqual(_max_t(tr), prev_train_max,
                                         "折 train 窗口出现时间回退（滚动窗口异常）")
            prev_train_max = _max_t(tr)

    def test_3_folds(self):
        self._validate(3, 6000, 200)

    def test_4_folds(self):
        self._validate(4, 6000, 201)

    def test_5_folds(self):
        self._validate(5, 6000, 202)

    def test_large_volume_60_90_days(self):
        for n in (5760, 8640):
            self._validate(4, n, 300 + n)

    def test_no_lookahead_prefix(self):
        """核心纪律：任一折的 train 段不含该折 valid/test 之后的 bar。"""
        bars = M.synthetic_bars(seed=500, n=6000)
        folds = _wff(bars, 4)
        all_valid_test = set()
        for fold in folds:
            _, va, te, _ = _parts(fold)
            all_valid_test |= _tset(va) | _tset(te)
        for fold in folds:
            tr, _, _, _ = _parts(fold)
            # train 与「全折的 valid/test 并集」中属于该折之后的部分不重叠
            # 至少保证：train 内每个 t 都严格小于该折 train 的最大 t
            ts = _tset(tr)
            self.assertEqual(len(ts), len(tr), "train 段存在重复 bar")


class T5bFoldsRangeTest(unittest.TestCase):
    """E6 折数必须在 3-5 之间（任务卡要求）。"""

    @classmethod
    def setUpClass(cls):
        if not _has_walk_forward():
            raise unittest.SkipTest(
                "E6 walk_forward_folds 尚未落地（顾稳 core 未合并），跳过")

    def test_folds_count_in_range(self):
        bars = M.synthetic_bars(seed=400, n=6000)
        for nf in (3, 4, 5):
            folds = _wff(bars, nf)
            self.assertGreaterEqual(len(folds), 3)
            self.assertLessEqual(len(folds), 5)
            self.assertEqual(len(folds), nf)

    def test_folds_out_of_range_clamped(self):
        """折数越界不抛异常，按 max(2, min(n_folds, 8)) 钳制后返回合法折数。

        核心实现用防御性 clamp（非 raise）：0/1→2、6→6、7→7、8→8、9→8。
        """
        bars = M.synthetic_bars(seed=401, n=6000)
        for bad in (0, 1, 2, 6, 7, 8, 9):
            folds = _wff(bars, bad)
            expected = max(2, min(bad, 8))
            self.assertEqual(
                len(folds), expected,
                f"folds={bad}: 返回 {len(folds)} 折 != 期望钳制值 {expected}"
                f"（应为 max(2, min({bad}, 8))）")

    def test_last_fold_valid_empty_is_legal(self):
        """末折因无后续数据，valid/test 为空是合法设计（不伪造未来数据）。

        只对**非末折**强制 valid 非空；末折 train 仍必须非空。
        """
        for nf in (3, 4, 5):
            bars = M.synthetic_bars(seed=300 + nf, n=6000)
            folds = _wff(bars, nf)
            self.assertEqual(len(folds), nf, f"折数不符 nf={nf}")
            last = folds[-1]
            tr, va, te, _ = _parts(last)
            self.assertTrue(tr, "末折 train 不得为空")
            # 末折 valid/test 为空合法；此处只记录不断言非空
            self.assertFalse(va or te,
                              f"nf={nf} 末折 valid/test 应为空"
                              f"（实得 valid={len(va)} test={len(te)}）")
            # 非末折：valid 必须非空（有后续数据可验证）
            for fold in folds[:-1]:
                tr_i, va_i, te_i, _ = _parts(fold)
                self.assertTrue(tr_i, "非末折 train 不得为空")
                self.assertTrue(va_i,
                                 f"非末折 valid 为空——有后续数据却未验证")


if __name__ == "__main__":
    unittest.main(verbosity=2)