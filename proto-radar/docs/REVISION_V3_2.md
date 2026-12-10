# Revisión técnica de PROTO SHORT RADAR 3.2

**Fecha:** 10 de diciembre de 2026. **Alcance:** corrección y comprobación del paquete local tras los informes de Claude y Gemini sobre la v3.1. El programa observa datos públicos y modela resultados; no envía órdenes. Las fuentes de evidencia se identifican para separar reproducciones sintéticas, consultas reales y afirmaciones aún no verificadas.

Se conserva el [informe original de Claude](AUDITORIA_V3_1_CLAUDE_RECIBIDA.md) y la [revisión anterior archivada](REVISION_V3_1_ARCHIVADA.md). Los comentarios de Gemini proceden del mensaje aportado por el usuario.

## 1. Qué fallaba y qué se puede afirmar

Los dos defectos graves del seguimiento eran reales. Una entrada observada después de comenzar una vela quedaba marcada `entry_partial` al procesar OHLC, aunque posteriormente alcanzara un objetivo. Además, el vencimiento podía cerrar como `DATOS_INCOMPLETOS` antes de intentar descargar las velas finales que faltaban. Las pruebas originales no representaban suficientemente la adquisición normal del radar.

La [reproducción del tracker](../verification/tracker-before-after-v32.json) compara el código anterior con el nuevo sobre entradas controladas. La [reproducción del escáner](../verification/scanner-v32-reproductions.json) demuestra el caso de 50 minutos cubiertos de un horizonte de 60: v3.1 cerraba sin pedir datos; v3.2 recupera las dos velas faltantes y obtiene una expiración modelada. Son fixtures sintéticas, útiles para probar causalidad del defecto.

La cifra «20–30 % de vencimientos afectados» del informe recibido era una estimación; no se midió aquí. Tampoco se puede presentar `verification/v3_1_reference/live-scan.json` de v3.1 como una muestra de confirmaciones reales fallidas: contenía dos filas bloqueadas y una en vigilancia, ninguna confirmación. Sus marcas temporales sí evidenciaban observaciones realizadas dentro de una vela, precisamente la situación problemática. El fallo lógico y su reproducción son suficientes para exigir la corrección, sin atribuir frecuencias poblacionales que no se observaron.

## 2. Primera vela: cobertura desde el instante observado

La v3.2 conserva el instante de observación, los niveles y los costes del setup. Para una entrada a mitad de vela, el tracker exige operaciones agregadas del intervalo desde esa observación hasta el cierre de la primera vela. No utiliza sus máximos o mínimos anteriores a la entrada.

Descargar cinco velas de 1 minuto no resuelve completamente el problema: si la señal llega a los 37 segundos, el OHLC de ese minuto contiene también los 37 segundos previos y no revela el orden de los extremos. Por ello se usa `aggTrades`, con paginación y comprobaciones de secuencia, tiempos, precios y terminación.

Binance documenta peso **20** por petición, máximo **1000** registros, historial de las últimas **48 h** y ventanas temporales inferiores a una hora. Desaconseja combinar `fromId` con `startTime`/`endTime`; el descargador comienza por tiempo y continúa por ID. [Fuente oficial](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Compressed-Aggregate-Trades-List).

Una página favorable no basta para declarar éxito. La cobertura tiene que terminar de forma comprobable: página corta, vacía o que alcance operaciones posteriores al intervalo. Los límites de consulta, una pausa o una descarga pendiente dejan `pending_initial`; no autorizan avanzar el cursor sobre datos desconocidos. Si la fuente ya no permite recuperar el intervalo, se conserva una exclusión explícita, sin inventar precios.

## 3. Vencimiento, horizonte y calidad

Las velas posteriores se consumen de forma contigua. Un hueco temporal pendiente de descarga no produce un cierre definitivo por el mero paso del tiempo. El escáner pide la cobertura faltante y vuelve a evaluar el vencimiento con el mismo corte temporal empleado para preparar las consultas. Si está en pausa, aprovecha únicamente la caché y conserva lo pendiente.

El horizonte `TRACK_HOURS` queda congelado por seguimiento. Cambiar la configuración tras un reinicio no cambia el vencimiento de una observación nueva ya abierta. En registros antiguos que no guardaron el horizonte, se congela el del primer avance y se identifica esa procedencia; si ya consumieron datos posteriores a ese límite, se excluyen sin rebobinar extremos ni fabricar un resultado compatible. También se rechazan duplicados OHLC contradictorios en vez de permitir que el último duplicado sobrescriba silenciosamente una vela utilizada como evidencia.

