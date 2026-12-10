# Revisión independiente y corrección de PROTO SHORT RADAR 3.0 → 3.1

**Fecha:** 10 de diciembre de 2026, República Dominicana (UTC−04:00).  
**Resultado:** paquete 3.1.0 implementado y verificado con el alcance detallado abajo.  
**Entrada:** ZIP v3.0 aportado en esta conversación; la autoría Claude y el informe Gemini fueron indicados por el usuario.  
**SHA-256 del ZIP recibido:** a5b869108dca605877a7f0b45681f6d255f0acaf1ce602c8f3560439524fa42d.

La auditoría recibida identifica defectos reales. Se aplicaron correcciones sobre una copia del proyecto y se conservaron sus módulos y funciones de lectura. Hay dos matices decisivos: exigir 1:1 neto al TP1 de 1R bloquea cualquier configuración con costes positivos, y un rango de 24h no mide una variación de 15m. Ninguna prueba de software demuestra una estrategia rentable.

## 1. Qué se comprobó

| Verificación | Resultado de esta revisión |
|---|---|
| Suite original de la v3 recibida, `python3 -m unittest -v tests.test_radar` | 36/36 aprobadas en Python 3.12.16 |
| Descubrimiento original, `python3 -m unittest discover -s tests` | Fallo reproducido por importación relativa de fake_binance |
| Suite nueva, descubrimiento directo | 102 casos: 98 aprobados y 4 omitidos explícitamente |
| Sintaxis JavaScript | Comprobada por Node en la suite |
| HTTP local, HEAD, query strings, ETag, 304, Host, IPv6 | Ejecutados con servidores HTTP locales reales |
| HTTP 429/418, reinicio con pausa persistente, concurrencia | Ejecutados con transporte local/simulado; no se provocó un baneo real |
| SQLite WAL, migración, persistencia de resultados y conteos | Ejecutados sobre bases temporales |
| Conexión real a Binance | Barrido acotado completado sin errores; detalles en sección 2 |
| Renderizado visual y prueba XSS dinámica en Chromium | No ejecutados: lanzador sin binario funcional; descarga de Chromium rechazada con HTTP 403 |
| Envío real a Telegram | No ejecutado; envío desactivado en prueba real |
| Windows/macOS | Lanzadores revisados; no ejecutados en esos sistemas |
| Disponibilidad 24/7, WebSocket y rentabilidad | No demostradas ni desplegadas |

Los cuatro casos visuales figuran como SKIP en `verification/unittest-discover.log`; no se cuentan entre las 98 aprobaciones. Las aserciones originales de tracking se actualizaron para usar velas OHLC válidas, objetivos/costes y tiempos reales de 5m. El fixture original de backtest tenía 209 velas y se amplió con 150 velas previas para que contenga un día completo. No se conservaron expectativas basadas en datos inválidos.

El informe de Claude recibido permanece, sin modificaciones, en `docs/AUDITORIA_V3_RECIBIDA.md`. Sus afirmaciones sobre un navegador en otro entorno no equivalen a una prueba visual ejecutada en esta revisión.

## 2. Prueba real acotada

Se ejecutó un único barrido con `HOT_COUNT=3`, `ROTATE_COUNT=2`, `TRACK_MAX=0`, sin reintentos y con Telegram desactivado. Fuente: `https://fapi.binance.com`. El detalle de endpoints, duración y estado está en `verification/live-scan.json`.

- Inicio: 10-12-2026, 16:32:41, República Dominicana.
- Fin: 10-12-2026, 16:33:57, República Dominicana.
- Catálogo: 522 contratos perpetuos USDT en estado TRADING.
- Candidatos completados: 5 de 5 seleccionados.
- Peticiones registradas por el cliente: 21, incluida sincronización de hora. La traza de `get()` contiene 20 porque `sync_time()` utiliza el transporte interno.
- Errores de API: 0. Duración del barrido: 75.893 segundos.
- Resultado puntual: 2 BLOQUEADA, 1 VIGILANCIA, 0 CONFIRMACION TECNICA; los otros 2 candidatos no generaron fila de pump.

Las filas guardadas de esa muestra fueron SHELLUSDT bloqueada por retroceso fuera de rango, UMAUSDT bloqueada por distancia al stop/funding, y POWERUSDT en vigilancia. Son observaciones fechadas de una prueba, no indicaciones actuales para operar. No se abrió ninguna operación ni se usaron datos de una cuenta.

