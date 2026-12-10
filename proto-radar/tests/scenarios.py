"""Series sintéticas de velas de 5m para pruebas y para el Binance simulado."""
STEP = 300_000


def klines(closes, end_ms, volumes=None, wick=0.001):
    """Construye velas cerradas cuya última vela cierra justo antes de `end_ms`."""
    rows, prev = [], closes[0]
    start = end_ms - len(closes) * STEP
    for i, close in enumerate(closes):
        quote = (volumes[i] if volumes else 100_000.0)
        high, low = max(prev, close) * (1 + wick), min(prev, close) * (1 - wick)
        open_time = start + i * STEP
        rows.append([open_time, f'{prev:.8f}', f'{high:.8f}', f'{low:.8f}', f'{close:.8f}',
                     f'{quote / close:.4f}', open_time + STEP - 1, f'{quote:.4f}', 100, '0', '0', '0'])
        prev = close
    return rows


def flat(n=150, price=1.0):
    return [price] * n


def pump_breakdown():
    """Lateral, pump del 30 %, consolidación y ruptura del soporte con volumen: confirmación."""
    closes = [1.0] * 100 + [1.0 + 0.01 * i for i in range(1, 31)]            # hasta 1.30
    closes += [1.285, 1.29, 1.283, 1.288, 1.282, 1.286, 1.281, 1.285, 1.281, 1.284,
               1.281, 1.283, 1.281, 1.282, 1.281, 1.2805, 1.278, 1.274, 1.269]  # consolidación que se agota
    closes += [1.243]                                                         # ruptura
    volumes = [100_000.0] * 100 + [400_000.0] * 30 + [150_000.0] * 19 + [600_000.0]
    return closes, volumes


def pump_watch():
    """Pump con retroceso controlado pero sin ruptura: vigilancia."""
    closes = [2.0] * 110 + [2.0 + 0.02 * i for i in range(1, 31)]             # hasta 2.60
    closes += [2.57, 2.55, 2.53, 2.52, 2.51, 2.5, 2.5, 2.49, 2.5, 2.49]
    return closes, [200_000.0] * 110 + [700_000.0] * 30 + [300_000.0] * 10
