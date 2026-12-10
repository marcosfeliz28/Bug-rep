# PROTO SHORT RADAR 3.2

Radar local experimental para observar futuros perpetuos USDT de Binance y registrar resultados hipotéticos de señales de short. Usa datos públicos, no necesita claves de Binance y no ejecuta órdenes. Esta revisión corrige defectos reales de cobertura, vencimiento, transporte y presentación de la v3.1. La estrategia todavía no tiene una ventaja estadística demostrada.

## Iniciar en Windows, macOS o Linux

Requiere **Python 3.10 o superior** y acceso a Binance desde su conexión. El programa utiliza la biblioteca estándar; no necesita instalar paquetes para funcionar. La ejecución comprobada de esta entrega fue en Linux con Python 3.12.16.

1. Extraiga **todo el ZIP** en una carpeta nueva.
2. En Windows, abra `iniciar.bat`; detecta `py -3` o `python`. En macOS/Linux, abra una terminal en esa carpeta y ejecute `sh iniciar.sh`.
3. El lanzador abre el panel en **http://127.0.0.1:8765**. Mantenga abierto el proceso.
4. Deténgalo con `Ctrl+C`.

También puede iniciar manualmente:

```powershell
# Windows
py -3 radar.py --check
py -3 radar.py --open
```

```bash
# macOS / Linux
python3 radar.py --check
python3 radar.py --open
```

`--port 8766 --open` cambia el puerto y abre la dirección correspondiente. Si otro proceso ocupa el puerto, cierre aquella instancia o elija otro.

**En iPhone:** puede descargar y leer los documentos y guardar el ZIP. Este paquete Python no se ejecuta como aplicación nativa de iOS. Necesita una computadora; esta entrega no instala un servidor permanente ni publica una URL remota.

### Actualizar conservando datos

Cierre la versión anterior y haga una copia de su carpeta y de `radar.sqlite`. Copie la base a la carpeta nueva o indique su ruta en `RADAR_DB`. El esquema SQLite sigue siendo 3; el payload de seguimiento incorpora la evidencia nueva. Los registros heredados se conservan: no se convierten resultados previamente invalidados en resultados verificados sin evidencia.

Conserve las preferencias necesarias de `.env`; no comparta tokens. Cada seguimiento nuevo conserva entrada, stop, objetivos, costes y horizonte. Cambiar `TRACK_HOURS` después no debe alterar el vencimiento de un seguimiento ya abierto.

## Configuración y frecuencia

Copie `.env.example` como `.env` y descomente los valores necesarios. Admite comentarios en línea; las variables de entorno tienen prioridad.

| Parámetro | Valor inicial | Qué controla |
| --- | ---: | --- |
| `SCAN_SECONDS` | 60 | Espera entre barridos; se suma el tiempo de adquisición. |
| `HOT_COUNT` / `REBOUND_COUNT` / `ROTATE_COUNT` | 15 / 5 / 10 | Hasta 30 candidatos: líderes diarios, rebote desde mínimo y rotación. |
| `TRACK_MAX` | 10 | Peticiones REST adicionales de seguimiento por ciclo. |
| `TRACK_TRADE_PAGES` | 20 | Tope de páginas para cubrir la entrada parcial de cada seguimiento. |
| `TRACK_HOURS` / `RETENTION_DAYS` | 24 / 30 | Horizonte del modelo y retención. |
| `WEIGHT_LIMIT` / `DATA_LIMIT_5M` | 1200 / 700 | Umbral de peso por minuto y contador propio de datos por 300 s. |

El panel consulta el servidor local cada cinco segundos mientras está visible. Eso no significa un barrido completo cada cinco segundos. Utiliza REST con conexiones persistentes, **sin WebSocket**. El rebote desde el mínimo de 24 h no equivale a medir un pump de 15 minutos en todo el universo.

La cuota de datos es local, combinada y persistente; no conoce otros procesos ni otras aplicaciones en la misma IP. Las pausas 429/418/403 se conservan al reiniciar. No hay garantía de evitar restricciones del proveedor. El transporte admite proxies HTTP y `HTTPS_PROXY=http://...` mediante CONNECT, y respeta `NO_PROXY`; rechaza un proxy de esquema HTTPS hacia un destino HTTPS porque no implementa TLS sobre TLS.

## Interpretar niveles y resultados

Los objetivos brutos son 1R, 2R y 3R, ajustados al tick; R es la distancia entre entrada y stop. `CONFIRMACION TECNICA` describe reglas del modelo, no certeza de caída.

