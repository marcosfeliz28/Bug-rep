"""Regresiones del contrato HTTP y del comportamiento JS; no son pruebas visuales."""
import http.client
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.test_infra_regressions import local_server


class MarketClockHTTPTests(unittest.TestCase):
    def test_304_refreshes_clock_without_mutating_etag_body(self):
        with local_server() as (server, scanner, _):
            scanner.state['server_now_ms'] = 1800000000000
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request('GET', '/api/state')
                first = connection.getresponse()
                etag = first.getheader('ETag')
                self.assertEqual(first.status, 200)
                self.assertEqual(first.getheader('X-Radar-Market-Time-Ms'), '1800000000000')
                body = json.loads(first.read())
                self.assertNotIn('server_now_ms', body)
                scanner.state['server_now_ms'] += 5000
                connection.request('GET', '/api/state', headers={'If-None-Match': etag})
                cached = connection.getresponse()
                self.assertEqual(cached.status, 304)
                self.assertEqual(cached.getheader('ETag'), etag)
                self.assertEqual(cached.getheader('X-Radar-Market-Time-Ms'), '1800000005000')
                self.assertIsNone(cached.getheader('Content-Length'))
                self.assertEqual(cached.read(), b'')
                connection.request('GET', '/api/state')
                latest = connection.getresponse()
                self.assertEqual(json.loads(latest.read()), body)
            finally:
                connection.close()

    def test_health_exposes_independent_data_quota(self):
        with local_server() as (server, scanner, _):
            scanner.state.update(data_requests_5m=14, data_limit_5m=700, data_window_seconds=300)
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request('GET', '/health')
                response = connection.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, 200)
                self.assertEqual((body['data_requests_5m'], body['data_limit_5m'], body['data_window_seconds']),
                                 (14, 700, 300))
            finally:
                connection.close()


class FrontendBehaviorTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node no disponible; comportamiento JS no ejecutado')
    def test_clock_row_readiness_and_unverified_metrics(self):
        result = subprocess.run(['node', str(Path(__file__).with_name('frontend_v32.js'))],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
