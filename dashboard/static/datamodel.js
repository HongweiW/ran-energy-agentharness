// "How the data is made" (#/data): an explainer of the simulation under the harness, drawn from the files the
// geo twin itself reads (GET /api/datamodel, dashboard/datamodel.py): the map, the people over a day, who is a
// data user, the coverage, cell choice and handovers, the link and the scheduler, the 15-minute reports and the
// calibration to VIAVI; then the other backends in one table. Static: it does not follow the playback bar.
import { h, svg, css, hhmm, stackChart, dayChart, ramp, showTip, hideTip } from './charts.js';
import { PLACE_GROUPS } from './traffic.js';

let DM = null, DM_ERR = '';
const UI = { day: 0, profile: 'weekday' };
const groupOf = place => (PLACE_GROUPS.find(p => (p.of || [p.key]).includes(place)) || PLACE_GROUPS[PLACE_GROUPS.length - 1]);

export async function renderDataModel(v, api) {
  if (!DM && !DM_ERR) {
    v.replaceChildren(h('div', { class: 'card howto' }, h('h2', { text: 'Loading the simulation’s world…' }),
      h('p', { class: 'muted', text: 'The server builds the coverage maps and three days of people once (a few seconds).' })));
    try { DM = await api('/api/datamodel'); } catch (e) { DM_ERR = e.message; }
  }
  if (DM_ERR) { v.replaceChildren(h('div', { class: 'card err', text: `Cannot load /api/datamodel: ${DM_ERR}` })); return; }
  draw(v);
}

const tag = (kind) => h('span', { class: `src ${kind}`, text: { viavi: 'from VIAVI', gpp: '3GPP model', assumed: 'assumed', fitted: 'fitted to VIAVI' }[kind] });
const sec = (id, n, title, ...kids) => h('section', { class: 'card ex', id: `ex-${id}` }, h('h2', {}, h('span', { class: 'exn', text: n }), title), ...kids);
const p = (...kids) => h('p', {}, ...kids);
const b = t => h('b', { text: t });

