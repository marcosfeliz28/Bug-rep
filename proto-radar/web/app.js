'use strict';
/* PROTO SHORT RADAR — panel. Sin dependencias; todo el texto se inserta con textContent. */
const $ = id => document.getElementById(id);
const CONFIRMED = 'CONFIRMACION TECNICA';
const STATUS = {
  'CONFIRMACION TECNICA': ['s-confirm', 'Confirmación técnica'],
  'VIGILANCIA': ['s-watch', 'Vigilancia'],
  'BLOQUEADA': ['s-block', 'Bloqueada'],
};

// --- preferencias persistentes ---------------------------------------------
const saved = (() => { try { return JSON.parse(localStorage.getItem('radar.settings')) || {}; } catch { return {}; } })();
const settings = Object.assign({
  q: '', mode: '', sort: 'score', desc: true, minScore: 0, favOnly: false, sound: false, notify: false,
  theme: null, risk: '', lev: '', view: 'radar', favs: [], muted: [],
}, saved);
const persist = () => { try { localStorage.setItem('radar.settings', JSON.stringify(settings)); } catch { /* modo privado */ } };

let state = { rows: [] }, etag = null, online = false, failures = 0, timer = null, inFlight = false;
let historyRows = [], historyDone = false, stats = null, outcomes = [];
let known = null; // confirmaciones ya vistas, para avisar solo de las nuevas
const openDetails = new Set();
let audio = null;
let marketClock = null;
const copyRows = new WeakMap();

// --- utilidades --------------------------------------------------------------
const num = x => x === null || x === undefined || !Number.isFinite(Number(x)) ? null : Number(x);
const fmt = x => num(x) === null ? 'N/D' : Number(x).toLocaleString('en-US', { maximumSignificantDigits: 8, useGrouping: false });
const pct = (x, d = 2) => num(x) === null ? 'N/D' : Number(x).toFixed(d) + '%';
const usd = x => num(x) === null ? 'N/D' : Number(x).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const big = x => num(x) === null ? 'N/D' : Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 }).format(x);
const ratio = x => num(x) === null ? 'N/D' : Number(x).toFixed(2);
// El navegador puede tener otro reloj que el proceso del radar. Cada respuesta
// de estado (también 304) renueva esta referencia; performance.now no depende
// de ajustes manuales del reloj del usuario.
function syncMarketClock(value) {
  const epoch = num(value);
  if (epoch !== null && epoch > 0) marketClock = { epoch, mono: performance.now() };
}
function marketNow() {
  return marketClock ? marketClock.epoch + performance.now() - marketClock.mono
    : Date.now() + (num(state.clock_offset_ms) || 0);
}
function backendNow() { return marketNow() - (num(state.clock_offset_ms) || 0); }
function apiPaused() { return Boolean(state.api_paused) || (state.pause_until || 0) * 1000 > backendNow(); }
function ago(ms) {
  if (!ms) return 'N/D';
  const s = Math.max(0, Math.round((marketNow() - ms) / 1000));
  if (s < 90) return `hace ${s} s`;
  if (s < 5400) return `hace ${Math.round(s / 60)} min`;
  if (s < 172800) return `hace ${Math.round(s / 3600)} h`;
  return `hace ${Math.round(s / 86400)} d`;
}
function until(ms) {
  const s = Math.round((ms - backendNow()) / 1000);
  if (s <= 0) return 'ahora';
  if (s < 120) return `${s} s`;
  if (s < 7200) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}
function el(tag, props, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === 'class') n.className = v;
    else if (k === 'text') n.textContent = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v !== false && v !== null && v !== undefined) n.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children) if (c !== null && c !== undefined && c !== false) n.append(c);
  return n;
}
const svgEl = (tag, attrs) => {
  const n = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
};
const idOf = x => `${x.symbol}|${x.candle}|${x.status}`;

