// Harness explainer front end: three layers.
//   #/                 scenario catalog (run one live, open its last trace)
//   #/t/<id>           one step: the message sequence between the actors
//   #/t/<id>/<stage>   one stage: where its inputs came from, the rules, the LLM exchange, the code
// Everything is drawn from the trace JSON that explainer/step.py writes while the step runs.

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
// A saved snapshot (explainer/export.py) embeds the runs; then there is no server and nothing runs live.
const SNAP = window.EXPLAINER_SNAPSHOT || null;
const api = async (path, opts) => {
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
};

let META = null;
let backend = new URLSearchParams(location.search).get("net") || (() => { try { return localStorage.getItem("explainer.backend"); } catch { return null; } })() || "mock";
let pollTimer = null;
let lastJson = "";
const openSet = new Set();

const KIND_LABEL = { data: "DATA", code: "CODE RULE", llm: "LLM", net: "NETWORK" };
const ORDER = ["setup", "observe", "tool_historical_kpi", "tool_traffic_forecast", "tool_alarm_fault",
  "tool_interference", "tool_energy_pricing", "guidance", "planner", "rules", "sim1", "validator", "veto", "sim2", "outcome"];
const TITLES = { setup: "Scenario setup", observe: "Network KPI report", tool_historical_kpi: "Tool: historical KPI",
  tool_traffic_forecast: "Tool: traffic forecast", tool_alarm_fault: "Tool: alarm / fault feed",
  tool_interference: "Tool: interference model", tool_energy_pricing: "Tool: energy pricing",
  guidance: "Pre-computed guidance", planner: "Planner LLM", rules: "Harness rules (code)",
  sim1: "Sim 1: digital-twin test", validator: "Validator LLM", veto: "Veto-only rule (code)",
  sim2: "Sim 2: apply to the network", outcome: "Outcome" };
const KINDS = { setup: "code", observe: "net", guidance: "code", planner: "llm", rules: "code", sim1: "net",
  validator: "llm", veto: "code", sim2: "net", outcome: "code" };

// ── header ───────────────────────────────────────────────────────────────────
function setBackend(b) {
  backend = b;
  try { localStorage.setItem("explainer.backend", b); } catch { /* file:// in some browsers */ }
  document.querySelectorAll("#backend button").forEach((x) => x.classList.toggle("on", x.dataset.b === b));
}
document.querySelectorAll("#backend button").forEach((x) => x.addEventListener("click", () => { setBackend(x.dataset.b); route(); }));
setBackend(backend);

async function refreshMeta() {
  try { META = await api("/api/meta"); } catch { return; }
  const l = $("#pill-llm"), d = $("#pill-du");
  if (SNAP) {
    l.textContent = `LLM ${META.llm.models.join(", ")}`; l.className = "pill";
    d.textContent = `snapshot ${SNAP.exported}`; d.className = "pill";
    return;
  }
  l.textContent = META.llm.ready ? `LLM ${META.llm.models[0]}` : "LLM down";
  l.className = "pill " + (META.llm.ready ? "ok" : "bad");
  d.textContent = META.ocudu.ready ? "oCUDU DU up" : "oCUDU DU down";
  d.className = "pill " + (META.ocudu.ready ? "ok" : "bad");
}

