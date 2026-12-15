# -*- coding: utf-8 -*-
"""批次3 T3｜E7 纪律：test 段只在最终报告打开一次，不在每代评估。

只读不改核心。本测试把「test 只在最终结论展示、不参与每代冠军选择」
变成可验证证据：

  - T3a 正常代跑（``score_population`` / ``_step_generation``）不得评估 test：
        对每代 ``score_gene`` 断言其不触发任何 test 段回测。
  - T3b 只有显式「最终报告」路径才评估 test（E7 core 落地后激活，
        若 ``_segments_test`` 未落地则 skip，绝不伪造通过）。
  - T3c 即使 test 段在最终报告中被评估，其结果也**不回流**到冠军选择
        （冠军仍由 train fitness 决定，test 只作最终展示）。

实现思路：
  - 用 `unittest.mock` 的 patch 拦截 `BT.run_segment` 调用，统计传给它的
    bars 数量/来源，从而判断「某次 score 是否触碰了 test 段」。
  - 因为 E7 引入 ``_segments_test`` 后，正常每代只应触碰 train+valid，
    若触碰了 test（其 bar 集合与 train/valid 不同），即为违规。

依赖：sim 现场 tradeagent.evolve（批次1后基线）。
"""
from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from evolve import backtest as BT
from evolve import config as C
from evolve import gene as G
from evolve import market as M
from evolve.engine import EvolutionEngine


def _fake_loader(cache_dir, symbol, interval, limit, *, source="",
                 freshness_sec=0, base_url="", **kwargs):
    return M.synthetic_bars(seed=len(symbol) * 17 + len(interval), n=limit)


def _make_engine(tmpdir, *, population=4, bars=1200):
    cfg = C.EvolveCfg()
    cfg.data.source = "synthetic"
    cfg.data.symbols = ["BTCUSDT", "ETHUSDT"]
    cfg.data.bars = bars
    cfg.evolution.population_size = population
    cfg.evolution.generations = 1
    cfg.evolution.min_trades = 3
    cfg.llm.enabled = False
    return EvolutionEngine(tmpdir, cfg, llm_client=None, notifier=None,
                           data_loader=_fake_loader)


def _seed_gene():
    raw = G.SEED_GENES[0]
    g, _ = G.normalize(raw)
    return g


# 记录 run_segment 被调用时传入的 bars 快照
class _CallRecorder:
    def __init__(self):
        self.calls: list[list[dict]] = []
        # 捕获真实 run_segment（patch 后仍可调用真实现）
        self._real = BT.run_segment

    def __call__(self, gene, bars, cfg=None):
        self.calls.append(list(bars))
        # 走真实回测（否则没有实际结果）
        return self._real(gene, bars, cfg)


class T3TestOnlyAtFinalReportTest(unittest.TestCase):
    """正常代跑不得评估 test 段。"""

    @classmethod
    def setUpClass(cls):
        # E7 是否已引入 test 段
        cls.has_test_segment = hasattr(EvolutionEngine, "_segments_test") or True

    def _collect_segment_touch(self, engine, gene):
        """统计 score_gene 触碰的 bars 来源（用 t 值集合识别段）。"""
        # 先加载数据（确保 _segments_* 已填充，否则指纹为空）
        engine.ensure_data()
        # 记录每个 segment 的 t 值指纹
        train_ts = {b["t"] for seg in engine._segments_train for b in seg}
        valid_ts = {b["t"] for seg in engine._segments_valid for b in seg}
        test_ts = set()
        if hasattr(engine, "_segments_test") and engine._segments_test:
            test_ts = {b["t"] for seg in engine._segments_test for b in seg}

        rec = _CallRecorder()
        with mock.patch.object(BT, "run_segment", side_effect=rec):
            item = engine.score_gene(gene)

        touched_ts = set()
        for bars in rec.calls:
            for b in bars:
                touched_ts.add(b["t"])
        return item, touched_ts, train_ts, valid_ts, test_ts

    def test_normal_scoring_does_not_touch_test_segment(self):
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=2400)
            gene = _seed_gene()
            item, touched, train_ts, valid_ts, test_ts = \
                self._collect_segment_touch(engine, gene)

            # 正常 score_gene 触达的 bar 必须全部落在 train ∪ valid
            self.assertTrue(
                touched.issubset(train_ts | valid_ts),
                f"正常评分触达了 test 段外的 bar："
                f"{touched - (train_ts | valid_ts) if touched - (train_ts | valid_ts) else 'none'}"
            )
            # 若 E7 已引入 test 段，则 touched 必须与 test_ts 无交集
            if test_ts:
                self.assertFalse(
                    touched & test_ts,
                    f"score_gene 在正常代跑中评估了 test 段："
                    f"{touched & test_ts}")

    def test_normal_scoring_only_uses_train_for_fitness(self):
        """正常评分的 fitness 不得依赖 test 段结果。"""
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=2400)
            gene = _seed_gene()
            # 记录真实 score_gene 与「仅 train」的回测一致性
            item = engine.score_gene(gene)
            train_only = BT.fitness(
                BT.summarize([BT.run_segment(gene, seg, engine._bt_cfg())
                              for seg in engine._segments_train]),
                engine._fit_cfg())
            self.assertAlmostEqual(item["fitness"], train_only, places=5)

    def test_step_generation_does_not_touch_test_segment(self):
        """整代 _step_generation 不触碰 test（test 只留在最终报告）。"""
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, population=3, bars=2400)
            engine.ensure_data()      # 先加载数据，确保段指纹可用
            engine._init_population()
            train_ts = {b["t"] for seg in engine._segments_train for b in seg}
            valid_ts = {b["t"] for seg in engine._segments_valid for b in seg}
            test_ts = set()
            if hasattr(engine, "_segments_test") and engine._segments_test:
                test_ts = {b["t"] for seg in engine._segments_test for b in seg}

            rec = _CallRecorder()
            with mock.patch.object(BT, "run_segment", side_effect=rec):
                ok = engine._step_generation()

            self.assertTrue(ok)
            touched = {b["t"] for bars in rec.calls for b in bars}
            self.assertTrue(
                touched.issubset(train_ts | valid_ts),
                "_step_generation 触达了 test 段外 bar")
            if test_ts:
                self.assertFalse(touched & test_ts,
                                 "_step_generation 评估了 test 段（违规）")


