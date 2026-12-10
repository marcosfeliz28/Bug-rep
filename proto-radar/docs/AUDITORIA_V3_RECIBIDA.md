# Auditoría de PROTO SHORT RADAR 2.0 y 100 mejoras de la versión 3.0

## Parte 1. Hallazgos de la auditoría (versión 2.0)

Gravedad: **A** alta, **M** media, **B** baja.

| # | Grav. | Hallazgo | Resuelto en |
|---|---|---|---|
| H1 | A | El servidor no validaba la cabecera `Host`: una web maliciosa podía leer el panel local mediante DNS rebinding. | Mejora 1 |
| H2 | A | La pausa por 429/418 vivía solo en memoria: reiniciar el programa la saltaba y podía agravar un baneo de IP. | 18 |
| H3 | A | Un valor mal escrito en `PORT`, `SCAN_SECONDS` o `MIN_VOLUME` hacía caer el programa con una traza, o fallaba en cada barrido. | 74 |
| H4 | M | Velas malformadas (NaN, negativas, campos ausentes) no se validaban; un `priceChangePercent` ausente lanzaba `KeyError`. | 35, 55 |
| H5 | M | Las variables globales de límite (`PAUSE_UNTIL`, `WEIGHT`) se leían y escribían entre hilos sin bloqueo. | 26 |
| H6 | M | La rotación se ordenaba por cambio de precio, que varía en cada ciclo: algunos símbolos podían no analizarse nunca. | 30 |
| H7 | M | Sin reintentos: un fallo de red puntual marcaba todo el barrido como «Sin conexión» y vaciaba el panel. | 19 |
| H8 | M | Los errores por símbolo se tragaban sin dejar rastro de cuál falló ni por qué. | 29 |
| H9 | M | Se usaba el reloj local para decidir si una vela estaba cerrada; con el reloj desfasado se analizaban velas abiertas. | 25 |
| H10 | M | Stops y objetivos sin ajustar al tick del contrato: precios imposibles de introducir en una orden. | 39 |
| H11 | M | Se repetía el mismo aviso de Telegram cada vela mientras durase la condición. | 69 |
| H12 | M | `/health` devolvía lo mismo que `/api/state` y siempre 200, incluso sin datos: inútil para monitorizar. | 9 |
| H13 | M | Sin `Content-Length` ni soporte de `HEAD`; cualquier método distinto de GET devolvía un 501 genérico. | 4, 5, 6 |
| H14 | M | Los objetivos 1R/2R/3R ignoraban comisiones: el «1R» real es menor que 1. | 49 |
| H15 | B | El ATR era una media simple de 14 rangos (así documentado), menos robusta que el ATR de Wilder. | 38 |
| H16 | B | El RSI se recalculaba 7 veces por símbolo sobre la serie completa. | 37 |
| H17 | B | División por cero posible si el primer dato de OI era 0 (se contaba como error del símbolo). | 32 |
| H18 | B | `Ctrl+C` terminaba con una traza; un puerto ocupado, también. | 33, 34 |
| H19 | B | HTML sin `<head>`/`<body>`, controles sin etiqueta, sin estados de foco: accesibilidad deficiente. | 85, 100 |
| H20 | B | El botón «Actualizar historial» no hacía nada fuera de la vista de historial, sin indicarlo. | 97 |
| H21 | B | Señales a favor y bloqueos mezclados en la misma lista `reasons`. | 41 |
| H22 | B | Código en líneas de más de 800 caracteres en un único archivo: prácticamente imposible de revisar. | 78 |
| H23 | B | Cada petición HTTP escribía una línea en la consola, ocultando los mensajes útiles. | 77 |
| H24 | B | El panel seguía consultando cada 5 s con la pestaña oculta y sin espera creciente ante fallos. | 88 |

Lo que ya estaba bien y se conserva: solo lectura, solo localhost, sin claves de Binance, CSP, inserción
con `textContent` (sin `innerHTML`), SQLite en WAL con clave primaria que evita duplicados, bloqueo de la
señal cuando faltan datos de microestructura y vaciado del panel cuando se pierde la conexión.

## Parte 2. Las 100 mejoras

