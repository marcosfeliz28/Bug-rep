"""Ciclo de barrido: universo, candidatos, microestructura, persistencia, avisos y seguimiento."""
from __future__ import annotations

import bisect
import copy
import logging
import math
import threading
import time
import urllib.parse

from . import __version__
from .analysis import CONFIRMED, analyze, has_pump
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
                          selected=0, attempted=0, partial=False,
                          data_mode='simulated' if urllib.parse.urlparse(cfg.api_base).hostname in ('localhost', '127.0.0.1', '::1') else 'live',
                          last_error='', btc=None, scan_ms=None, tracking=0, cost_pct=cfg.cost_pct,
                          telegram=cfg.telegram_enabled, started=time.time())
        self.symbols = {}          # símbolo -> dict(tick, onboard)
        self.symbols_at = 0.0
        self.rotation = 0
        self._rotation_after = None
        self._tracking_after = None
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
        """Combina líderes 24h y de rango 24h; completa con rotación estable.

        El rango es un indicador de actividad, no una variación real de 15 minutos.
        Ambos rankings comparten HOT_COUNT para conservar el presupuesto de peticiones.
        La rotación usa un cursor por símbolo; cambios en los líderes no desplazan
        un índice sobre una lista variable ni dejan símbolos permanentemente atrás.
        """
        eligible = {}
        for symbol, ticker in tickers.items():
            try:
                age = now_ms - int(ticker.get('closeTime', now_ms))
                volume = float(ticker['quoteVolume'])
                day = float(ticker['priceChangePercent'])
                if (not -60_000 <= age <= STALE_TICKER_MS or
                        not all(math.isfinite(x) for x in (volume, day)) or
                        volume < self.cfg.min_volume):
                    continue
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            intraday_range = None
            try:
                low, high = float(ticker['lowPrice']), float(ticker['highPrice'])
                if math.isfinite(low) and math.isfinite(high) and 0 < low <= high:
                    intraday_range = 100 * (high / low - 1)
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
            eligible[symbol] = (day, intraday_range)

        day_rank = sorted(eligible, key=lambda s: (-eligible[s][0], s))
        range_rank = sorted((s for s in eligible if eligible[s][1] is not None),
                            key=lambda s: (-eligible[s][1], s))
        ranks, offsets = (day_rank, range_rank), [0, 0]
        hot, chosen = [], set()
        while len(hot) < min(self.cfg.hot_count, len(eligible)):
            progress = False
            for rank_index, ranking in enumerate(ranks):
                while offsets[rank_index] < len(ranking) and ranking[offsets[rank_index]] in chosen:
                    offsets[rank_index] += 1
                if offsets[rank_index] < len(ranking):
                    symbol = ranking[offsets[rank_index]]
                    offsets[rank_index] += 1
                    hot.append(symbol)
                    chosen.add(symbol)
                    progress = True
                    if len(hot) >= self.cfg.hot_count:
                        break
            if not progress:
                break

        names = sorted(eligible)
        rotating = []
        if names:
            start = bisect.bisect_right(names, self._rotation_after) if self._rotation_after else 0
            for i in range(len(names)):
                if len(rotating) >= self.cfg.rotate_count:
                    break
                symbol = names[(start + i) % len(names)]
                if symbol not in chosen:
                    rotating.append(symbol)
                    chosen.add(symbol)
                    self._rotation_after = symbol
            self.rotation += len(rotating)
        return hot + rotating

    @staticmethod
    def _closed_snapshot(klines, asof_ms):
        """Fija qué velas estaban cerradas al pedirlas, antes de otras consultas.

        Una vela descargada todavía abierta no se convierte en una vela final
        simplemente porque su cierre ocurra mientras se consulta microestructura.
        """
        try:
            return [k for k in klines if int(k[6]) < asof_ms]
        except (TypeError, ValueError, IndexError, OverflowError):
            raise ApiError('Velas malformadas') from None

    def analyze_symbol(self, s, klines, ticker, premium, btc_day, now_ms):
        klines = self._closed_snapshot(klines, now_ms)
        if not has_pump(klines, ticker, now_ms=now_ms):
            return None  # sin pump: no se calculan indicadores ni se pide microestructura
        meta = self.symbols.get(s, {})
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
        fresh = get('/fapi/v2/ticker/price', expect=dict, symbol=s)
        observed_ms = self.client.now_ms()
        row = analyze(
            s, klines, dict(ticker, lastPrice=fresh['price']), oi=oi_change, oi_value=oi_value,
            taker=taker, spread=spread, funding=premium.get('funding'), mark=premium.get('mark'),
            next_funding=premium.get('next'), tick=meta.get('tick'), btc_day=btc_day,
            now_ms=observed_ms, cfg=self.cfg,
            listed_days=(observed_ms - meta['onboard']) / 86_400_000 if meta.get('onboard') else None,
        )
        if row is not None:
            row['candle_data_asof'] = now_ms
        return row

    def track(self, klines_by_symbol, now_ms, *, allow_fetch=True):
        """Visita pendientes en orden estable sin esconderlos tras un LIMIT 500.

        El cursor se detiene antes de la primera descarga aplazada por presupuesto;
        así el próximo ciclo atiende esos símbolos, aunque se procesen otras velas
        en caché después. Durante una pausa (o TRACK_MAX=0), recorre páginas para
        cerrar vencidos sin evidencia y visitar todos los resultados en caché.
        """
        extra, unavailable = 0, set()
        open_items = self.store.pending_batch(after=self._tracking_after, limit=500)
        if not open_items and self._tracking_after is not None:
            self._tracking_after = None
            open_items = self.store.pending_batch(limit=500)
        cursor_can_move = True
        for o in open_items:
            key = (o['opened'], o['symbol'], o['candle'])
            klines = klines_by_symbol.get(o['symbol'])
            expired = now_ms >= o['opened'] + self.cfg.track_hours * 3_600_000
            legacy = o.get('outcome_version') != 2
            if klines is None and (expired or legacy):
                # Vencer sin datos no equivale a perder -1R; advance marca la
                # cobertura incompleta o el registro heredado explícitamente.
                klines = []
            elif klines is None:
                allow_fetch = allow_fetch and self.client.snapshot().get('pause_until', 0) <= time.time()
                if not allow_fetch or self.cfg.track_max == 0 or o['symbol'] in unavailable:
                    if cursor_can_move:
                        self._tracking_after = key
                    continue
                if extra >= self.cfg.track_max:
                    cursor_can_move = False  # no saltar estas descargas en ciclos futuros
                    continue
                extra += 1
                if cursor_can_move:
                    self._tracking_after = key
                try:
                    asof_ms = self.client.now_ms()
                    klines = self.client.get('/fapi/v1/klines', expect=list, symbol=o['symbol'], interval='5m', limit=150)
                    klines = self._closed_snapshot(klines, asof_ms)
                    klines_by_symbol[o['symbol']] = klines
                except RateLimited:
                    allow_fetch = False
                    continue
                except ApiError:
                    unavailable.add(o['symbol'])
                    continue
            before = copy.deepcopy(o)
            advance(o, klines, now_ms, self.cfg.track_hours)
            if o != before:
                self.store.update_outcome(o)
                if o['closed'] and self.telegram:
                    self.telegram.send(outcome_message(o))
            if cursor_can_move:
                self._tracking_after = key
        return self.store.count_open()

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
        completed, attempted, paused = 0, 0, False
        for s in chosen:
            attempted += 1
            try:
                asof_ms = self.client.now_ms()
                klines = self.client.get('/fapi/v1/klines', expect=list, symbol=s, interval='5m', limit=150)
                klines = self._closed_snapshot(klines, asof_ms)
                klines_by_symbol[s] = klines
                row = self.analyze_symbol(s, klines, tickers[s], premium.get(s, {}), btc_day, asof_ms)
                if row:
                    rows.append(row)
                completed += 1
            except RateLimited as e:
                paused = True
                last_error = f'{s}: {e}'
                break  # conservar y persistir todo lo completado antes de la pausa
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
        api_state = self.client.snapshot()
        paused = paused or api_state.get('pause_until', 0) > time.time()
        tracking = self.track(klines_by_symbol, self.client.now_ms(), allow_fetch=not paused)
        api_state = self.client.snapshot()
        paused = paused or api_state.get('pause_until', 0) > time.time()
        if paused and not last_error:
            last_error = api_state.get('pause_reason', '') or 'API en pausa'
        status = 'Parcial (pausa API)' if paused else ('Parcial' if errors else 'Conectado')
        self._publish(status=status, rows=rows, updated=time.time(),
                      universe=len(self.symbols), scanned=completed, attempted=attempted,
                      selected=len(chosen), partial=paused or bool(errors), errors=errors, last_error=last_error,
                      btc=btc_day, scan_ms=int((time.time() - started) * 1000), tracking=tracking)
        if self.telegram:
            for r in alerts:  # fuera de la transacción y después de publicar el estado
                self.telegram.send(signal_message(r, scan_complete=not (paused or bool(errors))))
        if time.time() - self.last_optimize > 86400:
            self.store.optimize()
            self.last_optimize = time.time()
        log.info('Barrido: %d/%d analizados, %d resultados, %d errores, peso %s', completed, len(chosen),
                 len(rows), errors, api_state.get('used_weight_1m'))
        return rows

    def run(self, stop):
        """Bucle principal; termina limpiamente cuando se activa el evento `stop`."""
        while not stop.is_set():
            try:
                self.scan_once()
            except RateLimited as e:
                self._publish(status='API en pausa', partial=True, errors=0, scanned=0, attempted=0,
                              selected=0, last_error=str(e))
            except Exception as e:
                detail = str(e) if isinstance(e, ApiError) else type(e).__name__
                log.warning('Barrido fallido: %s', detail)
                self._publish(status='Sin conexión', rows=[], partial=True, errors=1, scanned=0, attempted=0,
                              selected=0, last_error=detail)
            delay = max(self.cfg.scan_seconds, min(3600, self.client.snapshot().get('pause_until', 0) - time.time()))
            with self.lock:
                self.state['next_scan'] = time.time() + delay
                self.state['version'] += 1
            stop.wait(delay)
