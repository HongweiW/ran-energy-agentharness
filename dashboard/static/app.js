// RAN energy harness dashboard. One cursor (the current 15-min step) drives every view:
//   #/main  overview: day clock, network map, closed loop, KPI and power over the day
//   #/kpi   KPIs & power in detail, cell x time heatmap, step table
//   #/traffic  where the users are and how they move between places, layers and cells (traffic.js)
//   #/cell/<key>  one sector's N1 / N12 cells
//   #/flow  the messages between the agents in the current step
//   #/runs  run list and launcher
//   #/data  how the data is made: the simulation explained (datamodel.js)
import { h, svg, css, hhmm, dayChart, stepBars, heatmap, ramp, showTip, hideTip } from './charts.js';
import { renderTraffic } from './traffic.js';
import { renderDataModel } from './datamodel.js';

const S = { meta: null, runs: [], runId: null, run: null, cur: 0, playing: false, timer: null,
  view: 'main', param: null, flowMsg: 0, lastRenderKey: '', error: '', who: null, signedOut: false, gov: null };
const $ = id => document.getElementById(id);

const BACKEND = { mock: 'VIAVI mock', viavi: 'VIAVI AI RSG', ocudu: 'oCUDU live', unknown: 'backend not recorded' };
const RADIO_MODEL = { geo: 'geo twin', analytic: 'analytic', calibrated: 'calibrated' };
const KIND = { rules: 'Baseline A · rules', openloop: 'Baseline B · open-loop LLM', twin: 'Baseline C · twin + validator', full: 'Full harness' };
const TIER_FILL = { off_peak: '--tier-off', shoulder: '--tier-sh', peak: '--tier-pk' };