// ── routing ──────────────────────────────────────────────────────────────────
window.addEventListener("hashchange", route);
async function route() {
  clearTimeout(pollTimer);
  lastJson = "";
  const h = location.hash.replace(/^#\/?/, "").split("/");
  if (h[0] === "t" && h[1]) return showTrace(decodeURIComponent(h[1]), h[2] || null);
  return showHome();
}

// ── layer 1: scenarios ───────────────────────────────────────────────────────
async function showHome() {
  $("#crumbs").innerHTML = "";
  await refreshMeta();
  if (!META) { $("#view").innerHTML = "<p>Server not reachable.</p>"; return; }
  const traces = await api("/api/traces");
  const last = {};
  for (const t of traces) if (t.backend === backend && !last[t.scenario]) last[t.scenario] = t;
  const bname = backend === "mock" ? "the VIAVI mock" : "live oCUDU";
  const netShort = backend === "mock" ? "VIAVI mock (21 cells)" : "oCUDU live (6 cells)";
  let html = `<div class="netbar net-${backend}">Showing <b>${esc(netShort)}</b>: cards, last runs and recent steps below are for this network only.</div>
    <h1>How the harness decides, one step at a time</h1>
    <p class="lead">Each scenario runs one 15-minute step of the full harness live on ${bname}, with
    ${esc(META.llm.models[0] || "the LLM")} as Planner and Validator. Open a step to see the messages between the actors, then
    any message to see where its data came from, which rule decided and where that rule is in the code, and what the LLMs
    were sent and answered. Scenarios marked <span class="tag staged">staged</span> change one input in memory to produce
    their case; the step page says exactly what.</p>
    <div class="legend">
      <span><span class="kind k-data">DATA</span> read from a file or the schedule</span>
      <span><span class="kind k-net">NETWORK</span> measured or simulated</span>
      <span><span class="kind k-code">CODE RULE</span> decided by code, with file:line</span>
      <span><span class="kind k-llm">LLM</span> decided by a model</span>
    </div>`;
  if (SNAP) html += `<div class="banner">Saved snapshot from ${esc(SNAP.exported)}: the last run of each scenario on each
    network, recorded live. Every step and message page works; to run a step again, start the explainer server
    (<code>.venv/bin/python explainer/server.py</code>).</div>`;
  if (META.busy) html += `<div class="banner">A step is running: <a href="#/t/${esc(META.busy)}">${esc(META.busy)}</a></div>`;
  for (const g of META.groups) {
    html += `<h2>${esc(g.title)}</h2><p class="lead small">${esc(g.blurb)}</p><div class="grid">`;
    for (const s of META.scenarios.filter((x) => x.group === g.id)) {
      const t = last[s.id];
      const staged = (s.stage || []).filter((x) => !x.startsWith("auto_")).length > 0;
      const auto = (s.stage || []).some((x) => x.startsWith("auto_"));
      const v = t && t.verdict ? `<span class="verdict ${t.verdict.met ? "ok" : "bad"}">${t.verdict.met ? "✓ case happened" : "✗ case did not happen"}</span>` :
        t ? `<span class="verdict">${esc(t.status)}</span>` : `<span class="muted small">not run on this network</span>`;
      const when = t && t.started ? new Date(t.started * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
      const lastBox = t ? `<div class="lastrun"><div class="lr-head">Last run on ${esc(netShort)} · ${esc(when)} ·
          ${t.staged ? '<span class="tag staged">staged this run</span>' : '<span class="tag">natural this run</span>'}</div>
          ${t.verdict ? `<div class="lr-why">${esc(t.verdict.why)}</div>` : ""}</div>` : "";
      const seed = (s.seed || {})[backend] || [];
      html += `<div class="card">
        <div class="row"><span class="n">#${s.n}</span><span class="tag">${esc(s.time)}</span>
          ${staged ? '<span class="tag staged">always staged</span>' : '<span class="tag">natural</span>'}
          ${auto ? '<span class="tag staged" title="staged only if the network does not produce the case">staged if needed</span>' : ""}
          ${seed.length ? `<span class="tag">asleep at start: ${seed.join(", ")}</span>` : ""}</div>
        <h3>${esc(s.title)}</h3>
        <div class="story">${esc(s.story)}</div>
        ${lastBox}
        <div class="foot">
          ${SNAP ? "" : `<button class="btn primary" data-run="${s.id}" ${META.busy ? "disabled" : ""}>Run live</button>`}
          ${t ? `<a class="btn" href="#/t/${esc(t.id)}">Open last run</a>` : ""}
          ${v}
        </div></div>`;
    }
    html += "</div>";
  }
  const mine = traces.filter((t) => t.backend === backend).slice(0, 15);
  if (mine.length) {
    html += `<h2>Recent steps on ${esc(netShort)}</h2><div class="tbl"><table class="recent"><tr><th>step</th><th>network</th><th>scenario</th><th>result</th></tr>`;
    for (const t of mine) {
      const s = META.scenarios.find((x) => x.id === t.scenario);
      html += `<tr><td><a href="#/t/${esc(t.id)}">${esc(t.id.slice(0, 15))}</a></td><td>${esc(t.backend)}</td>
        <td>#${s ? s.n : "?"} ${esc(s ? s.title : t.scenario)}${t.staged ? ' <span class="tag staged">staged</span>' : ""}</td>
        <td>${t.verdict ? `<span class="verdict ${t.verdict.met ? "ok" : "bad"}">${t.verdict.met ? "✓" : "✗"} ${esc(t.verdict.why)}</span>` : esc(t.status)}</td></tr>`;
    }
    html += "</table></div>";
  }
  $("#view").innerHTML = html;
  document.querySelectorAll("[data-run]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    b.textContent = "Starting…";
    try {
      const r = await api("/api/run", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scenario: b.dataset.run, backend }) });
      location.hash = `#/t/${r.id}`;
    } catch (e) { alert(e.message); route(); }
  }));
}

