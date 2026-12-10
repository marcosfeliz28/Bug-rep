"""Configuración validada: variables de entorno, archivo .env y valores por defecto."""
from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / 'web'
LOCAL_HOSTS = ('127.0.0.1', 'localhost', '::1')
TOKEN_RE = re.compile(r'^\d{5,}:[A-Za-z0-9_-]{30,}$')
CHAT_RE = re.compile(r'^(-?\d{3,}|@[A-Za-z0-9_]{4,})$')


class ConfigError(ValueError):
    """Valor de configuración inválido; el mensaje es apto para mostrar al usuario."""


def _env_value(value, key):
    """Valores literales; # inicia comentario fuera de comillas y tras espacio.

    No expande variables, ejecuta comandos ni interpreta barras de rutas Windows.
    """
    value = value.strip()
    if not value:
        return ''
    if value[0] in ('"', "'"):
        quote = value[0]
        for i in range(1, len(value)):
            if value[i] != quote:
                continue
            suffix = value[i + 1:].strip()
            if suffix and not suffix.startswith('#'):
                raise ConfigError(f'{key}: texto después del valor entre comillas')
            return value[1:i]
        raise ConfigError(f'{key}: comillas sin cerrar')
    if value.startswith('#'):
        return ''
    return re.split(r'\s+#', value, maxsplit=1)[0].rstrip()


def load_env_file(path: Path, environ=os.environ) -> int:
    """Carga líneas CLAVE=VALOR sin pisar variables ya definidas. Devuelve cuántas cargó."""
    if not path.is_file():
        return 0
    loaded = 0
    for raw in path.read_text(encoding='utf-8-sig').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) and key not in environ:
            environ[key] = _env_value(value, key)
            loaded += 1
    return loaded


def _number(env, name, default, low, high, cast=float):
    raw = env.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        value = cast(str(raw).strip())
    except ValueError:
        raise ConfigError(f'{name}={raw!r} no es un número válido') from None
    if value != value or not low <= value <= high:
        raise ConfigError(f'{name}={raw!r} fuera de rango ({low} a {high})')
    return value


