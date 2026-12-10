"""Persistencia de evidencia y compatibilidad de una base de datos v3.0 real."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from protoradar.notify import outcome_message, signal_message
from protoradar.server import csv_cell
from protoradar.storage import SCHEMA_VERSION, Store
from protoradar.tracker import advance
from tests.test_strategy_regressions import NOW, bar


def signal(symbol='T', observed=NOW):
    return dict(symbol=symbol, candle=NOW - 1, observed=observed, live=100.0,
                stop=105.0, targets=[95.0, 90.0, 85.0], cost_pct=0.14,
                rr_target=2, min_net_rr=1.0, selected_net_rr=1.9,
                score=80, status='CONFIRMACION TECNICA', grade='B', reasons=[],
                riskpct=5.0, net_rr=[0.94, 1.9, 2.89])


class StorageEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'radar.sqlite')
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema2_migrates_without_inventing_old_execution_evidence(self):
        with sqlite3.connect(self.path) as db:
            db.executescript('''
                CREATE TABLE signals(symbol TEXT,candle INTEGER,status TEXT,payload TEXT,
                    score REAL,created INTEGER,PRIMARY KEY(symbol,candle,status));
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE outcomes(symbol TEXT,candle INTEGER,entry REAL,stop REAL,risk REAL,
                    opened INTEGER,last_candle INTEGER,closed INTEGER,result TEXT,tp_hit INTEGER,
                    mfe_r REAL,mae_r REAL,score REAL,PRIMARY KEY(symbol,candle));
                PRAGMA user_version=2;
            ''')
            db.execute('INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('OLD', NOW - 1, 100, 105, 5, NOW, NOW + 100, NOW + 100, 'TP3', 3, 3, .2, 80))
            db.execute('INSERT INTO signals VALUES(?,?,?,?,?,?)',
                       ('OLD', NOW - 1, 'VIGILANCIA', json.dumps({'symbol': 'OLD'}), 50, NOW))
        self.store.init()
        self.store.init()
        item = self.store.outcomes()[0]
        self.assertEqual(item['result'], 'TP3')
        self.assertEqual(item['data_quality'], 'legacy_unverified')
        self.assertFalse(item['metric_valid'])
        self.assertIsNone(item['realized_r_tp1'])
        self.assertNotIn('targets', item)
        self.assertEqual(self.store.history()[0]['symbol'], 'OLD')
        stats = self.store.stats()
        self.assertEqual((stats['closed'], stats['metric_eligible'], stats['metric_excluded']), (1, 0, 1))
        self.assertIsNone(stats['expectancy_r_tp1'])
        with self.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], SCHEMA_VERSION)

    def test_target_and_nested_policy_evidence_survive_roundtrip(self):
        self.store.init()
        row = signal()
        self.store.open_outcome(row)
        self.store.open_outcome(row)
        self.assertEqual(self.store.count_open(), 1)
        outcome = self.store.outcomes()[0]
        advance(outcome, [bar(0, l=94), bar(1, h=106)], NOW + 2 * 300000)
        self.store.update_outcome(outcome)
        recovered = self.store.outcomes()[0]
        self.assertEqual(recovered, outcome)
        self.assertEqual(recovered['targets'], [95, 90, 85])
        self.assertAlmostEqual(recovered['policy_results']['tp1']['net_r'], .972)
        self.assertEqual(self.store.count_open(), 0)

    def test_stats_use_expiry_close_and_exclude_missing_coverage(self):
        self.store.init()
        for name, candles in [('FULL', [bar(i) for i in range(12)]),
                              ('GAP', [bar(4, l=80)])]:
            self.store.open_outcome(signal(name))
            o = next(x for x in self.store.outcomes() if x['symbol'] == name)
            # GAP representa evidencia declarada irrecuperable. Un simple
            # retraso de descarga ya no cierra ni entra en métricas de cierres.
            advance(o, candles, NOW + 3600000, track_hours=1, finalize_missing=name == 'GAP')
            self.store.update_outcome(o)
        stats = self.store.stats()
        self.assertEqual((stats['metric_eligible'], stats['metric_excluded']), (1, 1))
        self.assertEqual(stats['excluded_quality'], {'gap': 1})
        self.assertAlmostEqual(stats['expectancy_r_tp1'], .172)
        self.assertEqual(stats['net_sample_tp1'], 1)

    def test_pending_keyset_and_future_schema_guard(self):
        self.store.init()
        for name in ('A', 'B', 'C'):
            self.store.open_outcome(signal(name))
        first = self.store.pending_batch(limit=2)
        cursor = tuple(first[-1][k] for k in ('opened', 'symbol', 'candle'))
        self.assertEqual([x['symbol'] for x in first], ['A', 'B'])
        self.assertEqual([x['symbol'] for x in self.store.pending_batch(cursor)], ['C'])
        with self.store.connect() as db:
            db.execute('PRAGMA user_version=999')
        with self.assertRaises(ValueError):
            self.store.init()
        with self.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 999)


class NotificationEvidenceTests(unittest.TestCase):
    def test_fullwidth_formula_prefix_is_neutralized(self):
        for value in ('＝1+1', '  ＠SUM(1)', '＋1+1', '\t＝1+1'):
            with self.subTest(value=value):
                self.assertTrue(csv_cell(value).startswith("'"))

    def test_partial_scan_alert_is_identified_before_levels(self):
        message = signal_message(signal(), scan_complete=False)
        self.assertTrue(message.startswith('OBSERVACIÓN GUARDADA EN BARRIDO PARCIAL'))
        self.assertIn('Filtro neto aplicado a TP2', message)

    def test_incomplete_tracking_does_not_advertise_excursions_as_measured(self):
        message = outcome_message(dict(symbol='T', result='DATOS_INCOMPLETOS',
                                       metric_valid=False, data_quality='gap', mfe_r=99, mae_r=0))
        self.assertIn('Excluido', message)
        self.assertNotIn('99', message)
        message = outcome_message(dict(symbol='T', result='STOP', metric_valid=True,
                                       ambiguous=True, mfe_r=0, mae_r=1))
        self.assertIn('stop primero', message)


if __name__ == '__main__':
    unittest.main()
