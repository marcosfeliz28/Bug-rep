'use strict';
// Pruebas de comportamiento JS, sin motor de renderizado. No sustituyen Chromium.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8');
const context = vm.createContext({
  localStorage: { getItem() { return null; }, setItem() {} },
  performance: { now: () => monotonic },
  document: { hidden: false },
  window: {},
  setTimeout: () => 0, clearTimeout() {},
  Intl, Date, Number, Set, WeakMap,
});
let monotonic = 100;
vm.runInContext(source.slice(0, source.indexOf('// --- controles')), context);
const run = code => vm.runInContext(code, context);
const market = 1800000000000;
run(`state = {rows: [], status: 'Conectado', interval: 60, clock_offset_ms: 15000}; online = true;
     syncMarketClock(${market});`);
assert.equal(run('marketNow()'), market);
assert.equal(run('backendNow()'), market - 15000);
assert.equal(run(`usable({observed:${market - 1000}, data_complete:true, actionable:true})`), true);
// Una referencia del servidor sirve aunque el reloj del navegador difiera horas.
run('state.clock_offset_ms = -7200000;');
assert.equal(run(`usable({observed:${market - 1000}, data_complete:true, actionable:true})`), true);
monotonic += 190000;
assert.equal(run(`usable({observed:${market}, data_complete:true, actionable:true})`), false);
run(`syncMarketClock(${market}); state.status='Parcial'; state.partial=true;`);
assert.equal(run(`usable({observed:${market}, data_complete:true, actionable:true})`), true);
assert.equal(run(`usable({observed:${market}, data_complete:false, actionable:true})`), false);
assert.equal(run(`usable({observed:${market}, data_complete:true, actionable:false})`), false);
run('state.api_paused=true;');
assert.equal(run(`usable({observed:${market}, data_complete:true, actionable:true})`), false);
run('state.api_paused=false; online=false;');
assert.equal(run(`usable({observed:${market}, data_complete:true, actionable:true})`), false);
assert.equal(run("excursion({metric_valid:false,mfe_r:0},'mfe_r')"), 'N/D');
assert.equal(run("excursion({metric_valid:true,coverage_pending:true,mfe_r:0},'mfe_r')"), 'N/D');
assert.equal(run("excursion({metric_valid:true,opened:10,coverage_through_ms:9,mfe_r:0},'mfe_r')"), 'N/D');
assert.equal(run("excursion({metric_valid:true,opened:10,coverage_through_ms:20,mfe_r:1.234},'mfe_r')"), '1.23R');
assert.equal(run('ratio(1.23456789)'), '1.23');
// Se ejecuta poll real con respuesta 304: renueva el reloj sin rehacer las filas.
run('renderHealth = () => {}; online=true;');
context.fetch = async () => ({status:304, headers:{get:name => name === 'X-Radar-Market-Time-Ms' ? String(market + 200000) : null}});
(async () => {
  await run('poll()');
  assert.equal(run('marketNow()'), market + 200000);
  assert.equal(run('online'), true);
  console.log('OK: reloj de servidor/304, caducidad, filas parciales, pausa, N/D y ratios. Sin verificación visual.');
})().catch(error => { console.error(error); process.exitCode = 1; });