async function api(path, opts = {}) {
  const tok = localStorage.getItem('token');
  const r = await fetch(path, { ...opts, headers: { ...(opts.headers || {}), ...(tok ? { Authorization: `Bearer ${tok}` } : {}) } });
  const j = await r.json();
  if (r.status === 401) { S.who = null; S.signedOut = true; renderSign(); }
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const post = (path, body) => api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
const steps = () => (S.run ? S.run.steps : []);
const cur = () => steps()[S.cur];
const fmt1 = v => (v === null || v === undefined ? '–' : (+v).toFixed(1));
const fmt2 = v => (v === null || v === undefined ? '–' : (+v).toFixed(2));
const backendLabel = m => (m.backend === 'ocudu' && m.fake ? 'oCUDU offline fake'
  : m.backend === 'mock' && (m.config || {}).radio_model ? `VIAVI mock · ${RADIO_MODEL[m.config.radio_model] || m.config.radio_model}`
  : BACKEND[m.backend] || m.backend);

// ── data loading ────────────────────────────────────────────────────────────
async function loadRuns(selectId) {
  S.runs = await api('/api/runs');
  const sel = $('runSel');
  sel.replaceChildren(...S.runs.filter(r => !r.error).map(r => h('option', { value: r.id },
    `${r.running ? '● ' : ''}${r.id.replace(/^run_/, '')}  ·  ${r.steps}/${r.planned}`)));
  const want = selectId || S.runId || localStorage.getItem('runId') || (S.runs.find(r => r.steps > 0) || {}).id;
  if (want && S.runs.some(r => r.id === want)) { sel.value = want; if (want !== S.runId) await openRun(want); }
}

// replay: start the day at 00:00 and play it (a user picking a run wants to watch it);
// otherwise (page load) show the whole day, with the state chip saying how to replay.
async function openRun(id, { replay = false } = {}) {
  stop();
  S.runId = id; localStorage.setItem('runId', id);
  S.run = await api(`/api/run?id=${encodeURIComponent(id)}`);
  const last = Math.max(0, steps().length - 1);
  S.cur = S.run.meta.running ? last : (replay ? 0 : last);
  S.lastRenderKey = '';
  render(true);
  if (replay && !S.run.meta.running && steps().length > 1) play();
}

async function poll() {
  if (!S.run || !S.runId) return;
  const running = S.run.meta.running;
  if (!running) return;
  try {
    const d = await api(`/api/run?id=${encodeURIComponent(S.runId)}&since=${steps().length}`);
    const atEnd = S.cur >= steps().length - 1;
    S.run.meta = d.meta;
    if (d.steps.length) {
      S.run.steps.push(...d.steps);
      if ($('pFollow').checked && atEnd) S.cur = steps().length - 1;
    }
    if (!d.meta.running) loadRuns();
    render(d.steps.length > 0);
  } catch (e) { /* keep the last frame */ }
}

// ── playback ────────────────────────────────────────────────────────────────
function stop() { const was = S.playing; S.playing = false; clearInterval(S.timer); S.timer = null; $('pPlay').textContent = '▶'; if (was) renderState(); }
function play() {
  if (!steps().length) return;
  if (S.cur >= steps().length - 1 && !S.run.meta.running) S.cur = 0;
  S.playing = true; $('pPlay').textContent = '⏸';
  renderState();
  clearInterval(S.timer);
  S.timer = setInterval(() => {
    if (S.cur < steps().length - 1) { S.cur++; render(); }
    else if (!S.run.meta.running) stop();
  }, 1000 / +$('pSpeed').value);
}
function go(i) { S.cur = Math.max(0, Math.min(steps().length - 1, i)); render(); }

// ── frame ───────────────────────────────────────────────────────────────────
function render(force = false) {
  // the explainer does not follow the playback bar: redrawing it every step would reset its scroll
  const key = S.view === 'data' ? 'data' : `${S.view}|${S.param}|${S.cur}|${steps().length}|${S.flowMsg}`;
  if (!force && key === S.lastRenderKey) return;
  S.lastRenderKey = key;
  hideTip();
  for (const a of $('tabs').querySelectorAll('a')) a.classList.toggle('on', a.dataset.v === S.view);
  const m = S.run && S.run.meta;
  if (m) {
    $('bBackend').replaceChildren('Backend ', h('b', { text: backendLabel(m) }));
    $('bCond').replaceChildren('Condition ', h('b', { text: KIND[m.kind] || m.condition }));
    $('bModel').replaceChildren('LLM ', h('b', { text: m.kind === 'rules' ? 'none' : (m.model || 'from .env') }));
    $('bProfile').replaceChildren('Profile ', h('b', { text: m.profile_name }));
    $('bIntent').replaceChildren('Intent ', h('b', { text: `≥ ${m.intent_mbps} Mbit/s per user` }));
    $('bLive').classList.toggle('hidden', !m.running);
  }
  renderState();
  const s = cur();
  $('pSlider').max = Math.max(0, steps().length - 1);
  $('pSlider').value = S.cur;
  $('pClock').textContent = s ? hhmm(s.minute) : '--:--';
  $('pPhase').textContent = s ? `step ${s.i}/${m.planned} · ${s.phase} · ${s.ue_ratio}× load` : '';

  const v = $('view');
  try {
    if (S.signedOut) {                // the server wants a token (--auth) and none, or a wrong one, is held
      v.replaceChildren(h('div', { class: 'card howto' }, h('h2', { text: 'Sign in to see the runs' }),
        h('p', { text: 'This dashboard needs a token. Press Sign in (top right) and paste yours.' }),
        h('p', { class: 'muted', text: 'An administrator makes one with: python -m dashboard.auth add NAME viewer|operator --file FILE' })));
      return;
    }
    if (S.view === 'runs') return renderRuns(v);
    if (S.view === 'gov') return renderGov(v);
    if (S.view === 'data') return renderDataModel(v, api);
    if (!S.run || !steps().length) {
      v.replaceChildren(h('div', { class: 'card howto' }, h('h2', { text: S.run && S.run.meta.running ? 'Run starting…' : 'Nothing to show yet' }),
        S.run && S.run.meta.running ? h('p', { class: 'muted', text: 'The run has started; the first 15-minute step appears here as soon as it is logged.' })
          : h('ol', {}, h('li', {}, 'Press ', h('a', { href: '#/runs', text: '＋ New demo run' }), ' and pick a one-click demo.'),
              h('li', { text: 'The day then plays here live: the clock, network map and charts move every step.' }),
              h('li', { text: 'Or pick an earlier run from the Run list above and press ▶ to replay it.' })),
        S.run && S.run.meta.console_tail ? h('pre', { class: 'payload console', text: S.run.meta.console_tail }) : null));
      return;
    }
    ({ main: renderMain, kpi: renderKpi, cell: renderCell, flow: renderFlow,
       traffic: x => renderTraffic(x, { run: S.run, cur: S.cur, go }) }[S.view] || renderMain)(v);
  } catch (e) {
    console.error(e);
    v.replaceChildren(h('div', { class: 'card err', text: `Render error: ${e.message}` }));
  }
}

// The chip says in words what the screen is showing: a run being computed now,
// a replay of a finished run, or a paused frame, and what to press next.
function renderState() {
  const el = $('pState'), m = S.run && S.run.meta, n = steps().length;
  const set = (cls, ...kids) => { el.className = `state ${cls}`; el.replaceChildren(h('span', { class: 'dot' }), ...kids); };
  if (!m) return set('', 'No run open — press ＋ New demo run');
  const P = m.planned || n;
  if (m.running) {
    if (!n) return set('live', 'LIVE · starting the run…');
    if (S.cur >= n - 1) return set('live', `LIVE · computing step ${n + 1} of ${P}`);
    return set('live', `LIVE · run at step ${n}/${P}, you are viewing ${S.cur + 1}`,
      h('button', { class: 'btn', text: 'Jump to live', onclick: () => { stop(); $('pFollow').checked = true; go(n - 1); } }));
  }
  if (!n) return set('', 'Run has no steps');
  if (S.playing) return set('replay', `REPLAY · step ${S.cur + 1} of ${n} (finished run)`);
  if (S.cur >= n - 1) return set('done', `FINISHED · ${n}/${P} steps — press ▶ to replay the day`);
  return set('', `PAUSED · step ${S.cur + 1} of ${n} — press ▶ to continue`);
}

// ── overview ────────────────────────────────────────────────────────────────
function tile(lbl, val, unit, sub, extra) {
  return h('div', { class: 'tile' }, h('div', { class: 'lbl', text: lbl }),
    h('div', { class: 'val' }, val, unit ? h('small', { text: unit }) : null), sub ? h('div', { class: 'sub' }, sub) : null, extra || null);
}
function qosStatus(s, intent) {
  return s.qos_ok ? h('span', { class: 'status ok' }, '✓ meets intent')
    : h('span', { class: 'status bad' }, `✕ below ${intent} Mbit/s`);
}
function soFar() { return steps().slice(0, S.cur + 1); }

function renderMain(v) {
  const m = S.run.meta, s = cur(), done = soFar();
  const savedWh = done.reduce((a, x) => a + (x.ran_allon_w - x.ran_w) * 0.25, 0);
  const allWh = done.reduce((a, x) => a + x.ran_allon_w * 0.25, 0);
  const viol = done.filter(x => !x.qos_ok).length;
  const tiles = h('div', { class: 'tiles' },
    tile('Time of day', hhmm(s.minute), '', `${s.phase} · ${s.ue_ratio}× traffic`),
    tile('Throughput per user', fmt2(s.tp), 'Mbit/s', qosStatus(s, m.intent_mbps)),
    tile('Capacity cells asleep', `${s.asleep}`, `/ ${s.sleepable}`, `${Math.round(100 * s.asleep / s.sleepable)} % of N1 layer`),
    tile('RAN power (modelled)', fmt2(s.ran_w / 1000), 'kW', `−${fmt1(100 * (1 - s.ran_w / s.ran_allon_w))} % vs all awake`),
    tile('Energy saved so far', fmt1(savedWh / 1000), 'kWh', `${fmt1(allWh ? 100 * savedWh / allWh : 0)} % of the all-awake RAN · modelled`),
    s.cpu_w !== null && s.cpu_w !== undefined
      ? tile('DU server CPU (measured)', fmt1(s.cpu_w), 'W', 'Grace CPU meter, oCUDU DU')
      : tile('QoS misses so far', `${viol}`, `/ ${done.length} steps`, `${done.reduce((a, x) => a + x.approved.length, 0)} cell switches`));

  // geo twin runs: the schematic map by default (the cells' load at a glance); the map with every user's dot
  // is one click away, and the Traffic tab explains where users are and how they move
  const geoView = m.geo && localStorage.getItem('mapMode') === 'geo';
  const mapToggle = m.geo ? h('span', { class: 'seg right' },
    ...[['schematic', 'Cells'], ['geo', 'Users on the map']].map(([k, t]) => h('button', { class: `btn small${(k === 'geo') === geoView ? ' on' : ''}`, text: t,
      onclick: e => { e.stopPropagation(); localStorage.setItem('mapMode', k); render(true); } })),
    h('a', { class: 'btn small', href: '#/traffic', text: 'Traffic →', onclick: e => e.stopPropagation() })) : null;
  const map = h('div', { class: 'card click netmap', onclick: e => { if (e.target === e.currentTarget) location.hash = '#/cell'; } },
    h('h2', {}, 'Network', h('span', { class: 'muted', text: `${s.cells ? Object.keys(s.cells).length * 2 : 0} cells · click a cell for its KPIs` }), mapToggle));
  if (geoView) {
    map.appendChild(geoMap(s));
    geoLegend(s).forEach(x => map.appendChild(x));
  } else {
    map.appendChild(networkMap(s));
    map.appendChild(h('div', { class: 'legend' },
      h('span', {}, 'PRB load %', ...BINS.map(([lo, hi], k) => h('span', { class: 'bin' }, h('i', { class: `sw b${k}` }), hi > 100 ? `${lo}+` : `${lo}–${hi}`))),
      h('span', {}, h('i', { class: 'sw asleep' }), 'N1 asleep (zz)'),
      h('span', {}, h('i', { class: 'sw acted' }), 'switched this step')));
    map.appendChild(h('div', { class: 'legend', text: 'Inner wedge: N1 capacity cell (can sleep) · outer ring: N12 coverage cell (always on) · numbers: PRB load %' }));
    if (m.geo && s.geo) map.appendChild(h('div', { class: 'legend', text: `${s.geo.data_users ?? '–'} data users · ${s.geo.handovers ?? 0} handovers this step `
      + `(${s.geo.forced_handovers ?? 0} forced by a sleep) · ${s.geo.stranded ?? 0} without service · where they are and how they move: Traffic tab` }));
  }

  const loop = h('div', { class: 'card click', onclick: () => { location.hash = '#/flow'; } },
    h('h2', {}, 'Closed loop this step', h('span', { class: 'muted', text: KIND[m.kind] }), h('span', { class: 'go', text: 'agent messages →' })),
    loopNodes(s, m));
  const ev = h('div', { class: 'card' }, h('h2', {}, 'Decisions', h('span', { class: 'muted', text: 'newest first · click for the agent messages' })), eventList());

  const right = h('div', { class: 'stack' }, loop, ev);
  const charts = h('div', { class: 'charts' });
  v.replaceChildren(tiles, h('div', { class: 'row2' }, map, right), charts);
  dayCharts(charts, { height: 150, click: true });
}

// Load bins for the map: five steps of one blue, each a legend swatch, so a cell's
// load can be read off without judging a continuous shade.
const BINS = [[0, 20], [20, 40], [40, 60], [60, 80], [80, 101]];
const binOf = prb => Math.max(0, BINS.findIndex(([a, b]) => prb >= a && prb < b));

// Sites on a hex layout; per sector an inner wedge (N1 capacity cell, the one that
// can sleep) and an outer wedge (N12 coverage cell, always on). Drawn in pixel units
// (U px per site radius) so the stylesheet's px strokes and fonts keep their size.
function networkMap(s) {
  const U = 100;
  const keys = S.run.meta.cell_keys;
  const sites = [...new Set(keys.map(k => k.split('/')[0]))];
  const n = sites.length;
  let pos;
  if (n === 1) pos = [[0, 0]];
  else if (n === 2) pos = [[-1.25, 0], [1.25, 0]];
  else if (n <= 7) pos = [[0, 0], ...Array.from({ length: n - 1 }, (_, i) => {
    const a = (Math.PI / 3) * i - Math.PI / 2; return [2.3 * Math.cos(a), 2.3 * Math.sin(a)]; })];
  else { const c = Math.ceil(Math.sqrt(n)); pos = sites.map((_, i) => [(i % c) * 2.4, Math.floor(i / c) * 2.4]); }
  pos = pos.map(([x, y]) => [x * U, y * U]);
  const xs = pos.map(p => p[0]), ys = pos.map(p => p[1]);
  const pad = 1.1 * U, minX = Math.min(...xs) - pad, minY = Math.min(...ys) - pad;
  const w = Math.max(...xs) - minX + pad, hgt = Math.max(...ys) - minY + pad + 0.25 * U;
  const root = svg('svg', { viewBox: `${minX} ${minY} ${w} ${hgt}`, style: `max-height:${n <= 2 ? 260 : 420}px` });
  const acted = new Set(s.approved.map(a => a.cell));
  const arc = (cx, cy, r0, r1, a0, a1) => {
    const p = (r, a) => `${(cx + r * U * Math.cos(a)).toFixed(1)},${(cy + r * U * Math.sin(a)).toFixed(1)}`;
    return `M${p(r0, a0)}L${p(r1, a0)}A${r1 * U},${r1 * U} 0 0 1 ${p(r1, a1)}L${p(r0, a1)}A${r0 * U},${r0 * U} 0 0 0 ${p(r0, a0)}Z`;
  };
  const label = (x, y, txt, cls) => { const t = svg('text', { x, y, class: cls }, root); t.textContent = txt; return t; };
  sites.forEach((site, si) => {
    const [cx, cy] = pos[si];
    const secs = keys.filter(k => k.startsWith(site + '/'));
    const ns = Math.max(3, secs.length);
    secs.forEach((key, j) => {
      const c = s.cells[key]; if (!c) return;
      const mid = -Math.PI / 2 + j * (2 * Math.PI / ns), half = Math.PI / ns - 0.05;
      const a0 = mid - half, a1 = mid + half;
      const at = r => [cx + r * U * Math.cos(mid), cy + r * U * Math.sin(mid)];
      const b12 = binOf(c.n12_prb);
      const outer = svg('path', { class: `wedge b${b12}`, d: arc(cx, cy, 0.68, 1.0, a0, a1) }, root);
      const inner = svg('path', { class: c.asleep ? 'wedge asleep' : `wedge b${binOf(c.n1_prb)}`, d: arc(cx, cy, 0.14, 0.64, a0, a1) }, root);
      if (acted.has(key)) svg('path', { class: 'acted', d: arc(cx, cy, 0.14, 0.64, a0, a1) }, root);
      const [ix, iy] = at(0.41), [ox, oy] = at(0.84);
      if (c.asleep) label(ix, iy + 5, 'zz', 'wl asleep');
      else label(ix, iy + 5, `${Math.round(c.n1_prb)}`, `wl on-b${binOf(c.n1_prb)}`);
      label(ox, oy + 4, `${Math.round(c.n12_prb)}`, `wl sm on-b${b12}`);
      const tip = (layer) => e => showTip(e, `${key} · ${layer}`, layer === 'N1 capacity'
        ? [{ value: c.asleep ? 'asleep' : 'awake', label: 'state' }, { value: c.asleep ? '–' : `${fmt1(c.n1_prb)} %`, label: 'PRB load' },
           { value: `${fmt2(c.qos)} Mbit/s`, label: 'mean user throughput' }]
        : [{ value: `${fmt1(c.n12_prb)} %`, label: 'PRB load' }, { value: 'always on', label: 'coverage layer' }]);
      for (const [el, layer] of [[inner, 'N1 capacity'], [outer, 'N12 coverage']]) {
        el.addEventListener('pointermove', tip(layer));
        el.addEventListener('pointerleave', hideTip);
        el.addEventListener('click', e => { e.stopPropagation(); location.hash = `#/cell/${encodeURIComponent(key)}`; });
      }
    });
    label(cx, cy + 1.2 * U - 4, site, 'site-lbl');
  });
  return root;
}

// The geo twin's map (docs/DATA_LAYER_PLAN.md step 3): sites, sectors, zones and roads where they are, in
// metres (north up), and the step's data users as dots coloured by CQI. The sector wedges keep the PRB load
// bins of the schematic map, lighter so the users show.
const CQI_BINS = [{ lo: 0, hi: 6, cls: 'q0', label: 'CQI 0–6 · QPSK' }, { lo: 7, hi: 9, cls: 'q1', label: '7–9 · 16QAM' },
                  { lo: 10, hi: 15, cls: 'q2', label: '10–15 · 64QAM' }];
const cqiBin = q => CQI_BINS.find(b => q <= b.hi) || CQI_BINS[2];

function geoMap(s) {
  const g = S.run.meta.geo, keys = S.run.meta.cell_keys;
  const K = 1 / 3;                                   // px per metre
  const sx = x => x * K, sy = y => -y * K;
  const isd = Math.min(...g.sites.flatMap((a, i) => g.sites.slice(i + 1).map(b => Math.hypot(a.x - b.x, a.y - b.y))));
  const R = (isFinite(isd) ? isd : 500) * 0.36;      // drawn sector radius, m
  const xs = [...g.sites.map(a => [a.x - R - 120, a.x + R + 120]), ...g.zones.map(z => [z.x - z.r, z.x + z.r])].flat();
  const ys = [...g.sites.map(a => [a.y - R - 120, a.y + R + 120]), ...g.zones.map(z => [z.y - z.r, z.y + z.r])].flat();
  const x0 = sx(Math.min(...xs)), x1 = sx(Math.max(...xs)), y0 = sy(Math.max(...ys)), y1 = sy(Math.min(...ys));
  const root = svg('svg', { viewBox: `${x0} ${y0} ${x1 - x0} ${y1 - y0}`, style: 'max-height:520px' });
  for (const z of g.zones) {
    svg('circle', { class: 'zone', cx: sx(z.x), cy: sy(z.y), r: z.r * K }, root);
    const t = svg('text', { class: 'zone-lbl', x: sx(z.x), y: sy(z.y + z.r) + 13 }, root); t.textContent = z.name.replace('_', ' ');
  }
  for (const r of g.roads) svg('polyline', { class: 'road', points: r.points.map(([x, y]) => `${sx(x)},${sy(y)}`).join(' ') }, root);
  const acted = new Set(s.approved.map(a => a.cell));
  const arc = (cx, cy, r0, r1, a0, a1) => {      // bearings in degrees clockwise from north
    const p = (r, a) => { const t = a * Math.PI / 180; return `${(sx(cx + r * Math.sin(t))).toFixed(1)},${(sy(cy + r * Math.cos(t))).toFixed(1)}`; };
    return `M${p(r0, a0)}L${p(r1, a0)}A${r1 * K},${r1 * K} 0 0 1 ${p(r1, a1)}L${p(r0, a1)}A${r0 * K},${r0 * K} 0 0 0 ${p(r0, a0)}Z`;
  };
  for (const site of g.sites) {
    const secs = Object.entries(site.sectors);
    const half = 180 / Math.max(3, secs.length) - 4;
    for (const [sector, az] of secs) {
      const key = `${site.name}/${sector}`, c = s.cells[key]; if (!c) continue;
      const outer = svg('path', { class: `wedge geo b${binOf(c.n12_prb)}`, d: arc(site.x, site.y, 0.66 * R, 0.9 * R, az - half, az + half) }, root);
      const inner = svg('path', { class: c.asleep ? 'wedge geo asleep' : `wedge geo b${binOf(c.n1_prb)}`, d: arc(site.x, site.y, 0.1 * R, 0.6 * R, az - half, az + half) }, root);
      if (acted.has(key)) svg('path', { class: 'acted', d: arc(site.x, site.y, 0.1 * R, 0.6 * R, az - half, az + half) }, root);
      const tip = layer => e => showTip(e, `${key} · ${layer}`, layer === 'N1 capacity'
        ? [{ value: c.asleep ? 'asleep' : `${fmt1(c.n1_prb)} %`, label: 'PRB load' }, { value: fmt1(c.n1_active_ues), label: 'active users' },
           { value: c.n1_cqi === undefined ? '–' : fmt1(c.n1_cqi), label: 'mean CQI' }, { value: `${fmt2(c.qos)} Mbit/s`, label: 'mean user throughput' },
           { value: `${c.n1_ho_out ?? 0} out · ${c.n1_ho_in ?? 0} in`, label: 'handovers' }, { value: `${c.n1_rlf ?? 0}`, label: 'link failures' }]
        : [{ value: `${fmt1(c.n12_prb)} %`, label: 'PRB load' }, { value: fmt1(c.n12_active_ues), label: 'active users' },
           { value: c.n12_cqi === undefined ? '–' : fmt1(c.n12_cqi), label: 'mean CQI' },
           { value: `${c.n12_ho_out ?? 0} out · ${c.n12_ho_in ?? 0} in`, label: 'handovers' }]);
      for (const [el, layer] of [[inner, 'N1 capacity'], [outer, 'N12 coverage']]) {
        el.addEventListener('pointermove', tip(layer));
        el.addEventListener('pointerleave', hideTip);
        el.addEventListener('click', e => { e.stopPropagation(); location.hash = `#/cell/${encodeURIComponent(key)}`; });
      }
    }
    svg('circle', { class: 'site', cx: sx(site.x), cy: sy(site.y), r: 3.5 }, root);
    const t = svg('text', { class: 'site-lbl geo', x: sx(site.x), y: sy(site.y - 0.9 * R) + 14 }, root); t.textContent = site.name;
  }
  const bx = x0 + 14, by = y1 - 14;                   // a 500 m scale bar, bottom left
  svg('path', { class: 'scale', d: `M${bx},${by - 5}V${by}H${bx + 500 * K}V${by - 5}` }, root);
  const sl = svg('text', { class: 'zone-lbl', x: bx + 250 * K, y: by - 6 }, root); sl.textContent = '500 m';
  const u = (s.geo || {}).ues;
  if (u) {
    const dots = svg('g', { class: 'ues' }, root);
    u.x.forEach((x, i) => {
      const off = !u.served[i];
      const d = svg('circle', { class: off ? 'ue off' : `ue ${cqiBin(u.cqi[i]).cls}`, cx: sx(x).toFixed(1), cy: sy(u.y[i]).toFixed(1), r: off ? 3.2 : 2.6 }, dots);
      d.addEventListener('pointermove', e => showTip(e, off ? 'user without service' : `user · CQI ${u.cqi[i]}`, [
        { value: `${fmt1(u.tp[i])} Mbit/s`, label: 'throughput' }, { value: u.indoor[i] ? 'indoor' : 'outdoor', label: 'where' }]));
      d.addEventListener('pointerleave', hideTip);
    });
  }
  return root;
}

function geoLegend(s) {
  const geo = s.geo || {};
  return [
    h('div', { class: 'legend' },
      h('span', {}, 'Users by CQI', ...CQI_BINS.map(b => h('span', { class: 'bin' }, h('i', { class: `dot ${b.cls}` }), b.label)),
        h('span', { class: 'bin' }, h('i', { class: 'dot off' }), 'no service')),
      h('span', {}, 'PRB load %', ...BINS.map(([lo, hi], k) => h('span', { class: 'bin' }, h('i', { class: `sw b${k}` }), hi > 100 ? `${lo}+` : `${lo}–${hi}`))),
      h('span', {}, h('i', { class: 'sw asleep' }), 'N1 asleep'), h('span', {}, h('i', { class: 'sw acted' }), 'switched this step')),
    h('div', { class: 'legend', text: `${geo.data_users ?? '–'} data users of ${geo.connected ?? '–'} connected · mean CQI ${fmt1(geo.cqi_mean)} · `
      + `${geo.handovers ?? 0} handovers (${geo.forced_handovers ?? 0} forced by a sleep, ${geo.ho_failures ?? 0} failed) · ${geo.rlf ?? 0} link failures · `
      + `${geo.stranded ?? 0} users stranded · inner wedge N1, outer N12, pointing where the sector points; grey: zones and roads` })];
}

// A Validator veto: rejected_by names it (logs from 2026-12-11 on); older logs are told apart by the reason
const isVeto = r => r.rejected_by ? r.rejected_by === 'gr.validator_veto' : !/^(guidance|certified) rule/.test(r.reason || '');
function ruleRejected(s) { return s.rejected.filter(r => !isVeto(r)); }
function llmRejected(s) { return s.rejected.filter(isVeto); }
// The rule ids of an action ([cs.awake, cs.prb_gate]) or of its rejection ([gr.only_candidates])
const ruleTag = a => a.rejected_by ? ` [${a.rejected_by}]` : (a.rule_ids && a.rule_ids.length ? ` [${a.rule_ids.join(', ')}]` : '');
const countBy = (list, a) => list.filter(x => x.action === a).length;

function loopNodes(s, m) {
  const k = m.kind;
  const tb = s.tool_blocks || {};
  const node = (nm, ct, ds, on = true) => h('div', { class: `node${on ? '' : ' off'}` },
    h('div', { class: 'nm', text: nm }), h('div', { class: 'ct', text: on ? ct : '–' }), h('div', { class: 'ds', text: on ? ds : 'not in this condition' }));
  const arrow = () => h('div', { class: 'arrow', text: '→' });
  const nodes = [node('Observe', fmt2(s.tp_pre), 'Mbit/s from RAN')];
  if (k === 'rules') {
    nodes.push(node('Rule engine', s.proposed.length, 'PRB thresholds'));
  } else {
    nodes.push(node('Tools', s.tools_used.length, k === 'full'
      ? `${(tb.sleep_candidates || []).length} candidates${tb.surge_imminent ? ' · surge!' : ''}` : '', k === 'full'));
    nodes.push(node('Planner LLM', s.proposed.length, `proposed${s.t_planner ? ` · ${fmt1(s.t_planner)} s` : ''}`));
    nodes.push(node('Guardrails', ruleRejected(s).length, 'blocked by rules', k === 'full'));
    nodes.push(node('Sim 1 twin', s.proposed.length ? 'test' : '–', 'what-if, no change', k !== 'openloop'));
    nodes.push(node('Validator LLM', llmRejected(s).length, `vetoed${s.t_validator ? ` · ${fmt1(s.t_validator)} s` : ''}`, k !== 'openloop'));
  }
  nodes.push(node('Apply', s.approved.length, `${countBy(s.approved, 'sleep')} sleep · ${countBy(s.approved, 'wake')} wake`));
  const wrap = h('div', { class: 'loop' });
  nodes.forEach((n, i) => {
    if (i) wrap.appendChild(arrow());
    if (S.playing && !n.classList.contains('off')) { n.classList.add('fire'); n.style.animationDelay = `${i * 70}ms`; }
    wrap.appendChild(n);
  });
  return wrap;
}

function eventList() {
  const out = [];
  for (let i = S.cur; i >= 0 && out.length < 60; i--) {
    const s = steps()[i];
    for (const a of s.approved) out.push({ i, s, kind: a.action, text: `${a.action} ${a.cell}`, why: a.reason + ruleTag(a) });
    for (const r of s.rejected) out.push({ i, s, kind: 'rej', text: `rejected ${r.action} ${r.cell}`, why: r.reason + ruleTag(r) });
  }
  if (!out.length) return h('div', { class: 'muted small', text: 'No cell has been switched yet.' });
  return h('div', { class: 'events' }, ...out.map(e => h('div', { class: 'ev', onclick: () => { S.cur = e.i; location.hash = '#/flow'; } },
    h('span', { class: 't num', text: hhmm(e.s.minute) }),
    h('span', { class: `ic ${e.kind}`, text: e.kind === 'sleep' ? '↓' : e.kind === 'wake' ? '↑' : '✕', title: e.kind }),
    h('span', {}, h('b', { text: e.text }), e.why ? h('span', { class: 'why', text: ` · ${e.why}` }) : null))));
}

// the day charts shared by the overview and the KPI view
function dayCharts(wrap, { height, click }) {
  const m = S.run.meta, all = steps(), done = soFar(), s = cur();
  const s1 = css('--s1'), ink2 = css('--ink-2'), crit = css('--crit');
  const nav = click ? () => { location.hash = '#/kpi'; } : null;
  const at = x => all.find(st => st.minute === x && all.indexOf(st) <= S.cur);
  const card = (title, sub, cls) => {
    const c = h('div', { class: `card${click ? ' click' : ''} ${cls || ''}` }, h('h2', {}, title, h('span', { class: 'muted', text: sub }),
      click ? h('span', { class: 'go', text: 'details →' }) : null));
    const ch = h('div', { class: 'chart' }); c.appendChild(ch); wrap.appendChild(c); return ch;
  };
  const charts = [];

  // 1 traffic profile (known for the whole day) + price tier band
  const profPts = []; m.phases.forEach(p => { for (let x = p.start_hour * 60; x < (p.start_hour + p.duration_hours) * 60; x += 15) profPts.push([x, p.ue_ratio]); });
  const tierBands = [];
  all.forEach(st => { if (st.tier) tierBands.push({ x0: st.minute, x1: st.minute + 15, fill: css(TIER_FILL[st.tier] || '--tier-off'), label: `${hhmm(st.minute)} ${st.tier} ${st.price ?? ''} $/kWh` }); });
  const c1 = card('Traffic load over the day', `${m.profile_name} profile · grey band: electricity price tier (darker = dearer)`);
  charts.push(() => dayChart(c1, { height, group: 'day', onClick: nav, title: 'traffic',
    yFmt: v => `${+v.toFixed(1)}×`,
    series: [{ name: 'profile', color: ink2, pts: profPts, kind: 'area', ghost: true },
             { name: 'load', color: s1, pts: done.map(d => [d.minute, d.ue_ratio]), kind: 'area' }],
    bands: tierBands, now: s.minute,
    tip: x => { const p = profPts.find(q => q[0] === x); const st = all.find(q => q.minute === x);
      return p && { header: `${hhmm(x)} · ${(m.phases.find(ph => x >= ph.start_hour * 60 && x < (ph.start_hour + ph.duration_hours) * 60) || {}).name || ''}`,
        rows: [{ value: `${p[1]}×`, label: 'traffic vs nominal', color: s1 }, ...(st && st.tier ? [{ value: `${st.tier.replace('_', '-')}`, label: `${st.price ?? ''} $/kWh` }] : [])] }; } }));

  // 2 throughput vs intent
  const c2 = card('Throughput per user', `Mbit/s · dashed line: intent ≥ ${m.intent_mbps} · red dots: below intent`);
  charts.push(() => dayChart(c2, { height, group: 'day', onClick: nav, title: 'throughput',
    yFmt: v => v.toFixed(0), refs: [{ y: m.intent_mbps, label: `intent ${m.intent_mbps}` }],
    series: [{ name: 'throughput', color: s1, pts: done.map(d => [d.minute, d.tp]) }],
    marks: done.filter(d => !d.qos_ok).map(d => ({ x: d.minute, y: d.tp, color: crit })), now: s.minute,
    tip: x => { const st = at(x); return st && { header: `${hhmm(x)} · ${st.phase}`, rows: [
      { value: `${fmt2(st.tp)} Mbit/s`, label: st.qos_ok ? 'meets intent' : 'below intent', color: s1 }] }; } }));

  // 3 cells asleep
  const sl = s.sleepable;
  const c3 = card('Capacity cells asleep', `N1 cells of ${sl}`);
  charts.push(() => dayChart(c3, { height, group: 'day', onClick: nav, title: 'asleep', yMax: sl, yFmt: v => v.toFixed(0),
    series: [{ name: 'asleep', color: s1, pts: done.map(d => [d.minute, d.asleep]), kind: 'area' }], now: s.minute,
    tip: x => { const st = at(x); return st && { header: hhmm(x), rows: [{ value: `${st.asleep} / ${st.sleepable}`, label: 'N1 cells asleep', color: s1 },
      { value: `${st.approved.length}`, label: 'switches this step' }] }; } }));

  // 4 modelled RAN power vs all awake
  const c4 = card('RAN power, modelled', 'kW · grey: same network with every cell awake · shaded: saved');
  charts.push(() => dayChart(c4, { height, group: 'day', onClick: nav, title: 'power', yFmt: v => v.toFixed(1),
    series: [{ name: 'all awake', color: ink2, pts: done.map(d => [d.minute, d.ran_allon_w / 1000]), width: 1.5, label: done.length > 4 ? 'all awake' : '' },
             { name: 'actual', color: s1, pts: done.map(d => [d.minute, d.ran_w / 1000]), label: done.length > 4 ? 'with sleep' : '' }],
    between: { a: 0, b: 1, fill: css('--s1-fill') }, now: s.minute,
    yMin: Math.floor(Math.min(...all.map(d => d.ran_w)) / 1000 * 0.9 * 10) / 10,
    tip: x => { const st = at(x); return st && { header: hhmm(x), rows: [
      { value: `${fmt2(st.ran_w / 1000)} kW`, label: 'with sleep', color: s1 },
      { value: `${fmt2(st.ran_allon_w / 1000)} kW`, label: 'all awake', color: ink2 },
      { value: `${fmt1(100 * (1 - st.ran_w / st.ran_allon_w))} %`, label: 'saved' }] }; } }));

  // 5 measured DU CPU power (oCUDU only)
  if (all.some(d => d.cpu_w !== null && d.cpu_w !== undefined)) {
    const c5 = card('DU server CPU power, measured', 'W · Grace CPU meter while the oCUDU DU runs', 'wide');
    charts.push(() => dayChart(c5, { height, group: 'day', onClick: nav, title: 'cpu', yMin: 0,
      series: [{ name: 'cpu', color: s1, pts: done.filter(d => d.cpu_w !== null).map(d => [d.minute, d.cpu_w]) }], now: s.minute,
      tip: x => { const st = at(x); return st && { header: hhmm(x), rows: [{ value: `${fmt1(st.cpu_w)} W`, label: 'CPU power', color: s1 }] }; } }));
  }
  requestAnimationFrame(() => charts.forEach(f => f()));
}

// ── KPI view ────────────────────────────────────────────────────────────────
function renderKpi(v) {
  const m = S.run.meta, mt = m.metrics || {}, s = cur();
  const pm = m.power_model;
  const tiles = h('div', { class: 'tiles' },
    tile('Reward (energy objective)', fmt2(mt.reward), '', 'experiments/reward.py, whole run so far'),
    tile('Mean N1 sleep share', `${fmt1(100 * (mt.mean_sleep_fraction || 0))}`, '%', `${mt.steps} steps`),
    tile('QoS misses', `${fmt1(100 * (mt.qos_violation_rate || 0))}`, '%', `avoidable: ${fmt1(100 * (mt.avoidable_violation_rate || 0))} % (a cell was asleep)`),
    tile('Cell switches', `${mt.switches ?? '–'}`, '', 'sleep + wake actions applied'),
    tile('Energy saved', fmt1(mt.energy_saved_kwh), 'kWh', `${fmt1(mt.energy_saved_pct)} % of the all-awake RAN · modelled`),
    tile('Power model', `${pm.p0_w}/${pm.p_sleep_w}`, 'W', `on/asleep per cell, +${pm.load_slope_w} W at full load · ${pm.source}`),
    mt.ops_logged ? tile('Saved (ops layer)', fmt1(mt.ops_saved_kwh), 'kWh', `€ ${fmt2(mt.ops_saved_eur)} · light/deep sleep per agent/energy_model.py, vs all awake`) : null,
    mt.ops_logged ? tile('Rollbacks', `${mt.rollbacks}`, '', `${mt.precheck_rejected} sleeps stopped by the pre-check · quarantined now: ${(mt.quarantined_now || []).length ? mt.quarantined_now.join(', ') : 'none'}`) : null,
    mt.llm_status_logged ? tile('LLM failures', `${mt.llm_failed_steps}`, 'steps',
      mt.degraded_steps ? `failed closed (no new sleeps) · ${mt.degraded_steps} in degraded mode` : 'failed closed: no new sleeps on those steps') : null);
  const charts = h('div', { class: 'charts' });
  const heat = h('div', { class: 'card wide' }, h('h2', {}, 'N1 capacity cells over the day', h('span', { class: 'muted', text: 'PRB load per cell · grey: asleep · click a row for the cell, a column to jump there' })));
  const hm = h('div', { class: 'chart' }); heat.appendChild(hm);
  heat.appendChild(h('div', { class: 'legend' }, h('span', {}, 'PRB load 0 %', h('i', { class: 'ramp' }), '100 %'),
    h('span', {}, h('i', { class: 'sw', style: `background:${css('--asleep')}` }), 'asleep')));
  const twinRows = steps().filter(d => d.twin_error);
  const table = stepTable();
  v.replaceChildren(tiles, intentPanel() || '', charts, h('div', { style: 'height:12px' }), heat, h('div', { style: 'height:12px' }), table);
  dayCharts(charts, { height: 190, click: false });
  if (twinRows.length) {
    const c = h('div', { class: 'card wide' }, h('h2', {}, 'Digital twin error (Sim 1 − Sim 2)', h('span', { class: 'muted', text: 'Mbit/s · how far the twin\'s prediction was from what the network then did' })));
    const ch = h('div', { class: 'chart' }); c.appendChild(ch); charts.appendChild(c);
    requestAnimationFrame(() => dayChart(ch, { height: 150, group: 'day', yMin: Math.min(0, ...twinRows.map(d => d.twin_error.throughput_mbps)),
      series: [{ name: 'err', color: css('--s1'), pts: twinRows.filter(d => steps().indexOf(d) <= S.cur).map(d => [d.minute, d.twin_error.throughput_mbps]) }],
      refs: [{ y: 0, label: 'perfect' }], now: s.minute,
      tip: x => { const d = twinRows.find(q => q.minute === x); return d && { header: hhmm(x), rows: [
        { value: `${fmt2(d.twin_error.throughput_mbps)} Mbit/s`, label: 'throughput error', color: css('--s1') },
        { value: `${fmt1(d.twin_error.n1_prb_mae)} %`, label: 'N1 PRB mean abs. error' }] }; } }));
  }
  const keys = m.cell_keys;
  requestAnimationFrame(() => heatmap(hm, { rows: keys.map(k => ({ key: k, label: k })), steps: steps().slice(0, S.cur + 1).map(d => ({ x: d.minute, cells: d.cells })),
    rowH: keys.length > 12 ? 13 : 20, cur: S.cur,
    value: c => (!c ? 0 : c.asleep ? null : c.n1_prb),
    onRow: k => { location.hash = `#/cell/${encodeURIComponent(k)}`; }, onCol: i => go(i),
    tip: (row, i) => { const d = steps()[i], c = d.cells[row.key] || {};
      return { header: `${row.key} · ${hhmm(d.minute)}`, rows: [{ value: c.asleep ? 'asleep' : `${fmt1(c.n1_prb)} %`, label: 'N1 PRB load' },
        { value: `${fmt1(c.n12_prb)} %`, label: 'N12 PRB load' }, { value: `${fmt2(c.qos)} Mbit/s`, label: 'mean user throughput' }] }; } }));
}

// Structured intents (agent/intent.py, plan step 8): one row per intent, one cell per step. Status is
// encoded twice, colour and height (met short, at risk taller, missed full), so it never rests on colour alone.
const INTENT_STATUS = {
  met:      { fill: '--good', h: 0.4, icon: '✓', label: 'met' },
  on_track: { fill: '--good', h: 0.4, icon: '✓', label: 'on track' },
  at_risk:  { fill: '--warn', h: 0.7, icon: '!', label: 'at risk (within 10 % of the floor, or behind pace)' },
  missed:   { fill: '--crit', h: 1.0, icon: '✕', label: 'missed' },
};
function intentText(i) {
  const [k, v] = Object.entries(i.expectation || {})[0] || [];
  const what = k === 'energy_saving_kwh_day' ? `save ≥ ${v} kWh a day` : `users ≥ ${v} Mbit/s`;
  const where = i.scope === 'all' ? 'network' : Object.values(i.scope).flat().join(', ');
  return `${where} · ${what}${i.window ? ` · ${i.window}` : ''} · priority ${i.priority}`;
}
function intentPanel() {
  const defs = S.run.meta.intents || [];
  const done = steps().slice(0, S.cur + 1);
  if (!defs.length || !done.some(d => d.intents)) return null;
  const tiles = h('div', { class: 'tiles' }, ...defs.map(i => {
    const act = done.map(d => (d.intents || {})[i.id]).filter(v => v && v.status !== 'inactive');
    const ok = act.filter(v => v.status === 'met' || v.status === 'at_risk' || v.status === 'on_track').length;
    const last = act[act.length - 1];
    const energy = 'energy_saving_kwh_day' in (i.expectation || {});
    return tile(i.id, energy ? fmt1(last && last.value) : (act.length ? `${Math.round(100 * ok / act.length)}` : '–'),
      energy ? `/ ${i.expectation.energy_saving_kwh_day} kWh` : '% met', energy ? `saved so far · ${last ? INTENT_STATUS[last.status].label : 'no step yet'}`
        : `${act.length} active steps · ${act.filter(v => v.status === 'missed').length} missed`);
  }));
  const card = h('div', { class: 'card wide' }, h('h2', {}, 'Intents over the day',
    h('span', { class: 'muted', text: 'one row per intent, one cell per 15-min step · hover a cell for the value and why · click to jump there' })));
  const el = h('div', { class: 'chart' }); card.appendChild(el);
  card.appendChild(h('div', { class: 'legend' },
    ...['met', 'at_risk', 'missed'].map(k => h('span', {}, h('i', { class: 'sw', style: `background:${css(INTENT_STATUS[k].fill)}` }),
      `${INTENT_STATUS[k].icon} ${INTENT_STATUS[k].label.split(' (')[0]}`)),
    h('span', {}, h('i', { class: 'sw asleep' }), 'outside the intent\'s hours')));
  requestAnimationFrame(() => {
    const W = Math.max(280, el.clientWidth || 600), rowH = 22, m = { l: 120, r: 14, t: 4, b: 22 };
    const H = m.t + m.b + rowH * defs.length, pw = W - m.l - m.r, cw = pw / 96, X = x => m.l + (x / 1440) * pw;
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H });
    defs.forEach((i, r) => {
      const y = m.t + r * rowH;
      svg('text', { x: m.l - 6, y: y + rowH - 7, 'text-anchor': 'end' }, root).textContent = i.id;
      done.forEach((d, k) => {
        const v = (d.intents || {})[i.id];
        const st = v && INTENT_STATUS[v.status];
        const hh = st ? (rowH - 4) * st.h : 2;
        const rect = svg('rect', { x: X(d.minute) + 1, y: y + rowH - 2 - hh, width: Math.max(0.5, cw - 2), height: hh, rx: 1,
          fill: st ? css(st.fill) : css('--asleep') }, root);
        rect.addEventListener('pointermove', e => showTip(e, `${i.id} · ${hhmm(d.minute)}`, [
          { value: v ? (st ? `${st.icon} ${st.label}` : 'inactive') : '–', label: intentText(i) },
          ...(v && v.value !== undefined && v.value !== null ? [{ value: `${fmt2(v.value)}`, label: `against ${v.target}` }] : []),
          ...(v && v.why ? [{ value: '', label: v.why }] : [])]));
        rect.addEventListener('pointerleave', hideTip);
        rect.addEventListener('click', () => go(k));
      });
    });
    const c = done[S.cur];
    if (c) svg('rect', { x: X(c.minute), y: m.t, width: cw, height: rowH * defs.length, fill: 'none', stroke: css('--ink'), 'stroke-width': 1.5 }, root);
    for (let hr = 0; hr <= 24; hr += 3)
      svg('text', { x: X(hr * 60), y: H - 6, 'text-anchor': hr === 0 ? 'start' : hr === 24 ? 'end' : 'middle' }, root).textContent = `${String(hr).padStart(2, '0')}:00`;
    el.replaceChildren(root);
  });
  return h('div', {}, tiles, card, h('div', { style: 'height:12px' }));
}

