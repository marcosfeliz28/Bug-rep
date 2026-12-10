"""Regresiones financieras: hipótesis explícitas, tiempos de entrada y cobertura OHLC."""
import copy
import unittest
from unittest.mock import patch

from protoradar.analysis import BLOCKED, CONFIRMED, analyze, has_pump
from protoradar.backtest import DAY, run_backtest, summarize
from protoradar.config import Config
from protoradar.tracker import advance, new_outcome
from tests.scenarios import STEP, flat, klines, pump_breakdown

NOW = 1_800_000_000_000
MICRO = dict(funding=0.01, oi=-1, spread=0.01, taker=0.8)


def setup(**changes):
    row = dict(symbol='T', candle=NOW - 1, live=100.0, stop=105.0, observed=NOW,
               score=80, targets=[95.0, 90.0, 85.0], cost_pct=0.14, rr_target=2)
    row.update(changes)
    return new_outcome(row)


def bar(index, *, o=100, h=101, l=98, c=99):
    start = NOW + index * STEP
    return [start, o, h, l, c, 1, start + STEP - 1, 100, 0, 0, 0, 0]


def example(cfg=Config(), **changes):
    prices, volumes = pump_breakdown()
    args = dict(tick=0.0001, now_ms=NOW, cfg=cfg, **MICRO)
    args.update(changes)
    return analyze('T', klines(prices, NOW, volumes),
                   dict(priceChangePercent=30, lastPrice=prices[-1], quoteVolume=1e7), **args)


class NetRiskPolicyTests(unittest.TestCase):
    def test_fixed_tp2_passes_but_tp1_below_one_is_disclosed(self):
        row = example()
        self.assertEqual(row['status'], CONFIRMED)
        self.assertEqual(row['rr_target'], 2)
        self.assertLess(row['net_rr'][0], 1)
        self.assertGreater(row['selected_net_rr'], 1)
        self.assertAlmostEqual(row['cost_pct'], 0.14)

    def test_tp1_gate_cannot_hide_positive_costs(self):
        row = example(Config(rr_target=1, min_net_rr=1))
        self.assertEqual(row['status'], BLOCKED)
        self.assertIn('R:R neto de TP1 inferior a 1', row['blocks'])
        self.assertEqual(row['targets'], [])
        self.assertLess(row['selected_net_rr'], 1)

    def test_unrounded_rr_drives_gate(self):
        selected = example()['selected_net_rr']
        passing = example(Config(min_net_rr=selected - 1e-7))
        failing = example(Config(min_net_rr=selected + 1e-7))
        self.assertEqual(passing['status'], CONFIRMED)
        self.assertEqual(failing['status'], BLOCKED)
        self.assertEqual(failing['targets'], [])
        self.assertEqual(failing['net_rr'], [])
        self.assertAlmostEqual(passing['selected_net_rr'], failing['selected_net_rr'])
        self.assertEqual(len(passing['net_rr']), 3)

    def test_nonfinite_microstructure_blocks(self):
        for field in ('funding', 'oi', 'spread', 'taker'):
            with self.subTest(field=field):
                row = example(**{field: float('nan')})
                self.assertEqual(row['status'], BLOCKED)
                self.assertIn('Microestructura incompleta', row['blocks'])

    def test_has_pump_without_indicator_work_and_closed_only(self):
        prices, volume = pump_breakdown()
        candles = klines(prices + [3], NOW + STEP, volume + [100])
        with patch('protoradar.analysis.macd_hist', side_effect=AssertionError('heavy indicator')):
            self.assertTrue(has_pump(candles, {'priceChangePercent': 30}, NOW))
        self.assertFalse(has_pump(klines(flat(), NOW), {'priceChangePercent': 0}, NOW))

    def test_invalid_ohlc_or_time_gap_rejected(self):
        prices, volumes = pump_breakdown()
        candles = klines(prices, NOW, volumes)
        invalid = copy.deepcopy(candles)
        invalid[-1][2] = 0.1
        self.assertFalse(has_pump(invalid, {'priceChangePercent': 30}, NOW))
        self.assertFalse(has_pump(candles[:50] + candles[51:], {'priceChangePercent': 30}, NOW))


