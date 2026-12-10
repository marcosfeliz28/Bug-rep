# Auditoría independiente de PROTO SHORT RADAR 3.2

Fecha: 2026-12-10 · Paquete auditado: `PROTO_SHORT_RADAR_3_2.zip` (el contenido de esta carpeta, sin modificar).

## Veredicto

La 3.2 corrige de verdad los dos defectos altos de la 3.1 (A1 y A2) y cuatro de los medios. Lo comprobé con mis propias reproducciones, no con las pruebas del paquete. El panel, que ChatGPT no pudo renderizar, funciona en Chromium sin errores.

Sigue siendo un radar de solo lectura apto para observar. **Las métricas de seguimiento todavía no sirven para decidir si la estrategia gana**, por una razón nueva: los seguimientos que no consiguen cobertura quedan abiertos mucho tiempo o para siempre, y eso sesga la muestra justo en los pumps más violentos (hallazgos N1 y N2).

Nada de lo encontrado pone en riesgo dinero ni credenciales: el programa no ejecuta órdenes ni usa claves de Binance.

## Qué comprobé

| Comprobación | Resultado |
|---|---|
| Integridad (`sha256sum -c SHA256SUMS.txt`) | Todas las sumas coinciden |
| Ejecución de procesos o destinos de red inesperados | Ninguno; solo Binance, Telegram opcional y el proxy del sistema |
| `python3 -m unittest discover -s tests` (Python 3.13) | 193 pruebas: 185 pasan, 8 omitidas, 0 fallos |
| Panel en Chromium contra el Binance simulado | 4 tarjetas, historial, seguimiento y vista móvil; 0 errores de consola |
| A1 de la 3.1 (señal a mitad de vela excluida de métricas) | Corregido: cierra `TP3`, `metric_valid=True`, 1 petición aggTrades |
| A2 de la 3.1 (cierre inventado tras un hueco) | Corregido: ya no fabrica `DATOS_INCOMPLETOS` sin pedir datos; ver N1 |
| M1 de la 3.1 (un desplome ocupaba plaza de candidato) | Corregido: `['UP1', 'UP2', 'BOUNCE']`; el −45 % queda fuera |
| M2 (corte de velas contra reloj posterior) | Corregido: corte fijado antes de pedir microestructura |
| M3 (un símbolo con error anulaba copiar/sonido) | Corregido: `actionable` se calcula por fila |
| M4 (un seguimiento por cada vela que confirma) | Corregido: uno abierto por símbolo, atómico en SQLite |
| Base de datos de la 3.1 | Se abre sin pérdida; el seguimiento abierto continúa |
| Barrido real | No pude repetirlo: Binance responde HTTP 451 desde mi entorno |

Las 8 omitidas son las 7 de navegador (falta el módulo Playwright de Python; por eso las sustituí por mi propia sesión de Chromium) y la de IPv6, que este entorno no tiene.

La evidencia en vivo del paquete (`verification/live-scan-v32.json`) muestra 30 candidatos en 18,1 s con 50 peticiones y 49 reutilizaciones de conexión, frente a 76 s para 5 candidatos en la 3.1. No puedo reproducirla, pero es coherente con el código.

## Hallazgos nuevos

### N1 · Medio · Un seguimiento sin velas disponibles queda abierto para siempre

Si después del tramo inicial falta una vela de 5 m y el proveedor nunca la entrega (símbolo retirado, suspensión, error 400 persistente), el seguimiento se queda en `pending_candles` sin fecha límite. El tramo inicial sí tiene tope (48 h); las velas posteriores no.

Reproducción: `TRACK_HOURS=1`, falta la vela nº 3, 80 pases de una hora:

```
result None | quality pending_candles | klines reqs 80 | hours since open 80.0
```

Consecuencias:

- El símbolo no vuelve a abrir seguimiento (regla de uno abierto por símbolo).
- Gasta una petición del presupuesto `TRACK_MAX` en cada ciclo, indefinidamente.
- La purga por retención solo borra seguimientos cerrados, así que la fila nunca desaparece.

Arreglo propuesto: tope explícito (por ejemplo, horizonte + 24 h) tras el cual se cierra como `DATOS_INCOMPLETOS` con `finalize_missing=True`, igual que ya se hace con el tramo inicial.

### N2 · Medio · El límite de 20 páginas de aggTrades excluye los pumps más activos

El tramo inicial se descarga en páginas de 1000 operaciones, con un máximo de `TRACK_TRADE_PAGES=20`. Si la ventana tiene más de 20 000 operaciones agregadas, el seguimiento queda en `pending_initial` 48 h y termina como `DATOS_INCOMPLETOS`, fuera de métricas.

Reproducción con 25 500 operaciones en la ventana:

```
aggTrades reqs 20 | last (None, 'pending_initial', 'trade_page_limit')        (a las 3,3 h)
result DATOS_INCOMPLETOS | quality gap | 'trade_history_unavailable'          (a las 49 h)
```