// --- gráfica -----------------------------------------------------------------
function spark(x) {
  const a = (x.series || []).map(Number).filter(Number.isFinite);
  if (a.length < 2) return null;
  const levels = [[x.support, 'var(--warn)', 'soporte'], [x.stop, 'var(--bad)', 'stop'], ...(x.targets || []).map((t, i) => [t, 'var(--ok)', `objetivo ${i + 1}`])]
    .filter(l => num(l[0]) !== null);
  const all = a.concat(levels.map(l => Number(l[0])));
  const lo = Math.min(...all), hi = Math.max(...all), y = v => 75 - (v - lo) / (hi - lo || 1) * 70;
  const svg = svgEl('svg', { viewBox: '0 0 300 80', class: 'spark', role: 'img', preserveAspectRatio: 'none',
    'aria-label': `Cierres de 4 h de ${x.symbol}: de ${fmt(a[0])} a ${fmt(a[a.length - 1])}` });
  for (const [v, color, name] of levels) {
    const line = svgEl('line', { x1: 0, x2: 300, y1: y(v), y2: y(v), stroke: color, 'stroke-dasharray': '4 4', 'vector-effect': 'non-scaling-stroke' });
    line.append(Object.assign(svgEl('title', {}), { textContent: `${name}: ${fmt(v)}` }));
    svg.append(line);
  }
  svg.append(svgEl('polyline', { points: a.map((v, i) => `${(i * 300 / (a.length - 1)).toFixed(1)},${y(v).toFixed(1)}`).join(' '),
    fill: 'none', stroke: 'var(--accent)', 'stroke-width': 1.5, 'vector-effect': 'non-scaling-stroke' }));
  return svg;
}

// --- calculadora de riesgo -----------------------------------------------------
function calc(x) {
  const risk = Number(settings.risk), lev = Number(settings.lev), live = num(x.live), stop = num(x.stop);
  if (!(risk > 0) || live === null || stop === null || stop <= live) return null;
  const cost = num(x.cost_pct);
  if (cost === null || cost < 0) return el('div', { class: 'calc', text: 'Este registro no conserva los costes estimados; tamaño no calculable.' });
  const qty = risk / (stop - live + live * cost / 100), notional = qty * live;
  const box = el('div', { class: 'calc' }, el('div', { text: `Pérdida teórica al stop ${usd(risk)} USD, con costes ${pct(cost)}: tamaño ≈ ${fmt(qty)} · nocional ≈ ${usd(notional)} USD` }));
  if (lev >= 1) {
    box.append(el('div', { text: `Con ${lev}x: margen teórico ≈ ${usd(notional / lev)} USD. Liquidación no calculada: requiere las condiciones de tu cuenta y contrato.` }));
  }
  box.append(el('small', { text: 'Estimación sin ajuste al lote mínimo ni funding. El deslizamiento real puede superar el supuesto.' }));
  return box;
}

function usable(x) {
  const age = x.observed ? marketNow() - x.observed : Infinity;
  return online && !apiPaused() && x.data_complete === true && x.actionable === true
    && ['Conectado', 'Parcial'].includes(state.status) && age >= -10000
    && age <= Math.max(180000, 3 * (state.interval || 60) * 1000);
}

