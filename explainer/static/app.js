// Code explainer front end: three layers, all drawn from trace JSON (explainer/trace.py).
//   #/                 scenario catalogue: run one live, open its last run (per variant)
//   #/t/<id>           one step: the sequence of messages between the lanes (actors)
//   #/t/<id>/<stage>   one message: its data source, rules, model exchange and code
//   #/new              what is new since the baseline (META.whats_new), with links to the steps that show it
// Nothing here is project specific: lanes, stages, kinds and scenarios all come from the data.
// Anything a trace marks with `new` (a plan stage, a section, a chain step, a rule, a table cell or an
// item) gets a NEW chip naming the change that added it (an id of META.whats_new).

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const enc = encodeURIComponent;

// A saved snapshot (explainer/export.py) embeds the runs: no server, nothing runs live.
const SNAP = window.EXPLAINER_SNAPSHOT || null;
async function api(path, opts) {
  if (SNAP) {
    const u = new URL(path, "http://x");
    if (u.pathname === "/api/meta") return SNAP.meta;
    if (u.pathname === "/api/traces") return SNAP.traces;
    if (u.pathname === "/api/trace") {
      const d = SNAP.trace[u.searchParams.get("id")];
      if (!d) throw new Error("This run is not in the snapshot.");
      return d;
    }
    throw new Error("Running steps needs the explainer server (explainer/server.py).");
  }
  const r = await fetch(path, opts);
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

let META = null;
const store = { get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* file:// */ } } };
let variant = new URLSearchParams(location.search).get("variant") || store.get("explainer.variant");
let pollTimer = null, lastJson = "";
const openSet = new Set();
const kindLabel = (k) => (META && META.kinds && META.kinds[k]) || k.toUpperCase();
// NEW chips: `n` is an id of META.whats_new (or a free label); the chip names the change and links to it
const wnOf = (n) => ((META && META.whats_new) || []).find((w) => w.id === n);
function newChip(n) {
  if (!n) return "";
  const w = wnOf(n);
  const label = w ? `NEW · ${w.step}` : `NEW · ${n}`;
  return ` <a class="new" href="#/new" title="${esc(w ? w.title + " (" + w.commit + ")" : "new since the baseline")}">${esc(label)}</a>`;
}

// ── header ───────────────────────────────────────────────────────────────────
function setVariant(v) {
  variant = v;
  store.set("explainer.variant", v);
  document.querySelectorAll("#variants button").forEach((x) => x.classList.toggle("on", x.dataset.v === v));
}
async function refreshMeta() {
  try { META = await api("/api/meta"); } catch { return; }
  document.title = META.title + (SNAP ? " (snapshot)" : "");
  $("#brand").textContent = META.title;
  if (!META.variants.some((v) => v.id === variant)) variant = META.variants[0].id;
  if (!$("#variants").children.length) {
    $("#variants").innerHTML = META.variants.length > 1 ? META.variants.map((v) => `<button data-v="${esc(v.id)}">${esc(v.label)}</button>`).join("") : "";
    document.querySelectorAll("#variants button").forEach((x) => x.addEventListener("click", () => { setVariant(x.dataset.v); route(); }));
  }
  setVariant(variant);
  $("#navnew").hidden = !(META.whats_new || []).length;
  $("#pills").innerHTML = SNAP ? `<span class="pill">snapshot ${esc(SNAP.exported)}</span>` :
    (META.status || []).map((p) => `<span class="pill ${p.ok ? "ok" : "bad"}">${esc(p.label)}</span>`).join("");
}

// ── routing ──────────────────────────────────────────────────────────────────
window.addEventListener("hashchange", route);
async function route() {
  clearTimeout(pollTimer);
  lastJson = "";
  const h = location.hash.replace(/^#\/?/, "").split("/");
  $("#navnew").classList.toggle("on", h[0] === "new");
  if (h[0] === "t" && h[1]) return showTrace(decodeURIComponent(h[1]), h[2] || null);
  if (h[0] === "new") return showNew();
  return showHome();
}

function legend() {
  const nb = META && META.baseline ? `<span><span class="new">NEW</span> added since ${esc(META.baseline.label)}</span>` : "";
  return `<div class="legend">${["data", "io", "code", "model"].map((k) => `<span><span class="kind k-${k}">${esc(kindLabel(k))}</span></span>`).join("")}${nb}</div>`;
}
const verdictTag = (t, long) => t.verdict ? `<span class="verdict ${t.verdict.met ? "ok" : "bad"}">${t.verdict.met ? "✓" : "✗"} ${esc(long ? t.verdict.why : t.verdict.met ? "case happened" : "case did not happen")}</span>` : `<span class="verdict">${esc(t.status)}</span>`;

// ── layer 1: scenarios ───────────────────────────────────────────────────────
// A scenario's staged field may differ per variant ({variant: value}); true, or a word such as "if needed"
const stagedOn = (s) => s.staged && typeof s.staged === "object" ? s.staged[variant] : s.staged;
async function showHome() {
  $("#crumbs").innerHTML = "";
  await refreshMeta();
  if (!META) { $("#view").innerHTML = "<p>Server not reachable.</p>"; return; }
  const traces = (await api("/api/traces")).filter((t) => t.variant === variant);
  const last = {};
  for (const t of traces) if (!last[t.scenario]) last[t.scenario] = t;
  const V = META.variants.find((v) => v.id === variant) || {};
  let html = META.variants.length > 1 ? `<div class="netbar">Showing <b>${esc(V.label)}</b>${V.blurb ? `: ${esc(V.blurb)}` : ""}. Cards, last runs and recent steps are for this variant only.</div>` : "";
  html += `<h1>${esc(META.title)}</h1><p class="lead">${esc(META.intro)}</p>${legend()}`;
  if (SNAP) html += `<div class="banner">Saved snapshot from ${esc(SNAP.exported)}: the last run of each scenario, recorded live. Every page works; to run a step again, start <code>explainer/server.py</code>.</div>`;
  if (META.busy) html += `<div class="banner">A step is running: <a href="#/t/${esc(META.busy)}">${esc(META.busy)}</a></div>`;
  for (const g of META.groups) {
    html += `<h2>${esc(g.title)}</h2><p class="lead small">${esc(g.blurb)}</p><div class="grid">`;
    const shown = META.scenarios.filter((x) => x.group === g.id && (!x.variants || x.variants.includes(variant)));
    if (!shown.length) { html = html.slice(0, html.lastIndexOf("<h2>")); continue; }     // a group of another network
    for (const s of shown) {
      const t = last[s.id];
      const when = t && t.started ? new Date(t.started * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
      html += `<div class="card">
        <div class="row"><span class="n">#${s.n}</span>${(s.tags || []).map((x) => `<span class="tag">${esc(x)}</span>`).join("")}
          ${stagedOn(s) ? `<span class="tag staged">${esc(typeof stagedOn(s) === "string" ? stagedOn(s) : "staged")}</span>` : '<span class="tag">natural</span>'}</div>
        <h3>${esc(s.title)}</h3>${(s.new || []).length ? `<div class="newrow">${s.new.map((n) => newChip(n)).join("")}</div>` : ""}<div class="story">${esc(s.story)}</div>
        ${t ? `<div class="lastrun"><div class="lr-head">Last run · ${esc(when)} · ${t.staged ? '<span class="tag staged">staged this run</span>' : '<span class="tag">natural this run</span>'}
          ${t.mismatches ? `<span class="tag bad">${t.mismatches} mismatch</span>` : ""}</div>${t.verdict ? `<div class="lr-why">${esc(t.verdict.why)}</div>` : ""}</div>` : ""}
        <div class="foot">
          ${SNAP ? "" : `<button class="btn primary" data-run="${esc(s.id)}" ${META.busy ? "disabled" : ""}>Run live</button>`}
          ${t ? `<a class="btn" href="#/t/${enc(t.id)}">Open last run</a>${verdictTag(t)}` : '<span class="muted small">not run yet</span>'}
        </div></div>`;
    }
    html += "</div>";
  }
  if (traces.length) {
    html += `<h2>Recent steps</h2><div class="tbl"><table><tr><th>step</th><th>scenario</th><th>result</th></tr>`;
    for (const t of traces.slice(0, 15)) {
      const s = META.scenarios.find((x) => x.id === t.scenario);
      html += `<tr><td><a href="#/t/${enc(t.id)}">${esc(t.id.slice(0, 15))}</a></td><td>#${s ? s.n : "?"} ${esc(s ? s.title : t.scenario)}</td><td>${verdictTag(t, true)}</td></tr>`;
    }
    html += "</table></div>";
  }
  $("#view").innerHTML = html;
  document.querySelectorAll("[data-run]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true; b.textContent = "Starting…";
    try {
      const r = await api("/api/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ scenario: b.dataset.run, variant }) });
      location.hash = `#/t/${enc(r.id)}`;
    } catch (e) { alert(e.message); route(); }
  }));
}

// ── what's new since the baseline ────────────────────────────────────────────
async function showNew() {
  $("#crumbs").innerHTML = "/ What's new";
  await refreshMeta();
  if (!META) { $("#view").innerHTML = "<p>Server not reachable.</p>"; return; }
  const traces = (await api("/api/traces")).filter((t) => t.variant === variant);
  const last = {};
  for (const t of traces) if (!last[t.scenario]) last[t.scenario] = t;
  const B = META.baseline || {};
  let html = `<h1>What's new since ${esc(B.label || "the baseline")}</h1><p class="lead">${esc(B.text || "")}</p>`;
  html += `<p class="lead small">Each change below lists what the baseline did instead, the rule ids and files it added, and the scenarios whose steps show it (the last run on <b>${esc((META.variants.find((v) => v.id === variant) || {}).label || variant)}</b>). In every step, a <span class="new">NEW</span> chip marks a stage, rule or value that this change added.</p>`;
  for (const w of META.whats_new || []) {
    const shows = META.scenarios.filter((s) => (s.new || []).includes(w.id));
    const links = shows.map((s) => {
      const t = last[s.id];
      const st = (s.new_stage || {})[w.id];
      return t ? `<a href="#/t/${enc(t.id)}${st ? "/" + enc(st) : ""}">#${s.n} ${esc(s.title)}</a>` : `<span class="muted">#${s.n} ${esc(s.title)} (not run)</span>`;
    }).join("");
    html += `<div class="wn" id="wn-${esc(w.id)}"><h3>${esc(w.title)} <span class="new">${esc(w.step)}</span><span class="muted small">${esc(w.commit)}</span></h3>
      <div>${esc(w.adds)}</div><div class="base"><b>Baseline:</b> ${esc(w.baseline)}</div>
      ${(w.rules || []).length ? `<div class="rids">${w.rules.map((r) => `<code>${esc(r)}</code>`).join("")}</div>` : ""}
      ${(w.files || []).length ? `<div class="files">${w.files.map(esc).join(" · ")}</div>` : ""}
      ${shows.length ? `<div class="shows">Shown in: ${links}</div>` : '<div class="shows muted">Not shown by a scenario.</div>'}</div>`;
  }
  $("#view").innerHTML = html;
}

// ── layer 2 and 3: a trace ───────────────────────────────────────────────────
async function showTrace(id, stageKey) {
  if (!META) await refreshMeta();
  let d;
  try { d = await api(`/api/trace?id=${enc(id)}`); } catch (e) { $("#view").innerHTML = `<p>${esc(e.message)}</p>`; return; }
  d.id = d.id || id;
  if (d.variant && d.variant !== variant) setVariant(d.variant);
  const js = JSON.stringify(d);
  if (js !== lastJson) {
    lastJson = js;
    const y = window.scrollY;
    if (stageKey) renderStage(d, stageKey); else renderTrace(d);
    window.scrollTo(0, y);
  }
  if (d.status === "running") pollTimer = setTimeout(() => showTrace(id, stageKey), 1000);
}

function crumbs(d, st) {
  $("#crumbs").innerHTML = `/ <a href="#/t/${enc(d.id)}">#${d.scenario.n} ${esc(d.scenario.title)}</a>` + (st ? ` / ${esc(st.title)}` : "");
}
function stagedBlock(d) {
  return `<div class="banner staged"><b>Staged for this scenario</b> (changed in memory; no file was edited):<ul>` +
    d.staged.map((x) => `<li><b>${esc(x.what)}</b> in ${esc(x.where)}: ${esc(fmt(x.original))} → <b>${esc(fmt(x.staged))}</b></li>`).join("") + "</ul></div>";
}
function headerBlock(d) {
  const s = d.scenario;
  let h = `<h1>#${s.n} ${esc(s.title)}</h1><div class="meta">${(d.meta_line || []).map(esc).join(" · ")}${(d.meta_line || []).length ? " · " : ""}
    <span class="status ${esc(d.status)}">${esc(d.status)}</span> · ${esc(d.id)}</div><p class="lead">${esc(s.story)}</p>`;
  if (d.staged && d.staged.length) h += stagedBlock(d);
  if (d.verdict) h += `<div class="banner ${d.verdict.met ? "ok" : "bad"}"><b>${d.verdict.met ? "✓ The case happened." : "✗ The case did not happen."}</b> Expected: ${esc(d.verdict.expect)}. Observed: ${esc(d.verdict.why)}.</div>`;
  const bad = (d.checks || []).filter((c) => !c.match);
  if (bad.length) h += `<div class="banner bad"><b>Mirror MISMATCH</b> in ${bad.map((c) => esc(c.title)).join(", ")}: the explainer's copy of this logic no longer agrees with the code.</div>`;
  if (d.status === "error" || d.status === "stopped") h += `<div class="banner bad"><b>Step ${esc(d.status)}.</b><pre class="err">${esc(d.error || "")}</pre></div>`;
  return h;
}

function renderTrace(d) {
  crumbs(d, null);
  const L = d.lanes;
  const have = Object.fromEntries(d.stages.map((s) => [s.key, s]));
  const plan = d.plan && d.plan.length ? d.plan : d.stages;
  const rows = plan.map((p) => have[p.key] || { ...p, status: d.status === "running" ? "pending" : "skipped", summary: d.status === "running" ? "" : "not reached" });
  for (const s of d.stages) if (!plan.some((p) => p.key === s.key)) rows.push(s);   // stages outside the plan
  const W = Math.max(900, 170 * L.length), top = 54, rh = 50, ch = 30, pad = 70;
  const x = Object.fromEntries(L.map((l, i) => [l.id, L.length === 1 ? W / 2 : pad + i * ((W - 2 * pad) / (L.length - 1))]));
  // Each arrow starts where the last one ended: when a message starts on another lane, a dashed hand-off
  // (the result going back to the caller) is drawn first, labelled with the stage's `via`
  const ends = (s) => { const a = s.frm in x ? s.frm : L[0].id; return [a, s.to in x ? s.to : a]; };
  let cur = null, H = top;
  const laid = rows.map((s) => { const [a, b] = ends(s), hand = cur && cur !== a ? cur : null; cur = b;
    const r = { s, a, b, hand, yh: H + 14, y: H + (hand ? ch : 0) + 24 }; H += (hand ? ch : 0) + rh; return r; });
  H += 20;
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Message sequence of the step"><defs>${["data", "io", "code", "model", "hand"].map((k) =>
    `<marker id="ah-${k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--k-${k})"/></marker>`).join("")}</defs>`;
  for (const l of L) svg += `<text class="lane-h" x="${x[l.id]}" y="18" text-anchor="middle">${esc(l.title)}</text>
    <text class="lane-s" x="${x[l.id]}" y="33" text-anchor="middle">${esc(l.sub || "")}</text>
    <line class="life" x1="${x[l.id]}" y1="40" x2="${x[l.id]}" y2="${H - 6}"/><rect x="${x[l.id] - 26}" y="38" width="52" height="3" fill="var(--k-${l.kind || "code"})" rx="1"/>`;
  for (const { s, a, b, hand, yh, y } of laid) {
    const k = s.kind || "code";
    const cls = s.status === "pending" || s.status === "skipped" ? "pending" : s.status === "running" ? "running" : s.status === "error" ? "error" : "";
    if (hand) {
      const dir = x[a] > x[hand] ? 1 : -1, hx = Math.min(x[a], x[hand]) + 6;
      svg += `<g class="hand ${cls}"><line x1="${x[hand] + 4 * dir}" y1="${yh}" x2="${x[a] - 4 * dir}" y2="${yh}" marker-end="url(#ah-hand)"/>
        ${s.via ? `<text x="${hx}" y="${yh - 5}">${esc(s.via)}</text>` : ""}</g>`;
    }
    const href = have[s.key] ? `#/t/${enc(d.id)}/${enc(s.key)}` : null;
    let shape, lx, anchor = "middle";
    if (a === b) { shape = `<path d="M${x[a]},${y - 6} h46 v16 h-44" fill="none" stroke="var(--k-${k})" stroke-width="2" marker-end="url(#ah-${k})"/>`; lx = x[a] + 54; anchor = "start"; }
    else {
      const dir = x[b] > x[a] ? 1 : -1;
      shape = `<line x1="${x[a] + 4 * dir}" y1="${y}" x2="${x[b] - 4 * dir}" y2="${y}" stroke="var(--k-${k})" stroke-width="2" marker-end="url(#ah-${k})"/>`;
      lx = (x[a] + x[b]) / 2;
      if (lx < 260) { lx = Math.min(x[a], x[b]) + 6; anchor = "start"; }   // keep the text inside the left edge
      if (lx > W - 260) { lx = Math.max(x[a], x[b]) - 6; anchor = "end"; }   // and inside the right edge
    }
    const sum = (s.summary || (s.status === "running" ? "running…" : "")).slice(0, 110);
    svg += `<g class="msg ${cls}" ${href ? `data-href="${href}"` : ""}><rect class="hit" x="${Math.min(x[a], x[b]) - 30}" y="${y - 22}" width="${Math.abs(x[b] - x[a]) + 280}" height="${rh - 4}" rx="6"/>
      ${shape}<text class="lbl" x="${lx}" y="${y - 7}" text-anchor="${anchor}">${esc(s.title)}${s.elapsed_s >= 1 ? ` · ${s.elapsed_s.toFixed(0)} s` : ""}${s.new ? `<tspan class="newt"> NEW · ${esc((wnOf(s.new) || {}).step || s.new)}</tspan>` : ""}</text>
      <text class="sum" x="${lx}" y="${y + 15}" text-anchor="${anchor}">${esc(sum)}</text></g>`;
  }
  const roles = (d.roles || []).length ? `<div class="roles">${d.roles.map(([t, b]) => `<div><b>${esc(t)}</b><span>${esc(b)}</span></div>`).join("")}</div>` : "";
  $("#view").innerHTML = headerBlock(d) + `<h2>The messages of this step</h2>${roles}<p class="lead small">Top to bottom in the order they happen. An arrow is a call, from the caller to the actor doing the work; its label says what came back. A dashed grey arrow is a result handed back to the caller. Click a message to see how it was built.</p>${legend()}<div class="seq">${svg}</svg></div>`;
  document.querySelectorAll(".msg[data-href]").forEach((g) => g.addEventListener("click", () => { location.hash = g.dataset.href; }));
}

