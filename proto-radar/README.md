# PROTO SHORT RADAR 3.1

Revisión de la v3.0 recibida, con correcciones del escáner, costes, seguimiento, concurrencia y seguridad HTTP. Aplicación local experimental para observar futuros perpetuos USDT de Binance. No requiere claves de Binance ni ejecuta órdenes.

## Abrir el radar

Requiere Python 3.10 o superior. La revisión se ejecutó en Python 3.12.16 sobre Linux. El programa usa la biblioteca estándar; las pruebas visuales opcionales requieren herramientas adicionales.

1. Extraiga todo el ZIP en una carpeta nueva.
2. En Windows, abra `iniciar.bat`. En Linux/macOS, ejecute `sh iniciar.sh`.
3. El lanzador abre el navegador. La dirección por defecto es http://127.0.0.1:8765.
4. Mantenga abierto el proceso. `Ctrl+C` lo detiene.

El archivo ZIP no se ejecuta como aplicación de iPhone. El radar funciona en una computadora. Esta entrega no crea un servidor permanente ni una URL pública.

### Actualizar conservando datos

Cierre la versión anterior. Conserve una copia de su carpeta y de `radar.sqlite` antes de reutilizarlos. Copie la base a la carpeta nueva o configure `RADAR_DB` con su ruta. La migración añade un payload de evidencia (esquema 3), conserva señales y registros y no reconstruye costes ni objetivos que la versión anterior nunca guardó. Los seguimientos heredados se identifican como no verificables.

Copie las preferencias `.env` que necesite; no incluya ese archivo ni tokens al compartir el proyecto.

## Verificación de esta entrega

- Comando principal: `python3 -m unittest discover -s tests -v`.
- 102 casos: 98 ejecutados y aprobados; 4 pruebas visuales omitidas por falta de Chromium funcional.
- Python 3.12.16. Pruebas de servidor HTTP local, 429/418 simulados, concurrencia, IPv6, SQLite, cálculo de resultados y CSV.
- Barrido real acotado el 10 de diciembre de 2026, terminado a las 16:33:57 de República Dominicana: catálogo 522 contratos, 5 candidatos analizados, 21 peticiones registradas por el cliente, 0 errores. Dos resultados bloqueados, uno en vigilancia y ninguna confirmación. Duración: 75.893 segundos.
- La prueba real se hizo con Telegram desactivado y sin cuenta de trading. Es una muestra puntual, no una prueba de disponibilidad continua ni rentabilidad.
- No verificados: entrega real de Telegram, ejecución Windows/macOS, sonido/notificaciones visibles y renderizado del panel en Chromium de esta revisión.

Los registros están en `verification/`. `AUDITORIA.md` explica hallazgos, cambios y límites. El informe anterior recibido se conserva en `docs/AUDITORIA_V3_RECIBIDA.md` como antecedente, sin convertir sus afirmaciones en resultados de esta revisión.

## Funcionamiento

1. Cada ciclo actualiza ticker de 24h y funding; el catálogo se reutiliza durante una hora.
2. Elige hasta 15 candidatos combinando líderes de subida y de rango de 24h. Añade hasta 10 por rotación estable. Ambos rankings comparten el presupuesto, no lo duplican.
3. Descarga velas de 5m. Un prefiltro sin indicadores decide si pedir microestructura; el análisis completo se realiza una vez.
4. Valida funding, cambio de OI, ratio taker, spread, precio, liquidez, listado y distancias. El estado puede ser CONFIRMACION TECNICA, VIGILANCIA o BLOQUEADA.
5. Guarda señales y abre seguimiento de confirmaciones. Un límite de API conserva lo ya completado y publica un barrido parcial.
6. Ante pausa utiliza solo velas en memoria. Una pausa posterior conserva observaciones anteriores, identificadas como no vigentes.

`SCAN_SECONDS=60` es la espera entre barridos, a la que se suma la duración de las consultas. El panel consulta el servidor local cada cinco segundos cuando está visible; eso no significa que Binance se consulte cada cinco segundos. Este programa utiliza REST, sin WebSocket. El rango de 24h mejora el ranking, pero no mide directamente un pump de 15m para todo el universo.

## Costes y filtro de beneficio/riesgo

Los niveles son hipotéticos y se ajustan al tick del contrato. Los objetivos brutos permanecen en 1R, 2R y 3R, donde R es la distancia entre entrada y stop.

Por defecto:

```dotenv
FEE_PCT=0.05
SLIPPAGE_PCT=0.02
MIN_NET_RR=1.0
RR_TARGET=2
```

Las dos primeras cifras son supuestos por lado, no una tarifa consultada de su cuenta. Coste total estimado de ida y vuelta: `2 × (0.05 + 0.02) = 0.14%` del nocional de entrada. Funding no está incluido.

Para el objetivo seleccionado:

`beneficio/riesgo neto = (recorrido favorable % − coste %) / (distancia al stop % + coste %)`.

Se exige que el resultado, antes de redondear, sea al menos `MIN_NET_RR`. El objetivo evaluado aparece en cada tarjeta. TP1 en 1R bruto siempre tiene ratio neto menor que 1 cuando hay costes positivos: configurar `RR_TARGET=1` con `MIN_NET_RR=1` bloqueará las candidatas. Un ratio mayor que 1 no demuestra que el objetivo se alcance con suficiente frecuencia.

La calculadora del panel incluye esos costes en el presupuesto de pérdida al stop. El tamaño y margen son teóricos: no ajustan lotes mínimos, no conocen margen cruzado, ni calculan la liquidación de su cuenta.

## Seguimiento y estadísticas

