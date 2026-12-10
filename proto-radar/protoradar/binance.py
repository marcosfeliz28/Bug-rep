"""Cliente REST de solo lectura con control de peso, pausas persistentes y reintentos."""
from __future__ import annotations

import gzip
import json
import logging
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

log = logging.getLogger('radar.api')
BAN_SECONDS = 3 * 86400   # pausa conservadora ante 418 sin Retry-After mayor
MAX_BODY = 20 * 1024 * 1024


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
        self.pause_until = 0.0
        self.pause_reason = ''
        self.weight = 0
        self.failures = 0
        self.requests = 0
        self.errors = 0
        self.latency_ms = 0
        self.time_offset_ms = 0
        self._last_request = 0.0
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
                        pause_reason=self.pause_reason if self.pause_until > self.clock() else '',
                        api_requests=self.requests, api_errors=self.errors,
                        api_latency_ms=self.latency_ms, clock_offset_ms=self.time_offset_ms)

    def now_ms(self):
        """Hora actual corregida con el reloj del servidor de Binance."""
        return int(self.clock() * 1000) + self.time_offset_ms

    def _pause(self, seconds, reason):
        with self._lock:
            self.pause_until = max(self.pause_until, self.clock() + seconds)
            self.pause_reason = reason
            until = self.pause_until
        log.warning('API en pausa %.0f s: %s', seconds, reason)
        if self.store is not None:
            try:
                self.store.set_meta('pause_until', until)
                self.store.set_meta('pause_reason', reason)
            except Exception:  # la pausa en memoria sigue vigente aunque falle el disco
                log.error('No se pudo persistir la pausa')

    # --- peticiones -------------------------------------------------------
    def get(self, path, expect=None, **params):
        """GET público. `expect` (list o dict) valida el tipo de la respuesta."""
        if self.clock() < self.pause_until:
            raise RateLimited(self.pause_reason or 'API en pausa')
        url = self.cfg.api_base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        request = urllib.request.Request(url, headers={
            'User-Agent': f'proto-radar/{__version__}', 'Accept': 'application/json', 'Accept-Encoding': 'gzip'})
        last_error = None
        for attempt in range(self.cfg.retries + 1):
            gap = self.cfg.request_gap_ms / 1000 - (self.clock() - self._last_request)
            if gap > 0:
                self.sleep(gap)
            started = self.clock()
            self._last_request = started
            with self._lock:
                self.requests += 1
            try:
                with self._opener(request, 12) as response:
                    raw = response.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY:
                        raise ApiError('Respuesta demasiado grande')
                    if response.headers.get('Content-Encoding') == 'gzip':
                        raw = gzip.decompress(raw)
                    data = json.loads(raw)
                    used = response.headers.get('X-MBX-USED-WEIGHT-1M')
                with self._lock:
                    self.latency_ms = int((self.clock() - started) * 1000)
                    self.failures = 0
                    if used is not None and str(used).isdigit():
                        self.weight = int(used)
                    over = self.weight >= self.cfg.weight_limit
                if over:  # pausa preventiva hasta que se renueve la ventana del minuto
                    self._pause(62 - self.clock() % 60, f'Peso {self.weight} ≥ {self.cfg.weight_limit}')
                if expect is not None and not isinstance(data, expect):
                    raise ApiError(f'Formato inesperado en {path}')
                return data
            except urllib.error.HTTPError as e:
                with self._lock:
                    self.errors += 1
                if e.code in (429, 418, 403):
                    with self._lock:
                        self.failures += 1
                        failures = self.failures
                    try:
                        retry = float(e.headers.get('Retry-After', 0))
                    except (TypeError, ValueError, AttributeError):
                        retry = 0.0
                    floor = BAN_SECONDS if e.code == 418 else min(3600, 60 * 2 ** min(failures, 6))
                    self._pause(max(retry, floor) + random.uniform(1, 5), f'HTTP {e.code}')
                    raise RateLimited(f'HTTP {e.code}') from None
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
        before = self.clock()
        server = int(self.get('/fapi/v1/time', expect=dict)['serverTime'])
        local = (before + self.clock()) / 2 * 1000
        self.time_offset_ms = int(server - local)
        if abs(self.time_offset_ms) > 5000:
            log.warning('Reloj local desfasado %d ms respecto a Binance', self.time_offset_ms)
        return self.time_offset_ms