@dataclass(frozen=True)
class Config:
    host: str = '127.0.0.1'
    port: int = 8765
    scan_seconds: int = 60
    min_volume: float = 1_000_000.0
    db_path: str = str(ROOT / 'radar.sqlite')
    api_base: str = 'https://fapi.binance.com'
    hot_count: int = 15            # plazas reservadas para líderes de subida 24h
    rebound_count: int = 5         # plazas adicionales por rebote desde mínimo 24h
    rotate_count: int = 10         # símbolos del resto analizados por rotación
    retention_days: int = 30
    weight_limit: int = 1200       # pausa preventiva al alcanzar este peso por minuto
    data_limit_5m: int = 700        # cuota preventiva independiente /futures/data/*
    request_gap_ms: int = 100      # separación mínima entre peticiones
    retries: int = 2               # reintentos ante fallos transitorios de red o 5xx
    confirm_score: int = 70
    alert_min_score: int = 70
    alert_cooldown_min: int = 30
    fee_pct: float = 0.05          # comisión taker por lado, en %
    slippage_pct: float = 0.02     # deslizamiento estimado por lado, en %
    max_stop_pct: float = 6.0
    min_net_rr: float = 1.0        # recompensa/riesgo neto mínimo en el objetivo elegido
    rr_target: int = 2             # objetivo fijo (TP1/TP2/TP3) para evaluar MIN_NET_RR
    pull_min: float = 3.0
    pull_max: float = 12.0
    min_listing_days: int = 7
    track_hours: int = 24          # horas de seguimiento MFE/MAE por señal
    track_max: int = 10            # máximo de peticiones extra de seguimiento por ciclo
    track_trade_pages: int = 20    # límite persistido de páginas aggTrades por entrada
    telegram_token: str = ''
    telegram_chat: str = ''
    log_level: str = 'INFO'

    @property
    def cost_pct(self) -> float:
        """Coste estimado de ida y vuelta (comisiones más deslizamiento), en %."""
        return 2 * (self.fee_pct + self.slippage_pct)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_token and self.telegram_chat)

    @property
    def warnings(self) -> tuple[str, ...]:
        """Combinaciones válidas que pueden dejar el radar sin confirmaciones."""
        if self.rr_target == 1 and self.min_net_rr >= 1 and self.cost_pct > 0:
            return ('RR_TARGET=1 y MIN_NET_RR>=1 con costes positivos pueden bloquear '
                    'todas las confirmaciones: el TP1 bruto es 1R antes de costes. '
                    'Revise conscientemente el objetivo o el piso neto.',)
        return ()

    def with_overrides(self, **changes) -> 'Config':
        return replace(self, **{k: v for k, v in changes.items() if v is not None})

    @classmethod
    def from_env(cls, env=os.environ) -> 'Config':
        d = cls()
        host = env.get('HOST', d.host).strip() or d.host
        if host not in LOCAL_HOSTS:
            raise ConfigError('HOST solo admite localhost; para acceso remoto use un proxy autenticado con TLS')
        api_base = env.get('RADAR_API_BASE', d.api_base).strip().rstrip('/')
        try:
            url = urllib.parse.urlsplit(api_base)
            valid_api = (bool(url.hostname) and not any(c.isspace() for c in api_base)
                         and url.username is None and url.password is None
                         and not (url.path or url.query or url.fragment)
                         and (url.port is None or 1 <= url.port <= 65535)
                         and (url.scheme == 'https' or
                              (url.scheme == 'http' and url.hostname in LOCAL_HOSTS)))
        except ValueError:
            valid_api = False
        if not valid_api:
            raise ConfigError('RADAR_API_BASE debe ser https:// o http://loopback para pruebas, sin ruta ni credenciales')
        token = env.get('TELEGRAM_BOT_TOKEN', '').strip()
        chat = env.get('TELEGRAM_CHAT_ID', '').strip()
        if bool(token) != bool(chat):
            raise ConfigError('Telegram requiere TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID a la vez')
        if token and not TOKEN_RE.match(token):
            raise ConfigError('TELEGRAM_BOT_TOKEN no tiene el formato esperado')
        if chat and not CHAT_RE.match(chat):
            raise ConfigError('TELEGRAM_CHAT_ID no tiene el formato esperado')
        level = env.get('LOG_LEVEL', d.log_level).strip().upper()
        if level not in ('DEBUG', 'INFO', 'WARNING', 'ERROR'):
            raise ConfigError('LOG_LEVEL debe ser DEBUG, INFO, WARNING o ERROR')
        pull_min = _number(env, 'PULL_MIN', d.pull_min, 0.5, 30)
        pull_max = _number(env, 'PULL_MAX', d.pull_max, 1, 50)
        if pull_min >= pull_max:
            raise ConfigError('PULL_MIN debe ser menor que PULL_MAX')
        return cls(
            host=host,
            port=_number(env, 'PORT', d.port, 1024, 65535, int),
            scan_seconds=_number(env, 'SCAN_SECONDS', d.scan_seconds, 30, 3600, int),
            min_volume=_number(env, 'MIN_VOLUME', d.min_volume, 0, 1e12),
            db_path=env.get('RADAR_DB', d.db_path).strip() or d.db_path,
            api_base=api_base,
            hot_count=_number(env, 'HOT_COUNT', d.hot_count, 1, 40, int),
            rebound_count=_number(env, 'REBOUND_COUNT', d.rebound_count, 0, 40, int),
            rotate_count=_number(env, 'ROTATE_COUNT', d.rotate_count, 0, 40, int),
            retention_days=_number(env, 'RETENTION_DAYS', d.retention_days, 1, 365, int),
            weight_limit=_number(env, 'WEIGHT_LIMIT', d.weight_limit, 100, 2000, int),
            data_limit_5m=_number(env, 'DATA_LIMIT_5M', d.data_limit_5m, 1, 1000, int),
            request_gap_ms=_number(env, 'REQUEST_GAP_MS', d.request_gap_ms, 0, 5000, int),
            retries=_number(env, 'RETRIES', d.retries, 0, 5, int),
            confirm_score=_number(env, 'CONFIRM_SCORE', d.confirm_score, 40, 100, int),
            alert_min_score=_number(env, 'ALERT_MIN_SCORE', d.alert_min_score, 0, 100, int),
            alert_cooldown_min=_number(env, 'ALERT_COOLDOWN_MIN', d.alert_cooldown_min, 0, 1440, int),
            fee_pct=_number(env, 'FEE_PCT', d.fee_pct, 0, 1),
            slippage_pct=_number(env, 'SLIPPAGE_PCT', d.slippage_pct, 0, 1),
            max_stop_pct=_number(env, 'MAX_STOP_PCT', d.max_stop_pct, 0.5, 20),
            min_net_rr=_number(env, 'MIN_NET_RR', d.min_net_rr, 0.1, 10),
            rr_target=_number(env, 'RR_TARGET', d.rr_target, 1, 3, int),
            pull_min=pull_min,
            pull_max=pull_max,
            min_listing_days=_number(env, 'MIN_LISTING_DAYS', d.min_listing_days, 0, 365, int),
            track_hours=_number(env, 'TRACK_HOURS', d.track_hours, 1, 168, int),
            track_max=_number(env, 'TRACK_MAX', d.track_max, 0, 30, int),
            track_trade_pages=_number(env, 'TRACK_TRADE_PAGES', d.track_trade_pages, 1, 200, int),
            telegram_token=token,
            telegram_chat=chat,
            log_level=level,
        )