La expiración modelada usa el **último cierre completo anterior al horizonte**, que puede estar hasta casi cinco minutos antes del instante exacto. No reconstruye la fracción final. Cada política TP1, TP2 o TP3 representa una salida completa independiente; la expectativa usa su salida documentada y los costes supuestos, sin asignar automáticamente −1R a una operación expirada.

La primera fracción utiliza operaciones agregadas ordenadas. Para las velas completas posteriores, si stop y objetivo coinciden se marca ambigüedad y se supone stop primero. MFE y MAE basadas en OHLC describen extremos de mercado y pueden incluir extremos posteriores al evento dentro de esa vela; **no son una reconstrucción exacta de la trayectoria de una operación ejecutada**. Sin cobertura válida, el panel muestra `N/D`.

## 4. Muestra, selección y presupuesto

`Store.open_outcome()` comprueba e inserta dentro de una transacción: solo puede haber un seguimiento nuevo abierto por símbolo. Otra confirmación actualiza el historial de señales, pero no duplica el seguimiento activo. Los solapamientos heredados se conservan y se excluyen de las métricas elegibles. Esto reduce duplicaciones; no elimina correlación entre símbolos ni garantiza independencia de observaciones sucesivas.

El ranking conserva **15 plazas diarias**, añade **5 por rebote desde el mínimo de 24 h** y reserva **10 por rotación**: hasta **30 candidatos** con la configuración inicial. Un desplome ya próximo a su mínimo no obtiene prioridad simplemente por tener gran rango. El ejemplo reproducido seleccionaba antes subida y desplome; ahora conserva ambos líderes diarios y añade el rebote. Este cociente sigue siendo una medida de 24 h, no un detector exacto de variación de 15 minutos en todo el universo.

`TRACK_MAX=10` limita peticiones REST adicionales por ciclo, incluyendo cada página de operaciones agregadas. Un seguimiento consume como máximo **dos peticiones por pase**; el cursor reparte el presupuesto. `TRACK_TRADE_PAGES=20` limita la recuperación inicial de un seguimiento. Alcanzar el tope deja trabajo pendiente y no permite certificar un prefijo incompleto. La duración del barrido más `SCAN_SECONDS` determina el intervalo efectivo entre ciclos.

## 5. Transporte, cuota y reloj

El transporte estándar utiliza HTTP/1.1 persistente con TLS verificado. Consume los cuerpos completos antes de reutilizar la conexión; limita cuerpo y descompresión, reconecta ante cierres y contabiliza los reintentos GET. La serialización garantiza que un 429 se procese antes de admitir la siguiente llamada en espera. El cierre explícito libera el socket.

Respeta proxies y `NO_PROXY`, separa las credenciales del proxy de las peticiones al origen y evita mostrarlas en errores. `HTTPS_PROXY=http://...` funciona mediante CONNECT. Un proxy de esquema HTTPS hacia HTTPS se rechaza expresamente: no se implementó TLS sobre TLS.

Las rutas de datos cuentan con una ventana local persistente de **700 intentos/300 s**, además del control de peso. La documentación indica **1000 peticiones/5 min por IP** para OI histórico y ratio taker; su peso REST cero no elimina esa otra cuota. El precio v2 y bookTicker conservan estimación local porque Binance identifica sus encabezados de peso como inexactos. [Fuente oficial de mercado](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Open-Interest-Statistics).

La reserva se guarda antes de enviar, incluso si la petición falla. `/health` expone consumo, próxima liberación, persistencia, conexiones y reutilizaciones. Ese contador no conoce otros programas en la misma IP ni coordina varias instancias del radar. No es una garantía contra bloqueos; se mantienen pausas persistentes ante 429/418/403.

El frontend recibe la hora de mercado en `X-Radar-Market-Time-Ms`, también en respuestas 304, y estima el paso del tiempo con `performance.now()`. Así, el reloj civil desajustado del navegador no invalida por sí solo todas las filas. Un error de otro símbolo conserva la utilidad de filas completas y recientes; una pausa global o datos antiguos siguen impidiendo tratarlas como vigentes.

Se mantienen las correcciones previas: DOM mediante texto seguro, validación de Host, cabeceras de seguridad, SQLite con WAL y cierre explícito, índice histórico, neutralización CSV y separación de Telegram respecto de las transacciones. Las respuestas 304 conservan la versión del cuerpo y omiten cuerpo y Content-Length; el reloj actualizado viaja por separado.

## 6. Costes y ratio neto

La revisión no cambia umbrales para aparentar una mejora de rentabilidad. Con `FEE_PCT=0.05` y `SLIPPAGE_PCT=0.02` por lado, el coste supuesto total es **0,14 %**. No es una tarifa verificada de cuenta ni incluye funding.

