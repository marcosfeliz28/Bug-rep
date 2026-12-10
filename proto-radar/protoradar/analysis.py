"""Análisis de una moneda: detección de pump, señales de agotamiento, bloqueos y niveles."""
from __future__ import annotations

import math
import statistics as st
import time

from .config import Config
from .indicators import atr_wilder, ema, macd_hist, round_tick, rsi_series, vwap

CONFIRMED = 'CONFIRMACION TECNICA'
WATCH = 'VIGILANCIA'
BLOCKED = 'BLOQUEADA'
MIN_CANDLES = 100
CANDLE_MS = 300_000
DEFAULTS = Config()


def parse_klines(klines, now_ms):
    """Devuelve columnas (open, high, low, close, base, quote, close_time) de velas cerradas y válidas.

    Devuelve None si alguna vela está malformada: es preferible no opinar a opinar con datos rotos.
    """
    cols = ([], [], [], [], [], [], [])
    try:
        for k in klines:
            open_time, close_time = int(k[0]), int(k[6])
            if close_time >= now_ms:
                continue  # vela aún abierta
            o, h, l, c, base, quote = (float(k[i]) for i in (1, 2, 3, 4, 5, 7))
            if not all(math.isfinite(x) for x in (o, h, l, c, base, quote)):
                return None
            if (min(o, h, l, c) <= 0 or h < max(o, c) or l > min(o, c)
                    or base < 0 or quote < 0 or close_time - open_time != CANDLE_MS - 1
                    or (cols[-1] and close_time - cols[-1][-1] != CANDLE_MS)):
                return None
            for col, x in zip(cols, (o, h, l, c, base, quote, close_time)):
                col.append(x)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return cols