// --- tarjetas ----------------------------------------------------------------
function card(x) {
  const [cls, label] = STATUS[x.status] || ['', x.status];
  const fav = settings.favs.includes(x.symbol), muted = settings.muted.includes(x.symbol);
  const a = el('article', { class: cls });
  const toggle = list => () => {
    const i = settings[list].indexOf(x.symbol);
    if (i < 0) settings[list].push(x.symbol); else settings[list].splice(i, 1);
    persist(); render();
  };
  a.append(el('div', { class: 'card-head' },
    el('button', { class: 'icon' + (fav ? ' on' : ''), type: 'button', 'aria-pressed': String(fav), title: fav ? 'Quitar de favoritos' : 'Añadir a favoritos', text: fav ? '★' : '☆', onclick: toggle('favs') }),
    el('h2', {}, el('a', { href: `https://www.binance.com/es/futures/${encodeURIComponent(x.symbol)}`, target: '_blank', rel: 'noopener noreferrer', title: 'Abrir en Binance Futures', text: x.symbol })),
    el('span', { class: 'badge ' + cls, text: label }),
    el('button', { class: 'icon' + (muted ? ' on' : ''), type: 'button', 'aria-pressed': String(muted), title: muted ? 'Reactivar avisos de este símbolo' : 'Silenciar avisos de este símbolo', text: muted ? '🔕' : '🔔', onclick: toggle('muted') }),
    el('div', { class: 'score', title: 'Suma de señales; no es una probabilidad' },
      el('span', { text: `${x.status === 'BLOQUEADA' ? '' : x.grade || ''} ${x.score}/100`.trim() }),
      el('div', { class: 'bar' }, el('i')))));
  a.querySelector('.bar i').style.width = Math.max(0, Math.min(100, Number(x.score) || 0)) + '%';
  a.append(el('small', { title: new Date(x.candle).toLocaleString('es'), text: `Vela ${ago(x.candle)} · observado ${ago(x.observed)}` }));

  const m = el('div', { class: 'metrics' });
  const signed = v => num(v) === null ? '' : v >= 0 ? 'up' : 'down';
  for (const [k, v, c, title] of [
    ['Precio', fmt(x.live)], ['24h', pct(x.day), signed(x.day)], ['15m', pct(x.m15), signed(x.m15)],
    ['1h', pct(x.h1), signed(x.h1)], ['4h', pct(x.h4), signed(x.h4)], ['RSI', num(x.rsi) === null ? 'N/D' : x.rsi.toFixed(1)],
    ['Vol. relativo', num(x.rvol) === null ? 'N/D' : x.rvol.toFixed(2) + '×'], ['Retroceso', pct(x.pull)],
    ['ATR', pct(x.atr_pct), '', 'Volatilidad media por vela de 5m'],
    ['Funding', pct(x.funding, 4), '', x.next_funding ? 'Próximo cobro en ' + until(x.next_funding) : ''],
    ['OI 1h', pct(x.oi), '', x.oi_value ? 'Interés abierto ≈ ' + big(x.oi_value) + ' USD' : ''],
    ['Taker C/V', num(x.taker) === null ? 'N/D' : x.taker.toFixed(2)], ['Spread', pct(x.spread, 3)],
    ['Volumen 24h', big(x.volume)], ['Stop', fmt(x.stop)], ['Riesgo', pct(x.riskpct)],
  ]) m.append(el('div', { class: c || '', title: title || null }, el('span', { text: k }), v));
  a.append(m);
  const chart = spark(x);
  if (chart) a.append(chart);

  const tags = el('ul', { class: 'tags', 'aria-label': 'Señales y bloqueos' });
  // Compatibilidad con registros de la versión 2.0, que mezclaban señales y bloqueos en `reasons`.
  for (const r of x.reasons || []) tags.append(el('li', { text: r }));
  for (const r of x.warnings || []) tags.append(el('li', { class: 'w', text: r }));
  for (const r of x.blocks || []) tags.append(el('li', { class: 'b', text: '⛔ ' + r }));
  if (tags.children.length) a.append(tags);

  if ((x.targets || []).length) {
    a.append(el('p', { class: 'levels', text: 'Objetivos hipotéticos: ' + x.targets.map((t, i) => `TP${i + 1} ${fmt(t)}${x.net_rr && num(x.net_rr[i]) !== null ? ` (beneficio/riesgo neto ${ratio(x.net_rr[i])})` : ''}`).join(' · ') }));
    if (x.rr_target) a.append(el('p', { class: 'sub', text: `Filtro de beneficio/riesgo: TP${x.rr_target} ≥ ${ratio(x.min_net_rr)}. Ratio estimado: ${ratio(x.selected_net_rr)}. No es una probabilidad de alcanzarlo.` }));
    const c = calc(x);
    if (c) a.append(c);
  }
  if ((x.breakdown || []).length) {
    const key = idOf(x);
    const d = el('details', { open: openDetails.has(key) }, el('summary', { text: 'Desglose del score' }));
    d.addEventListener('toggle', () => d.open ? openDetails.add(key) : openDetails.delete(key));
    const t = el('table');
    for (const [name, points] of x.breakdown) t.append(el('tr', {}, el('td', { text: name }), el('td', { class: 'n', text: (points > 0 ? '+' : '') + points })));
    d.append(t);
    a.append(d);
  }
  if (x.status !== 'BLOQUEADA' && (x.targets || []).length) {
    const b = el('button', { type: 'button', class: 'copy-setup', 'data-observed': x.observed || 0, disabled: settings.view !== 'radar' || !usable(x), text: 'Copiar setup hipotético', title: 'Disponible con los datos completos y recientes de este símbolo, sin pausa API' });
    copyRows.set(b, x);
    b.addEventListener('click', async () => {
      if (settings.view !== 'radar' || !usable(x)) return;
      const text = `${x.symbol} SHORT experimental | Entrada ${fmt(x.live)} | SL ${fmt(x.stop)} (${pct(x.riskpct)}) | TP ${x.targets.map(fmt).join(' / ')} | Score ${x.score}/100 | No es recomendación`;
      try { await navigator.clipboard.writeText(text); b.textContent = 'Copiado ✓'; } catch { b.textContent = 'No se pudo copiar'; }
      setTimeout(() => { b.textContent = 'Copiar setup hipotético'; }, 2000);
    });
    a.append(b);
  }
  return a;
}