### Seguridad
1. Validación de la cabecera `Host` contra DNS rebinding (403 si no es localhost).
2. CSP endurecida: `default-src 'none'` con directivas explícitas y `form-action 'none'`.
3. Cabeceras `X-Frame-Options`, `Cross-Origin-Resource-Policy`, `Cross-Origin-Opener-Policy` y `Permissions-Policy`.
4. Los métodos de escritura (POST, PUT, DELETE, PATCH, OPTIONS) reciben 405 con `Allow: GET, HEAD`.
5. Respuestas HTTP/1.1 correctas con `Content-Length`.
6. Soporte de `HEAD`.
7. Tiempo límite de 15 s por conexión para que clientes lentos no retengan hilos.
8. La cabecera `Server` ya no revela la versión de Python.
9. `/health` propio: resumen mínimo sin filas y 503 cuando el radar no está sano.
10. Parámetros de consulta validados (rangos y formatos) con 400 en lugar de 500.
11. Formato del token y del chat de Telegram validado al arrancar; el token nunca aparece en logs.
12. Contexto TLS explícito con verificación de certificados y `User-Agent` genérico.
13. Tamaño máximo de respuesta (20 MB) y validación del tipo de cada respuesta de la API.
14. El CSV neutraliza celdas que empiezan por `=`, `+`, `-` o `@` (inyección de fórmulas).
15. `RADAR_API_BASE` solo admite `https://` o `http://localhost`.
16. Enlaces externos con `rel="noopener noreferrer"`.
17. Errores JSON uniformes (400/403/404/405/500) sin trazas ni rutas internas.

### Fiabilidad frente a la API
18. La pausa por límite se guarda en SQLite y sobrevive a reinicios.
19. Reintentos con espera creciente ante fallos de red y errores 5xx.
20. Los 4xx no se reintentan; el 451 se explica («no disponible desde esta región»).
21. El 403 del cortafuegos de Binance se trata como límite y pausa la API.
22. Pausa preventiva configurable (`WEIGHT_LIMIT`) alineada con la ventana real del minuto.
23. Separación mínima configurable entre peticiones (`REQUEST_GAP_MS`).
24. Respuestas comprimidas con gzip (menos ancho de banda en el ticker completo).
25. Sincronización con el reloj del servidor para decidir qué velas están cerradas.
26. Estado del cliente protegido con bloqueo entre hilos.
27. Métricas de peticiones, errores, latencia y desfase de reloj.
28. El motivo de la pausa se guarda y se muestra en el panel con cuenta atrás.
29. Un símbolo defectuoso no detiene el barrido y queda registrado cuál fue y por qué.
30. Rotación alfabética estable que garantiza recorrer todo el universo.
31. Se descartan tickers sin actualizar desde hace más de 10 minutos.
32. Protección contra división por cero en OI y contra libros cruzados en el spread.
33. Apagado limpio con `Ctrl+C` o SIGTERM.
34. Mensaje claro si el puerto está ocupado.

### Análisis
35. Validación completa de velas: NaN, valores no positivos, máximos menores que mínimos, campos ausentes.
36. Reloj inyectable (`now_ms`): análisis determinista y comprobable.
37. RSI calculado en una sola pasada y protegido cuando faltan datos.
38. ATR de Wilder real en lugar de la media simple de rangos.
39. Stop y objetivos ajustados al `tickSize` del contrato.
40. Desglose auditable del score: cada señal con sus puntos.
41. Señales, advertencias y bloqueos en campos separados.
42. Nueva señal: divergencia bajista de RSI.
43. Nueva señal: mecha superior de rechazo cerca del máximo.
44. Nueva señal: precio por debajo del VWAP de 4h.
45. Contexto de mercado: penalización cuando BTC sube con fuerza.
46. Nuevo bloqueo: contrato listado hace pocos días.
47. Nuevo bloqueo: prima excesiva entre precio de marca y último precio.
48. Nuevo bloqueo: stop tan ajustado que las comisiones se comen el riesgo.
49. R:R neto de comisiones y deslizamiento para cada objetivo.
50. Grado A–D además del score.
51. Ratio taker promediado en tres periodos en vez de un solo dato.
52. Interés abierto en USD, hora del próximo funding, ATR en % y máximo de 4h en cada resultado.
53. Umbrales configurables: retroceso, stop máximo, score de confirmación, días de listado.
54. El backtest y el radar comparten exactamente la misma función de análisis.
55. Ticker incompleto o precio inválido: se descarta sin excepción.