function draw(v) {
  const d = DM, c = n => css(n), draws = [];
  const out = [];

  // 0 the big picture
  const steps = [
    ['map', 'World', 'sites, sectors, zones, roads', 'assumed'],
    ['people', 'People', '3000 people with daily schedules', 'assumed'],
    ['activity', 'Activity', 'who is an active data user now', 'viavi'],
    ['radio', 'Radio', 'signal from every cell at every spot', 'gpp'],
    ['select', 'Cell choice', 'N1, N12 or no service; handovers', 'viavi'],
    ['link', 'Link & scheduler', 'SINR → CQI → Mbit/s, PRB load', 'fitted'],
    ['reports', 'Reports', 'VIAVI-shaped KPI tables every 15 min', 'viavi'],
  ];
  out.push(h('div', { class: 'card lead' },
    h('h2', { text: 'How the data is made' }),
    p('The agents never see a real radio network in the demo. Every 15 minutes a ', b('backend'), ' produces the KPI tables a network would report '
      + '(one row per active user, one per cell), the harness reads them, decides which capacity cells to sleep, and the backend applies the decision to the next step. '
      + 'This page explains the most detailed backend, the ', b('geo twin'), ' (geo_twin/): a small model city in which users are people who go places, '
      + 'their signal comes from where they stand, and a sleeping cell’s users move where their signal takes them. The other backends are compared at the end.'),
    h('div', { class: 'pipe' }, ...steps.flatMap(([id, t, sub, src], i) => [
      h('a', { class: 'pstep', href: `#/data`, onclick: e => { e.preventDefault(); document.getElementById(`ex-${id}`).scrollIntoView({ behavior: 'smooth' }); } },
        h('span', { class: 'exn', text: String(i + 1) }), h('b', { text: t }), h('span', { class: 'small muted', text: sub }), tag(src)),
      i < steps.length - 1 ? h('span', { class: 'arrow', text: '→' }) : null])),
    h('p', { class: 'small muted' }, 'Tags: ', tag('viavi'), ' copied from the VIAVI AI RSG scenario so both agree · ', tag('gpp'), ' a standard 3GPP model (TR 38.901, TS 38.214) · ',
      tag('assumed'), ' not in the VIAVI config, a typical urban value until an operator’s data replaces it · ', tag('fitted'), ' one knob tuned so the twin’s throughput matches VIAVI’s. '
      + 'Every number below is read from the geotwin scenario (geoTwin: geotwin/configs/viavi_7site.yaml over geotwin/defaults.yaml) and geo_twin/calibration.json, the files the simulation uses.')));

  // 1 the map
  const mapEl = worldMap(d, c);
  out.push(sec('map', '1', 'The world: a 2.4 km × 2.4 km model city',
    h('div', { class: 'row2 wide-right' }, mapEl, h('div', {},
      p(b(`${d.sites.length} sites`), ` on a hexagon ${Math.round(Math.hypot(d.sites[1].x - d.sites[0].x, d.sites[1].y - d.sites[0].y))} m apart, each with 3 sectors (azimuth 0°, 120°, 240°). `
        + 'Every sector has two cells on the same mast:'),
      h('ul', {},
        h('li', {}, b('N1'), ` · ${d.bands.N1.freq_ghz} GHz capacity cell, ${d.bands.N1.n_prb} PRB (20 MHz). The agent may put it to `, b('sleep'), '.'),
        h('li', {}, b('N12'), ` · ${d.bands.N12.freq_ghz} GHz coverage cell, same size, `, b('always on'), '. Lower frequency: reaches farther and deeper indoors.')),
      p('That gives the same 42 cells, names and cell ids as the VIAVI scenario. ', tag('viavi'), ' for bands, power (', `${d.bands.N1.power_dbm} dBm`, ') and azimuths; ',
        tag('assumed'), ` for the site positions, mast height ${d.antenna.height_m} m and antenna gain ${d.antenna.gain_dbi} dBi (VIAVI has no site map).`),
      p('Coloured circles are ', b('places'), ': where people live, work, study, watch a match or walk. Grey lines are the two main roads (drivers and commuters).'),
      zoneTable(d, c)))));

  // 2 people over the day
  const dayBtns = h('div', { class: 'seg' }, ...d.days.map((dy, i) => h('button', { class: `btn${i === UI.day ? ' on' : ''}`, text: dy.label,
    onclick: () => { UI.day = i; draw(v); } })));
  const dy = d.days[UI.day];
  const pc = h('div', { class: 'chart' });
  const grouped = dy.present.map(row => Object.fromEntries(PLACE_GROUPS.map(g => [g.key, (g.of || [g.key]).reduce((a, k) => a + (row[d.places.indexOf(k)] || 0), 0)])));
  draws.push(() => stackChart(pc, { height: 230, title: 'people by place',
    series: PLACE_GROUPS.map(g => ({ name: g.label, color: c(g.color), pts: grouped.map((r, i) => [i * 15, r[g.key]]) })),
    tip: x => { const r = grouped[x / 15]; return r && { header: `${hhmm(x)} · ${dy.label}`, rows: [...PLACE_GROUPS.slice().reverse().map(g => ({ value: String(r[g.key]), label: g.label, color: c(g.color) })),
      { value: String(PLACE_GROUPS.reduce((a, g) => a + r[g.key], 0)), label: 'people in the area' }] }; } }));
  const KIND_TXT = { commuter: 'home → office, downtown or campus → sometimes downtown in the evening → home', at_home: 'at home, with outings to downtown or the park',
    student: 'home → campus → home or downtown', inbound: 'lives outside the map: drives in for office hours only', visitor: 'downtown in the day and the evening', driver: 'only on the roads, crossing the area' };
  out.push(sec('people', '2', 'People: who is where, minute by minute',
    p(`The twin draws ${d.population.size} people once per day. Each gets a `, b('kind'), ', a home, a workplace, a phone and a building (how much its walls block), and a ',
      b('schedule'), ': stay at home until ~08:00, travel (on foot under 600 m, else by car or transit), stay at work, maybe go downtown, travel home. '
      + 'Nobody is told “be in cell 5”: the load of a cell is simply the people standing in its coverage. ', tag('assumed')),
    h('div', { class: 'row2 wide-left' },
      h('div', {}, dayBtns, pc, legendRow(PLACE_GROUPS.map(g => [g.label, c(g.color)])),
        p(h('span', { class: 'small muted', text: `${dy.label}: ${dy.daytype}, data activity level ${dy.level.toFixed(2)}×${dy.events.length ? `, event: ${dy.events.join(', ')}` : ''}. `
          + 'Weekdays empty the homes into the offices by 09:00; Saturdays have later outings and almost no commute; every other Saturday a match fills the stadium 18:30–21:15.' }))),
      h('table', { class: 'tbl' }, h('tr', {}, h('th', { text: 'Kind' }), h('th', { text: 'Share' }), h('th', { text: 'A weekday' })),
        ...Object.entries(d.population.kinds).map(([k, x]) => h('tr', {}, h('td', { text: k.replace('_', ' ') }), h('td', { class: 'num', text: `${Math.round(100 * x.share)} %` }), h('td', { class: 'small', text: KIND_TXT[k] || '' })))))));

  // 3 who is an active data user
  const prof = d.profiles.find(x => x.id === UI.profile) || d.profiles[0];
  const profBtns = h('div', { class: 'seg' }, ...d.profiles.map(x => h('button', { class: `btn${x.id === prof.id ? ' on' : ''}`, text: x.name, onclick: () => { UI.profile = x.id; draw(v); } })));
  const prc = h('div', { class: 'chart' });
  const perData = d.services.data.active_at_ratio_1;
  const ptsP = []; prof.phases.forEach(ph => { for (let x = ph.start_hour * 60; x < (ph.start_hour + ph.duration_hours) * 60; x += 15) ptsP.push([x, perData * ph.ue_ratio]); });
  draws.push(() => dayChart(prc, { height: 170, title: 'active data users', yFmt: v => v.toFixed(0),
    series: [{ name: 'target', color: c('--s1'), pts: ptsP, kind: 'step' }],
    bands: prof.phases.map((ph, i) => ({ x0: ph.start_hour * 60, x1: (ph.start_hour + ph.duration_hours) * 60, fill: c(i % 2 ? '--tier-sh' : '--tier-off'), label: `${ph.name} · ${ph.ue_ratio}×` })),
    tip: x => { const q = ptsP.find(r => r[0] === x); const ph = prof.phases.find(r => x >= r.start_hour * 60 && x < (r.start_hour + r.duration_hours) * 60);
      return q && { header: `${hhmm(x)} · ${ph ? ph.name : ''}`, rows: [{ value: String(Math.round(q[1])), label: `active data users (${ph ? ph.ue_ratio : ''}× load)`, color: c('--s1') }] }; } }));
  const prop = d.services.propensity || {};
  const pmx = Math.max(...Object.values(prop));
  out.push(sec('activity', '3', 'Activity: how many are using data right now',
    p('Being in the area is not the same as loading the network. The ', b('traffic profile'), ` sets how many people are `, b('active data users'), ' at once: ',
      b(`${perData} × load ratio × the day’s level`), ` (${perData} at ratio 1.0, each wanting ${d.services.data.target_mbps} Mbit/s, exactly as the VIAVI scenario). `, tag('viavi')),
    p('Which people those are comes from the twin: each person has data ', b('sessions'), ' that switch on and off (about 10 minutes on, 10 off, some long video sessions), '
      + 'and some places make people more likely to be busy than others (below). So when the profile goes from 1.0× to 2.0× at 18:00, the extra users appear where people are at 18:00: at home and downtown, not in the offices.'),
    h('div', { class: 'row2 wide-left' },
      h('div', {}, profBtns, prc, h('p', { class: 'small muted', text: `${prof.name}: ${prof.description || ''} Grey bands: the profile’s phases.` })),
      h('div', {}, h('div', { class: 'small muted', text: 'How likely someone is to be an active data user, by place (relative)' }),
        h('div', { class: 'hbars' }, ...Object.entries(prop).map(([k, x]) => h('div', { class: 'hbar' }, h('span', { class: 'lbl', text: groupOf(k).key === 'other' ? (k === 'road' ? 'Road' : 'Elsewhere') : groupOf(k).label }),
          h('span', { class: 'track' }, h('i', { style: `width:${(100 * x / pmx).toFixed(0)}%;background:${c(groupOf(k).color)}` })), h('span', { class: 'val num', text: `${x}×` })))),
        p(h('span', { class: 'small muted', text: `Besides data users, connected users include voice calls (${d.services.voice.per_data_user} per data user) and light users such as messaging (${d.services.light.per_data_user} per data user): they count as connected and use a few PRBs, but the throughput KPI is about the data users.` }))))));

  // 4 radio coverage
  const covN1 = coverageMap(d, 'N1', c), covN12 = coverageMap(d, 'N12', c);
  out.push(sec('radio', '4', 'Radio: how strong each cell is at every spot',
    p('Once per world the twin computes, on a 10 m grid, the signal every cell delivers outdoors: ', b('path loss'), ' (3GPP urban-macro model, TR 38.901), ',
      b('shadowing'), ' (buildings and terrain as a random field correlated over 50 m), and the ', b('sector antenna pattern'), '. ', tag('gpp'), ' The maps show the strongest cell of each layer (RSRP, outdoors):'),
    h('div', { class: 'row2' }, covN1, covN12),
    covLegend(d, c),
    h('div', { class: 'row2' },
      p('A user’s received power is a lookup on this map, minus ', b('building-entry loss'), ' when indoors (most people are), plus a fast-fading draw per report. '
        + 'Walls cost more at 2.1 GHz than at 700 MHz, so a user deep inside a concrete building may only reach N12: that is why an N1 cell’s users do not all fit on its neighbours.'),
      h('table', { class: 'tbl' }, h('tr', {}, h('th', { text: 'Building-entry loss' }), h('th', { text: 'Standard glass' }), h('th', { text: 'Coated glass, concrete' })),
        ...d.o2i.map(o => h('tr', {}, h('td', { text: `${o.band} · ${o.freq_ghz} GHz` }), h('td', { class: 'num', text: `${o.low} dB` }), h('td', { class: 'num', text: `${o.high} dB` }))),
        h('tr', {}, h('td', { class: 'small muted', colspan: 3, text: `+0.5 dB per metre inside · ${Math.round(100 * d.radio.o2i_high_loss_share)} % of buildings are the high-loss kind (assumed)` }))))));

  // 5 cell choice and handovers
  const sel = d.selection;
  out.push(sec('select', '5', 'Cell choice: N1, N12, or no service, and what a sleep does',
    h('div', { class: 'row2' },
      h('div', {}, p('Every snapshot, each connected user picks a cell with the rules a real network uses (thresholds ', tag('viavi'), ' or ', tag('assumed'), '):'),
        h('ol', { class: 'rules' },
          h('li', {}, b('N1 capacity'), ` if its best awake N1 cell is at least ${sel.n1_enter_rsrp_dbm} dBm (A4 event);`),
          h('li', {}, b('else N12 coverage'), ` if its best N12 cell is at least ${sel.min_rsrp_dbm.N12} dBm;`),
          h('li', {}, b('else N1'), ` down to ${sel.min_rsrp_dbm.N1} dBm (a phone without 700 MHz, ${Math.round(100 * (d.devices.find(x => x.name === 'no_700') || { share: 0 }).share)} % of phones, has only this);`),
          h('li', {}, b('else no service'), '.')),
        p('A user already connected ', b('keeps its cell'), ` unless another is ${sel.a3_offset_db + sel.hysteresis_db} dB stronger (A3 offset + hysteresis), and stays on N1 down to ${sel.n1_leave_rsrp_dbm} dBm (A2). `
          + 'A user on another cell than last snapshot made a ', b('handover'), `; one that lands below ${sel.ho_fail_sinr_db} dB SINR failed it; one that had service and now has none lost the link.`)),
      h('div', {}, sleepDiagram(c),
        p('When the agent ', b('sleeps an N1 cell'), ', nothing is moved by a fixed percentage: each of its users re-runs the rules above. Most land on their ', b('own sector’s N12'),
          ', some on a ', b('neighbour’s N1'), ' (if strong enough), and a few deep-indoor users with only weak signals end up with ', b('no service'),
          '. Those stay in the reports as 0 Mbit/s on the sleeping cell, so the harm shows up in the sector that caused it. The sleep also removes that cell’s interference, which helps its neighbours.'),
        p(h('a', { href: '#/traffic', text: 'See it happen in a run: Traffic → ④ Who moved between cells' }))))));

  // 6 link and scheduler
  const cq = h('div', { class: 'chart' });
  draws.push(() => cqiChart(cq, d, c));
  out.push(sec('link', '6', 'Link and scheduler: from signal to Mbit/s and PRB load',
    h('div', { class: 'row2' },
      h('div', {}, p(b('SINR'), ' is the serving cell’s signal against the same-band cells, each weighted by how busy it is (iterated until loads and interference agree), plus noise. '
        + 'SINR picks a ', b('CQI'), ' (TS 38.214 table), CQI gives a spectral efficiency, and two-antenna phones above ', `${d.radio.rank2_sinr_db} dB use two layers. `, tag('gpp')),
        cq, h('p', { class: 'small muted', text: `Bits per second per hertz for each CQI step. The twin multiplies it by se_scale = ${(d.calibration || {}).se_scale ?? d.radio.se_scale}, `
          + 'fitted so the all-awake throughput matches VIAVI (VIAVI’s Shannon link model gets more out of a given SINR than the CQI table).' })),
      h('div', {}, p('Each cell shares its time between its users ', b('proportional-fair'), ': voice and light users first (they need little), then equal time for every data user. '
        + `A user who needs less than its share to reach ${d.services.data.target_mbps} Mbit/s leaves the rest to the others; nobody gets more than the target. `),
        pfExample(c),
        p(b('PRB load'), ' is the share of the cell’s time that was used. A cell with users at poor CQI fills up with few users; that is what the harness’s ',
          b('throughput per user'), ' and ', b('PRB load'), ' KPIs then show.')))));

  // 7 reports
  out.push(sec('reports', '7', 'Reports: what the harness reads every 15 minutes',
    h('div', { class: 'row2' },
      h('div', {}, reportTimeline(d, c),
        p(`A 15-minute step evaluates the network at ${d.radio.report_samples} snapshots, 5 minutes apart, each against the one before (so handovers are counted). `
          + 'Like real counters, ', b('gauges'), ' (PRB load, users, CQI) are the mean of the snapshots, ', b('events'), ' (handovers, link failures) their sum, and a user’s throughput its mean over the snapshots it was active.')),
      h('div', {}, p('The output has the exact shape of the VIAVI AI RSG tables, so the harness code is the same on every backend:'),
        h('table', { class: 'tbl' },
          h('tr', {}, h('th', { text: 'Table' }), h('th', { text: 'One row per' }), h('th', { text: 'Columns the harness uses' })),
          h('tr', {}, h('td', { text: 'UEReports' }), h('td', { text: 'active data user' }), h('td', { class: 'small', text: 'DRB.UEThpDl (Mbit/s), serving cell' })),
          h('tr', {}, h('td', { text: 'CellReports' }), h('td', { text: 'cell (42)' }), h('td', { class: 'small', text: 'RRU.PrbTotDl, RRC.ConnMean, DRB.MeanActiveUeDl, energy-saving state' })),
          h('tr', {}, h('td', { text: 'Geo.* extras' }), h('td', { text: 'user / cell' }), h('td', { class: 'small', text: 'CQI, SINR, RSRP, position, indoor, place; handovers in/out, link failures, users without service' }))),
        p(h('span', { class: 'small muted', text: 'The dashboard reads the Geo.* extras for the Traffic page and the cell pages; the agents see only what a network would report.' }))))));

  // 8 calibration
  const cal = d.calibration;
  if (cal) {
    const ce = h('div', { class: 'chart' });
    draws.push(() => calChart(ce, cal, c));
    out.push(sec('cal', '8', 'Calibration: does it behave like VIAVI?',
      h('div', { class: 'row2 wide-left' }, ce,
        h('div', {}, p('One knob, the spectral-efficiency scale, is fitted so that with every cell awake the twin’s ', b('throughput per user'), ' matches the VIAVI simulator at the five traffic levels it was run at. ', tag('fitted')),
          p('The ', b('sleep response'), ' was not fitted, and is the real test: over ', b(String(cal.sleeping_sets.length)), ' sets of sleeping cells VIAVI logged, the twin’s throughput drop differs from VIAVI’s by ',
            b(`${cal.sleep_mae} Mbit/s`), ' on average.'),
          p(h('span', { class: 'small muted', text: 'On purpose the twin differs where VIAVI is unrealistic: its N1 layer carries about two thirds of users (VIAVI’s a fifth), CQI varies from user to user, people move, and days differ. Re-run with: python -m geo_twin.calibrate' }))))));
  }

  // 9 the other backends
  const BK = [
    ['Geo twin (this page)', 'mock_geo', 'People on a map, 3GPP radio, cell selection and a scheduler, calibrated to VIAVI', 'everything: throughput, PRB, users, CQI, handovers', 'Users and channels that differ; sleeps that move users by signal'],
    ['VIAVI mock (calibrated)', 'mock', 'A fit to logged VIAVI runs: throughput by traffic level and number of cells asleep; users spread over cells by fixed factors', 'throughput, PRB, users per cell', 'Fast, reproduces the published numbers'],
    ['VIAVI AI RSG', 'viavi', 'VIAVI’s commercial RAN simulator (system-level, Shannon link model) on the lab host', 'everything VIAVI reports', 'The reference the mocks are calibrated to'],
    ['oCUDU live', 'ocudu', 'A real 5G DU (12 cells) with test UEs; the geo twin can set how many users each cell has', 'throughput and PRB from the DU; DU CPU power measured', 'Real software stack and real CPU power'],
    ['oCUDU offline fake', 'ocudu_fake', 'oCUDU’s 12-cell topology without a DU', 'synthetic', 'Testing the oCUDU path without hardware'],
  ];
  out.push(sec('backends', '9', 'The other backends, and what is measured vs modelled',
    h('table', { class: 'tbl wide' }, h('tr', {}, h('th', { text: 'Backend' }), h('th', { text: 'What generates the data' }), h('th', { text: 'Reported' }), h('th', { text: 'Good for' })),
      ...BK.map(r => h('tr', {}, h('td', {}, b(r[0]), h('div', { class: 'small muted', text: r[1] })), h('td', { class: 'small', text: r[2] }), h('td', { class: 'small', text: r[3] }), h('td', { class: 'small', text: r[4] })))),
    p(b('RAN power is modelled on every backend'), ' (EARTH macro-cell model: 130 W idle + 94 W at full load per cell, 75 W asleep), so the energy saved is “cells asleep × 55 W” per step. '
      + 'Only oCUDU measures a power, and it is the DU server’s CPU, never drawn on the same axis.')));

  v.replaceChildren(h('div', { class: 'explainer' }, ...out));
  requestAnimationFrame(() => draws.forEach(f => f()));
}