// The table view of the intent strip: the intents not met at this step, by status
function intentCell(rep) {
  const bad = Object.entries(rep || {}).filter(([, v]) => v.status === 'missed' || v.status === 'at_risk');
  if (!bad.length) return h('span', { class: 'status ok', text: '✓ all' });
  return h('span', {}, ...bad.map(([id, v], k) => h('span', { class: `status ${v.status === 'missed' ? 'bad' : ''}`,
    text: `${k ? ' · ' : ''}${INTENT_STATUS[v.status].icon} ${id}` })));
}

function stepTable() {
  const hasIntents = steps().some(d => d.intents);
  const card = h('div', { class: 'card' }, h('h2', {}, 'Every step', h('span', { class: 'muted', text: 'the table view of the charts · click a row to jump to it' })));
  const rows = steps().slice(0, S.cur + 1).map((d, i) => h('tr', { class: `click${i === S.cur ? ' cur' : ''}`, onclick: () => go(i) },
    h('td', { text: hhmm(d.minute) }), h('td', { text: d.phase }), h('td', { text: `${d.ue_ratio}×` }), h('td', { text: d.tier || '' }),
    h('td', { text: fmt2(d.tp) }), h('td', {}, d.qos_ok ? h('span', { class: 'status ok', text: '✓' }) : h('span', { class: 'status bad', text: '✕ below' })),
    h('td', { text: `${d.asleep}/${d.sleepable}` }), h('td', { text: fmt2(d.ran_w / 1000) }), h('td', { text: fmt2((d.ran_allon_w - d.ran_w) / 1000) }),
    h('td', { text: d.cpu_w ?? '–' }),
    hasIntents ? h('td', {}, intentCell(d.intents)) : null,
    h('td', { text: d.approved.map(a => `${a.action} ${a.cell}`).join(', ') })));
  card.appendChild(h('div', { class: 'scroll' }, h('table', { class: 'tbl' },
    h('thead', {}, h('tr', {}, ...['Time', 'Phase', 'Load', 'Price tier', 'Mbit/s/user', 'Intent', 'Asleep', 'RAN kW', 'Saved kW', 'CPU W',
      hasIntents ? 'Intents' : null, 'Applied'].filter(Boolean).map(t => h('th', { text: t })))),
    h('tbody', {}, ...rows.reverse()))));
  return card;
}

