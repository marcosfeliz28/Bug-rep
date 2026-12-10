"""Seguimiento modelado: trades en la entrada parcial y OHLC después.

Una vela OHLC no demuestra el orden de sus extremos. La primera fracción de
vela exige cobertura completa de aggTrades; las siguientes conservan el
supuesto explícito de stop primero cuando el orden es ambiguo.
"""
from __future__ import annotations

import math

CANDLE_MS = 300_000
PENDING_QUALITIES = {'pending_initial', 'pending_candles'}


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _integer(value):
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
        return result if str(value) == str(result) or value == result else None
    except (ValueError, TypeError, OverflowError):
        return None


def _quality(o, reason):
    """Registra una falta irreversible; una espera temporal usa _pending()."""
    priorities = {'complete': 0, 'entry_partial': 1, 'gap': 2,
                  'invalid': 3, 'legacy_unverified': 4}
    previous = o.get('quality_issue') or o.get('data_quality', 'complete')
    if priorities.get(reason, 3) >= priorities.get(previous, 0):
        o['quality_issue'] = reason
        o['data_quality'] = reason
    o['metric_valid'] = False
    o['coverage_status'] = 'unverifiable'
    o['coverage_pending'] = False
    o['realized_r_tp1'] = None
    o['net_r'] = None


def _pending(o, reason, kind='pending_candles', needed_ms=None):
    """No adelanta el cursor ni convierte la falta de descarga en una pérdida."""
    o.update(coverage_status=kind, coverage_pending=True,
             coverage_reason=reason, metric_valid=False,
             realized_r_tp1=None, net_r=None)
    if not o.get('quality_issue'):
        o['data_quality'] = kind
    if needed_ms is not None:
        o['coverage_needed_ms'] = needed_ms


def _covered(o):
    o.update(coverage_pending=False, coverage_reason=None)
    o.pop('coverage_needed_ms', None)
    if o.get('quality_issue'):
        o.update(coverage_status='unverifiable', metric_valid=False,
                 data_quality=o['quality_issue'])
        return
    o.update(coverage_status='complete', metric_valid=True, data_quality='complete')
    tp1 = o.get('policy_results', {}).get('tp1', {})
    if tp1.get('closed') is not None:
        o['realized_r_tp1'] = tp1.get('net_r')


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
    o.update(closed=close_time, result=result, exit_price=price, coverage_pending=False)
    if price is not None:
        o['gross_r'] = (o['entry'] - price) / o['risk']
        cost = o.get('cost_pct')
        o['net_r'] = (o['gross_r'] - cost / (100 * o['risk'] / o['entry'])
                      if o.get('metric_valid') and cost is not None else None)
    return o


def _finish_missing(o, now_ms, deadline, reason):
    _quality(o, 'gap')
    o.update(coverage_status='unverifiable', coverage_reason=reason)
    return _finish(o, None, min(now_ms, deadline), 'DATOS_INCOMPLETOS')