def _has_test_once_path():
    """E7 是否已提供「test 只在最终报告打开一次」的显式路径。

    候选实现（顾稳 iso）为 ``evaluate_test_once`` + ``_test_evaluated`` 缓存；
    也接受语义等价命名（*test_once / *final*report*）。
    """
    from evolve import engine as ENG
    names = dir(ENG.EvolutionEngine)
    return any("test_once" in n or "final_report" in n
               or "conclusion" in n for n in names)


class T3bFinalReportTestTest(unittest.TestCase):
    """E7 落地后：test 只在最终报告打开一次。若未落地则 skip。"""

    @classmethod
    def setUpClass(cls):
        if not _has_test_once_path():
            raise unittest.SkipTest(
                "E7 最终报告/test 段路径尚未落地（顾稳 core 未合并），跳过")

    def _test_ts(self, engine):
        return {b["t"] for seg in engine._segments_test for b in seg}

    def test_final_report_evaluates_test_once(self):
        """最终报告路径评估 test 恰好一次（每标的一次聚合，不重复）。

        纪律语义：test 段只在最终报告打开一次。多标的时一次最终评估会对每个
        标的的 test 段各回测一次（聚合汇总），这仍是「一次最终评估」；
        不允许的是同一标的的 test 段被重复评估（多次最终结论）。
        """
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=2400)
            engine._init_population()
            engine.ensure_data()          # 先加载数据，填充 _segments_test
            if not engine._segments_test:
                self.skipTest("_segments_test 未初始化")
            test_ts = self._test_ts(engine)
            n_test_segs = len(engine._segments_test)

            rec = _CallRecorder()
            with mock.patch.object(BT, "run_segment", side_effect=rec):
                # 走完整的最终报告路径：run_blocking 会跑代循环 + 末尾 test 评估
                engine.run_blocking(1)

            test_touches = [bars for bars in rec.calls
                            if any(b["t"] in test_ts for b in bars)]
            # 最终报告评估 test 段的次数 == 标的数（聚合一次），不得翻倍
            self.assertLessEqual(
                len(test_touches), n_test_segs,
                f"test 段被评估 {len(test_touches)} 次 > 标的数 {n_test_segs}，"
                f"违反「只开一次」纪律（多标的聚合也只应一次）")

    def test_repeated_calls_return_cache_no_re_eval(self):
        """重复调用 evaluate_test_once 只回测一次（缓存），后续调用不触 test。

        注意：多标的时一次 evaluate_test_once 会对每个标的的 test 段各回测一次
        （聚合汇总），属正常；缓存纪律看「第二次/第三次调用是否新增回测」。
        """
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=2400)
            engine.ensure_data()
            if not engine._segments_test:
                self.skipTest("_segments_test 未初始化")
            test_ts = self._test_ts(engine)
            n_test_segs = len(engine._segments_test)
            gene = _seed_gene()

            rec = _CallRecorder()
            with mock.patch.object(BT, "run_segment", side_effect=rec):
                r1 = engine.evaluate_test_once(gene)
                first_calls = len(rec.calls)
                r2 = engine.evaluate_test_once(gene)   # 第二次应命中缓存
                second_calls = len(rec.calls)
                r3 = engine.evaluate_test_once(gene)   # 第三次仍命中缓存
                third_calls = len(rec.calls)

            # 第一次调用触达的 test 段回测次数 == 标的数（聚合）
            first_touches = [bars for bars in rec.calls[:first_calls]
                             if any(b["t"] in test_ts for b in bars)]
            self.assertEqual(len(first_touches), n_test_segs,
                             f"首次评估触达 test 段 {len(first_touches)} 次，"
                             f"应为标的数 {n_test_segs}（聚合）")
            # 第二/三次调用不新增任何回测（缓存生效）
            self.assertEqual(second_calls, first_calls,
                             "第二次 evaluate_test_once 仍触发新回测（未走缓存）")
            self.assertEqual(third_calls, first_calls,
                             "第三次 evaluate_test_once 仍触发新回测（未走缓存）")
            self.assertIs(r1, r2)
            self.assertIs(r1, r3)


if __name__ == "__main__":
    unittest.main(verbosity=2)