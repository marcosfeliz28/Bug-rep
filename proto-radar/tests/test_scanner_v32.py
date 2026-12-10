"""Reproducciones de cobertura en vivo, vencimiento y aislamiento de símbolos v3.2.

El proveedor de estas pruebas vive solo en memoria: no envía mensajes ni tráfico.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from protoradar.analysis import CONFIRMED
from protoradar.binance import ApiError, RateLimited
from protoradar.config import Config, ConfigError
from protoradar.scanner import Scanner
from protoradar.storage import Store
from protoradar.tracker import advance


STEP = 300_000
BASE = 1_800_000_000_000  # instante sintético sobre la cuadrícula exacta 5m


def bars(start, count, price=100.0):
    return [[start + i * STEP, str(price), str(price + .2), str(price - .2),
             str(price), '1000', start + (i + 1) * STEP - 1, '100000', 100, '0', '0', '0']
            for i in range(count)]


class MemoryClient:
    def __init__(self, now_ms, candles=None, trades=None):
        self.timestamp = now_ms
        self.candles = candles or {}
        self.trades = trades or {}
        self.tickers = []
        self.calls = []
        self.pause_until = 0
        self.fail_symbol = None
        self.fail_type = ApiError
        self.pause_on_call = None
        self.advance_per_request_ms = 0

    def clock(self):
        return self.timestamp / 1000

    def now_ms(self):
        return self.timestamp

    def snapshot(self):
        return dict(pause_until=self.pause_until, pause_reason='HTTP 429' if self.pause_until else '',
                    used_weight_1m=0)

    def get(self, path, expect=None, **params):
        self.calls.append((path, dict(params)))
        self.timestamp += self.advance_per_request_ms
        if self.pause_on_call == len(self.calls):
            self.pause_until = self.clock() + 120
            raise RateLimited('HTTP 429')
        if self.pause_until > self.clock():
            raise RateLimited('HTTP 429')
        symbol = params.get('symbol')
        if path == '/fapi/v1/ticker/24hr':
            return self.tickers
        if path == '/fapi/v1/premiumIndex':
            return []
        if symbol == self.fail_symbol:
            if self.fail_type is RateLimited:
                self.pause_until = self.clock() + 120
            raise self.fail_type('Fallo sintético')
        if path == '/fapi/v1/klines':
            values = self.candles.get(symbol, [])
            if 'startTime' in params:
                values = [k for k in values if params['startTime'] <= k[0] <= params['endTime']]
                return values[:params['limit']]
            return values[-params.get('limit', 150):]
        if path == '/fapi/v1/aggTrades':
            values = self.trades.get(symbol, [])
            if 'fromId' in params:
                if 'startTime' in params or 'endTime' in params:
                    raise AssertionError('No mezclar fromId con límites temporales')
                values = [t for t in values if t['a'] >= params['fromId']]
            else:
                values = [t for t in values if params['startTime'] <= t['T'] <= params['endTime']]
            return values[:params['limit']]
        raise AssertionError(f'Consulta no prevista: {path}')


class ScannerV32Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.temp.name) / 'radar.sqlite'))
        self.store.init()

    def tearDown(self):
        self.temp.cleanup()

    def scanner(self, now=BASE, *, candles=None, trades=None, **cfg):
        client = MemoryClient(now, candles, trades)
        radar = Scanner(Config(**cfg), client, self.store)
        radar.symbols = {'TESTUSDT': {}}
        radar.symbols_at = client.clock()
        return radar

    @staticmethod
    def row(symbol='TESTUSDT', opened=BASE, **changes):
        row = dict(symbol=symbol, candle=(opened // STEP) * STEP - 1,
                   observed=opened, status=CONFIRMED, score=90, live=100.0,
                   stop=105.0, targets=[95.0, 90.0, 85.0], net_rr=[.95, 1.9, 2.9],
                   cost_pct=.14, rr_target=2)
        row.update(changes)
        return row

    def outcome(self):
        return self.store.outcomes()[0]

    def test_expired_hour_fetches_last_ten_minutes_before_closing(self):
        candles = bars(BASE, 12)
        radar = self.scanner(BASE + 61 * 60_000, candles={'TESTUSDT': candles}, track_hours=1)
        self.store.open_outcome(self.row())
        outcome = self.outcome()
        advance(outcome, candles[:10], BASE + 50 * 60_000, 1)
        self.store.update_outcome(outcome)
        self.assertEqual(radar.track({}, radar.client.now_ms()), 0)
        outcome = self.outcome()
        self.assertEqual(outcome['result'], 'EXPIRADA')
        self.assertTrue(outcome['metric_valid'])
        self.assertEqual(outcome['last_candle'], BASE + 3_600_000 - 1)
        self.assertIsNotNone(outcome['realized_r_tp1'])
        self.assertEqual(len(radar.client.calls), 1)
        params = radar.client.calls[0][1]
        self.assertEqual((params['startTime'], params['limit']), (BASE + 50 * 60_000, 2))

    def test_expired_partial_cache_is_hydrated_before_finalization(self):
        candles = bars(BASE, 12)
        radar = self.scanner(BASE + 3_660_000, candles={'TESTUSDT': candles}, track_hours=1)
        self.store.open_outcome(self.row())
        radar.track({'TESTUSDT': candles[:10]}, radar.client.now_ms())
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(self.outcome()['result'], 'EXPIRADA')
        self.assertEqual(radar.client.calls[0][1]['startTime'], BASE + 10 * STEP)

    def test_expiry_during_pause_defers_instead_of_inventing_incomplete_result(self):
        radar = self.scanner(BASE + 3_660_000, track_hours=1)
        self.store.open_outcome(self.row())
        self.assertEqual(radar.track({}, radar.client.now_ms(), allow_fetch=False), 1)
        outcome = self.outcome()
        self.assertIsNone(outcome['closed'])
        self.assertIsNone(outcome['result'])
        self.assertFalse(outcome['metric_valid'])
        self.assertIsNone(outcome['realized_r_tp1'])
        self.assertEqual(radar.client.calls, [])

    def test_day_horizon_fetches_288_needed_bars_not_latest_150(self):
        candles = bars(BASE, 288)
        radar = self.scanner(BASE + 86_400_001, candles={'TESTUSDT': candles})
        self.store.open_outcome(self.row())
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['result'], 'EXPIRADA')
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(radar.client.calls[0][1]['limit'], 288)
        self.assertEqual(radar.client.calls[0][1]['startTime'], BASE)

    def test_week_horizon_paginates_with_one_request_budget_and_persists_progress(self):
        candles = bars(BASE, 2016)
        radar = self.scanner(BASE + 7 * 86_400_000 + 1, candles={'TESTUSDT': candles},
                             track_hours=168, track_max=1)
        self.store.open_outcome(self.row())
        for expected_requests in (1, 2, 3):
            radar.track({}, radar.client.now_ms())
            self.assertEqual(len(radar.client.calls), expected_requests)
            self.assertEqual(radar.tracking_metrics['tracking_requests'], 1)
            if expected_requests < 3:
                self.assertIsNone(self.outcome()['closed'])
                self.assertFalse(self.outcome()['metric_valid'])
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(self.outcome()['result'], 'EXPIRADA')
        starts = [params['startTime'] for _, params in radar.client.calls]
        self.assertEqual(starts, [BASE, BASE + 1000 * STEP, BASE + 2000 * STEP])

    def test_fetch_crossing_hour_does_not_expire_using_later_clock(self):
        candles = bars(BASE, 12)
        cutoff = BASE + 59 * 60_000 + 50_000
        radar = self.scanner(cutoff, candles={'TESTUSDT': candles}, track_hours=1)
        radar.client.advance_per_request_ms = 60_000
        self.store.open_outcome(self.row())
        radar.track({}, cutoff)
        self.assertIsNone(self.outcome()['closed'])
        self.assertEqual(self.outcome()['last_candle'], BASE + 11 * STEP - 1)
        self.assertEqual(radar.client.calls[0][1]['endTime'], BASE + 11 * STEP - 1)
        radar.client.advance_per_request_ms = 0
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['result'], 'EXPIRADA')
        self.assertTrue(self.outcome()['metric_valid'])

    def test_initial_exact_trades_create_eligible_positive_live_outcome(self):
        entered = BASE + 123_456
        trades = [dict(a=1, T=entered - 1, p='110'),
                  dict(a=2, T=entered + 10, p='99'),
                  dict(a=3, T=entered + 200, p='84')]
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades})
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        outcome = self.outcome()
        self.assertEqual(outcome['result'], 'TP3')
        self.assertTrue(outcome['metric_valid'])
        self.assertGreater(outcome['net_r'], 0)
        self.assertEqual(self.store.stats()['metric_eligible'], 1)
        self.assertEqual(outcome['entry_coverage']['terminal_reason'], 'short_page')
        self.assertEqual(outcome['entry_coverage']['trades'][0]['a'], 2)

    def test_initial_whole_bar_extremes_before_entry_never_invent_stop(self):
        entered = BASE + 120_000
        whole_bar = bars(BASE, 1)[0]
        whole_bar[2], whole_bar[3] = '110', '80'
        trades = [dict(a=1, T=entered + 1, p='99'), dict(a=2, T=entered + 2, p='98')]
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades})
        self.store.open_outcome(self.row(opened=entered))
        radar.track({'TESTUSDT': [whole_bar]}, radar.client.now_ms())
        outcome = self.outcome()
        self.assertIsNone(outcome['closed'])
        self.assertTrue(outcome['metric_valid'])
        self.assertAlmostEqual(outcome['mfe_r'], .4)
        self.assertEqual(outcome['mae_r'], 0)

    def test_initial_trade_pagination_resumes_from_id_after_budget(self):
        entered = BASE + 120_000
        trades = [dict(a=i + 1, T=entered + i, p='100') for i in range(1000)]
        trades.append(dict(a=1001, T=entered + 1500, p='84'))
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades}, track_max=1)
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        first = self.outcome()
        self.assertIsNone(first['closed'])
        self.assertFalse(first['metric_valid'])
        self.assertEqual(first['entry_coverage']['next_id'], 1001)
        self.assertEqual(len(first['entry_coverage']['trades']), 1000)
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['result'], 'TP3')
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(radar.client.calls[1][1], dict(symbol='TESTUSDT', limit=1000, fromId=1001))

    def test_exact_full_page_requires_terminal_empty_page(self):
        entered = BASE + 120_000
        trades = [dict(a=i + 1, T=entered + i, p='100') for i in range(1000)]
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades}, track_max=1)
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        self.assertFalse(self.outcome()['entry_coverage']['complete'])
        radar.track({}, radar.client.now_ms())
        self.assertTrue(self.outcome()['entry_coverage']['complete'])
        self.assertEqual(self.outcome()['entry_coverage']['terminal_reason'], 'empty_page')
        self.assertTrue(self.outcome()['metric_valid'])

    def test_total_trade_page_cap_keeps_unknown_until_config_is_increased(self):
        entered = BASE + 120_000
        trades = [dict(a=i + 1, T=entered + i, p='100') for i in range(1000)]
        trades.append(dict(a=1001, T=entered + 1500, p='84'))
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades}, track_trade_pages=1)
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        radar.track({}, radar.client.now_ms())
        self.assertEqual(len(radar.client.calls), 1)
        self.assertIsNone(self.outcome()['closed'])
        self.assertFalse(self.outcome()['metric_valid'])
        self.assertEqual(self.outcome()['entry_coverage']['reason'], 'trade_page_limit')
        radar.cfg = radar.cfg.with_overrides(track_trade_pages=2)
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['result'], 'TP3')
        self.assertTrue(self.outcome()['metric_valid'])

    def test_trade_pause_preserves_prefix_and_uses_same_cursor_after_resume(self):
        entered = BASE + 120_000
        trades = [dict(a=i + 1, T=entered + i, p='100') for i in range(1000)]
        trades.append(dict(a=1001, T=entered + 1500, p='84'))
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades})
        radar.client.pause_on_call = 2
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['entry_coverage']['next_id'], 1001)
        self.assertFalse(self.outcome()['metric_valid'])
        radar.track({}, radar.client.now_ms(), allow_fetch=False)
        self.assertEqual(len(radar.client.calls), 2)
        radar.client.pause_until = 0
        radar.track({}, radar.client.now_ms())
        self.assertEqual(radar.client.calls[-1][1]['fromId'], 1001)
        self.assertEqual(self.outcome()['result'], 'TP3')

    def test_trade_id_gap_is_not_accepted_as_complete_evidence(self):
        entered = BASE + 120_000
        trades = [dict(a=1, T=entered + 1, p='99'), dict(a=3, T=entered + 2, p='84')]
        radar = self.scanner(BASE + STEP + 1, trades={'TESTUSDT': trades})
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        self.assertFalse(self.outcome()['metric_valid'])
        self.assertIsNone(self.outcome()['closed'])
        self.assertFalse(self.outcome()['entry_coverage']['complete'])

    def test_old_initial_window_becomes_explicitly_unverifiable_without_fake_data(self):
        entered = BASE + 120_000
        radar = self.scanner(entered + 49 * 3_600_000)
        self.store.open_outcome(self.row(opened=entered))
        radar.track({}, radar.client.now_ms())
        outcome = self.outcome()
        self.assertFalse(outcome['metric_valid'])
        self.assertIsNotNone(outcome['closed'])
        self.assertIsNone(outcome['net_r'])
        self.assertEqual(radar.client.calls, [])

    def test_one_bad_symbol_does_not_suppress_healthy_row_or_alert(self):
        radar = self.scanner(candles={'GOODUSDT': bars(BASE - STEP, 1)})
        radar.symbols = {'GOODUSDT': {}, 'BADUSDT': {}}
        radar.client.tickers = [dict(symbol=s) for s in radar.symbols]
        radar.client.fail_symbol = 'BADUSDT'
        sent = []
        radar.telegram = type('Capture', (), {'send': lambda _, message: sent.append(message)})()
        with patch.object(radar, 'pick', return_value=list(radar.symbols)), \
                patch.object(radar, 'analyze_symbol', side_effect=lambda s, *_: self.row(s)), \
                patch('protoradar.scanner.signal_message', return_value='healthy') as formatter:
            radar.scan_once()
        state = radar.snapshot()
        self.assertEqual(state['errors'], 1)
        self.assertTrue(state['partial'])
        self.assertFalse(state['api_paused'])
        self.assertTrue(state['rows'][0]['data_complete'])
        self.assertTrue(state['rows'][0]['actionable'])
        self.assertTrue(formatter.call_args.kwargs['scan_complete'])
        self.assertEqual(sent, ['healthy'])

    def test_api_pause_still_freezes_all_actions_and_preserves_healthy_rows(self):
        radar = self.scanner(candles={'GOODUSDT': bars(BASE - STEP, 1)})
        radar.symbols = {'GOODUSDT': {}, 'BADUSDT': {}}
        radar.client.tickers = [dict(symbol=s) for s in radar.symbols]
        radar.client.fail_symbol = 'BADUSDT'
        radar.client.fail_type = RateLimited
        with patch.object(radar, 'pick', return_value=list(radar.symbols)), \
                patch.object(radar, 'analyze_symbol', side_effect=lambda s, *_: self.row(s)):
            radar.scan_once()
        self.assertTrue(radar.snapshot()['api_paused'])
        self.assertEqual(len(radar.snapshot()['rows']), 1)
        self.assertFalse(radar.snapshot()['rows'][0]['actionable'])
        self.assertEqual(len(self.store.history()), 1)
        self.assertEqual(radar.client.calls[-1][1]['symbol'], 'BADUSDT')

    def test_same_symbol_reconfirmations_open_only_one_outcome_and_one_alert(self):
        radar = self.scanner(candles={'TESTUSDT': bars(BASE - STEP, 4)})
        radar.client.tickers = [dict(symbol='TESTUSDT')]
        sent = []
        radar.telegram = type('Capture', (), {'send': lambda _, message: sent.append(message)})()
        with patch.object(radar, 'pick', return_value=['TESTUSDT']), \
                patch.object(radar, 'analyze_symbol', side_effect=lambda s, *_:
                             self.row(s, opened=radar.client.now_ms())), \
                patch('protoradar.scanner.signal_message', return_value='one episode'):
            radar.scan_once()
            radar.client.timestamp += STEP
            radar.scan_once()
        self.assertEqual(self.store.count_open(), 1)
        self.assertEqual(len(self.store.history()), 2)
        self.assertEqual(sent, ['one episode'])

    def test_ranking_preserves_daily_slots_and_prefers_rebound_over_crash(self):
        radar = self.scanner(hot_count=2, rebound_count=1, rotate_count=0)
        tickers = {
            'UP1': dict(priceChangePercent=12, lastPrice=112, lowPrice=100, highPrice=113, quoteVolume=2e6),
            'UP2': dict(priceChangePercent=10, lastPrice=110, lowPrice=100, highPrice=112, quoteVolume=2e6),
            'CRASH': dict(priceChangePercent=-45, lastPrice=55, lowPrice=54, highPrice=110, quoteVolume=2e6),
            'BOUNCE': dict(priceChangePercent=1, lastPrice=98, lowPrice=60, highPrice=100, quoteVolume=2e6),
        }
        self.assertEqual(radar.pick(tickers, BASE), ['UP1', 'UP2', 'BOUNCE'])

    def test_default_budget_keeps_fifteen_daily_leaders_and_thirty_maximum(self):
        radar = self.scanner()
        tickers = {f'S{i:02d}': dict(priceChangePercent=40 - i, lastPrice=100,
                                   lowPrice=100 - i, highPrice=120, quoteVolume=2e6)
                   for i in range(40)}
        chosen = radar.pick(tickers, BASE)
        self.assertEqual(chosen[:15], [f'S{i:02d}' for i in range(15)])
        self.assertEqual(len(chosen), 30)
        self.assertEqual(len(set(chosen)), 30)

    def test_rotation_remains_fair_when_daily_and_rebound_leaders_change(self):
        radar = self.scanner(hot_count=1, rebound_count=1, rotate_count=1)
        names = [f'S{i:02d}' for i in range(12)]
        visited = set()
        for cycle in range(12):
            tickers = {s: dict(priceChangePercent=50 if i == cycle else 0,
                               lowPrice=50 if i == (cycle + 1) % 12 else 99,
                               lastPrice=100, highPrice=101, quoteVolume=2e6)
                       for i, s in enumerate(names)}
            chosen = radar.pick(tickers, BASE)
            self.assertEqual(len(chosen), len(set(chosen)))
            self.assertLessEqual(len(chosen), 3)
            visited.update(chosen)
        self.assertEqual(visited, set(names))

    def test_pause_uses_injected_client_clock_and_snapshot_exposes_market_clock(self):
        radar = self.scanner(now=1_000_000)
        radar.client.pause_until = 1100
        self.assertTrue(radar._api_paused())
        self.assertEqual(radar.snapshot()['server_now_ms'], 1_000_000)
        radar.client.timestamp = 1_101_000
        self.assertFalse(radar._api_paused())

    def test_new_config_budgets_validate_and_tp1_cost_warning_is_explicit(self):
        cfg = Config.from_env(dict(REBOUND_COUNT='3', DATA_LIMIT_5M='650', TRACK_TRADE_PAGES='25'))
        self.assertEqual((cfg.rebound_count, cfg.data_limit_5m, cfg.track_trade_pages), (3, 650, 25))
        for settings in ({'DATA_LIMIT_5M': '1001'}, {'REBOUND_COUNT': '-1'}, {'TRACK_TRADE_PAGES': '0'}):
            with self.assertRaises(ConfigError):
                Config.from_env(settings)
        self.assertTrue(Config(rr_target=1).warnings)
        self.assertFalse(Config(rr_target=1, fee_pct=0, slippage_pct=0).warnings)

    def test_conflicting_duplicate_candles_never_become_eligible_via_cache(self):
        first = bars(BASE, 1)[0]
        conflicting = list(first)
        conflicting[3] = '84'  # segunda versión produciría TP3 si reemplazara la primera
        radar = self.scanner(BASE + STEP)
        self.store.open_outcome(self.row())
        radar.track({'TESTUSDT': [first, conflicting]}, radar.client.now_ms())
        outcome = self.outcome()
        self.assertIsNone(outcome['closed'])
        self.assertFalse(outcome['metric_valid'])
        self.assertTrue(outcome['coverage_pending'])
        self.assertEqual(outcome['coverage_reason'], 'provider_data_error')
        self.assertEqual(self.store.stats()['metric_eligible'], 0)
        radar.track({'TESTUSDT': [first]}, radar.client.now_ms())
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertIsNone(self.outcome()['closed'])

    def test_aggregate_trade_fractional_ids_and_times_are_not_truncated(self):
        entered = BASE + 123_456
        malformed = [dict(a=1.5, T=entered, p='84'),
                     dict(a=1, T=entered + .5, p='84'),
                     dict(a=True, T=entered, p='84')]
        for i, trade in enumerate(malformed):
            with self.subTest(trade=trade):
                symbol = f'MALFORMED{i}USDT'
                radar = self.scanner(BASE + STEP + 1, trades={symbol: [trade]})
                self.store.open_outcome(self.row(symbol, opened=entered))
                radar.track({}, radar.client.now_ms())
                outcome = next(o for o in self.store.outcomes() if o['symbol'] == symbol)
                self.assertIsNone(outcome['closed'])
                self.assertFalse(outcome['metric_valid'])
                self.assertFalse(outcome['entry_coverage']['complete'])
                self.assertEqual(outcome['entry_coverage']['trades'], [])

    def test_new_signal_freezes_horizon_despite_later_configuration_shortening(self):
        radar = self.scanner(candles={'TESTUSDT': bars(BASE - STEP, 289)}, track_hours=24)
        radar.client.tickers = [dict(symbol='TESTUSDT')]
        with patch.object(radar, 'pick', return_value=['TESTUSDT']), \
                patch.object(radar, 'analyze_symbol', return_value=self.row()):
            radar.scan_once()
        self.assertEqual(radar.snapshot()['rows'][0]['track_hours'], 24)
        self.assertEqual(self.outcome()['track_hours'], 24)
        radar.client.timestamp = BASE + 2 * 3_600_000
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['last_candle'], BASE + 2 * 3_600_000 - 1)
        radar.cfg = radar.cfg.with_overrides(track_hours=1)
        radar.client.timestamp = BASE + 3 * 3_600_000
        radar.track({}, radar.client.now_ms())
        self.assertIsNone(self.outcome()['closed'])
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(self.outcome()['last_candle'], BASE + 3 * 3_600_000 - 1)
        radar.client.timestamp = BASE + 24 * 3_600_000
        radar.track({}, radar.client.now_ms())
        self.assertEqual(self.outcome()['result'], 'EXPIRADA')
        self.assertTrue(self.outcome()['metric_valid'])
        self.assertEqual(self.outcome()['closed'], BASE + 24 * 3_600_000 - 1)


if __name__ == '__main__':
    unittest.main()
