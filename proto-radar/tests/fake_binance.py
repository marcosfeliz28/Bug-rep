"""Binance simulado para pruebas locales y demostración sin red.

Uso: python -m tests.fake_binance [puerto]   y luego   RADAR_API_BASE=http://127.0.0.1:PUERTO python radar.py
"""
import json
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .scenarios import STEP, flat, klines, pump_breakdown, pump_watch

SYMBOLS = {
    # símbolo: (serie, cambio 24h, funding, ajuste OI, ratio taker, días listado)
    'PUMPUSDT': (pump_breakdown, 31.0, 0.0100, 0.98, 0.85, 400),
    'WATCHUSDT': (pump_watch, 26.0, 0.0050, 1.02, 1.10, 400),
    'SQUEEZEUSDT': (pump_breakdown, 33.0, -0.2500, 1.20, 0.90, 400),
    'NEWUSDT': (pump_breakdown, 45.0, 0.0100, 0.97, 0.80, 2),
    'BTCUSDT': (lambda: (flat(150, 97000.0), None), 1.2, 0.0100, 1.0, 1.0, 2000),
    'ETHUSDT': (lambda: (flat(150, 3600.0), None), 0.8, 0.0100, 1.0, 1.0, 2000),
}


def payload(path, q, now):
    s = q.get('symbol', [''])[0]
    end = now - now % STEP  # la última vela cerrada termina en el último múltiplo de 5 min
    if path == '/fapi/v1/time':
        return {'serverTime': now}
    if path == '/fapi/v1/exchangeInfo':
        return {'symbols': [dict(symbol=k, status='TRADING', contractType='PERPETUAL', quoteAsset='USDT',
                                 onboardDate=now - v[5] * 86_400_000,
                                 filters=[dict(filterType='PRICE_FILTER', tickSize='0.0001')]) for k, v in SYMBOLS.items()]}
    if path == '/fapi/v1/ticker/24hr':
        return [dict(symbol=k, priceChangePercent=str(v[1]), quoteVolume='50000000', closeTime=now,
                     highPrice=str(max(v[0]()[0]) * 1.001), lowPrice=str(min(v[0]()[0]) * 0.999),
                     lastPrice=str(v[0]()[0][-1])) for k, v in SYMBOLS.items()]
    if path == '/fapi/v1/premiumIndex':
        return [dict(symbol=k, lastFundingRate=str(v[2] / 100), markPrice=str(v[0]()[0][-1]),
                     nextFundingTime=now + 3 * 3_600_000) for k, v in SYMBOLS.items()]
    if s not in SYMBOLS:
        return None
    closes, volumes = SYMBOLS[s][0]()
    if path == '/fapi/v1/klines':
        return klines(closes, end, volumes)
    if path == '/futures/data/openInterestHist':
        return [dict(sumOpenInterest=str(1000 * (1 + (SYMBOLS[s][3] - 1) * i / 12)), sumOpenInterestValue='25000000')
                for i in range(13)]
    if path == '/futures/data/takerlongshortRatio':
        return [dict(buySellRatio=str(SYMBOLS[s][4]))] * 3
    if path == '/fapi/v1/ticker/bookTicker':
        return dict(bidPrice=str(closes[-1] * 0.9989), askPrice=str(closes[-1] * 0.9991))
    if path in ('/fapi/v1/ticker/price', '/fapi/v2/ticker/price'):
        return dict(price=str(closes[-1] * 0.999))
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        data = payload(url.path, urllib.parse.parse_qs(url.query), int(time.time() * 1000))
        body = json.dumps(data if data is not None else {'msg': 'not found'}).encode()
        self.send_response(200 if data is not None else 404)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-MBX-USED-WEIGHT-1M', '42')
        self.end_headers()
        self.wfile.write(body)


def make(port=0):
    return ThreadingHTTPServer(('127.0.0.1', port), Handler)


if __name__ == '__main__':
    server = make(int(sys.argv[1]) if len(sys.argv) > 1 else 8799)
    print(f'Binance simulado en http://127.0.0.1:{server.server_port}', flush=True)
    server.serve_forever()