// ── layer 2 and 3: a trace ───────────────────────────────────────────────────
async function showTrace(id, stageKey) {
  if (!META) await refreshMeta();
  let d;
  try { d = await api(`/api/trace?id=${encodeURIComponent(id)}`); } catch (e) { $("#view").innerHTML = `<p>${esc(e.message)}</p>`; return; }
  if (d.backend && d.backend !== backend) setBackend(d.backend);
  const js = JSON.stringify(d);
  if (js !== lastJson) {
    lastJson = js;
    const y = window.scrollY;
    if (stageKey) renderStage(d, stageKey); else renderTrace(d);
    window.scrollTo(0, y);
  }
  if (d.status === "running") pollTimer = setTimeout(() => showTrace(id, stageKey), 1000);
}

function crumbs(d, stage) {
  const s = d.scenario;
  $("#crumbs").innerHTML = `/ <a href="#/t/${esc(d.id)}">#${s.n} ${esc(s.title)}</a>` + (stage ? ` / ${esc(stage.title)}` : "");
}

function headerBlock(d) {
  const s = d.scenario;
  let h = `<div class="thead"><div><h1>#${s.n} ${esc(s.title)}</h1>
    <div class="meta">${esc(d.backend_label)} · ${esc(d.time)} · intent ${esc(d.intent)} · ${esc(d.model)} ·
    <span class="status ${esc(d.status)}">${esc(d.status)}</span> · trace ${esc(d.id)}</div></div></div>
    <p class="lead">${esc(s.story)}</p>`;
  if (d.staged && d.staged.length) h += stagedBlock(d);
  if (d.verdict) {
    h += `<div class="banner ${d.verdict.met ? "ok" : "bad"}"><b>${d.verdict.met ? "✓ The case happened." : "✗ The case did not happen."}</b>
      Expected: ${esc(d.verdict.expect)}. Observed: ${esc(d.verdict.why)}.</div>`;
  }
  if (d.status === "error" || d.status === "stopped") h += `<div class="banner bad"><b>Step ${esc(d.status)}.</b><div class="err">${esc(d.error || "")}</div></div>`;
  return h;
}

function stagedBlock(d) {
  return `<div class="banner staged"><b>Staged for this scenario</b> (changed in memory; no file was edited):<ul>` +
    d.staged.map((x) => `<li><b>${esc(x.what)}</b> in ${esc(x.where)}: ${esc(fmt(x.original))} → <b>${esc(fmt(x.staged))}</b></li>`).join("") +
    "</ul></div>";
}

