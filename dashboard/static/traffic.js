// The Traffic view (#/traffic): the users rather than the cells. Read top to bottom:
//   1 how many data users the traffic profile asks for, and at what kind of place they are (geo twin)
//   2 which layer carries them over the day: N1 capacity, N12 coverage, or nobody (no service)
//   3 every sector's users on N1 and N12 over the day, as small multiples on one scale
//   4 where users moved in the current step: a layer-to-layer flow and the largest cell-to-cell moves
// Places and moves need a geo twin run; the per-sector and layer charts work on any run that logs users.
import { h, svg, css, hhmm, stackChart, showTip, hideTip } from './charts.js';

// Kinds of place (geo_twin/people.PLACES); road and background fold into one grey "elsewhere" band.
export const PLACE_GROUPS = [
  { key: 'residential', label: 'Homes', color: '--p1' },
  { key: 'downtown', label: 'Downtown', color: '--p2' },
  { key: 'office', label: 'Offices', color: '--p3' },
  { key: 'campus', label: 'Campus', color: '--p4' },
  { key: 'stadium', label: 'Stadium', color: '--p5' },
  { key: 'park', label: 'Park', color: '--p6' },
  { key: 'other', label: 'Roads & elsewhere', color: '--p-other', of: ['road', 'background'] },
];
const fmt0 = v => (v === null || v === undefined ? '–' : String(Math.round(v)));
const signed = v => { const r = Math.round(v); return r > 0 ? `+${r}` : r < 0 ? `−${-r}` : '±0'; };

// A step's data users per place group: the twin's own count when logged (runs from 2026-12-12 on), else the
// logged users' positions matched to the zones of the map (older geo runs).
export function placeCounts(step, geoMeta) {
  const g = step.geo || {};
  let pu = g.place_users;
  if (!pu && g.ues && geoMeta) pu = placesFromXY(g.ues, geoMeta);
  if (!pu) return null;
  return Object.fromEntries(PLACE_GROUPS.map(p => [p.key, (p.of || [p.key]).reduce((a, k) => a + (pu[k] || 0), 0)]));
}
function placesFromXY(u, geo) {
  const out = {};
  const nearRoad = (x, y) => geo.roads.some(r => r.points.slice(1).some(([x2, y2], i) => {
    const [x1, y1] = r.points[i], dx = x2 - x1, dy = y2 - y1, L = dx * dx + dy * dy || 1;
    const t = Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / L));
    return Math.hypot(x - x1 - t * dx, y - y1 - t * dy) < 40;
  }));
  u.x.forEach((x, i) => {
    const y = u.y[i];
    let best = null, bd = Infinity;
    for (const z of geo.zones) { const d = Math.hypot(x - z.x, y - z.y) / z.r; if (d <= 1 && d < bd) { bd = d; best = z.kind; } }
    const k = best || (nearRoad(x, y) ? 'road' : 'background');
    out[k] = (out[k] || 0) + 1;
  });
  return out;
}

// "gNB03/N1/C2" -> {key: "gNB03/C2", layer: "N1"}
const cellOf = name => { const [site, layer, sec] = name.split('/'); return { key: `${site}/${sec}`, layer, site, sec }; };
const shortKey = key => key.replace('gNB0', 'S').replace('gNB', 'S').replace('/', '·');

