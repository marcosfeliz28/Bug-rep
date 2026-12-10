"""Seguimiento MFE/MAE: qué hizo el precio después de cada confirmación (stop, objetivos, expiración)."""
from __future__ import annotations


def advance(o, klines, now_ms, track_hours=24):
    """Avanza un seguimiento con velas cerradas nuevas. Modifica y devuelve `o`.

    Criterio conservador: si una misma vela toca stop y objetivo, cuenta primero el stop.
    MFE/MAE se expresan en múltiplos del riesgo inicial (R).
    """
    entry, risk = o['entry'], o['risk']
    if risk <= 0:
        o.update(closed=now_ms, result='INVALIDA')
        return o
    for k in klines:
        close_time = int(k[6])
        if close_time <= o['last_candle'] or close_time >= now_ms:
            continue
        high, low = float(k[2]), float(k[3])
        o['last_candle'] = close_time
        o['mae_r'] = round(max(o['mae_r'], (high - entry) / risk), 3)
        if high >= o['stop']:
            o.update(closed=close_time, result='STOP' if not o['tp_hit'] else f"TP{o['tp_hit']}+STOP")
            return o
        favorable = (entry - low) / risk
        o['mfe_r'] = round(max(o['mfe_r'], favorable), 3)
        o['tp_hit'] = max(o['tp_hit'], min(3, int(favorable + 1e-9)))
        if o['tp_hit'] >= 3:
            o.update(closed=close_time, result='TP3')
            return o
    if now_ms - o['opened'] > track_hours * 3_600_000:
        o.update(closed=now_ms, result=f"TP{o['tp_hit']}" if o['tp_hit'] else 'EXPIRADA')
    return o


def new_outcome(row):
    return dict(symbol=row['symbol'], candle=row['candle'], entry=row['live'], stop=row['stop'],
                risk=row['stop'] - row['live'], opened=row['observed'], last_candle=row['candle'],
                closed=None, result=None, tp_hit=0, mfe_r=0.0, mae_r=0.0, score=row['score'])
