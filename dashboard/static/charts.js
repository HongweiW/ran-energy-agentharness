// Small SVG chart kit for the dashboard: day-axis line/step/area charts with a
// shared crosshair, stacked bars per step, and a cell x step heatmap.
// No dependencies, so the page works offline on a booth machine.

const NS = 'http://www.w3.org/2000/svg';

export function svg(tag, attrs = {}, parent = null) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}

export function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false)
    e.appendChild(typeof kid === 'string' || typeof kid === 'number' ? document.createTextNode(String(kid)) : kid);
  return e;
}

export const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
export const hhmm = (m) => `${String(Math.floor(m / 60) % 24).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;

// ── tooltip (one for the page) ──────────────────────────────────────────────
let tipEl = null;
export function showTip(evt, header, rows) {
  if (!tipEl) { tipEl = h('div', { class: 'tip' }); document.body.appendChild(tipEl); }
  tipEl.replaceChildren(h('div', { class: 'hd', text: header }),
    ...rows.map(r => h('div', { class: 'r' },
      r.color ? h('i', { class: 'k', style: `background:${r.color}` }) : null,
      h('b', { text: r.value }), h('span', { text: r.label }))));
  tipEl.classList.remove('hidden');
  const pad = 14, w = tipEl.offsetWidth, ht = tipEl.offsetHeight;
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + w > innerWidth - 8) x = evt.clientX - w - pad;
  if (y + ht > innerHeight - 8) y = evt.clientY - ht - pad;
  tipEl.style.left = `${x}px`; tipEl.style.top = `${y}px`;
}
export function hideTip() { if (tipEl) tipEl.classList.add('hidden'); }

// ── shared crosshair across the charts of one group ─────────────────────────
const groups = new Map();   // group -> Map(container -> drawCrosshair(x|null))
function syncCrosshair(group, x) {
  for (const [el, fn] of groups.get(group) || []) {
    if (!el.isConnected) groups.get(group).delete(el); else fn(x);
  }
}

function niceMax(v) {
  if (!(v > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(v)), f = v / p;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
}

/**
 * Day chart: x is minute of day (0-1440).
 * cfg: { height, yMax?, yMin?, yFmt, series: [{name, color, pts:[[x,y]], kind:'line'|'step'|'area', ghost?:bool}],
 *        between?: {a, b, fill}  (fill between two series indexes), refs: [{y, label}],
 *        bands: [{x0, x1, fill, label}], bandH, now: x, marks: [{x, y, color}],
 *        group, onClick(x), tip(x) -> {header, rows} }
 */
export function dayChart(el, cfg) {
  const W = Math.max(280, el.clientWidth || 600), H = cfg.height || 150;
  const m = { l: 42, r: 14, t: 8, b: 22 + (cfg.bands ? (cfg.bandH || 10) + 4 : 0) };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const all = cfg.series.flatMap(s => s.pts.map(p => p[1])).filter(v => v !== null && v !== undefined);
  const yMin = cfg.yMin ?? 0;
  const yMax = cfg.yMax ?? niceMax(Math.max(...all, ...(cfg.refs || []).map(r => r.y), yMin + 1e-9) * 1.08);
  const X = x => m.l + (x / 1440) * pw;
  const Y = y => m.t + ph - ((y - yMin) / (yMax - yMin || 1)) * ph;
  const fmt = cfg.yFmt || (v => String(+v.toFixed(2)));

  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': cfg.title || 'chart' });
  const grid = svg('g', { class: 'grid' }, root);
  for (let k = 0; k <= 4; k++) {
    const v = yMin + (yMax - yMin) * k / 4, y = Y(v);
    svg('line', { x1: m.l, x2: W - m.r, y1: y, y2: y }, grid);
    svg('text', { x: m.l - 6, y: y + 4, 'text-anchor': 'end' }, root).textContent = fmt(v);
  }
  const ax = svg('g', { class: 'axis' }, root);
  svg('line', { x1: m.l, x2: W - m.r, y1: m.t + ph, y2: m.t + ph }, ax);
  for (let hr = 0; hr <= 24; hr += 3) {
    svg('text', { x: X(hr * 60), y: H - 6, 'text-anchor': hr === 0 ? 'start' : hr === 24 ? 'end' : 'middle' }, root).textContent = `${String(hr).padStart(2, '0')}:00`;
  }
  if (cfg.bands) {
    const by = m.t + ph + 4, bh = cfg.bandH || 10;
    for (const b of cfg.bands) {
      const r = svg('rect', { x: X(b.x0) + 0.5, y: by, width: Math.max(0, X(b.x1) - X(b.x0) - 1), height: bh, fill: b.fill, rx: 2 }, root);
      if (b.label) svg('title', {}, r).textContent = b.label;
    }
  }

  // fill between two series (e.g. saved power)
  if (cfg.between) {
    const a = cfg.series[cfg.between.a].pts, b = cfg.series[cfg.between.b].pts;
    if (a.length > 1) {
      const top = a.map(p => `${X(p[0])},${Y(p[1])}`), bot = b.slice().reverse().map(p => `${X(p[0])},${Y(p[1])}`);
      svg('polygon', { points: [...top, ...bot].join(' '), fill: cfg.between.fill }, root);
    }
  }
  for (const s of cfg.series) {
    if (!s.pts.length) continue;
    const pts = [];
    s.pts.forEach((p, i) => {
      if (s.kind === 'step' || s.kind === 'area') {
        if (i > 0) pts.push([p[0], s.pts[i - 1][1]]);
        pts.push(p);
        if (i === s.pts.length - 1) pts.push([p[0] + (s.stepW || 15), p[1]]);
      } else pts.push(p);
    });
    // a null y (e.g. a sleeping cell has no users) breaks the line instead of drawing a false dip
    let pen = false;
    const d = pts.map(p => {
      if (p[1] === null || p[1] === undefined) { pen = false; return ''; }
      const cmd = `${pen ? 'L' : 'M'}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`; pen = true; return cmd;
    }).join('');
    if (!d) continue;
    if (s.kind === 'area') {
      svg('path', { d: `${d}L${X(pts[pts.length - 1][0])},${Y(yMin)}L${X(pts[0][0])},${Y(yMin)}Z`,
        fill: s.color, opacity: s.ghost ? 0.10 : 0.22 }, root);
    }
    svg('path', { d, fill: 'none', stroke: s.color, 'stroke-width': s.width || 2, 'stroke-linejoin': 'round',
      opacity: s.ghost ? 0.45 : 1, 'stroke-dasharray': s.dash || null }, root);
  }
  for (const r of cfg.refs || []) {
    svg('line', { x1: m.l, x2: W - m.r, y1: Y(r.y), y2: Y(r.y), stroke: css('--ink'), 'stroke-width': 1, 'stroke-dasharray': '4 3', opacity: 0.7 }, root);
    svg('text', { x: W - m.r, y: Y(r.y) - 4, 'text-anchor': 'end', style: `fill:${css('--ink')}` }, root).textContent = r.label;
  }
  for (const mk of cfg.marks || []) {
    svg('circle', { cx: X(mk.x), cy: Y(mk.y), r: 3.5, fill: mk.color, stroke: css('--surface'), 'stroke-width': 1.5 }, root);
  }
  // direct labels at the end of each named series (selective: last point only)
  for (const s of cfg.series.filter(s => s.label && s.pts.length)) {
    const p = s.pts[s.pts.length - 1];
    svg('text', { x: Math.min(X(p[0]) + 6, W - m.r - 2), y: Y(p[1]) - 6, 'text-anchor': X(p[0]) > W - 90 ? 'end' : 'start',
      style: `fill:${css('--ink')};font-weight:600` }, root).textContent = s.label;
  }
  if (cfg.now !== undefined && cfg.now !== null) {
    svg('line', { class: 'now', x1: X(cfg.now), x2: X(cfg.now), y1: m.t, y2: m.t + ph }, root);
  }

  // hover layer: crosshair snaps to the 15-min step
  const xh = svg('line', { class: 'xh', y1: m.t, y2: m.t + ph, visibility: 'hidden' }, root);
  const hit = svg('rect', { x: m.l, y: m.t, width: pw, height: ph + 6, fill: 'transparent', style: cfg.onClick ? 'cursor:pointer' : '' }, root);
  const snap = e => {
    const r = root.getBoundingClientRect();
    const x = ((e.clientX - r.left) * (W / r.width) - m.l) / pw * 1440;
    return Math.max(0, Math.min(1425, Math.round(x / 15) * 15));
  };
  const group = cfg.group || null;
  const draw = x => {
    if (x === null) { xh.setAttribute('visibility', 'hidden'); return; }
    xh.setAttribute('x1', X(x)); xh.setAttribute('x2', X(x)); xh.setAttribute('visibility', 'visible');
  };
  if (group) { if (!groups.has(group)) groups.set(group, new Map()); groups.get(group).set(el, draw); }
  hit.addEventListener('pointermove', e => {
    const x = snap(e);
    group ? syncCrosshair(group, x) : draw(x);
    const t = cfg.tip && cfg.tip(x);
    if (t) showTip(e, t.header, t.rows); else hideTip();
  });
  hit.addEventListener('pointerleave', () => { group ? syncCrosshair(group, null) : draw(null); hideTip(); });
  if (cfg.onClick) hit.addEventListener('click', e => cfg.onClick(snap(e)));
  el.replaceChildren(root);
}

/**
 * Stacked bars, one per step. cfg: { height, steps:[{x, vals:[..]}], colors:[..], names:[..], cur, onClick(i), tip(i) }
 */
export function stepBars(el, cfg) {
  const W = Math.max(280, el.clientWidth || 600), H = cfg.height || 120;
  const m = { l: 42, r: 14, t: 8, b: 22 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const max = niceMax(Math.max(1, ...cfg.steps.map(s => s.vals.reduce((a, b) => a + b, 0))));
  const X = x => m.l + (x / 1440) * pw, bw = Math.max(1, pw / 96 - 2);
  const Y = v => m.t + ph - (v / max) * ph;
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H });
  const grid = svg('g', { class: 'grid' }, root);
  for (let k = 0; k <= 2; k++) {
    const v = max * k / 2;
    svg('line', { x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v) }, grid);
    svg('text', { x: m.l - 6, y: Y(v) + 4, 'text-anchor': 'end' }, root).textContent = +v.toFixed(1);
  }
  for (let hr = 0; hr <= 24; hr += 3)
    svg('text', { x: X(hr * 60), y: H - 6, 'text-anchor': hr === 0 ? 'start' : hr === 24 ? 'end' : 'middle' }, root).textContent = `${String(hr).padStart(2, '0')}:00`;
  cfg.steps.forEach((s, i) => {
    let base = 0;
    const g = svg('g', { style: cfg.onClick ? 'cursor:pointer' : '' }, root);
    s.vals.forEach((v, k) => {
      if (v <= 0) return;
      const y0 = Y(base), y1 = Y(base + v);
      // 2px surface gap between stacked segments; 4px rounding only on the top end
      svg('rect', { x: X(s.x) + 1, y: y1, width: bw, height: Math.max(1, y0 - y1 - (base > 0 ? 2 : 0)), fill: cfg.colors[k],
        rx: Math.min(2, bw / 2), opacity: cfg.cur === i ? 1 : 0.85 }, g);
      base += v;
    });
    if (cfg.cur === i) svg('rect', { x: X(s.x), y: m.t, width: bw + 2, height: ph, fill: 'none', stroke: css('--ink'), 'stroke-width': 1, opacity: 0.6 }, g);
    const hitR = svg('rect', { x: X(s.x), y: m.t, width: Math.max(bw + 2, 6), height: ph, fill: 'transparent' }, g);
    hitR.addEventListener('pointermove', e => { const t = cfg.tip && cfg.tip(i); if (t) showTip(e, t.header, t.rows); });
    hitR.addEventListener('pointerleave', hideTip);
    if (cfg.onClick) hitR.addEventListener('click', () => cfg.onClick(i));
  });
  el.replaceChildren(root);
}

// ── sequential ramp (one hue, dark->light on the dark theme, light->dark on light) ──
function hex2rgb(hx) { const n = parseInt(hx.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; }
export function ramp(t) {
  const a = hex2rgb(css('--ramp-lo')), b = hex2rgb(css('--ramp-hi'));
  const k = Math.max(0, Math.min(1, t));
  return `rgb(${a.map((v, i) => Math.round(v + (b[i] - v) * k)).join(',')})`;
}

/**
 * Heatmap: rows x steps. cfg: { rows:[{key,label}], steps:[{x, cells}], value(cell)->0..100|null(asleep), cur, onRow(key), onCol(i), tip(row, i) }
 */
export function heatmap(el, cfg) {
  const W = Math.max(280, el.clientWidth || 600);
  const rowH = cfg.rowH || 12, m = { l: 74, r: 14, t: 4, b: 22 };
  const H = m.t + m.b + rowH * cfg.rows.length;
  const pw = W - m.l - m.r, X = x => m.l + (x / 1440) * pw, cw = pw / 96;
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H });
  const asleep = css('--asleep');
  cfg.rows.forEach((row, r) => {
    const y = m.t + r * rowH;
    const lbl = svg('text', { x: m.l - 6, y: y + rowH - 3, 'text-anchor': 'end', style: cfg.onRow ? 'cursor:pointer' : '' }, root);
    lbl.textContent = row.label;
    if (cfg.onRow) lbl.addEventListener('click', () => cfg.onRow(row.key));
    cfg.steps.forEach((s, i) => {
      const v = cfg.value(s.cells[row.key]);
      const rect = svg('rect', { x: X(s.x) + 0.5, y: y + 0.5, width: Math.max(0.5, cw - 1), height: rowH - 1,
        fill: v === null ? asleep : ramp(v / 100) }, root);
      rect.addEventListener('pointermove', e => { const t = cfg.tip(row, i); showTip(e, t.header, t.rows); });
      rect.addEventListener('pointerleave', hideTip);
      if (cfg.onCol) rect.addEventListener('click', () => cfg.onCol(i, row.key));
    });
  });
  if (cfg.cur !== undefined && cfg.cur !== null && cfg.steps[cfg.cur]) {
    const x = X(cfg.steps[cfg.cur].x);
    svg('rect', { x, y: m.t, width: cw, height: rowH * cfg.rows.length, fill: 'none', stroke: css('--ink'), 'stroke-width': 1.5 }, root);
  }
  for (let hr = 0; hr <= 24; hr += 3)
    svg('text', { x: X(hr * 60), y: H - 6, 'text-anchor': hr === 0 ? 'start' : hr === 24 ? 'end' : 'middle' }, root).textContent = `${String(hr).padStart(2, '0')}:00`;
  el.replaceChildren(root);
}

/**
 * Stacked areas over the day, one band per series (bottom first), stepped per 15-minute step, with a surface
 * line between bands. cfg: { height, series:[{name, color, pts:[[x,y]]}] (same x in each), lines:[{pts, color,
 * dash, label}] (drawn on top, not stacked), yMax?, yFmt, bands, bandH, now, group, onClick(x), tip(x), mini }
 * mini: a small multiple (no y labels but the top one, hour ticks every 6 h).
 */
export function stackChart(el, cfg) {
  const W = Math.max(cfg.mini ? 120 : 280, el.clientWidth || 600), H = cfg.height || 150;
  const m = cfg.mini ? { l: 4, r: 4, t: 4, b: 4 + (cfg.bands ? (cfg.bandH || 4) + 2 : 0) }
    : { l: 42, r: 14, t: 8, b: 22 + (cfg.bands ? (cfg.bandH || 10) + 4 : 0) };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const xs = (cfg.series[0] || { pts: [] }).pts.map(p => p[0]);
  const tops = xs.map((_, i) => cfg.series.reduce((a, s) => a + (s.pts[i] ? s.pts[i][1] || 0 : 0), 0));
  const yMax = cfg.yMax ?? niceMax(Math.max(1, ...tops, ...(cfg.lines || []).flatMap(l => l.pts.map(p => p[1] || 0))) * 1.08);
  const X = x => m.l + (x / 1440) * pw, Y = y => m.t + ph - (y / yMax) * ph;
  const fmt = cfg.yFmt || (v => String(Math.round(v)));
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': cfg.title || 'stacked chart' });
  if (!cfg.mini) {
    const grid = svg('g', { class: 'grid' }, root);
    for (let k = 0; k <= 4; k++) {
      const v = yMax * k / 4;
      svg('line', { x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v) }, grid);
      svg('text', { x: m.l - 6, y: Y(v) + 4, 'text-anchor': 'end' }, root).textContent = fmt(v);
    }
    for (let hr = 0; hr <= 24; hr += 3)
      svg('text', { x: X(hr * 60), y: H - 6, 'text-anchor': hr === 0 ? 'start' : hr === 24 ? 'end' : 'middle' }, root).textContent = `${String(hr).padStart(2, '0')}:00`;
  } else {
    const grid = svg('g', { class: 'grid' }, root);
    for (const hr of [6, 12, 18]) svg('line', { x1: X(hr * 60), x2: X(hr * 60), y1: m.t, y2: m.t + ph }, grid);
  }
  svg('line', { class: 'baseline', x1: m.l, x2: W - m.r, y1: m.t + ph, y2: m.t + ph, stroke: css('--axis') }, root);
  if (cfg.bands) {
    const by = m.t + ph + (cfg.mini ? 2 : 4), bh = cfg.bandH || (cfg.mini ? 4 : 10);
    for (const b of cfg.bands) {
      const r = svg('rect', { x: X(b.x0), y: by, width: Math.max(0.5, X(b.x1) - X(b.x0)), height: bh, fill: b.fill, rx: 1 }, root);
      if (b.label) svg('title', {}, r).textContent = b.label;
    }
  }
  const surface = css('--surface');
  const base = xs.map(() => 0);
  const stepPath = (lo, hi) => {        // the band between two cumulative curves, stepped per 15 minutes
    const up = [], dn = [];
    xs.forEach((x, i) => { up.push([X(x), Y(hi[i])], [X(x + 15), Y(hi[i])]); dn.push([X(x), Y(lo[i])], [X(x + 15), Y(lo[i])]); });
    return `M${up.map(p => p.map(v => v.toFixed(1)).join(',')).join('L')}L${dn.reverse().map(p => p.map(v => v.toFixed(1)).join(',')).join('L')}Z`;
  };
  for (const s of cfg.series) {
    const lo = base.slice();
    s.pts.forEach((p, i) => { base[i] += p[1] || 0; });
    if (!xs.length) continue;
    svg('path', { d: stepPath(lo, base), fill: s.color, stroke: surface, 'stroke-width': cfg.mini ? 0.75 : 1.5, 'stroke-linejoin': 'round' }, root);
  }
  for (const l of cfg.lines || []) {
    if (!l.pts.length) continue;
    const d = l.pts.map((p, i) => `${i ? 'L' : 'M'}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}L${X(p[0] + 15).toFixed(1)},${Y(p[1]).toFixed(1)}`).join('');
    svg('path', { d, fill: 'none', stroke: l.color, 'stroke-width': l.width || 1.5, 'stroke-dasharray': l.dash || null }, root);
    if (l.label && !cfg.mini) {
      const p = l.pts[l.pts.length - 1];
      svg('text', { x: Math.min(X(p[0] + 15) + 4, W - m.r), y: Y(p[1]) - 5, 'text-anchor': X(p[0]) > W - 140 ? 'end' : 'start',
        style: `fill:${css('--ink')};font-weight:600` }, root).textContent = l.label;
    }
  }
  if (cfg.now !== undefined && cfg.now !== null)
    svg('line', { class: 'now', x1: X(cfg.now + 7.5), x2: X(cfg.now + 7.5), y1: m.t, y2: m.t + ph }, root);
  const xh = svg('line', { class: 'xh', y1: m.t, y2: m.t + ph, visibility: 'hidden' }, root);
  const hit = svg('rect', { x: m.l, y: m.t, width: pw, height: ph + 6, fill: 'transparent', style: cfg.onClick ? 'cursor:pointer' : '' }, root);
  const snap = e => {
    const r = root.getBoundingClientRect();
    const x = ((e.clientX - r.left) * (W / r.width) - m.l) / pw * 1440;
    return Math.max(0, Math.min(1425, Math.floor(x / 15) * 15));
  };
  const draw = x => {
    if (x === null) { xh.setAttribute('visibility', 'hidden'); return; }
    xh.setAttribute('x1', X(x + 7.5)); xh.setAttribute('x2', X(x + 7.5)); xh.setAttribute('visibility', 'visible');
  };
  const group = cfg.group || null;
  if (group) { if (!groups.has(group)) groups.set(group, new Map()); groups.get(group).set(el, draw); }
  hit.addEventListener('pointermove', e => {
    const x = snap(e);
    group ? syncCrosshair(group, x) : draw(x);
    const t = cfg.tip && cfg.tip(x);
    if (t) showTip(e, t.header, t.rows); else hideTip();
  });
  hit.addEventListener('pointerleave', () => { group ? syncCrosshair(group, null) : draw(null); hideTip(); });
  if (cfg.onClick) hit.addEventListener('click', e => cfg.onClick(snap(e)));
  el.replaceChildren(root);
}
