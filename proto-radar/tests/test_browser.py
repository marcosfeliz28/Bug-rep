"""Pruebas opcionales en Chromium real. Runtime del radar: biblioteca estándar.

Para ejecutar estas pruebas: Playwright Python y Chromium instalados;
si faltan, unittest informa SKIP, no un falso PASS.
"""
import copy
import importlib.util
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from protoradar.binance import BinanceClient
from protoradar.config import Config
from protoradar.scanner import Scanner
from protoradar.server import make_server
from protoradar.storage import Store
from tests import fake_binance

CHROMIUM = os.environ.get('RADAR_TEST_CHROMIUM') or shutil.which('chromium')
HAS_PLAYWRIGHT = importlib.util.find_spec('playwright') is not None


def chromium_available():
    if not (CHROMIUM and HAS_PLAYWRIGHT):
        return False
    try:
        probe = subprocess.run([CHROMIUM, '--version'], capture_output=True, timeout=10)
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@unittest.skipUnless(chromium_available(), 'Pruebas visuales NO EJECUTADAS: falta un Chromium funcional o Playwright')
class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Store(str(Path(cls.tmp.name) / 'browser.sqlite'))
        cls.store.init()
        cls.fake = fake_binance.make()
        cls.fake_thread = threading.Thread(target=cls.fake.serve_forever, daemon=True)
        cls.fake_thread.start()
        cfg = Config(port=0, request_gap_ms=0, retries=0,
                     api_base=f'http://127.0.0.1:{cls.fake.server_port}')
        cls.scanner = Scanner(cfg, BinanceClient(cfg, cls.store), cls.store)
        cls.scanner.scan_once()
        cls.original = copy.deepcopy(cls.scanner.snapshot())
        cls.server = make_server(cfg, cls.scanner, cls.store)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
        cls.play = sync_playwright().start()
        cls.browser = cls.play.chromium.launch(executable_path=CHROMIUM, headless=True,
                                               args=['--no-sandbox', '--disable-dev-shm-usage'])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.play.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.fake.shutdown()
        cls.fake.server_close()
        cls.fake_thread.join()
        cls.scanner.client.close()
        cls.tmp.cleanup()

    def setUp(self):
        with self.scanner.lock:
            self.scanner.state = copy.deepcopy(self.original)
        self.context = self.browser.new_context(viewport={'width': 1365, 'height': 900})
        self.page = self.context.new_page()
        self.errors = []
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))
        self.page.on('console', lambda msg: self.errors.append(msg.text) if msg.type == 'error' else None)
        self.page.goto(self.base)
        self.page.wait_for_function("document.querySelectorAll('#rows article h2').length === 4")

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def test_desktop_filters_risk_policy_and_mobile_layout(self):
        self.assertIn('DEMOSTRACIÓN', self.page.locator('#banner').inner_text())
        self.page.locator('#q').fill('  PUMP  ')
        self.page.wait_for_function("document.querySelectorAll('#rows article h2').length === 1")
        self.page.locator('#risk').fill('20')
        self.page.locator('#lev').fill('5')
        self.page.wait_for_function("document.querySelector('.calc') !== null")
        self.assertIn('20.00 USD', self.page.locator('.calc').inner_text())
        self.assertIn('Liquidación no calculada', self.page.locator('.calc').inner_text())
        self.assertIn('Filtro de beneficio/riesgo: TP2', self.page.locator('#rows').inner_text())
        self.assertEqual(self.page.evaluate('fmt(102450)'), '102450')
        self.assertEqual(self.page.evaluate('usd(102450)'), '102,450.00')
        self.page.set_viewport_size({'width': 390, 'height': 844})
        self.assertTrue(self.page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'))
        self.page.locator('#helpBtn').click()
        self.assertTrue(self.page.locator('#help').is_visible())
        self.page.locator('#helpClose').click()

    def test_payloads_are_text_not_executable_nodes(self):
        attack = '<img src=x onerror="window.__xss=1">'
        row = copy.deepcopy(self.original['rows'][0])
        row.update(symbol=attack, reasons=[attack], status=attack, blocks=[attack])
        self.scanner._publish(rows=[row], status=attack)
        self.page.reload()
        self.page.wait_for_function("document.querySelector('#rows').textContent.includes('<img')")
        self.assertEqual(self.page.locator('#rows img').count(), 0)
        self.assertIsNone(self.page.evaluate('window.__xss'))
        self.assertIn(attack, self.page.locator('#health').inner_text())

    def test_history_stays_static_while_live_kpi_updates(self):
        self.page.locator('[data-view=history]').click()
        self.page.wait_for_function("document.querySelectorAll('#rows article h2').length === 4")
        self.page.evaluate("document.querySelector('#rows article').dataset.reviewSentinel='kept'")
        self.scanner._publish(rows=[], scanned=6)
        self.page.evaluate('poll()')
        self.page.wait_for_function("document.querySelector('#health').textContent.includes('Resultados 0')")
        self.assertEqual(self.page.locator('#rows article').first.get_attribute('data-review-sentinel'), 'kept')
        self.assertEqual(self.page.locator('#rows article h2').count(), 4)
        self.page.locator('[data-view=tracking]').click()
        self.page.wait_for_function("document.querySelector('#stats').textContent.includes('Datos completos')")

    def test_partial_scan_keeps_rows_but_disables_copy(self):
        self.scanner._publish(status='Parcial (pausa API)', partial=True)
        self.page.evaluate('poll()')
        self.page.wait_for_function("document.querySelector('#health').textContent.includes('Parcial (pausa API)')")
        self.assertEqual(self.page.locator('#rows article h2').count(), 4)
        buttons = self.page.locator('.copy-setup')
        self.assertGreater(buttons.count(), 0)
        for i in range(buttons.count()):
            self.assertTrue(buttons.nth(i).is_disabled())
        self.assertTrue(self.page.locator('body').evaluate("n => n.classList.contains('stale')"))

    def test_unrelated_symbol_error_preserves_healthy_copy_and_notifications(self):
        self.scanner._publish(status='Parcial', partial=True, errors=1, last_error='OTROUSDT: error simulado')
        self.page.evaluate('poll()')
        self.page.wait_for_function("document.querySelector('#health').textContent.includes('Parcial')")
        buttons = self.page.locator('.copy-setup')
        self.assertGreater(buttons.count(), 0)
        self.assertTrue(any(buttons.nth(i).is_enabled() for i in range(buttons.count())))
        self.assertFalse(self.page.locator('body').evaluate("n => n.classList.contains('stale')"))

    def test_browser_clock_drift_does_not_disable_fresh_rows(self):
        self.page.evaluate('window.originalDateNow=Date.now; Date.now=()=>window.originalDateNow()-3600000; poll()')
        self.page.wait_for_function("document.querySelectorAll('.copy-setup:not(:disabled)').length > 0")
        self.assertFalse(self.page.locator('body').evaluate("n => n.classList.contains('stale')"))

    def test_unverified_tracking_excursions_are_not_displayed_as_zero(self):
        self.page.evaluate("""outcomes=[{symbol:'TESTUSDT',opened:1800000000000,entry:100,stop:105,
            metric_valid:false,coverage_pending:true,data_quality:'pending_initial',mfe_r:0,mae_r:0}];
            stats={}; settings.view='tracking'; render();""")
        self.assertIn('Esperando operaciones del tramo inicial', self.page.locator('#stats').inner_text())
        self.assertNotIn('0.00R', self.page.locator('#stats').inner_text())


if __name__ == '__main__':
    unittest.main()