// ── cell view ───────────────────────────────────────────────────────────────
function renderCell(v) {
  const m = S.run.meta, s = cur(), keys = m.cell_keys;
  const key = S.param && keys.includes(S.param) ? S.param : keys[0];
  const c = s.cells[key] || {};
  const list = h('div', { class: 'card celllist' }, h('h2', { text: 'Sectors' }),
    ...keys.map(k => { const x = s.cells[k] || {};
      return h('a', { href: `#/cell/${encodeURIComponent(k)}`, class: k === key ? 'on' : '' }, h('span', { text: k }),
        h('span', { class: 'st', text: x.asleep ? 'N1 asleep' : `N1 ${fmt1(x.n1_prb)} %` })); }));
  const [site, sector] = key.split('/');
  const cid = keys.indexOf(key);
  const head = h('div', { class: 'card' },
    h('div', { class: 'crumbs' }, h('a', { href: '#/main', text: 'Overview' }), '›', h('h2', { text: `Sector ${key}` }),
      h('span', { class: 'muted', text: `cell_id ${cid} for the agents` })),
    h('div', { class: 'tiles', style: 'margin:0' },
      tile('N1 capacity cell', c.asleep ? 'asleep' : 'awake', '', `${site}/N1/${sector}`),
      tile('N1 PRB load', c.asleep ? '–' : fmt1(c.n1_prb), '%', hhmm(s.minute)),
      tile('N12 PRB load', fmt1(c.n12_prb), '%', `${site}/N12/${sector} · coverage, always on`),
      tile('User throughput', fmt2(c.qos), 'Mbit/s', 'mean over the N1 cell\'s users'),
      ...(c.n1_ues === undefined ? [] : [
        tile('Users', `${fmt1(c.n1_ues)} / ${fmt1(c.n12_ues)}`, '', 'RRC-connected on N1 / N12'),
        tile('UL PRB load', `${fmt1(c.n1_ul_prb)} / ${fmt1(c.n12_ul_prb)}`, '%', 'N1 / N12'),
        tile('Weakest users', c.p5_qos === undefined ? '–' : fmt2(c.p5_qos), 'Mbit/s', '5th percentile in the sector')]),
      ...(c.n12_cqi === undefined ? [] : [
        tile('Mean CQI', `${c.asleep || c.n1_cqi === undefined ? '–' : fmt1(c.n1_cqi)} / ${fmt1(c.n12_cqi)}`, '', 'N1 / N12 · geo twin'),
        tile('Handovers', `${(c.n1_ho_out ?? 0) + (c.n12_ho_out ?? 0)} / ${(c.n1_ho_in ?? 0) + (c.n12_ho_in ?? 0)}`, '', 'out / in since the last step'),
        tile('Link failures', `${(c.n1_rlf ?? 0) + (c.n12_rlf ?? 0)}`, '', 'users who lost service here')]),
      tile('Asleep today', `${fmt1(soFar().filter(d => (d.cells[key] || {}).asleep).length * 0.25)}`, 'h', 'of the elapsed day'),
      tile('Switches today', `${soFar().reduce((a, d) => a + d.approved.filter(x => x.cell === key).length, 0)}`, '', 'sleep + wake on this cell')));
  const charts = h('div', { class: 'charts' });
  const done = soFar(), s1 = css('--s1'), s2 = css('--s2');
  const sleepBands = done.filter(d => (d.cells[key] || {}).asleep).map(d => ({ x0: d.minute, x1: d.minute + 15, fill: css('--asleep'), label: `${hhmm(d.minute)} asleep` }));
  const mk = (title, sub, wide) => { const cd = h('div', { class: `card${wide ? ' wide' : ''}` }, h('h2', {}, title, h('span', { class: 'muted', text: sub }))); const ch = h('div', { class: 'chart' }); cd.appendChild(ch); charts.appendChild(cd); return [cd, ch]; };
  const [prbCard, prbEl] = mk('PRB load', '% · band under the axis: N1 asleep', true);
  prbCard.appendChild(h('div', { class: 'legend' }, h('span', {}, h('i', { class: 'ln', style: `background:${s1}` }), 'N1 capacity'),
    h('span', {}, h('i', { class: 'ln', style: `background:${s2}` }), 'N12 coverage'), h('span', {}, h('i', { class: 'sw', style: `background:${css('--asleep')}` }), 'N1 asleep')));
  const [, qosEl] = mk('User throughput on the N1 cell', `Mbit/s · intent ≥ ${m.intent_mbps} · gaps: cell asleep (its users are on N12) or no users`);
  const geoCqi = done.some(d => (d.cells[key] || {}).n12_cqi !== undefined);
  const [, cqiEl] = geoCqi ? mk('Mean CQI', 'geo twin · gaps: no users or N1 asleep') : [null, null];
  const offered = done.some(d => d.offered_users);
  const [, usEl] = offered ? mk('Offered users (oCUDU emulation)', 'users · where the sector\'s users are served') : [null, null];
  const tbl = cellDecisions(key);
  v.replaceChildren(h('div', { class: 'detail-grid' }, list, h('div', { class: 'stack' }, head, charts, tbl)));
  requestAnimationFrame(() => {
    dayChart(prbEl, { height: 200, group: 'day', yMax: 100, yFmt: v => `${v.toFixed(0)}`, bands: sleepBands, now: s.minute,
      series: [{ name: 'N1', color: s1, pts: done.map(d => [d.minute, (d.cells[key] || {}).n1_prb ?? 0]), label: done.length > 4 ? 'N1' : '' },
               { name: 'N12', color: s2, pts: done.map(d => [d.minute, (d.cells[key] || {}).n12_prb ?? 0]), label: done.length > 4 ? 'N12' : '' }],
      tip: x => { const d = done.find(q => q.minute === x); if (!d) return null; const cc = d.cells[key] || {};
        return { header: `${key} · ${hhmm(x)}`, rows: [{ value: cc.asleep ? 'asleep' : `${fmt1(cc.n1_prb)} %`, label: 'N1', color: s1 }, { value: `${fmt1(cc.n12_prb)} %`, label: 'N12', color: s2 }] }; } });
    dayChart(qosEl, { height: 170, group: 'day', refs: [{ y: m.intent_mbps, label: 'intent' }], now: s.minute,
      series: [{ name: 'qos', color: s1, pts: done.map(d => { const cc = d.cells[key] || {}; return [d.minute, cc.asleep || cc.no_users ? null : (cc.qos ?? null)]; }) }],
      tip: x => { const d = done.find(q => q.minute === x); return d && { header: hhmm(x), rows: [{ value: `${fmt2((d.cells[key] || {}).qos)} Mbit/s`, label: 'mean user throughput', color: s1 }] }; } });
    if (cqiEl) {
      const val = (d, k) => { const cc = d.cells[key] || {}; return k === 'n1_cqi' && cc.asleep ? null : (cc[k] ?? null); };
      dayChart(cqiEl, { height: 170, group: 'day', now: s.minute, yMax: 15, yFmt: v => `${v.toFixed(0)}`,
        series: [{ name: 'N1', color: s1, pts: done.map(d => [d.minute, val(d, 'n1_cqi')]) },
                 { name: 'N12', color: s2, pts: done.map(d => [d.minute, val(d, 'n12_cqi')]) }],
        tip: x => { const d = done.find(q => q.minute === x); return d && { header: hhmm(x), rows: [
          { value: fmt1(val(d, 'n1_cqi')), label: 'N1', color: s1 }, { value: fmt1(val(d, 'n12_cqi')), label: 'N12', color: s2 }] }; } });
    }
    if (usEl) {
      const n1 = `${site}/N1/${sector}`, n12 = `${site}/N12/${sector}`;
      dayChart(usEl, { height: 170, group: 'day', now: s.minute,
        series: [{ name: 'N1', color: s1, pts: done.filter(d => d.offered_users).map(d => [d.minute, d.offered_users[n1] ?? 0]) },
                 { name: 'N12', color: s2, pts: done.filter(d => d.offered_users).map(d => [d.minute, d.offered_users[n12] ?? 0]) }],
        tip: x => { const d = done.find(q => q.minute === x && q.offered_users); return d && { header: hhmm(x), rows: [
          { value: fmt1(d.offered_users[n1]), label: 'on N1', color: s1 }, { value: fmt1(d.offered_users[n12]), label: 'on N12', color: s2 }] }; } });
    }
  });
}

