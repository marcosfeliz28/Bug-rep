# Auditoría de PROTO SHORT RADAR 3.1

**Fecha:** 10 de diciembre de 2026. **Objeto:** paquete 3.1.0 tal como se recibió (hashes de `SHA256SUMS.txt`
comprobados). **Entorno:** Linux, Python 3.13.18, Chromium headless. Binance real responde 451 desde este entorno.

**Veredicto:** la 3.1 es mejor base que la 3.0 y sus correcciones están realmente implementadas. El escáner,
el cliente y el servidor quedan sólidos. El seguimiento de resultados, en cambio, no produce ninguna métrica
utilizable en operación real (hallazgos A1 y A2), y la selección de candidatos gasta plazas en monedas que
caen (M1).

## 1. Qué se comprobó

| Comprobación | Resultado |
|---|---|
| Integridad del paquete | Todos los hashes coinciden |
| Lectura completa del código de `protoradar/` | Sin ejecución de procesos ni destinos de red fuera de Binance y Telegram |
| `python3 -m unittest discover -s tests` | 97 aprobadas, 4 omitidas, 1 error (B1); tras corregir B1: 97 aprobadas, 5 omitidas |
| Panel en Chromium contra `tests.fake_binance` | Sin errores de consola ni violaciones de CSP; radar, historial, seguimiento y calculadora, en escritorio y móvil |
| Reproducción de A1, A2 y M1 | Scripts de la sección 4 |
| Aritmética del filtro R:R neto | Correcta: con costes positivos, TP1 a 1R bruto siempre queda por debajo de 1 |
| Barrido real contra Binance | No reproducible aquí (451). Según `verification/live-scan.json`, cada petición tardó unos 3,5 s: la duración de 76 s refleja esa conexión |
| Telegram real, Windows/macOS, sonido y notificaciones | No verificados |
| Endpoint de precio v2 y cabeceras de peso inexactas | No contrastado con la documentación de Binance |

## 2. Hallazgos

### A1 (alta). El seguimiento excluye de las métricas prácticamente todas las señales reales

`tracker.advance` marca `entry_partial` e invalida las métricas cuando la primera vela posterior a la señal
empezó antes de la observación (`open_time < opened`). `opened` es el instante de observación del barrido y la
vela siguiente a la de la señal empieza 1 ms después del cierre de esta. La única señal que se salva es la
observada en ese milisegundo exacto. La revisión lo describe como «muchas señales»; en la práctica son todas.

Consecuencia: en operación real «Datos completos» será 0 indefinidamente y nunca habrá tasa de TP1 ni
expectativa. El backtest sí produce métricas porque entra en la apertura de la vela, de modo que las únicas
cifras que verá el usuario proceden del modelo sin microestructura.

Opciones: (a) cubrir el tramo inicial con velas de 1 minuto, lo que reduce el hueco a menos de un minuto con
una petición extra por confirmación; (b) fijar la entrada del seguimiento en la apertura de la vela siguiente,
sin peticiones extra, a costa de medir un precio hasta 5 minutos posterior al mostrado. Se recomienda (a).

### A2 (alta). Al vencer el horizonte se cierra sin descargar las velas que faltan

En `Scanner.track`, si un seguimiento ha vencido y su símbolo no está entre los analizados en ese ciclo, se
fuerza `klines = []`. `advance` exige que la última vela procesada sea la última anterior al horizonte; si esa
vela cerró después de la última actualización, el resultado es `DATOS_INCOMPLETOS` y queda excluido, aunque
una sola petición habría traído el dato. Reproducido: seguimiento completo durante 50 de 60 minutos, cierre
como `DATOS_INCOMPLETOS` con 0 peticiones de velas.

La ventana entre el cierre de esa última vela y el horizonte dura entre 0 y 5 minutos. Con ciclos de 60–90 s
afectaría a una parte apreciable de los vencimientos (estimación: 20–30 %), y a más cuando hay más de
`TRACK_MAX` seguimientos abiertos y se reparten turnos.

Corrección: al vencer, descargar velas antes de cerrar (respetando pausa y presupuesto) y solo marcar datos
incompletos si la descarga no cubre el horizonte.

### M1 (media). El ranking por rango de 24h no distingue subidas de caídas

`pick` reparte `HOT_COUNT` a partes iguales entre líderes de subida y líderes de rango (`high/low − 1`). Una
moneda que se desplomó tiene un rango enorme y ocupa plaza. Reproducido con 2 plazas: se eligen `UP1` (+12 %)
y `CRASH` (−45 %), y queda fuera `BOUNCE`, que rebotó un 63 % desde su mínimo con cambio diario de +1 %, justo
el caso que la revisión quería cubrir. Además, las plazas de líderes de subida bajan de 15 a 8.

