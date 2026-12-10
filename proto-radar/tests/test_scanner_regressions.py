"""Regresiones de barridos parciales, selección y reutilización de datos."""
from __future__ import annotations

import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from protoradar.analysis import CONFIRMED
from protoradar.binance import RateLimited
from protoradar.config import Config
from protoradar.scanner import Scanner
from protoradar.storage import Store
from tests.scenarios import STEP, flat, klines


class StubClient:
    """REST en memoria: un símbolo puede activar una pausa y nunca se envía tráfico."""

    def __init__(self, symbols, now_ms, fail_symbol=None):
        self.symbols, self.timestamp = list(symbols), now_ms
        self.fail_symbol = fail_symbol
        self.pause_until = 0.0
        self.pause_reason = ''
        self.weight = 0
        self.calls = []

    def now_ms(self):
        return self.timestamp

    def snapshot(self):
        return dict(pause_until=self.pause_until, pause_reason=self.pause_reason,
                    used_weight_1m=self.weight)

    def get(self, path, expect=None, **params):
        self.calls.append((path, params))
        if self.pause_until > time.time():
            raise RateLimited(self.pause_reason)
        if path == '/fapi/v1/ticker/24hr':
            return [dict(symbol=s, priceChangePercent='35', quoteVolume='2000000',
                         closeTime=self.timestamp, lowPrice='1', highPrice='1.4')
                    for s in self.symbols]
        if path == '/fapi/v1/premiumIndex':
            return []
        if path == '/fapi/v1/klines':
            if params['symbol'] == self.fail_symbol:
                self.pause_until = time.time() + 120
                self.pause_reason = 'HTTP 429'
                raise RateLimited('HTTP 429')
            return klines(flat(), self.timestamp)
        if path == '/futures/data/openInterestHist':
            return [dict(sumOpenInterest='100', sumOpenInterestValue='1000'),
                    dict(sumOpenInterest='99', sumOpenInterestValue='990')]
        if path == '/futures/data/takerlongshortRatio':
            return [dict(buySellRatio='0.9')]
        if path == '/fapi/v1/ticker/bookTicker':
            return dict(bidPrice='1.1', askPrice='1.1001')
        if path == '/fapi/v2/ticker/price':
            self.timestamp += 2000
            return dict(price='1.1')
        raise AssertionError(f'Unexpected request {path}')


class ScannerRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = int(time.time() * 1000)
        self.store = Store(str(Path(self.tmp.name) / 'test.sqlite'))
        self.store.init()

    def tearDown(self):
        self.tmp.cleanup()

    def scanner(self, symbols, *, fail_symbol=None, **settings):
        cfg = Config(**settings)
        client = StubClient(symbols, self.now, fail_symbol)
        scanner = Scanner(cfg, client, self.store)
        scanner.symbols = {s: {} for s in symbols}
        scanner.symbols_at = time.time()
        return scanner

    def row(self, symbol, **changes):
        row = dict(symbol=symbol, candle=self.now - 1, observed=self.now, status=CONFIRMED,
                   score=90, live=1.0, stop=1.05, targets=[0.95, 0.90, 0.85],
                   net_rr=[0.9, 1.9, 2.9], cost_pct=0.14)
        row.update(changes)
        return row

    def test_mid_scan_pause_keeps_fifteen_signals_and_outcomes(self):
        symbols = [f'A{i:02d}USDT' for i in range(1, 26)]
        scanner = self.scanner(symbols, fail_symbol=symbols[15], hot_count=25, rotate_count=0)
        # Resultado de análisis conocido: este test aísla persistencia y parada del barrido.
        with patch.object(scanner, 'pick', return_value=symbols), \
                patch.object(scanner, 'analyze_symbol', side_effect=lambda s, *args: self.row(s)):
            rows = scanner.scan_once()
        self.assertEqual(len(rows), 15)
        self.assertEqual(len(self.store.history()), 15)
        self.assertEqual(len(self.store.outcomes(only_open=True)), 15)
        state = scanner.snapshot()
        self.assertEqual(state['status'], 'Parcial (pausa API)')
        self.assertEqual((state['selected'], state['attempted'], state['scanned']), (25, 16, 15))
        self.assertTrue(state['partial'])
        self.assertEqual(state['rows'], rows)
        requested = [q['symbol'] for path, q in scanner.client.calls if path == '/fapi/v1/klines']
        self.assertEqual(requested, symbols[:16])
        # Cero peticiones posteriores al 429, incluido el seguimiento.
        self.assertEqual(scanner.client.calls[-1][1]['symbol'], symbols[15])

    def test_cache_only_tracking_updates_cached_outcome_and_skips_missing(self):
        scanner = self.scanner(['CACHEDUSDT'])
        for symbol in ('CACHEDUSDT', 'MISSINGUSDT'):
            self.store.open_outcome(self.row(symbol))
        visited = []

        def advance_cached(outcome, candles, now_ms, hours):
            visited.append(outcome['symbol'])
            outcome.update(last_candle=now_ms + 1, closed=now_ms + 1, result='STOP')
            return outcome

        with patch('protoradar.scanner.advance', side_effect=advance_cached):
            scanner.track({'CACHEDUSDT': []}, self.now, allow_fetch=False)
        self.assertEqual(visited, ['CACHEDUSDT'])
        self.assertEqual(scanner.client.calls, [])
        outcomes = {o['symbol']: o for o in self.store.outcomes()}
        self.assertEqual(outcomes['CACHEDUSDT']['result'], 'STOP')
        self.assertIsNone(outcomes['MISSINGUSDT']['closed'])

    def test_tracking_pause_still_visits_cache_without_more_requests(self):
        scanner = self.scanner(['FIRSTUSDT'], fail_symbol='FIRSTUSDT')
        self.store.open_outcome(self.row('FIRSTUSDT'))
        self.store.open_outcome(self.row('CACHEDUSDT', observed=self.now + 1))
        self.store.open_outcome(self.row('LASTUSDT', observed=self.now + 2))
        visited = []
        with patch('protoradar.scanner.advance', side_effect=lambda o, *_: visited.append(o['symbol'])):
            scanner.track({'CACHEDUSDT': []}, self.now)
        self.assertEqual(visited, ['CACHEDUSDT'])
        self.assertEqual(len(scanner.client.calls), 1)
        self.assertEqual(scanner.client.calls[0][1]['symbol'], 'FIRSTUSDT')

    def test_tracking_download_reused_for_multiple_outcomes(self):
        scanner = self.scanner(['SAMEUSDT'])
        self.store.open_outcome(self.row('SAMEUSDT'))
        self.store.open_outcome(self.row('SAMEUSDT', candle=self.now - STEP))
        with patch('protoradar.scanner.advance') as advance_mock:
            scanner.track({}, self.now)
        self.assertEqual(advance_mock.call_count, 2)
        self.assertEqual(len(scanner.client.calls), 1)

    def test_total_open_count_is_not_truncated_at_five_hundred(self):
        scanner = self.scanner([], track_max=0)
        for i in range(501):
            self.store.open_outcome(self.row(f'S{i:03d}USDT', observed=self.now + i))
        count = scanner.track({}, self.now, allow_fetch=False)
        self.assertEqual(count, 501)
        self.assertEqual(self.store.count_open(), 501)
        self.assertEqual(scanner.client.calls, [])

    def test_fetch_budget_rotates_past_deferred_rows(self):
        names = [f'S{i:02d}USDT' for i in range(7)]
        scanner = self.scanner(names, track_max=2)
        for i, symbol in enumerate(names):
            self.store.open_outcome(self.row(symbol, observed=self.now + i))
        with patch('protoradar.scanner.advance'):
            for _ in range(4):
                before = len(scanner.client.calls)
                scanner.track({}, self.now)
                self.assertLessEqual(len(scanner.client.calls) - before, 2)
        requested = [q['symbol'] for path, q in scanner.client.calls if path == '/fapi/v1/klines']
        self.assertEqual(requested[:7], names)

    def test_cached_later_rows_do_not_skip_deferred_fetches(self):
        names = [f'S{i:02d}USDT' for i in range(6)]
        scanner = self.scanner(names, track_max=1)
        for i, symbol in enumerate(names):
            self.store.open_outcome(self.row(symbol, observed=self.now + i))
        with patch('protoradar.scanner.advance'):
            for _ in range(3):
                scanner.track({names[3]: [], names[4]: [], names[5]: []}, self.now)
        requested = [q['symbol'] for path, q in scanner.client.calls if path == '/fapi/v1/klines']
        self.assertEqual(requested, names[:3])

    def test_expired_without_cache_closes_unverified_without_network(self):
        scanner = self.scanner(['EXPIREDUSDT'], track_hours=1)
        row = self.row('EXPIREDUSDT', observed=self.now - 3_600_001, candle=self.now - 3_600_002)
        self.store.open_outcome(row)
        count = scanner.track({}, self.now, allow_fetch=False)
        self.assertEqual(count, 0)
        outcome = self.store.outcomes()[0]
        self.assertEqual(outcome['result'], 'DATOS_INCOMPLETOS')
        self.assertFalse(outcome['metric_valid'])
        self.assertIsNone(outcome['realized_r_tp1'])
        self.assertEqual(scanner.client.calls, [])

    def test_cursor_visits_expired_records_after_first_page_during_pause(self):
        scanner = self.scanner([], track_hours=1)
        for i in range(501):
            self.store.open_outcome(self.row(f'OLD{i:03d}USDT', observed=self.now - 3_600_001 + i - 501,
                                            candle=self.now - 3_600_002 + i - 501))
        self.assertEqual(scanner.track({}, self.now, allow_fetch=False), 1)
        self.assertEqual(scanner.track({}, self.now, allow_fetch=False), 0)
        self.assertEqual(scanner.client.calls, [])

    def test_legacy_without_cache_closes_explicitly_unverified(self):
        scanner = self.scanner(['LEGACYUSDT'])
        with self.store.connect() as db:
            db.execute('INSERT INTO outcomes(symbol,candle,entry,stop,risk,opened,last_candle,score) '
                       'VALUES(?,?,?,?,?,?,?,?)', ('LEGACYUSDT', self.now - 1, 1, 1.05, .05,
                                                 self.now, self.now - 1, 80))
        self.assertEqual(scanner.track({}, self.now, allow_fetch=False), 0)
        outcome = self.store.outcomes()[0]
        self.assertEqual(outcome['result'], 'LEGACY_NO_VERIFICABLE')
        self.assertFalse(outcome['metric_valid'])
        self.assertEqual(scanner.client.calls, [])

    def test_partial_signal_alert_is_explicitly_qualified(self):
        scanner = self.scanner(['FIRSTUSDT', 'SECONDUSDT'], fail_symbol='SECONDUSDT',
                               hot_count=2, rotate_count=0)
        sent = []
        class DummyTelegram:
            def send(self, message):
                sent.append(message)
        scanner.telegram = DummyTelegram()
        with patch.object(scanner, 'pick', return_value=['FIRSTUSDT', 'SECONDUSDT']), \
                patch.object(scanner, 'analyze_symbol', side_effect=lambda symbol, *args: self.row(symbol)), \
                patch('protoradar.scanner.signal_message', return_value='partial observation') as message:
            scanner.scan_once()
        self.assertEqual(message.call_count, 1)
        self.assertFalse(message.call_args.kwargs['scan_complete'])
        self.assertEqual(sent, ['partial observation'])

    def test_hot_selection_includes_large_range_with_flat_day(self):
        scanner = self.scanner([], hot_count=2, rotate_count=0)
        tickers = {
            'LEADERUSDT': dict(priceChangePercent=60, quoteVolume=2_000_000, lowPrice=1, highPrice=1.1),
            'SECONDUSDT': dict(priceChangePercent=50, quoteVolume=2_000_000, lowPrice=1, highPrice=1.1),
            'BOUNCEUSDT': dict(priceChangePercent=0.3, quoteVolume=2_000_000, lowPrice=1, highPrice=1.5),
        }
        chosen = scanner.pick(tickers, self.now)
        self.assertEqual(chosen, ['LEADERUSDT', 'BOUNCEUSDT'])

    def test_rotation_covers_rest_without_duplicates(self):
        scanner = self.scanner([], hot_count=2, rotate_count=2)
        tickers = {f'S{i:02d}USDT': dict(priceChangePercent=20 - i, quoteVolume=2_000_000,
                                       lowPrice=1, highPrice=1 + i / 10) for i in range(9)}
        visited = set()
        for _ in range(4):
            chosen = scanner.pick(tickers, self.now)
            self.assertEqual(len(chosen), len(set(chosen)))
            self.assertLessEqual(len(chosen), 4)
            visited.update(chosen)
        self.assertEqual(visited, set(tickers))

    def test_rotation_cursor_survives_changing_hot_rankings(self):
        scanner = self.scanner([], hot_count=2, rotate_count=1)
        names = [f'S{i:02d}USDT' for i in range(10)]
        visited = set()
        for cycle in range(10):
            tickers = {s: dict(priceChangePercent=50 if i == cycle else 0,
                               quoteVolume=2_000_000, lowPrice=1,
                               highPrice=2 if i == (cycle + 1) % 10 else 1.01)
                       for i, s in enumerate(names)}
            chosen = scanner.pick(tickers, self.now)
            self.assertEqual(len(chosen), len(set(chosen)))
            visited.update(chosen)
        self.assertEqual(visited, set(names))

    def test_pick_rejects_stale_future_and_nonfinite_tickers(self):
        scanner = self.scanner([], hot_count=2, rotate_count=2)
        base = dict(priceChangePercent=20, quoteVolume=2_000_000, closeTime=self.now)
        tickers = {
            'VALIDUSDT': base,
            'STALEUSDT': dict(base, closeTime=self.now - 600_001),
            'FUTUREUSDT': dict(base, closeTime=self.now + 60_001),
            'NANUSDT': dict(base, priceChangePercent='nan'),
            'INFUSDT': dict(base, quoteVolume='inf'),
        }
        self.assertEqual(scanner.pick(tickers, self.now), ['VALIDUSDT'])

    def test_prefilter_avoids_microstructure_requests_and_full_analysis(self):
        scanner = self.scanner(['FLATUSDT'])
        with patch('protoradar.scanner.analyze') as full_analysis:
            row = scanner.analyze_symbol('FLATUSDT', klines(flat(), self.now),
                                         dict(priceChangePercent=0, lastPrice=1), {}, 0, self.now)
        self.assertIsNone(row)
        self.assertEqual(scanner.client.calls, [])
        full_analysis.assert_not_called()

    def test_observation_is_fresh_but_open_snapshot_candle_stays_excluded(self):
        scanner = self.scanner(['PUMPUSDT'])
        candles = klines(flat(), self.now)
        opened = copy.deepcopy(candles[-1])
        opened[0], opened[6] = self.now, self.now + 1000
        candles.append(opened)
        with patch('protoradar.scanner.has_pump', return_value=True), \
                patch('protoradar.scanner.analyze', side_effect=lambda *a, **kw: dict(observed=kw['now_ms'])) as full:
            row = scanner.analyze_symbol('PUMPUSDT', candles, dict(priceChangePercent=35), {}, 0, self.now)
        self.assertEqual(row['observed'], self.now + 2000)
        self.assertEqual(row['candle_data_asof'], self.now)
        self.assertEqual(len(full.call_args.args[1]), 150)
        self.assertEqual(full.call_count, 1)

    def test_run_does_not_erase_previous_rows_when_pause_already_active(self):
        scanner = self.scanner(['OLDUSDT'])
        old = [self.row('OLDUSDT')]
        scanner._publish(rows=old, updated=time.time() - 20)
        scanner.client.pause_until = time.time() + 120
        scanner.client.pause_reason = 'HTTP 429'

        class Once:
            stopped = False
            def is_set(self):
                return self.stopped
            def wait(self, delay):
                self.stopped = True

        scanner.run(Once())
        state = scanner.snapshot()
        self.assertEqual(state['rows'], old)
        self.assertEqual(state['status'], 'API en pausa')
        self.assertTrue(state['partial'])
        self.assertEqual(state['scanned'], 0)


if __name__ == '__main__':
    unittest.main()