def _pump_info(parsed, ticker):
    """Filtro sin indicadores; comparte exactamente la definición de pump de analyze()."""
    if not parsed or len(parsed[3]) < MIN_CANDLES:
        return None
    _, highs, lows, closes, _, _, _ = parsed
    try:
        day = float(ticker['priceChangePercent'])
        live = float(ticker.get('lastPrice', closes[-1]))
        volume = float(ticker.get('quoteVolume', 0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(x) for x in (day, live, volume)) or live <= 0 or volume < 0:
        return None
    changes = [100 * (closes[-1] / closes[-1 - n] - 1) for n in (3, 12, 48)]
    peak = max(highs[-48:])
    range_4h = 100 * (peak / min(lows[-48:]) - 1)
    if not (any(x >= y for x, y in zip(changes + [day], (5, 10, 20, 30))) or range_4h >= 20):
        return None
    return live, day, volume, changes, peak


def has_pump(klines, ticker, now_ms=None):
    """Prefiltro ligero de velas cerradas; no calcula RSI, MACD, ATR ni VWAP."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    return _pump_info(parse_klines(klines, now_ms), ticker) is not None


def _finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def grade(score):
    return 'A' if score >= 85 else 'B' if score >= 70 else 'C' if score >= 50 else 'D'


def analyze(symbol, klines, ticker, *, funding=None, oi=None, spread=None, taker=None,
            mark=None, tick=None, btc_day=None, listed_days=None, oi_value=None,
            next_funding=None, now_ms=None, cfg=DEFAULTS, require_micro=True):
    """Evalúa un candidato a short tras un pump. Devuelve un dict o None si no hay pump o datos."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    parsed = parse_klines(klines, now_ms)
    pump = _pump_info(parsed, ticker)
    if pump is None:
        return None
    o, h, l, c, base, quote, close_times = parsed
    live, day, volume, changes, peak = pump
    p = c[-1]
    funding, oi, spread, taker, mark, tick, btc_day, listed_days = map(
        _finite, (funding, oi, spread, taker, mark, tick, btc_day, listed_days))
    oi_value = _finite(oi_value)
    next_funding = _finite(next_funding)
    next_funding = int(next_funding) if next_funding is not None and next_funding > 0 else None

    # 2. Indicadores.
    pull = 100 * (peak - live) / peak
    hist = macd_hist(c)
    rsis = rsi_series(c)
    rs = rsis[-1]
    rv = quote[-1] / max(st.mean(quote[-21:-1]), 1)
    weak = hist[-1] < hist[-2] < hist[-3]
    support = min(l[-13:-1])
    # La vela previa pertenece a la ventana del soporte: comprobar su cierre sería tautológico.
    broken = p < support and live < support and rv >= 1.5
    atr = atr_wilder(h, l, c) or 0.0
    session_vwap = vwap(quote[-48:], base[-48:])
    divergence = max(h[-24:]) > max(h[-48:-24]) and max(rsis[-24:]) < max(rsis[-48:-24]) - 2
    wick = any(h[i] >= peak * 0.995 and h[i] > l[i] and (h[i] - max(o[i], c[i])) / (h[i] - l[i]) >= 0.6
               for i in range(len(c) - 12, len(c)))
    in_pull = cfg.pull_min <= pull <= cfg.pull_max

    # 3. Niveles hipotéticos, ajustados al tick del contrato.
    stop = round_tick(peak + max(0.5 * atr, peak * 0.001), tick, 'up')
    risk = stop - live
    riskpct = 100 * risk / live

    # 4. Puntuación con desglose auditable.
    breakdown = [['Base por pump detectado', 15]]
    for test, points, label in (
        (max(rsis[-7:]) >= 75, 15, 'RSI elevado reciente'),
        (weak, 15, 'MACD pierde impulso'),
        (p < ema(c, 20)[-1], 10, 'Debajo EMA20'),
        (broken, 20, 'Ruptura 1h con volumen'),
        (in_pull, 10, 'Retroceso controlado'),
        (rv >= 2.5, 10, 'Volumen relativo alto'),
        (divergence, 5, 'Divergencia bajista RSI'),
        (wick, 5, 'Mecha superior de rechazo'),
        (session_vwap is not None and p < session_vwap, 5, 'Debajo VWAP 4h'),
        (oi is not None and oi <= 0, 5, 'OI no creciente'),
        (taker is not None and taker < 1, 5, 'Predominio taker vendedor'),
        (btc_day is not None and btc_day >= 5, -5, 'BTC con fuerte impulso alcista'),
    ):
        if test:
            breakdown.append([label, points])
    score = max(0, min(100, sum(x[1] for x in breakdown)))
    reasons = [label for label, points in breakdown[1:] if points > 0]
    warnings = [label for label, points in breakdown if points < 0]

    # 5. Bloqueos: cualquiera invalida la señal.
    micro_missing = funding is None or oi is None or spread is None or taker is None
    blocks = [label for test, label in (
        (not in_pull, 'Retroceso fuera de rango'),
        (rs < 40, 'RSI sobrevendido'),
        (not 0 < riskpct <= cfg.max_stop_pct, f'Stop fuera de rango 0–{cfg.max_stop_pct:g}%'),
        (0 < riskpct <= 2 * cfg.cost_pct, 'Stop demasiado ajustado frente a comisiones'),
        (require_micro and micro_missing, 'Microestructura incompleta'),
        (taker is not None and taker < 0, 'Taker ratio inválido'),
        (funding is not None and funding <= -0.10, 'Funding negativo extremo'),
        (funding is not None and funding < 0 and oi is not None and oi > 10, 'Riesgo squeeze'),
        (spread is not None and not 0 <= spread <= 0.15, 'Spread excesivo'),
        (abs(live / p - 1) > 0.015, 'Precio alejado del cierre'),
        (mark is not None and mark > 0 and abs(live / mark - 1) > 0.01, 'Prima mark/last excesiva'),
        (listed_days is not None and listed_days < cfg.min_listing_days, 'Listado reciente'),
    ) if test]

    targets, net_rr = [], []
    selected_net_rr = None
    if not blocks:
        raw_net_rr = []
        for multiple in (1, 2, 3):
            target = round_tick(live - risk * multiple, tick, 'up')
            if target > 0:
                targets.append(target)
                reward = 100 * (live - target) / live
                raw_net_rr.append((reward - cfg.cost_pct) / (riskpct + cfg.cost_pct))
        net_rr = [round(value, 4) for value in raw_net_rr]
        if len(targets) != 3 or any(a <= b for a, b in zip([live] + targets, targets)):
            blocks.append('Objetivos no válidos tras ajuste al tick')
        elif len(raw_net_rr) >= cfg.rr_target:
            selected_net_rr = raw_net_rr[cfg.rr_target - 1]
            if selected_net_rr < cfg.min_net_rr:
                blocks.append(f'R:R neto de TP{cfg.rr_target} inferior a {cfg.min_net_rr:g}')
        else:
            blocks.append('Objetivo de R:R neto no disponible')
    if blocks:
        # El ratio elegido se conserva como evidencia del bloqueo; ni objetivos
        # ni su lista de ratios se publican como niveles utilizables.
        targets, net_rr = [], []

    if blocks:
        status = BLOCKED
    elif broken and weak and score >= cfg.confirm_score:
        status = CONFIRMED
    else:
        status = WATCH

    return dict(
        symbol=symbol, status=status, score=score, grade=grade(score),
        price=p, live=live, day=day, m15=changes[0], h1=changes[1], h4=changes[2],
        rsi=rs, rvol=rv, pull=pull, atr_pct=100 * atr / p, vwap=session_vwap,
        reasons=reasons, warnings=warnings, blocks=blocks, breakdown=breakdown,
        stop=stop, targets=targets, net_rr=net_rr, riskpct=riskpct, support=support, peak=peak,
        rr_target=cfg.rr_target, min_net_rr=cfg.min_net_rr, selected_net_rr=selected_net_rr,
        cost_pct=cfg.cost_pct,
        funding=funding, next_funding=next_funding, oi=oi, oi_value=oi_value,
        spread=spread, taker=taker, mark=mark, tick=tick, volume=volume,
        candle=close_times[-1], series=c[-48:], observed=now_ms,
    )
