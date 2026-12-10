"""Cliente REST de solo lectura con control de peso, pausas persistentes y reintentos."""
from __future__ import annotations

import gzip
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
from datetime import timezone
from email.utils import parsedate_to_datetime

from . import __version__

log = logging.getLogger('radar.api')
BAN_SECONDS = 3 * 86400   # pausa conservadora ante 418 sin Retry-After mayor
MAX_BODY = 20 * 1024 * 1024
# Binance documenta que estas dos cabeceras de peso no son exactas.
UNRELIABLE_WEIGHT = {'/fapi/v1/ticker/bookTicker', '/fapi/v2/ticker/price'}


class RateLimited(Exception):
    """La API está en pausa (429/418/403 o límite preventivo)."""


class ApiError(Exception):
    """Respuesta inesperada o fallo de red tras agotar reintentos."""


class BinanceClient:
    def __init__(self, cfg, store=None, opener=None, clock=time.time, sleep=time.sleep):
        self.cfg = cfg
        self.store = store
        self.clock = clock
        self.sleep = sleep
        self._context = ssl.create_default_context()
        self._opener = opener or (lambda req, timeout: urllib.request.urlopen(req, timeout=timeout, context=self._context))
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
        self._last_request = None
        self._weight_window = int(self.clock() // 60)
        if store is not None:  # la pausa sobrevive a reinicios: reiniciar no la evade
            try:
                self.pause_until = float(store.get_meta('pause_until', 0))
                self.pause_reason = store.get_meta('pause_reason', '')
            except (TypeError, ValueError):
                self.pause_until = 0.0

    # --- estado -----------------------------------------------------------
    def snapshot(self):
        with self._lock:
            return dict(used_weight_1m=self.weight, pause_until=self.pause_until,
                        weight_estimated=self.weight_estimated,
                        pause_reason=self.pause_reason if self.pause_until > self.clock() else '',
                        api_requests=self.requests, api_errors=self.errors,
                        api_latency_ms=self.latency_ms, clock_offset_ms=self.time_offset_ms)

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

    def _start_request(self):
        """Reserva bajo lock; espera fuera del lock y vuelve a comprobar la pausa."""
        while True:
            with self._lock:
                now = self.clock()
                if now < self.pause_until:
                    raise RateLimited(self.pause_reason or 'API en pausa')
                gap = (0.0 if self._last_request is None else
                       self.cfg.request_gap_ms / 1000 - (now - self._last_request))
                if gap <= 0:
                    self._last_request = now
                    self.requests += 1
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
        if path.startswith('/futures/data/'):
            return 0  # tienen además su propia cuota por IP; 429 se respeta igual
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
            started = self._start_request()
            try:
                with self._opener(request, 12) as response:
                    raw = response.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY:
                        raise ApiError('Respuesta demasiado grande')
                    if response.headers.get('Content-Encoding', '').lower() == 'gzip':
                        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                            raw = compressed.read(MAX_BODY + 1)
                        if len(raw) > MAX_BODY:
                            raise ApiError('Respuesta descomprimida demasiado grande')
                    data = json.loads(raw)
                    weight, over = self._observe_weight(path, params, response.headers)
                with self._lock:
                    self.latency_ms = int((self.clock() - started) * 1000)
                    self.failures = 0
                if over:  # pausa preventiva hasta que se renueve la ventana del minuto
                    self._pause(62 - self.clock() % 60, f'Peso {weight} ≥ {self.cfg.weight_limit}')
                if expect is not None and not isinstance(data, expect):
                    raise ApiError(f'Formato inesperado en {path}')
                return data
            except urllib.error.HTTPError as e:
                weight, over = self._observe_weight(path, params, e.headers)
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
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, EOFError, OSError) as e:
                with self._lock:
                    self.errors += 1
                last_error = type(e).__name__
            if attempt < self.cfg.retries:
                self.sleep(0.5 * 2 ** attempt + random.uniform(0, 0.25))
        raise ApiError(f'{last_error} en {path}')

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