function renderStage(d, key) {
  const st = d.stages.find((s) => s.key === key);
  if (!st) { renderTrace(d); return; }
  crumbs(d, st);
  const i = d.stages.indexOf(st), prev = d.stages[i - 1], next = d.stages[i + 1];
  const link = (s) => `#/t/${enc(d.id)}/${enc(s.key)}`;
  const nav = d.stages.map((s) => `<a href="${link(s)}" class="${s.key === key ? "cur" : ""}"><span class="dot k-${s.kind}"></span>${esc(s.title)}${s.new ? ' <span class="new">NEW</span>' : ""}<span class="st">${s.status === "running" ? "…" : s.elapsed_s >= 1 ? s.elapsed_s.toFixed(0) + " s" : ""}</span></a>`).join("");
  const lane = (id) => (d.lanes.find((l) => l.id === id) || {}).title || id;
  let body = `<div class="shead"><h1>${esc(st.title)}</h1><span class="kind k-${st.kind}">${esc(kindLabel(st.kind))}</span>${newChip(st.new)}<span class="status ${st.status}">${esc(st.status)}</span></div>
    <div class="ssum">${esc(lane(st.frm))} → ${esc(lane(st.to))}${st.summary ? " · " + esc(st.summary) : ""}</div>`;
  if (st.new && wnOf(st.new)) body += `<div class="sec note isnew" data-n="★"><b>New since ${esc((META.baseline || {}).label || "the baseline")}:</b> ${esc(wnOf(st.new).adds)} <span class="muted">Baseline: ${esc(wnOf(st.new).baseline)}</span></div>`;
  if (d.staged && d.staged.length) body += stagedBlock(d);
  body += st.sections.map((s, n) => renderSection(s, `${key}:${n}`, n + 1)).join("");
  body += `<div class="pager">${prev ? `<a class="btn" href="${link(prev)}">← ${esc(prev.title)}</a>` : "<span></span>"}<a class="btn" href="#/t/${enc(d.id)}">Sequence</a>
    ${next ? `<a class="btn" href="${link(next)}">${esc(next.title)} →</a>` : "<span></span>"}</div>`;
  $("#view").innerHTML = `<div class="stagewrap"><nav class="snav">${nav}</nav><div>${body}</div></div>`;
  document.querySelectorAll("details[data-k]").forEach((el) => el.addEventListener("toggle", () => { if (el.open) openSet.add(el.dataset.k); else openSet.delete(el.dataset.k); }));
}