El resultado confirma lectura y procesamiento de esos endpoints desde este entorno en ese momento. No confirma acceso desde otra ubicación, cobertura de los 522 contratos en cada ciclo, entrega de avisos ni disponibilidad continua. La latencia observada refuerza que este diseño REST no debe venderse como detección instantánea.

## 3. Hallazgos recibidos: decisión y cambios

| Hallazgo de Gemini | Dictamen | Implementación y evidencia |
|---|---|---|
| RateLimited borra el trabajo parcial | Confirmado | El barrido conserva/persiste los completados y abre seguimiento; en la regresión de 25 símbolos, pausa en #16 conserva 15, con cero peticiones posteriores. Se publica estado parcial y contadores selected/attempted/scanned. |
| Punto ciego al ordenar solo por 24h | Confirmado | Selección intercalada por subida y rango de 24h, con rotación por cursor estable. La prueba selecciona un rebote con 24h neutro y rango amplio. No garantiza detección inmediata de 15m. |
| Confirmación con ratio neto insuficiente | Política insuficientemente explícita | MIN_NET_RR configurable aplicado a RR_TARGET explícito (TP2 por defecto); comparación sin redondear y objetivos fijos. Ver sección 4. |
| Expectancy trata toda expiración como −1R | Confirmado | Cada política usa su salida modelada. Expiración con datos usa el último cierre completo; sin cobertura se excluye, sin PnL inventado. |
| Cliente Binance no protegido íntegramente entre hilos | Confirmado | Lock de transporte más lock de estado; reserva/pausa sincronizadas, espera fuera del lock de estado y persistencia que no acorta pausas. Pruebas concurrentes. |
| CSV omite tabulador y retorno de carro | Confirmado | Prefijos tras espacios, TAB/CR/LF y variantes Unicode de ancho completo; CSV generado con writer. Pruebas de celdas. |
| Content-Length: 0 en 304 | Confirmado, impacto matizado | Se omite el campo y cuerpo en 304; se reutiliza la conexión en prueba. No se ha demostrado una desincronización de proxy. |
| Dos análisis completos por símbolo | Confirmado | `has_pump()` sin indicadores para el prefiltro; cálculo completo único después de microestructura. |
| Comparación tautológica del cierre previo | Confirmado | Se elimina. La regla sigue siendo un mínimo de las 12 velas previas con volumen, no un swing validado multitemporal. |
| Ventana de 24h incompleta al inicio del backtest | Confirmado | Inicio tras DAY+1 cierres; señal con datos anteriores y entrada al open siguiente. |
| Separadores numéricos mezclados | Confirmado estáticamente | Punto decimal y coma de miles consistentes en funciones numéricas. Sintaxis comprobada; renderizado nuevo pendiente de prueba visual. |
| Comentarios en `.env` | Confirmado | Parser conserva # entre comillas y recorta comentarios posteriores. Errores de comillas se muestran como ConfigError sin traza. |
| IPv6 local | Confirmado | Validación de URL IPv6 y servidor AF_INET6; HTTP local IPv6 ejecutado. |
| ETag con inicio truncado al segundo | Confirmado | Identificador aleatorio de instancia, además de versión. |
| Importación relativa de tests | Confirmado | Imports absolutos del paquete tests; descubrimiento directo funciona. |

## 4. Corrección matemática a la recomendación literal

Definimos `r` como la distancia porcentual al stop, `g` como el recorrido porcentual favorable y `c` como el coste estimado de ida/vuelta:

`RR neto = (g − c) / (r + c)`.

Para TP1 fijo en 1R, `g=r`. Si `c>0`, entonces `(r−c)/(r+c)<1`. Por tanto, imponer universalmente `net_rr[0] >= 1` no seleccionaría solo las malas señales: impediría todas las candidatas con costes positivos.

Usando el ejemplo algebraico del informe, `r=0.35%` y `c=0.14%`:

| Objetivo | Cálculo | Ratio neto |
|---|---|---:|
| TP1, 1R bruto | (0.35−0.14)/(0.35+0.14) | 0.428571 |
| TP2, 2R bruto | (0.70−0.14)/(0.35+0.14) | 1.142857 |

