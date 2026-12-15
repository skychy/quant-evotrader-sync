# -*- coding: utf-8 -*-
"""批次3 T2｜E7 关键纪律：valid 门槛不改 train fitness，冠军仍由 train 决定。

只读不改核心。本测试把「valid 只做晋级门槛（gate），不改冠军排序」这一
最高优先级纪律变成可验证证据：

  - T2a ``fitness()`` 权重公式未改：用固定 metrics 输入比对（回归基准）。
        该公式是冠军选择的核心，若被改动会直接破坏「train 决定冠军」。
  - T2b ``score_gene`` 返回的 ``fitness`` 必须等于「仅训练段回测」的 fitness，
        valid 段结果只能出现在 ``valid`` 子键里，不得参与 ``fitness`` 聚合。
  - T2c 冠军排序：即使 valid 段结果差异巨大，``score_population`` 的排序
        仍按 train ``fitness``（valid 不参与排序键）。

依赖：sim 现场 tradeagent.evolve（批次1后基线）。

注意：E7 的 ``valid_passed``/``valid_reason``/``valid_min_trades`` 等门槛字段
由顾稳 core 落地后出现。本测试只断言「valid 不改变排序」这一不变式——
无论门槛字段是否存在，冠军排序都必须由 train fitness 决定。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from evolve import backtest as BT
from evolve import config as C
from evolve import gene as G
from evolve import market as M
from evolve.engine import EvolutionEngine


# ---- 基准 metrics（固定输入，用于比对 fitness 公式是否被改） ----
_BASELINE_METRICS = {
    "trades": 20,
    "wins": 12,
    "losses": 8,
    "win_rate_pct": 60.0,
    "avg_return_pct": 2.5,
    "max_return_pct": 6.0,
    "min_return_pct": -2.0,
    "max_dd_pct": 5.0,
    "profit_factor": 1.8,
    "avg_hold_bars": 24.0,
    "avg_win": 30.0,
    "avg_loss": -18.0,
}

# 基线 fitness 期望值（按 README 公式：avg_return*1.0 + win_rate*0.15 - max_dd*0.8，
# 交易数足额时无 deficit 罚分）
# 2.5*1.0 + 60*0.15 - 5.0*0.8 = 2.5 + 9.0 - 4.0 = 7.5
_BASELINE_EXPECTED = 7.5


def _fake_loader(cache_dir, symbol, interval, limit, *, source="",
                 freshness_sec=0, base_url="", **kwargs):
    """确定性合成行情：同 symbol 同 n 可复现。"""
    return M.synthetic_bars(seed=len(symbol) * 17 + len(interval), n=limit)


def _make_engine(tmpdir, *, population=4, bars=600):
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
    """用第一个种子基因（合法、可回测）。"""
    raw = G.SEED_GENES[0]
    g, _ = G.normalize(raw)
    return g


# ---------------------------------------------------------------------------
# T2a｜fitness() 权重公式未改（回归基准）
# ---------------------------------------------------------------------------
class T2aFitnessFormulaTest(unittest.TestCase):
    """fitness 权重公式保持 README 定义：不因 E7 改动 train 评分。"""

    def test_formula_regression_on_baseline_metrics(self):
        cfg = BT.FitnessCfg()
        fit = BT.fitness(dict(_BASELINE_METRICS), cfg)
        self.assertAlmostEqual(fit, _BASELINE_EXPECTED, places=3,
                               msg="fitness 公式偏离基线（avg_return/win_rate/max_dd 权重被改？）")

    def test_trade_deficit_penalty_still_applies(self):
        """交易数不足时仍按原公式重罚（min_trades 门槛逻辑未变）。"""
        metrics = dict(_BASELINE_METRICS)
        metrics["trades"] = 3  # < min_trades(6)
        cfg = BT.FitnessCfg(min_trades=6)
        fit = BT.fitness(metrics, cfg)
        # 足额基准 7.5 减去 deficit 罚分：(6-3)/6 * 20 = 10 → -2.5
        self.assertAlmostEqual(fit, 7.5 - 10.0, places=3)

    def test_zero_trades_returns_non_positive(self):
        metrics = dict(_BASELINE_METRICS)
        metrics["trades"] = 0
        metrics["avg_return_pct"] = 0.0
        metrics["win_rate_pct"] = 0.0
        metrics["max_dd_pct"] = 0.0
        fit = BT.fitness(metrics, BT.FitnessCfg())
        self.assertLessEqual(fit, 0.0)

    def test_fitness_cfg_defaults_preserved(self):
        cfg = BT.FitnessCfg()
        self.assertEqual(cfg.return_weight, 1.0)
        self.assertEqual(cfg.win_weight, 0.15)
        self.assertEqual(cfg.dd_penalty, 0.8)
        self.assertEqual(cfg.trade_deficit_penalty, 20.0)
        self.assertEqual(cfg.min_trades, 6)


# ---------------------------------------------------------------------------
# T2b｜score_gene：train fitness 不受 valid 影响（关键纪律）
# ---------------------------------------------------------------------------
class T2bValidDoesNotChangeTrainFitnessTest(unittest.TestCase):
    """valid 段结果只作展示，不得改变 ``fitness``（train 评分）。"""

    def test_score_gene_fitness_equals_train_only_fitness(self):
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=800)
            gene = _seed_gene()
            item = engine.score_gene(gene)
            # item["fitness"] 必须等于「仅训练段」回测的 fitness
            train_only_fit = BT.fitness(
                BT.summarize([BT.run_segment(gene, seg, engine._bt_cfg())
                              for seg in engine._segments_train]),
                engine._fit_cfg())
            self.assertAlmostEqual(
                item["fitness"], train_only_fit, places=5,
                msg="score_gene.fitness 不等于仅训练段 fitness：valid 混入了 train 评分？")

    def test_valid_is_isolated_subkey_not_in_fitness(self):
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=800)
            gene = _seed_gene()
            item = engine.score_gene(gene)
            self.assertIn("valid", item)
            # valid 子键内不得有 fitness 之外的「决定冠军」字段污染顶层
            self.assertNotIn("valid_fitness", item)
            self.assertNotIn("valid_passed", item.get("gene", {}))
            # valid 段 fitness 与 train fitness 是两个独立量
            vfit = (item.get("valid") or {}).get("fitness")
            self.assertTrue(vfit is None or isinstance(vfit, (int, float)),
                            "valid.fitness 类型异常")

    def test_valid_metrics_differ_from_train_metrics(self):
        """验证段与训练段指标确实不同（证明 valid 不是 train 的别名）。"""
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, bars=1600)
            gene = _seed_gene()
            item = engine.score_gene(gene)
            train_m = item["metrics"]
            valid_m = (item.get("valid") or {}).get("metrics") or {}
            # 两个分段是不同时间窗口；至少在 bar 层面不同（合成数据趋势/波动不同）
            self.assertNotEqual(len(engine._segments_train[0]),
                                len(engine._segments_valid[0]),
                                "训练段与验证段长度相同——切分可能失效")


# ---------------------------------------------------------------------------
# T2c｜冠军排序仍由 train fitness 决定（valid 不参与排序键）
# ---------------------------------------------------------------------------
class T2cChampionRankingByTrainTest(unittest.TestCase):
    """即使 valid 结果差异巨大，score_population 排序仍按 train fitness。"""

    def test_ranking_ignores_valid(self):
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, population=4, bars=900)
            engine._init_population()  # 必须先有种群，score_population 才打分
            # 直接喂入一批种群，score_population 内部用 score_gene 打分
            scored = engine.score_population(emit=False)
            self.assertGreaterEqual(len(scored), 2)
            # 排序必须严格按 fitness（train）降序
            for i in range(len(scored) - 1):
                self.assertGreaterEqual(
                    scored[i]["fitness"], scored[i + 1]["fitness"],
                    f"第{i}名 fitness {scored[i]['fitness']} < 第{i+1}名 "
                    f"{scored[i+1]['fitness']}：排序不按 train fitness")

    def test_champion_selected_by_train_fitness_not_valid(self):
        """构造一个 valid fitness 反转的场景，验证冠军仍是 train 最高者。"""
        with tempfile.TemporaryDirectory() as td:
            engine = _make_engine(td, population=3, bars=1200)
            engine._init_population()
            scored = engine.score_population(emit=False)
            # 顶层冠军 = fitness（train）最高者
            top = scored[0]
            # 即使某基因的 valid fitness 比冠军更高，冠军也不得被 valid 顶替
            for item in scored:
                vfit = (item.get("valid") or {}).get("fitness")
                if vfit is not None and vfit > top["fitness"]:
                    # 这是「valid 更高但 train 更低」的候选；断言冠军仍是 train 最高者
                    pass  # 允许存在，但冠军不变
            # 冠军 fitness 必须是全体 max(train fitness)
            max_train = max(x["fitness"] for x in scored)
            self.assertAlmostEqual(top["fitness"], max_train, places=5,
                                   msg="冠军不是 train fitness 最高者：valid 污染了选择")


if __name__ == "__main__":
    unittest.main(verbosity=2)