export function renderTraffic(v, ctx) {
  const { run, cur, go } = ctx;
  const m = run.meta, all = run.steps, done = all.slice(0, cur + 1), s = all[cur];
  const c = n => css(n);
  const intro = h('div', { class: 'card lead' },
    h('h2', {}, 'Where the traffic is, and how it moves', h('span', { class: 'muted', text: hhmm(s.minute) + ' · ' + s.phase })),
    h('p', { class: 'muted', text: 'This page follows the users, not the cells. ① how many users the traffic profile asks for and where they are; '
      + '② which layer carries them; ③ every sector on one scale; ④ who moved between cells in this step and why. '
      + 'The playback bar drives every chart; click a chart to jump to that time.' }));
  const blocks = [intro];
  const draws = [];
  const jump = x => { const i = all.findIndex(st => st.minute === x); if (i >= 0 && i <= all.length - 1) go(i); };

  // ① users by place, with the profile's target
  const counts = done.map(st => placeCounts(st, m.geo));
  const hasPlaces = counts.some(Boolean);
  const target = done.map(st => [st.minute, 200 * st.ue_ratio * ((st.geo || {}).day_level || 1)]);
  const c1 = h('div', { class: 'chart' });
  const nowCard = h('div', { class: 'card' });
  if (hasPlaces) {
    const series = PLACE_GROUPS.map(p => ({ name: p.label, color: c(p.color), pts: done.map((st, i) => [st.minute, counts[i] ? counts[i][p.key] : 0]) }));
    draws.push(() => stackChart(c1, { height: 230, group: 'traffic', series, now: s.minute, onClick: jump, title: 'data users by place',
      lines: [{ pts: target, color: c('--ink'), dash: '4 3', label: 'profile target' }],
      tip: x => { const i = done.findIndex(st => st.minute === x); if (i < 0 || !counts[i]) return null;
        const tot = PLACE_GROUPS.reduce((a, p) => a + counts[i][p.key], 0);
        return { header: `${hhmm(x)} · ${done[i].phase} · ${done[i].ue_ratio}× load`, rows: [
          ...PLACE_GROUPS.slice().reverse().map(p => ({ value: fmt0(counts[i][p.key]), label: p.label, color: c(p.color) })),
          { value: fmt0(tot), label: 'data users in all' }, { value: fmt0(target[i][1]), label: 'profile target (200 × load × day level)' }] }; } }));
    // now vs the step before: one bar per place with the change
    const nowC = counts[counts.length - 1] || {}, prevC = counts.length > 1 ? counts[counts.length - 2] || {} : {};
    const mx = Math.max(1, ...PLACE_GROUPS.map(p => nowC[p.key] || 0));
    nowCard.append(h('h2', {}, `At ${hhmm(s.minute)}`, h('span', { class: 'muted', text: 'data users · change since the step before' })),
      h('div', { class: 'hbars' }, ...PLACE_GROUPS.map(p => {
        const n = nowC[p.key] || 0, d = n - (prevC[p.key] || 0);
        return h('div', { class: 'hbar' }, h('span', { class: 'lbl', text: p.label }),
          h('span', { class: 'track' }, h('i', { style: `width:${(100 * n / mx).toFixed(1)}%;background:${c(p.color)}` })),
          h('span', { class: 'val num', text: fmt0(n) }),
          h('span', { class: `delta num ${d > 0.5 ? 'up' : d < -0.5 ? 'dn' : ''}`, text: counts.length > 1 ? signed(d) : '' }));
      })),
      h('p', { class: 'small muted', text: 'People keep their schedules (home → work → home, outings, a match); the profile sets how many of them are active data users at once.' }));
  } else {
    nowCard.append(h('h2', { text: 'Places' }), h('p', { class: 'muted', text: 'Only geo twin runs know where users are. '
      + 'This run’s backend reports users per cell only, so ① shows the profile target alone and ② – ③ the cells.' }));
    draws.push(() => stackChart(c1, { height: 230, group: 'traffic', series: [], now: s.minute, onClick: jump,
      lines: [{ pts: target, color: c('--ink'), dash: '4 3', label: 'profile target' }] }));
  }
  blocks.push(h('div', { class: 'row2 wide-left' },
    h('div', { class: 'card' }, h('h2', {}, '① How many users, and where they are', h('span', { class: 'muted', text: hasPlaces
      ? 'active data users by kind of place · dashed: what the traffic profile asks for' : 'what the traffic profile asks for' })),
      c1, hasPlaces ? legend(PLACE_GROUPS.map(p => [p.label, c(p.color)])) : null),
    nowCard));

  // ② which layer carries them
  const layer = done.map(st => {
    const cs = Object.values(st.cells || {});
    const n1 = cs.reduce((a, x) => a + (x.n1_active_ues ?? x.n1_ues ?? 0), 0);
    const n12 = cs.reduce((a, x) => a + (x.n12_active_ues ?? x.n12_ues ?? 0), 0);
    // data users a sleep left without service: the logged users with served 0 (else the twin's count of all users)
    const off = !st.geo ? 0 : st.geo.ues ? st.geo.ues.served.filter(x => !x).length : (st.geo.stranded || 0);
    return { n1, n12, off, asleep: st.asleep };
  });
  const hasUsers = layer.some(l => l.n1 + l.n12 > 0);
  const c2 = h('div', { class: 'chart' });
  const LAYERS = [['N1 capacity cells', '--l1', 'n1'], ['N12 coverage cells', '--l2', 'n12'], ['no service (cell asleep)', '--crit', 'off']];
  const sleepBands = done.map(st => ({ x0: st.minute, x1: st.minute + 15, fill: st.asleep ? `color-mix(in srgb, ${c('--asleep-ink')} ${Math.round(25 + 75 * st.asleep / (st.sleepable || 21))}%, transparent)` : 'transparent',
    label: `${hhmm(st.minute)} · ${st.asleep} N1 cells asleep` }));
  if (hasUsers) draws.push(() => stackChart(c2, { height: 190, group: 'traffic', onClick: jump, now: s.minute, title: 'users by layer',
    series: LAYERS.map(([n, col, k]) => ({ name: n, color: c(col), pts: done.map((st, i) => [st.minute, layer[i][k]]) })),
    bands: sleepBands, bandH: 10,
    tip: x => { const i = done.findIndex(st => st.minute === x); if (i < 0) return null; const l = layer[i], t = l.n1 + l.n12 + l.off;
      return { header: `${hhmm(x)} · ${done[i].asleep} of ${done[i].sleepable} N1 cells asleep`, rows: [
        { value: `${fmt0(l.off)}`, label: 'without service', color: c('--crit') },
        { value: `${fmt0(l.n12)} (${fmt0(100 * l.n12 / (t || 1))} %)`, label: 'on N12 coverage', color: c('--l2') },
        { value: `${fmt0(l.n1)} (${fmt0(100 * l.n1 / (t || 1))} %)`, label: 'on N1 capacity', color: c('--l1') }] }; } }));
  blocks.push(h('div', { class: 'card' }, h('h2', {}, '② Which layer carries them', h('span', { class: 'muted',
    text: 'data users per layer · grey strip under the axis: how many N1 cells sleep (darker = more) · when N1 cells sleep their users move up into N12' })),
    hasUsers ? c2 : h('p', { class: 'muted', text: 'This run does not log users per cell.' }),
    hasUsers ? legend([...LAYERS.map(([n, col]) => [n, c(col)]), ['N1 cells asleep (strip)', c('--asleep-ink')]]) : null));

  // ③ small multiples: one per sector, N1 + N12 users on a common scale
  if (hasUsers) {
    const keys = m.cell_keys;
    const val = (st, key, l) => { const x = (st.cells || {})[key] || {}; return x[`${l}_active_ues`] ?? x[`${l}_ues`] ?? 0; };
    const yMax = Math.max(1, ...done.flatMap(st => keys.map(k => val(st, k, 'n1') + val(st, k, 'n12'))));
    const grid = h('div', { class: 'multiples' });
    for (const key of keys) {
      const el = h('div', { class: 'chart' });
      const now = (s.cells || {})[key] || {};
      const cell = h('div', { class: 'mult' + (now.asleep ? ' asleep' : ''), title: `${key}: open the cell page`,
        onclick: () => { location.hash = `#/cell/${encodeURIComponent(key)}`; } },
        h('div', { class: 'mh' }, h('b', { text: shortKey(key) }), h('span', { class: 'num muted',
          text: `${fmt0(val(s, key, 'n1'))} + ${fmt0(val(s, key, 'n12'))}${now.asleep ? ' · N1 zz' : ''}` })), el);
      grid.appendChild(cell);
      draws.push(() => stackChart(el, { height: 64, mini: true, group: 'traffic', yMax: yMax * 1.05, now: s.minute,
        series: [{ name: 'N1', color: c('--l1'), pts: done.map(st => [st.minute, val(st, key, 'n1')]) },
                 { name: 'N12', color: c('--l2'), pts: done.map(st => [st.minute, val(st, key, 'n12')]) }],
        bands: done.map(st => ({ x0: st.minute, x1: st.minute + 15, fill: ((st.cells || {})[key] || {}).asleep ? c('--asleep-ink') : 'transparent' })), bandH: 4,
        tip: x => { const st = done.find(q => q.minute === x); if (!st) return null; const cc = (st.cells || {})[key] || {};
          return { header: `${key} · ${hhmm(x)}`, rows: [
            { value: cc.asleep ? 'asleep' : fmt0(val(st, key, 'n1')), label: 'users on N1', color: c('--l1') },
            { value: fmt0(val(st, key, 'n12')), label: 'users on N12', color: c('--l2') },
            { value: `${fmt0(cc.n1_prb)} % / ${fmt0(cc.n12_prb)} %`, label: 'PRB load N1 / N12' }] }; } }));
    }
    blocks.push(h('div', { class: 'card' }, h('h2', {}, '③ Every sector, on one scale', h('span', { class: 'muted',
      text: `data users on N1 (dark) and N12 (light) per sector over the day · same y-axis everywhere (0–${fmt0(yMax)}) · dark strip: N1 asleep · S03·C2 = site gNB03, sector C2 · click a sector for its page` })),
      grid));
  }

  // ④ where users moved this step
  blocks.push(movesCard(s, m, c));
  v.replaceChildren(...blocks);
  requestAnimationFrame(() => draws.forEach(f => f()));
}

