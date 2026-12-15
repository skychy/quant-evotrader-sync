# -*- coding: utf-8 -*-
"""E2 回归：防未来函数截断测试。

背景：回测器在 README 中声称「信号只用当前及过去的已收盘 K 线计算，下一根
开盘成交（无未来函数）」。此测试把该口头承诺变成可验证证据：

  - 对每个 entry type，取同一段 bars，截掉最后 N 根（N=1,2,5,10）后重算
    ``_signals()``，要求**前缀逐位相同**（即前 len-N 根信号不因截断而改变）。
  - 对 ``run_segment()``：截断前已平仓的交易必须一致。即完整回测中在截断点
    之前（exit_idx < len-N）已平仓的交易，与截断回测中对应交易逐笔相同
    （按 ``Trade.as_dict()`` 比较，且 ``summarize()`` 汇总一致）。

本测试只读不改：不修改 backtest.py / gene.py 任何行为，纯新增测试文件。
若环境无 pytest，使用 unittest（已用 unittest 编写，pytest 亦可发现）。
"""
from __future__ import annotations

import unittest

from tradeagent.evolve import backtest as BT
from tradeagent.evolve import gene as G
from tradeagent.evolve import market as M


def _gene_for(etype: str) -> dict:
    """为每个入场类型构造一个合法基因（优先用种子基因，否则手工构造）。"""
    for raw in G.SEED_GENES:
        if raw["entry"]["type"] == etype:
            g, _ = G.normalize(raw)
            return g
    # 兜底：手工构造合法基因（不应走到这里，因为种子覆盖全部类型）
    fallback_params = {
        "ema_cross": {"fast": 12, "slow": 48},
        "rsi_reversion": {"period": 14, "lo": 30, "hi": 70},
        "donchian_break": {"lookback": 55},
        "macd_cross": {"fast": 12, "slow": 26, "signal": 9},
        "atr_trend": {"ema": 120, "atr_n": 14},
    }
    g, _ = G.normalize({
        "name": f"t-{etype}",
        "entry": {"type": etype, "params": fallback_params[etype]},
        "direction": "both",
        "exit": {"sl_pct": 0.015, "tp_pct": 0.04, "trail_pct": 0.0,
                 "max_hold_bars": 96},
        "sizing": {"risk_pct": 0.01},
    })
    return g


class NoLookaheadSignalsTest(unittest.TestCase):
    """E2a：_signals() 前缀不变性——去掉尾部 N 根不影响前面所有信号。"""

    def test_signals_prefix_invariant_for_all_entry_types(self):
        bars = M.synthetic_bars(seed=42, n=800)
        n_full = len(bars)
        for etype in sorted(G.ENTRY_SPECS):
            gene = _gene_for(etype)
            full = BT._signals(gene, bars)
            self.assertEqual(len(full), n_full, f"{etype}: 信号长度")
            for n_cut in (1, 2, 5, 10):
                truncated = BT._signals(gene, bars[:-n_cut])
                keep = n_full - n_cut
                self.assertEqual(
                    truncated, full[:keep],
                    f"{etype} N={n_cut}: 截断后前 {keep} 根信号不一致 "
                    f"(首个差异 bar 由 unittest 定位)")
                # 显式逐位断言（帮助定位首个差异 bar）
                for i in range(keep):
                    if truncated[i] != full[i]:
                        self.fail(
                            f"{etype} N={n_cut}: bar {i} 信号不一致 "
                            f"截断={truncated[i]} 全量={full[i]}")


class NoLookaheadRunSegmentTest(unittest.TestCase):
    """E2b：run_segment() 截断前已平仓的交易必须一致。"""

    def _cfg(self) -> BT.BacktestCfg:
        return BT.BacktestCfg(fee_bps=1.0, slippage_bps=0.0, initial_equity=1000.0)

    def test_trades_before_cutoff_identical(self):
        bars = M.synthetic_bars(seed=7, n=800)
        cfg = self._cfg()
        for etype in sorted(G.ENTRY_SPECS):
            gene = _gene_for(etype)
            full = BT.run_segment(gene, bars, cfg)
            for n_cut in (1, 2, 5, 10):
                cutoff = len(bars) - n_cut
                truncated = BT.run_segment(gene, bars[:-n_cut], cfg)
                # 完整回测中在截断点前已平仓的交易
                full_before = [t for t in full.trades if t.exit_idx < cutoff]
                # 截断回测中所有交易都发生在 cutoff 之前
                # （截断段只有 len-N 根，exit_idx <= cutoff-1）
                # 截断回测最多比 full_before 多一笔：末尾 data_end 平仓
                self.assertLessEqual(
                    len(truncated.trades), len(full_before) + 1,
                    f"{etype} N={n_cut}: 截断回测交易数异常偏多 "
                    f"(截断={len(truncated.trades)} "
                    f"full_before={len(full_before)})")
                # full_before 必须是截断回测的前缀（逐笔一致）
                self.assertGreaterEqual(
                    len(truncated.trades), len(full_before),
                    f"{etype} N={n_cut}: 截断回测交易少于完整回测截断前交易")
                for j, (t_full, t_cut) in enumerate(
                        zip(full_before, truncated.trades)):
                    self.assertEqual(
                        t_full.as_dict(), t_cut.as_dict(),
                        f"{etype} N={n_cut}: 第 {j} 笔截断前交易不一致 "
                        f"full={t_full.as_dict()} truncated={t_cut.as_dict()}")
                # 用 summarize() 汇总对比（截断前交易的口径）
                full_seg = BT.SegmentResult(trades=list(full_before))
                cut_seg = BT.SegmentResult(
                    trades=list(truncated.trades[:len(full_before)]))
                m_full = BT.summarize([full_seg])
                m_cut = BT.summarize([cut_seg])
                for key in ("trades", "wins", "losses", "win_rate_pct",
                            "avg_hold_bars", "profit_factor"):
                    self.assertEqual(
                        m_full[key], m_cut[key],
                        f"{etype} N={n_cut}: summarize {key} 不一致 "
                        f"(full={m_full[key]} cut={m_cut[key]})")


if __name__ == "__main__":
    unittest.main()