function lanes(d) {
  const L = [{ id: "harness", t: "Runner", s: "per-step loop", k: "code" },
    { id: "tools", t: "Tools", s: "5 data sources", k: "data" },
    { id: "guidance", t: "Guidance", s: "agent/context.py", k: "code" },
    { id: "planner", t: "Planner", s: "LLM", k: "llm" },
    { id: "rules", t: "Harness rules", s: "agent/harness.py", k: "code" },
    { id: "network", t: d.backend === "ocudu" ? "oCUDU network" : "Mock RSG", s: d.backend === "ocudu" ? "DU + CU-CP" : "calibrated on VIAVI", k: "net" }];
  if (d.backend === "ocudu") L.push({ id: "twin", t: "Twin", s: "Sim 1 capacity model", k: "net" });
  L.push({ id: "validator", t: "Validator", s: "LLM", k: "llm" });
  return L;
}

function arrowFor(key, d) {
  const sim = d.backend === "ocudu" ? "twin" : "network";
  if (key.startsWith("tool_")) return ["tools", "guidance"];
  return ({ setup: ["harness", "harness"], observe: ["network", "harness"], guidance: ["guidance", "planner"],
    planner: ["planner", "rules"], rules: ["rules", sim], sim1: [sim, "validator"], validator: ["validator", "rules"],
    veto: ["rules", "network"], sim2: ["network", "harness"], outcome: ["harness", "harness"] })[key] || ["harness", "harness"];
}

function renderTrace(d) {
  crumbs(d, null);
  const L = lanes(d);
  const have = Object.fromEntries(d.stages.map((s) => [s.key, s]));
  const rows = ORDER.map((k) => have[k] || { key: k, title: TITLES[k], kind: KINDS[k] || "data", status: d.status === "running" ? "pending" : "skipped",
    summary: d.status === "running" ? "" : (k === "sim1" ? "skipped: nothing proposed" : k === "sim2" ? "skipped: nothing approved" : "not reached") });
  const W = 1260, top = 54, rh = 50, pad = 70;
  const x = Object.fromEntries(L.map((l, i) => [l.id, pad + i * ((W - 2 * pad) / (L.length - 1))]));
  const H = top + rows.length * rh + 20;
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Message sequence of the step">
    <defs>${["data", "code", "llm", "net"].map((k) => `<marker id="ah-${k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="var(--k-${k})"/></marker>`).join("")}</defs>`;
  for (const l of L) {
    svg += `<text class="lane-h" x="${x[l.id]}" y="18" text-anchor="middle">${esc(l.t)}</text>
      <text class="lane-s" x="${x[l.id]}" y="33" text-anchor="middle">${esc(l.s)}</text>
      <line class="life" x1="${x[l.id]}" y1="40" x2="${x[l.id]}" y2="${H - 6}"/>
      <rect x="${x[l.id] - 26}" y="38" width="52" height="3" fill="var(--k-${l.k})" rx="1"/>`;
  }
  rows.forEach((s, i) => {
    const y = top + i * rh + 24;
    const [a, b] = arrowFor(s.key, d);
    const k = s.kind || "code";
    const cls = s.status === "pending" || s.status === "skipped" ? "pending" : s.status === "running" ? "running" : "";
    const href = have[s.key] ? `#/t/${encodeURIComponent(d.id)}/${s.key}` : null;
    let shape, lx, anchor = "middle";
    if (a === b) {
      shape = `<path d="M${x[a]},${y - 6} h46 v16 h-44" fill="none" stroke="var(--k-${k})" stroke-width="2" marker-end="url(#ah-${k})"/>`;
      lx = x[a] + 54; anchor = "start";
    } else {
      const x1 = x[a] + (x[b] > x[a] ? 4 : -4), x2 = x[b] + (x[b] > x[a] ? -4 : 4);
      shape = `<line x1="${x1}" y1="${y}" x2="${x2}" y2="${y}" stroke="var(--k-${k})" stroke-width="2" marker-end="url(#ah-${k})"/>`;
      lx = (x[a] + x[b]) / 2;
    }
    const sum = (s.summary || (s.status === "running" ? "running…" : "")).slice(0, 110);
    const el = `<g class="msg ${cls}" ${href ? `data-href="${href}"` : ""}>
      <rect class="hit" x="${Math.min(x[a], x[b]) - 30}" y="${y - 22}" width="${Math.abs(x[b] - x[a]) + 280}" height="${rh - 4}" rx="6"/>
      ${shape}
      <text class="lbl" x="${lx}" y="${y - 7}" text-anchor="${anchor}">${esc(s.title)}${s.elapsed_s != null && s.elapsed_s >= 1 ? ` · ${s.elapsed_s.toFixed(0)} s` : ""}</text>
      <text class="sum" x="${lx}" y="${y + 15}" text-anchor="${anchor}">${esc(sum)}</text></g>`;
    svg += el;
  });
  svg += "</svg>";
  $("#view").innerHTML = headerBlock(d) +
    `<h2>The messages of this step</h2><p class="lead small">Top to bottom in the order they happened. Click any message.
     Colour says what decides there: <span class="kind k-data">DATA</span> <span class="kind k-net">NETWORK</span>
     <span class="kind k-code">CODE RULE</span> <span class="kind k-llm">LLM</span>.</p>
     <div class="seq">${svg}</div>`;
  document.querySelectorAll(".msg[data-href]").forEach((g) => g.addEventListener("click", () => { location.hash = g.dataset.href; }));
}