function legend(items) {
  return h('div', { class: 'legend' }, ...items.map(([n, col]) => h('span', { class: 'bin' }, h('i', { class: 'sw', style: `background:${col}` }), n)));
}

// ④ A step's handovers: a two-column flow between layers (N1 / N12 before → N1 / N12 / lost after), and the
// largest cell-to-cell moves with their cause.
function movesCard(s, m, c) {
  const card = h('div', { class: 'card' });
  const g = s.geo || {};
  card.appendChild(h('h2', {}, `④ Who moved between cells at ${hhmm(s.minute)}`, h('span', { class: 'muted',
    text: 'handovers in this 15-minute step (three snapshots, 5 min apart) · forced: the user’s cell was put to sleep' })));
  if (!g.flows) {
    card.appendChild(h('p', { class: 'muted', text: s.geo
      ? 'This run was logged before handover flows were recorded (2026-12-12). Launch a new geo twin run to see them.'
      : 'Only geo twin runs model handovers. Launch “Full harness · geo twin weekday” from Runs & launch.' }));
    return card;
  }
  const flows = Object.entries(g.flows).map(([k, [n, forced]]) => {
    const [a, b] = k.split('>'); const A = cellOf(a), B = b === '-' ? null : cellOf(b);
    const kind = !B ? 'lost' : forced ? 'forced' : 'mobility';
    const where = !B ? 'link lost' : A.key === B.key ? 'same sector, other layer' : A.site === B.site ? 'same site, other sector' : 'neighbour site';
    return { a: A, b: B, n, forced, kind, where };
  });
  const total = flows.reduce((x, f) => x + f.n, 0);
  const nForced = flows.reduce((x, f) => x + f.forced, 0), nLost = flows.filter(f => !f.b).reduce((x, f) => x + f.n, 0);
  const asleepNow = new Set(Object.entries(s.cells || {}).filter(([, x]) => x.asleep).map(([k]) => k));
  card.appendChild(h('div', { class: 'tiles compact' },
    h('div', { class: 'tile' }, h('div', { class: 'lbl', text: 'Moves this step' }), h('div', { class: 'val', text: String(total) })),
    h('div', { class: 'tile' }, h('div', { class: 'lbl', text: 'Forced by a sleep' }), h('div', { class: 'val', text: String(nForced) }), h('div', { class: 'sub', text: s.approved.length ? `${s.approved.length} cell switch(es) this step` : 'no switch this step' })),
    h('div', { class: 'tile' }, h('div', { class: 'lbl', text: 'Mobility (people walking, driving)' }), h('div', { class: 'val', text: String(total - nForced - nLost) })),
    h('div', { class: 'tile' }, h('div', { class: 'lbl', text: 'Lost the link' }), h('div', { class: 'val', text: String(nLost) }), h('div', { class: 'sub', text: `${g.stranded ?? 0} users stranded by a sleep` }))));
  if (!total) { card.appendChild(h('p', { class: 'muted', text: 'Nobody changed cell in this step.' })); return card; }
  const row = h('div', { class: 'row2 wide-right' });
  row.appendChild(layerSankey(flows, c));
  // largest moves
  const top = flows.slice().sort((x, y) => y.n - x.n).slice(0, 10);
  const mx = Math.max(...top.map(f => f.n));
  const KC = { forced: '--warn', mobility: '--l1', lost: '--crit' };
  row.appendChild(h('div', {}, h('div', { class: 'small muted', text: 'Largest cell-to-cell moves' }),
    h('div', { class: 'hbars moves' }, ...top.map(f => h('div', { class: 'hbar' },
      h('span', { class: 'lbl' }, h('b', { text: `${shortKey(f.a.key)} ${f.a.layer}` }), ' → ', h('b', { text: f.b ? `${shortKey(f.b.key)} ${f.b.layer}` : 'no service' }),
        asleepNow.has(f.a.key) && f.a.layer === 'N1' ? h('span', { class: 'chip', text: 'zz' }) : null),
      h('span', { class: 'track' }, h('i', { style: `width:${(100 * f.n / mx).toFixed(1)}%;background:${c(KC[f.kind])}` })),
      h('span', { class: 'val num', text: String(f.n) }),
      h('span', { class: 'why small muted', text: `${f.kind === 'forced' ? 'forced · ' : f.kind === 'lost' ? '' : ''}${f.where}` })))),
    legend([['mobility', c('--l1')], ['forced by a sleep', c('--warn')], ['link lost', c('--crit')]])));
  card.appendChild(row);
  return card;
}