class OutcomeCoverageTests(unittest.TestCase):
    def test_tick_rounded_target_touch(self):
        o = setup(live=100.03, stop=105.1, targets=[95.0, 89.9, 84.9])
        advance(o, [bar(0, l=94.99)], NOW + STEP)
        self.assertEqual(o['tp_hit'], 1)
        self.assertEqual(o['tp1_exit_price'], 95.0)
        expected = (100.03 - 95) / (105.1 - 100.03) - 0.14 / (100 * (105.1 - 100.03) / 100.03)
        self.assertAlmostEqual(o['realized_r_tp1'], expected)
        not_touched = setup(live=100.03, stop=105.1, targets=[95.0, 89.9, 84.9])
        advance(not_touched, [bar(0, l=95.01)], NOW + STEP)
        self.assertEqual(not_touched['tp_hit'], 0)

    def test_same_candle_is_flagged_and_stop_first_assumed(self):
        o = advance(setup(), [bar(0, h=106, l=80)], NOW + STEP)
        self.assertEqual(o['result'], 'STOP')
        self.assertTrue(o['ambiguous'])
        self.assertTrue(o['policy_results']['tp1']['ambiguous'])
        self.assertAlmostEqual(o['realized_r_tp1'], -1.028)

    def test_gap_through_stop_fills_at_open(self):
        o = advance(setup(), [bar(0, o=110, h=111, l=109, c=110)], NOW + STEP)
        self.assertEqual(o['exit_price'], 110)
        self.assertAlmostEqual(o['net_r'], -2.028)

    def test_pre_entry_extremes_are_not_fills(self):
        o = setup(observed=NOW + 1000)
        advance(o, [bar(0, h=110, l=80)], NOW + STEP)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['tp_hit'], 0)
        self.assertEqual(o['data_quality'], 'pending_initial')
        self.assertTrue(o['coverage_pending'])
        self.assertFalse(o['metric_valid'])
        self.assertIsNone(o['realized_r_tp1'])

    def test_missing_candles_wait_before_using_a_later_target(self):
        o = advance(setup(), [bar(4, l=80)], NOW + 5 * STEP)
        self.assertFalse(o['metric_valid'])
        self.assertEqual(o['data_quality'], 'pending_candles')
        self.assertIsNone(o['closed'])
        self.assertEqual(o['tp_hit'], 0)
        self.assertIsNone(o['realized_r_tp1'])
        out = summarize([o], 300, Config())
        self.assertEqual(out['excluded_trades'], 1)
        self.assertIsNone(out['expectancy_r_tp1'])
        self.assertIsNone(out['tp1_rate'])

    def test_expiry_mark_to_market_and_ignore_after_horizon(self):
        candles = [bar(i) for i in range(12)] + [bar(12, h=150, l=1)]
        o = advance(setup(), candles, NOW + 13 * STEP, track_hours=1)
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertEqual(o['exit_price'], 99)
        self.assertEqual(o['closed'], NOW + 12 * STEP - 1)
        self.assertTrue(o['metric_valid'])
        self.assertAlmostEqual(o['realized_r_tp1'], 0.172)
        out = summarize([o], 301, Config())
        self.assertEqual(out['expectancy_r_tp1'], 0.172)
        self.assertEqual(out['expectancy_r_selected_target'], 0.172)

    def test_expiry_without_coverage_has_no_fabricated_pnl(self):
        o = advance(setup(), [bar(0)], NOW + 25 * 3_600_000)
        self.assertIsNone(o['result'])
        self.assertIsNone(o['closed'])
        self.assertTrue(o['coverage_pending'])
        self.assertIsNone(o['exit_price'])
        self.assertIsNone(o['net_r'])
        self.assertFalse(o['metric_valid'])

    def test_tp1_policy_stays_a_win_after_later_stop(self):
        o = advance(setup(), [bar(0, l=94), bar(1, h=106)], NOW + 2 * STEP)
        self.assertEqual(o['result'], 'TP1+STOP')
        self.assertAlmostEqual(o['realized_r_tp1'], 0.972)
        self.assertAlmostEqual(o['policy_results']['tp2']['net_r'], -1.028)
        self.assertFalse(o['policy_results']['tp1']['ambiguous'])

    def test_legacy_outcome_is_not_reconstructed_with_new_costs(self):
        o = setup()
        del o['outcome_version']
        advance(o, [bar(0, l=80)], NOW + STEP)
        self.assertEqual(o['result'], 'LEGACY_NO_VERIFICABLE')
        self.assertFalse(o['metric_valid'])
        self.assertIsNone(o['net_r'])

    def test_reprocessing_closed_outcome_is_idempotent(self):
        o = advance(setup(), [bar(0, l=80)], NOW + STEP)
        before = copy.deepcopy(o)
        advance(o, [bar(1, h=150, l=1)], NOW + 2 * STEP)
        self.assertEqual(o, before)


class BacktestTimingTests(unittest.TestCase):
    def test_less_than_full_day_is_not_labelled_24h(self):
        closes, volumes = pump_breakdown()
        tail = [closes[-1] * (1 - .004 * i) for i in range(1, 60)]
        out = run_backtest(klines(closes + tail, NOW, volumes + [150000] * len(tail)), Config())
        self.assertEqual(out['trades'], 0)

    def test_complete_history_finds_modeled_trade(self):
        closes, volumes = pump_breakdown()
        tail = [closes[-1] * (1 - .004 * i) for i in range(1, 60)]
        candles = klines([1.0] * 150 + closes + tail, NOW,
                         [100000] * 150 + volumes + [150000] * len(tail))
        out = run_backtest(candles, Config())
        self.assertGreaterEqual(out['trades'], 1)
        self.assertEqual(out['verified_trades'], out['trades'])
        self.assertIn('TP3', out['results'])
        self.assertIsNotNone(out['expectancy_r_tp1'])

    def test_entry_price_and_signal_history_do_not_use_future_extremes(self):
        candles = klines([1 + i / 1000 for i in range(300)], NOW)
        calls = []
        def inspect(symbol, window, ticker, **kwargs):
            calls.append((window, ticker, kwargs))
            self.assertLess(window[-1][6], kwargs['now_ms'])
            return None
        with patch('protoradar.backtest.has_pump', return_value=True), patch('protoradar.backtest.analyze', side_effect=inspect):
            run_backtest(candles, Config())
        first_window, ticker, kwargs = calls[0]
        self.assertEqual(first_window[-1], candles[DAY])
        self.assertEqual(kwargs['now_ms'], candles[DAY + 1][0])
        self.assertEqual(ticker['lastPrice'], float(candles[DAY + 1][1]))
        expected_day = 100 * (float(candles[DAY][4]) / float(candles[0][4]) - 1)
        self.assertAlmostEqual(ticker['priceChangePercent'], expected_day)


if __name__ == '__main__':
    unittest.main()
