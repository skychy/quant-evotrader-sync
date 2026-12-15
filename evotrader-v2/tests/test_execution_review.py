import unittest
from unittest.mock import patch

import pandas as pd

from sim import engine as E


def replay(actions, bars, costs=None):
    decisions = iter(actions)

    class Trader:
        def plan(self, _):
            return E.ZonePlan('震荡区间', 100, 90)

        def decide(self, _, state):
            return next(decisions, E.BarDecision('hold'))

    df = pd.DataFrame([(99, 100, 98, 99)] * 2 + bars,
                      columns=['open', 'high', 'low', 'close'])
    df['time'] = df.index * 900
    df['atr'] = 1.0
    runner = E.EpisodeRunner(Trader(), 'review', use_ticks=False, costs=costs)
    runner.begin(df, 0)
    for j in range(1, len(df)):
        if runner.feed(df, j):
            break
    runner.finish_data_end()
    return runner.ep


def place():
    return E.BarDecision('place_stop', 'buy', 100, 95, 105, 107,
                         market_context={'delta': 10}, flow_effect='confirm')


class ExecutionReviewTests(unittest.TestCase):
    def test_context_and_net_half_exit(self):
        ep = replay([place()], [(99, 106, 94, 94)], E.ExecutionCosts(2, 3, 4))
        self.assertEqual(ep.gross_R, 0)
        self.assertAlmostEqual(ep.cost_R, 200 * .0008 / 5)
        self.assertEqual(ep.net_R, -ep.cost_R)
        self.assertEqual(ep.result_R, ep.net_R)
        step = ep.steps[1]
        self.assertEqual(step['decision']['flow_effect'], 'confirm')
        self.assertEqual(step['decision']['market_context'], {'delta': 10})
        self.assertEqual(step['extra']['counterfactual']['delta_R'], ep.net_R)

    def test_stop_only_is_rejected_without_review(self):
        ep = replay([place(), E.BarDecision('modify', sl=96)],
                    [(99, 101, 98, 100), (100, 102, 99, 101), (101, 102, 95.5, 101)])
        self.assertEqual(ep.net_R, .2)
        step = ep.steps[3]
        self.assertEqual(step['position']['sl'], 95)
        self.assertFalse(step['extra']['applied'])
        self.assertNotIn('counterfactual', step['extra'])

    def test_modify_without_future_intervention(self):
        ep = replay([place(), E.BarDecision('modify', tp2=110)],
                    [(99, 101, 98, 100), (100, 102, 99, 101), (101, 102, 95.5, 96)])
        self.assertAlmostEqual(ep.net_R, -.8)
        mod = ep.steps[3]['extra']['counterfactual']
        self.assertEqual(mod['bars'], 1)
        self.assertAlmostEqual(mod['hold_R'], -.8)  # 窗口末按收盘估值
        self.assertAlmostEqual(mod['delta_R'], 0)

    def test_modify_preserves_initial_risk_for_tp1(self):
        ep = replay([place(), E.BarDecision('modify', sl=96, tp1=107)],
                    [(99, 101, 98, 100), (100, 102, 99, 101), (101, 106, 99, 105),
                     (105, 105, 95.5, 99)])
        self.assertAlmostEqual(ep.gross_R, -.2)
        self.assertAlmostEqual(ep.steps[1]['extra']['counterfactual']['action_R'], .4)
        self.assertAlmostEqual(ep.steps[3]['extra']['counterfactual']['delta_R'], -.6)
        self.assertEqual(ep.steps[3]['extra']['counterfactual']['changes'], {'tp1': [105, 107]})
        self.assertEqual(ep.steps[3]['extra']['reaction']['next_close_change'], 4)

    def test_outward_only_for_both_sides(self):
        for side, sign in [('buy', 1), ('sell', -1)]:
            sl = 100 - sign*5
            p = E.Position(side, 100, sl, 100+sign*5, 100+sign*7)
            st = E.EpisodeState(position=p, risk=5)
            def move(a, b):
                E._apply_decision(E.BarDecision('modify', sl=100, tp1=a, tp2=b), st)
                self.assertEqual((p.sl, st.risk), (sl, 5))
            move(100+sign*9, 100+sign*11)
            expected = (100+sign*9, 100+sign*11)
            for targets in [(100+sign*8, 100+sign*10), (100+sign*12, 0),
                            (float('nan'), float('inf')), (-1, -2)]:
                move(*targets)
                self.assertEqual((p.tp1, p.tp2), expected)

    def test_only_tp2_can_move_after_half_exit(self):
        ep = replay([place(), E.BarDecision('modify', sl=100, tp1=106, tp2=110)],
                    [(99, 101, 98, 100), (100, 106, 99, 105), (105, 108, 99, 107), (107, 111, 99, 110)])
        step = ep.steps[3]
        self.assertTrue(step['position']['half_closed'])
        self.assertEqual(step['position']['tp1'], 105)
        self.assertEqual(step['position']['sl'], 95)
        self.assertEqual(step['extra']['counterfactual']['changes'], {'tp2': [107, 110]})
        self.assertEqual(ep.gross_R, 1.5)

    def test_delay_one_bar_misses_fill(self):
        ep = replay([place()], [(99, 101, 98, 99), (99, 99, 93, 94)])
        cf = ep.steps[1]['extra']['counterfactual']
        self.assertEqual(cf['delayed_R'], 0)
        self.assertEqual(cf['timing_delta_R'], -1)

    def test_cancel_does_not_use_decision_bar_or_later_actions(self):
        ep = replay([place(), E.BarDecision('cancel')],
                    [(99, 99, 98, 99), (99, 102, 92, 94)], E.ExecutionCosts(commission=1))
        self.assertIsNone(ep.net_R)
        cf = ep.steps[2]['extra']['counterfactual']
        self.assertAlmostEqual(cf['delta_R'], 1 + 195 * .0001 / 5)
        self.assertEqual(cf['action_R'], 0)

    def test_short_timeout_uses_config(self):
        short = E.BarDecision('place_limit', 'sell', 100, 105, 95, 93)
        with patch.object(E.C, 'MAX_BARS', 2), patch.object(E.C, 'SPREAD_BPS', 10):
            ep = replay([short], [(99, 101, 97, 98)])
        self.assertEqual(ep.outcome, '超时平仓')
        self.assertAlmostEqual(ep.net_R, .4 - 198 * .0005 / 5)

    def test_no_future_or_invalid_action(self):
        ep = replay([E.BarDecision('place_limit'), place()], [(99, 100, 98, 99)])
        self.assertFalse(ep.steps[1]['extra']['applied'])
        self.assertTrue(ep.steps[2]['extra']['applied'])
        for step in ep.steps[1:]:
            self.assertNotIn('counterfactual', step['extra'])

    def test_invalid_costs(self):
        for rate in [-1, float('nan'), float('inf')]:
            with self.assertRaises(ValueError):
                E.ExecutionCosts(slippage=rate)
