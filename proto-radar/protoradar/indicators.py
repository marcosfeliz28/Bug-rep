"""Indicadores técnicos puros, sin estado ni dependencias externas."""
from __future__ import annotations

import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN


def ema(values, n):
    """Media móvil exponencial sembrada con el primer valor."""
    if not values:
        return []
    alpha = 2 / (n + 1)
    current = values[0]
    out = []
    for x in values:
        current += (x - current) * alpha
        out.append(current)
    return out


def rsi_series(values, n=14):
    """RSI de Wilder para cada cierre desde el índice n. Lista vacía si faltan datos."""
    if len(values) <= n:
        return []
    deltas = [b - a for a, b in zip(values, values[1:])]
    gain = sum(max(d, 0) for d in deltas[:n]) / n
    loss = sum(max(-d, 0) for d in deltas[:n]) / n

    def value():
        if loss:
            return 100 - 100 / (1 + gain / loss)
        return 100.0 if gain else 50.0

    out = [value()]
    for d in deltas[n:]:
        gain = (gain * (n - 1) + max(d, 0)) / n
        loss = (loss * (n - 1) + max(-d, 0)) / n
        out.append(value())
    return out


def rsi(values, n=14):
    """Último RSI; 50 (neutral) si no hay datos suficientes."""
    series = rsi_series(values, n)
    return series[-1] if series else 50.0


def macd_hist(closes, fast=12, slow=26, signal=9):
    dif = [a - b for a, b in zip(ema(closes, fast), ema(closes, slow))]
    return [a - b for a, b in zip(dif, ema(dif, signal))]


def atr_wilder(highs, lows, closes, n=14):
    """ATR con suavizado de Wilder. None si faltan datos."""
    if len(closes) <= n:
        return None
    tr = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
          for i in range(1, len(closes))]
    atr = sum(tr[:n]) / n
    for x in tr[n:]:
        atr = (atr * (n - 1) + x) / n
    return atr


def vwap(quote_volumes, base_volumes):
    """Precio medio ponderado por volumen; None si no hubo volumen base."""
    base = sum(base_volumes)
    return sum(quote_volumes) / base if base > 0 else None


def round_tick(price, tick, mode='nearest'):
    """Ajusta un precio al tick del contrato. mode: nearest, up o down."""
    if not tick or tick <= 0 or not math.isfinite(price):
        return price
    rounding = {'up': ROUND_CEILING, 'down': ROUND_FLOOR}.get(mode, ROUND_HALF_EVEN)
    t = Decimal(str(tick))
    return float((Decimal(str(price)) / t).to_integral_value(rounding) * t)