function cellDecisions(key) {
  const rows = [];
  steps().slice(0, S.cur + 1).forEach((d, i) => {
    for (const a of d.approved.filter(x => x.cell === key)) rows.push({ i, d, a, out: 'applied' });
    for (const a of d.rejected.filter(x => x.cell === key)) rows.push({ i, d, a, out: 'rejected' });
  });
  const card = h('div', { class: 'card' }, h('h2', {}, 'Decisions on this cell', h('span', { class: 'muted', text: 'click a row for that step\'s agent messages' })));
  if (!rows.length) { card.appendChild(h('div', { class: 'muted small', text: 'No action on this cell so far.' })); return card; }
  card.appendChild(h('div', { class: 'scroll' }, h('table', { class: 'tbl' },
    h('thead', {}, h('tr', {}, ...['Time', 'Action', 'Outcome', 'Reason'].map(t => h('th', { text: t })))),
    h('tbody', {}, ...rows.reverse().map(r => h('tr', { class: 'click', onclick: () => { S.cur = r.i; location.hash = '#/flow'; } },
      h('td', { text: hhmm(r.d.minute) }), h('td', { text: r.a.action }),
      h('td', {}, r.out === 'applied' ? h('span', { class: 'status ok', text: '✓ applied' }) : h('span', { class: 'status bad', text: '✕ rejected' })),
      h('td', { text: r.a.reason || '' })))))));
  return card;
}

// ── agent flow view ─────────────────────────────────────────────────────────
const NOT_LOGGED = '(not in this run\'s log: runs logged before 2026-12-10 do not keep this message)';
const actText = list => list.length ? list.map(a => `${a.action.padEnd(5)} cell_id ${String(a.cell_id).padStart(2)}  ${a.cell}${a.reason ? `   — ${a.reason}` : ''}${ruleTag(a)}`).join('\n') : '(none)';
const cellsText = cells => cells ? Object.entries(cells).map(([k, c]) => `${k.padEnd(10)} N1 ${c.asleep ? 'asleep ' : `${String(c.n1_prb).padStart(5)} %`}   N12 ${String(c.n12_prb).padStart(5)} %   ${c.qos.toFixed(2)} Mbit/s`).join('\n') : '';