// Layer-to-layer flow: left N1 / N12 (where users were), right N1 / N12 / no service (where they went).
function layerSankey(flows, c) {
  const L = ['N1', 'N12'], R = ['N1', 'N12', 'lost'];
  const RL = { N1: 'N1 capacity', N12: 'N12 coverage', lost: 'no service' };
  const agg = {};
  for (const f of flows) {
    const k = `${f.a.layer}>${f.b ? f.b.layer : 'lost'}`;
    agg[k] = agg[k] || { n: 0, forced: 0 }; agg[k].n += f.n; agg[k].forced += f.forced;
  }
  const W = 460, H = 240, nodeW = 14, pad = 14, top = 22;
  const tot = flows.reduce((x, f) => x + f.n, 0) || 1;
  const scale = (H - top - 8 - pad * 2) / tot;
  const sumL = k => R.reduce((x, r) => x + ((agg[`${k}>${r}`] || {}).n || 0), 0);
  const sumR = k => L.reduce((x, l) => x + ((agg[`${l}>${k}`] || {}).n || 0), 0);
  const pos = (keys, sum) => { let y = top; return Object.fromEntries(keys.map(k => { const hgt = Math.max(2, sum(k) * scale); const p = { y, h: hgt, off: 0 }; y += hgt + pad; return [k, p]; })); };
  const pl = pos(L, sumL), pr = pos(R, sumR);
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': 'handovers between layers' });
  const xL = 120, xR = W - 130 - nodeW;
  svg('text', { x: xL + nodeW / 2, y: 12, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = 'was on';
  svg('text', { x: xR + nodeW / 2, y: 12, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = 'moved to';
  const col = { N1: c('--l1'), N12: c('--l2'), lost: c('--crit') };
  for (const l of L) for (const r of R) {
    const a = agg[`${l}>${r}`]; if (!a || !a.n) continue;
    // split each link into its forced part (warn) and the rest
    for (const [part, n] of [['forced', a.forced], ['mob', a.n - a.forced]]) {
      if (!n) continue;
      const hgt = n * scale, y0 = pl[l].y + pl[l].off, y1 = pr[r].y + pr[r].off;
      pl[l].off += hgt; pr[r].off += hgt;
      const x0 = xL + nodeW, x1 = xR, mx = (x0 + x1) / 2;
      const p = svg('path', { d: `M${x0},${y0}C${mx},${y0} ${mx},${y1} ${x1},${y1}L${x1},${y1 + hgt}C${mx},${y1 + hgt} ${mx},${y0 + hgt} ${x0},${y0 + hgt}Z`,
        fill: part === 'forced' ? c('--warn') : r === 'lost' ? c('--crit') : col[l], opacity: 0.45, stroke: c('--surface'), 'stroke-width': 1 }, root);
      p.addEventListener('pointermove', e => showTip(e, `${RL[l]} → ${RL[r]}`, [{ value: String(n), label: part === 'forced' ? 'forced by a sleeping cell' : r === 'lost' ? 'lost the link' : 'moved (mobility)' }]));
      p.addEventListener('pointerleave', hideTip);
    }
  }
  const node = (x, k, p, side, n) => {
    svg('rect', { x, y: p.y, width: nodeW, height: p.h, rx: 2, fill: col[k] }, root);
    const t = svg('text', { x: side === 'L' ? x - 6 : x + nodeW + 6, y: p.y + p.h / 2 + 4, 'text-anchor': side === 'L' ? 'end' : 'start', class: 'node-lbl' }, root);
    t.textContent = `${RL[k]} ${n}`;
  };
  L.forEach(k => node(xL, k, pl[k], 'L', sumL(k)));
  R.forEach(k => node(xR, k, pr[k], 'R', sumR(k)));
  return h('div', {}, h('div', { class: 'small muted', text: 'Between layers (amber part: forced by a sleep)' }), root);
}