Corrección: ordenar por subida desde el mínimo de 24h (`lastPrice/lowPrice − 1`).

### M2 (media). El seguimiento compara velas de un instante con un reloj posterior

`scan_once` descarga las velas de cada símbolo con su propio `asof` y llama a `track` al final del barrido con
`client.now_ms()`. Si entre ambos momentos cierra una vela y vence el horizonte, `advance` da por vencido el
seguimiento sin tener esa vela: mismo síntoma que A2. Detectado por lectura de código, no reproducido.

Corrección: evaluar el vencimiento con el `asof` de las velas usadas.

### M3 (media). Un error en un solo símbolo degrada todo el barrido

`partial = paused or bool(errors)`. Con un único símbolo fallido el panel desactiva «Copiar setup» y los avisos
sonoros de todas las confirmaciones, y Telegram las etiqueta como «barrido parcial», aunque sus datos estén
completos. Conviene separar «barrido interrumpido por pausa» de «barrido con símbolos fallidos».

### M4 (media). Una misma caída abre varios seguimientos

La clave del seguimiento es (símbolo, vela). Si un símbolo confirma en velas consecutivas se abre un
seguimiento por vela, todos sobre el mismo movimiento. La nota de estadísticas avisa de solapamientos, pero
la muestra queda inflada con resultados correlacionados. Sugerencia: no abrir otro seguimiento del mismo
símbolo mientras haya uno abierto.

### Menores

- **B1.** `test_ipv6_local_server_when_available` daba error, en lugar de omitirse, donde el sistema no admite
  sockets IPv6. Corregido en este repositorio (único cambio respecto al paquete recibido).
- **B2.** La tarjeta muestra el ratio con siete decimales («1.9202757»).
- **B3.** `RR_TARGET=1` con `MIN_NET_RR=1` bloquea todas las señales y se acepta sin aviso al arrancar.

## 3. Lo que queda confirmado como correcto

Barrido parcial conservado ante una pausa; pausa persistente que no se acorta; transporte serializado entre
hilos; objetivos congelados y ajustados al tick; expiración al último cierre en vez de −1R; criterio de stop
primero con marca de ambigüedad; CSV con prefijos de control; `.env` con comentarios; validación de `Host`
con cabeceras duplicadas; 304 sin `Content-Length`; cursor de seguimiento sin límite de 500; rechazo de bases
de datos de un esquema futuro; aviso de DEMOSTRACIÓN con datos simulados.

## 4. Reproducción

Desde la carpeta del proyecto, con `python3`.

**A1**

```python
from protoradar.tracker import advance, new_outcome, CANDLE_MS
c = 1_800_000_000_000 // CANDLE_MS * CANDLE_MS + CANDLE_MS - 1      # cierre de la vela de la señal
for offset in (120_000, 1):                                          # 2 min después / 1 ms después
    o = new_outcome(dict(symbol='T', candle=c, live=100.0, stop=105.0, observed=c + offset, score=80,
                         targets=[95.0, 90.0, 85.0], cost_pct=0.14))
    ks = [[c + 1 + i * CANDLE_MS, '100', '100.5', '99', '99.5', '1', c + (i + 1) * CANDLE_MS, '1'] for i in range(4)]
    ks.append([c + 1 + 4 * CANDLE_MS, '99.5', '99.6', '84', '84.5', '1', c + 5 * CANDLE_MS, '1'])
    advance(o, ks, c + 10 * CANDLE_MS)
    print(offset, o['result'], o['data_quality'], o['metric_valid'], o['net_r'])
# 120000 TP3 entry_partial False None
# 1      TP3 complete      True  2.972
```

**A2.** Abrir un seguimiento con `TRACK_HOURS=1`, avanzarlo con las 10 primeras velas de 12, y llamar a
`Scanner.track({}, horizonte + 1 s)` con un cliente que dispone de todas las velas: resultado
`DATOS_INCOMPLETOS`, `metric_valid=False`, 0 llamadas a `get`.

**M1.** `Scanner(Config(hot_count=2, rotate_count=0), …).pick(tickers, now)` con `UP1` (+12 %, rango 12 %),
`UP2` (+11 %), `BOUNCE` (+1 %, mínimo 60, máximo 100, último 98), `CRASH` (−45 %, mínimo 50, máximo 100) y
`FLAT`: devuelve `['UP1', 'CRASH']`.

## 5. Orden de trabajo recomendado

1. A1 y A2 juntos: sin ellos el seguimiento no mide nada.
2. M1: recupera cobertura de candidatos.
3. M2, M3, M4.
4. Después, lo ya pendiente: WebSocket, validación fuera de muestra y despliegue permanente.

Ninguna de estas correcciones demuestra que la estrategia sea rentable.
