"""Servidor HTTP local de solo lectura: panel estático y API JSON."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .analysis import BLOCKED, CONFIRMED, WATCH
from .config import WEB

log = logging.getLogger('radar.http')
STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/favicon.svg': ('favicon.svg', 'image/svg+xml'),
}
SECURITY_HEADERS = {
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
    'Cross-Origin-Resource-Policy': 'same-origin',
    'Cross-Origin-Opener-Policy': 'same-origin',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()',
}
CSV_COLUMNS = ('symbol', 'status', 'score', 'grade', 'candle', 'live', 'stop', 'riskpct', 'day', 'h1', 'h4',
               'rsi', 'rvol', 'pull', 'funding', 'oi', 'spread', 'taker')


class BadRequest(ValueError):
    pass


def _int(query, name, default, low, high):
    raw = query.get(name, [None])[0]
    if raw is None or raw == '':
        return default
    try:
        value = int(raw)
    except ValueError:
        raise BadRequest(f'{name} inválido') from None
    if not low <= value <= high:
        raise BadRequest(f'{name} fuera de rango')
    return value


def csv_cell(value):
    """Neutraliza fórmulas al abrir el CSV en una hoja de cálculo."""
    text = '' if value is None else str(value)
    return "'" + text if text[:1] in ('=', '+', '-', '@') and not _is_number(text) else text


def _is_number(text):
    try:
        float(text)
        return True
    except ValueError:
        return False


def history_filters(query):
    status = query.get('status', [''])[0]
    if status and status not in (CONFIRMED, WATCH, BLOCKED):
        raise BadRequest('status inválido')
    symbol = query.get('symbol', [''])[0].upper()[:20]
    if symbol and not symbol.isalnum():
        raise BadRequest('symbol inválido')
    return dict(symbol=symbol or None, status=status or None,
                since=_int(query, 'since', None, 0, 10 ** 14),
                min_score=_int(query, 'min_score', None, 0, 100))


def make_handler(scanner, store, port):
    allowed_hosts = {f'{h}:{port}' for h in ('127.0.0.1', 'localhost', '[::1]')}
    if port == 80:
        allowed_hosts |= {'127.0.0.1', 'localhost', '[::1]'}
    static_cache = {}

    def static(path):
        name, mime = STATIC[path]
        file = WEB / name
        mtime = file.stat().st_mtime_ns
        cached = static_cache.get(path)
        if not cached or cached[0] != mtime:
            data = file.read_bytes()
            cached = (mtime, data, '"' + hashlib.sha256(data).hexdigest()[:16] + '"')
            static_cache[path] = cached
        return cached[1], mime, cached[2]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = 'ProtoRadar'
        sys_version = ''
        timeout = 15  # corta clientes lentos en lugar de retener hilos

        def log_message(self, fmt, *args):
            log.debug('%s %s', self.address_string(), fmt % args)

        def reply(self, code, data, mime='application/json', etag=None, extra=None):
            if etag and self.headers.get('If-None-Match') == etag:
                code, data = 304, b''
            self.send_response(code)
            if code != 304:
                self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache' if etag else 'no-store')
            if etag:
                self.send_header('ETag', etag)
            for key, value in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)

        def error(self, code, message, extra=None):
            self.reply(code, json.dumps({'error': message}).encode(), extra=extra)

        def route(self):
            # Anti DNS-rebinding: solo se atienden peticiones dirigidas a localhost.
            if self.headers.get('Host', '').lower() not in allowed_hosts:
                return self.error(403, 'Host no permitido')
            url = urllib.parse.urlparse(self.path)
            path, query = url.path, urllib.parse.parse_qs(url.query)
            if path in STATIC:
                return self.reply(200, *static(path))
            if path == '/api/state':
                state = scanner.snapshot()
                return self.reply(200, json.dumps(state).encode(), etag=f'"s{state["started"]:.0f}-{state["version"]}"')
            if path == '/health':
                s = scanner.snapshot()
                age = None if s['updated'] is None else round(time.time() - s['updated'], 1)
                ok = store.healthy() and age is not None and age < 3 * s['interval'] + 60
                body = dict(ok=ok, status=s['status'], age_seconds=age, version=__version__, db=store.healthy(),
                            used_weight_1m=s.get('used_weight_1m'), pause_until=s.get('pause_until'),
                            api_requests=s.get('api_requests'), api_errors=s.get('api_errors'),
                            uptime_seconds=round(time.time() - s['started']))
                return self.reply(200 if ok else 503, json.dumps(body).encode())
            if path == '/api/history':
                rows = store.history(limit=_int(query, 'limit', 100, 1, 500),
                                     offset=_int(query, 'offset', 0, 0, 10 ** 6), **history_filters(query))
                return self.reply(200, json.dumps(rows).encode())
            if path == '/api/history.csv':
                out = io.StringIO()
                writer = csv.writer(out)
                writer.writerow(CSV_COLUMNS + ('reasons', 'blocks', 'targets'))
                for r in store.history(limit=5000, **history_filters(query)):
                    writer.writerow([csv_cell(r.get(c)) for c in CSV_COLUMNS]
                                    + [csv_cell(' | '.join(map(str, r.get(c) or []))) for c in ('reasons', 'blocks', 'targets')])
                return self.reply(200, out.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8',
                                  extra={'Content-Disposition': 'attachment; filename="proto-radar-historial.csv"'})
            if path == '/api/stats':
                return self.reply(200, json.dumps(store.stats()).encode())
            if path == '/api/outcomes':
                return self.reply(200, json.dumps(store.outcomes(limit=_int(query, 'limit', 100, 1, 500))).encode())
            return self.error(404, 'No encontrado')

        def do_GET(self):
            try:
                self.route()
            except BadRequest as e:
                self.error(400, str(e))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                log.exception('Error atendiendo %s', self.path.split('?')[0])
                try:
                    self.error(500, 'Error interno')
                except OSError:
                    pass

        do_HEAD = do_GET

        def refuse(self):
            self.error(405, 'Solo lectura: método no permitido', extra={'Allow': 'GET, HEAD', 'Connection': 'close'})
            self.close_connection = True

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = refuse

    return Handler


def make_server(cfg, scanner, store):
    server = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(scanner, store, cfg.port))
    server.daemon_threads = True
    if cfg.port == 0:  # puerto efímero (pruebas): reconstruir la lista de Host permitidos
        server.RequestHandlerClass = make_handler(scanner, store, server.server_port)
    return server