function renderStage(d, key) {
  const st = d.stages.find((s) => s.key === key);
  if (!st) { renderTrace(d); return; }
  crumbs(d, st);
  const i = d.stages.indexOf(st);
  const prev = d.stages[i - 1], next = d.stages[i + 1];
  const nav = d.stages.map((s) => `<a href="#/t/${encodeURIComponent(d.id)}/${s.key}" class="${s.key === key ? "cur" : ""}">
      <span class="dot k-${s.kind}"></span>${esc(s.title)}<span class="st ${s.status}">${s.status === "running" ? "…" : s.elapsed_s >= 1 ? s.elapsed_s.toFixed(0) + " s" : ""}</span></a>`).join("");
  let body = `<div class="shead"><h1>${esc(st.title)}</h1><span class="kind k-${st.kind}">${KIND_LABEL[st.kind]}</span>
      <span class="status ${st.status}">${esc(st.status)}</span></div>
    <div class="ssum">${esc(st.summary)}</div>`;
  if (d.staged && d.staged.length) body += stagedBlock(d);
  body += st.sections.map((s, n) => renderSection(s, `${key}:${n}`, n + 1)).join("");
  body += `<div class="pager">${prev ? `<a class="btn" href="#/t/${encodeURIComponent(d.id)}/${prev.key}">← ${esc(prev.title)}</a>` : "<span></span>"}
    <a class="btn" href="#/t/${encodeURIComponent(d.id)}">Sequence</a>
    ${next ? `<a class="btn" href="#/t/${encodeURIComponent(d.id)}/${next.key}">${esc(next.title)} →</a>` : "<span></span>"}</div>`;
  $("#view").innerHTML = `<div class="stagewrap"><nav class="snav">${nav}</nav><div>${body}</div></div>`;
  document.querySelectorAll("details[data-k]").forEach((el) => el.addEventListener("toggle", () => {
    if (el.open) openSet.add(el.dataset.k); else openSet.delete(el.dataset.k);
  }));
}