No es un caso de laboratorio. La evidencia en vivo del propio paquete (`verification/live-tracker-v32.json`) registra 1645 operaciones agregadas de BTCUSDT en 22,9 s de un momento tranquilo: unas 72 por segundo, es decir, unas 21 600 por vela de 5 m. Una señal observada al principio de una vela con ese ritmo ya supera el límite. No pude medir símbolos en pleno pump (HTTP 451), así que la frecuencia real queda por medir.

El efecto es un sesgo de selección: se descartan justo las entradas con más actividad, que es donde un short tras pump se decide. Además, el símbolo queda bloqueado 48 h aunque `TRACK_HOURS` sea 24.

Coste asociado: cada página pesa 20; una entrada de 11 páginas son 220 de peso y seis ciclos, con dos peticiones por seguimiento y ciclo.

Arreglos posibles, de menor a mayor cambio:

1. Parar la paginación al primer precio que toca el stop o el TP3: el resto de la ventana ya no cambia el resultado.
2. Cerrar por límite de páginas en cuanto vence el horizonte, no a las 48 h.
3. Usar velas de 1 m para la parte de la ventana que cae en minutos completos y aggTrades solo para el minuto parcial (como máximo 60 s en vez de 300 s).

### N3 · Bajo · La conexión persistente falla en la primera petición tras una pausa

El transporte nuevo no reintenta por sí mismo cuando el servidor ha cerrado una conexión inactiva. El fallo lo absorbe el reintento general del cliente, con una espera de 0,5 a 0,75 s y un error contado en `api_errors`.

Reproducción contra un servidor HTTP/1.1 que cierra a 1 s de inactividad:

```
RETRIES 0 ['ok', 'ok', 'ERR RemoteDisconnected en /fapi/v1/time', 'ok'] api_errors 1
RETRIES 2 ['ok', 'ok', 'ok', 'ok']                                      api_errors 1
```

Con el valor por defecto (`RETRIES=2`) solo cuesta medio segundo y un error en `/health` por ciclo, si Binance o el proxy cierran antes de `SCAN_SECONDS`. Con `RETRIES=0`, que la configuración admite, la primera petición de cada ciclo falla y el barrido entero queda en «Sin conexión». La medición en vivo del paquete no lo cubre: es un único barrido, sin espera entre ciclos.

Arreglo: ante `RemoteDisconnected`, `BrokenPipeError` o `ConnectionResetError` en una conexión reutilizada, reconectar y repetir una vez dentro del transporte, sin contar error ni dormir.

### N4 · Bajo · El Binance simulado del paquete no sirve aggTrades

`tests/fake_binance.py` no implementa `/fapi/v1/aggTrades`. En la demostración, todo seguimiento abierto a mitad de vela recibe 404 y queda pendiente sin cerrarse nunca, así que la pestaña Seguimiento de la demo no puede mostrar un resultado. Conviene añadir el endpoint al simulador, y de paso una prueba de extremo a extremo del ciclo señal → tramo inicial → cierre.

### N5 · Bajo · Una escritura en SQLite por cada petición a `/futures/data/*`

La cuota local de 700 peticiones por 5 minutos se persiste en cada petición (hasta dos por candidato con pump). Es correcto y barato en disco local; en una carpeta sincronizada o un disco lento añade latencia, y un fallo de escritura pausa la API 300 s. Bastaría persistir al final del ciclo y al cerrar.

## Lo que sigue pendiente y ya estaba dicho

- El filtro `MIN_NET_RR=1` sobre TP2 equivale al bloqueo previo de «stop demasiado ajustado frente a costes» (lo admite el propio informe de la 3.2). Por defecto no filtra casi nada.
- Los umbrales de la estrategia no están calibrados con datos fuera de muestra.
- Los objetivos se evalúan con extremos de vela tras el tramo inicial; si stop y objetivo caen en la misma vela, gana el stop. Es conservador, no exacto.

## Orden recomendado

1. N1 y N2 juntos: son el mismo problema (seguimientos que no cierran) y deciden si las métricas valen.
2. N3: tres líneas en el transporte.
3. N4: endpoint en el simulador y prueba de extremo a extremo.
4. Dejar el radar un mínimo de dos semanas en real antes de leer ninguna estadística, y mirar primero `excluded_quality` en `/api/stats`: si los excluidos pasan del 10 %, las métricas no son representativas.

## Cómo repetir mis pruebas

Los tres guiones usan solo la biblioteca estándar y un cliente falso; no tocan la red.

- Seguimiento (A1, A2, N1, N2): se abre un seguimiento con `Store.open_outcome`, se avanza el reloj del cliente falso y se llama a `Scanner.track({}, ahora)` en cada pase. El cliente falso devuelve aggTrades planos a precio 100 y velas con el mínimo que se quiera.
- Transporte (N3): servidor de sockets que responde HTTP/1.1 con `Connection: keep-alive` y cierra tras 1 s sin datos; cuatro `client.get('/fapi/v1/time')` con una espera de 2 s en medio.
- Selección (M1): `Scanner.pick` con `HOT_COUNT=2`, `REBOUND_COUNT=1`, `ROTATE_COUNT=0` y cinco tickers, uno de ellos a −45 % pegado a su mínimo.