function legendRow(items) {
  return h('div', { class: 'legend' }, ...items.map(([n, col]) => h('span', { class: 'bin' }, h('i', { class: 'sw', style: `background:${col}` }), n)));
}

function bounds(d) {
  const xs = [...d.sites.flatMap(s => [s.x - 300, s.x + 300]), ...d.zones.flatMap(z => [z.x - z.r, z.x + z.r])];
  const ys = [...d.sites.flatMap(s => [s.y - 300, s.y + 300]), ...d.zones.flatMap(z => [z.y - z.r, z.y + z.r])];
  return { x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys) };
}

function worldMap(d, c) {
  const B = bounds(d), K = 0.25;
  const sx = x => (x - B.x0) * K, sy = y => (B.y1 - y) * K;
  const root = svg('svg', { viewBox: `0 0 ${(B.x1 - B.x0) * K} ${(B.y1 - B.y0) * K}`, class: 'worldmap', role: 'img', 'aria-label': 'map of the model city' });
  for (const z of d.zones) {
    const g = groupOf(z.kind);
    svg('circle', { cx: sx(z.x), cy: sy(z.y), r: z.r * K, fill: c(g.color), opacity: 0.28, stroke: c(g.color), 'stroke-width': 1.5 }, root);
    svg('text', { x: sx(z.x), y: sy(z.y) + 4, class: 'zone-name', 'text-anchor': 'middle' }, root).textContent = z.name.replace('_', ' ');
  }
  for (const r of d.roads) svg('polyline', { points: r.points.map(([x, y]) => `${sx(x)},${sy(y)}`).join(' '), fill: 'none', stroke: c('--ink-3'), 'stroke-width': 3, 'stroke-linecap': 'round' }, root);
  for (const s of d.sites) {
    for (const [, sc] of Object.entries(s.sectors)) {
      const a = sc.azimuth * Math.PI / 180, L = 70 * K * 4 / 2;
      svg('line', { x1: sx(s.x), y1: sy(s.y), x2: sx(s.x) + L * Math.sin(a), y2: sy(s.y) - L * Math.cos(a), stroke: c('--ink'), 'stroke-width': 2 }, root);
    }
    svg('circle', { cx: sx(s.x), cy: sy(s.y), r: 5, fill: c('--ink'), stroke: c('--surface'), 'stroke-width': 2 }, root);
    svg('text', { x: sx(s.x) + 8, y: sy(s.y) - 8, class: 'site-name' }, root).textContent = s.name;
  }
  const bx = 10, by = (B.y1 - B.y0) * K - 10;
  svg('path', { d: `M${bx},${by - 5}V${by}H${bx + 500 * K}V${by - 5}`, stroke: c('--ink-2'), fill: 'none' }, root);
  svg('text', { x: bx + 250 * K, y: by - 7, 'text-anchor': 'middle', class: 'zone-name' }, root).textContent = '500 m';
  return h('div', { class: 'mapbox' }, root, h('div', { class: 'small muted', text: 'Dots: sites; ticks: where each sector points; circles: places, coloured as in the charts below.' }));
}