// ── sections ─────────────────────────────────────────────────────────────────
function fmt(v) {
  if (v === null || v === undefined) return "—";
  if (typeof v === "string") return v;
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") return String(v);
  return JSON.stringify(v);
}
function val(v) {
  if (v !== null && typeof v === "object" && !Array.isArray(v) && Object.keys(v).length > 4) return `<pre class="box">${esc(JSON.stringify(v, null, 1))}</pre>`;
  if (Array.isArray(v) && v.some((x) => x && typeof x === "object")) return `<pre class="box">${esc(JSON.stringify(v, null, 1))}</pre>`;
  if (typeof v === "string") return esc(v);
  return `<code>${esc(fmt(v))}</code>`;
}
function details(k, label, inner, openByDefault = false) {
  const open = openSet.has(k) || (openByDefault && !openSet.has("!" + k));
  return `<details data-k="${esc(k)}" ${open ? "open" : ""}><summary>${label}</summary>${inner}</details>`;
}
function codeRef(ref, k, label = "code") {
  if (!ref) return "";
  if (ref.missing) return `<div class="missing">⚠ ${esc(ref.missing)}</div>`;
  const lines = (ref.code || "").replace(/\n$/, "").split("\n");
  const pre = lines.map((l, i) => `<span class="ln ${ref.start + i === ref.focus ? "focus" : ""}"><i>${ref.start + i}</i>${esc(l)}</span>`).join("");
  return `<div class="code"><div class="ch"><span class="f">${esc(ref.file)}:${ref.start}–${ref.end}</span>${ref.name ? `<span class="muted">${esc(ref.name)}</span>` : ""}</div><pre>${pre}</pre></div>`;
}