function flowModel(s, m) {
  const k = m.kind;
  const lanes = [{ id: 'ran', name: m.backend === 'ocudu' ? 'oCUDU RAN' : 'RAN simulator', sub: backendLabel(m) },
                 { id: 'h', name: k === 'rules' ? 'Rule engine' : 'Harness', sub: k === 'rules' ? 'Baseline A' : 'orchestrator' }];
  if (k === 'full') lanes.push({ id: 'tools', name: 'Tools', sub: `${s.tools_used.length} data tools` });
  if (k !== 'rules') lanes.push({ id: 'pl', name: 'Planner', sub: m.model || 'LLM' });
  if (k === 'twin' || k === 'full') lanes.push({ id: 'tw', name: 'Digital twin', sub: 'Sim 1' }, { id: 'va', name: 'Validator', sub: m.model || 'LLM' });
  const msgs = [];
  const add = (from, to, label, sub, payload, missing) => msgs.push({ from, to, label, sub, payload, missing });
  const tb = s.tool_blocks || {};
  add('ran', 'h', 'KPI report', `${fmt2(s.tp_pre)} Mbit/s/user · ${s.pre_cells ? Object.values(s.pre_cells).filter(c => c.asleep).length : s.asleep} N1 asleep`,
    s.kpi_summary || cellsText(s.pre_cells) || cellsText(s.cells));
  if (k === 'rules') {
    add('h', 'h', 'Apply PRB rules', 'sleep if N1 PRB < 15 %, wake if N12 PRB > 60 %', actText(s.proposed));
  } else {
    if (k === 'full') {
      add('h', 'tools', 'Query tools', s.tools_used.join(', '), `Tools called in parallel:\n${s.tools_used.map(t => `  • ${t}`).join('\n')}`);
      add('tools', 'h', 'Tool context', [`${(tb.sleep_candidates || []).length} sleep candidates`, tb.surge_imminent ? 'surge ahead' : null,
        (tb.fault_blocked || []).length ? `${tb.fault_blocked.length} fault-blocked` : null, tb.pricing_tier ? `price ${tb.pricing_tier}` : null].filter(Boolean).join(' · '),
        `${s.tool_context_text || NOT_LOGGED}\n\n── structured blocks ──\n${JSON.stringify(tb, null, 2)}`, !s.tool_context_text);
    }
    add('h', 'pl', 'Plan request', `intent ≥ ${m.intent_mbps} Mbit/s + KPIs${k === 'full' ? ' + tool context' : ''}`,
      `Operator intent: ≥ ${m.intent_mbps} Mbit/s per user\n\n${s.kpi_summary || cellsText(s.pre_cells)}${k === 'full' ? `\n\n${s.tool_context_text || '(tool context: see the Tool context message)'}` : ''}`);
    const failed = st => ['unreadable', 'cut_off', 'timeout', 'error'].includes(st);
    const ops = s.ops || {};
    const rb = Object.entries(ops.rollback || {});
    if (rb.length || (ops.quarantined || []).length)
      add('ran', 'h', rb.length ? `Verify: ${rb.length} rollback${rb.length === 1 ? '' : 's'}` : 'Verify: all sectors fine',
        `quarantined: ${(ops.quarantined || []).length ? ops.quarantined.join(', ') : 'none'}`,
        `${rb.map(([c, why]) => `cell ${c}: ${why}`).join('\n') || 'No sleeping cell breached its sector.'}\n\nquarantined cells (no sleep for a while): ${(ops.quarantined || []).join(', ') || 'none'}`);
    if (s.degraded) add('h', 'h', 'Degraded mode', 'circuit breaker open: LLMs not asked, no new sleeps', (s.safety_events || []).join('\n') || 'see the previous steps');
    add('pl', 'h', failed(s.planner_status) ? `No usable plan (${s.planner_status})` : `Proposes ${s.proposed.length} action${s.proposed.length === 1 ? '' : 's'}`,
      [s.t_planner ? `${fmt1(s.t_planner)} s` : '', failed(s.planner_status) ? 'fails closed: harness wakes only' : ''].filter(Boolean).join(' · '),
      `── actions after parsing and fallbacks ──\n${actText(s.proposed)}\n\n── raw reply ──\n${s.planner_raw || NOT_LOGGED}`);
    const rr = ruleRejected(s);
    if (k === 'full') add('h', 'h', 'Guardrails', rr.length ? `${rr.length} blocked by harness rules` : 'nothing blocked', actText(rr));
    if (k === 'twin' || k === 'full') {
      add('h', 'tw', 'Test actions (what-if)', `${s.proposed.length} action${s.proposed.length === 1 ? '' : 's'}, no state change`, actText(s.proposed));
      add('tw', 'h', 'Predicted KPIs', s.proposed.length ? 'Sim 1 result' : 'skipped: nothing to test', s.sim1_summary || NOT_LOGGED, !s.sim1_summary);
      add('h', 'va', 'Validate', 'proposals + Sim 1 result + intent', `── proposals ──\n${actText(s.proposed)}\n\n── Sim 1 ──\n${s.sim1_summary || NOT_LOGGED}`);
      const lr = llmRejected(s);
      add('va', 'h', failed(s.validator_status) ? `No usable verdict (${s.validator_status})` : lr.length ? `Vetoes ${lr.length}` : 'Approves all',
        [s.t_validator ? `${fmt1(s.t_validator)} s` : '', failed(s.validator_status) ? 'fails closed: every sleep rejected' : ''].filter(Boolean).join(' · '),
        `── vetoed ──\n${actText(lr)}\n\n── raw reply ──\n${s.validator_raw || NOT_LOGGED}`);
    }
  }
  add('h', 'ran', `Apply ${s.approved.length} action${s.approved.length === 1 ? '' : 's'}`,
    `${countBy(s.approved, 'sleep')} sleep · ${countBy(s.approved, 'wake')} wake${m.backend === 'ocudu' ? ' · cell_deactivate / activate' : ' · Sim 2'}`, actText(s.approved));
  add('ran', 'h', 'KPIs after', `${fmt2(s.tp)} Mbit/s/user · ${s.asleep} asleep · ${s.qos_ok ? 'meets intent' : 'below intent'}`,
    `${s.sim2_summary || ''}\n\n${cellsText(s.cells)}`.trim());
  return { lanes, msgs };
}

// ── the step's trace (plan step 13): agent/trace.py's spans as a waterfall ──
function traceCard(s, m) {
  const tr = s.trace;
  const link = tr && m.trace_ui ? h('a', { class: 'go', href: m.trace_ui.replace('{trace_id}', tr.trace_id), target: '_blank',
    rel: 'noopener', text: 'open in the trace viewer ↗' }) : null;
  const card = h('div', { class: 'card trace' }, h('h2', {}, 'Trace of this step',
    h('span', { class: 'muted', text: tr ? `id ${tr.trace_id} · ${fmt1(tr.ms)} ms` : 'not in this log' }), link));
  if (!tr || !(tr.spans || []).length) { card.appendChild(h('div', { class: 'muted', text: 'No spans recorded for this step.' })); return card; }
  const spans = tr.spans.map((sp, k) => ({ ...sp, id: sp.id ?? `k${k}` }));
  const timed = spans.every(sp => sp.at !== undefined);
  if (!timed) { let t = 0; spans.forEach(sp => { sp.at = t; t += sp.ms || 0; }); }   // an older log: end to end
  const kids = new Map();
  spans.forEach(sp => { const p = sp.parent ?? 'root'; if (!kids.has(p)) kids.set(p, []); kids.get(p).push(sp); });
  const order = [];
  const walk = (p, d) => (kids.get(p) || []).sort((a, b) => a.at - b.at).forEach(sp => { order.push([sp, d]); walk(sp.id, d + 1); });
  walk('root', 0);
  const total = Math.max(tr.ms || 0, ...spans.map(sp => sp.at + (sp.ms || 0))) || 1;
  const SKIP = new Set(['name', 'id', 'parent', 'at', 'ms']);
  card.appendChild(h('div', { class: 'trow axis' }, h('div', {}), h('div', { class: 'ttrack' },
    h('span', { text: '0' }), h('span', { style: 'float:right', text: `${fmt1(total)} ms` })), h('div', {})));
  for (const [sp, d] of order) {
    const failed = sp.error || (sp.status && sp.status !== 'ok' && sp.status !== 'empty');
    const row = h('div', { class: 'trow' },
      h('div', { class: 'tname', style: `padding-left:${d * 14}px`, text: sp.name }),
      h('div', { class: 'ttrack' }, h('div', { class: `bar${failed ? ' bad' : ''}`,
        style: `left:${100 * sp.at / total}%;width:max(2px, ${100 * (sp.ms || 0) / total}%)` })),
      h('div', { class: 'tms' }, `${fmt1(sp.ms)} ms`, failed ? h('span', { class: 'bad-l', text: ` ✕ ${sp.error || sp.status}` }) : null));
    const attrs = Object.entries(sp).filter(([k]) => !SKIP.has(k));
    row.addEventListener('mousemove', e => showTip(e, sp.name, [
      { value: `${fmt1(sp.at)} ms`, label: 'start, after the step began' }, { value: `${fmt1(sp.ms)} ms`, label: 'duration' },
      ...attrs.map(([k, v]) => ({ value: typeof v === 'object' ? JSON.stringify(v) : String(v), label: k }))]));
    row.addEventListener('mouseleave', hideTip);
    card.appendChild(row);
  }
  if (!timed) card.appendChild(h('div', { class: 'muted', style: 'margin-top:6px', text: 'Start times are not in this log: spans are drawn one after another.' }));
  return card;
}

function renderFlow(v) {
  const m = S.run.meta, s = cur();
  const { lanes, msgs } = flowModel(s, m);
  if (S.flowMsg >= msgs.length) S.flowMsg = 0;
  const stepper = h('div', { class: 'stepper' },
    h('button', { class: 'btn', text: '◀ step', onclick: () => go(S.cur - 1) }),
    h('span', { class: 'num', text: `${hhmm(s.minute)} · step ${s.i}` }),
    h('button', { class: 'btn', text: 'step ▶', onclick: () => go(S.cur + 1) }),
    h('button', { class: 'btn', text: 'next with actions ▶▶', onclick: () => {
      const j = steps().findIndex((d, i) => i > S.cur && (d.approved.length || d.rejected.length)); if (j >= 0) go(j); } }));
  const seqCard = h('div', { class: 'card seq' }, h('h2', {}, 'Messages between the agents', h('span', { class: 'muted', text: 'click a message to read it' }), stepper));
  seqCard.appendChild(sequence(lanes, msgs));
  const sel = msgs[S.flowMsg];
  const laneName = id => (lanes.find(l => l.id === id) || {}).name;
  const payload = h('div', { class: 'card' }, h('h2', { text: `${S.flowMsg + 1}. ${sel.label}` }),
    h('div', { class: 'kv' }, h('div', { text: 'From' }), h('div', { text: laneName(sel.from) }), h('div', { text: 'To' }), h('div', { text: laneName(sel.to) }),
      h('div', { text: 'Summary' }), h('div', { text: sel.sub || '' })),
    h('pre', { class: 'payload', text: sel.payload || '' }));

  const charts = h('div', { class: 'charts' });
  const lat = h('div', { class: 'card' }, h('h2', {}, 'Time per step', h('span', { class: 'muted', text: 's · the LLM calls dominate' })));
  const latEl = h('div', { class: 'chart' }); lat.appendChild(latEl);
  const s1 = css('--s1'), s2 = css('--s2'), s3 = css('--s3');
  lat.appendChild(h('div', { class: 'legend' }, h('span', {}, h('i', { class: 'ln', style: `background:${s1}` }), 'whole step'),
    h('span', {}, h('i', { class: 'ln', style: `background:${s2}` }), 'Planner'), h('span', {}, h('i', { class: 'ln', style: `background:${s3}` }), 'Validator')));
  const dec = h('div', { class: 'card' }, h('h2', {}, 'Decisions per step', h('span', { class: 'muted', text: 'click a bar to open that step' })));
  const decEl = h('div', { class: 'chart' }); dec.appendChild(decEl);
  dec.appendChild(h('div', { class: 'legend' }, h('span', {}, h('i', { class: 'sw', style: `background:${s1}` }), 'applied'),
    h('span', {}, h('i', { class: 'sw', style: `background:${s2}` }), 'rejected')));
  charts.append(lat, dec);
  v.replaceChildren(h('div', { class: 'flow' }, seqCard, payload), h('div', { style: 'height:12px' }), traceCard(s, m),
    h('div', { style: 'height:12px' }), charts);
  const done = soFar();
  requestAnimationFrame(() => {
    dayChart(latEl, { height: 160, group: 'flow', now: s.minute, onClick: x => { const j = steps().findIndex(d => d.minute === x); if (j >= 0) go(j); },
      series: [{ name: 'total', color: s1, pts: done.filter(d => d.t_total !== null && d.t_total !== undefined).map(d => [d.minute, d.t_total]) },
               { name: 'planner', color: s2, pts: done.filter(d => d.t_planner).map(d => [d.minute, d.t_planner]) },
               { name: 'validator', color: s3, pts: done.filter(d => d.t_validator).map(d => [d.minute, d.t_validator]) }],
      tip: x => { const d = done.find(q => q.minute === x); return d && { header: hhmm(x), rows: [
        { value: `${fmt2(d.t_total)} s`, label: 'whole step', color: s1 }, { value: `${fmt2(d.t_planner)} s`, label: 'Planner', color: s2 },
        { value: `${fmt2(d.t_validator)} s`, label: 'Validator', color: s3 }] }; } });
    stepBars(decEl, { height: 160, cur: S.cur, colors: [s1, s2], steps: done.map(d => ({ x: d.minute, vals: [d.approved.length, d.rejected.length] })),
      onClick: i => go(i),
      tip: i => { const d = done[i]; return { header: `${hhmm(d.minute)} · step ${d.i}`, rows: [
        { value: `${d.approved.length}`, label: 'applied', color: s1 }, { value: `${d.rejected.length}`, label: 'rejected', color: s2 },
        { value: `${d.proposed.length}`, label: 'proposed' }] }; } });
  });
}