function zoneTable(d, c) {
  return h('table', { class: 'tbl' }, h('tr', {}, h('th', { text: 'Place' }), h('th', { text: 'Kind' }), h('th', { text: 'Indoors' })),
    ...d.zones.map(z => h('tr', {}, h('td', {}, h('i', { class: 'sw', style: `background:${c(groupOf(z.kind).color)}` }), ' ', z.name.replace('_', ' ')),
      h('td', { text: z.kind }), h('td', { class: 'num', text: `${Math.round(100 * z.indoor)} %` }))));
}

const RSRP_LO = -125, RSRP_HI = -70;
function coverageMap(d, band, c) {
  const cv = d.coverage, grid = cv[band], ny = grid.length, nx = grid[0].length;
  const px = 4, W = nx * px, H = ny * px;
  const canvas = h('canvas', { width: W, height: H, class: 'covmap' });
  const thr = band === 'N1' ? d.selection.n1_enter_rsrp_dbm : d.selection.min_rsrp_dbm.N12;
  requestAnimationFrame(() => {
    const g = canvas.getContext('2d');
    for (let r = 0; r < ny; r++) for (let k = 0; k < nx; k++) {
      const v = grid[r][k];
      g.fillStyle = v < thr ? css('--asleep') : ramp((v - RSRP_LO) / (RSRP_HI - RSRP_LO));
      g.fillRect(k * px, (ny - 1 - r) * px, px, px);
    }
    g.fillStyle = css('--ink'); g.strokeStyle = css('--surface'); g.lineWidth = 2;
    for (const s of d.sites) {
      const X = (s.x - cv.x0) / cv.step_m * px, Y = (ny - 1 - (s.y - cv.y0) / cv.step_m) * px;
      g.beginPath(); g.arc(X, Y, 4, 0, 2 * Math.PI); g.fill(); g.stroke();
    }
  });
  canvas.addEventListener('pointermove', e => {
    const rc = canvas.getBoundingClientRect();
    const k = Math.floor((e.clientX - rc.left) / rc.width * nx), r = ny - 1 - Math.floor((e.clientY - rc.top) / rc.height * ny);
    if (grid[r] && grid[r][k] !== undefined) showTip(e, `${band} · outdoors`, [{ value: `${grid[r][k]} dBm`, label: 'strongest cell (RSRP)' },
      { value: grid[r][k] >= thr ? 'yes' : 'no', label: band === 'N1' ? `enough for N1 (≥ ${thr})` : `coverage (≥ ${thr})` }]);
  });
  canvas.addEventListener('pointerleave', hideTip);
  return h('div', { class: 'mapbox' }, h('div', { class: 'small' }, b(`${band} · ${d.bands[band].freq_ghz} GHz`), band === 'N1' ? ' capacity layer' : ' coverage layer'), canvas,
    h('div', { class: 'small muted', text: band === 'N1' ? `Grey: below ${thr} dBm outdoors, users there are not taken onto N1 (and indoors far more spots are).` : `Grey: below ${thr} dBm, no coverage. N12 covers nearly everything.` }));
}
function covLegend(d, c) {
  const stops = [-120, -110, -100, -90, -80, -70];
  return h('div', { class: 'legend' }, h('span', {}, 'RSRP outdoors, dBm',
    ...stops.map(v => h('span', { class: 'bin' }, h('i', { class: 'sw', style: `background:${ramp((v - RSRP_LO) / (RSRP_HI - RSRP_LO))}` }), String(v)))),
    h('span', { class: 'bin' }, h('i', { class: 'sw', style: `background:${css('--asleep')}` }), 'below the layer’s threshold'));
}