// ── sections ─────────────────────────────────────────────────────────────────
function fmt(v) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "string") return v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  return JSON.stringify(v);
}
function val(v) {
  if (v && typeof v === "object" && (Array.isArray(v) ? v.some((x) => x && typeof x === "object") : Object.keys(v).length > 4)) return `<pre class="box">${esc(JSON.stringify(v, null, 1))}</pre>`;
  return typeof v === "string" ? esc(v) : `<code>${esc(fmt(v))}</code>`;
}
function details(k, label, inner, openByDefault = false) {
  return `<details data-k="${esc(k)}" ${openSet.has(k) || openByDefault ? "open" : ""}><summary>${label}</summary>${inner}</details>`;
}
function codeRef(ref) {
  if (!ref) return "";
  if (ref.missing) return `<div class="missing">⚠ ${esc(ref.missing)}</div>`;
  const pre = (ref.code || "").replace(/\n$/, "").split("\n").map((l, i) => `<span class="ln ${ref.start + i === ref.focus ? "focus" : ""}"><i>${ref.start + i}</i>${esc(l)}</span>`).join("");
  return `<div class="code"><div class="ch"><span class="f">${esc(ref.file)}:${ref.start}–${ref.end}</span>${ref.name ? `<span class="muted">${esc(ref.name)}</span>` : ""}</div><pre>${pre}</pre></div>`;
}
const where = (ref) => !ref ? "code" : ref.missing ? "code (not found)" : `where: ${esc(ref.file)}:${ref.start}–${ref.end}`;
const chip = (a, cls = "") => `<span class="act ${a.tone ? "t-" + esc(a.tone) : ""} ${cls}">${esc(a.label)}${a.note ? ` <span class="r">${esc(a.note)}</span>` : ""}${a.new ? " <b class=\"newt-i\">NEW</b>" : ""}</span>`;
const chips = (l) => `<div class="acts">${(l || []).map((a) => chip(a)).join("") || '<span class="muted small">(none)</span>'}</div>`;