Si `r` es la distancia al stop en porcentaje y `c` el coste, TP2 bruto equivale aproximadamente a `2r`. Por tanto:

```text
ratio neto TP2 = (2r − c) / (r + c)
ratio neto TP2 ≥ 1  →  2r − c ≥ r + c  →  r ≥ 2c
```

`MIN_NET_RR=1.0`, aplicado a TP2, apenas añade margen respecto al bloqueo existente de costes; el tick y las desigualdades de borde pueden variar el resultado. Es un piso explícito de 1:1 neto, no optimización. Elevarlo sin validación tampoco probaría ventaja. Las filas bloqueadas limpian conjuntamente `targets` y `net_rr`, manteniendo el valor seleccionado únicamente como dato de auditoría cuando corresponde.

## 7. Verificación ejecutada

Suite final: **193 casos; 186 aprobados; 7 omitidos**. Las **siete pruebas de navegador** se omiten por falta de Chromium funcional. No se presentan como aprobadas, ni se adopta como comprobación propia el renderizado que otro auditor informó haber realizado.

El [registro de la suite](../verification/unittest-discover-v32.log) terminó con código 0. La [comprobación del entorno de navegador](../verification/browser-environment-v32.json) documenta que el lanzador Chromium no encuentra su ejecutable interno. Node prueba funciones y sintaxis, no renderizado, portapapeles ni notificaciones reales.

Las pruebas cubren HTTP/1.1 real en localhost, reconexiones, gzip, pausas concurrentes, persistencia de cuota, SQLite, recuperación inicial paginada, vencimiento, presupuesto, selección, reloj del frontend y respuestas 304. Las regresiones antiguas se actualizaron con velas alineadas y tracker real: esperar cierre irreversible durante una pausa o abrir varios seguimientos simultáneos del mismo símbolo ya no describe el contrato vigente. Se mantienen pruebas de 501 pendientes, conservación de 15 señales antes de un 429 y ausencia de REST durante la pausa.

El [benchmark de transporte](../verification/transport-live-v32.json) alternó tres GET públicos por modo, sin reintentos, el 10 de diciembre entre 21:55:55 y 21:56:13 UTC. urllib tardó 6463,420 / 3327,583 / 3425,869 ms; el transporte persistente, 3523,851 / 202,960 / 239,910 ms. Medianas: **3425,869** y **239,910 ms**. Los seis respondieron 200; el persistente abrió una conexión y la reutilizó dos veces. La muestra es pequeña y no controla todos los efectos de orden, red o servidor. No se compara causalmente con los 75,893 s del antiguo barrido, que tenía otro momento y otra carga.

El [barrido real v3.2](../verification/live-scan-v32.json) terminó a las **18:00:06 de República Dominicana**: **522 contratos, 30 candidatos, 0 errores y 18,088 s**. El cliente contó **50 peticiones**; la traza contiene 49 porque la sincronización de reloj se invoca internamente. Hubo tres filas bloqueadas y una en vigilancia, sin confirmaciones. La observación demuestra adquisición efectiva en esa conexión y momento, no disponibilidad continua.

El [ensayo de cobertura con datos reales](../verification/live-tracker-v32.json) construyó un setup BTCUSDT deliberadamente para comprobar el tracker. No fue una señal espontánea, una orden ni beneficio real. Descargó **1645 operaciones agregadas en dos páginas** y luego velas; terminó `EXPIRADA`, con cobertura completa y una muestra elegible. Fueron **tres peticiones del seguimiento** y **una consulta adicional para construir la entrada**, cuatro en total. El resultado neto modelado fue aproximadamente **−0,006916R**; no acredita una ventaja de la estrategia.

Tras cerrar las correcciones de horizonte, se repitió el cálculo con el motor final, las mismas 1645 operaciones y una petición adicional de 11 velas históricas. La sección `final_engine_replay` registra hashes de los módulos, `track_hours=1`, procedencia del horizonte desde la señal y el mismo resultado elegible. La revalidación terminó a las 22:03:19 UTC y no requirió otro barrido completo.

## 8. Límites pendientes

No se comprobaron aquí Windows/macOS, Telegram real, Chromium funcional ni funcionamiento continuo. El servidor es local y carece de un despliegue remoto autenticado. No hay WebSocket, calibración automática, walk-forward ni evaluación histórica integral de microestructura. El backtest corto y la única muestra construida no sustentan rentabilidad.

La entrega mejora la verificabilidad y corrige las causas reproducidas. Para evaluar una ventaja económica aún hace falta acumular observaciones espontáneas suficientes, revisar exclusiones y dependencia entre señales, y contrastar costes y ejecuciones reales. El paquete no sustituye ese trabajo con un porcentaje de acierto presentado fuera de contexto.