function visibleRows() {
  const q = settings.q.trim().toUpperCase(), key = settings.sort, dir = settings.desc ? -1 : 1;
  const source = settings.view === 'history' ? historyRows : state.rows || [];
  const rows = source.filter(x => String(x.symbol).includes(q) && (!settings.mode || x.status === settings.mode)
    && (Number(x.score) || 0) >= settings.minScore && (!settings.favOnly || settings.favs.includes(x.symbol)));
  const value = x => key === 'symbol' ? x.symbol : num(x[key]);
  return rows.sort((a, b) => {
    const fa = settings.favs.includes(a.symbol), fb = settings.favs.includes(b.symbol);
    if (fa !== fb) return fa ? -1 : 1; // favoritos primero
    if (key === 'score' && settings.desc && (a.status === 'BLOQUEADA') !== (b.status === 'BLOQUEADA')) return a.status === 'BLOQUEADA' ? 1 : -1; // bloqueadas al final
    const va = value(a), vb = value(b);
    if (va === null || vb === null) return (va === null) - (vb === null); // sin dato, al final
    return key === 'symbol' ? dir * String(va).localeCompare(String(vb)) : dir * (va - vb);
  });
}

function quality(value) {
  return ({ complete: 'Completa', pending_initial: 'Esperando operaciones del tramo inicial', pending_candles: 'Esperando velas pendientes', entry_partial: 'Entrada anterior sin cubrir', gap: 'Hueco de datos', invalid: 'Datos inválidos', legacy_unverified: 'Registro anterior sin trazabilidad' })[value] || value || 'Sin verificar';
}
function excursion(outcome, key) {
  if (!outcome.metric_valid || outcome.coverage_pending || num(outcome[key]) === null
      || (num(outcome.coverage_through_ms) !== null && outcome.coverage_through_ms < outcome.opened)) return 'N/D';
  return Number(outcome[key]).toFixed(2) + 'R';
}

