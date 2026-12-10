"""Seguimiento OHLC conservador; los extremos de una vela no revelan su orden intravela."""
from __future__ import annotations

import math

CANDLE_MS = 300_000


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _quality(o, reason):
    """Una pérdida de cobertura no vuelve a ser válida al llegar velas posteriores."""
    priorities = {'complete': 0, 'entry_partial': 1, 'gap': 2, 'invalid': 3, 'legacy_unverified': 4}
    previous = o.get('data_quality', 'legacy_unverified')
    if priorities.get(reason, 3) >= priorities.get(previous, 3):
        o['data_quality'] = reason
    o['metric_valid'] = False
    o['realized_r_tp1'] = None
    o['net_r'] = None


def _policy_exit(o, index, price, close_time, result, ambiguous=False):
    key = f'tp{index}'
    policy = o.setdefault('policy_results', {}).get(key)
    if policy and policy.get('closed') is not None:
        return
    gross_r = (o['entry'] - price) / o['risk']
    cost_pct = o.get('cost_pct')
    cost_r = cost_pct / (100 * o['risk'] / o['entry']) if cost_pct is not None else None
    policy = dict(closed=close_time, exit_price=price, result=result, gross_r=gross_r,
                  net_r=gross_r - cost_r if cost_r is not None else None, ambiguous=ambiguous)
    o['policy_results'][key] = policy
    if index == 1:
        o.update(tp1_exit_price=price, tp1_closed=close_time, tp1_result=result,
                 realized_r_tp1=policy['net_r'] if o.get('metric_valid') else None)


def _finish(o, price, close_time, result):
    o.update(closed=close_time, result=result, exit_price=price)
    if price is not None:
        o['gross_r'] = (o['entry'] - price) / o['risk']
        cost = o.get('cost_pct')
        o['net_r'] = (o['gross_r'] - cost / (100 * o['risk'] / o['entry'])
                      if o.get('metric_valid') and cost is not None else None)
    return o


