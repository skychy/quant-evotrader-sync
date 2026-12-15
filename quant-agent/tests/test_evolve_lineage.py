# -*- coding: utf-8 -*-
"""E5 回归：指纹血统后端记录（dataset_fingerprint / lineage / seed / run_id）。

背景：GITHUB-EVOLUTION-TRADING-RESEARCH P1-4——决策卡记录
``dataset_fingerprint``、``seed``、``code_version``、``run_id``；
``individuals`` 展开 parents 指纹。当前 ``gene.meta.parents`` 有字段，
但结果里没展开。本测试把这些字段变成可验证证据。

本测试不修改任何策略行为；只读校验 + 只写临时目录。
环境无 pytest 时用 unittest（已用 unittest 编写）。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tradeagent.evolve import config as C
from tradeagent.evolve import insights as I
from tradeagent.evolve import store
from tradeagent.evolve.engine import EvolutionEngine


def _gene(name: str, parents=None, lookback: int = 55,
           origin: str = "seed") -> dict:
    return {
        "version": 1, "name": name,
        "entry": {"type": "donchian_break", "params": {"lookback": lookback}},
        "direction": "both",
        "exit": {"sl_pct": 0.018, "tp_pct": 0.06, "trail_pct": 0.012,
                 "max_hold_bars": 160},
        "sizing": {"risk_pct": 0.01},
        "meta": {"origin": origin, "parents": list(parents or []), "reason": ""},
    }


def _item(name: str, fitness: float = 5.73, parents=None,
           lookback: int = 55, origin: str = "mutation") -> dict:
    return {
        "gene": _gene(name, parents, lookback, origin),
        "fitness": fitness,
        "metrics": {"avg_return_pct": 1.2, "win_rate_pct": 55.0,
                    "max_dd_pct": 2.0, "trades": 20},
        "valid": {"fitness": 0.9,
                  "metrics": {"avg_return_pct": 0.5, "win_rate_pct": 50.0,
                              "max_dd_pct": 1.0, "trades": 10}},
    }


class LineageFieldsTest(unittest.TestCase):
    """决策卡字段：lineage / dataset_fingerprint / seed / code_version / run_id。"""

    def test_decision_contains_lineage_and_dataset_fingerprint(self):
        top = _item("m-abc", parents=["seed-donchian"], lookback=78)
        gene_map = I.lineage_map([top])
        card = I.build_decision(
            generation=1, top=top, data_cfg=C.DataCfg(), mode="learning",
            ts=1, population_sig="sig-1",
            dataset_fingerprint="ds-test123", seed=20261212,
            code_version=I.EVOLVE_CODE_VERSION, run_id="run-abc",
            gene_map=gene_map)
        # parents 展开成「名字 + 指纹」（父代不在 map 中时指纹为空）
        parents = card["gene"]["parents"]
        self.assertEqual(len(parents), 1)
        self.assertEqual(parents[0]["name"], "seed-donchian")
        self.assertIn("fingerprint", parents[0])
        # 顶层血统链
        self.assertEqual(card["lineage"]["name"], "m-abc")
        self.assertEqual(card["lineage"]["depth"], 0)
        self.assertEqual(card["lineage"]["parents"][0]["name"], "seed-donchian")
        self.assertEqual(card["dataset_fingerprint"], "ds-test123")
        self.assertEqual(card["seed"], 20261212)
        self.assertEqual(card["code_version"], I.EVOLVE_CODE_VERSION)
        self.assertEqual(card["run_id"], "run-abc")

    def test_parent_fingerprint_resolved_from_gene_map(self):
        parent = _gene("seed-donchian", lookback=55, origin="seed")
        child = _gene("m-abc", parents=["seed-donchian"], lookback=78)
        gene_map = {"seed-donchian": parent, "m-abc": child}
        top = _item("m-abc", parents=["seed-donchian"], lookback=78)
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning", ts=1,
                                population_sig="s", run_id="r",
                                gene_map=gene_map)
        fp = card["gene"]["parents"][0]["fingerprint"]
        self.assertTrue(fp.startswith("g-"))
        # 与基因指纹一致
        from tradeagent.evolve import gene as G
        self.assertEqual(fp, G.fingerprint(parent))

    def test_missing_new_fields_are_backward_compatible(self):
        # 旧卡片没有新字段：不报错，新字段取空值/None
        top = _item("seed-donchian", parents=[], lookback=55, origin="seed")
        card = I.build_decision(generation=1, top=top, data_cfg=C.DataCfg(),
                                mode="learning", ts=1, population_sig="s")
        self.assertEqual(card["dataset_fingerprint"], "")
        self.assertIsNone(card["seed"])
        self.assertEqual(card["code_version"], "")
        self.assertEqual(card["run_id"], "")

    def test_dataset_fingerprint_deterministic_and_sensitive(self):
        kwargs = dict(symbols=["BTCUSDT"], interval="15m", bars=1200,
                      first_t=1700000000, last_t=170000354000,
                      data_hash="abc", source="binance")
        fp1 = I.dataset_fingerprint(**kwargs)
        fp2 = I.dataset_fingerprint(**kwargs)
        self.assertEqual(fp1, fp2)
        self.assertTrue(fp1.startswith("ds-"))
        kwargs["bars"] = 2400
        self.assertNotEqual(I.dataset_fingerprint(**kwargs), fp1)
        kwargs["bars"] = 1200
        kwargs["data_hash"] = "def"
        self.assertNotEqual(I.dataset_fingerprint(**kwargs), fp1)


class StoreBackwardCompatTest(unittest.TestCase):
    """store 读写向后兼容：旧数据无新字段不报错。"""

    def test_normalize_lineage_fills_missing_fields(self):
        old = {"id": "dec-0-1", "ts": 1, "generation": 0,
               "gene": {"name": "x"}}
        norm = store.normalize_lineage(old)
        self.assertEqual(norm["dataset_fingerprint"], "")
        self.assertIsNone(norm["seed"])
        self.assertEqual(norm["code_version"], "")
        self.assertEqual(norm["run_id"], "")
        self.assertEqual(norm["lineage"], None)
        self.assertEqual(norm["gene"]["parents"], [])

    def test_old_record_roundtrip_no_error(self):
        with tempfile.TemporaryDirectory() as td:
            workdir = Path(td)
            store.append_decision(workdir, {"id": "dec-9-1", "ts": 1,
                                            "generation": 9,
                                            "gene": {"name": "legacy"}})
            cards = store.load_decisions(workdir, limit=10)
            self.assertEqual(len(cards), 1)
            norm = store.normalize_lineage(cards[0])
            self.assertEqual(norm["id"], "dec-9-1")
            self.assertEqual(norm["gene"]["parents"], [])


class EngineRecordLineageTest(unittest.TestCase):
    """真实引擎 _record_generation：新字段写入结果与决策卡。"""

    def test_record_generation_persists_lineage_fields(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = C.EvolveCfg()
            cfg.llm.enabled = False
            engine = EvolutionEngine(td, cfg)
            top = _item("m-abc", parents=["seed-donchian"], lookback=78)
            engine.generation = 1
            rec = engine._record_generation([top], [top])

            # 结果记录含血统字段
            for key in ("dataset_fingerprint", "seed", "code_version",
                        "run_id"):
                self.assertIn(key, rec)
            self.assertEqual(rec["seed"], int(cfg.evolution.seed))
            self.assertEqual(rec["code_version"], I.EVOLVE_CODE_VERSION)
            # individuals 展开 parents
            self.assertEqual(rec["individuals"][0]["parents"][0]["name"],
                             "seed-donchian")

            rows = store.load_results(Path(td), limit=10)
            self.assertEqual(len(rows), 1)
            self.assertIn("run_id", rows[-1])

            cards = store.load_decisions(Path(td), limit=10)
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["champion"], "m-abc")
            self.assertEqual(cards[0]["run_id"], rec["run_id"])
            self.assertEqual(cards[0]["gene"]["parents"][0]["name"],
                             "seed-donchian")


if __name__ == "__main__":
    unittest.main()