function renderTracking() {
  const box = $('stats');
  box.replaceChildren();
  const s = stats || {};
  const grid = el('div', { class: 'grid' });
  for (const [k, v] of [['Cerrados observados', s.closed ?? 0], ['Abiertos', s.open ?? 0], ['Datos completos', s.metric_eligible ?? 0], ['Excluidos de métricas', s.metric_excluded ?? 0], ['Tocó TP1', s.tp1_rate == null ? 'N/D' : s.tp1_rate + '%'],
    ['Stop directo', s.stop_first_rate == null ? 'N/D' : s.stop_first_rate + '%'], ['MFE medio', s.avg_mfe_r == null ? 'N/D' : s.avg_mfe_r + 'R'], ['MAE medio', s.avg_mae_r == null ? 'N/D' : s.avg_mae_r + 'R']])
    grid.append(el('div', { class: 'stat' }, el('b', { text: String(v) }), el('span', { text: k })));
  box.append(grid, el('p', { class: 'sub', text: 'Seguimiento con operaciones agregadas para cubrir el tramo inicial y velas cerradas de 5m después. Si faltan datos, espera su recuperación. Las métricas excluyen registros sin cobertura verificable. Una vela posterior que toca stop y objetivo se marca ambigua y se calcula con stop primero. Se admite un seguimiento abierto por símbolo; distintos símbolos pueden estar correlacionados. No es rentabilidad de una cartera ni ejecución real.' }));
  if (s.closed_total > s.closed) box.append(el('p', { class: 'sub', text: `Muestra: últimos ${s.closed} de ${s.closed_total} cierres. La tabla muestra hasta 200 seguimientos.` }));
  if (s.metric_excluded) box.append(el('p', { class: 'warn', text: 'Cobertura insuficiente: ' + Object.entries(s.excluded_quality || {}).map(([k, v]) => `${quality(k)}: ${v}`).join(' · ') }));
  if (s.overlap_excluded) box.append(el('p', { class: 'sub', text: `Solapamientos heredados excluidos de las métricas: ${s.overlap_excluded}. Los registros originales permanecen en el historial.` }));
  if (s.expectancy_r_tp1 != null) box.append(el('p', { class: 'sub', text: `Resultado neto medio simulado con salida completa en TP1/stop/vencimiento: ${fmt(s.expectancy_r_tp1)}R · muestra ${s.net_sample_tp1}. No incluye funding ni liquidación.` }));
  if (!outcomes.length) { box.append(el('article', { class: 'empty', text: 'Aún no hay confirmaciones en seguimiento.' })); return; }
  const t = el('table', {}, el('tr', {}, ...['Símbolo', 'Abierto', 'Entrada', 'Stop', 'Resultado', 'MFE', 'MAE', 'Cobertura', 'Score'].map((h, i) => el('th', { class: i > 1 && i !== 4 ? 'n' : '', scope: 'col', text: h }))));
  for (const o of outcomes) t.append(el('tr', {}, el('td', { text: o.symbol }), el('td', { title: new Date(o.opened).toLocaleString('es'), text: ago(o.opened) }),
    el('td', { class: 'n', text: fmt(o.entry) }), el('td', { class: 'n', text: fmt(o.stop) }), el('td', { class: o.closed ? (o.tp_hit ? 'up' : 'down') : '', text: o.result || `En curso${o.tp_hit ? ' (TP' + o.tp_hit + ')' : ''}` }),
    el('td', { class: 'n', text: excursion(o, 'mfe_r') }), el('td', { class: 'n', text: excursion(o, 'mae_r') }), el('td', { text: quality(o.data_quality) + (o.ambiguous ? ' · orden intravela ambiguo' : '') }), el('td', { class: 'n', text: o.score ?? '' })));
  box.append(el('div', { class: 'scroll' }, t));
}

