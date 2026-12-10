"""Regresiones de transporte real local y cuota de datos (sin tráfico externo)."""
from __future__ import annotations

import base64
import gzip
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from protoradar.binance import ApiError, BinanceClient, DATA_META_KEY, RateLimited
from protoradar.config import Config
from protoradar.storage import Store


class MemoryResponse(io.BytesIO):
    def __init__(self, data=None, headers=None):
        super().__init__(json.dumps({} if data is None else data).encode())
        self.headers = headers or {}


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@contextmanager
def endpoint(callback=None):
    """HTTP/1.1 real: registra puertos cliente para comprobar reuso del socket."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, BrokenPipeError):
                # Las pruebas cierran deliberadamente sockets con cuerpo pendiente.
                pass

        def do_GET(self):
            received.append(dict(path=self.path, port=self.client_address[1],
                                 method='GET', headers=dict(self.headers)))
            if callback:
                callback(self, len(received))
            else:
                self.reply(200, {'ok': True})

        def do_CONNECT(self):
            received.append(dict(path=self.path, port=self.client_address[1],
                                 method='CONNECT', headers=dict(self.headers)))
            if callback:
                callback(self, len(received))
            else:
                self.reply(407, {'error': 'proxy'})

        def reply(self, code, data, headers=None, raw=None, declared_length=None):
            body = json.dumps(data).encode() if raw is None else raw
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body) if declared_length is None else declared_length))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', received
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


class PersistentTransportTests(unittest.TestCase):
    def setUp(self):
        # Nunca se hereda el proxy de producción al probar un servidor local.
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def client(self, base, **changes):
        c = BinanceClient(Config(api_base=base, request_gap_ms=0, retries=1).with_overrides(**changes),
                          sleep=lambda seconds: None)
        self.addCleanup(c.close)
        return c

    def test_three_requests_use_one_real_http11_connection(self):
        with endpoint() as (base, received):
            c = self.client(base)
            for n in range(3):
                self.assertEqual(c.get('/fapi/v1/time', expect=dict, n=n), {'ok': True})
            self.assertEqual(len({r['port'] for r in received}), 1)
            self.assertEqual(received[-1]['path'], '/fapi/v1/time?n=2')
            snapshot = c.snapshot()
            self.assertEqual(snapshot['transport_connections'], 1)
            self.assertEqual(snapshot['transport_reused_requests'], 2)
            self.assertEqual(snapshot['transport_reconnects'], 0)
            self.assertEqual(snapshot['api_requests'], 3)
            self.assertFalse(snapshot['transport_proxy'])
            c.close()

    def test_connection_close_response_reconnects_without_retrying_request(self):
        def reply(handler, n):
            handler.reply(200, {'n': n}, {'Connection': 'close'} if n == 1 else {})
            if n == 1:
                handler.close_connection = True
        with endpoint(reply) as (base, received):
            c = self.client(base)
            self.assertEqual(c.get('/x'), {'n': 1})
            self.assertEqual(c.get('/x'), {'n': 2})
            self.assertNotEqual(received[0]['port'], received[1]['port'])
            self.assertEqual(c.snapshot()['transport_connections'], 2)
            self.assertEqual(c.snapshot()['transport_reconnects'], 1)
            self.assertEqual(c.snapshot()['api_errors'], 0)
            c.close()

    def test_stale_connection_retries_get_under_normal_request_accounting(self):
        def reply(handler, n):
            if n == 2:
                handler.connection.shutdown(socket.SHUT_RDWR)
                handler.connection.close()
                handler.close_connection = True
            else:
                handler.reply(200, {'n': n})
        with endpoint(reply) as (base, received):
            c = self.client(base)
            c.get('/x')
            self.assertEqual(c.get('/x'), {'n': 3})
            self.assertEqual(len(received), 3)
            self.assertEqual(c.snapshot()['api_requests'], 3)
            self.assertEqual(c.snapshot()['api_errors'], 1)
            self.assertEqual(c.snapshot()['transport_connections'], 2)
            c.close()

    def test_incomplete_response_drops_socket_before_retry(self):
        def reply(handler, n):
            if n == 1:
                handler.reply(200, None, {'Connection': 'close'}, raw=b'{', declared_length=40)
                handler.close_connection = True
            else:
                handler.reply(200, {'complete': True})
        with endpoint(reply) as (base, received):
            c = self.client(base)
            self.assertEqual(c.get('/x'), {'complete': True})
            self.assertNotEqual(received[0]['port'], received[1]['port'])
            self.assertEqual(c.snapshot()['api_errors'], 1)
            c.close()

    def test_500_body_is_fully_consumed_and_retry_reuses_socket(self):
        def reply(handler, n):
            handler.reply(500 if n == 1 else 200, {'n': n})
        with endpoint(reply) as (base, received):
            c = self.client(base)
            self.assertEqual(c.get('/x'), {'n': 2})
            self.assertEqual(len({r['port'] for r in received}), 1)
            self.assertEqual(c.snapshot()['api_errors'], 1)
            c.close()

    def test_redirect_is_not_followed_and_external_location_never_requested(self):
        def reply(handler, n):
            handler.reply(302, {}, {'Location': 'https://example.invalid/private'})
        with endpoint(reply) as (base, received):
            c = self.client(base)
            with self.assertRaisesRegex(ApiError, 'HTTP 302'):
                c.get('/x')
            self.assertEqual(len(received), 1)
            c.close()

    def test_real_gzip_response_and_decompression_limit(self):
        def reply(handler, n):
            body = gzip.compress(b'{"ok":true}' if n == 1 else b' ' * 4096)
            handler.reply(200, None, {'Content-Encoding': 'gzip'}, raw=body)
        with endpoint(reply) as (base, _):
            c = self.client(base, retries=0)
            self.assertEqual(c.get('/x'), {'ok': True})
            with patch('protoradar.binance.MAX_BODY', 1024), self.assertRaisesRegex(ApiError, 'descomprimida'):
                c.get('/x')
            c.close()

    def test_raw_body_limit_drops_connection(self):
        def reply(handler, n):
            handler.reply(200, None, raw=b' ' * 2048)
        with endpoint(reply) as (base, received):
            c = self.client(base, retries=0)
            with patch('protoradar.binance.MAX_BODY', 1024), self.assertRaisesRegex(ApiError, 'demasiado grande'):
                c.get('/x')
            self.assertIsNone(c._transport._connection)
            self.assertEqual(len(received), 1)
            c.close()

    def test_large_429_body_still_activates_pause(self):
        def reply(handler, n):
            handler.reply(429, None, {'Retry-After': '180'}, raw=b' ' * 2048)
        with endpoint(reply) as (base, received):
            c = self.client(base)
            with patch('protoradar.binance.MAX_BODY', 1024), self.assertRaises(RateLimited):
                c.get('/x')
            with self.assertRaises(RateLimited):
                c.get('/x')
            self.assertEqual(len(received), 1)
            c.close()

    def test_concurrent_callers_stop_after_real_429_and_restart_stays_paused(self):
        def reply(handler, n):
            handler.reply(429, {}, {'Retry-After': '180'})
        with tempfile.TemporaryDirectory() as directory, endpoint(reply) as (base, received):
            store = Store(str(Path(directory) / 'state.sqlite'))
            store.init()
            cfg = Config(api_base=base, request_gap_ms=0)
            with BinanceClient(cfg, store) as c:
                gate = threading.Barrier(4)
                results = []
                def call():
                    try:
                        gate.wait(timeout=2)
                        c.get('/x')
                    except Exception as exc:
                        results.append(type(exc))
                workers = [threading.Thread(target=call) for _ in range(4)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(timeout=3)
                self.assertEqual(results, [RateLimited] * 4)
                self.assertEqual(len(received), 1)
            with BinanceClient(cfg, store) as restarted, self.assertRaises(RateLimited):
                restarted.get('/x')
            self.assertEqual(len(received), 1)

    def test_snapshot_does_not_wait_for_network_and_close_is_final(self):
        entered, release = threading.Event(), threading.Event()
        def reply(handler, n):
            entered.set()
            if release.wait(timeout=2):
                handler.reply(200, {})
        with endpoint(reply) as (base, _):
            c = self.client(base)
            errors = []
            def call():
                try:
                    c.get('/x')
                except Exception as exc:
                    errors.append(exc)
            worker = threading.Thread(target=call)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                before = time.monotonic()
                self.assertEqual(c.snapshot()['api_requests'], 1)
                self.assertLess(time.monotonic() - before, 0.2)
            finally:
                release.set()
                worker.join(timeout=3)
            self.assertEqual(errors, [])
            c.close()
            c.close()
            with self.assertRaisesRegex(ApiError, 'cerrado'):
                c.get('/x')
            self.assertIsNone(c._transport._connection)


class ProxyTests(unittest.TestCase):
    setUp = PersistentTransportTests.setUp
    client = PersistentTransportTests.client

    def test_http_proxy_gets_absolute_uri_and_no_proxy_bypasses_it(self):
        with endpoint() as (proxy, received), endpoint() as (origin, direct):
            os.environ['http_proxy'] = proxy
            c = self.client(origin)
            c.get('/x', n=3)
            self.assertEqual(received[0]['path'], origin + '/x?n=3')
            self.assertEqual(direct, [])
            self.assertTrue(c.snapshot()['transport_proxy'])
            os.environ['no_proxy'] = '127.0.0.1'
            c.get('/y')
            self.assertEqual(len(received), 1)
            self.assertEqual(direct[0]['path'], '/y')
            self.assertFalse(c.snapshot()['transport_proxy'])
            c.close()

    def test_proxy_authorization_never_leaks_when_route_changes_to_origin(self):
        with endpoint() as (proxy, received), endpoint() as (origin, direct):
            os.environ['http_proxy'] = proxy.replace('://', '://alice:p%40ss@')
            c = self.client(origin)
            c.get('/x')
            self.assertEqual(received[0]['headers']['Proxy-Authorization'],
                             'Basic ' + base64.b64encode(b'alice:p@ss').decode())
            os.environ['no_proxy'] = '127.0.0.1'
            c.get('/x')
            self.assertNotIn('Proxy-Authorization', direct[0]['headers'])
            self.assertEqual(c.snapshot()['transport_connections'], 2)
            c.close()

    def test_https_connect_403_429_preserve_pause_and_hide_credentials(self):
        for code in (403, 429):
            with self.subTest(code=code):
                def reply(handler, n):
                    handler.reply(code, {}, {'Retry-After': '180'})
                with endpoint(reply) as (proxy, received):
                    os.environ['https_proxy'] = proxy.replace('://', '://private:password@')
                    c = self.client('https://api.example.invalid')
                    with self.assertRaises(RateLimited) as error:
                        c.get('/fapi/v1/time')
                    self.assertEqual(len(received), 1)
                    self.assertEqual(received[0]['method'], 'CONNECT')
                    self.assertEqual(received[0]['path'], 'api.example.invalid:443')
                    self.assertIn('Proxy-Authorization', received[0]['headers'])
                    self.assertNotIn('private', str(error.exception))
                    self.assertNotIn('password', json.dumps(c.snapshot()))
                    with self.assertRaises(RateLimited):
                        c.get('/fapi/v1/time')
                    self.assertEqual(len(received), 1)
                    c.close()

    def test_unsupported_tls_to_tls_proxy_rejects_without_network_or_secret(self):
        with endpoint() as (proxy, received):
            os.environ['https_proxy'] = proxy.replace('http://', 'https://secret:credential@')
            c = self.client('https://api.example.invalid')
            with self.assertRaisesRegex(ApiError, 'Proxy HTTPS') as error:
                c.get('/x')
            self.assertEqual(received, [])
            self.assertNotIn('secret', str(error.exception))
            self.assertNotIn('credential', str(error.exception))
            self.assertEqual(c.snapshot()['transport_connect_attempts'], 0)


class DataQuotaTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.calls = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(str(Path(self.directory.name) / 'quota.sqlite'))
        self.store.init()

    def client(self, limit=2, store=None, opener=None, **changes):
        cfg = Config(request_gap_ms=0, retries=0, data_limit_5m=limit).with_overrides(**changes)
        def response(request, timeout):
            self.calls.append(request.full_url)
            return MemoryResponse([])
        c = BinanceClient(cfg, store, opener=opener or response, clock=self.clock, sleep=self.clock.sleep)
        self.addCleanup(c.close)
        return c

    def test_combined_data_quota_blocks_before_extra_wire_call_and_slides(self):
        c = self.client()
        c.get('/futures/data/openInterestHist')
        self.clock.now += 10
        c.get('/futures/data/takerlongshortRatio')
        # Peso REST 0 es legítimo, pero quedan dos peticiones en la otra cuota.
        self.assertEqual(c.snapshot()['used_weight_1m'], 0)
        self.assertEqual(c.snapshot()['data_requests_5m'], 2)
        self.assertEqual(c.snapshot()['data_remaining_5m'], 0)
        self.assertEqual(c.snapshot()['data_reset_at'], 1_800_000_300.0)
        with self.assertRaisesRegex(RateLimited, 'Cuota datos'):
            c.get('/futures/data/openInterestHist')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(c.snapshot()['api_requests'], 2)
        self.clock.now = 1_800_000_299.999
        with self.assertRaises(RateLimited):
            c.get('/futures/data/openInterestHist')
        self.clock.now = 1_800_000_300.0
        c.get('/futures/data/openInterestHist')
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(c.snapshot()['data_requests_5m'], 2)

    def test_reservation_persists_before_limit_and_survives_restart(self):
        c = self.client(store=self.store)
        c.get('/futures/data/openInterestHist')
        stored = json.loads(self.store.get_meta(DATA_META_KEY))
        self.assertEqual(stored, [self.clock.now])
        restarted = self.client(store=self.store)
        self.assertEqual(restarted.snapshot()['data_requests_5m'], 1)
        restarted.get('/futures/data/takerlongshortRatio')
        with self.assertRaises(RateLimited):
            restarted.get('/futures/data/openInterestHist')
        self.assertTrue(restarted.snapshot()['data_quota_persisted'])
        self.assertEqual(len(self.calls), 2)

    def test_every_transient_retry_counts_towards_data_budget(self):
        def fail(request, timeout):
            self.calls.append(request.full_url)
            raise urllib.error.URLError('network error with secret text')
        c = self.client(limit=2, store=self.store, opener=fail, retries=5)
        with self.assertRaises(RateLimited):
            c.get('/futures/data/openInterestHist')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(c.snapshot()['data_requests_5m'], 2)
        self.assertEqual(c.snapshot()['api_errors'], 2)
        self.assertEqual(len(json.loads(self.store.get_meta(DATA_META_KEY))), 2)

    def test_429_and_403_are_counted_and_persisted_before_error(self):
        for code in (429, 403):
            with self.subTest(code=code):
                def fail(request, timeout):
                    self.calls.append(request.full_url)
                    raise urllib.error.HTTPError(request.full_url, code, 'limit', {'Retry-After': '180'}, None)
                store = Store(str(Path(self.directory.name) / f'code-{code}.sqlite'))
                store.init()
                c = self.client(store=store, opener=fail)
                with self.assertRaises(RateLimited):
                    c.get('/futures/data/openInterestHist')
                self.assertEqual(c.snapshot()['data_requests_5m'], 1)
                self.assertEqual(len(json.loads(store.get_meta(DATA_META_KEY))), 1)
                restarted = self.client(store=store)
                with self.assertRaises(RateLimited):
                    restarted.get('/futures/data/openInterestHist')

    def test_concurrent_data_reservations_cannot_exceed_limit(self):
        c = self.client(store=self.store)
        gate, results = threading.Barrier(5), []
        def call():
            gate.wait(timeout=2)
            try:
                c.get('/futures/data/openInterestHist')
                results.append('ok')
            except RateLimited:
                results.append('paused')
        workers = [threading.Thread(target=call) for _ in range(5)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
        self.assertCountEqual(results, ['ok'] * 2 + ['paused'] * 3)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(json.loads(self.store.get_meta(DATA_META_KEY))), 2)

    def test_only_data_paths_reserve_independent_quota_and_aggtrades_weight_is_20(self):
        c = self.client()
        c.get('/fapi/v1/aggTrades', symbol='BTCUSDT', limit=1000)
        self.assertEqual(c.snapshot()['used_weight_1m'], 20)
        self.assertEqual(c.snapshot()['data_requests_5m'], 0)
        c.get('/futures/data/openInterestHist')
        self.assertEqual(c.snapshot()['used_weight_1m'], 20)
        self.assertEqual(c.snapshot()['data_requests_5m'], 1)

    def test_expired_metadata_clears_on_restart_and_snapshot(self):
        self.store.set_meta(DATA_META_KEY, json.dumps([self.clock.now - 301, self.clock.now - 300,
                                                     self.clock.now - 1]))
        c = self.client(store=self.store)
        self.assertEqual(c.snapshot()['data_requests_5m'], 1)
        self.clock.now += 300
        self.assertEqual(c.snapshot()['data_requests_5m'], 0)
        self.assertEqual(c.snapshot()['data_reset_at'], 0)

    def test_bad_persisted_counter_pauses_instead_of_resetting_budget(self):
        self.store.set_meta(DATA_META_KEY, '["bad"]')
        c = self.client(store=self.store)
        with self.assertRaises(RateLimited):
            c.get('/futures/data/openInterestHist')
        self.assertEqual(self.calls, [])
        self.assertFalse(c.snapshot()['data_quota_persisted'])
        self.assertEqual(c.snapshot()['pause_until'], self.clock.now + 300)

    def test_persistence_failure_stops_before_sending_data_request(self):
        c = self.client(store=self.store)
        original = self.store.set_meta
        def fail_data(key, value):
            if key == DATA_META_KEY:
                raise OSError('secret filesystem details')
            original(key, value)
        with patch.object(self.store, 'set_meta', side_effect=fail_data), self.assertRaises(RateLimited) as error:
            c.get('/futures/data/openInterestHist')
        self.assertEqual(self.calls, [])
        self.assertNotIn('secret', str(error.exception))
        self.assertFalse(c.snapshot()['data_quota_persisted'])
        self.assertGreater(c.snapshot()['pause_until'], self.clock.now)


if __name__ == '__main__':
    unittest.main()