function renderSection(s, k, n) {
  const T = (t, extra = "") => t ? `<h3>${esc(t)}${extra}</h3>` : "";
  const N = (t) => t ? `<div class="secnote">${esc(t)}</div>` : "";
  switch (s.type) {
    case "note":
      return `<div class="sec note ${esc(s.tone)}" data-n="${n}">${esc(s.body)}</div>`;
    case "kv":
      return `<div class="sec" data-n="${n}">${T(s.title)}<dl class="kv">${s.rows.map(([a, b]) => `<dt>${esc(a)}</dt><dd>${val(b)}</dd>`).join("")}</dl>${N(s.note)}</div>`;
    case "table":
      return `<div class="sec" data-n="${n}">${T(s.title)}<div class="tbl"><table><tr>${s.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>` +
        s.rows.map((r) => "<tr>" + r.map((c) => {
          const o = c !== null && typeof c === "object" && "v" in c ? c : { v: c };
          const long = typeof o.v === "string" && o.v.length > 60;
          return `<td class="${o.tone ? "t-" + o.tone : ""} ${long ? "wrap" : ""}">${esc(fmt(o.v))}</td>`;
        }).join("") + "</tr>").join("") + `</table></div>${N(s.note)}</div>`;
    case "text": {
      const long = (s.body || "").split("\n").length > 18;
      const pre = `<pre class="box">${esc(s.body || "(empty)")}</pre>`;
      return `<div class="sec" data-n="${n}">${T(s.title)}${long ? details(k, `show ${s.body.split("\n").length} lines`, pre, true) : pre}${N(s.note)}</div>`;
    }
    case "code":
      return `<div class="sec" data-n="${n}">${T(s.title, ` <span class="kind k-code">CODE</span>`)}${s.why ? `<p class="why">${esc(s.why)}</p>` : ""}
        ${details(k, s.ref && !s.ref.missing ? `${esc(s.ref.file)}:${s.ref.start}–${s.ref.end}` : "code", codeRef(s.ref, k), (s.ref?.end - s.ref?.start) < 26)}</div>`;
    case "rule":
      return `<div class="sec rule" data-n="${n}"><div class="rh"><h3 style="margin:0">${esc(s.name)}</h3>
          <span class="fired ${s.fired ? "y" : "n"}">${s.fired ? "APPLIED" : "NO EFFECT"}</span>
          ${s.defined ? `<span class="muted small">defined in ${esc(s.defined)}</span>` : ""}</div>
        <div class="cond">${esc(s.condition)}</div>
        <dl class="kv"><dt>read</dt><dd>${val(s.inputs)}</dd><dt>gave</dt><dd>${val(s.result)}</dd>
        ${s.effect ? `<dt>effect</dt><dd>${esc(s.effect)}</dd>` : ""}</dl>
        ${s.ref ? details(k, s.ref.missing ? "code (not found)" : `where: ${esc(s.ref.file)}:${s.ref.start}–${s.ref.end}`, codeRef(s.ref, k), false) : ""}</div>`;
    case "messages":
      return `<div class="sec msgs" data-n="${n}">${T(s.title)}` + s.msgs.map((m, i) => {
        if (m.role === "system") return `<div class="m system"><div class="mh">system prompt <span class="muted">${(m.content || "").length} chars</span></div>${details(k + ":sys", "show the system prompt", `<pre>${esc(m.content)}</pre>`)}</div>`;
        if (m.role === "user") return `<div class="m user"><div class="mh">user message <span class="muted">built by the harness</span></div><pre>${esc(m.content)}</pre></div>`;
        const r = m.reasoning ? details(k + ":r", `reasoning: ${m.reasoning.length} chars (returned separately; the harness does not see it)`,
          `<pre class="reason ${m.streaming && !m.content ? "typing" : ""}">${esc(m.reasoning)}</pre>`, !!m.streaming) : "";
        return `<div class="m assistant"><div class="mh">reply <span class="muted">${m.streaming ? "streaming…" : "what the harness receives (content)"}</span></div>${r}
          <pre class="${m.streaming && m.content ? "typing" : ""}">${esc(m.content || (m.streaming ? "" : "(empty content)"))}</pre></div>`;
      }).join("") + N(s.note) + "</div>";
    case "actions": {
      const chips = (lst) => `<div class="acts">${(lst || []).map((a) => `<span class="act ${esc(a.action || "sleep")}">${esc(a.action || "sleep")} ${esc(a.cell_id)}${a.reason ? ` <span class="r">${esc(a.reason)}</span>` : ""}</span>`).join("") || '<span class="muted small">(none)</span>'}</div>`;
      return `<div class="sec" data-n="${n}">${T(s.title)}${s.before ? `<div class="small muted">before</div>${chips(s.before)}<div class="small muted" style="margin-top:6px">after</div>` : ""}${chips(s.after)}${N(s.note)}</div>`;
    }
    case "chain": {
      const chip = (a, cls = "") => `<span class="act ${esc(a.action)} ${cls}">${esc(a.action)} ${esc(a.cell_id)}${a.reason ? ` <span class="r">${esc(a.reason)}</span>` : ""}</span>`;
      const list = (l) => `<div class="acts">${(l || []).map((a) => chip(a)).join("") || '<span class="muted small">(empty)</span>'}</div>`;
      return `<div class="sec chain" data-n="${n}">${T(s.title)}
        <div class="small muted">the Planner's parsed answer</div><div class="ends">${list(s.start)}</div>` +
        s.steps.map((r, i) => `<div class="step ${r.fired ? "on" : ""}"><div class="ic">${r.fired ? "●" : "○"}</div><div>
          <div class="nm">${esc(r.name)} <span class="fired ${r.fired ? "y" : "n"}">${r.fired ? "APPLIED" : "NO EFFECT"}</span></div>
          <div class="cd">${esc(r.condition)}</div>
          ${r.fired ? `<div class="diff">${r.removed.map((a) => chip({ ...a, reason: (r.rejected.find((x) => x.cell_id === a.cell_id) || {}).reason || "removed" }, "minus")).join("")}${r.added.map((a) => chip(a, "plus")).join("")}</div>` : ""}
          ${details(k + ":" + i, r.ref.missing ? "code (not found)" : `where: ${esc(r.ref.file)}:${r.ref.start}–${r.ref.end}`, codeRef(r.ref, k))}
        </div></div>`).join("") +
        `<div class="small muted" style="margin-top:8px">sent to Sim 1</div><div class="ends">${list(s.end)}</div></div>`;
    }
    case "flow":
      return `<div class="sec" data-n="${n}">${T(s.title)}<div class="flow">${s.steps.map((f, i) =>
        `${i ? '<span class="arr">→</span>' : ""}<div class="fs k-${esc(f.kind)}"><b>${esc(f.label)}</b><span>${esc(f.detail)}</span></div>`).join("")}</div></div>`;
    default:
      return `<div class="sec" data-n="${n}"><pre class="box">${esc(JSON.stringify(s, null, 1))}</pre></div>`;
  }
}

refreshMeta().then(route);
setInterval(refreshMeta, 15000);
