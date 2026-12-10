import gzip
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from protoradar.analysis import BLOCKED, CONFIRMED, WATCH, analyze
from protoradar.backtest import run_backtest
from protoradar.binance import ApiError, BinanceClient, RateLimited
from protoradar.config import Config, ConfigError, load_env_file
from protoradar.indicators import atr_wilder, ema, round_tick, rsi, rsi_series, vwap
from protoradar.notify import Telegram, signal_message
from protoradar.scanner import Scanner
from protoradar.server import csv_cell, make_server
from protoradar.storage import SCHEMA_VERSION, Store
from protoradar.tracker import advance, new_outcome

from tests import fake_binance
from tests.scenarios import STEP, flat, klines, pump_breakdown, pump_watch

NOW = 1_800_000_000_000
TICKER = {'priceChangePercent': '30', 'quoteVolume': '50000000'}
MICRO = dict(funding=0.01, oi=-1.0, spread=0.02, taker=0.9)
CFG = Config(request_gap_ms=0, retries=1)
logging.getLogger('radar.api').setLevel(logging.ERROR)


def scenario(builder=pump_breakdown, **extra):
    closes, volumes = builder()
    k = klines(closes, NOW - 1000, volumes)
    return analyze('TEST', k, dict(TICKER, lastPrice=closes[-1] * 0.999), now_ms=NOW, **{**MICRO, **extra})


class Response:
    def __init__(self, data, headers=None, raw=None):
        self._raw = raw if raw is not None else json.dumps(data).encode()
        self.headers = headers or {}

    def read(self, n=-1):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError('https://example.invalid', code, 'x', headers or {}, None)


