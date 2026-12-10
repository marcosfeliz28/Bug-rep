"""Punto de entrada: python -m protoradar  (o python radar.py)."""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import webbrowser

from . import __version__
from .backtest import run_backtest
from .binance import ApiError, BinanceClient, RateLimited
from .config import ROOT, WEB, Config, ConfigError, load_env_file
from .notify import Telegram
from .scanner import Scanner
from .server import STATIC, make_server
from .storage import Store

log = logging.getLogger('radar')


def parse_args(argv):
    p = argparse.ArgumentParser(prog='radar', description='PROTO SHORT RADAR: panel local de solo lectura.')
    p.add_argument('--port', type=int, help='puerto local (por defecto 8765 o PORT)')
    p.add_argument('--open', action='store_true', help='abrir el panel en el navegador al iniciar')
    p.add_argument('--once', action='store_true', help='ejecutar un barrido, imprimir JSON y salir')
    p.add_argument('--check', action='store_true', help='verificar configuración, archivos y base de datos')
    p.add_argument('--backtest', metavar='SIMBOLO', help='backtest técnico con las últimas 1500 velas de 5m')
    p.add_argument('--test-telegram', action='store_true', help='enviar un mensaje de prueba a Telegram')
    p.add_argument('--version', action='version', version=f'PROTO SHORT RADAR {__version__}')
    return p.parse_args(argv)


def self_check(cfg, store):
    problems = [f'Falta el archivo web/{name}' for name, _ in STATIC.values() if not (WEB / name).is_file()]
    try:
        store.init()
        store.set_meta('last_check', 'ok')
    except Exception as e:
        problems.append(f'Base de datos no utilizable ({type(e).__name__}): {cfg.db_path}')
    if sys.version_info < (3, 10):
        problems.append('Se requiere Python 3.10 o superior')
    return problems


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        load_env_file(ROOT / '.env')
        cfg = Config.from_env().with_overrides(port=args.port)
        if not 1024 <= cfg.port <= 65535:
            raise ConfigError('--port fuera de rango (1024 a 65535)')
    except ConfigError as e:
        print(f'Configuración inválida: {e}', file=sys.stderr)
        return 2
    logging.basicConfig(level=cfg.log_level, format='%(asctime)s %(levelname)s %(name)s: %(message)s',
                        datefmt='%H:%M:%S')
    for warning in cfg.warnings:
        log.warning('%s', warning)
    store = Store(cfg.db_path)
    problems = self_check(cfg, store)
    if args.check or problems:
        for problem in problems:
            print('ERROR:', problem, file=sys.stderr)
        if not problems:
            print(f'OK: configuración válida, puerto {cfg.port}, Telegram '
                  f'{"activado" if cfg.telegram_enabled else "desactivado"}, base de datos {cfg.db_path}')
        return 1 if problems else 0

    client = BinanceClient(cfg, store)
    try:
        return run_client(args, cfg, store, client)
    finally:
        client.close()


def run_client(args, cfg, store, client):
    """Comparte un transporte persistente durante toda la ejecución."""
    telegram = Telegram(cfg) if cfg.telegram_enabled else None
    if args.test_telegram:
        ok = bool(telegram) and telegram.send('PROTO RADAR: mensaje de prueba.')
        print('Telegram: enviado' if ok else 'Telegram: no enviado (revise token y chat)')
        return 0 if ok else 1
    scanner = Scanner(cfg, client, store, telegram)
    try:
        if args.backtest:
            symbol = args.backtest.upper()
            if not symbol.isalnum():
                raise ConfigError('símbolo inválido')
            client.sync_time()
            info = client.get('/fapi/v1/exchangeInfo', expect=dict)
            contract = next((x for x in info.get('symbols', []) if x.get('symbol') == symbol
                             and x.get('contractType') == 'PERPETUAL' and x.get('quoteAsset') == 'USDT'), None)
            if contract is None:
                raise ConfigError('El símbolo no es un perpetuo USDT del catálogo')
            tick = next((float(f['tickSize']) for f in contract.get('filters', [])
                         if f.get('filterType') == 'PRICE_FILTER'), None)
            asof_ms = client.now_ms()
            downloaded = client.get('/fapi/v1/klines', expect=list, symbol=symbol, interval='5m', limit=1500)
            # Una vela abierta al pedirla no se transforma en histórica cerrada
            # porque la descarga o el análisis tarden unos segundos.
            klines = Scanner._closed_snapshot(downloaded, asof_ms)
            result = run_backtest(klines, cfg, tick=tick)
            result.update(symbol=symbol, tick=tick, data_asof_ms=asof_ms,
                          excluded_open_candles=len(downloaded) - len(klines))
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.once:
            print(json.dumps(scanner.scan_once(), indent=2, ensure_ascii=False))
            return 0
    except (ApiError, RateLimited, ConfigError) as e:
        print(f'No se pudo completar: {e}', file=sys.stderr)
        return 1

    try:
        server = make_server(cfg, scanner, store)
    except OSError:
        print(f'El puerto {cfg.port} está ocupado. Cierre la otra instancia o use --port.', file=sys.stderr)
        return 1
    stop = threading.Event()
    worker = threading.Thread(target=scanner.run, args=(stop,), name='scanner', daemon=True)
    worker.start()

    def shutdown(*_):
        if not stop.is_set():
            stop.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, shutdown)
    browser_host = '[::1]' if cfg.host == '::1' else '127.0.0.1'
    url = f'http://{browser_host}:{cfg.port}'
    log.info('Panel en %s (Ctrl+C para salir). Solo lectura, solo localhost.', url)
    if args.open:
        threading.Timer(1.0, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        worker.join(timeout=5)
        log.info('Radar detenido.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