Se guardan los objetivos y costes originales, sin recalcularlos con otra configuración posterior. Cada política TP1, TP2 y TP3 representa una salida completa independiente; no una combinación de ventas parciales. El seguimiento descriptivo continúa hasta TP3, stop o horizonte.

- Una expiración con cobertura usa el último cierre completo anterior al horizonte. No equivale automáticamente a −1R.
- Una vela que empezó antes de la señal se omite y marca `entry_partial`. Es frecuente con señales reales observadas a mitad de una vela de 5m.
- Huecos de datos, cobertura inicial incompleta y registros heredados se excluyen de tasas y rendimientos netos. El panel muestra cuántos quedan excluidos.
- Si una vela toca stop y objetivo, se marca ambigüedad y se supone stop primero. OHLC no revela cuál ocurrió realmente primero.
- MFE/MAE son extremos de velas en múltiplos de la distancia inicial al stop, no una reconstrucción exacta de ejecución intravela.
- El resultado neto en R divide por el riesgo de precio original; el ratio neto de una tarjeta divide por la pérdida estimada incluyendo costes. Son magnitudes distintas, documentadas.
- El seguimiento pagina con cursor y cuenta todos los abiertos. `TRACK_MAX` limita las consultas adicionales y reparte turnos. Si vence un seguimiento sin datos suficientes, se cierra como `DATOS_INCOMPLETOS` sin PnL inventado.
- Las métricas consultan hasta los últimos 5000 cierres; la tabla muestra hasta 200 seguimientos. Las señales pueden solaparse y no constituyen una cartera ejecutable.

## Backtest

```bash
python3 radar.py --backtest BTCUSDT
```

Descarga hasta 1500 velas de 5m, excluye las abiertas al momento de pedirlas y obtiene el tick del contrato. Necesita 24h completas para calcular el cambio diario; entra en la apertura siguiente a las velas usadas para indicadores. Las estadísticas de TP1 y del objetivo seleccionado se calculan con las salidas modeladas, no asignando −1R a toda operación sin objetivo.

Es una simulación técnica corta y sin microestructura histórica. No replica íntegramente el filtro del radar vivo. Tampoco incluye financiación ni liquidación; no demuestra rentabilidad. No existe un comando de calibración automática ni validación walk-forward en esta versión.

## Configuración y comandos

Copie `.env.example` a `.env` y active los valores necesarios. Se aceptan comentarios tras valores sin comillas o después de comillas. Se preserva `#` dentro de valores entre comillas. Las variables del entorno tienen prioridad.

```bash
python3 radar.py --check
python3 radar.py --version
python3 radar.py --once
python3 radar.py --port 8766 --open
```

Parámetros habituales: `HOT_COUNT`, `ROTATE_COUNT`, `SCAN_SECONDS`, `MIN_VOLUME`, `MAX_STOP_PCT`, `CONFIRM_SCORE`, `PULL_MIN`, `PULL_MAX`, `MIN_NET_RR`, `RR_TARGET`, `FEE_PCT`, `SLIPPAGE_PCT`, `TRACK_HOURS`, `TRACK_MAX`, `RETENTION_DAYS`, `WEIGHT_LIMIT`.

`--once` imprime observaciones de un barrido. Un consumidor que necesite el estado de pausa/completitud debe consultar `/api/state`, que expone `selected`, `attempted`, `scanned` y `partial`.

### Telegram

Configure `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` juntos. `python3 radar.py --test-telegram` enviará un mensaje real al chat configurado: úselo cuando quiera comprobar esa entrega. El software no necesita credenciales de Binance.

Los avisos de barrido parcial se identifican como observaciones guardadas que requieren verificación actual. Los cierres sin cobertura suficiente indican que están excluidos de rendimiento. Las entregas fallidas no tienen cola persistente; un reinicio reinicia el enfriamiento de avisos por símbolo. No se probó un envío real en esta revisión.

## API y seguridad local

`/api/state`, `/health`, `/api/history`, `/api/history.csv`, `/api/stats`, `/api/outcomes`. Solo GET/HEAD. El servidor escucha en loopback, valida Host y usa cabeceras de seguridad. Los datos del panel se construyen con nodos/textContent. Las respuestas 304 no llevan cuerpo ni Content-Length incorrecto.

No exponga este servidor directamente a internet. El acceso remoto requiere una arquitectura con autenticación y TLS que no forma parte de este paquete.

429/418/403 activan pausas persistentes; 418 conserva una espera de tres días o Retry-After si es mayor. El peso de algunas respuestas se estima porque Binance declara inexactas sus cabeceras. No es una garantía de evitar bloqueos ni incorpora tráfico de otras aplicaciones que comparten IP.

La exportación CSV neutraliza prefijos de fórmulas, controles y variantes de ancho completo. No se verificó abrir/guardar/reabrir el archivo en todas las hojas de cálculo.

## Pruebas y demostración

```bash
python3 -m unittest -v tests.test_radar
python3 -m unittest discover -s tests -v
python3 -m tests.fake_binance 8799
```

En otra terminal, configure `RADAR_API_BASE=http://127.0.0.1:8799` y arranque el radar. Puede poner ese valor en `.env`, o usar sintaxis de variables de su sistema. La interfaz indica DEMOSTRACIÓN cuando la fuente es loopback. Los datos ficticios no son cotizaciones.

Las cuatro pruebas de navegador usan Playwright Python y un Chromium funcional indicado mediante `RADAR_TEST_CHROMIUM` o disponible en PATH. Si faltan, se registran como omitidas; no son pruebas aprobadas.

Fuentes primarias y fórmulas detalladas: `AUDITORIA.md`.