Por defecto, `FEE_PCT=0.05` y `SLIPPAGE_PCT=0.02` son supuestos **por lado**. El coste total supuesto es `2 × (0.05 + 0.02) = 0.14%`; no incluye funding ni consulta la tarifa de su cuenta. `RR_TARGET=2` y `MIN_NET_RR=1.0` exigen aproximadamente riesgo ≥ dos veces ese coste: es un piso de 1:1 neto, no un parámetro optimizado.

El tracker recupera la primera fracción de vela con `aggTrades` paginados. Cada página pesa 20; Binance limita ese historial a 48 h. Una vela de 1 minuto tampoco aísla una entrada realizada a mitad de ese minuto. [Documentación oficial](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Compressed-Aggregate-Trades-List).

- Una descarga retrasada queda **pendiente** y puede completarse posteriormente; no se inventa una pérdida ni se excluye definitivamente por un simple retraso.
- Solo se abre un seguimiento simultáneo por símbolo. Los solapamientos heredados se conservan y se excluyen de las métricas elegibles.
- El vencimiento usa el último cierre completo anterior al horizonte; puede estar hasta casi cinco minutos antes de la hora exacta. Cada resultado dispone de su límite congelado.
- En velas posteriores se usan OHLC. Si stop y objetivo se tocan en la misma vela, se aplica el supuesto conservador de stop primero. MFE/MAE no reconstruyen una ejecución exacta dentro de la vela.
- Los resultados sin cobertura verificable muestran `N/D`. TP1, TP2 y TP3 son políticas independientes de salida completa, no ventas parciales combinadas.

El fallo de otro símbolo no inutiliza una fila completa y reciente; una pausa de API sí impide tratarla como vigente. El navegador estima la antigüedad desde el reloj de mercado del backend, actualizado también con respuestas 304.

## Comandos adicionales

```bash
python3 radar.py --version
python3 radar.py --once
python3 radar.py --backtest BTCUSDT
python3 -m unittest discover -s tests -v
```

En Windows sustituya `python3` por `py -3`. `--once` imprime las filas de un barrido; `/api/state` añade el estado de completitud. El backtest usa hasta 1500 velas y carece de microestructura histórica completa: no replica todo el filtro vivo, ni demuestra rentabilidad. No existe calibración automática ni walk-forward.

Para Telegram, configure juntos `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`. El comando `--test-telegram` **envía un mensaje real** al chat configurado. No se verificó una entrega real en esta revisión; los fallos de entrega no tienen cola persistente.

## Verificación y evidencia

Suite final: **193 casos, 186 aprobados y 7 omitidos**. Las siete pruebas de navegador se omiten por falta de Chromium funcional; no cuentan como aprobadas. No se atribuye a esta revisión la comprobación visual realizada por otro auditor.

El registro completo está en [verification/unittest-discover-v32.log](verification/unittest-discover-v32.log). Node comprueba funciones y sintaxis JavaScript; no sustituye un navegador real.

Barrido público real: 30 candidatos de 522 contratos, 50 peticiones del cliente, 0 errores y 18,088 s. Produjo tres filas bloqueadas y una en vigilancia; ninguna confirmación. Un ensayo separado construyó niveles sobre datos reales y comprobó recuperación inicial y vencimiento: no fue una señal espontánea ni una operación. [Registro del barrido](verification/live-scan-v32.json) y [ensayo del tracker](verification/live-tracker-v32.json).

El benchmark alternó tres peticiones por transporte: mediana urllib 3425,869 ms; persistente 239,910 ms. Es una muestra pequeña, no una promesa de velocidad. [Registro](verification/transport-live-v32.json).

No verificados: ejecución de lanzadores en Windows/macOS, entrega real de Telegram, interfaz en Chromium de esta entrega ni funcionamiento continuo. El servidor permanece en loopback, con validación de Host y cabeceras de seguridad. No incluye autenticación para exposición pública.

La API local ofrece `/api/state`, `/health`, `/api/history`, `/api/history.csv`, `/api/stats` y `/api/outcomes`. Para demostración sin Binance, ejecute `python3 -m tests.fake_binance 8799` y configure `RADAR_API_BASE=http://127.0.0.1:8799` antes de iniciar el radar en otra terminal; el panel marca esos datos como simulados. Retire esa configuración para volver a la fuente real.

Informe de cambios, reproducciones, fórmulas y límites: [docs/REVISION_V3_2.md](docs/REVISION_V3_2.md).