def _initialize_coverage(o):
    """Conserva la evidencia v2; nunca rehabilita entry_partial ya consumido."""
    if 'quality_issue' not in o:
        quality = o.get('data_quality')
        o['quality_issue'] = (quality if quality not in ({'complete'} | PENDING_QUALITIES)
                              else None)
        if not o.get('metric_valid') and not quality:
            o['quality_issue'] = 'legacy_unverified'
    first_close = (o['opened'] // CANDLE_MS + 1) * CANDLE_MS - 1
    if 'initial_coverage_done' not in o:
        untouched = (o.get('last_candle') == o['candle']
                     and o.get('last_close') is None and not o.get('policy_results'))
        if untouched:
            # El candle de la señal puede ser antiguo por latencia de adquisición.
            o['last_candle'] = o['opened'] // CANDLE_MS * CANDLE_MS - 1
        o['initial_coverage_done'] = (o['opened'] % CANDLE_MS == 0
                                      or o['last_candle'] >= first_close)
        o['tracking_model_version'] = 3
    o.setdefault('entry_boundary_end_ms', first_close)
    o.setdefault('coverage_through_ms', max(o['opened'] - 1, o['last_candle']))
    o.setdefault('coverage_pending', False)
    o.setdefault('policy_results', {})
    o.setdefault('data_gaps', 0)


def _validated_initial(packet, o, now_ms):
    """Valida intervalo, corte, terminación y continuidad de IDs otra vez.

    El descargador prueba el agotamiento de páginas. Un booleano complete sin
    intervalo y terminación comprobables no constituye evidencia suficiente.
    """
    if not isinstance(packet, dict):
        return None, 'initial_trades_not_fetched'
    if packet.get('complete') is not True:
        return None, packet.get('reason') or 'initial_pagination_incomplete'
    start, end = o['opened'], o['entry_boundary_end_ms']
    if (_integer(packet.get('start_ms')) != start
            or _integer(packet.get('end_ms')) != end):
        return None, 'initial_interval_mismatch'
    asof = _integer(packet.get('asof_ms'))
    if asof is None or min(asof, now_ms) <= end:
        return None, 'initial_window_not_closed'
    if packet.get('terminal_reason') not in {'short_page', 'empty_page', 'past_end'}:
        return None, 'initial_terminal_proof_missing'
    trades = packet.get('trades')
    if not isinstance(trades, (list, tuple)):
        return None, 'initial_trades_invalid'
    parsed = []
    previous_id, previous_time = None, None
    for trade in trades:
        if not isinstance(trade, dict):
            return None, 'initial_trades_invalid'
        trade_id, timestamp = _integer(trade.get('a')), _integer(trade.get('T'))
        price = _number(trade.get('p'))
        if (trade_id is None or trade_id < 0 or timestamp is None
                or not start <= timestamp <= end or price is None or price <= 0):
            return None, 'initial_trades_invalid'
        if previous_id is not None and trade_id != previous_id + 1:
            return None, 'initial_trade_id_gap'
        if previous_time is not None and timestamp < previous_time:
            return None, 'initial_trade_time_regression'
        parsed.append((trade_id, timestamp, price))
        previous_id, previous_time = trade_id, timestamp
    return parsed, None


def _initial_trades(o, packet, trades):
    """Procesa únicamente prints desde la observación, en orden por ID."""
    o['initial_coverage_done'] = True
    o['initial_coverage_evidence'] = dict(
        method='aggTrades', start_ms=o['opened'], end_ms=o['entry_boundary_end_ms'],
        asof_ms=packet['asof_ms'], trade_count=len(trades),
        first_id=trades[0][0] if trades else None,
        last_id=trades[-1][0] if trades else None,
        first_trade_ms=trades[0][1] if trades else None,
        last_trade_ms=trades[-1][1] if trades else None,
        terminal_reason=packet['terminal_reason'], page_count=packet.get('page_count'),
    )
    o['last_candle'] = o['entry_boundary_end_ms']
    # Un intervalo probado sin prints conserva el precio inicial del modelo;
    # no inventa una operación ni afirma observar un cierre de mercado.
    o['last_close'] = o['entry']
    _covered(o)
    for _trade_id, timestamp, price in trades:
        o['coverage_through_ms'] = timestamp
        o['last_close'] = price
        o['mae_r'] = round(max(o['mae_r'], (price - o['entry']) / o['risk']), 6)
        o['mfe_r'] = round(max(o['mfe_r'], (o['entry'] - price) / o['risk']), 6)
        if price >= o['stop']:
            for index in (1, 2, 3):
                _policy_exit(o, index, price, timestamp, 'STOP')
            result = 'STOP' if not o['tp_hit'] else f"TP{o['tp_hit']}+STOP"
            return _finish(o, price, timestamp, result)
        for index, target in enumerate(o['targets'], 1):
            if price <= target:
                o['tp_hit'] = max(o['tp_hit'], index)
                _policy_exit(o, index, target, timestamp, f'TP{index}')
        if o['tp_hit'] >= 3:
            return _finish(o, o['targets'][2], timestamp, 'TP3')
    o['coverage_through_ms'] = o['entry_boundary_end_ms']
    return o


def _candle_map(klines, after, before):
    """Prepara velas completas; duplicados distintos no se resuelven arbitrariamente."""
    candles, invalid = {}, False
    for k in klines:
        try:
            open_time, close_time = _integer(k[0]), _integer(k[6])
        except (TypeError, IndexError, KeyError):
            invalid = True
            continue
        if open_time is None or close_time is None:
            invalid = True
            continue
        if close_time <= after or close_time >= before:
            continue
        try:
            values = [_number(k[i]) for i in (1, 2, 3, 4)]
        except (TypeError, IndexError, KeyError):
            invalid = True
            continue
        if (any(v is None or v <= 0 for v in values)
                or close_time - open_time != CANDLE_MS - 1
                or open_time % CANDLE_MS != 0):
            invalid = True
            continue
        opened_price, high, low, close = values
        if high < max(opened_price, close, low) or low > min(opened_price, close, high):
            invalid = True
            continue
        candle = (open_time, close_time, opened_price, high, low, close)
        if close_time in candles and candles[close_time] != candle:
            candles[close_time] = None
            invalid = True
        else:
            candles[close_time] = candle
    return candles, invalid


def _full_candle(o, candle):
    _open_time, close_time, opened_price, high, low, close = candle
    o.update(last_candle=close_time, last_close=close, coverage_through_ms=close_time)
    o['mae_r'] = round(max(o['mae_r'], (high - o['entry']) / o['risk']), 6)
    if high >= o['stop']:
        unresolved_hits = [i for i, target in enumerate(o['targets'], 1)
                           if low <= target
                           and o['policy_results'].get(f'tp{i}', {}).get('closed') is None]
        if unresolved_hits:
            o['ambiguous'] = True
            o['ambiguous_candles'] = o.get('ambiguous_candles', 0) + 1
        stop_fill = max(o['stop'], opened_price)
        for i in (1, 2, 3):
            _policy_exit(o, i, stop_fill, close_time, 'STOP', i in unresolved_hits)
        result = 'STOP' if not o['tp_hit'] else f"TP{o['tp_hit']}+STOP"
        return _finish(o, stop_fill, close_time, result)
    o['mfe_r'] = round(max(o['mfe_r'], (o['entry'] - low) / o['risk']), 6)
    for i, target in enumerate(o['targets'], 1):
        if low <= target:
            o['tp_hit'] = max(o['tp_hit'], i)
            _policy_exit(o, i, target, close_time, f'TP{i}')
    if o['tp_hit'] >= 3:
        return _finish(o, o['targets'][2], close_time, 'TP3')
    return o


def advance(o, klines, now_ms, track_hours=24, *, initial_coverage=None,
            coverage_asof_ms=None, finalize_missing=False):
    """Avanza con cobertura contigua y un corte temporal único.

    initial_coverage prueba todos los aggTrades de [opened, fin de primera vela].
    complete=False nunca permite saltar a velas posteriores. coverage_asof_ms
    impide vencer usando un reloj posterior al empleado al descargar. Una
    descarga retrasada queda pendiente incluso después del horizonte.
    finalize_missing se reserva para evidencia irrecuperable, nunca una pausa API.
    El horizonte se congela en la señal o en el primer avance de un registro
    antiguo; cambiar la configuración no altera resultados ya en seguimiento.

    La expiración usa el último cierre completo anterior al horizonte. Una
    entrada a mitad de vela puede cerrar hasta cinco minutos antes de cumplir
    exactamente track_hours; no usa la fracción final ni inventa su trayectoria.
    """
    if o.get('closed') is not None:
        return o
    now_ms = _integer(now_ms)
    asof = _integer(coverage_asof_ms) if coverage_asof_ms is not None else now_ms
    if now_ms is None or asof is None:
        raise ValueError('El corte temporal debe ser un entero en ms')
    now_ms = min(now_ms, asof)
    entry, risk, stop = (_number(o.get(k)) for k in ('entry', 'risk', 'stop'))
    if (entry is None or risk is None or stop is None or entry <= 0 or risk <= 0
            or stop <= entry or not math.isclose(risk, stop - entry, rel_tol=1e-9)):
        _quality(o, 'invalid')
        return _finish(o, None, now_ms, 'INVALIDA')
    if o.get('outcome_version') not in (2, 3):
        _quality(o, 'legacy_unverified')
        return _finish(o, None, now_ms, 'LEGACY_NO_VERIFICABLE')
    raw_targets = o.get('targets', [])
    targets = [_number(x) for x in raw_targets] if isinstance(raw_targets, (list, tuple)) else []
    opened = _integer(o.get('opened'))
    had_frozen_horizon = 'track_hours' in o
    hours, costs = _number(o.get('track_hours', track_hours)), _number(o.get('cost_pct'))
    if (len(targets) != 3 or not all(x is not None and x > 0 for x in targets)
            or any(a <= b for a, b in zip([entry] + targets, targets))
            or opened is None or hours is None or hours <= 0 or costs is None or costs < 0):
        _quality(o, 'invalid')
        return _finish(o, None, now_ms, 'INVALIDA')
    o.update(entry=entry, risk=risk, stop=stop, opened=opened, targets=targets, cost_pct=costs)
    _initialize_coverage(o)
    if not had_frozen_horizon:
        o['track_hours'] = hours
        o['horizon_source'] = 'first_advance_configuration'
    deadline = int(opened + hours * 3_600_000)
    expected_last = deadline // CANDLE_MS * CANDLE_MS - 1
    o['expiry_boundary_ms'] = expected_last
    if o['last_candle'] > expected_last:
        # Un registro antiguo no dice cuál era su horizonte. No rebobinar
        # extremos/cierres ya consumidos para encajarlo en la configuración nueva.
        reason = ('horizon_unknown_after_progress' if not had_frozen_horizon
                  else 'progress_after_frozen_horizon')
        _quality(o, 'legacy_unverified' if not had_frozen_horizon else 'invalid')
        o['coverage_reason'] = reason
        return _finish(o, None, now_ms, 'DATOS_INCOMPLETOS')
    if not o['initial_coverage_done']:
        if now_ms <= o['entry_boundary_end_ms']:
            _pending(o, 'initial_window_not_closed', 'pending_initial', o['entry_boundary_end_ms'])
            return (_finish_missing(o, now_ms, deadline, 'initial_window_unavailable')
                    if finalize_missing else o)
        packet = initial_coverage if initial_coverage is not None else o.get('entry_coverage')
        trades, reason = _validated_initial(packet, o, now_ms)
        if reason:
            _pending(o, reason, 'pending_initial', o['entry_boundary_end_ms'])
            return _finish_missing(o, now_ms, deadline, reason) if finalize_missing else o
        if expected_last < o['entry_boundary_end_ms']:
            _pending(o, 'horizon_before_initial_close', 'pending_initial')
            return (_finish_missing(o, now_ms, deadline, 'horizon_before_initial_close')
                    if finalize_missing else o)
        if initial_coverage is not None:
            o['entry_coverage'] = initial_coverage
        _initial_trades(o, packet, trades)
        if o['closed'] is not None:
            return o
    _covered(o)
    required_until = min(expected_last, now_ms // CANDLE_MS * CANDLE_MS - 1)
    candles, invalid = _candle_map(klines, o['last_candle'], min(now_ms, deadline))
    while o['last_candle'] < required_until:
        expected_next = o['last_candle'] + CANDLE_MS
        candle = candles.get(expected_next)
        if candle is None:
            if o.get('last_gap_ms') != expected_next:
                o['data_gaps'] += 1
                o['last_gap_ms'] = expected_next
            reason = 'invalid_candle' if invalid else 'closed_candles_not_fetched'
            _pending(o, reason, needed_ms=expected_next)
            return _finish_missing(o, now_ms, deadline, reason) if finalize_missing else o
        _full_candle(o, candle)
        if o['closed'] is not None:
            return o
    if now_ms >= deadline:
        if o['last_candle'] != expected_last or _number(o.get('last_close')) is None:
            _pending(o, 'expiry_close_not_fetched', needed_ms=expected_last)
            return (_finish_missing(o, now_ms, deadline, 'expiry_close_not_fetched')
                    if finalize_missing else o)
        for i in (1, 2, 3):
            _policy_exit(o, i, o['last_close'], o['last_candle'], 'EXPIRADA')
        result = f"TP{o['tp_hit']}" if o['tp_hit'] else 'EXPIRADA'
        return _finish(o, o['last_close'], o['last_candle'], result)
    return o


def new_outcome(row):
    """Congela niveles, costes y horizonte informado; candle solo identifica la señal."""
    entry, stop = float(row['live']), float(row['stop'])
    opened = int(row['observed'])
    raw_targets = row.get('targets', [])
    targets = [_number(x) for x in raw_targets] if isinstance(raw_targets, (list, tuple)) else []
    costs = _number(row.get('cost_pct'))
    valid = bool(len(targets) == 3 and all(x is not None and x > 0 for x in targets)
                 and costs is not None and costs >= 0 and stop > entry > 0)
    initial_pending = opened % CANDLE_MS != 0
    quality = ('pending_initial' if initial_pending else 'complete') if valid else 'invalid'
    outcome = dict(
        symbol=row['symbol'], candle=row['candle'], entry=entry, stop=stop,
        risk=stop - entry, opened=opened, last_candle=opened // CANDLE_MS * CANDLE_MS - 1,
        closed=None, result=None, tp_hit=0, mfe_r=0.0, mae_r=0.0, score=row['score'],
        outcome_version=3, tracking_model_version=3, targets=targets, cost_pct=costs,
        rr_target=row.get('rr_target', 2), metric_valid=valid and not initial_pending,
        data_quality=quality, quality_issue=None if valid else 'invalid', data_gaps=0,
        initial_coverage_done=not initial_pending,
        entry_boundary_end_ms=(opened // CANDLE_MS + 1) * CANDLE_MS - 1,
        coverage_status=quality if valid else 'unverifiable',
        coverage_pending=bool(valid and initial_pending),
        coverage_reason='initial_trades_not_fetched' if initial_pending else None,
        coverage_through_ms=opened - 1,
        ambiguous=False, ambiguous_candles=0, last_close=None, policy_results={},
        realized_r_tp1=None, tp1_exit_price=None, tp1_closed=None, tp1_result=None,
        exit_price=None, gross_r=None, net_r=None,
        path_assumption='aggTrades_initial_then_stop_first_if_same_bar',
        expiry_policy='last_full_close_before_horizon',
        excursion_basis='aggTrades_initial_then_OHLC_extremes_not_intrabar_execution',
    )
    if 'track_hours' in row:
        outcome['track_hours'] = _number(row['track_hours'])
        outcome['horizon_source'] = 'signal'
    return outcome
