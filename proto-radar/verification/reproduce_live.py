"""Verificación pública acotada. No usa credenciales ni envía Telegram u órdenes.

Ejecutar desde el paquete: python verification/reproduce_live.py
Produce evidencia de un barrido y de un seguimiento hipotético sobre mercado
real; el segundo NO es una confirmación generada por la estrategia.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from protoradar import __version__
from protoradar.binance import BinanceClient, RateLimited, ApiError
from protoradar.config import Config
from protoradar.scanner import Scanner
from protoradar.storage import Store

STEP = 300_000


def utc():
    return datetime.now(timezone.utc).isoformat()


def write(name, payload):
    (ROOT / 'verification' / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def main():
    with tempfile.TemporaryDirectory(prefix='radar-live-verification-') as folder:
        cfg = Config(db_path=str(Path(folder) / 'scan.sqlite'), retries=0,
                     telegram_token='', telegram_chat='', track_max=10)
        store = Store(cfg.db_path)
        store.init()
        client = BinanceClient(cfg, store)
        trace = []
        original = client.get

        def counted(path, expect=None, **params):
            if len(trace) >= 125:
                raise ApiError('Límite de verificación alcanzado')
            started = time.monotonic()
            item = dict(path=path, params=params, started_utc=utc())
            trace.append(item)
            try:
                result = original(path, expect=expect, **params)
                item['ok'] = True
                return result
            except Exception as error:
                item.update(ok=False, error_type=type(error).__name__)
                raise
            finally:
                item['elapsed_ms'] = round((time.monotonic() - started) * 1000, 3)

        client.get = counted
        try:
            scanner = Scanner(cfg, client, store)
            scan = dict(version=__version__, started_utc=utc(), kind='public_live_scan',
                        configuration=dict(hot_count=cfg.hot_count, rebound_count=cfg.rebound_count,
                                           rotate_count=cfg.rotate_count, track_max=cfg.track_max,
                                           retries=cfg.retries, telegram=False))
            try:
                scanner.scan_once()
            except (ApiError, RateLimited) as error:
                scan.update(error_type=type(error).__name__, error=str(error))
            scan.update(completed_utc=utc(), state=scanner.snapshot(), stats=store.stats(),
                        requests=list(trace), network=client.snapshot())
            write('live-scan-v32.json', scan)
            print(json.dumps(dict(stage='scan', status=scan['state']['status'],
                                  scanned=scan['state']['scanned'], results=len(scan['state']['rows']),
                                  scan_ms=scan['state']['scan_ms'], requests=len(trace)), ensure_ascii=False), flush=True)
            if scan.get('error') or client.snapshot()['pause_until'] > client.clock():
                return 1

            # Ensayo separado: niveles construidos para evaluar cobertura y
            # vencimiento con datos públicos reales, no rentabilidad de la señal.
            isolated = Store(str(Path(folder) / 'constructed-tracker.sqlite'))
            isolated.init()
            tracking_cfg = cfg.with_overrides(track_hours=1, track_max=4)
            harness = Scanner(tracking_cfg, client, isolated)
            asof = client.now_ms()
            opened = (asof // STEP) * STEP - 13 * STEP + 277_123
            end = (opened // STEP + 1) * STEP - 1
            first = client.get('/fapi/v1/aggTrades', expect=list, symbol='BTCUSDT',
                               startTime=opened, endTime=end, limit=1)
            if not first:
                raise ApiError('No hubo operaciones en la ventana de ensayo')
            entry = float(first[0]['p'])
            row = dict(symbol='BTCUSDT', candle=opened // STEP * STEP - 1,
                       observed=opened, live=entry, stop=entry * 1.30,
                       targets=[entry * .70, entry * .40, entry * .10], score=0,
                       cost_pct=tracking_cfg.cost_pct, rr_target=2, track_hours=1)
            isolated.open_outcome(row)
            passes = []
            for _ in range(4):
                count = harness.track({}, asof)
                passes.append(dict(harness.tracking_metrics, remaining_open=count))
                if count == 0 or client.snapshot()['pause_until'] > client.clock():
                    break
            outcome = isolated.outcomes()[0]
            evidence = dict(version=__version__, completed_utc=utc(),
                            kind='constructed_setup_using_real_public_market_data',
                            strategy_signal=False, real_order=False, real_profit=False,
                            interpretation='Comprueba cobertura desde un milisegundo dentro de vela y vencimiento. No mide ventaja de estrategia.',
                            input=row, data_cutoff_ms=asof, passes=passes, outcome=outcome,
                            stats=isolated.stats(), requests=trace[len(scan['requests']):],
                            network=client.snapshot())
            write('live-tracker-v32.json', evidence)
            print(json.dumps(dict(stage='constructed_tracker', closed=outcome['closed'],
                                  quality=outcome['data_quality'], metric_eligible=evidence['stats']['metric_eligible'],
                                  extra_requests=len(evidence['requests']), strategy_signal=False), ensure_ascii=False), flush=True)
            return 0 if outcome.get('metric_valid') and outcome.get('closed') is not None else 1
        except (ApiError, RateLimited) as error:
            write('live-verification-error-v32.json', dict(at_utc=utc(), error_type=type(error).__name__,
                  error=str(error), network=client.snapshot()))
            print(f'Verificación interrumpida: {type(error).__name__}', flush=True)
            return 1
        finally:
            client.close()


if __name__ == '__main__':
    raise SystemExit(main())