function render() {
  const view = settings.view, root = $('rows');
  for (const b of document.querySelectorAll('.tabs button')) b.setAttribute('aria-selected', String(b.dataset.view === view));
  $('stats').hidden = view !== 'tracking';
  root.hidden = view === 'tracking';
  $('csv').hidden = $('reload').hidden = view === 'radar';
  $('more').hidden = view !== 'history' || historyDone || !historyRows.length;
  if (view === 'tracking') return renderTracking();
  const rows = visibleRows();
  root.replaceChildren(...rows.map(card));
  if (!rows.length) {
    const total = (view === 'history' ? historyRows : state.rows || []).length;
    root.append(el('article', { class: 'empty', text: !online && view === 'radar' ? 'Sin conexión con el radar local.'
      : total ? 'Ningún resultado coincide con los filtros.'
      : view === 'history' ? 'El historial está vacío.' : 'Ninguna moneda cumple ahora los criterios de pump. El radar sigue barriendo.' }));
  }
}

// --- cabecera de estado ------------------------------------------------------
function chip(text, cls) { return el('span', { class: 'chip ' + (cls || ''), text }); }
function renderHealth() {
  const box = $('health'), banner = $('banner');
  const age = state.updated ? Math.round(backendNow() / 1000 - state.updated) : null;
  const paused = apiPaused();
  const stale = !online || paused || !['Conectado', 'Parcial'].includes(state.status) || age === null || age > Math.max(180, 3 * (state.interval || 60));
  document.body.classList.toggle('stale', stale && settings.view === 'radar');
  for (const button of document.querySelectorAll('.copy-setup')) button.disabled = settings.view !== 'radar' || !usable(copyRows.get(button) || {});
  let message = '';
  if (!online) message = 'Sin conexión con el radar local. ¿Sigue abierto el proceso? Datos no utilizables.';
  else if (paused) message = `API de Binance en pausa (${state.pause_reason || 'límite'}). Se reanuda en ${until(state.pause_until * 1000)}. No reinicie para evadirla.`;
  else if (state.status === 'Sin conexión') message = `Sin conexión con Binance${state.last_error ? ' (' + state.last_error + ')' : ''}. Reintentando…`;
  else if (stale && age !== null) message = `Datos antiguos: último barrido hace ${age} s. No los use para decidir.`;
  else if (state.partial) message = 'Cobertura parcial del mercado: se conservan las filas completas y recientes. Revise el error del símbolo afectado.';
  if ((state.config_warnings || []).length) message = [message, ...state.config_warnings].filter(Boolean).join(' ');
  if (state.data_mode === 'simulated') message = 'DEMOSTRACIÓN · datos simulados, no cotizaciones actuales. ' + message;
  banner.hidden = !message;
  banner.textContent = message;
  banner.className = 'banner' + (online && paused ? ' info' : '');
  const rows = state.rows || [], confirmed = rows.filter(x => x.status === CONFIRMED).length;
  document.title = (confirmed ? `(${confirmed}) ` : '') + 'PROTO RADAR 3.2';
  const ok = online && (state.status === 'Conectado');
  box.replaceChildren(
    chip(online ? state.status || '…' : 'Desconectado', ok ? 'ok' : online && String(state.status).startsWith('Parcial') ? 'warn' : 'bad'),
    chip(age === null ? 'Sin barrido aún' : `Barrido hace ${age} s`, stale ? 'bad' : ''),
    chip(state.next_scan ? `Próximo en ${until(state.next_scan * 1000)}` : 'Próximo: N/D'),
    chip(`Universo ${state.universe || 0} · completados ${state.scanned || 0}/${state.selected ?? state.scanned ?? 0}`),
    chip(`Resultados ${rows.length} · confirmaciones ${confirmed}`, confirmed ? 'ok' : ''),
    chip(`BTC 24h ${pct(state.btc)}`, num(state.btc) !== null && state.btc >= 5 ? 'warn' : ''),
    chip(`Peso API ${state.used_weight_1m ?? 'N/D'}${state.weight_estimated ? ' (estimado)' : ''}`),
    chip(`Cuota datos 5 min ${state.data_requests_5m ?? 'N/D'}/${state.data_limit_5m ?? 'N/D'}`),
    chip(`Errores ${state.errors ?? 0}`, state.errors ? 'warn' : ''),
    chip(`En seguimiento ${state.tracking ?? 0}`));
  if (state.last_error && state.errors) box.lastChild.before(chip('Último error: ' + state.last_error, 'warn'));
  $('foot').textContent = `v${state.app_version || '?'} · costes estimados ${pct(state.cost_pct)} ida y vuelta · Telegram ${state.telegram ? 'activado' : 'desactivado'}`
    + (state.scan_ms ? ` · barrido en ${(state.scan_ms / 1000).toFixed(1)} s` : '');
}

