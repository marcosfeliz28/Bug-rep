"""Regresiones de configuración, concurrencia HTTP y CSV: todas sin red externa."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import contextmanager
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

from protoradar.binance import ApiError, BinanceClient, RateLimited
from protoradar.config import Config, ConfigError, load_env_file
from protoradar.server import csv_cell, make_server
from protoradar.storage import Store


class Response:
    def __init__(self, data=None, headers=None, raw=None):
        self.headers = headers or {}
        self.raw = json.dumps(data).encode() if raw is None else raw

    def read(self, size=-1):
        return self.raw if size < 0 else self.raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class StubScanner:
    def __init__(self):
        self.state = dict(started=12345.0, version=0, rows=[], updated=time.time(),
                          status='Conectado', interval=60, pause_until=0)

    def snapshot(self):
        return dict(self.state)


@contextmanager
def local_server(host='127.0.0.1'):
    with tempfile.TemporaryDirectory() as directory:
        store = Store(str(Path(directory) / 'test.sqlite'))
        store.init()
        scanner = StubScanner()
        server = make_server(Config(host=host, port=0), scanner, store)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server, scanner, store
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


class ConfigurationRegressions(unittest.TestCase):
    def test_inline_comments_quotes_and_literal_windows_paths(self):
        contents = ('PORT=8765 # comentario\n'
                    'MIN_VOLUME="5000" # comentario\n'
                    'RADAR_DB="C:\\datos # privados\\radar.sqlite" # comentario\n'
                    "NOTE='a#b' # comentario\n"
                    'HASH=a#b\n'
                    'HOST=localhost # no pisa entorno\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.env'
            path.write_text(contents, encoding='utf-8')
            env = {'HOST': '127.0.0.1'}
            self.assertEqual(load_env_file(path, env), 5)
        cfg = Config.from_env(env)
        self.assertEqual(cfg.port, 8765)
        self.assertEqual(cfg.min_volume, 5000)
        self.assertEqual(cfg.db_path, r'C:\datos # privados\radar.sqlite')
        self.assertEqual(env['NOTE'], 'a#b')
        self.assertEqual(env['HASH'], 'a#b')
        self.assertEqual(cfg.host, '127.0.0.1')

    def test_bad_quotes_fail_with_key_not_value(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.env'
            path.write_text('PRIVATE="never_print_secret', encoding='utf-8')
            with self.assertRaises(ConfigError) as raised:
                load_env_file(path, {})
        self.assertIn('PRIVATE', str(raised.exception))
        self.assertNotIn('never_print_secret', str(raised.exception))

    def test_ipv6_api_and_strict_local_http(self):
        self.assertEqual(Config.from_env({'RADAR_API_BASE': 'http://[::1]:8765'}).api_base,
                         'http://[::1]:8765')
        for url in ('http://remote.example', 'http://127.0.0.1.evil',
                    'http://user:password@localhost:1234', 'http://localhost:70000',
                    'http://[::2]:1234', 'https://example.com/path', 'https://example.com?q=1'):
            with self.subTest(url=url), self.assertRaises(ConfigError):
                Config.from_env({'RADAR_API_BASE': url})

    def test_rr_policy_validation(self):
        cfg = Config.from_env({'MIN_NET_RR': '1.25', 'RR_TARGET': '3'})
        self.assertEqual((cfg.min_net_rr, cfg.rr_target), (1.25, 3))
        for env in ({'MIN_NET_RR': 'nan'}, {'MIN_NET_RR': '0'}, {'RR_TARGET': '4'}, {'RR_TARGET': '1.5'}):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                Config.from_env(env)


class ClientConcurrencyRegressions(unittest.TestCase):
    def test_concurrent_gets_respect_gap_and_serial_transport(self):
        observed = []
        active = 0
        max_active = 0
        lock = threading.Lock()
        gate = threading.Barrier(5)

        def opener(request, timeout):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                observed.append(time.monotonic())
            time.sleep(0.003)
            with lock:
                active -= 1
            return Response({'ok': True})

        client = BinanceClient(Config(request_gap_ms=25, retries=0), opener=opener)
        errors = []
        def request():
            try:
                gate.wait(timeout=2)
                client.get('/fapi/v1/time')
            except Exception as exc:
                errors.append(exc)
        workers = [threading.Thread(target=request) for _ in range(5)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
        self.assertEqual(errors, [])
        self.assertEqual(len(observed), 5)
        self.assertEqual(max_active, 1)
        self.assertTrue(all(b - a >= 0.022 for a, b in zip(observed, observed[1:])), observed)
        self.assertEqual(client.snapshot()['api_requests'], 5)

    def test_waiter_rechecks_pause_and_does_not_hold_state_lock(self):
        now = [100.0]
        waiting = threading.Event()
        release = threading.Event()
        calls = []
        def sleep(seconds):
            waiting.set()
            if not release.wait(timeout=2):
                raise TimeoutError('test wait timed out')
            now[0] += seconds
        def opener(request, timeout):
            calls.append(request.full_url)
            return Response({})
        client = BinanceClient(Config(request_gap_ms=100, retries=0), opener=opener,
                               clock=lambda: now[0], sleep=sleep)
        client.get('/x')
        result = []
        def request():
            try:
                client.get('/x')
            except Exception as exc:
                result.append(exc)
        worker = threading.Thread(target=request)
        worker.start()
        self.assertTrue(waiting.wait(timeout=2))
        # snapshot and pause must both proceed while another request sleeps.
        self.assertEqual(client.snapshot()['api_requests'], 1)
        client._pause(180, 'test pause')
        release.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], RateLimited)

    def test_concurrent_429_stops_other_waiters_and_persists(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 429, 'limit', {'Retry-After': '180'}, io.BytesIO())
        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory) / 'rate.sqlite'))
            store.init()
            client = BinanceClient(Config(request_gap_ms=0), store=store, opener=opener)
            results = []
            gate = threading.Barrier(3)
            def request():
                gate.wait(timeout=2)
                try:
                    client.get('/x')
                except RateLimited:
                    results.append('paused')
            workers = [threading.Thread(target=request) for _ in range(3)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=2)
            self.assertEqual(results, ['paused'] * 3)
            self.assertEqual(len(calls), 1)
            restarted = BinanceClient(Config(request_gap_ms=0), store=store, opener=opener)
            with self.assertRaises(RateLimited):
                restarted.get('/x')
            self.assertEqual(len(calls), 1)

    def test_retry_after_http_date_is_respected(self):
        now = 1_800_000_000.0
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, 'limit',
                                         {'Retry-After': formatdate(now + 900, usegmt=True)}, None)
        client = BinanceClient(Config(request_gap_ms=0), opener=opener, clock=lambda: now)
        with self.assertRaises(RateLimited):
            client.get('/x')
        self.assertGreaterEqual(client.snapshot()['pause_until'], now + 900)

    def test_unreliable_headers_do_not_reset_or_inflate_weight(self):
        responses = iter([
            Response({}, {'X-MBX-USED-WEIGHT-1M': '900'}),
            Response({}, {'X-MBX-USED-WEIGHT-1M': '1'}),
            Response({}, {'X-MBX-USED-WEIGHT-1M': '99999999'}),
        ])
        client = BinanceClient(Config(request_gap_ms=0), opener=lambda request, timeout: next(responses))
        client.get('/fapi/v1/time')
        client.get('/fapi/v1/ticker/bookTicker', symbol='BTCUSDT')
        client.get('/fapi/v2/ticker/price', symbol='BTCUSDT')
        self.assertEqual(client.snapshot()['used_weight_1m'], 903)
        self.assertEqual(client.snapshot()['pause_until'], 0)

    def test_decompressed_body_is_bounded(self):
        response = Response(headers={'Content-Encoding': 'gzip'}, raw=gzip.compress(b' ' * 4096))
        client = BinanceClient(Config(request_gap_ms=0, retries=0), opener=lambda req, timeout: response)
        with patch('protoradar.binance.MAX_BODY', 1024), self.assertRaisesRegex(ApiError, 'descomprimida'):
            client.get('/x')


class HTTPRegressions(unittest.TestCase):
    def test_csv_controls_and_leading_spaces(self):
        for text in ('\t=1+1', '\r=1+1', '\n=1+1', '   =1+1', ' \t@SUM(A1:A2)', ' +cmd|x'):
            with self.subTest(text=repr(text)):
                self.assertEqual(csv_cell(text), "'" + text)
        for value in (-1.5, '-1.5', '0.25', 'BTCUSDT', None):
            self.assertEqual(csv_cell(value), '' if value is None else str(value))

    def test_304_has_no_length_and_connection_is_reusable(self):
        with local_server() as (server, _, _):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
            try:
                connection.request('GET', '/api/state')
                initial = connection.getresponse()
                tag = initial.getheader('ETag')
                self.assertEqual(initial.status, 200)
                self.assertGreater(len(initial.read()), 0)
                connection.request('GET', '/api/state', headers={'If-None-Match': tag})
                cached = connection.getresponse()
                self.assertEqual(cached.status, 304)
                self.assertIsNone(cached.getheader('Content-Length'))
                self.assertEqual(cached.read(), b'')
                connection.request('GET', '/api/state?v=2')
                third = connection.getresponse()
                self.assertEqual(third.status, 200)
                self.assertIsInstance(json.loads(third.read()), dict)
            finally:
                connection.close()

    def test_etag_changes_between_instances_with_identical_clock(self):
        tags = []
        for _ in range(2):
            with local_server() as (server, _, _):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                try:
                    connection.request('GET', '/api/state')
                    response = connection.getresponse()
                    tags.append(response.getheader('ETag'))
                    response.read()
                finally:
                    connection.close()
        self.assertNotEqual(tags[0], tags[1])

    def test_health_reports_pause_even_when_previous_scan_is_recent(self):
        with local_server() as (server, scanner, _):
            scanner.state.update(status='Parcial (pausa API)', pause_until=time.time() + 60)
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
            try:
                connection.request('GET', '/health')
                response = connection.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, 503)
                self.assertFalse(body['ok'])
                self.assertTrue(body['db'])
            finally:
                connection.close()

    def test_duplicate_host_headers_are_rejected(self):
        with local_server() as (server, _, _):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
            try:
                connection.putrequest('GET', '/api/state')
                connection.putheader('Host', 'attacker.example')
                connection.endheaders()
                response = connection.getresponse()
                self.assertEqual(response.status, 403)
                response.read()
            finally:
                connection.close()

    def test_ipv6_local_server_when_available(self):
        try:
            probe = socket.socket(socket.AF_INET6)
        except OSError:
            self.skipTest('IPv6 no disponible en este sistema')
        try:
            probe.bind(('::1', 0))
        except OSError:
            self.skipTest('IPv6 loopback no disponible en este sistema')
        finally:
            probe.close()
        with local_server('::1') as (server, _, _):
            connection = http.client.HTTPConnection('::1', server.server_port, timeout=2)
            try:
                connection.request('GET', '/api/state')
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
            finally:
                connection.close()


if __name__ == '__main__':
    unittest.main()