Además, una distancia de stop del 0.35% no demuestra por sí sola una confirmación posible con los valores por defecto: el retroceso mínimo del 3% y un stop por encima del máximo ya requieren una distancia mayor. El ejemplo sirve para explicar los costes; no reproduce toda la cadena de filtros por defecto.

Decisión de diseño explícita en 3.1: `RR_TARGET=2` y `MIN_NET_RR=1.0`. Los objetivos continúan en 1R/2R/3R y el panel muestra qué TP se evalúa. Si se configura TP1 como objetivo del filtro con mínimo 1, el programa bloqueará las candidatas con costes positivos. Esto es coherencia de reglas, no evidencia de ventaja estadística.

Los costes por defecto son supuestos: `2 × (0.05% comisión + 0.02% deslizamiento) = 0.14%`. No se consultó la tarifa de una cuenta ni se incorporaron pagos de funding. El resultado de seguimiento en R utiliza la distancia de precio al stop como denominador; el ratio neto de la tarjeta utiliza la pérdida estimada con costes. Se documentan ambas bases para no confundirlas.

## 5. Defectos adicionales corregidos durante la integración

### Seguimiento sin resultados inventados

La v3.0 comparaba MFE con enteros de R, aunque los objetivos habían sido redondeados al tick. Ahora se compara el precio con los objetivos efectivos congelados. Se almacenan también costes, cobertura y políticas de salida.

Una señal observada dentro de una vela de 5m no permite adjudicar todos los extremos de esa vela al tiempo posterior a la entrada. La vela se omite y se marca `entry_partial`. Los huecos se marcan `gap`, y los registros anteriores que carecen de evidencia se marcan `legacy_unverified`. Se conservan para revisión, pero se excluyen de las métricas de rendimiento. Esto puede dejar muchas señales reales sin rendimiento verificable hasta incorporar datos de mayor resolución; es una limitación sustancial, no un cero de rentabilidad.

Las políticas TP1/TP2/TP3 son salidas completas independientes. Si una misma vela toca stop y objetivo, se registra `ambiguous` y el modelo toma stop primero. No se conoce el orden real por OHLC. Un gap de apertura sobre el stop usa esa apertura peor. Las excursiones de la vela no son una reconstrucción exacta del precio de ejecución.

Cuando vence un seguimiento sin cobertura suficiente se guarda DATOS_INCOMPLETOS. Los antiguos abiertos se cierran como LEGACY_NO_VERIFICABLE sin asignarles los costes actuales. Los avisos de Telegram exponen esta calidad y no anuncian excursiones incompletas como rendimiento verificado.

### Cola y datos guardados

Se detectó que LIMIT 500 sobre los más recientes ocultaba seguimientos antiguos y que el contador podía mostrar 500 cuando existían 501. Se añadió un cursor de pendientes, conteo independiente y reparto de consultas. La regresión comprueba siete símbolos con presupuesto de dos descargas a lo largo de cuatro ciclos, y 501 vencidos procesados en dos páginas durante una pausa sin HTTP.

SQLite migra al esquema 3 mediante una columna payload. Mantiene las columnas consultables y conserva la evidencia nueva completa. Las bases de un esquema futuro se rechazan sin degradarlas. Las estadísticas excluyen coberturas incompletas y muestran cuándo la muestra está limitada a los últimos 5000 cierres. Las señales pueden solaparse: su promedio no equivale al resultado de una cartera con capital limitado.

### Precio y límites de API

La documentación actual de Binance identifica el endpoint de precio v2 y advierte que las cabeceras de peso de bookTicker y price v2 no son exactas [1][2]. El cliente ya no toma esas cabeceras como autoridad: suma una estimación local, identificada como estimada en el estado. Esto no conoce tráfico ajeno que comparta IP ni garantiza ausencia de baneo.

Se fija el instante de adquisición de las velas para que una vela descargada abierta no se convierta artificialmente en cerrada mientras se consultan otros endpoints. La observación final se fecha después de recibir el precio. El comando de backtest sincroniza hora, obtiene tick y elimina velas abiertas al descargarlas.

### Presentación de riesgo

La calculadora usa distancia al stop más costes para el tamaño teórico. Se retiró la cifra de liquidación basada en un mantenimiento universal supuesto: no se dispone del tramo, colateral y modalidad real de la cuenta. El margen permanece como cálculo teórico.