function sequence(lanes, msgs) {
  const W = 760, top = 54, rowH = 44, H = top + msgs.length * rowH + 14;
  const lx = i => 70 + i * ((W - 140) / Math.max(1, lanes.length - 1));
  const idx = Object.fromEntries(lanes.map((l, i) => [l.id, i]));
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}` });
  lanes.forEach((l, i) => {
    const g = svg('g', { class: 'lane-hd' }, root);
    svg('rect', { x: lx(i) - 56, y: 4, width: 112, height: 40, rx: 8 }, g);
    svg('text', { x: lx(i), y: 21 }, g).textContent = l.name;
    const sub = svg('text', { class: 'sub', x: lx(i), y: 36 }, g); sub.textContent = (l.sub || '').slice(0, 22);
    svg('line', { class: 'life', x1: lx(i), x2: lx(i), y1: 44, y2: H - 6 }, root);
  });
  msgs.forEach((mg, k) => {
    const y = top + k * rowH + 26;
    const g = svg('g', { class: `msg${k === S.flowMsg ? ' on' : ''}${mg.missing ? ' miss' : ''}`, tabindex: 0 }, root);
    svg('rect', { class: 'hit', x: 4, y: y - 30, width: W - 8, height: rowH - 2, rx: 6 }, g);
    const a = lx(idx[mg.from]), b = lx(idx[mg.to]);
    if (mg.from === mg.to) {
      svg('path', { d: `M${a},${y - 8} h34 v14 h-34` }, g);
      svg('polygon', { points: `${a},${y + 6} ${a + 7},${y + 2} ${a + 7},${y + 10}` }, g);
      const t = svg('text', { x: a + 42, y: y - 8 }, g); t.textContent = `${k + 1}. ${mg.label}`;
      const t2 = svg('text', { class: 'n', x: a + 42, y: y + 7 }, g); t2.textContent = (mg.sub || '').slice(0, 70);
    } else {
      const dir = b > a ? 1 : -1;
      svg('line', { x1: a, x2: b - dir * 7, y1: y, y2: y }, g);
      svg('polygon', { points: `${b},${y} ${b - dir * 8},${y - 4.5} ${b - dir * 8},${y + 4.5}` }, g);
      const mid = (a + b) / 2;
      const t = svg('text', { x: mid, y: y - 7, 'text-anchor': 'middle' }, g); t.textContent = `${k + 1}. ${mg.label}`;
      const t2 = svg('text', { class: 'n', x: Math.min(Math.max(mid, 120), W - 120), y: y + 15, 'text-anchor': 'middle' }, g); t2.textContent = (mg.sub || '').slice(0, 64);
    }
    const pick = () => { S.flowMsg = k; render(true); };
    g.addEventListener('click', pick);
    g.addEventListener('keydown', e => { if (e.key === 'Enter') pick(); });
  });
  return root;
}

// ── runs & launch ───────────────────────────────────────────────────────────
// Start a run, then watch it on the overview from its first step.
async function launchRun(body) {
  const r = await api('/api/launch', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  $('pFollow').checked = true;
  location.hash = '#/main';
  await new Promise(res => setTimeout(res, 800));
  await loadRuns(r.id);
  if (S.runId !== r.id) await openRun(r.id);
}

// One-click demos: what a visitor most likely wants, with a pace slow enough to watch.
function presets(M) {
  const ok = id => (M.backends.find(b => b.id === id) || {}).available;
  const llm = (M.llms.find(l => l.id !== 'standin') || {});
  const base = { backend: 'mock', llm: 'standin', intent_mbps: 5, iterations: 96, pace_s: 1 };
  const out = [
    { t: 'Full harness · stadium event day', d: 'VIAVI mock, rule stand-ins for the LLMs, evening event at 2.5× load. ≈ 2 min, 1 s per step.',
      b: { ...base, condition: 'full_ops', profile: 'stadium_event' } },
    { t: 'Full harness · ordinary weekday', d: 'VIAVI mock, rule stand-ins. ≈ 2 min, 1 s per step.',
      b: { ...base, condition: 'full_ops', profile: 'weekday' } },
    { t: 'Full harness · geo twin weekday', d: 'Users who move on a map, CQI from their signal, handovers when a cell sleeps. Rule stand-ins. ≈ 2 min.',
      b: { ...base, backend: 'mock_geo', condition: 'full_ops', profile: 'weekday' } },
    { t: 'Baseline A · PRB rules, weekday', d: 'No agents, fixed thresholds: the reference to compare against. ≈ 2 min.',
      b: { ...base, condition: 'rules', profile: 'weekday' } },
  ];
  if (llm.id) out.push({ t: `Full harness · real LLM (${llm.label})`, d: 'VIAVI mock, both agents call the LLM. Runs as fast as the model answers; 24 steps = 6 hours.',
    b: { ...base, condition: 'full_ops', profile: 'weekday', llm: llm.id, iterations: 24, pace_s: 0 } });
  if (ok('ocudu')) out.push({ t: 'Full harness · live oCUDU', d: 'Real DU/CU-CP, rule stand-ins. Each step waits for the network to settle.',
    b: { ...base, backend: 'ocudu', condition: 'full_ops', profile: 'weekday', pace_s: 0 } });
  return out;
}

async function renderRuns(v) {
  if (!S.meta) { v.replaceChildren(h('div', { class: 'card muted', text: 'Checking what can run here…' })); S.meta = await api('/api/meta'); return render(true); }
  const M = S.meta;
  const sel = (id, opts) => h('select', { id }, ...opts.map(o => h('option', { value: o.id, disabled: o.available === false ? 'disabled' : null, text: o.label + (o.available === false ? ' (not available)' : '') })));
  const backend = sel('lBackend', M.backends);
  backend.value = (M.backends.find(b => b.available) || {}).id;
  const cond = sel('lCond', M.conditions.map(c => ({ ...c })));
  cond.value = 'full_ops';
  const llm = sel('lLlm', M.llms);
  const prof = sel('lProf', M.profiles.map(p => ({ id: p.id, label: p.name })));
  const intent = h('input', { type: 'number', id: 'lIntent', value: 5, min: 1, max: 20, step: 0.5 });
  const iters = h('input', { type: 'number', id: 'lIter', value: 96, min: 4, max: 288, step: 4 });
  const pace = h('select', { id: 'lPace' }, ...[[0, 'as fast as it computes'], [0.5, '0.5 s per step (day ≈ 1 min)'], [1, '1 s per step (day ≈ 2 min)'],
    [2, '2 s per step (day ≈ 3 min)'], [4, '4 s per step (day ≈ 6 min)']].map(([val, t]) => h('option', { value: val, text: t })));
  let paceTouched = false; pace.addEventListener('change', () => { paceTouched = true; });
  const bNote = h('div', { class: 'note' }), pNote = h('div', { class: 'note' }), cNote = h('div', { class: 'note' });
  const err = h('div', { class: 'err' });
  const btn = h('button', { class: 'btn primary', text: 'Launch run' });
  const sync = () => {
    const b = M.backends.find(x => x.id === backend.value); bNote.textContent = b ? b.note : '';
    const p = M.profiles.find(x => x.id === prof.value);
    pNote.textContent = p ? `${p.description} — ${p.phases.map(ph => `${String(ph.start_hour).padStart(2, '0')}h ${ph.name} ${ph.ue_ratio}×`).join(' · ')}` : '';
    const c = M.conditions.find(x => x.id === cond.value);
    llm.disabled = !c.needs_llm;
    for (const o of llm.options) if (o.value === 'standin') o.disabled = !!c.no_standin;
    if (c.no_standin && llm.value === 'standin') { const alt = [...llm.options].find(o => !o.disabled); if (alt) llm.value = alt.value; }
    cNote.textContent = !c.needs_llm ? 'No LLM: deterministic PRB thresholds.'
      : llm.value === 'standin' ? 'Rule stand-ins replace both LLMs: the harness, tools, twin and guardrails all run; no GPU needed.'
      : 'Each step calls the LLM; expect seconds to a minute per step depending on the model.';
    // stand-ins and rules finish a day in seconds: slow them down to watch, unless the user chose
    if (!paceTouched) pace.value = (!c.needs_llm || llm.value === 'standin') && backend.value !== 'ocudu' ? '1' : '0';
  };
  [backend, cond, llm, prof].forEach(e => e.addEventListener('change', sync)); sync();
  btn.addEventListener('click', async () => {
    err.textContent = ''; btn.disabled = true;
    try {
      await launchRun({ backend: backend.value, condition: cond.value, llm: llm.disabled ? 'standin' : llm.value, profile: prof.value,
        intent_mbps: +intent.value, iterations: +iters.value, pace_s: +pace.value });
    } catch (e) { err.textContent = e.message; } finally { btn.disabled = false; }
  });
  const pErr = h('div', { class: 'err' });
  const quick = h('div', { class: 'card' }, h('h2', {}, 'Start a demo', h('span', { class: 'muted', text: 'one click; the Overview then shows the day live' })),
    h('div', { class: 'presets' }, ...presets(M).map(p => h('button', { class: 'preset', onclick: async e => {
      const b = e.currentTarget; b.disabled = true; pErr.textContent = '';
      try { await launchRun(p.b); } catch (x) { pErr.textContent = x.message; location.hash = '#/runs'; } finally { b.disabled = false; }
    } }, h('b', { text: '▶ ' + p.t }), h('span', { text: p.d })))), pErr);
  const form = h('div', { class: 'card' }, h('h2', {}, 'Custom run', h('span', { class: 'muted', text: 'it appears in the views as it runs' })),
    h('div', { class: 'form' },
      h('label', { for: 'lBackend', text: 'Network' }), backend, bNote,
      h('label', { for: 'lCond', text: 'Condition' }), cond,
      h('label', { for: 'lLlm', text: 'LLM' }), llm, cNote,
      h('label', { for: 'lProf', text: 'Traffic profile' }), prof, pNote,
      h('label', { for: 'lIntent', text: 'Intent (Mbit/s/user)' }), intent,
      h('label', { for: 'lIter', text: 'Steps (15 min each)' }), iters,
      h('label', { for: 'lPace', text: 'Demo pace' }), pace,
      h('div', { class: 'col2' }, btn, ' ', h('button', { class: 'btn', text: 'Refresh availability', onclick: async () => { S.meta = null; render(true); } })),
      err));
  err.classList.add('col2');
  const runRows = S.runs.filter(r => !r.error).map(r => h('tr', { class: `click${r.id === S.runId ? ' cur' : ''}`, onclick: async () => { $('runSel').value = r.id; location.hash = '#/main'; await openRun(r.id, { replay: true }); } },
    h('td', {}, r.running ? h('span', { class: 'status bad', text: '● live ' }) : null, r.id.replace(/^run_/, '')),
    h('td', { text: backendLabel(r) }), h('td', { text: KIND[r.kind] || r.condition }), h('td', { text: r.kind === 'rules' ? '–' : (r.model || '') }),
    h('td', { text: r.profile }), h('td', { text: `${r.steps}/${r.planned}` }),
    h('td', {}, r.running ? h('button', { class: 'btn', text: 'Stop', onclick: async e => { e.stopPropagation(); try { await api(`/api/stop?id=${encodeURIComponent(r.id)}`, { method: 'POST' }); } catch (x) { alert(x.message); } loadRuns().then(() => render(true)); } }) : null)));
  const list = h('div', { class: 'card' }, h('h2', {}, 'Runs', h('span', { class: 'muted', text: 'output/run_* · click to open' })),
    h('div', { class: 'scroll', style: 'max-height:560px' }, h('table', { class: 'tbl' },
      h('thead', {}, h('tr', {}, ...['Run', 'Network', 'Condition', 'LLM', 'Profile', 'Steps', ''].map(t => h('th', { text: t })))),
      h('tbody', {}, ...runRows))));
  v.replaceChildren(quick, h('div', { class: 'row2' }, form, list));
}

// ── governance (agent/governance.py, plan step 9) ────────────────────────────
// Sign-in: a bearer token from dashboard/auth.py, kept in this browser. The role decides what the buttons do:
// a viewer sees the approvals and overrides, an operator answers them (each with a reason, for the audit log).
async function whoami() {
  try { S.who = await api('/api/whoami'); S.signedOut = false; } catch (e) { S.who = null; }
  renderSign();
}
function renderSign() {
  const b = $('signBtn');
  b.textContent = S.who ? `● ${S.who.user} · ${S.who.role}` : 'Sign in';
  b.title = S.who ? `signed in (${S.who.auth}); click to sign out` : 'Sign in with a dashboard token (dashboard/auth.py)';
}
const isOperator = () => S.who && S.who.role === 'operator';
const govOn = () => S.run && S.run.meta.config && S.run.meta.config.governance;

async function pollGov() {
  if (!S.runId || !govOn()) { S.gov = null; renderBanner(); return; }
  let g = null;
  try { g = await api(`/api/governance?id=${encodeURIComponent(S.runId)}`); } catch (e) { g = null; }
  const changed = JSON.stringify(g) !== JSON.stringify(S.gov);
  S.gov = g;
  if (!changed) return;              // re-render only on a change, so a reason being typed is not lost
  renderBanner();
  if (S.view === 'gov') render(true);
}

// A reason input that keeps what was typed (and the focus) when its view is drawn again
function reasonBox(id, ph) {
  const old = $(id), focused = old && document.activeElement === old;
  const el = h('input', { type: 'text', id, placeholder: ph, style: 'flex:1;min-width:220px', value: old ? old.value : '' });
  if (focused) requestAnimationFrame(() => { el.focus(); el.setSelectionRange(el.value.length, el.value.length); });
  return el;
}
async function act(path, body, reasonId) {
  const reason = ($(reasonId) || {}).value || '';
  if (!reason.trim()) { alert('Give a reason: it goes into the audit log.'); return; }
  try { await post(`${path}?id=${encodeURIComponent(S.runId)}`, { ...body, reason }); await pollGov(); }
  catch (e) { alert(e.message); }
}

// An approval request the run is waiting on: on top of every view, until it is decided or times out
function renderBanner() {
  const el = $('govBanner'), p = S.gov && S.gov.pending;
  if (!p) { el.replaceChildren(); el.dataset.req = ''; return; }
  if (el.dataset.req === `${p.id}|${isOperator()}`) return;   // the same request is already shown
  el.dataset.req = `${p.id}|${isOperator()}`;
  const rows = p.actions.map(a => h('tr', {}, h('td', { text: a.action }), h('td', { text: a.sector || `cell ${a.cell_id}` }),
    h('td', { text: a.lever && a.lever !== 'carrier_sleep' ? `${a.lever} → ${a.state}` : '' }), h('td', { text: a.why_approval }),
    h('td', { class: 'muted', text: a.why_approval === 'blast radius: deep sleep' ? 'sleeps light' : 'not done' })));
  const can = isOperator();
  el.replaceChildren(h('div', { class: 'card approval' },
    h('h2', {}, `⚠ Approval needed · step ${p.step} · ${String(p.timestamp).slice(11, 16)}`,
      h('span', { class: 'muted', text: `the run waits up to ${p.expires_in_s} s for an answer; a rejection or no answer is "not approved"` })),
    h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ...['Action', 'Sector', 'Lever', 'Why it needs approval', 'If not approved'].map(t => h('th', { text: t })))), h('tbody', {}, ...rows)),
    h('div', { class: 'actrow' }, reasonBox('apReason', 'reason (required, logged)'),
      h('button', { class: 'btn primary', disabled: can ? null : 'disabled', text: '✓ Approve', onclick: () => act('/api/approve', { request: p.id, decision: 'approve' }, 'apReason') }),
      h('button', { class: 'btn', disabled: can ? null : 'disabled', text: '✕ Reject', onclick: () => act('/api/approve', { request: p.id, decision: 'reject' }, 'apReason') }),
      can ? null : h('span', { class: 'muted small', text: 'sign in as an operator to answer' }))));
}

function renderGov(v) {
  if (!S.run) { v.replaceChildren(h('div', { class: 'card', text: 'Open a run first.' })); return; }
  const cfg = govOn();
  if (!cfg) {
    v.replaceChildren(h('div', { class: 'card howto' }, h('h2', { text: 'No governance in this run' }),
      h('p', { class: 'muted', text: 'Runs launched with --governance (policies/governance/*.yaml) have autonomy levels, approvals, operator overrides and an audit log. This run applies what the loop approves.' })));
    return;
  }
  const g = S.gov || { overrides: {}, audit_tail: [] }, o = g.overrides || {}, can = isOperator();
  const scopeName = sc => sc === 'all' ? 'all' : Object.values(sc).map(v => [].concat(v).join(', ')).join(' · ');
  const lv = [cfg.name, ...(cfg.scopes || []).map(x => `${scopeName(x.scope)}: ${x.level}`)].join(' · ');
  const br = [cfg.max_changes_per_step ? `at most ${cfg.max_changes_per_step} sleeps or cuts a step` : null,
    cfg.deep_sleep ? 'deep sleep' : null, cfg.after_quarantine ? 'first sleep after a quarantine' : null].filter(Boolean).join(', ');
  const done = steps().slice(0, S.cur + 1);
  const tiles = h('div', { class: 'tiles' },
    tile('Autonomy by default', cfg.default, '', lv),
    tile('Needs approval', br ? '' : 'none', '', br ? `even when autonomous: ${br} · wait ${cfg.wait_s} s${cfg.auto ? ` · auto ${cfg.auto}` : ''}` : ''),
    tile('Recommended, not applied', `${done.reduce((n, d) => n + (d.recommended || []).length, 0)}`, '', 'actions the loop approved in recommend scopes or while paused'),
    tile('Approvals', `${done.filter(d => d.governance && d.governance.approval).length}`, 'requests',
      Object.entries(done.reduce((c, d) => { const a = d.governance && d.governance.approval; if (a) c[a.outcome] = (c[a.outcome] || 0) + 1; return c; }, {})).map(([k, n]) => `${n} ${k}`).join(' · ') || 'none yet'),
    tile('Audit chain', g.audit ? (g.audit.ok ? '✓ intact' : '✕ broken') : '–', '', g.audit ? `${g.audit.entries} entries${g.audit.ok ? '' : ` · first bad ${g.audit.first_bad}: ${g.audit.why}`}` : 'no audit log'));
  const keys = S.run.meta.cell_keys || [];
  const btn = (label, body, on) => h('button', { class: `btn${on ? ' primary' : ''}`, disabled: can ? null : 'disabled', text: label, onclick: () => act('/api/override', body, 'ovReason') });
  const pinSel = h('select', { id: 'pinSel' }, ...keys.map(k => h('option', { value: k, text: k })));
  const ctl = h('div', { class: 'card' }, h('h2', {}, 'Operator overrides', h('span', { class: 'muted', text: 'each is logged with your name and reason · the run picks it up at its next step' })),
    h('div', { class: 'actrow' }, reasonBox('ovReason', 'reason (required, logged)')),
    h('div', { class: 'actrow' },
      o.paused ? btn('Resume the loop', { kind: 'resume' }, true) : btn('Pause the loop (apply nothing)', { kind: 'pause' }),
      o.safe_mode ? btn('Leave safe mode', { kind: 'normal' }, true) : btn('Safe mode (no new sleeps or cuts)', { kind: 'safe_mode' }),
      pinSel, h('button', { class: 'btn', disabled: can ? null : 'disabled', text: 'Pin awake', onclick: () => act('/api/override', { kind: 'pin', sector: pinSel.value }, 'ovReason') })),
    h('div', { class: 'actrow' }, h('span', { class: 'muted small', text: 'Pinned: ' }),
      ...((o.pinned || []).length ? o.pinned.map(k => h('button', { class: 'btn', disabled: can ? null : 'disabled', text: `${k} ✕`, title: 'unpin', onclick: () => act('/api/override', { kind: 'unpin', sector: k }, 'ovReason') })) : [h('span', { class: 'muted small', text: 'none' })])),
    can ? null : h('p', { class: 'muted small', text: 'Sign in as an operator to use these.' }));
  const audit = h('div', { class: 'card' }, h('h2', {}, 'Audit log', h('span', { class: 'muted', text: 'RUN/governance/audit.jsonl · hash-chained · python -m agent.governance verify RUN' })),
    h('div', { class: 'scroll' }, h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ...['#', 'Time (UTC)', 'Entry', 'By', 'What', 'Hash'].map(t => h('th', { text: t })))),
      h('tbody', {}, ...[...(g.audit_tail || [])].reverse().map(e => h('tr', {}, h('td', { text: e.seq }), h('td', { text: String(e.time).slice(11, 19) }),
        h('td', { text: e.kind }), h('td', { text: e.actor }), h('td', { text: auditWhat(e) }), h('td', { class: 'num', text: String(e.hash).slice(0, 10) })))))));
  v.replaceChildren(tiles, ctl, h('div', { style: 'height:12px' }), audit);
}
function auditWhat(e) {
  const d = e.data || {};
  if (e.kind === 'step') return `step ${d.step}: applied ${(d.applied || []).length}, recommended ${(d.recommended || []).length}, refused ${(d.refused || []).length}`;
  if (e.kind === 'approval.requested') return `${(d.actions || []).length} action(s) · ${d.id}`;
  if (e.kind === 'approval.decided') return `${d.outcome}${d.reason ? ` · ${d.reason}` : ''}`;
  if (e.kind.startsWith('operator.')) return `${d.sector ? d.sector + ' · ' : ''}${d.decision ? d.decision + ' · ' : ''}${d.reason || ''}`;
  return JSON.stringify(d).slice(0, 120);
}

// ── wiring ──────────────────────────────────────────────────────────────────
function route() {
  const [, view, param] = (location.hash || '#/main').split('/');
  S.view = view || 'main'; S.param = param ? decodeURIComponent(param) : null;
  if (S.view !== 'flow') S.flowMsg = 0;
  render(true);
}
$('runSel').addEventListener('change', e => openRun(e.target.value, { replay: true }));
$('pPlay').addEventListener('click', () => (S.playing ? stop() : play()));
$('pPrev').addEventListener('click', () => { stop(); go(S.cur - 1); });
$('pNext').addEventListener('click', () => { stop(); go(S.cur + 1); });
$('pSpeed').addEventListener('change', () => { if (S.playing) play(); });
$('pSlider').addEventListener('input', e => { stop(); go(+e.target.value); });
$('signBtn').addEventListener('click', async () => {
  if (S.who && S.who.auth === 'tokens') { if (confirm('Sign out?')) { localStorage.removeItem('token'); await whoami(); } return; }
  const t = prompt('Dashboard token (python -m dashboard.auth add NAME ROLE --file F):');
  if (t) { localStorage.setItem('token', t.trim()); await whoami(); await loadRuns().catch(() => {}); render(true); }
});
$('themeBtn').addEventListener('click', () => {
  const t = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = t; localStorage.setItem('theme', t); render(true);
});
document.addEventListener('keydown', e => {
  if (['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
  if (e.key === ' ') { e.preventDefault(); S.playing ? stop() : play(); }
  if (e.key === 'ArrowLeft') { stop(); go(S.cur - 1); }
  if (e.key === 'ArrowRight') { stop(); go(S.cur + 1); }
});
window.addEventListener('hashchange', route);
let rz; window.addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => render(true), 150); });
document.documentElement.dataset.theme = localStorage.getItem('theme') || 'dark';

(async () => {
  await whoami();
  try { await loadRuns(new URLSearchParams(location.search).get('run')); } catch (e) { if (!S.signedOut) $('view').replaceChildren(h('div', { class: 'card err', text: `Cannot reach the dashboard server: ${e.message}` })); }
  route();
  setInterval(poll, 1500);
  setInterval(pollGov, 1500);
  setInterval(() => { if (!S.run || !S.run.meta.running) loadRuns().catch(() => {}); }, 15000);
})();
