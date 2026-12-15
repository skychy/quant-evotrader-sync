import unittest
from unittest.mock import patch

import pandas as pd

from sim import engine as E


class EntryBarTests(unittest.TestCase):
    def run_fill(self, fill_bar, *, kind="stop", side="buy", ticks=None, use_ticks=False,
                 same_target=False, followup=None):
        sl, tp1, tp2 = (95, 105, 107) if side == "buy" else (105, 95, 93)
        if same_target:
            tp2 = tp1

        class Decider:
            calls = 0

            def plan(self, _):
                return E.ZonePlan("震荡区间", 100, 90)

            def decide(self, _, __):
                self.calls += 1
                return E.BarDecision(f"place_{kind}", side, 100, sl, tp1, tp2)

        bars = [(99, 100, 98, 99), (99, 100, 98, 99), fill_bar]
        if followup is not None:
            bars.append(followup)
        df = pd.DataFrame(bars, columns=["open", "high", "low", "close"])
        df["time"] = [j * 900 for j in range(len(bars))]
        df["atr"] = 1.0
        decider = Decider()
        runner = E.EpisodeRunner(decider, "entry-bar-test", use_ticks=use_ticks)
        runner.begin(df, 0)
        self.assertFalse(runner.feed(df, 1))
        self.assertIsNotNone(runner.state.pending)
        seg = None if ticks is None else pd.DataFrame({"bid": ticks})
        with patch.object(E.D, "ticks_in_bar", return_value=seg) as read_ticks:
            self.assertEqual(runner.feed(df, 2), runner.done)
            if followup is not None:
                self.assertFalse(runner.done)
                self.assertTrue(runner.feed(df, 3))
        if use_ticks and E.C.USE_TICK_FOR_SAME_BAR:
            read_ticks.assert_called_once_with(1800)
        else:
            read_ticks.assert_not_called()
        self.assertEqual(decider.calls, 1)
        self.assertIsNone(runner.state.pending)
        fill = runner.ep.steps[2]
        self.assertEqual(fill["decision"]["action"], "filled")
        self.assertEqual(fill["position"]["entry"], 100)
        self.assertEqual(fill["extra"]["filled_at"], 100)
        self.assertIsNone(fill["pending"])
        self.assertEqual(runner.state.risk, 5)
        return runner

    def assert_exit(self, runner, result, price, outcome, *, half_closed=False, bar_index=2):
        self.assertTrue(runner.done)
        self.assertEqual(runner.ep.outcome, outcome)
        self.assertAlmostEqual(runner.ep.result_R, result)
        self.assertEqual(len(runner.ep.steps), 4)
        exit_ = runner.ep.steps[-1]
        self.assertEqual(exit_["decision"]["action"], "auto_exit")
        self.assertEqual(exit_["bar_index"], bar_index)
        self.assertEqual(exit_["t"], bar_index * 900)
        self.assertEqual(exit_["extra"]["exit"], price)
        self.assertEqual(exit_["extra"]["outcome"], outcome)
        self.assertEqual(exit_["extra"]["half_closed"], half_closed)
        if bar_index == 2:
            fill = runner.ep.steps[-2]
            self.assertEqual((fill["bar_index"], fill["t"]), (exit_["bar_index"], exit_["t"]))
            self.assertFalse(fill["position"]["half_closed"])

    def test_open_fill_is_live_for_whole_bar(self):
        runner = self.run_fill((101, 104, 94, 101))
        self.assert_exit(runner, -1, 95, "止损")

    def test_open_can_prove_exit_before_opposite_extreme(self):
        with self.subTest("sell stop opens through both targets"):
            runner = self.run_fill((92, 106, 91, 101), side="sell")
            self.assert_exit(runner, 1.2, 93, "止盈", half_closed=True)
        with self.subTest("buy limit opens through stop"):
            runner = self.run_fill((94, 108, 93, 106), kind="limit")
            self.assert_exit(runner, -1, 95, "止损")

    def test_open_fill_uses_existing_stop_first_fallback_when_both_touched(self):
        runner = self.run_fill((100, 106, 92, 100), kind="limit", side="sell")
        self.assert_exit(runner, -1, 105, "止损")

    def test_intrabar_stop_does_not_assume_adverse_extreme_came_after_fill(self):
        runner = self.run_fill((98, 104, 94, 99))
        self.assertFalse(runner.done)
        self.assertIsNone(runner.ep.result_R)
        self.assertFalse(runner.state.position.half_closed)

    def test_intrabar_stop_close_can_prove_stop_after_fill(self):
        runner = self.run_fill((102, 106, 97, 105), side="sell")
        self.assert_exit(runner, -1, 105, "止损")

    def test_intrabar_stop_trigger_side_target_precedes_opposite_close(self):
        runner = self.run_fill((98, 106, 94, 94))
        self.assert_exit(runner, 0, 95, "止损", half_closed=True)

    def test_intrabar_stop_trigger_side_proves_equal_targets(self):
        runner = self.run_fill((98, 105, 97, 99), same_target=True)
        self.assert_exit(runner, 1, 105, "止盈", half_closed=True)

    def test_intrabar_limit_trigger_side_proves_stop(self):
        runner = self.run_fill((98, 106, 92, 100), kind="limit", side="sell")
        self.assert_exit(runner, -1, 105, "止损")

    def test_intrabar_limit_close_proves_only_first_target_and_keeps_half(self):
        runner = self.run_fill((102, 108, 98, 105), kind="limit", followup=(105, 108, 104, 107))
        fill = runner.ep.steps[-2]
        self.assertTrue(fill["position"]["half_closed"])
        self.assertAlmostEqual(fill["position"]["realized_R"], 0.5)
        self.assert_exit(runner, 1.2, 107, "止盈", half_closed=True, bar_index=3)

    def test_open_fill_can_use_ticks_for_two_competing_exits(self):
        runner = self.run_fill((101, 107, 94, 99), ticks=[101, 105, 107, 94, 99], use_ticks=True)
        self.assert_exit(runner, 1.2, 107, "止盈", half_closed=True)

    def test_ticks_ignore_prefill_stop_and_allow_later_targets(self):
        runner = self.run_fill((98, 107, 94, 99), ticks=[98, 94, 100, 105, 107, 99], use_ticks=True)
        self.assert_exit(runner, 1.2, 107, "止盈", half_closed=True)

    def test_ticks_ignore_prefill_targets_on_limit_order(self):
        runner = self.run_fill((102, 108, 94, 101), kind="limit",
                               ticks=[102, 108, 100, 94, 101], use_ticks=True)
        self.assert_exit(runner, -1, 95, "止损")

    def test_ticks_prove_postfill_stop_after_tp1_before_tp2(self):
        runner = self.run_fill((98, 107, 94, 107), ticks=[98, 100, 105, 94, 107], use_ticks=True)
        self.assert_exit(runner, 0, 95, "止损", half_closed=True)

    def test_ticks_without_trigger_or_missing_cannot_order_ambiguous_stop(self):
        for ticks in ([98, 94, 99], None):
            with self.subTest(ticks=ticks):
                runner = self.run_fill((98, 104, 94, 99), ticks=ticks, use_ticks=True)
                self.assertFalse(runner.done)

    def test_sparse_ticks_cannot_order_known_stop_after_observed_profit(self):
        runner = self.run_fill((101, 107, 94, 99), ticks=[101, 105, 107], use_ticks=True)
        self.assert_exit(runner, -1, 95, "止损")

    def test_disabled_ticks_do_not_confirm_ambiguous_stop(self):
        with patch.object(E.C, "USE_TICK_FOR_SAME_BAR", False):
            runner = self.run_fill((98, 104, 94, 99), ticks=[98, 100, 94, 99], use_ticks=True)
        self.assertFalse(runner.done)


if __name__ == "__main__":
    unittest.main()