// --- avisos ------------------------------------------------------------------
function beep() {
  if (!audio) return;
  try {
    for (const [f, t] of [[880, 0], [660, .18]]) {
      const o = audio.createOscillator(), g = audio.createGain();
      o.frequency.value = f; g.gain.setValueAtTime(.15, audio.currentTime + t); g.gain.exponentialRampToValueAtTime(.001, audio.currentTime + t + .16);
      o.connect(g).connect(audio.destination); o.start(audio.currentTime + t); o.stop(audio.currentTime + t + .17);
    }
  } catch { /* audio no disponible */ }
}
function announce(rows) {
  const now = new Set(rows.filter(x => x.status === CONFIRMED).map(x => `${x.symbol}|${x.candle}`));
  if (known !== null) {
    const fresh = rows.filter(x => x.status === CONFIRMED && !known.has(`${x.symbol}|${x.candle}`) && !settings.muted.includes(x.symbol));
    if (fresh.length) {
      if (settings.sound) beep();
      if (settings.notify && 'Notification' in window && Notification.permission === 'granted') {
        for (const x of fresh.slice(0, 3)) new Notification(`${x.symbol}: confirmación técnica`, { body: `Score ${x.score}/100 · stop ${fmt(x.stop)} (${pct(x.riskpct)}). Experimental.`, tag: x.symbol });
      }
    }
    for (const k of known) now.add(k);
  }
  known = now;
}

// --- red ---------------------------------------------------------------------
async function getJSON(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw Error(String(r.status));
  return r.json();
}
async function poll() {
  clearTimeout(timer);
  if (document.hidden) return; // se reanuda en visibilitychange
  if (!inFlight) {
    inFlight = true;
    try {
      const r = await fetch('/api/state', { headers: etag ? { 'If-None-Match': etag } : {}, cache: 'no-store' });
      const responseClock = r.headers.get('X-Radar-Market-Time-Ms');
      if (r.status !== 304) {
        if (!r.ok) throw Error(String(r.status));
        state = await r.json();
        syncMarketClock(responseClock || state.server_now_ms);
        etag = r.headers.get('ETag');
        online = true;
        announce((state.rows || []).filter(usable));
        if (settings.view === 'radar') render();
      } else syncMarketClock(responseClock);
      online = true; failures = 0;
    } catch {
      if (online || failures === 0) { online = false; state = Object.assign({}, state, { rows: [] }); etag = null; if (settings.view === 'radar') render(); }
      failures++;
    } finally { inFlight = false; }
    renderHealth();
  }
  timer = setTimeout(poll, Math.min(30000, 5000 * 2 ** Math.min(failures, 3))); // reintento con espera creciente
}
async function loadHistory(reset) {
  if (reset) { historyRows = []; historyDone = false; }
  try {
    const page = await getJSON(`/api/history?limit=100&offset=${historyRows.length}`);
    historyRows = historyRows.concat(page);
    historyDone = page.length < 100;
  } catch { historyDone = true; $('banner').hidden = false; $('banner').textContent = 'Error consultando el historial.'; }
  render();
}
async function loadTracking() {
  try { [stats, outcomes] = await Promise.all([getJSON('/api/stats'), getJSON('/api/outcomes?limit=200')]); }
  catch { stats = null; outcomes = []; }
  render();
}
function setView(view) {
  settings.view = view; persist(); render(); renderHealth();
  if (view === 'history') loadHistory(true);
  if (view === 'tracking') loadTracking();
}