class Opener:
    """Sustituto de urlopen: devuelve o lanza, en orden, los elementos de `script`."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def __call__(self, request, timeout=None):
        self.calls.append(request.full_url)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


class TempStore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, 't.sqlite'))
        self.store.init()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class IndicatorTests(unittest.TestCase):
    def test_rsi_and_ema(self):
        self.assertEqual(rsi([1] * 30), 50)
        self.assertEqual(rsi(list(range(30))), 100)
        self.assertEqual(rsi([1, 2]), 50)  # datos insuficientes: neutral en vez de excepción
        self.assertEqual(len(rsi_series(list(range(30)))), 16)
        self.assertEqual(ema([5] * 30, 12)[-1], 5)
        self.assertEqual(ema([], 12), [])

    def test_atr_vwap_tick(self):
        self.assertAlmostEqual(atr_wilder([2] * 20, [1] * 20, [1.5] * 20), 1)
        self.assertIsNone(atr_wilder([1], [1], [1]))
        self.assertEqual(vwap([10, 20], [1, 1]), 15)
        self.assertIsNone(vwap([1], [0]))
        self.assertEqual(round_tick(1.23456, 0.001, 'up'), 1.235)
        self.assertEqual(round_tick(1.23456, 0.001, 'down'), 1.234)
        self.assertEqual(round_tick(0.30000000000000004, 0.1), 0.3)
        self.assertEqual(round_tick(1.5, None), 1.5)


class AnalysisTests(unittest.TestCase):
    def test_flat_is_ignored(self):
        self.assertIsNone(analyze('T', klines(flat(), NOW - 1), {'priceChangePercent': 0}, now_ms=NOW))

    def test_confirmation(self):
        r = scenario(tick=0.0001)
        self.assertEqual(r['status'], CONFIRMED)
        self.assertEqual(r['blocks'], [])
        self.assertEqual(len(r['targets']), 3)
        self.assertGreater(r['stop'], r['live'])
        self.assertTrue(all(a > b for a, b in zip(r['targets'], r['targets'][1:])))
        self.assertLess(r['net_rr'][0], 1)  # los costes reducen el R:R de 1R
        self.assertEqual(sum(p for _, p in r['breakdown']), r['score'])
        self.assertAlmostEqual(r['stop'] / 0.0001, round(r['stop'] / 0.0001), places=6)
        json.dumps(r)

    def test_watch(self):
        self.assertEqual(scenario(pump_watch)['status'], WATCH)

    def test_missing_microstructure_blocks(self):
        r = scenario(oi=None)
        self.assertEqual(r['status'], BLOCKED)
        self.assertIn('Microestructura incompleta', r['blocks'])
        self.assertEqual(r['targets'], [])

    def test_blocks(self):
        self.assertIn('Funding negativo extremo', scenario(funding=-2.5)['blocks'])
        self.assertIn('Riesgo squeeze', scenario(funding=-0.01, oi=30)['blocks'])
        self.assertIn('Spread excesivo', scenario(spread=0.5)['blocks'])
        self.assertIn('Listado reciente', scenario(listed_days=2)['blocks'])
        self.assertIn('Prima mark/last excesiva', scenario(mark=1.0)['blocks'])

    def test_btc_penalty(self):
        self.assertEqual(scenario()['score'] - scenario(btc_day=8)['score'], 5)
        self.assertIn('BTC con fuerte impulso alcista', scenario(btc_day=8)['warnings'])

    def test_open_candle_excluded_and_deterministic(self):
        closes, volumes = pump_breakdown()
        k = klines(closes + [5.0], NOW + STEP - 1000, volumes + [1.0])  # la última vela sigue abierta
        a = analyze('T', k, dict(TICKER, lastPrice=closes[-1]), now_ms=NOW, **MICRO)
        b = analyze('T', k, dict(TICKER, lastPrice=closes[-1]), now_ms=NOW, **MICRO)
        self.assertEqual(a['price'], closes[-1])
        self.assertEqual(a, b)

    def test_malformed_input(self):
        closes, volumes = pump_breakdown()
        k = klines(closes, NOW - 1000, volumes)
        for bad in ('nan', 'abc', '-1', None):
            broken = [list(x) for x in k]
            broken[-5][4] = bad
            self.assertIsNone(analyze('T', broken, dict(TICKER), now_ms=NOW))
        self.assertIsNone(analyze('T', k, {}, now_ms=NOW))
        self.assertIsNone(analyze('T', k, dict(TICKER, lastPrice='0'), now_ms=NOW))
        self.assertIsNone(analyze('T', [[1, 2]], dict(TICKER), now_ms=NOW))


class ConfigTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual(Config.from_env({}).port, 8765)
        self.assertEqual(Config.from_env({'SCAN_SECONDS': '120'}).scan_seconds, 120)
        for env in ({'PORT': 'abc'}, {'PORT': '80'}, {'SCAN_SECONDS': '5'}, {'HOST': '0.0.0.0'},
                    {'MIN_VOLUME': 'nan'}, {'TELEGRAM_BOT_TOKEN': '123456:' + 'a' * 35},
                    {'TELEGRAM_BOT_TOKEN': 'x', 'TELEGRAM_CHAT_ID': '12345'},
                    {'RADAR_API_BASE': 'http://evil.example'}, {'PULL_MIN': '20', 'PULL_MAX': '10'}, {'LOG_LEVEL': 'x'}):
            with self.assertRaises(ConfigError, msg=str(env)):
                Config.from_env(env)

    def test_env_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / '.env'
            path.write_text('# comentario\nPORT=9000\nMIN_VOLUME="5000"\nmala línea\nHOST=localhost\n', encoding='utf-8')
            env = {'HOST': '127.0.0.1'}
            self.assertEqual(load_env_file(path, env), 2)
            self.assertEqual(env, {'HOST': '127.0.0.1', 'PORT': '9000', 'MIN_VOLUME': '5000'})
            self.assertEqual(load_env_file(Path(d) / 'no-existe', env), 0)


class ClientTests(TempStore):
    def client(self, *script, cfg=CFG, store=None):
        opener = Opener(*script)
        return BinanceClient(cfg, store, opener=opener, sleep=lambda s: None), opener

    def test_rate_limit_pauses_without_more_calls(self):
        for code in (429, 418, 403):
            c, opener = self.client(http_error(code, {'Retry-After': '180'}))
            with self.assertRaises(RateLimited):
                c.get('/x')
            self.assertGreater(c.pause_until - time.time(), 179)
            with self.assertRaises(RateLimited):
                c.get('/x')
            self.assertEqual(len(opener.calls), 1)
        self.assertGreater(c.snapshot()['pause_until'], time.time())

    def test_ban_is_conservative(self):
        c, _ = self.client(http_error(418))
        with self.assertRaises(RateLimited):
            c.get('/x')
        self.assertGreater(c.pause_until - time.time(), 3 * 86400 - 5)

    def test_pause_survives_restart(self):
        c, _ = self.client(http_error(429), store=self.store)
        with self.assertRaises(RateLimited):
            c.get('/x')
        c2, opener = self.client(Response({}), store=self.store)
        with self.assertRaises(RateLimited):
            c2.get('/x')
        self.assertEqual(opener.calls, [])

    def test_retries_transient_then_succeeds(self):
        c, opener = self.client(urllib.error.URLError('caída'), Response({'ok': 1}, {'X-MBX-USED-WEIGHT-1M': '7'}))
        self.assertEqual(c.get('/x', expect=dict, a=1), {'ok': 1})
        self.assertEqual(len(opener.calls), 2)
        self.assertTrue(opener.calls[0].endswith('/x?a=1'))
        self.assertEqual(c.weight, 7)

    def test_gives_up_and_reports(self):
        c, opener = self.client(http_error(503))
        with self.assertRaises(ApiError):
            c.get('/x')
        self.assertEqual(len(opener.calls), 2)  # 1 intento + 1 reintento
        c, opener = self.client(http_error(400))
        with self.assertRaises(ApiError):
            c.get('/x')
        self.assertEqual(len(opener.calls), 1)  # un 4xx no se reintenta
        c, _ = self.client(http_error(451))
        with self.assertRaisesRegex(ApiError, 'región'):
            c.get('/x')

    def test_weight_limit_gzip_and_format(self):
        c, _ = self.client(Response(None, {'X-MBX-USED-WEIGHT-1M': '1300', 'Content-Encoding': 'gzip'},
                                    raw=gzip.compress(b'[1,2]')))
        self.assertEqual(c.get('/x', expect=list), [1, 2])
        self.assertGreater(c.pause_until, time.time())
        c, _ = self.client(Response({'a': 1}))
        with self.assertRaises(ApiError):
            c.get('/x', expect=list)

    def test_time_sync(self):
        c, _ = self.client(Response({'serverTime': int(time.time() * 1000) + 90_000}))
        self.assertAlmostEqual(c.sync_time(), 90_000, delta=2000)
        self.assertAlmostEqual(c.now_ms(), time.time() * 1000 + 90_000, delta=2000)


class StorageTests(TempStore):
    def test_wal_dedupe_filters(self):
        r = scenario()
        with self.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(len(self.store.save_signals([r], 36500)), 1)
        self.assertEqual(len(self.store.save_signals([r], 36500)), 0)
        self.assertEqual(len(self.store.history()), 1)
        self.assertEqual(len(self.store.history(symbol='TES', status=CONFIRMED, min_score=50)), 1)
        self.assertEqual(self.store.history(status=WATCH), [])
        self.assertEqual(self.store.history(min_score=99), [])
        self.assertEqual(self.store.save_signals([], 1), [])  # purga por antigüedad (vela de 2027)
        self.store.optimize()
        self.assertTrue(self.store.healthy())

    def test_retention(self):
        old = dict(scenario(), candle=1000, symbol='OLD')
        self.store.save_signals([old], 36500)
        self.store.save_signals([], 30)
        self.assertEqual(self.store.history(symbol='OLD'), [])

    def test_migrates_v1_database(self):
        path = os.path.join(self.dir, 'v1.sqlite')
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE signals(symbol TEXT,candle INTEGER,status TEXT,payload TEXT,PRIMARY KEY(symbol,candle,status))')
        db.execute('INSERT INTO signals VALUES(?,?,?,?)', ('OLD', 5, WATCH, json.dumps({'symbol': 'OLD', 'score': 55, 'observed': 9})))
        db.commit()
        db.close()
        store = Store(path)
        store.init()
        store.init()  # idempotente
        self.assertEqual(store.history(min_score=50)[0]['symbol'], 'OLD')
        self.assertIsNone(store.get_meta('x'))
        store.set_meta('x', 1)
        store.set_meta('x', 2)
        self.assertEqual(store.get_meta('x'), '2')


class TrackerTests(TempStore):
    def outcome(self):
        return new_outcome(dict(symbol='T', candle=NOW - 1, live=100.0, stop=105.0, observed=NOW,
                                score=80, targets=[95.0, 90.0, 85.0], cost_pct=0.14, rr_target=2))

    def candle(self, i, high, low):
        start = NOW + (i - 1) * STEP
        price = max(low, min(high, 100.0))
        return [start, price, high, low, price, 1, start + STEP - 1, price]

    def test_stop_first_in_same_candle(self):
        o = advance(self.outcome(), [self.candle(1, 106, 80)], NOW + 10 * STEP)
        self.assertEqual((o['result'], o['tp_hit']), ('STOP', 0))
        self.assertGreaterEqual(o['mae_r'], 1)

    def test_targets_then_stop_and_tp3(self):
        o = advance(self.outcome(), [self.candle(1, 101, 94), self.candle(2, 105, 99)], NOW + 10 * STEP)
        self.assertEqual((o['result'], o['tp_hit'], o['mfe_r']), ('TP1+STOP', 1, 1.2))
        o = advance(self.outcome(), [self.candle(1, 101, 84)], NOW + 10 * STEP)
        self.assertEqual(o['result'], 'TP3')

    def test_incremental_and_expiry(self):
        o = advance(self.outcome(), [self.candle(1, 102, 97)], NOW + 2 * STEP, track_hours=1)
        self.assertIsNone(o['closed'])
        again = advance(dict(o), [self.candle(1, 200, 1)], NOW + 2 * STEP)  # vela ya procesada: se ignora
        self.assertEqual(again, o)
        o = advance(o, [self.candle(i, 102, 97) for i in range(2, 13)], NOW + 3_600_000, track_hours=1)
        self.assertEqual(o['result'], 'EXPIRADA')
        self.assertTrue(o['metric_valid'])
        self.assertAlmostEqual(o['realized_r_tp1'], -0.028)

    def test_stats(self):
        row = scenario()
        # El cierre del fixture de análisis precede la cuadrícula en 1000 ms.
        # La entrada OHLC de esta prueba sí debe caer en una apertura UTC 5m.
        row['observed'] = ((row['candle'] + 1 + STEP - 1) // STEP) * STEP
        self.store.open_outcome(row)
        o = self.store.outcomes(only_open=True)[0]
        advance(o, [[row['observed'], row['live'], row['stop'] * 0.99, row['live'] * 0.5,
                     row['live'] * 0.6, 1, row['observed'] + STEP - 1, 1]], row['observed'] + 3 * STEP)
        self.store.update_outcome(o)
        s = self.store.stats()
        self.assertEqual((s['closed'], s['open'], s['results'], s['tp1_rate']), (1, 0, {'TP3': 1}, 100.0))


class BacktestTests(unittest.TestCase):
    def test_backtest_finds_and_resolves_trade(self):
        closes, volumes = pump_breakdown()
        tail = [closes[-1] * (1 - 0.004 * i) for i in range(1, 60)]  # sigue cayendo
        # El cambio de 24h requiere 289 cierres, más que las 209 velas del fixture v3.0.
        k = klines([1.0] * 150 + closes + tail, NOW, [100_000.0] * 150 + volumes + [150_000.0] * len(tail))
        out = run_backtest(k, CFG)
        self.assertGreaterEqual(out['trades'], 1)
        self.assertIn('TP3', out['results'])
        self.assertEqual(run_backtest(klines(flat(300), NOW), CFG)['trades'], 0)


class NotifyTests(unittest.TestCase):
    def test_token_never_logged(self):
        token = '123456:' + 'A' * 35
        cfg = Config(telegram_token=token, telegram_chat='12345')
        tg = Telegram(cfg, opener=Opener(urllib.error.URLError(f'fallo en https://api.telegram.org/bot{token}/x')))
        with self.assertLogs('radar.telegram', 'WARNING') as logs:
            self.assertFalse(tg.send('hola'))
        self.assertNotIn(token, ''.join(logs.output))
        ok = Telegram(cfg, opener=Opener(Response({})))
        self.assertTrue(ok.send(signal_message(scenario())))
        self.assertFalse(Telegram(Config()).send('x'))


class EndToEndTests(TempStore):
    """Barrido completo contra el Binance simulado y consultas al servidor HTTP real."""

    @classmethod
    def setUpClass(cls):
        cls.fake = fake_binance.make()
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        super().setUp()
        self.cfg = Config(port=0, request_gap_ms=0, retries=0, api_base=f'http://127.0.0.1:{self.fake.server_port}',
                          telegram_token='123456:' + 'A' * 35, telegram_chat='12345')
        self.sent = []
        self.telegram = Telegram(self.cfg)
        self.telegram.send = lambda text: self.sent.append(text) or True
        self.scanner = Scanner(self.cfg, BinanceClient(self.cfg, self.store), self.store, self.telegram)
        self.server = make_server(self.cfg, self.scanner, self.store)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def fetch(self, path, method='GET', headers=None):
        request = urllib.request.Request(self.base + path, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_scan_alerts_and_tracking(self):
        rows = {r['symbol']: r for r in self.scanner.scan_once()}
        self.assertEqual(rows['PUMPUSDT']['status'], CONFIRMED)
        self.assertEqual(rows['WATCHUSDT']['status'], WATCH)
        self.assertIn('Funding negativo extremo', rows['SQUEEZEUSDT']['blocks'])
        self.assertIn('Listado reciente', rows['NEWUSDT']['blocks'])
        self.assertNotIn('BTCUSDT', rows)
        self.assertEqual(rows['PUMPUSDT']['tick'], 0.0001)
        self.assertEqual(len(self.sent), 1)
        self.scanner.scan_once()
        self.assertEqual(len(self.sent), 1)  # sin avisos duplicados
        state = self.scanner.snapshot()
        self.assertEqual((state['status'], state['universe'], state['tracking']), ('Conectado', 6, 1))
        # El fake repite 42; las cabeceras no fiables bookTicker/v2 ahora se estiman.
        self.assertGreaterEqual(state['used_weight_1m'], 42)
        self.assertEqual(len(self.store.outcomes(only_open=True)), 1)

    def test_http_api(self):
        self.scanner.scan_once()
        code, headers, body = self.fetch('/api/state')
        self.assertEqual(code, 200)
        self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
        self.assertEqual(headers['X-Frame-Options'], 'DENY')
        self.assertEqual(int(headers['Content-Length']), len(body))
        self.assertEqual(len(json.loads(body)['rows']), 4)
        self.assertEqual(self.fetch('/api/state', headers={'If-None-Match': headers['ETag']})[0], 304)
        self.assertEqual(self.fetch('/api/state', headers={'Host': 'evil.example'})[0], 403)  # DNS rebinding
        self.assertEqual(self.fetch('/api/state', method='POST')[0], 405)
        self.assertEqual(self.fetch('/api/state', method='HEAD')[2], b'')
        self.assertEqual(self.fetch('/nope')[0], 404)
        self.assertEqual(self.fetch('/../radar.py')[0], 404)
        self.assertEqual(self.fetch('/api/history?limit=9999')[0], 400)
        self.assertEqual(self.fetch('/api/history?status=x')[0], 400)
        self.assertEqual(len(json.loads(self.fetch('/api/history?status=VIGILANCIA')[2])), 1)
        code, headers, body = self.fetch('/api/history.csv?symbol=pump')
        self.assertIn('attachment', headers['Content-Disposition'])
        self.assertEqual(len(body.decode('utf-8-sig').strip().splitlines()), 2)
        self.assertEqual(json.loads(self.fetch('/api/stats')[2])['open'], 1)
        self.assertEqual(json.loads(self.fetch('/api/outcomes')[2])[0]['symbol'], 'PUMPUSDT')
        code, _, body = self.fetch('/health')
        self.assertEqual((code, json.loads(body)['ok']), (200, True))
        self.assertNotIn('rows', json.loads(body))
        for path, kind in (('/', 'text/html'), ('/app.js', 'text/javascript'), ('/style.css', 'text/css'), ('/favicon.svg', 'image/svg')):
            code, headers, _ = self.fetch(path)
            self.assertEqual(code, 200)
            self.assertTrue(headers['Content-Type'].startswith(kind))
            self.assertEqual(self.fetch(path, headers={'If-None-Match': headers['ETag']})[0], 304)

    def test_health_fails_before_first_scan(self):
        self.assertEqual(self.fetch('/health')[0], 503)

    def test_outage_clears_rows(self):
        self.scanner.scan_once()
        self.scanner.client.cfg = self.cfg.with_overrides(api_base='http://127.0.0.1:9')
        self.scanner.symbols_at = 0
        stop = threading.Event()
        stop.wait = lambda delay: stop.set()
        logging.disable(logging.CRITICAL)
        try:
            self.scanner.run(stop)
        finally:
            logging.disable(logging.NOTSET)
        state = self.scanner.snapshot()
        self.assertEqual((state['status'], state['rows']), ('Sin conexión', []))
        self.assertIsNotNone(state['next_scan'])


class MiscTests(unittest.TestCase):
    def test_csv_cell_neutralizes_formulas(self):
        self.assertEqual(csv_cell('=CMD()'), "'=CMD()")
        self.assertEqual(csv_cell('@x'), "'@x")
        self.assertEqual(csv_cell(-1.5), '-1.5')
        self.assertEqual(csv_cell(None), '')

    def test_cli_check_and_bad_config(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, RADAR_DB=os.path.join(d, 'c.sqlite'))
            ok = subprocess.run(['python3', 'radar.py', '--check'], cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            bad = subprocess.run(['python3', 'radar.py', '--check'], cwd=root, env=dict(env, PORT='x'), capture_output=True, text=True)
            self.assertEqual(bad.returncode, 2)
            self.assertNotIn('Traceback', bad.stderr)

    @unittest.skipUnless(shutil.which('node'), 'node no disponible')
    def test_frontend_syntax(self):
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run(['node', '--check', str(root / 'web' / 'app.js')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_frontend_has_no_inline_code(self):
        html = (Path(__file__).resolve().parent.parent / 'web' / 'index.html').read_text(encoding='utf-8')
        self.assertNotIn('onclick=', html)
        self.assertNotIn('style=', html)
        self.assertNotIn('innerHTML', (Path(__file__).resolve().parent.parent / 'web' / 'app.js').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
