"""Persistencia SQLite: señales, seguimiento de resultados y metadatos, con migraciones."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager

SCHEMA_VERSION = 3
OUTCOME_FIELDS = ('symbol', 'candle', 'entry', 'stop', 'risk', 'opened', 'last_candle',
                  'closed', 'result', 'tp_hit', 'mfe_r', 'mae_r', 'score')


class Store:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def init(self):
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError('Base de datos de una versión más reciente; no se modifica')
            db.execute('CREATE TABLE IF NOT EXISTS signals(symbol TEXT,candle INTEGER,status TEXT,payload TEXT,'
                       'PRIMARY KEY(symbol,candle,status))')
            db.execute('CREATE INDEX IF NOT EXISTS idx_signals_candle ON signals(candle DESC)')
            if version < 2:  # v1 era la tabla original de la versión 2.0
                columns = {r[1] for r in db.execute('PRAGMA table_info(signals)')}
                if 'score' not in columns:
                    db.execute('ALTER TABLE signals ADD COLUMN score REAL')
                    db.execute('ALTER TABLE signals ADD COLUMN created INTEGER')
                    for rowid, payload in db.execute('SELECT rowid,payload FROM signals').fetchall():
                        try:
                            data = json.loads(payload)
                            db.execute('UPDATE signals SET score=?,created=? WHERE rowid=?',
                                       (data.get('score'), data.get('observed'), rowid))
                        except (ValueError, AttributeError):
                            pass
                db.execute('CREATE INDEX IF NOT EXISTS idx_signals_symbol ON signals(symbol,candle DESC)')
                db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)')
                db.execute('CREATE TABLE IF NOT EXISTS outcomes(symbol TEXT,candle INTEGER,entry REAL,stop REAL,'
                           'risk REAL,opened INTEGER,last_candle INTEGER,closed INTEGER,result TEXT,'
                           'tp_hit INTEGER DEFAULT 0,mfe_r REAL DEFAULT 0,mae_r REAL DEFAULT 0,score REAL,'
                           'PRIMARY KEY(symbol,candle))')
                db.execute('CREATE INDEX IF NOT EXISTS idx_outcomes_open ON outcomes(closed)')
            # El esquema 3 conserva las columnas/indexes anteriores y añade la
            # evidencia del seguimiento. No inventa cierres para registros v3.0.
            columns = {r[1] for r in db.execute('PRAGMA table_info(outcomes)')}
            if 'payload' not in columns:
                db.execute('ALTER TABLE outcomes ADD COLUMN payload TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS idx_outcomes_opened ON outcomes(opened DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS idx_outcomes_pending ON outcomes(closed,opened,symbol,candle)')
            db.execute('CREATE INDEX IF NOT EXISTS idx_outcomes_symbol_open '
                       'ON outcomes(symbol) WHERE closed IS NULL')
            db.execute('CREATE INDEX IF NOT EXISTS idx_outcomes_timeline ON outcomes(opened,symbol,candle)')
            db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')

    # --- metadatos --------------------------------------------------------
    def get_meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key, value):
        with self.connect() as db:
            db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, str(value)))

    # --- señales ----------------------------------------------------------
    def save_signals(self, rows, retention_days=30):
        """Guarda señales nuevas y purga las antiguas. Devuelve las que no existían."""
        fresh = []
        cutoff = int((time.time() - retention_days * 86400) * 1000)
        with self.connect() as db:
            db.execute('DELETE FROM signals WHERE candle<?', (cutoff,))
            db.execute('DELETE FROM outcomes WHERE closed IS NOT NULL AND opened<?', (cutoff,))
            for r in rows:
                cur = db.execute('INSERT OR IGNORE INTO signals(symbol,candle,status,payload,score,created) '
                                 'VALUES(?,?,?,?,?,?)',
                                 (r['symbol'], r['candle'], r['status'], json.dumps(r), r['score'], r['observed']))
                if cur.rowcount:
                    fresh.append(r)
        return fresh

    def history(self, symbol=None, status=None, since=None, min_score=None, limit=200, offset=0):
        where, args = [], []
        for clause, value in (('symbol LIKE ?', f'%{symbol}%' if symbol else None), ('status=?', status),
                              ('candle>=?', since), ('score>=?', min_score)):
            if value is not None:
                where.append(clause)
                args.append(value)
        sql = 'SELECT payload FROM signals' + (' WHERE ' + ' AND '.join(where) if where else '')
        sql += ' ORDER BY candle DESC LIMIT ? OFFSET ?'
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute(sql, (*args, limit, offset))]

    # --- seguimiento ------------------------------------------------------
    def open_outcome(self, row):
        """Abre como máximo un seguimiento por símbolo, también entre procesos.

        El historial de señales se guarda por separado. BEGIN IMMEDIATE hace
        atómica la comprobación y la inserción sin borrar solapamientos antiguos.
        Devuelve True únicamente cuando se ha insertado el seguimiento.
        """
        from .tracker import new_outcome
        o = new_outcome(row)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM outcomes WHERE symbol=? AND closed IS NULL LIMIT 1',
                          (o['symbol'],)).fetchone():
                return False
            fields = ','.join(OUTCOME_FIELDS) + ',payload'
            values = [o.get(field) for field in OUTCOME_FIELDS]
            cur = db.execute(f'INSERT OR IGNORE INTO outcomes({fields}) VALUES({",".join("?" for _ in range(len(values) + 1))})',
                             (*values, json.dumps(o, allow_nan=False)))
            return bool(cur.rowcount)

    @staticmethod
    def _outcome(row):
        base = dict(row)
        payload = base.pop('payload', None)
        try:
            data = json.loads(payload) if payload else {}
            if not isinstance(data, dict):
                data = {}
        except (ValueError, TypeError):
            data = {}
        data.update(base)  # las columnas consultables son la autoridad
        if not payload or not data.get('outcome_version'):
            data.update(outcome_version=1, metric_valid=False,
                        data_quality='legacy_unverified', realized_r_tp1=None)
        return data

    def outcomes(self, only_open=False, limit=500):
        sql = 'SELECT * FROM outcomes' + (' WHERE closed IS NULL' if only_open else '') + ' ORDER BY opened DESC LIMIT ?'
        with self.connect() as db:
            return [self._outcome(r) for r in db.execute(sql, (limit,))]

    def count_open(self):
        with self.connect() as db:
            return db.execute('SELECT COUNT(*) FROM outcomes WHERE closed IS NULL').fetchone()[0]

    def pending_batch(self, after=None, limit=500):
        """Página estable de pendientes para el cursor de seguimiento, del más antiguo."""
        sql = 'SELECT * FROM outcomes WHERE closed IS NULL'
        args = []
        if after is not None:
            sql += ' AND (opened,symbol,candle) > (?,?,?)'
            args.extend(after)
        sql += ' ORDER BY opened,symbol,candle LIMIT ?'
        with self.connect() as db:
            return [self._outcome(r) for r in db.execute(sql, (*args, limit))]

    def update_outcome(self, o):
        with self.connect() as db:
            db.execute('UPDATE outcomes SET last_candle=?,closed=?,result=?,tp_hit=?,mfe_r=?,mae_r=?,payload=? '
                       'WHERE symbol=? AND candle=?',
                       (o['last_candle'], o['closed'], o['result'], o['tp_hit'], o['mfe_r'], o['mae_r'],
                        json.dumps(o, allow_nan=False), o['symbol'], o['candle']))

    def stats(self):
        """Separa observaciones descriptivas de rendimientos con trazabilidad.

        La primera entrada por símbolo prevalece hasta su cierre, inclusive,
        aunque carezca de métricas. Las filas heredadas solapadas se conservan
        pero no aumentan la muestra elegible. Sigue sin ser una cartera real.
        """
        with self.connect() as db:
            counts = db.execute('SELECT COUNT(*),SUM(closed IS NULL) FROM outcomes').fetchone()
            rows = db.execute('SELECT * FROM outcomes WHERE closed IS NOT NULL '
                              'ORDER BY opened DESC,symbol DESC,candle DESC LIMIT 5000').fetchall()
            sample_keys = {(r['symbol'], r['candle']) for r in rows}
            overlaps, occupied_until = set(), {}
            # Solo cuatro columnas; el índice de opened evita ordenar payloads.
            # Recorrer también el prefijo retenido evita admitir un solapamiento
            # por el mero hecho de que su primera entrada salió del límite 5000.
            for r in db.execute('SELECT symbol,candle,opened,closed FROM outcomes '
                                'ORDER BY opened,symbol,candle'):
                key = (r['symbol'], r['candle'])
                end = occupied_until.get(r['symbol'])
                if end is not None and r['opened'] <= end:
                    if key in sample_keys:
                        overlaps.add(key)
                    continue
                occupied_until[r['symbol']] = (float('inf') if r['closed'] is None
                                                else max(r['closed'], r['opened']))
        closed = [self._outcome(row) for row in rows]
        n = len(closed)
        valid = [o for o in closed if o.get('metric_valid') is True and not o.get('coverage_pending')
                 and (o['symbol'], o['candle']) not in overlaps]
        excluded = {}
        for o in closed:
            if (o['symbol'], o['candle']) in overlaps:
                reason = 'overlap'
                excluded[reason] = excluded.get(reason, 0) + 1
            elif not o.get('metric_valid') or o.get('coverage_pending'):
                reason = (o.get('coverage_status') if o.get('coverage_pending') else o.get('data_quality')) or 'unknown'
                excluded[reason] = excluded.get(reason, 0) + 1
        out = dict(closed=n, open=int(counts[1] or 0), results={}, tp1_rate=None,
                   stop_first_rate=None, avg_mfe_r=None, avg_mae_r=None,
                   metric_eligible=len(valid), metric_excluded=n - len(valid),
                   overlap_excluded=len(overlaps),
                   excluded_quality=excluded, ambiguous=sum(bool(o.get('ambiguous')) for o in closed),
                   expectancy_r_tp1=None, net_sample_tp1=0, profit_factor_tp1=None,
                   closed_total=int(counts[0] or 0) - int(counts[1] or 0), sample_limit=5000,
                   policy='Salida completa en TP1 o stop; expiración al cierre documentado',
                   overlap_policy='Primera entrada por símbolo hasta su cierre inclusive; evidencia heredada preservada',
                   note=('Estadística de resultados modelados, sin ejecución real. Solapamientos por símbolo '
                         'excluidos; pueden persistir correlaciones entre símbolos. Últimos 5000 cierres '
                         'de la base retenida; las purgas limitan la historia observable.'))
        if n:
            for o in closed:
                out['results'][o['result']] = out['results'].get(o['result'], 0) + 1
        if valid:
            m = len(valid)
            out['tp1_rate'] = round(100 * sum(o['tp_hit'] >= 1 for o in valid) / m, 1)
            out['stop_first_rate'] = round(100 * sum(o['result'] == 'STOP' for o in valid) / m, 1)
            out['avg_mfe_r'] = round(sum(o['mfe_r'] for o in valid) / m, 3)
            out['avg_mae_r'] = round(sum(o['mae_r'] for o in valid) / m, 3)
            returns = [o['realized_r_tp1'] for o in valid
                       if isinstance(o.get('realized_r_tp1'), (int, float))
                       and math.isfinite(o['realized_r_tp1'])]
            if returns:
                out['net_sample_tp1'] = len(returns)
                out['expectancy_r_tp1'] = round(sum(returns) / len(returns), 4)
                loss = -sum(x for x in returns if x < 0)
                if loss:
                    out['profit_factor_tp1'] = round(sum(x for x in returns if x > 0) / loss, 4)
        return out

    def optimize(self):
        with self.connect() as db:
            db.execute('PRAGMA optimize')
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def healthy(self):
        try:
            with self.connect() as db:
                db.execute('SELECT 1 FROM signals LIMIT 1').fetchall()
            return True
        except sqlite3.Error:
            return False