### Datos y seguimiento
56. Seguimiento MFE/MAE de cada confirmación durante 24 h (configurable).
57. Criterio conservador (el stop cuenta primero) y avance incremental sin reprocesar velas.
58. Estadísticas de resultados en `/api/stats`.
59. Listado de seguimientos en `/api/outcomes`.
60. Backtest técnico por línea de comandos (`--backtest`).
61. Migraciones de esquema con `user_version`; una base de la 2.0 se actualiza sola.
62. Columnas `score` y `created` e índice por símbolo.
63. Historial con filtros (símbolo, estado, score, fecha) y paginación.
64. Exportación del historial a CSV.
65. Tabla de metadatos para estado persistente.
66. Mantenimiento diario (`PRAGMA optimize`, checkpoint del WAL) y `synchronous=NORMAL`.
67. Retención configurable, aplicada también a los seguimientos cerrados.
68. Suite de 36 pruebas automáticas (antes 6), incluido un barrido de extremo a extremo.

### Avisos
69. Enfriamiento por símbolo para no repetir avisos.
70. Score mínimo configurable para avisar.
71. Mensaje de Telegram con objetivos, riesgo, R:R neto y descargo.
72. Aviso al cerrarse un seguimiento (stop, objetivo o expiración).
73. `--test-telegram` para comprobar la configuración.

### Configuración y operación
74. Configuración centralizada y validada, con mensajes de error legibles.
75. Soporte de archivo `.env`.
76. Opciones `--port`, `--open`, `--once`, `--check` y `--version`.
77. Registro con niveles y hora; las peticiones HTTP solo en `DEBUG`.
78. Código modular y legible (`config`, `binance`, `analysis`, `scanner`, `storage`, `tracker`, `server`…).
79. `radar.py` sigue funcionando como antes y comprueba la versión de Python.
80. `iniciar.bat` detecta si falta Python y abre el navegador.
81. `iniciar.sh` para Linux y macOS.
82. `.env.example` documentado y `.gitignore` que excluye credenciales y bases de datos.
83. Binance simulado para probar y hacer demostraciones sin red.
84. `ETag` y respuestas 304 para el estado y los archivos estáticos.

### Panel
85. HTML semántico y válido con metadatos e icono.
86. Tarjetas con color por estado, insignias y barra de score; bloqueadas al final.
87. Aviso destacado de desconexión, pausa (con cuenta atrás) y datos antiguos, con el panel atenuado.
88. Cabecera de estado en vivo y sondeo eficiente: se pausa con la pestaña oculta y espera más tras fallos.
89. Alerta sonora al aparecer una confirmación nueva.
90. Notificaciones del navegador.
91. Número de confirmaciones en el título de la pestaña.
92. Preferencias guardadas entre sesiones.
93. Favoritos (siempre arriba) y silenciado de avisos por símbolo.
94. Filtros nuevos: score mínimo, solo favoritos, sentido del orden y más criterios.
95. Calculadora de tamaño de posición con margen, liquidación aproximada y aviso si llega antes que el stop.
96. Gráfica con soporte, stop y objetivos, descripciones emergentes y texto alternativo.
97. Pestañas de Historial (paginado, exportable) y Seguimiento (estadísticas y tabla).
98. Tema claro y oscuro.
99. Atajos de teclado y ventana de ayuda que explica cada concepto.
100. Accesibilidad y adaptación: etiquetas, regiones `aria-live`, foco visible, enlace de salto, móvil e impresión.

## Parte 3. Qué se verificó y qué no

Verificado en esta revisión: las 36 pruebas pasan; un barrido completo contra el Binance simulado produce
los cuatro estados esperados; el panel se abrió en Chromium sin errores de consola ni violaciones de CSP,
en escritorio y móvil, con historial, seguimiento, ayuda y calculadora.

No verificado: respuestas reales de Binance (desde el entorno de revisión Binance responde 451 por región;
el radar lo detecta y lo explica), entrega real por Telegram, ejecución en Windows y macOS, sonido y
notificaciones en un navegador con interfaz. Las señales nuevas (42–44) y la penalización de BTC cambian
la puntuación respecto a la 2.0: los umbrales siguen sin calibrar.