// --- controles ---------------------------------------------------------------
function applyTheme() {
  const theme = settings.theme || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  document.documentElement.dataset.theme = theme;
  $('theme').textContent = theme === 'dark' ? 'Tema claro' : 'Tema oscuro';
}
function syncControls() {
  $('q').value = settings.q; $('mode').value = settings.mode; $('sort').value = settings.sort;
  $('minScore').value = settings.minScore; $('minScoreOut').textContent = settings.minScore;
  $('favOnly').checked = settings.favOnly; $('risk').value = settings.risk; $('lev').value = settings.lev;
  $('dir').textContent = settings.desc ? '↓ Desc' : '↑ Asc';
  $('sound').textContent = 'Sonido: ' + (settings.sound ? 'sí' : 'no'); $('sound').setAttribute('aria-pressed', String(settings.sound));
  $('notify').textContent = 'Avisos: ' + (settings.notify ? 'sí' : 'no'); $('notify').setAttribute('aria-pressed', String(settings.notify));
}
let debounce = null;
function onFilter() {
  settings.q = $('q').value; settings.mode = $('mode').value; settings.sort = $('sort').value;
  settings.minScore = Number($('minScore').value) || 0; settings.favOnly = $('favOnly').checked;
  settings.risk = $('risk').value; settings.lev = $('lev').value;
  $('minScoreOut').textContent = settings.minScore;
  persist(); clearTimeout(debounce); debounce = setTimeout(render, 120);
}
for (const id of ['q', 'mode', 'sort', 'minScore', 'favOnly', 'risk', 'lev']) $(id).addEventListener('input', onFilter);
$('dir').addEventListener('click', () => { settings.desc = !settings.desc; persist(); syncControls(); render(); });
$('theme').addEventListener('click', () => { settings.theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'; persist(); applyTheme(); });
$('sound').addEventListener('click', () => {
  settings.sound = !settings.sound;
  if (settings.sound) { try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); audio.resume(); beep(); } catch { settings.sound = false; } }
  persist(); syncControls();
});
$('notify').addEventListener('click', async () => {
  if (!settings.notify) {
    if (!('Notification' in window)) return;
    settings.notify = (await Notification.requestPermission()) === 'granted';
  } else settings.notify = false;
  persist(); syncControls();
});
for (const b of document.querySelectorAll('.tabs button')) b.addEventListener('click', () => setView(b.dataset.view));
$('more').addEventListener('click', () => loadHistory(false));
$('reload').addEventListener('click', () => settings.view === 'history' ? loadHistory(true) : loadTracking());
$('helpBtn').addEventListener('click', () => $('help').showModal());
$('helpClose').addEventListener('click', () => $('help').close());
document.addEventListener('keydown', e => {
  if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName) || $('help').open) return;
  if (e.key === '/') { e.preventDefault(); $('q').focus(); }
  else if (e.key === 'r') setView('radar');
  else if (e.key === 'h') setView('history');
  else if (e.key === 't') setView('tracking');
  else if (e.key === '?') $('help').showModal();
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
// El sonido necesita un gesto del usuario tras recargar: se reactiva con el primer clic.
document.addEventListener('pointerdown', () => { if (settings.sound && !audio) { try { audio = new (window.AudioContext || window.webkitAudioContext)(); } catch { /* sin audio */ } } }, { once: true });

if (settings.notify && !('Notification' in window && Notification.permission === 'granted')) settings.notify = false;
applyTheme(); syncControls(); render(); renderHealth();
if (settings.view === 'history') loadHistory(true);
if (settings.view === 'tracking') loadTracking();
poll();
setInterval(renderHealth, 1000); // cuenta atrás y antigüedad sin pedir datos de nuevo