function renderSection(s, k, n) {
  const T = (t, extra = "") => t ? `<h3>${esc(t)}${extra}${newChip(s.new)}</h3>` : "";
  const N = (t) => t ? `<div data-n="${n}" class="secnote">${esc(t)}</div>` : "";
  switch (s.type) {
    case "note": return `<div data-n="${n}" class="sec note ${esc(s.tone)} ${s.new ? "isnew" : ""}">${s.new ? newChip(s.new) + " " : ""}${esc(s.body)}</div>`;
    case "kv": return `<div data-n="${n}" class="sec">${T(s.title)}<dl class="kv">${s.rows.map(([a, b]) => `<dt>${esc(a)}</dt><dd>${val(b)}</dd>`).join("")}</dl>${N(s.note)}</div>`;
    case "table":
      return `<div data-n="${n}" class="sec">${T(s.title)}<div class="tbl"><table><tr>${s.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>` +
        s.rows.map((r) => "<tr>" + r.map((c) => { const o = c && typeof c === "object" && "v" in c ? c : { v: c };
          return `<td class="${o.tone ? "t-" + esc(o.tone) : ""}">${esc(fmt(o.v))}${o.new ? newChip(o.new) : ""}</td>`; }).join("") + "</tr>").join("") + `</table></div>${N(s.note)}</div>`;
    case "text": {
      const nl = (s.body || "").split("\n").length, pre = `<pre class="box">${esc(s.body || "(empty)")}</pre>`;
      return `<div data-n="${n}" class="sec">${T(s.title)}${nl > 18 ? details(k, `show ${nl} lines`, pre, true) : pre}${N(s.note)}</div>`;
    }
    case "code":
      return `<div data-n="${n}" class="sec">${T(s.title, ` <span class="kind k-code">${esc(kindLabel("code"))}</span>`)}${s.why ? `<p class="why">${esc(s.why)}</p>` : ""}
        ${details(k, where(s.ref), codeRef(s.ref), s.ref && s.ref.end - s.ref.start < 26)}</div>`;
    case "rule":
      return `<div data-n="${n}" class="sec rule ${s.new ? "isnew" : ""}"><div class="rh"><h3>${esc(s.name)}</h3><span class="fired ${s.fired ? "y" : "n"}">${s.fired ? "APPLIED" : "NO EFFECT"}</span>${newChip(s.new)}
        ${s.defined ? `<span class="muted small">defined in ${esc(s.defined)}</span>` : ""}</div><div class="cond">${esc(s.condition)}</div>
        <dl class="kv"><dt>read</dt><dd>${val(s.inputs)}</dd><dt>gave</dt><dd>${val(s.result)}</dd>${s.effect ? `<dt>effect</dt><dd>${esc(s.effect)}</dd>` : ""}</dl>
        ${s.ref ? details(k, where(s.ref), codeRef(s.ref)) : ""}</div>`;
    case "messages":
      return `<div data-n="${n}" class="sec msgs">${T(s.title)}` + s.msgs.map((m) => {
        if (m.role === "system") return `<div class="m system"><div class="mh">system prompt <span class="muted">${(m.content || "").length} chars</span></div>${details(k + ":sys", "show the system prompt", `<pre>${esc(m.content)}</pre>`)}</div>`;
        if (m.role === "user") return `<div class="m user"><div class="mh">user message <span class="muted">built by the code</span></div><pre>${esc(m.content)}</pre></div>`;
        const r = m.reasoning ? details(k + ":r", `reasoning: ${m.reasoning.length} chars`, `<pre class="reason">${esc(m.reasoning)}</pre>`, !!m.streaming) : "";
        return `<div class="m assistant"><div class="mh">reply <span class="muted">${m.streaming ? "streaming…" : "what the code receives"}</span></div>${r}<pre>${esc(m.content || (m.streaming ? "" : "(empty)"))}</pre></div>`;
      }).join("") + N(s.note) + "</div>";
    case "items":
      return `<div data-n="${n}" class="sec">${T(s.title)}${s.before ? `<div class="small muted">before</div>${chips(s.before)}<div class="small muted" style="margin-top:6px">after</div>` : ""}${chips(s.after)}${N(s.note)}</div>`;
    case "chain":
      return `<div data-n="${n}" class="sec chain">${T(s.title)}<div class="small muted">${esc(s.start_label)}</div><div class="ends">${chips(s.start)}</div>` +
        s.steps.map((r, i) => `<div class="step ${r.fired ? "on" : ""}"><div class="ic">${r.fired ? "●" : "○"}</div><div>
          <div class="nm">${esc(r.name)} <span class="fired ${r.fired ? "y" : "n"}">${r.fired ? "APPLIED" : "NO EFFECT"}</span>${newChip(r.new)}</div><div class="cd">${esc(r.condition)}</div>
          ${r.fired ? `<div class="diff">${r.removed.map((a) => chip(a, "minus")).join("")}${r.added.map((a) => chip(a, "plus")).join("")}</div>` : ""}
          ${r.ref ? details(k + ":" + i, where(r.ref), codeRef(r.ref)) : ""}</div></div>`).join("") +
        `<div class="small muted" style="margin-top:8px">${esc(s.end_label)}</div><div class="ends">${chips(s.end)}</div></div>`;
    case "flow":
      return `<div data-n="${n}" class="sec">${T(s.title)}<div class="flow">${s.steps.map((f, i) => `${i ? '<span class="arr">→</span>' : ""}<div class="fs k-${esc(f.kind)}"><b>${esc(f.label)}</b><span>${esc(f.detail)}</span></div>`).join("")}</div></div>`;
    case "check":
      return `<div data-n="${n}" class="sec check ${s.match ? "ok" : "bad"}">${T(s.title, ` <span class="verdict ${s.match ? "ok" : "bad"}">${s.match ? "match" : "MISMATCH"}</span>`)}
        ${s.what ? `<p class="why">${esc(s.what)}</p>` : ""}<dl class="kv"><dt>recomputed</dt><dd>${val(s.mine)}</dd><dt>code returned</dt><dd>${val(s.theirs)}</dd></dl></div>`;
    default: return `<div data-n="${n}" class="sec"><pre class="box">${esc(JSON.stringify(s, null, 1))}</pre></div>`;
  }
}

refreshMeta().then(route);
if (!SNAP) setInterval(refreshMeta, 15000);