El panel impide copiar entradas de un historial o de un barrido parcial/pausado/antiguo. Los avisos parciales se identifican como observaciones guardadas. Las preferencias de historial siguen separadas del estado vivo. Estos cambios de DOM fueron revisados estáticamente y su sintaxis pasó; las pruebas de navegador permanecen pendientes.

## 6. Matices sobre las propuestas de arquitectura

**WebSocket:** sigue pendiente. La documentación oficial actual muestra `wss://fstream.binance.com/market/ws/!ticker@arr`, y describe estadísticas móviles de 24h con solo símbolos que cambiaron en cada mensaje [3]. La ruta propuesta en el mensaje no debe copiarse como garantía de compatibilidad actual. Para medir 5m/15m hay que conservar muestras temporales, tratar calentamiento/huecos/reconexión y filtrar el universo correcto. No basta con leer el porcentaje diario del stream.

**Calibración:** no se añadió `--calibrate`. Elegir los umbrales con mejor resultado y evaluarlos en las mismas 1500 velas reutiliza la muestra para selección y evaluación. Esa cifra de velas de 5m representa 7500 minutos, 125 horas o aproximadamente 5.21 días antes del calentamiento. No demuestra robustez entre regímenes. Hace falta separar muestras temporales, fijar reglas de evaluación y disponer de los datos históricos de los filtros vivos.

**Filtro BTC de 15m:** no se añadió en esta revisión. Permanece el contexto diario existente. La afirmación de que una subida de BTC sea «el principal causante» de stops simultáneos no se comprobó con este paquete y no se presenta como hecho.

## 7. Seguridad HTTP: qué permite la evidencia

RFC 9110 §8.6 permite Content-Length en un 304 solamente si coincide con el tamaño de la representación que se enviaría en un 200 [4]. En el caso auditado, 0 era incorrecto. RFC 9112 §6.3 indica que un 304 termina al acabar sus cabeceras, independientemente de los campos [5]. Se corrigió el incumplimiento; no se afirma haber explotado ni demostrado desincronización de un proxy.

OWASP incluye controles y variantes de caracteres entre los posibles prefijos de fórmulas CSV y advierte que no existe una sanitización universal para todas las hojas de cálculo y ciclos de guardado [6]. Las pruebas verifican bytes/celdas del exportador, no todos los comportamientos de Excel o LibreOffice al guardar y reabrir.

## 8. Archivos para reproducir y continuar

- Código modular: `protoradar/`; panel: `web/`.
- Arranque y configuración: `README.md`, `iniciar.bat`, `iniciar.sh`, `.env.example`.
- Tests originales adaptados: `tests/test_radar.py`.
- Regresiones: `test_scanner_regressions.py`, `test_strategy_regressions.py`, `test_infra_regressions.py`, `test_storage_regressions.py`, `test_cli_regressions.py`.
- Pruebas de navegador opcionales: `test_browser.py`; omitidas explícitamente en este entorno.
- Evidencia: `verification/unittest-discover.log`, `verification/live-scan.json` y metadatos de verificación.
- Integridad: `SHA256SUMS.txt` con hashes de archivos del paquete.

El siguiente responsable debe respetar estas distinciones al ampliar el sistema: una prueba simulada no es un envío real, un dato de mercado leído no es una operación ejecutada, un resultado modelado no es rentabilidad demostrada, y una pausa no autoriza saltarse el límite de Binance. El código permanece como radar local para observación y pruebas, no como bot de ejecución.

## Fuentes primarias consultadas

[1] Binance, Futures USDⓈ-M — General Info: https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info

[2] Binance, Futures USDⓈ-M — Market Data (Symbol Price Ticker V2, Symbol Order Book Ticker, Klines): https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data

[3] Binance, Futures USDⓈ-M — Market WebSocket Streams, All Market Tickers: https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market

[4] RFC 9110, §8.6 Content-Length: https://www.rfc-editor.org/rfc/rfc9110.html#name-content-length

[5] RFC 9112, §6.3 Message Body Length: https://www.rfc-editor.org/rfc/rfc9112.html#section-6.3

[6] OWASP, CSV Injection: https://community.owasp.org/attacks/CSV_Injection

Las cifras de pruebas y la muestra de mercado proceden de ejecuciones de esta revisión y se respaldan con los archivos de `verification/`. Las fórmulas, elecciones de política y sus limitaciones se explicitan como derivaciones o decisiones de diseño, no como conclusiones empíricas de rentabilidad.