function sleepDiagram(c) {
  const W = 360, H = 170;
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': 'where users of a sleeping cell go' });
  const box = (x, y, w, hh, fill, txt, sub) => {
    svg('rect', { x, y, width: w, height: hh, rx: 6, fill, stroke: c('--axis') }, root);
    svg('text', { x: x + w / 2, y: y + hh / 2 - (sub ? 3 : -4), 'text-anchor': 'middle', class: 'node-lbl' }, root).textContent = txt;
    if (sub) svg('text', { x: x + w / 2, y: y + hh / 2 + 12, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = sub;
  };
  box(10, 55, 110, 56, c('--asleep'), 'N1 asleep', 'its users re-select');
  const tgt = [[28, c('--l2'), 'own N12', 'most users'], [85, c('--l1'), 'neighbour N1', 'if ≥ −105 dBm'], [135, c('--crit'), 'no service', 'deep indoors']];
  for (const [y, col, t, s] of tgt) {
    svg('path', { d: `M120,83 C180,83 180,${y} 230,${y}`, fill: 'none', stroke: col, 'stroke-width': 3, opacity: 0.8 }, root);
    box(230, y - 20, 120, 40, c('--surface-2'), t, s);
    svg('rect', { x: 230, y: y - 20, width: 5, height: 40, fill: col, rx: 2 }, root);
  }
  return root;
}

function cqiChart(el, d, c) {
  const pts = d.cqi.sinr_db.map((s, i) => [s, d.cqi.se[i]]);
  const W = Math.max(280, el.clientWidth || 400), H = 170, m = { l: 36, r: 10, t: 8, b: 26 };
  const x0 = -10, x1 = 26, y1 = 6;
  const X = x => m.l + (x - x0) / (x1 - x0) * (W - m.l - m.r), Y = y => m.t + (1 - y / y1) * (H - m.t - m.b);
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': 'CQI table' });
  const grid = svg('g', { class: 'grid' }, root);
  for (let y = 0; y <= 6; y += 2) { svg('line', { x1: m.l, x2: W - m.r, y1: Y(y), y2: Y(y) }, grid); svg('text', { x: m.l - 6, y: Y(y) + 4, 'text-anchor': 'end' }, root).textContent = y; }
  for (let x = -10; x <= 25; x += 5) svg('text', { x: X(x), y: H - 8, 'text-anchor': 'middle' }, root).textContent = `${x} dB`;
  const dd = pts.map(([s, e], i) => `${i ? 'L' : 'M'}${X(s).toFixed(1)},${Y(i ? pts[i - 1][1] : 0).toFixed(1)}L${X(s).toFixed(1)},${Y(e).toFixed(1)}`).join('') + `L${X(x1)},${Y(pts[pts.length - 1][1])}`;
  svg('path', { d: dd, fill: 'none', stroke: c('--s1'), 'stroke-width': 2 }, root);
  pts.forEach(([s, e], i) => {
    const r = svg('circle', { cx: X(s), cy: Y(e), r: 4, fill: c('--s1'), stroke: c('--surface'), 'stroke-width': 2 }, root);
    r.addEventListener('pointermove', ev => showTip(ev, `CQI ${i + 1}`, [{ value: `≥ ${s} dB`, label: 'SINR' }, { value: `${e} bit/s/Hz`, label: 'spectral efficiency' },
      { value: i < 6 ? 'QPSK' : i < 9 ? '16QAM' : '64QAM', label: 'modulation' }]));
    r.addEventListener('pointerleave', hideTip);
  });
  for (const [i, lbl] of [[0, 'CQI 1'], [6, '7'], [14, '15']]) svg('text', { x: X(pts[i][0]) + 6, y: Y(pts[i][1]) - 6, class: 'axis-lbl' }, root).textContent = lbl;
  el.replaceChildren(root);
}

function pfExample(c) {
  // three users on one cell: CQI 12 (fast), CQI 7, CQI 3 (slow). Equal time; the fast one needs less, the rest is shared.
  const users = [['near the mast, CQI 12', 3.9], ['mid-cell, CQI 7', 1.48], ['indoors at the edge, CQI 3', 0.38]];
  const rate = se => 106 * 12 * 15e3 * 0.8 * se * 1.67 / 1e6;      // Mbit/s if the user had the cell alone
  const need = users.map(([, se]) => 8 / rate(se));
  let left = 1, share = Array(3).fill(0), open = [0, 1, 2];
  while (open.length) {
    const eq = left / open.length, sat = open.filter(i => need[i] <= eq);
    if (!sat.length) { open.forEach(i => { share[i] = eq; }); break; }
    sat.forEach(i => { share[i] = need[i]; left -= need[i]; }); open = open.filter(i => !sat.includes(i));
  }
  return h('div', { class: 'hbars' }, h('div', { class: 'small muted', text: 'Example: three data users on one cell (time share → Mbit/s)' }),
    ...users.map(([n, se], i) => h('div', { class: 'hbar' }, h('span', { class: 'lbl small', text: n }),
      h('span', { class: 'track' }, h('i', { style: `width:${(100 * share[i]).toFixed(0)}%;background:${c('--l1')}` })),
      h('span', { class: 'val num', text: `${Math.round(100 * share[i])} %` }),
      h('span', { class: 'why small muted', text: `${Math.min(8, share[i] * rate(se)).toFixed(1)} Mbit/s` }))),
    h('div', { class: 'small muted', text: 'The near user reaches 8 Mbit/s with a small slice; the edge user gets the most time but the fewest Mbit/s. PRB load here: 100 %.' }));
}

function reportTimeline(d, c) {
  const W = 400, H = 90, X = mm => 40 + mm / 18 * (W - 60);
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': 'snapshots in a step' });
  svg('line', { x1: X(0), x2: X(15), y1: 50, y2: 50, stroke: c('--axis'), 'stroke-width': 2 }, root);
  for (const mm of [0, 15]) { svg('line', { x1: X(mm), x2: X(mm), y1: 42, y2: 58, stroke: c('--axis'), 'stroke-width': 2 }, root); svg('text', { x: X(mm), y: 76, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = `${String(mm).padStart(2, '0')}:00 min`; }
  for (const [i, mm] of [0, 5, 10].entries()) {
    svg('circle', { cx: X(mm), cy: 50, r: 7, fill: c('--s1'), stroke: c('--surface'), 'stroke-width': 2 }, root);
    svg('text', { x: X(mm), y: 30, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = `snapshot ${i + 1}`;
  }
  svg('text', { x: X(15) + 8, y: 54, 'text-anchor': 'start', class: 'node-lbl' }, root).textContent = '→ report';
  return root;
}

function calChart(el, cal, c) {
  const lv = Object.entries(cal.levels).map(([k, x]) => [parseFloat(k), x.viavi_mbps, x.twin_mbps]).sort((a, b2) => a[0] - b2[0]);
  const W = Math.max(280, el.clientWidth || 500), H = 220, m = { l: 40, r: 14, t: 12, b: 34 };
  const n = lv.length, gw = (W - m.l - m.r) / n, bw = Math.min(26, gw / 3.2);
  const yMax = 9, Y = y => m.t + (1 - y / yMax) * (H - m.t - m.b);
  const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': 'twin vs VIAVI throughput' });
  const grid = svg('g', { class: 'grid' }, root);
  for (let y = 0; y <= yMax; y += 3) { svg('line', { x1: m.l, x2: W - m.r, y1: Y(y), y2: Y(y) }, grid); svg('text', { x: m.l - 6, y: Y(y) + 4, 'text-anchor': 'end' }, root).textContent = y; }
  lv.forEach(([r, vi, tw], i) => {
    const cx = m.l + gw * (i + 0.5);
    for (const [k, val, col, nm] of [[-1, vi, c('--ink-3'), 'VIAVI'], [1, tw, c('--s1'), 'geo twin']]) {
      const x = cx + (k < 0 ? -bw - 1 : 1);
      const rc = svg('rect', { x, y: Y(val), width: bw, height: Y(0) - Y(val), fill: col, rx: 3 }, root);
      rc.addEventListener('pointermove', e => showTip(e, `${r}× traffic`, [{ value: `${val.toFixed(2)} Mbit/s`, label: nm, color: col }]));
      rc.addEventListener('pointerleave', hideTip);
    }
    svg('text', { x: cx, y: H - 16, 'text-anchor': 'middle' }, root).textContent = `${r}×`;
  });
  svg('text', { x: m.l + (W - m.l - m.r) / 2, y: H - 2, 'text-anchor': 'middle', class: 'axis-lbl' }, root).textContent = 'traffic level (all cells awake)';
  el.replaceChildren(root, legendRow([['VIAVI AI RSG', c('--ink-3')], ['geo twin', c('--s1')]]),
    h('div', { class: 'small muted', text: 'Throughput per user, Mbit/s. More users → less each.' }));
}
