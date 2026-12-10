"""Ciclo de barrido: universo, candidatos, microestructura, persistencia, avisos y seguimiento."""
from __future__ import annotations

import logging
import threading
import time

from . import __version__
from .analysis import CONFIRMED, analyze
from .binance import ApiError, RateLimited
from .notify import outcome_message, signal_message
from .tracker import advance

log = logging.getLogger('radar.scan')
STALE_TICKER_MS = 10 * 60 * 1000


class Scanner:
    def __init__(self, cfg, client, store, telegram=None):
        self.cfg, self.client, self.store, self.telegram = cfg, client, store, telegram
        self.lock = threading.Lock()
        self.state = dict(status='Iniciando', rows=[], updated=None, universe=0, scanned=0, errors=0,
                          version=0, app_version=__version__, interval=cfg.scan_seconds, next_scan=None,
                          last_error='', btc=None, scan_ms=None, tracking=0, cost_pct=cfg.cost_pct,
                          telegram=cfg.telegram_enabled, started=time.time())
        self.symbols = {}          # símbolo -> dict(tick, onboard)
        self.symbols_at = 0.0
        self.rotation = 0
        self.last_alert = {}       # símbolo -> momento del último aviso
        self.last_optimize = time.time()

    # --- estado compartido con el servidor --------------------------------
    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def _publish(self, **changes):
        with self.lock:
            self.state.update(changes, **self.client.snapshot())
            self.state['version'] += 1

    # --- pasos del barrido ------------------------------------------------
    def refresh_universe(self):
        if self.symbols and time.time() - self.symbols_at < 3600:
            return
        self.client.sync_time()
        info = self.client.get('/fapi/v1/exchangeInfo', expect=dict)
        symbols = {}
        for x in info.get('symbols', []):
            if x.get('status') == 'TRADING' and x.get('contractType') == 'PERPETUAL' and x.get('quoteAsset') == 'USDT':
                tick = next((float(f['tickSize']) for f in x.get('filters', [])
                             if f.get('filterType') == 'PRICE_FILTER'), None)
                symbols[x['symbol']] = dict(tick=tick, onboard=x.get('onboardDate'))
        if not symbols:
            raise ApiError('Catálogo de símbolos vacío')
        self.symbols, self.symbols_at = symbols, time.time()
        log.info('Catálogo actualizado: %d perpetuos USDT', len(symbols))

    def pick(self, tickers, now_ms):
        """Líderes de subida 24h más una rotación alfabética estable del resto."""
        eligible = []
        for s, t in tickers.items():
            try:
                fresh = now_ms - int(t.get('closeTime', now_ms)) <= STALE_TICKER_MS
                if fresh and float(t['quoteVolume']) >= self.cfg.min_volume:
                    eligible.append((float(t['priceChangePercent']), s))
            except (KeyError, TypeError, ValueError):
                continue
        eligible.sort(reverse=True)
        hot = [s for _, s in eligible[:self.cfg.hot_count]]
        rest = sorted(s for _, s in eligible[self.cfg.hot_count:])
        n = min(self.cfg.rotate_count, len(rest))
        rotating = [rest[(self.rotation + i) % len(rest)] for i in range(n)]
        self.rotation = (self.rotation + n) % len(rest) if rest else 0
        return hot + rotating

    def analyze_symbol(self, s, klines, ticker, premium, btc_day, now_ms):
        meta = self.symbols.get(s, {})
        common = dict(funding=premium.get('funding'), mark=premium.get('mark'), next_funding=premium.get('next'),
                      tick=meta.get('tick'), btc_day=btc_day, now_ms=now_ms, cfg=self.cfg,
                      listed_days=(now_ms - meta['onboard']) / 86_400_000 if meta.get('onboard') else None)
        if not analyze(s, klines, ticker, **common):
            return None  # sin pump: no se gastan peticiones de microestructura
        get = self.client.get
        oi = get('/futures/data/openInterestHist', expect=list, symbol=s, period='5m', limit=13)
        first = float(oi[0]['sumOpenInterest']) if len(oi) > 1 else 0
        oi_change = 100 * (float(oi[-1]['sumOpenInterest']) / first - 1) if first > 0 else None
        oi_value = float(oi[-1].get('sumOpenInterestValue', 0)) or None if oi else None
        ratios = [float(x['buySellRatio']) for x in get('/futures/data/takerlongshortRatio', expect=list,
                                                         symbol=s, period='5m', limit=3)]
        taker = sum(ratios) / len(ratios) if ratios else None
        book = get('/fapi/v1/ticker/bookTicker', expect=dict, symbol=s)
        bid, ask = float(book['bidPrice']), float(book['askPrice'])
        spread = 100 * (ask - bid) / ((ask + bid) / 2) if 0 < bid <= ask else None
        fresh = get('/fapi/v1/ticker/price', expect=dict, symbol=s)
        return analyze(s, klines, dict(ticker, lastPrice=fresh['price']), oi=oi_change, oi_value=oi_value,
                       taker=taker, spread=spread, **common)

    def track(self, klines_by_symbol, now_ms):
        """Actualiza seguimientos abiertos reutilizando velas ya descargadas cuando es posible."""
        extra = 0
        open_items = self.store.outcomes(only_open=True)
        for o in open_items:
            klines = klines_by_symbol.get(o['symbol'])
            if klines is None:
                if extra >= self.cfg.track_max:
                    continue
                extra += 1
                try:
                    klines = self.client.get('/fapi/v1/klines', expect=list, symbol=o['symbol'], interval='5m', limit=150)
                except ApiError:
                    continue
            before = (o['last_candle'], o['closed'])
            advance(o, klines, now_ms, self.cfg.track_hours)
            if (o['last_candle'], o['closed']) != before:
                self.store.update_outcome(o)
                if o['closed'] and self.telegram:
                    self.telegram.send(outcome_message(o))
        return sum(1 for o in open_items if not o['closed'])

    def scan_once(self):
        started = time.time()
        self.refresh_universe()
        now_ms = self.client.now_ms()
        tickers = {x['symbol']: x for x in self.client.get('/fapi/v1/ticker/24hr', expect=list)
                   if x.get('symbol') in self.symbols}
        premium = {}
        for x in self.client.get('/fapi/v1/premiumIndex', expect=list):
            try:
                premium[x['symbol']] = dict(funding=float(x['lastFundingRate']) * 100, mark=float(x['markPrice']),
                                            next=int(x.get('nextFundingTime') or 0) or None)
            except (KeyError, TypeError, ValueError):
                continue
        try:
            btc_day = float(tickers['BTCUSDT']['priceChangePercent'])
        except (KeyError, TypeError, ValueError):
            btc_day = None
        chosen = self.pick(tickers, now_ms)
        rows, errors, last_error, klines_by_symbol = [], 0, '', {}
        for s in chosen:
            try:
                klines = self.client.get('/fapi/v1/klines', expect=list, symbol=s, interval='5m', limit=150)
                klines_by_symbol[s] = klines
                row = self.analyze_symbol(s, klines, tickers[s], premium.get(s, {}), btc_day, now_ms)
                if row:
                    rows.append(row)
            except RateLimited:
                raise
            except Exception as e:  # un símbolo defectuoso no detiene el barrido
                errors += 1
                last_error = f'{s}: {type(e).__name__}'
                log.debug('Fallo analizando %s', s, exc_info=True)
        rows.sort(key=lambda r: r['score'], reverse=True)
        fresh = self.store.save_signals(rows, self.cfg.retention_days)
        alerts = []
        for r in fresh:
            if r['status'] != CONFIRMED:
                continue
            self.store.open_outcome(r)
            cooled = time.time() - self.last_alert.get(r['symbol'], 0) >= self.cfg.alert_cooldown_min * 60
            if r['score'] >= self.cfg.alert_min_score and cooled:
                self.last_alert[r['symbol']] = time.time()
                alerts.append(r)
        tracking = self.track(klines_by_symbol, now_ms)
        self._publish(status='Parcial' if errors else 'Conectado', rows=rows, updated=time.time(),
                      universe=len(self.symbols), scanned=len(chosen), errors=errors, last_error=last_error,
                      btc=btc_day, scan_ms=int((time.time() - started) * 1000), tracking=tracking)
        if self.telegram:
            for r in alerts:  # fuera de la transacción y después de publicar el estado
                self.telegram.send(signal_message(r))
        if time.time() - self.last_optimize > 86400:
            self.store.optimize()
            self.last_optimize = time.time()
        log.info('Barrido: %d analizados, %d resultados, %d errores, peso %s', len(chosen), len(rows), errors,
                 self.client.weight)
        return rows

    def run(self, stop):
        """Bucle principal; termina limpiamente cuando se activa el evento `stop`."""
        while not stop.is_set():
            try:
                self.scan_once()
            except RateLimited as e:
                self._publish(status='API en pausa', rows=[], errors=1, scanned=0, last_error=str(e))
            except Exception as e:
                detail = str(e) if isinstance(e, ApiError) else type(e).__name__
                log.warning('Barrido fallido: %s', detail)
                self._publish(status='Sin conexión', rows=[], errors=1, scanned=0, last_error=detail)
            delay = max(self.cfg.scan_seconds, min(3600, self.client.pause_until - time.time()))
            with self.lock:
                self.state['next_scan'] = time.time() + delay
                self.state['version'] += 1
            stop.wait(delay)
