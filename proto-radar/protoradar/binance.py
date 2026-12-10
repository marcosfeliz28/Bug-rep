"""Cliente REST de solo lectura con control de peso, pausas persistentes y reintentos."""
from __future__ import annotations

import base64
import gzip
import http.client
import io
import json
import logging
import math
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import timezone
from email.utils import parsedate_to_datetime

from . import __version__

log = logging.getLogger('radar.api')
BAN_SECONDS = 3 * 86400   # pausa conservadora ante 418 sin Retry-After mayor
MAX_BODY = 20 * 1024 * 1024
DATA_WINDOW_SECONDS = 300
DATA_META_KEY = 'futures_data_requests_5m'
# Binance documenta que estas dos cabeceras de peso no son exactas.
UNRELIABLE_WEIGHT = {'/fapi/v1/ticker/bookTicker', '/fapi/v2/ticker/price'}


class RateLimited(Exception):
    """La API está en pausa (429/418/403 o límite preventivo)."""


class ApiError(Exception):
    """Respuesta inesperada o fallo de red tras agotar reintentos."""


class _BufferedResponse(io.BytesIO):
    """Respuesta ya consumida: el socket queda disponible antes de decodificar JSON."""
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers


class _TunnelHTTPSConnection(http.client.HTTPSConnection):
    def _tunnel(self):
        """Conserva códigos 403/429 del proxy para aplicar la misma pausa.

        El CONNECT solo envía credenciales al proxy. HTTPSConnection verifica
        después el certificado del destino; nunca se desactiva TLS.
        """
        host = self._tunnel_host.encode('idna').decode('ascii')
        if ':' in host:
            host = '[' + host.strip('[]') + ']'
        authority = f'{host}:{self._tunnel_port}'
        headers = dict(self._tunnel_headers)
        headers.setdefault('Host', authority)
        lines = [f'CONNECT {authority} HTTP/1.1']
        lines.extend(f'{key}: {value}' for key, value in headers.items())
        self.send(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1'))
        response = self.response_class(self.sock, method='CONNECT')
        try:
            response.begin()
            if response.status != 200:
                code, response_headers = response.status, response.headers
                self.close()
                # Ni URL del proxy, ni cuerpo, ni credenciales en la excepción.
                raise urllib.error.HTTPError('', code, 'CONNECT rechazado', response_headers, None)
        finally:
            response.close()


class _PersistentTransport:
    """Una conexión HTTP/1.1 reutilizable; BinanceClient serializa su uso.

    Honra HTTP_PROXY/HTTPS_PROXY y NO_PROXY mediante los mecanismos de urllib.
    HTTPS_PROXY=http://... usa CONNECT con TLS verificado hasta Binance. Un
    proxy de esquema https:// hacia un destino HTTPS necesita TLS sobre TLS,
    que no ofrece este transporte; se rechaza sin conectar ni eludir el proxy.
    No sigue redirecciones ni reintenta aquí: cada intento pasa por la cuota
    y la pausa de BinanceClient, incluso al reconectar un socket caducado.
    """
    def __init__(self, api_base, context):
        self._base = urllib.parse.urlsplit(api_base)
        self._context = context
        self._connection = None
        self._route_key = None
        self._stats_lock = threading.Lock()
        self._connect_attempts = 0
        self._connections = 0
        self._reused_requests = 0
        self._proxy_used = False
        self._closed = False

    def snapshot(self):
        with self._stats_lock:
            return dict(transport_mode='http11_keepalive',
                        transport_connect_attempts=self._connect_attempts,
                        transport_connections=self._connections,
                        transport_reconnects=max(0, self._connections - 1),
                        # Intentos sobre un socket existente; puede caducar y
                        # requerir el reintento GET registrado por el cliente.
                        transport_reused_requests=self._reused_requests,
                        transport_proxy=self._proxy_used)

    def _route(self, request):
        target = urllib.parse.urlsplit(request.full_url)
        if (target.scheme, target.hostname, target.port) != (
                self._base.scheme, self._base.hostname, self._base.port):
            raise ApiError('El transporte solo admite el origen configurado')
        if request.get_method() != 'GET':
            raise ApiError('El cliente solo admite GET público')
        origin_path = target.path or '/'
        if target.query:
            origin_path += '?' + target.query
        # getproxies/proxy_bypass respetan minúsculas, NO_PROXY y reglas del SO.
        proxy_value = urllib.request.getproxies().get(target.scheme)
        if not proxy_value or urllib.request.proxy_bypass(target.netloc):
            return target, None, origin_path, None
        try:
            if any(c.isspace() for c in proxy_value):
                raise ValueError
            proxy = urllib.parse.urlsplit(proxy_value if '://' in proxy_value else 'http://' + proxy_value)
            if (proxy.scheme not in ('http', 'https') or not proxy.hostname
                    or proxy.path not in ('', '/') or proxy.query or proxy.fragment
                    or (proxy.port is not None and not 1 <= proxy.port <= 65535)):
                raise ValueError
        except (TypeError, ValueError):
            raise ApiError('Configuración de proxy no válida') from None
        if target.scheme == 'https' and proxy.scheme == 'https':
            raise ApiError('Proxy HTTPS hacia HTTPS no compatible: se requiere un proxy HTTP CONNECT')
        authorization = None
        if proxy.username is not None:
            credentials = urllib.parse.unquote(proxy.username) + ':' + urllib.parse.unquote(proxy.password or '')
            authorization = 'Basic ' + base64.b64encode(credentials.encode('utf-8')).decode('ascii')
        return target, proxy, request.full_url if target.scheme == 'http' else origin_path, authorization

    def _drop_connection(self):
        connection, self._connection = self._connection, None
        self._route_key = None
        if connection is not None:
            connection.close()

    def close(self):
        self._closed = True
        self._drop_connection()

    def __call__(self, request, timeout):
        if self._closed:
            raise ApiError('Cliente API cerrado')
        target, proxy, request_target, authorization = self._route(request)
        headers = dict(request.header_items())
        # No se permite que una cabecera inyectada llegue al destino por error.
        headers = {k: v for k, v in headers.items() if k.lower() != 'proxy-authorization'}
        if proxy is not None and target.scheme == 'http' and authorization:
            headers['Proxy-Authorization'] = authorization
        route_key = ((target.scheme, target.hostname, target.port),
                     (proxy.scheme, proxy.hostname, proxy.port, authorization) if proxy else None)
        if route_key != self._route_key:
            self._drop_connection()
        try:
            connection = self._connection
            if connection is None or connection.sock is None:
                self._drop_connection()
                host, port = ((proxy.hostname, proxy.port) if proxy else (target.hostname, target.port))
                if target.scheme == 'https':
                    connection = _TunnelHTTPSConnection(host, port or (80 if proxy else 443),
                                                        timeout=timeout, context=self._context)
                    if proxy:
                        tunnel_headers = {'Proxy-Authorization': authorization} if authorization else {}
                        connection.set_tunnel(target.hostname, target.port or 443, headers=tunnel_headers)
                elif proxy and proxy.scheme == 'https':
                    connection = http.client.HTTPSConnection(host, port or 443, timeout=timeout,
                                                             context=self._context)
                else:
                    connection = http.client.HTTPConnection(host, port or 80, timeout=timeout)
                self._connection = connection
                self._route_key = route_key
                with self._stats_lock:
                    self._connect_attempts += 1
                    self._proxy_used = proxy is not None
                connection.connect()
                with self._stats_lock:
                    self._connections += 1
            else:
                with self._stats_lock:
                    self._reused_requests += 1
            connection.request('GET', request_target, headers=headers)
            response = connection.getresponse()
            try:
                try:
                    body = response.read(MAX_BODY + 1)
                    if len(body) > MAX_BODY:
                        raise ApiError('Respuesta demasiado grande')
                    if response.length not in (None, 0):
                        raise http.client.IncompleteRead(body, response.length)
                except (http.client.HTTPException, OSError, ApiError):
                    self._drop_connection()
                    # Un cuerpo roto o excesivo no oculta una respuesta de pausa.
                    if response.status in (403, 418, 429):
                        raise urllib.error.HTTPError('', response.status, 'HTTP', response.headers, None) from None
                    raise
                if response.status >= 300:
                    raise urllib.error.HTTPError('', response.status, 'HTTP', response.headers, io.BytesIO(body))
                return _BufferedResponse(body, response.headers)
            finally:
                response.close()
        except urllib.error.HTTPError:
            # El cuerpo ya fue consumido. Los errores HTTP normales permiten
            # reutilizar la conexión; los de CONNECT la cerraron previamente.
            raise
        except Exception:
            self._drop_connection()
            raise


class BinanceClient:
    def __init__(self, cfg, store=None, opener=None, clock=time.time, sleep=time.sleep):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.sleep = sleep
        self._context = ssl.create_default_context()
        self._transport = _PersistentTransport(cfg.api_base, self._context) if opener is None else None
        self._opener = opener if opener is not None else self._transport
        self._lock = threading.Lock()
        # Serializa el transporte, no los lectores de estado. Así una respuesta
        # 429/418 se procesa antes de admitir la siguiente petición concurrente.
        self._request_lock = threading.Lock()
        self._pause_lock = threading.Lock()
        self.pause_until = 0.0
        self.pause_reason = ''
        self.weight = 0
        self.weight_estimated = False
        self.failures = 0
        self.requests = 0
        self.errors = 0
        self.latency_ms = 0
        self.time_offset_ms = 0
        self._closed = False
        self._last_request = None
        self._weight_window = int(self.clock() // 60)
        self._data_requests = deque()
        self._data_limit = getattr(cfg, 'data_limit_5m', 700)
        self._data_persisted = store is not None
        if store is not None:  # la pausa sobrevive a reinicios: reiniciar no la evade
            try:
                self.pause_until = float(store.get_meta('pause_until', 0))
                self.pause_reason = store.get_meta('pause_reason', '')
            except (TypeError, ValueError):
                self.pause_until = 0.0
            try:
                encoded = store.get_meta(DATA_META_KEY, '[]')
                if not isinstance(encoded, str) or len(encoded) > 100_000:
                    raise ValueError
                values = json.loads(encoded)
                if not isinstance(values, list) or len(values) > 1000:
                    raise ValueError
                if any(isinstance(x, bool) or not isinstance(x, (float, int)) or not math.isfinite(x)
                       for x in values):
                    raise ValueError
                now = self.clock()
                self._data_requests.extend(sorted(x for x in values if x > now - DATA_WINDOW_SECONDS))
            except Exception:
                self._data_persisted = False
                self._pause(DATA_WINDOW_SECONDS, 'No se pudo recuperar la cuota de datos persistida')

    # --- estado -----------------------------------------------------------
    def snapshot(self):
        with self._lock:
            now = self.clock()
            self._prune_data_locked(now)
            state = dict(used_weight_1m=self.weight, pause_until=self.pause_until,
                        weight_estimated=self.weight_estimated,
                        pause_reason=self.pause_reason if self.pause_until > now else '',
                        api_requests=self.requests, api_errors=self.errors,
                        api_latency_ms=self.latency_ms, clock_offset_ms=self.time_offset_ms,
                        data_requests_5m=len(self._data_requests), data_limit_5m=self._data_limit,
                        data_window_seconds=DATA_WINDOW_SECONDS,
                        data_remaining_5m=max(0, self._data_limit - len(self._data_requests)),
                        data_reset_at=(self._data_requests[0] + DATA_WINDOW_SECONDS if self._data_requests else 0),
                        data_quota_persisted=self._data_persisted,
                        data_quota_scope='local_client_combined_endpoints')
        state.update(self._transport.snapshot() if self._transport else {'transport_mode': 'injected'})
        return state

    def now_ms(self):
        """Hora actual corregida con el reloj del servidor de Binance."""
        with self._lock:
            return int(self.clock() * 1000) + self.time_offset_ms

    def _pause(self, seconds, reason):
        # Evita que una escritura tardía de otra llamada acorte la pausa en disco.
        with self._pause_lock:
            with self._lock:
                until = self.clock() + max(0.0, seconds)
                if until >= self.pause_until:
                    self.pause_until, self.pause_reason = until, reason
                until, persisted_reason = self.pause_until, self.pause_reason
            log.warning('API en pausa %.0f s: %s', seconds, reason)
            if self.store is not None:
                try:
                    self.store.set_meta('pause_until', until)
                    self.store.set_meta('pause_reason', persisted_reason)
                except Exception:  # la pausa en memoria sigue vigente aunque falle el disco
                    log.error('No se pudo persistir la pausa')

    def _prune_data_locked(self, now):
        while self._data_requests and self._data_requests[0] <= now - DATA_WINDOW_SECONDS:
            self._data_requests.popleft()

    def _start_request(self, path):
        """Reserva bajo lock; espera fuera del lock y vuelve a comprobar la pausa."""
        while True:
            data_pause = 0.0
            persist_data = None
            with self._lock:
                now = self.clock()
                if self._closed:
                    raise ApiError('Cliente API cerrado')
                if now < self.pause_until:
                    raise RateLimited(self.pause_reason or 'API en pausa')
                if path.startswith('/futures/data/'):
                    self._prune_data_locked(now)
                    if len(self._data_requests) >= self._data_limit:
                        data_pause = max(0.001, self._data_requests[0] + DATA_WINDOW_SECONDS - now)
                gap = (0.0 if self._last_request is None else
                       self.cfg.request_gap_ms / 1000 - (now - self._last_request))
                if gap <= 0 and not data_pause:
                    self._last_request = now
                    self.requests += 1
                    if path.startswith('/futures/data/'):
                        # Retroceder el reloj no adelanta la liberación de cuota.
                        self._data_requests.append(max(now, self._data_requests[-1] if self._data_requests else now))
                        persist_data = json.dumps(list(self._data_requests), separators=(',', ':'))
            if data_pause:
                reason = f'Cuota datos {self._data_limit}/{self._data_limit} en 5 min'
                self._pause(data_pause, reason)
                raise RateLimited(reason)
            if gap <= 0:
                if persist_data is not None and self.store is not None:
                    try:
                        # Reservar en disco antes del transporte impide evadir
                        # la cuota reiniciando incluso tras una respuesta fallida.
                        self.store.set_meta(DATA_META_KEY, persist_data)
                        with self._lock:
                            self._data_persisted = True
                    except Exception:
                        with self._lock:
                            self._data_persisted = False
                        self._pause(DATA_WINDOW_SECONDS, 'No se pudo persistir la cuota de datos')
                        raise RateLimited('No se pudo persistir la cuota de datos') from None
                return now
            self.sleep(gap)

    def _observe_weight(self, path, params, headers):
        """Cabecera fiable o estimación local; no prueba el uso total de otra app/IP."""
        used = (headers or {}).get('X-MBX-USED-WEIGHT-1M')
        with self._lock:
            window = int(self.clock() // 60)
            if window != self._weight_window:
                self.weight, self._weight_window = 0, window
                self.weight_estimated = False
            if path not in UNRELIABLE_WEIGHT and used is not None and str(used).isdigit():
                reported = int(used)
                self.weight_estimated = self.weight > reported
                self.weight = max(self.weight, reported)
            else:
                self.weight += self._estimated_weight(path, params)
                self.weight_estimated = True
            return self.weight, self.weight >= self.cfg.weight_limit

    @staticmethod
    def _estimated_weight(path, params):
        if path == '/fapi/v1/ticker/bookTicker':
            return 2 if params.get('symbol') else 5
        if path in ('/fapi/v1/ticker/price', '/fapi/v2/ticker/price'):
            return 1 if params.get('symbol') else 2
        if path == '/fapi/v1/ticker/24hr':
            return 1 if params.get('symbol') else 40
        if path == '/fapi/v1/premiumIndex':
            return 1 if params.get('symbol') else 10
        if path == '/fapi/v1/klines':
            limit = int(params.get('limit', 500))
            return 1 if limit < 100 else 2 if limit < 500 else 5 if limit <= 1000 else 10
        if path == '/fapi/v1/aggTrades':
            return 20
        if path.startswith('/futures/data/'):
            return 0  # cuota IP de datos independiente, reservada en _start_request
        return 1

    def _retry_after(self, headers):
        value = (headers or {}).get('Retry-After', '')
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            try:
                date = parsedate_to_datetime(str(value))
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                seconds = date.timestamp() - self.clock()
            except (TypeError, ValueError, OverflowError):
                return 0.0
        return max(0.0, seconds) if math.isfinite(seconds) else 0.0

    # --- peticiones -------------------------------------------------------
    def get(self, path, expect=None, **params):
        """GET público, seguro entre hilos y transporte secuencial.

        `expect` (list o dict) valida el tipo de la respuesta. La espera y la red
        no retienen el lock de estado; snapshot() continúa disponible.
        """
        with self._request_lock:
            return self._get(path, expect, params)

    def _get(self, path, expect, params):
        url = self.cfg.api_base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        request = urllib.request.Request(url, headers={
            'User-Agent': f'proto-radar/{__version__}', 'Accept': 'application/json', 'Accept-Encoding': 'gzip'})
        last_error = None
        for attempt in range(self.cfg.retries + 1):
            started = self._start_request(path)
            try:
                with self._opener(request, 12) as response:
                    weight, over = self._observe_weight(path, params, response.headers)
                    if over:
                        self._pause(62 - self.clock() % 60, f'Peso {weight} ≥ {self.cfg.weight_limit}')
                    raw = response.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY:
                        raise ApiError('Respuesta demasiado grande')
                    if response.headers.get('Content-Encoding', '').lower() == 'gzip':
                        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                            raw = compressed.read(MAX_BODY + 1)
                        if len(raw) > MAX_BODY:
                            raise ApiError('Respuesta descomprimida demasiado grande')
                    data = json.loads(raw)
                with self._lock:
                    self.latency_ms = int((self.clock() - started) * 1000)
                    self.failures = 0
                if expect is not None and not isinstance(data, expect):
                    raise ApiError(f'Formato inesperado en {path}')
                return data
            except urllib.error.HTTPError as e:
                weight, over = self._observe_weight(path, params, e.headers)
                e.close()
                with self._lock:
                    self.errors += 1
                if e.code in (429, 418, 403):
                    with self._lock:
                        self.failures += 1
                        failures = self.failures
                    retry = self._retry_after(e.headers)
                    floor = BAN_SECONDS if e.code == 418 else min(3600, 60 * 2 ** min(failures, 6))
                    self._pause(max(retry, floor) + random.uniform(1, 5), f'HTTP {e.code}')
                    raise RateLimited(f'HTTP {e.code}') from None
                if over:
                    self._pause(62 - self.clock() % 60, f'Peso {weight} ≥ {self.cfg.weight_limit}')
                if e.code == 451:
                    raise ApiError('HTTP 451: Binance no disponible desde esta región') from None
                if e.code < 500:
                    raise ApiError(f'HTTP {e.code} en {path}') from None
                last_error = f'HTTP {e.code}'
            except ApiError:
                with self._lock:
                    self.errors += 1
                raise
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError,
                    ValueError, EOFError, OSError) as e:
                with self._lock:
                    self.errors += 1
                last_error = type(e).__name__
            if attempt < self.cfg.retries:
                self.sleep(0.5 * 2 ** attempt + random.uniform(0, 0.25))
        raise ApiError(f'{last_error} en {path}')

    def close(self):
        """Cierra el socket tras terminar la petición en curso. Es idempotente."""
        with self._request_lock:
            with self._lock:
                self._closed = True
            if self._transport is not None:
                self._transport.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def sync_time(self):
        """Mide el desfase con el reloj del servidor para no tratar velas abiertas como cerradas."""
        with self._request_lock:
            before = self.clock()
            server = int(self._get('/fapi/v1/time', dict, {})['serverTime'])
            local = (before + self.clock()) / 2 * 1000
        offset = int(server - local)
        with self._lock:
            self.time_offset_ms = offset
        if abs(offset) > 5000:
            log.warning('Reloj local desfasado %d ms respecto a Binance', offset)
        return offset
