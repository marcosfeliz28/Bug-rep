"""Simulación técnica de 5m, con historia completa y costes; sin microestructura histórica."""
from __future__ import annotations

from .analysis import CONFIRMED, MIN_CANDLES, analyze, has_pump, parse_klines
from .tracker import advance, new_outcome

WINDOW = 150
DAY = 288  # velas de 5m en 24h


def summarize(trades, candles, cfg, open_at_end=0):
    """Resume salidas modeladas; una expiración conserva su cierre observado, no pierde -1R."""
    eligible = [o for o in trades if o.get('metric_valid')]
    summary = dict(
        candles=candles, trades=len(trades), verified_trades=len(eligible),
        excluded_trades=len(trades) - len(eligible), open_at_end=open_at_end,
        results={}, tp1_rate=None, avg_mfe_r=None, avg_mae_r=None,
        expectancy_r_tp1=None, expectancy_r_selected_target=None, profit_factor_r=None,
        rr_target=cfg.rr_target, ambiguous_trades=sum(bool(o.get('ambiguous')) for o in trades),
        cost_pct=cfg.cost_pct,
        note=('Modelo técnico sin funding/OI/spread históricos. Entrada al siguiente open; '
              'sin operar una segunda señal hasta cerrar el seguimiento TP3/stop/horizonte. '
              'Cada TP representa una política de salida completa independiente. '
              'Ambigüedad intravela: stop primero como supuesto conservador. '
              'R usa la distancia inicial al stop; costes restados de cada resultado. '
              'Sin financiación ni liquidación: no demuestra una ventaja operativa.'),
    )
    for o in trades:
        summary['results'][o['result']] = summary['results'].get(o['result'], 0) + 1
    if eligible:
        n = len(eligible)
        summary['tp1_rate'] = round(100 * sum(o['tp_hit'] >= 1 for o in eligible) / n, 2)
        summary['avg_mfe_r'] = round(sum(o['mfe_r'] for o in eligible) / n, 4)
        summary['avg_mae_r'] = round(sum(o['mae_r'] for o in eligible) / n, 4)
        tp1 = [o['realized_r_tp1'] for o in eligible if o.get('realized_r_tp1') is not None]
        if tp1:
            summary['expectancy_r_tp1'] = round(sum(tp1) / len(tp1), 6)
        selected = [o.get('policy_results', {}).get(f'tp{cfg.rr_target}', {}).get('net_r') for o in eligible]
        selected = [value for value in selected if value is not None]
        if selected:
            summary['expectancy_r_selected_target'] = round(sum(selected) / len(selected), 6)
            positive = sum(max(value, 0) for value in selected)
            negative = -sum(min(value, 0) for value in selected)
            summary['profit_factor_r'] = round(positive / negative, 6) if negative else None
            summary['profit_factor_note'] = ('Sin pérdidas observadas; razón no definida' if not negative
                                             else 'Ganancias/pérdidas en R, con riesgo R constante por operación')
    return summary


def run_backtest(klines, cfg, tick=None):
    """Usa 24h completas para el cambio de 24h y solo velas previas para indicadores."""
    trades, busy_until, open_at_end = [], 0, 0
    if not klines:
        return summarize([], 0, cfg)
    try:
        now_ms = int(klines[-1][6]) + 1
    except (TypeError, ValueError, IndexError, OverflowError):
        out = summarize([], len(klines), cfg)
        out['error'] = 'Formato de velas inválido; no se simula el resultado.'
        return out
    if parse_klines(klines, now_ms) is None:
        out = summarize([], len(klines), cfg)
        out['error'] = 'Velas inválidas, fuera de orden o con huecos; no se simula el resultado.'
        return out
    for i in range(max(WINDOW, MIN_CANDLES, DAY + 1), len(klines)):
        window = klines[i - WINDOW:i]
        close_time = int(window[-1][6])
        entry_time = int(klines[i][0])
        if close_time < busy_until:
            continue
        close = float(window[-1][4])
        ref = float(klines[i - 1 - DAY][4])
        # El open de la vela siguiente es el primer precio ejecutable del modelo;
        # su high/low/close no participa en la decisión.
        ticker = dict(lastPrice=float(klines[i][1]), priceChangePercent=100 * (close / ref - 1))
        if not has_pump(window, ticker, entry_time):
            continue
        row = analyze('BT', window, ticker, tick=tick, now_ms=entry_time, cfg=cfg, require_micro=False)
        if not row or row['status'] != CONFIRMED:
            continue
        outcome = advance(new_outcome(row), klines[i:], now_ms, cfg.track_hours)
        if outcome['closed'] is None:
            open_at_end += 1
            break
        trades.append(outcome)
        busy_until = outcome['closed']
    return summarize(trades, len(klines), cfg, open_at_end)
