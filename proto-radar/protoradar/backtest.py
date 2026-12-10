"""Backtest técnico simple sobre velas de 5m. Sin microestructura histórica: solo orientativo."""
from __future__ import annotations

from .analysis import CONFIRMED, MIN_CANDLES, analyze
from .tracker import advance, new_outcome

WINDOW = 150
DAY = 288  # velas de 5m en 24h


def run_backtest(klines, cfg, tick=None):
    """Recorre las velas, abre un seguimiento por confirmación técnica y resume los resultados."""
    trades, busy_until = [], 0
    for i in range(max(WINDOW, MIN_CANDLES), len(klines)):
        window = klines[i - WINDOW:i]
        close_time = int(window[-1][6])
        if close_time < busy_until:
            continue  # una operación simulada a la vez
        close = float(window[-1][4])
        ref = float(klines[max(0, i - 1 - DAY)][4])
        ticker = dict(lastPrice=close, priceChangePercent=100 * (close / ref - 1))
        row = analyze('BT', window, ticker, tick=tick, now_ms=close_time + 1, cfg=cfg, require_micro=False)
        if not row or row['status'] != CONFIRMED:
            continue
        o = advance(new_outcome(row), klines[i:], int(klines[-1][6]) + 1, cfg.track_hours)
        if not o['closed']:
            break  # no quedan datos para resolver la operación
        trades.append(o)
        busy_until = o['closed']
    n = len(trades)
    summary = dict(candles=len(klines), trades=n, results={}, tp1_rate=None, avg_mfe_r=None, avg_mae_r=None,
                   expectancy_r_tp1=None, note='Sin funding/OI/spread históricos; no predice resultados futuros.')
    if n:
        for o in trades:
            summary['results'][o['result']] = summary['results'].get(o['result'], 0) + 1
        wins = sum(o['tp_hit'] >= 1 for o in trades)
        summary['tp1_rate'] = round(100 * wins / n, 1)
        summary['avg_mfe_r'] = round(sum(o['mfe_r'] for o in trades) / n, 2)
        summary['avg_mae_r'] = round(sum(o['mae_r'] for o in trades) / n, 2)
        # Salida completa en 1R o en stop, descontando costes en múltiplos de R.
        cost_r = sum(cfg.cost_pct / (100 * o['risk'] / o['entry']) for o in trades) / n
        summary['expectancy_r_tp1'] = round((wins - (n - wins)) / n - cost_r, 2)
    return summary
