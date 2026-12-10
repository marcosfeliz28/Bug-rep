"""Persistencia SQLite: señales, seguimiento de resultados y metadatos, con migraciones."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager

SCHEMA_VERSION = 2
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
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO outcomes(symbol,candle,entry,stop,risk,opened,last_candle,score) '
                       'VALUES(?,?,?,?,?,?,?,?)',
                       (row['symbol'], row['candle'], row['live'], row['stop'], row['stop'] - row['live'],
                        row['observed'], row['candle'], row['score']))

    def outcomes(self, only_open=False, limit=500):
        sql = 'SELECT * FROM outcomes' + (' WHERE closed IS NULL' if only_open else '') + ' ORDER BY opened DESC LIMIT ?'
        with self.connect() as db:
            return [dict(r) for r in db.execute(sql, (limit,))]

    def update_outcome(self, o):
        with self.connect() as db:
            db.execute('UPDATE outcomes SET last_candle=?,closed=?,result=?,tp_hit=?,mfe_r=?,mae_r=? '
                       'WHERE symbol=? AND candle=?',
                       (o['last_candle'], o['closed'], o['result'], o['tp_hit'], o['mfe_r'], o['mae_r'],
                        o['symbol'], o['candle']))

    def stats(self):
        """Resumen de resultados cerrados. Muestra pequeña: no es evidencia de rentabilidad."""
        closed = [o for o in self.outcomes(limit=5000) if o['closed']]
        n = len(closed)
        out = dict(closed=n, open=len(self.outcomes(only_open=True)), results={}, tp1_rate=None,
                   stop_first_rate=None, avg_mfe_r=None, avg_mae_r=None)
        if n:
            for o in closed:
                out['results'][o['result']] = out['results'].get(o['result'], 0) + 1
            out['tp1_rate'] = round(100 * sum(o['tp_hit'] >= 1 for o in closed) / n, 1)
            out['stop_first_rate'] = round(100 * sum(o['result'] == 'STOP' for o in closed) / n, 1)
            out['avg_mfe_r'] = round(sum(o['mfe_r'] for o in closed) / n, 2)
            out['avg_mae_r'] = round(sum(o['mae_r'] for o in closed) / n, 2)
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
