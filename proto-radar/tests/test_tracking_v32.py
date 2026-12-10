"""Regresiones v3.2 de cobertura verificable, expiración y muestra sin solapamientos."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import threading
import unittest

from protoradar.storage import OUTCOME_FIELDS, Store
from protoradar.tracker import CANDLE_MS, advance, new_outcome

BASE = 1_800_000_000_000
STEP = CANDLE_MS
HOUR = 3_600_000


def row(symbol='T', offset=0, **changes):
    value = dict(symbol=symbol, candle=BASE + offset - 1, live=100., stop=105.,
                 observed=BASE + offset, score=80, targets=[95., 90., 85.],
                 cost_pct=.14, rr_target=2, status='CONFIRMACION TECNICA')
    value.update(changes)
    return value


def bar(index, opened=100., high=101., low=98., close=99.):
    start = BASE + index * STEP
    return [start, str(opened), str(high), str(low), str(close), '1',
            start + STEP - 1, '100']


def coverage(outcome, prices=(100., 99.), **changes):
    start, end = outcome['opened'], outcome['entry_boundary_end_ms']
    value = dict(start_ms=start, end_ms=end, asof_ms=end + 1, complete=True,
                 trades=[dict(a=100 + i, T=start + i * 1000, p=str(price))
                         for i, price in enumerate(prices)],
                 terminal_reason='short_page', page_count=1)
    value.update(changes)
    return value


class BoundaryCoverageTests(unittest.TestCase):
    def test_midbar_waits_and_does_not_consume_later_tp3(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        advance(o, [bar(0, high=110, low=80), bar(1, low=84, close=85)], BASE + 2 * STEP)
        self.assertIsNone(o['closed'])
        self.assertFalse(o['metric_valid'])
        self.assertTrue(o['coverage_pending'])
        self.assertEqual(o['coverage_status'], 'pending_initial')
        self.assertEqual(o['last_candle'], BASE - 1)
        self.assertEqual(o['tp_hit'], 0)
        self.assertIsNone(o['net_r'])

    def test_complete_boundary_then_future_tp3_is_eligible(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        candles = [bar(0, high=110, low=80)] + [bar(i) for i in range(1, 4)]
        candles.append(bar(4, opened=99, high=100, low=84, close=85))
        advance(o, candles, BASE + 5 * STEP, initial_coverage=coverage(o))
        self.assertEqual(o['result'], 'TP3')
        self.assertTrue(o['metric_valid'])
        self.assertFalse(o['coverage_pending'])
        self.assertAlmostEqual(o['net_r'], 2.972)
        self.assertEqual(o['data_quality'], 'complete')
        self.assertLess(o['mae_r'], 1)
        self.assertFalse(o['ambiguous'])
        self.assertEqual(o['initial_coverage_evidence']['trade_count'], 2)

    def test_initial_tp3_uses_trade_time_and_preserves_model_costs(self):
        source = row(offset=120_000, candle=BASE - 1)
        o = new_outcome(source)
        source['targets'][2], source['cost_pct'] = 1, 99
        packet = coverage(o, (100, 94, 89, 84))
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertEqual(o['result'], 'TP3')
        self.assertEqual(o['closed'], o['opened'] + 3000)
        self.assertTrue(o['metric_valid'])
        self.assertAlmostEqual(o['net_r'], 2.972)
        self.assertEqual(o['targets'], [95, 90, 85])
        self.assertFalse(o['ambiguous'])

    def test_initial_tp1_before_stop_preserves_independent_tp1_policy(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        advance(o, [], BASE + STEP, initial_coverage=coverage(o, (100, 94, 106)))
        self.assertEqual(o['result'], 'TP1+STOP')
        self.assertAlmostEqual(o['realized_r_tp1'], .972)
        self.assertAlmostEqual(o['net_r'], -1.228)
        self.assertEqual(o['exit_price'], 106)
        self.assertFalse(o['ambiguous'])

    def test_initial_stop_before_downmove_does_not_use_later_low(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        advance(o, [], BASE + STEP, initial_coverage=coverage(o, (100, 106, 84)))
        self.assertEqual(o['result'], 'STOP')
        self.assertEqual(o['tp_hit'], 0)
        self.assertEqual(o['mfe_r'], 0)
        self.assertAlmostEqual(o['mae_r'], 1.2)
        self.assertTrue(o['metric_valid'])

    def test_incomplete_pagination_never_consumes_a_favorable_prefix(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o, (100, 84), complete=False, reason='coverage_limit', next_id=102)
        o['entry_coverage'] = packet
        advance(o, [bar(1, low=84, close=85)], BASE + 2 * STEP)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['tp_hit'], 0)
        self.assertFalse(o['initial_coverage_done'])
        self.assertEqual(o['entry_coverage']['next_id'], 102)
        self.assertEqual(o['coverage_reason'], 'coverage_limit')
        packet.update(complete=True, terminal_reason='short_page')
        advance(o, [], BASE + 2 * STEP)
        self.assertEqual(o['result'], 'TP3')
        self.assertTrue(o['metric_valid'])

    def test_rejects_pre_observation_print_in_complete_packet(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o, (106, 84))
        packet['trades'][0]['T'] = o['opened'] - 1
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['coverage_reason'], 'initial_trades_invalid')
        self.assertFalse(o['metric_valid'])

    def test_packet_interval_must_exactly_match_observation_boundary(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o, start_ms=o['opened'] - 60_000)
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertEqual(o['coverage_reason'], 'initial_interval_mismatch')
        self.assertIsNone(o['closed'])

    def test_packet_ids_must_be_contiguous(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o)
        packet['trades'][1]['a'] += 1
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertEqual(o['coverage_reason'], 'initial_trade_id_gap')
        self.assertIsNone(o['closed'])

    def test_complete_boolean_without_terminal_proof_is_insufficient(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o)
        packet.pop('terminal_reason')
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertEqual(o['coverage_reason'], 'initial_terminal_proof_missing')
        self.assertFalse(o['metric_valid'])

    def test_packet_from_future_cutoff_does_not_advance_open_window(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        advance(o, [], BASE + STEP, initial_coverage=coverage(o, (100, 84)),
                coverage_asof_ms=BASE + 150_000)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['coverage_reason'], 'initial_window_not_closed')

    def test_empty_exhausted_window_is_explicit_zero_prints(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        advance(o, [], BASE + STEP,
                initial_coverage=coverage(o, (), terminal_reason='empty_page'))
        self.assertTrue(o['metric_valid'])
        self.assertEqual(o['initial_coverage_evidence']['trade_count'], 0)
        self.assertEqual(o['last_close'], 100)
        self.assertEqual(o['last_candle'], BASE + STEP - 1)
        self.assertEqual(o['mfe_r'], 0)
        self.assertIsNone(o['closed'])

    def test_stale_signal_candle_does_not_create_pre_entry_gap(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 2 * STEP - 1))
        self.assertEqual(o['last_candle'], BASE - 1)
        advance(o, [], BASE + STEP, initial_coverage=coverage(o))
        self.assertTrue(o['metric_valid'])
        self.assertEqual(o['data_gaps'], 0)

    def test_irrecoverable_initial_history_is_excluded_without_fill(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        packet = coverage(o, complete=False, reason='trade_history_unavailable')
        advance(o, [], BASE + 49 * HOUR, initial_coverage=packet, finalize_missing=True)
        self.assertEqual(o['result'], 'DATOS_INCOMPLETOS')
        self.assertEqual(o['coverage_status'], 'unverifiable')
        self.assertFalse(o['metric_valid'])
        self.assertIsNone(o['exit_price'])
        self.assertIsNone(o['net_r'])


class ExpiryAndLegacyTests(unittest.TestCase):
    def test_horizon_is_frozen_at_entry_despite_shorter_configuration(self):
        o = new_outcome(row(track_hours=24))
        advance(o, [bar(i) for i in range(24)], BASE + 2 * HOUR, 24)
        self.assertIsNone(o['closed'])
        advance(o, [bar(i) for i in range(24, 288)], BASE + 24 * HOUR, 1)
        self.assertEqual(o['track_hours'], 24)
        self.assertEqual(o['horizon_source'], 'signal')
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertEqual(o['closed'], BASE + 24 * HOUR - 1)
        self.assertTrue(o['metric_valid'])

    def test_unspecified_horizon_freezes_at_first_advance(self):
        o = new_outcome(row())
        advance(o, [bar(0)], BASE + STEP, 1)
        advance(o, [bar(i) for i in range(1, 12)], BASE + HOUR, 24)
        self.assertEqual(o['track_hours'], 1)
        self.assertEqual(o['horizon_source'], 'first_advance_configuration')
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertEqual(o['closed'], BASE + HOUR - 1)

    def test_legacy_unknown_horizon_after_progress_does_not_wait_forever(self):
        o = new_outcome(row())
        advance(o, [bar(i) for i in range(24)], BASE + 2 * HOUR, 24)
        o.pop('track_hours')
        o.pop('horizon_source')
        o['outcome_version'] = 2
        advance(o, [], BASE + 2 * HOUR + 1, 1)
        self.assertEqual(o['result'], 'DATOS_INCOMPLETOS')
        self.assertEqual(o['coverage_reason'], 'horizon_unknown_after_progress')
        self.assertEqual(o['data_quality'], 'legacy_unverified')
        self.assertFalse(o['metric_valid'])
        self.assertIsNone(o['exit_price'])
        self.assertIsNone(o['net_r'])

    def test_expired_missing_last_two_bars_waits_then_recovers(self):
        o = new_outcome(row())
        advance(o, [bar(i) for i in range(10)], BASE + HOUR + 1, 1)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['last_candle'], BASE + 10 * STEP - 1)
        self.assertEqual(o['coverage_status'], 'pending_candles')
        self.assertFalse(o['metric_valid'])
        advance(o, [bar(10), bar(11)], BASE + HOUR + 1000, 1)
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertEqual(o['closed'], BASE + HOUR - 1)
        self.assertTrue(o['metric_valid'])
        self.assertAlmostEqual(o['realized_r_tp1'], .172)
        self.assertAlmostEqual(o['net_r'], .172)

    def test_missing_bar_blocks_later_tp_until_gap_is_filled(self):
        o = new_outcome(row())
        later = bar(1, low=84, close=85)
        advance(o, [later], BASE + 2 * STEP)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['tp_hit'], 0)
        self.assertEqual(o['last_candle'], BASE - 1)
        advance(o, [bar(0), later], BASE + 2 * STEP)
        self.assertEqual(o['result'], 'TP3')
        self.assertTrue(o['metric_valid'])
        self.assertEqual(o['data_quality'], 'complete')

    def test_explicit_exhausted_gap_finalizes_without_assumed_loss(self):
        o = new_outcome(row())
        advance(o, [bar(0)], BASE + HOUR, 1, finalize_missing=True)
        self.assertEqual(o['result'], 'DATOS_INCOMPLETOS')
        self.assertFalse(o['metric_valid'])
        self.assertIsNone(o['net_r'])
        self.assertIsNone(o['realized_r_tp1'])

    def test_cutoff_clock_prevents_expiry_against_later_wall_time(self):
        o = new_outcome(row())
        candles = [bar(i) for i in range(12)]
        advance(o, candles, BASE + HOUR + 1000, 1, coverage_asof_ms=BASE + 10 * STEP)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['last_candle'], BASE + 10 * STEP - 1)
        self.assertTrue(o['metric_valid'])
        advance(o, candles, BASE + HOUR + 1000, 1, coverage_asof_ms=BASE + HOUR + 1)
        self.assertEqual(o['result'], 'EXPIRADA')

    def test_midbar_expiry_ignores_final_partial_bar_under_named_policy(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        candles = [bar(i) for i in range(1, 12)]
        candles.append(bar(12, high=200, low=1))
        deadline = o['opened'] + HOUR
        advance(o, candles, deadline + 1, 1, initial_coverage=coverage(o))
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertEqual(o['closed'], BASE + HOUR - 1)
        self.assertLess(o['closed'], deadline)
        self.assertEqual(o['expiry_policy'], 'last_full_close_before_horizon')
        self.assertTrue(o['metric_valid'])
        self.assertAlmostEqual(o['net_r'], .172)

    def test_conflicting_candles_remain_pending_until_replaced(self):
        o = new_outcome(row())
        advance(o, [bar(0), bar(0, low=84, close=85)], BASE + STEP)
        self.assertIsNone(o['closed'])
        self.assertEqual(o['coverage_reason'], 'invalid_candle')
        advance(o, [bar(0, low=84, close=85)], BASE + STEP)
        self.assertEqual(o['result'], 'TP3')
        self.assertTrue(o['metric_valid'])

    def test_later_ohlc_ambiguity_is_still_explicit_stop_first(self):
        o = new_outcome(row())
        advance(o, [bar(0, high=106, low=84)], BASE + STEP)
        self.assertEqual(o['result'], 'STOP')
        self.assertTrue(o['metric_valid'])
        self.assertTrue(o['ambiguous'])
        self.assertEqual(o['ambiguous_candles'], 1)
        self.assertTrue(o['policy_results']['tp1']['ambiguous'])

    def test_existing_v2_entry_partial_never_becomes_verified(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        for name in ('quality_issue', 'initial_coverage_done', 'entry_boundary_end_ms',
                     'coverage_status', 'coverage_pending', 'coverage_reason',
                     'coverage_through_ms', 'tracking_model_version'):
            o.pop(name, None)
        o.update(outcome_version=2, data_quality='entry_partial', metric_valid=False,
                 last_candle=BASE + STEP - 1, last_close=99)
        advance(o, [bar(1, low=84, close=85)], BASE + 2 * STEP)
        self.assertEqual(o['result'], 'TP3')
        self.assertFalse(o['metric_valid'])
        self.assertEqual(o['data_quality'], 'entry_partial')
        self.assertIsNone(o['net_r'])

    def test_untouched_v2_can_use_new_exact_boundary_evidence(self):
        o = new_outcome(row(offset=120_000, candle=BASE - 1))
        for name in ('quality_issue', 'initial_coverage_done', 'entry_boundary_end_ms',
                     'coverage_status', 'coverage_pending', 'coverage_reason',
                     'coverage_through_ms', 'tracking_model_version'):
            o.pop(name, None)
        o.update(outcome_version=2, data_quality='complete', metric_valid=True)
        packet = dict(start_ms=o['opened'], end_ms=BASE + STEP - 1,
                      asof_ms=BASE + STEP, complete=True, terminal_reason='short_page',
                      trades=[dict(a=1, T=o['opened'] + 1000, p='84')], page_count=1)
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.assertEqual(o['result'], 'TP3')
        self.assertTrue(o['metric_valid'])
        self.assertEqual(o['outcome_version'], 2)

    def test_closed_historical_evidence_is_unchanged(self):
        o = new_outcome(row())
        o.update(outcome_version=2, closed=BASE + STEP - 1, result='STOP',
                 data_quality='entry_partial', metric_valid=False)
        before = deepcopy(o)
        advance(o, [bar(0, low=84, close=85)], BASE + HOUR)
        self.assertEqual(o, before)


class AtomicStorageAndCohortTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.temp.name) / 'radar.sqlite'))
        self.store.init()

    def tearDown(self):
        self.temp.cleanup()

    def raw_outcome(self, o):
        """Representa filas heredadas que la política nueva ya no permitiría insertar."""
        fields = ','.join(OUTCOME_FIELDS) + ',payload'
        values = [o.get(field) for field in OUTCOME_FIELDS]
        with self.store.connect() as db:
            db.execute(f'INSERT INTO outcomes({fields}) VALUES({",".join("?" for _ in range(len(values) + 1))})',
                       (*values, json.dumps(o, allow_nan=False)))

    @staticmethod
    def closed(offset, duration, valid=True, result='EXPIRADA'):
        o = new_outcome(row(offset=offset))
        o.update(closed=o['opened'] + duration, result=result, metric_valid=valid,
                 data_quality='complete' if valid else 'gap', realized_r_tp1=.2 if valid else None,
                 mfe_r=.5, mae_r=.2, net_r=.2 if valid else None)
        return o

    def test_concurrent_open_only_one_but_history_keeps_every_signal(self):
        rows = [row(offset=i * STEP) for i in range(8)]
        self.assertEqual(len(self.store.save_signals(rows)), 8)
        barrier = threading.Barrier(8)

        def attempt(r):
            barrier.wait(timeout=10)
            return self.store.open_outcome(r)

        with ThreadPoolExecutor(max_workers=8) as executor:
            inserted = list(executor.map(attempt, rows))
        self.assertEqual(sum(inserted), 1)
        self.assertEqual(self.store.count_open(), 1)
        self.assertEqual(len(self.store.history()), 8)

    def test_new_signal_after_prior_close_can_open(self):
        self.assertTrue(self.store.open_outcome(row()))
        o = self.store.outcomes()[0]
        advance(o, [bar(0, low=84, close=85)], BASE + STEP)
        self.store.update_outcome(o)
        self.assertTrue(self.store.open_outcome(row(offset=STEP)))
        self.assertEqual(self.store.count_open(), 1)
        self.assertEqual(len(self.store.outcomes()), 2)

    def test_two_legacy_overlapping_results_leave_one_eligible(self):
        self.raw_outcome(self.closed(0, 10 * STEP))
        self.raw_outcome(self.closed(5 * STEP, 10 * STEP))
        result = self.store.stats()
        self.assertEqual(result['closed'], 2)
        self.assertEqual(result['metric_eligible'], 1)
        self.assertEqual(result['overlap_excluded'], 1)
        self.assertEqual(result['metric_excluded'], 1)
        self.assertEqual(result['excluded_quality'], {'overlap': 1})
        self.assertEqual(len(self.store.outcomes()), 2)

    def test_consecutive_nonoverlapping_results_both_eligible(self):
        self.raw_outcome(self.closed(0, STEP - 1))
        self.raw_outcome(self.closed(STEP, STEP - 1))
        result = self.store.stats()
        self.assertEqual(result['metric_eligible'], 2)
        self.assertEqual(result['overlap_excluded'], 0)

    def test_same_timestamp_as_prior_exit_counts_as_overlap(self):
        self.raw_outcome(self.closed(0, STEP))
        self.raw_outcome(self.closed(STEP, STEP))
        result = self.store.stats()
        self.assertEqual(result['metric_eligible'], 1)
        self.assertEqual(result['overlap_excluded'], 1)

    def test_first_invalid_entry_still_blocks_overlapping_sample(self):
        self.raw_outcome(self.closed(0, 10 * STEP, valid=False))
        self.raw_outcome(self.closed(5 * STEP, 10 * STEP))
        result = self.store.stats()
        self.assertEqual(result['metric_eligible'], 0)
        self.assertEqual(result['metric_excluded'], 2)
        self.assertEqual(result['overlap_excluded'], 1)
        self.assertEqual(result['excluded_quality'], {'gap': 1, 'overlap': 1})

    def test_excluded_overlap_does_not_extend_first_entry_occupancy(self):
        self.raw_outcome(self.closed(0, 10 * STEP))
        self.raw_outcome(self.closed(5 * STEP, 15 * STEP))
        self.raw_outcome(self.closed(15 * STEP, 10 * STEP))
        result = self.store.stats()
        self.assertEqual(result['metric_eligible'], 2)
        self.assertEqual(result['overlap_excluded'], 1)

    def test_legacy_open_entry_blocks_later_closed_sample(self):
        self.raw_outcome(new_outcome(row()))
        self.raw_outcome(self.closed(STEP, STEP))
        result = self.store.stats()
        self.assertEqual(result['open'], 1)
        self.assertEqual(result['closed'], 1)
        self.assertEqual(result['metric_eligible'], 0)
        self.assertEqual(result['overlap_excluded'], 1)

    def test_exact_boundary_proof_roundtrips_and_counts_as_eligible(self):
        self.store.open_outcome(row(offset=120_000, candle=BASE - 1))
        o = self.store.outcomes()[0]
        packet = coverage(o, (100, 94, 89, 84))
        advance(o, [], BASE + STEP, initial_coverage=packet)
        self.store.update_outcome(o)
        saved = self.store.outcomes()[0]
        self.assertEqual(saved['entry_coverage'], packet)
        self.assertEqual(saved['initial_coverage_evidence']['trade_count'], 4)
        self.assertEqual(self.store.stats()['metric_eligible'], 1)
        self.assertAlmostEqual(self.store.stats()['expectancy_r_tp1'], .972)


if __name__ == '__main__':
    unittest.main()