def advance(o, klines, now_ms, track_hours=24):
    """Consume velas cerradas de 5m posteriores a la observación y anteriores al horizonte.

    Las políticas TP1/TP2/TP3 son salidas completas independientes, no parciales.
    Si stop y objetivo caben en la misma vela se aplica stop primero, con bandera
    de ambigüedad: no es una afirmación sobre el orden real. Se usan los objetivos
    ajustados al tick del setup. Velas que incluyen tiempo previo a la entrada se
    omiten y su falta de cobertura invalida las métricas de rendimiento.
    """
    if o.get('closed') is not None:
        return o
    entry, risk = _number(o.get('entry')), _number(o.get('risk'))
    if entry is None or risk is None or entry <= 0 or risk <= 0:
        _quality(o, 'invalid')
        o.update(closed=now_ms, result='INVALIDA')
        return o
    if o.get('outcome_version') != 2:
        # Las v3.0 no guardaban los objetivos ajustados ni los costes originales.
        _quality(o, 'legacy_unverified')
        o.update(closed=now_ms, result='LEGACY_NO_VERIFICABLE')
        return o
    raw_targets = o.get('targets', [])
    targets = [_number(x) for x in raw_targets] if isinstance(raw_targets, (list, tuple)) else []
    if (len(targets) != 3 or not all(x is not None and x > 0 for x in targets)
            or any(a <= b for a, b in zip([entry] + targets, targets))):
        _quality(o, 'invalid')
        o.update(closed=now_ms, result='INVALIDA')
        return o
    o['targets'] = targets
    stop = _number(o.get('stop'))
    if stop is None or stop <= entry or not math.isclose(risk, stop - entry, rel_tol=1e-9):
        _quality(o, 'invalid')
        o.update(closed=now_ms, result='INVALIDA')
        return o
    deadline = int(o['opened'] + track_hours * 3_600_000)
    # Último cierre completo antes del horizonte sobre la misma cuadrícula de velas.
    expected_last = o['candle'] + ((deadline - 1 - o['candle']) // CANDLE_MS) * CANDLE_MS
    previous_input_close = None
    for k in klines:
        try:
            open_time, close_time = int(k[0]), int(k[6])
        except (TypeError, ValueError, IndexError, OverflowError):
            _quality(o, 'invalid')
            continue
        if close_time <= o['last_candle'] or close_time >= now_ms:
            continue
        if open_time >= deadline or close_time >= deadline:
            continue  # no usar ninguna parte de una vela que cruza el horizonte
        values = [_number(k[i]) if len(k) > i else None for i in (1, 2, 3, 4)]
        if any(v is None for v in values):
            _quality(o, 'invalid')
            continue
        opened_price, high, low, close = values
        if (min(values) <= 0 or high < max(opened_price, close) or low > min(opened_price, close)
                or close_time - open_time != CANDLE_MS - 1
                or (previous_input_close is not None and close_time <= previous_input_close)):
            _quality(o, 'invalid')
            continue
        previous_input_close = close_time
        if close_time < o['opened']:
            continue
        expected_next = o['last_candle'] + CANDLE_MS
        if close_time != expected_next:
            o['data_gaps'] = o.get('data_gaps', 0) + 1
            _quality(o, 'gap')
        if open_time < o['opened']:
            _quality(o, 'entry_partial')
            o['last_candle'], o['last_close'] = close_time, close
            continue
        o['last_candle'], o['last_close'] = close_time, close
        o['mae_r'] = round(max(o['mae_r'], (high - entry) / risk), 6)
        if high >= o['stop']:
            unresolved_hits = [i for i, target in enumerate(targets, 1)
                               if low <= target and not o['policy_results'].get(f'tp{i}', {}).get('closed')]
            ambiguous = bool(unresolved_hits)
            if ambiguous:
                o['ambiguous'], o['ambiguous_candles'] = True, o.get('ambiguous_candles', 0) + 1
            # Un gap por encima del stop no se rellena mágicamente al precio del stop.
            stop_fill = max(o['stop'], opened_price)
            for i in (1, 2, 3):
                _policy_exit(o, i, stop_fill, close_time, 'STOP', i in unresolved_hits)
            result = 'STOP' if not o['tp_hit'] else f"TP{o['tp_hit']}+STOP"
            return _finish(o, stop_fill, close_time, result)
        favorable = (entry - low) / risk
        o['mfe_r'] = round(max(o['mfe_r'], favorable), 6)
        for i, target in enumerate(targets, 1):
            if low <= target:
                o['tp_hit'] = max(o['tp_hit'], i)
                _policy_exit(o, i, target, close_time, f'TP{i}')
        if o['tp_hit'] >= 3:
            return _finish(o, targets[2], close_time, 'TP3')
    if now_ms >= deadline:
        if o['last_candle'] != expected_last or _number(o.get('last_close')) is None:
            _quality(o, 'gap')
            return _finish(o, None, deadline, 'DATOS_INCOMPLETOS')
        # La salida temporal usa el último cierre completo <= horizonte; jamás -1R inventado.
        for i in (1, 2, 3):
            _policy_exit(o, i, o['last_close'], o['last_candle'], 'EXPIRADA')
        result = f"TP{o['tp_hit']}" if o['tp_hit'] else 'EXPIRADA'
        return _finish(o, o['last_close'], o['last_candle'], result)
    return o


def new_outcome(row):
    """Congela niveles y costes del momento de la señal; no los recalcula al cerrarla."""
    entry, stop = float(row['live']), float(row['stop'])
    raw_targets = row.get('targets', [])
    targets = [_number(x) for x in raw_targets] if isinstance(raw_targets, (list, tuple)) else []
    costs = _number(row.get('cost_pct'))
    valid = bool(len(targets) == 3 and all(x is not None and x > 0 for x in targets)
                 and costs is not None and costs >= 0 and stop > entry > 0)
    return dict(
        symbol=row['symbol'], candle=row['candle'], entry=entry, stop=stop,
        risk=stop - entry, opened=row['observed'], last_candle=row['candle'],
        closed=None, result=None, tp_hit=0, mfe_r=0.0, mae_r=0.0, score=row['score'],
        outcome_version=2, targets=targets, cost_pct=costs, rr_target=row.get('rr_target', 2),
        metric_valid=valid, data_quality='complete' if valid else 'invalid', data_gaps=0,
        ambiguous=False, ambiguous_candles=0, last_close=None, policy_results={},
        realized_r_tp1=None, tp1_exit_price=None, tp1_closed=None, tp1_result=None,
        exit_price=None, gross_r=None, net_r=None,
        path_assumption='stop_first_if_same_bar',
        expiry_policy='last_full_close_before_horizon',
        excursion_basis='OHLC_extremes_not_intrabar_execution',
    )
