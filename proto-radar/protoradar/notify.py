"""Avisos por Telegram. El token nunca se registra en logs ni en mensajes de error."""
from __future__ import annotations

import logging
import urllib.parse
import urllib.request

log = logging.getLogger('radar.telegram')


def signal_message(row, scan_complete=True):
    targets = ' / '.join(f'{t:.8g}' for t in row['targets']) or 'N/D'
    rr = ' / '.join(f'{x:g}' for x in row.get('net_rr', [])) or 'N/D'
    context = '' if scan_complete else 'OBSERVACIÓN GUARDADA EN BARRIDO PARCIAL. Requiere verificar datos actuales antes de considerar una entrada.\n'
    policy = (f"Filtro neto aplicado a TP{row['rr_target']}; mínimo {row['min_net_rr']:g}.\n"
              if row.get('rr_target') is not None and row.get('min_net_rr') is not None else '')
    return (context + f"PROTO RADAR | {row['symbol']} | {row['status']} | {row['score']}/100 ({row['grade']})\n"
            f"Observado: {row['live']:.8g} | Stop hipotético: {row['stop']:.8g} ({row['riskpct']:.2f}%)\n"
            f"Objetivos hipotéticos: {targets}\nR:R neto estimado: {rr}\n"
            + policy + ', '.join(row['reasons'])
            + '\nExperimental. No es recomendación de inversión.')


def outcome_message(o):
    head = f"PROTO RADAR | {o['symbol']} | Seguimiento cerrado: {o['result']}\n"
    if not o.get('metric_valid'):
        return head + f"Cobertura no verificable ({o.get('data_quality', 'unknown')}). Excluido de las métricas de rendimiento."
    caveat = '\nOrden intravela ambiguo: se supone stop primero.' if o.get('ambiguous') else ''
    return head + f"Extremos OHLC: MFE {o['mfe_r']:.2f}R | MAE {o['mae_r']:.2f}R. Resultado simulado." + caveat


class Telegram:
    def __init__(self, cfg, opener=urllib.request.urlopen):
        self.cfg = cfg
        self._opener = opener
        self.sent = 0
        self.failed = 0

    def send(self, text):
        """Envía un mensaje. Devuelve True si Telegram lo aceptó. Entrega no garantizada."""
        if not self.cfg.telegram_enabled:
            return False
        url = 'https://api.telegram.org/bot' + self.cfg.telegram_token + '/sendMessage'
        body = urllib.parse.urlencode({'chat_id': self.cfg.telegram_chat, 'text': text[:4000],
                                       'disable_web_page_preview': 'true'}).encode()
        try:
            with self._opener(urllib.request.Request(url, data=body), timeout=10) as r:
                r.read()
            self.sent += 1
            return True
        except Exception as e:  # nunca se imprime la URL: contiene el token
            self.failed += 1
            log.warning('Telegram: entrega no confirmada (%s)', type(e).__name__)
            return False
