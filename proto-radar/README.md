# PROTO SHORT RADAR 3.0

Radar experimental de **solo lectura** para futuros USDⓈ-M de Binance: detecta monedas que acaban de
subir con fuerza y evalúa señales de agotamiento para un posible short. No ejecuta órdenes, no necesita
claves de Binance y solo escucha en `localhost`.

> No es asesoramiento financiero. El score no es una probabilidad, los umbrales no están calibrados y
> los stops y objetivos son hipotéticos. No use dinero real basándose únicamente en este software.

## Uso

Requiere Python 3.10 o superior y conexión a internet. No tiene dependencias externas.

| Sistema | Comando |
|---|---|
| Windows | doble clic en `iniciar.bat` |
| Linux / macOS | `./iniciar.sh` |
| Cualquiera | `python3 radar.py --open` |

El panel queda en http://127.0.0.1:8765. Mantenga abierto el proceso; `Ctrl+C` lo cierra limpiamente.

Otras opciones: `--port N`, `--check` (verifica configuración y base de datos), `--once` (un barrido en
JSON), `--backtest SIMBOLO` (backtest técnico con las últimas 1500 velas de 5m), `--test-telegram`,
`--version`.

## Configuración

Por variables de entorno o un archivo `.env` junto a `radar.py` (ver `.env.example`). Un valor inválido
detiene el arranque con un mensaje claro. Para Telegram defina `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`
(nunca los comparta; el token no se escribe en logs).

## Cómo funciona

1. Cada ciclo (60 s por defecto) descarga el ticker de 24h y el funding de todos los perpetuos USDT.
2. Analiza los 15 líderes de subida y 10 símbolos más por rotación alfabética, con velas de 5m.
3. Si hay pump, pide interés abierto, ratio taker, libro y precio, y calcula score, bloqueos y niveles.
4. Guarda las señales en SQLite, avisa de las confirmaciones nuevas y sigue su resultado (MFE/MAE) 24 h.

Estados: **Confirmación técnica** (ruptura del soporte de 1h con volumen, MACD perdiendo impulso, score
suficiente y sin bloqueos), **Vigilancia** (pump sin ruptura) y **Bloqueada** (alguna condición la invalida).

## Panel

Pestañas Radar, Historial y Seguimiento; filtros, favoritos, silenciar símbolos, alerta sonora,
notificaciones del navegador, calculadora de tamaño de posición con liquidación aproximada, desglose del
score, exportación CSV, tema claro/oscuro y atajos (`/`, `r`, `h`, `t`, `?`).

## API local (solo GET)

`/api/state` · `/health` · `/api/history?symbol=&status=&min_score=&since=&limit=&offset=` ·
`/api/history.csv` · `/api/stats` · `/api/outcomes`

## Pruebas y demo sin red

```
python3 -m unittest -v                      # 36 pruebas, incluido un barrido completo simulado
python3 -m tests.fake_binance 8799          # Binance simulado
RADAR_API_BASE=http://127.0.0.1:8799 python3 radar.py --open
```

## Límites conocidos

- No cubre todos los pares en cada ciclo; puede perder pumps intradía. REST, sin WebSocket.
- Ante un 418 se impone una pausa de 3 días (o `Retry-After` si es mayor). La pausa se guarda en disco:
  reiniciar no la evita, a propósito.
- El seguimiento usa velas de 5m: la primera vela incluye movimiento anterior a la señal y, si una vela
  toca stop y objetivo, cuenta el stop. El backtest no dispone de funding/OI/spread históricos.
- La liquidación aproximada supone un margen de mantenimiento del 0,5 %; el real depende del tramo.
- Binance responde 451 desde regiones restringidas; el radar lo indica y no puede funcionar allí.
- No exponer a internet: para acceso remoto hace falta un proxy autenticado con TLS.
- No verificado: llamadas reales a Binance y Telegram, ni ejecución en Windows. Ver `AUDITORIA.md`.

Fuente de la API: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api
