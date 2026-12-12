"""Run one scenario step of the full harness and record it as a trace (explainer v2).

    python -m explainer.step --scenario <id> --variant mock|ocudu|geo --out <trace.json>

Role in the harness: the recorder of explainer/ (the hw-code-explainer kit). It drives the same loop as
experiments/full_harness_vtzcycle (DayLoop.step -> AgentHarness.run_iteration) with the ops layer on, runs the
scenario's lead-in steps with the stand-in Planner and Validator (experiments/tune_policy), swaps in recording
LLM clients for the explained step, and records every message of that step from outside: hooks around the
functions where data enters (the network, the tools, the sources), rules decide (the policy engine, the ops
layer, the menu, governance), models answer (Planner, agent, Validator) and the network is changed (Sim 2).
Logic written inline in AgentHarness._step (the chain from the Planner's answer to Sim 1, veto-only, the
coordination locks, the mode) is mirrored here and checked against what the code returned. Nothing in the
harness is edited; staged inputs are changed in memory only and recorded with Trace.staged.

Shape (the kit's):
  1. header: the lanes and the plan (only the stages this scenario's configuration can have)
  2. hooks: installed once, active only during the explained step (B.on)
  3. lead-in and staging
  4. one DayLoop.step for the explained step
  5. stages emitted live from the hooks, in the order the harness runs them; mirrors as check sections
  6. verdict: scenarios.check
"""
from __future__ import annotations

import argparse
import copy
import functools
import json
import logging
import math
import os
import sys
import threading
import time
import traceback
from dataclasses import replace as dc_replace
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from explainer import scenarios as S  # noqa: E402
from explainer.hooks import replace as hook_replace  # noqa: E402
from explainer.trace import (Trace, chain, check as mirror, code, flow, items, kv, messages, note,  # noqa: E402
                             ref_block, ref_func, ref_text, rule, table, text)

H = "agent/harness.py"
C = "agent/context.py"
PR = "policies/energy/rules.yaml"
R = "experiments/full_harness_vtzcycle.py"
CM = "experiments/common.py"
OPS = "agent/ops.py"
GOV = "agent/governance.py"

LANES = [
    {"id": "runner", "title": "Runner", "sub": "DayLoop.step", "kind": "data"},
    {"id": "network", "title": "Network", "sub": "mock / oCUDU / geo twin", "kind": "io"},
    {"id": "ops", "title": "Ops layer", "sub": "agent/ops.py · NEW", "kind": "code"},
    {"id": "data", "title": "Tools & sources", "sub": "tools/", "kind": "data"},
    {"id": "policy", "title": "Policy engine", "sub": "policies/energy", "kind": "code"},
    {"id": "planner", "title": "Planner", "sub": "LLM / agent / solver", "kind": "model"},
    {"id": "harness", "title": "Harness rules", "sub": "agent/harness.py", "kind": "code"},
    {"id": "twin", "title": "Sim 1", "sub": "twin / mock", "kind": "io"},
    {"id": "validator", "title": "Validator", "sub": "LLM / code", "kind": "model"},
    {"id": "gov", "title": "Governance", "sub": "gate · NEW", "kind": "code"},
]

# Every stage a step can have, in the harness's order; `when` says which configuration has it.
PLAN = [
    {"key": "setup", "title": "Scenario and lead-in", "kind": "data", "frm": "runner", "to": "runner"},
    {"key": "observe", "title": "Measure the network", "kind": "io", "frm": "network", "to": "runner"},
    {"key": "verify", "title": "Verify the sleeping cells", "kind": "code", "frm": "runner", "to": "ops", "new": "ops"},
    {"key": "operator", "title": "Operator's events", "kind": "data", "frm": "runner", "to": "gov",
     "new": "governance", "when": "governance"},
    {"key": "intents", "title": "Intents to floors", "kind": "data", "frm": "runner", "to": "policy",
     "new": "intents", "when": "intents"},
    {"key": "tools", "title": "Tools and sources", "kind": "data", "frm": "data", "to": "policy"},
    {"key": "rules", "title": "Policy rules", "kind": "code", "frm": "policy", "to": "policy"},
    {"key": "shape", "title": "Ops layer shapes the guidance", "kind": "code", "frm": "policy", "to": "ops",
     "new": "ops"},
    {"key": "levers", "title": "Capacity levers", "kind": "code", "frm": "policy", "to": "policy", "new": "levers",
     "when": "levers"},
    {"key": "mode", "title": "Exceptions decide the mode", "kind": "code", "frm": "policy", "to": "planner",
     "new": "agentic", "when": "agentic"},
    {"key": "planner", "title": "Planner", "kind": "model", "frm": "harness", "to": "planner"},
    {"key": "menu", "title": "Harness rules before Sim 1", "kind": "code", "frm": "planner", "to": "harness"},
    {"key": "sim1", "title": "Sim 1: test", "kind": "io", "frm": "harness", "to": "twin"},
    {"key": "precheck", "title": "Pre-check per sector", "kind": "code", "frm": "twin", "to": "ops", "new": "ops"},
    {"key": "validator", "title": "Validator", "kind": "model", "frm": "harness", "to": "validator"},
    {"key": "veto", "title": "Veto-only and fail-closed", "kind": "code", "frm": "validator", "to": "harness"},
    {"key": "gate", "title": "Coordination and governance", "kind": "code", "frm": "harness", "to": "gov",
     "new": "governance", "when": "gate"},
    {"key": "sim2", "title": "Sim 2: apply", "kind": "io", "frm": "gov", "to": "network"},
    {"key": "account", "title": "Energy booked", "kind": "code", "frm": "network", "to": "ops", "new": "ops"},
    {"key": "log", "title": "Trace and log", "kind": "data", "frm": "runner", "to": "runner", "new": "observability"},
    {"key": "outcome", "title": "Outcome", "kind": "code", "frm": "runner", "to": "runner"},
]


# ── the explained step's state, shared by the hooks ──────────────────────────

class Box:
    """What the hooks record during the explained step. on: the hooks record and emit only while it is True
    (the lead-in runs through them untouched); phase: where the step is (observe, assemble, agent_tool, ...)."""

    def __init__(self) -> None:
        """Empty state: nothing recorded, hooks off."""
        self.on = False
        self.phase = ""
        self.tr: Trace | None = None
        self.sc: dict = {}
        self.variant = ""
        self.loop = None
        self.harness = None
        self.scenario = None
        self.calls: dict[str, list] = {}       # recorded calls by name
        self.emitted: set[str] = set()
        self.result: dict = {}                 # what check() reads
        self.mock_q: list[dict] = []           # mock_rsg queries, by phase
        self.geo_q: list[dict] = []            # geo twin reports (GeoSimulation.query), by phase
        self.ocudu: list[dict] = []            # oCUDU transport calls
        self.parse: list[dict] = []            # oCUDU parse_reports summaries
        self.users: list[dict] = []            # oCUDU users_per_cell calls
        self.twin: list[dict] = []             # twin predictions
        self.sim1_n = 0

    def rec(self, name: str, **data) -> dict:
        """Record one call under `name`; returns the record."""
        d = dict(data)
        self.calls.setdefault(name, []).append(d)
        return d

    def last(self, name: str) -> dict | None:
        """The last recorded call under `name`, or None."""
        lst = self.calls.get(name) or []
        return lst[-1] if lst else None


B = Box()


def around(owner, attr: str, fn):
    """Wrap owner.attr (and its module-level aliases) so that fn(real, *args, **kwargs) runs instead while the
    explained step runs (B.on); otherwise the real function runs untouched. __wrapped__ keeps ref_func on the
    real source."""
    real = getattr(owner, attr)

    @functools.wraps(real)
    def wrapper(*args, **kwargs):
        """Pass through outside the explained step; the explainer's hook inside it."""
        if not B.on:
            return real(*args, **kwargs)
        return fn(real, *args, **kwargs)
    wrapper.__wrapped__ = real
    hook_replace(owner, attr, wrapper)
    return real


# ── small helpers ────────────────────────────────────────────────────────────

def name_of(c) -> str:
    """A cell id with its sector name, e.g. "4 gNB02/C2"."""
    keys = B.result.get("keys") or []
    try:
        c = int(c)
    except (TypeError, ValueError):
        return str(c)
    return f"{c} {keys[c]}" if 0 <= c < len(keys) else str(c)


def act(a: dict, note_: str | None = None, tone: str = "") -> dict:
    """An action as a chip: "sleep 4 gNB02/C2", the lever and state for a capacity action."""
    if a.get("action") == "set":
        label = f"set {name_of(a['cell_id'])} {a.get('lever')}={a.get('state')}"
    else:
        label = f"{a.get('action')} {name_of(a.get('cell_id'))}"
    rid = a.get("rejected_by") or a.get("rule_id")
    d = {"label": label, "note": note_ if note_ is not None else (rid or ""), "tone": tone}
    if S.new_of(rid):
        d["new"] = S.new_of(rid)
    return d


def akey(a: dict) -> tuple:
    """An action's identity for the mirrors: (action, cell, lever, state)."""
    return (a.get("action"), int(a.get("cell_id")), a.get("lever"), a.get("state"))


def keys_of(lst) -> list:
    """The identities of a list of actions as short strings ("sleep 4", "set 3 rf_channels=2T"), in order."""
    out = []
    for a in lst or []:
        k = akey(a)
        out.append(f"{k[0]} {k[1]}" if k[0] in ("sleep", "wake") and k[2] in (None, "carrier_sleep")
                   else f"{k[0]} {k[1]} {k[2]}={k[3]}")
    return out


def rule_cell(rid: str) -> dict:
    """A rule id as a table cell, with the NEW chip of the change that added it."""
    d = {"v": rid}
    if S.new_of(rid):
        d["new"] = S.new_of(rid)
    return d


def rule_ref(rid: str) -> dict:
    """The rule's definition in policies/energy/rules.yaml."""
    r = ref_text(PR, f"id: {rid}", 0, 6)
    if r.get("missing"):
        r = ref_text(PR, f"{{id: {rid}", 0, 0)
    return r


def paragraph(block: str, prefix: str) -> str:
    """The paragraph of a prompt block that starts with prefix (blank-line separated)."""
    for para in (block or "").split("\n\n"):
        p = para.strip("\n")
        if p.startswith(prefix):
            return p
    return ""


def hhmm(i: int) -> str:
    """Step index from midnight to "HH:MM"."""
    return f"{(15 * i) // 60:02d}:{(15 * i) % 60:02d}"


def index_of(t: str) -> int:
    """"HH:MM" to the step index from midnight."""
    return (int(t[:2]) * 60 + int(t[3:])) // 15


def data_file(name: str) -> tuple[str, str]:
    """(repo-relative path, provenance) of a tool's data file."""
    from tools.data_dir import DATA_DIR
    p = DATA_DIR / name
    rel = str(p.relative_to(ROOT)) if str(p).startswith(str(ROOT)) else str(p)
    prov = "synthetic: written by generators/ (python generators/generate_all.py)"
    pj = DATA_DIR / "PROVENANCE.json"
    if pj.exists():
        try:
            prov = json.loads(pj.read_text()).get(name, prov) + "  (data/ocudu/PROVENANCE.json, ocudu_rsg/build_data.py)"
        except ValueError:
            pass
    return rel, prov


# ── LLM clients: a recorder of the real endpoint, and a staged stub ──────────

class RecordingLLM:
    """An OpenAI-compatible chat client with the surface agent/llm_call uses (invoke, bind, openai_api_base,
    model_name). It sends what experiments/common.get_local_llm's ChatOpenAI sends (the local vLLM, key "EMPTY",
    temperature 0.1, LLM_MAX_TOKENS, the reply's JSON Schema when bound), streams it, and records the request,
    the reasoning vLLM returns separately, the answer, the token counts and the time. The harness gets what
    ChatOpenAI would give it: content, finish_reason and token usage."""

    def __init__(self, role: str) -> None:
        """A recorder for one role (planner or validator) on LOCAL_LLM_URL with LLM_MODEL (or the server's
        first model)."""
        from openai import OpenAI
        self.role = role
        self.openai_api_base = os.getenv("LOCAL_LLM_URL", "http://localhost:8000/v1").rstrip("/")
        self.model_name = os.getenv("LLM_MODEL", "") or self._first_model()
        self.max_tokens = int(os.getenv("LLM_MAX_TOKENS", "16384"))
        self.timeout = float(os.getenv("LLM_TIMEOUT", "300"))
        self.client = OpenAI(base_url=self.openai_api_base, api_key="EMPTY", timeout=self.timeout)
        self.calls: list[dict] = []
        self.on_start = None         # callback(messages) when a call starts
        self.on_update = None        # callback(call) while it streams
        self.response_format = None  # set by bind()

    def _first_model(self) -> str:
        """The first model the server lists (what get_local_llm picks without LLM_MODEL)."""
        import urllib.request
        with urllib.request.urlopen(f"{self.openai_api_base}/models", timeout=5) as r:
            return json.load(r)["data"][0]["id"]

    def bind(self, response_format=None, **_):
        """The same recorder (same calls list) asking the endpoint to enforce a reply's JSON Schema, as
        agent/llm_call does with ChatOpenAI.bind."""
        bound = copy.copy(self)
        bound.response_format = response_format
        return bound

    def invoke(self, msgs: list[dict]):
        """One streamed chat completion; returns what ChatOpenAI.invoke would."""
        rf = self.response_format
        call = {"role": self.role, "endpoint": self.openai_api_base, "model": self.model_name, "temperature": 0.1,
                "max_tokens": self.max_tokens, "messages": msgs, "reasoning": "", "content": "",
                "finish_reason": None, "usage": None, "elapsed_s": None, "t0": time.time(),
                "schema": (rf or {}).get("json_schema", {}).get("name") if rf else None}
        self.calls.append(call)
        if self.on_start:
            self.on_start(msgs)
        stream = self.client.chat.completions.create(
            model=self.model_name, messages=msgs, temperature=0.1, max_tokens=self.max_tokens, stream=True,
            stream_options={"include_usage": True}, **({"response_format": rf} if rf else {}))
        for chunk in stream:
            if chunk.usage:
                call["usage"] = chunk.usage.model_dump()
            for ch in chunk.choices or []:
                d = ch.delta
                extra = d.model_extra or {}
                r = getattr(d, "reasoning", None) or getattr(d, "reasoning_content", None) \
                    or extra.get("reasoning") or extra.get("reasoning_content")
                if r:
                    call["reasoning"] += r
                if d.content:
                    call["content"] += d.content
                if ch.finish_reason:
                    call["finish_reason"] = ch.finish_reason
            call["elapsed_s"] = round(time.time() - call["t0"], 1)
            if self.on_update:
                self.on_update(call)
        call["elapsed_s"] = round(time.time() - call["t0"], 1)
        if self.on_update:
            self.on_update(call)
        u = call["usage"] or {}
        return SimpleNamespace(content=call["content"], response_metadata={"finish_reason": call["finish_reason"]},
                               usage_metadata={"input_tokens": u.get("prompt_tokens"),
                                               "output_tokens": u.get("completion_tokens")})


class StubLLM:
    """A staged Planner: answers a fixed text without calling a model (no bind: plain text, as a client
    without structured output)."""
    model_name = "staged"
    openai_api_base = "(staged: no call)"

    def __init__(self, reply: str, role: str = "planner") -> None:
        """The fixed reply and the role it stands in for."""
        self.reply, self.role = reply, role
        self.calls: list[dict] = []
        self.on_start = self.on_update = None

    def invoke(self, msgs):
        """Record the request and return the fixed reply."""
        call = {"role": self.role, "endpoint": self.openai_api_base, "model": "stub", "messages": msgs,
                "reasoning": "", "content": self.reply, "finish_reason": "staged", "usage": None, "elapsed_s": 0.0,
                "schema": None}
        self.calls.append(call)
        if self.on_start:
            self.on_start(msgs)
        if self.on_update:
            self.on_update(call)
        return SimpleNamespace(content=self.reply, response_metadata={"finish_reason": "stop"}, usage_metadata=None)


def streamer(st: dict, sec: dict, idx: int = 2):
    """(on_start, on_update) callbacks that fill a messages section while a call streams; writes throttled."""
    last = [0.0]

    def on_start(msgs):
        """The request as sent: the user message the code built."""
        sec["msgs"][idx - 1] = {"role": "user", "content": msgs[-1]["content"]}
        B.tr.write()

    def on_update(call):
        """The reply so far, and the reasoning, at most every 0.8 s."""
        sec["msgs"][idx] = {"role": "assistant", "content": call["content"], "reasoning": call["reasoning"],
                            "streaming": call.get("finish_reason") is None}
        st["summary"] = f"{call['role']} answering… {call.get('elapsed_s') or 0:.0f} s, " \
                        f"{len(call['reasoning']) + len(call['content'])} chars"
        if time.time() - last[0] > 0.8 or call.get("finish_reason") is not None:
            last[0] = time.time()
            B.tr.write()
    return on_start, on_update


def call_kv(call: dict | None, extra: list | None = None) -> dict:
    """The LLM call as a key/value section."""
    if not call:
        return kv("The LLM call", [("call", "none")])
    u = call.get("usage") or {}
    return kv("The LLM call", [
        ("endpoint", call.get("endpoint")), ("model", call.get("model")),
        ("reply schema enforced", call.get("schema") or "none (plain text)"),
        ("temperature / max_tokens", f"{call.get('temperature')} / {call.get('max_tokens')}"),
        ("time", f"{call.get('elapsed_s')} s"),
        ("tokens in / out", f"{u.get('prompt_tokens', '?')} / {u.get('completion_tokens', '?')}"),
        ("finish reason", call.get("finish_reason")),
        ("reasoning", f"{len(call.get('reasoning') or '')} chars, returned separately by vLLM's reasoning "
                      "parser; the harness never sees it (ChatOpenAI keeps only the content)"),
        *(extra or [])])


# ── backend recorders (observe, Sim 1, Sim 2) ────────────────────────────────

def install_mock_recorders() -> None:
    """Record mock_rsg's report queries during the explained step (the tables a simulation returns)."""
    import mock_rsg.scenario as ms
    real = ms.MockSimulation.query

    def query(self, table_, start=0, stop=10):
        """MockSimulation.query, recorded with the UE count, the sleeping set and the calibration."""
        df = real(self, table_, start, stop)
        if B.on:
            B.mock_q.append({"phase": B.phase, "table": table_, "n_ues": self._n_ues,
                             "sleeping": sorted(self._sleeping), "cal": self._cal, "df": df})
        return df
    query.__wrapped__ = real
    ms.MockSimulation.query = query


def install_geo_recorders() -> None:
    """Record the geo twin's reports during the explained step: the time, level, sleeping set, the previous
    step's state it hands over from, and the merged report (geo_twin/twin.GeoSimulation.query)."""
    import geo_twin.twin as gt
    import pandas as pd
    real = gt.GeoSimulation.query

    def query(self, table_, start=0, stop=10):
        """GeoSimulation.query, recorded with what the twin evaluated."""
        df = real(self, table_, start, stop)
        if B.on and table_ == "CellReports":
            res = self._evaluated()
            B.geo_q.append({"phase": B.phase, "ts": str(self._ts), "ratio": self._ratio,
                            "sleeping": sorted(self._sleeping), "caps": dict(self._caps),
                            # the state handed over from: as run_for passes it (the replayed set when nothing new)
                            "baseline": sorted((self._baseline or (set(self._sleeping), dict(self._caps)))[0]),
                            "base_caps": dict((self._baseline or (set(self._sleeping), dict(self._caps)))[1]),
                            "summary": dict(res.summary), "cell": res.cell.copy(), "ue": res.ue.copy(),
                            "day": self._twin.day_key(self._ts),
                            "samples_ts": str(pd.Timestamp(self._ts) + pd.Timedelta(seconds=self._t)),
                            "samples": self._twin.sample_hours(pd.Timestamp(self._ts) + pd.Timedelta(seconds=self._t)),
                            "twin": self._twin, "mult": dict(self._mult)})
        return df
    query.__wrapped__ = real
    gt.GeoSimulation.query = query


def explain_geo(st: dict, phase: str) -> None:
    """Where the geo twin's report came from: the day's people, the users, their cells and channels, the
    scheduler, the three snapshots; with a recomputation of the same report (the twin is deterministic, which
    is what lets Sim 1 and Sim 2 of a step see the same people)."""
    import geo_twin.network as gn
    import geo_twin.people as gp
    import geo_twin.twin as gt
    tr = B.tr
    q = next((x for x in reversed(B.geo_q) if x["phase"] == phase), None)
    tr.add(st, flow("Where the numbers come from (the geo twin)", [
        {"label": "people.day_for", "detail": "the day's 3000 people: schedules, travel, sessions", "kind": "data"},
        {"label": "connected_users", "detail": "who is active now: 200 × level × the day's level", "kind": "code"},
        {"label": "evaluate", "detail": "cell by signal + hysteresis, SINR, CQI, proportional fair", "kind": "code"},
        {"label": "report", "detail": "3 snapshots, 5 min apart: gauges averaged, handovers summed", "kind": "code"},
        {"label": "_compute_kpis", "detail": "per sector: N1 PRB, N12 PRB, users' Mbit/s", "kind": "code"}]))
    if q:
        g, day = q["summary"], gp.day_for(q["twin"].world, q["day"])
        tr.add(st, kv("How the twin produced this report", [
            ("day", f"{q['day']} ({day.daytype}, level {day.level}{', ' + ', '.join(e['name'] for e in day.events) if day.events else ''})"),
            ("time and level", f"{q['ts']} · load ratio {q['ratio']:.2f}"),
            ("snapshots (hours)", [round(h, 3) for h in q["samples"]]),
            ("N1 cells asleep in this simulation", q["sleeping"] or "(none)"),
            ("state handed over from (the previous step)", q["baseline"] or "(all awake)"),
            ("people present / connected / active data users", f"{g.get('present')} / {g.get('connected')} / {g.get('data_users')}"),
            ("mean CQI · share at CQI 6 or less", f"{g.get('cqi_mean')} · {g.get('cqi_low_share')}"),
            ("handovers (forced by a sleep, failed) · link failures", f"{g.get('handovers')} ({g.get('forced_handovers')}, "
                                                                      f"{g.get('ho_failures')}) · {g.get('rlf')}"),
            ("users without service (stranded by a sleep)", f"{g.get('unserved')} ({g.get('stranded')})"),
            ("users in a vehicle", g.get("in_vehicle")),
            ("se_scale (fitted to VIAVI)", round(q["twin"].se_scale, 3))]))
        c = q["cell"]
        n1 = c[c["Viavi.Cell.Name"].str.contains("/N1/")]
        tr.add(st, table("Per N1 cell (the twin's own columns next to VIAVI's)",
                         ["cell", "asleep", "PRB %", "active users", "mean CQI", "HO out", "HO in", "link failures"],
                         [[r["Viavi.Cell.Name"], int(r["Viavi.isEnergySaving"]),
                           {"v": r["RRU.PrbTotDl"], "tone": "hi" if r["RRU.PrbTotDl"] >= 60 else ""},
                           round(r["DRB.MeanActiveUeDl"], 1), None if r["Geo.CqiMean"] != r["Geo.CqiMean"] else r["Geo.CqiMean"],
                           r["Geo.HoOut"], r["Geo.HoIn"], r["Geo.Rlf"]] for _, r in n1.iterrows()],
                         note="Averaged over the three snapshots; handovers and link failures summed over them. A sleeping "
                              "cell's HO out are its users leaving it: forced handovers."))
        ue = q["ue"]
        if len(ue):
            hist = ue["Geo.CQI"].value_counts().sort_index()
            tr.add(st, table(f"The {len(ue)} data users by CQI (UEReports rows)", ["CQI", "users", "mean Mbit/s"],
                             [[int(k), int(v), round(float(ue.loc[ue["Geo.CQI"] == k, "DRB.UEThpDl"].mean()), 2)]
                              for k, v in hist.items()],
                             note="CQI 0: a user a sleep left without service, reported with 0 Mbit/s on the cell it would use."))
        # mirror: the same report again, outside the harness
        tw = q["twin"]
        again = tw.evaluate(__import__("pandas").Timestamp(q["samples_ts"]), q["ratio"], set(q["sleeping"]), q["caps"],
                            q["mult"] or None, (set(q["baseline"]), q["base_caps"]))
        tr.add(st, mirror("The report recomputed outside the harness (same people, same draws)",
                          round(float(again.cell["RRU.PrbTotDl"].sum()), 2), round(float(c["RRU.PrbTotDl"].sum()), 2),
                          "sum of the PRB % of every cell"))
    tr.add(st, code("Twin.evaluate: the day, the snapshots, the previous step", ref_func(gt.Twin.evaluate)),
           code("network.report: snapshots merged as a 15-minute counter", ref_func(gn.report)),
           code("network.evaluate: selection, link, scheduler, counters", ref_func(gn.evaluate, max_lines=60)))


def install_ocudu_recorders(scenario) -> None:
    """Record the oCUDU transport's commands, the DU report parsing, the users per cell and the twin's
    predictions during the explained step."""
    import ocudu_rsg.scenario as osc
    t = scenario.transport

    class RecT:
        """The scenario's transport, with each command recorded under the step's phase."""

        def __getattr__(self, name):
            """Anything not recorded: the real transport's."""
            return getattr(t, name)

        def du_command(self, cmd):
            """A DU remote-control command (test_mode_traffic_set, cell lock/unlock)."""
            if B.on:
                B.ocudu.append({"phase": B.phase, "call": "du_command", "cmd": cmd, "t": time.time()})
            return t.du_command(cmd)

        def set_cell(self, cgi, on):
            """A CU-CP cell activation or deactivation."""
            if B.on:
                B.ocudu.append({"phase": B.phase, "call": "set_cell", "cgi": cgi, "on": on, "t": time.time()})
            return t.set_cell(cgi, on)

        def du_metrics(self, seconds):
            """The DU's JSON reports over a window."""
            out = t.du_metrics(seconds)
            if B.on:
                B.ocudu.append({"phase": B.phase, "call": "du_metrics", "seconds": seconds, "n": len(out),
                                "t": time.time()})
            return out

        def wait(self, s):
            """A settle wait."""
            if B.on:
                B.ocudu.append({"phase": B.phase, "call": "wait", "seconds": s})
            return t.wait(s)
    scenario.transport = RecT()
    real_parse, real_users, real_twin = osc.parse_reports, osc.users_per_cell, osc.TwinSession.run_for

    def parse_reports(topo, reports, users, locked, *a, **k):
        """parse_reports, with a per-cell summary of what it read and gave."""
        ue, cell = real_parse(topo, reports, users, locked, *a, **k)
        if B.on:
            rows = []
            for c in topo.cells:
                slots = [cm.get("cell_metrics", {}).get("pdsch_prbs_used_per_tdd_slot_idx") or []
                         for m in reports for cm in m.get("cells", []) if cm.get("cell_metrics", {}).get("pci") == c.pci]
                rates = [sum(u.get("dl_brate", 0.0) for u in cm.get("ue_list", []))
                         for m in reports for cm in m.get("cells", []) if cm.get("cell_metrics", {}).get("pci") == c.pci]
                width = max((len(r) for r in slots), default=0)
                dl_idx = [i for i in range(width) if any(i < len(r) and r[i] > 0 for r in slots)]
                vals = [r[i] for r in slots for i in dl_idx if i < len(r)]
                prow = cell[cell["Viavi.Cell.Name"] == c.name].iloc[0]
                rows.append({"name": c.name, "pci": c.pci, "reports": len(slots), "dl_slots": len(dl_idx),
                             "mean_prbs": round(sum(vals) / len(vals), 1) if vals else 0.0,
                             "nof_prb": topo.layers[c.layer]["nof_prb"], "prb_pct": float(prow["RRU.PrbTotDl"]),
                             "dl_mbps": round(sum(rates) / max(1, len(rates)) / 1e6, 1) if rates else 0.0,
                             "users": round(users.get(c.name, 0.0), 1), "locked": c.name in locked})
            B.parse.append({"phase": B.phase, "n_reports": len(reports), "rows": rows,
                            "sample": reports[-1] if reports else None})
        return ue, cell

    def users_per_cell(topo, ratio, sleeping, *a, **k):
        """users_per_cell, recorded: the load ratio and the sleeping set in, the users per cell out."""
        out = real_users(topo, ratio, sleeping, *a, **k)
        if B.on:
            B.users.append({"phase": B.phase, "ratio": ratio, "sleeping": sorted(sleeping), "users": out})
        return out

    def twin_run(self, duration):
        """TwinSession.run_for, recorded: the twin's capacities and its predicted cell table."""
        real_twin(self, duration)
        if B.on:
            B.twin.append({"phase": B.phase, "sleeping": sorted(self.sleeping), "capacity": dict(self.twin.capacity),
                           "cells": self._cell.to_dict("records")})
    parse_reports.__wrapped__, users_per_cell.__wrapped__, twin_run.__wrapped__ = real_parse, real_users, real_twin
    osc.parse_reports, osc.users_per_cell, osc.TwinSession.run_for = parse_reports, users_per_cell, twin_run


def cmd_rows(cmds) -> list[list]:
    """oCUDU transport calls as table rows, with the cell name for each NCI."""
    topo = B.scenario.topo
    names = {topo.cgi(c)["nci"]: c.name for c in topo.cells}
    rows = []
    for c in cmds:
        if c["call"] == "set_cell":
            nci = c["cgi"].get("nci")
            rows.append([c["call"], f"{'activate (wake)' if c['on'] else 'deactivate (sleep)'} {names.get(nci, '?')}"])
        else:
            cmd = c["cmd"]
            rows.append([c["call"], f"test_mode_traffic_set active_ues={cmd.get('active_ues')}"
                         if cmd.get("cmd") == "test_mode_traffic_set" else json.dumps(cmd)[:160]])
    return rows


def abridge(m: dict) -> dict:
    """One DU report reduced to the fields parse_reports reads."""
    out = {k: v for k, v in m.items() if k != "cells"}
    out["cells"] = []
    for c in m.get("cells", [])[:2]:
        cm = c.get("cell_metrics", {})
        keep = {k: cm[k] for k in ("pci", "pdsch_prbs_used_per_tdd_slot_idx", "nof_prb") if k in cm}
        keep["…"] = f"{len(cm) - len(keep)} other fields not read by parse_reports"
        out["cells"].append({"cell_metrics": keep, "ue_list": f"[{len(c.get('ue_list', []))} UEs]"})
    out["cells"].append(f"... {len(m.get('cells', []))} cells in all")
    return out


def kpi_table(kpis: dict, title: str) -> dict:
    """The KPI dict per sector as a table."""
    return table(title, ["cell_id", "sector", "N1 PRB %", "N12 PRB %", "users Mbit/s", "UEs", "N1 asleep"],
                 [[i, k, s.get("n1_prb"), s.get("n12_prb"), round(s.get("avg_qos", 0.0), 2), s.get("ue_reports", "-"),
                   {"v": s.get("n1_sleeping"), "tone": "hi" if s.get("n1_sleeping") else ""}]
                  for i, (k, s) in enumerate(sorted(kpis["per_site"].items()))],
                 note=f"avg_throughput_mbps = {kpis.get('avg_throughput_mbps')} (mean per-user DL throughput). The "
                      "sorted sector keys give the integer cell ids the rules and the LLMs use.")


def explain_network(st: dict, phase: str, kpis: dict) -> None:
    """Where a measurement came from: the mock's tables, or oCUDU's commands, DU reports and parsing."""
    import experiments.common as common
    tr = B.tr
    if B.variant == "geo":
        explain_geo(st, phase)
    elif B.variant == "mock":
        import mock_rsg.scenario as ms
        q = next((x for x in reversed(B.mock_q) if x["phase"] == phase and x["table"] == "CellReports"), None)
        tr.add(st, flow("Where the numbers come from", [
            {"label": "Mock RSG", "detail": "mock_rsg/scenario.py, calibrated on 9 VIAVI runs", "kind": "io"},
            {"label": "CellReports / UEReports", "detail": "VIAVI-shaped tables", "kind": "data"},
            {"label": "_compute_kpis", "detail": "per sector: N1 PRB, N12 PRB, users' Mbit/s", "kind": "code"},
            {"label": "_kpi_to_text_viavi", "detail": "the table in the prompt", "kind": "code"}]))
        if q:
            cal = q["cal"] or {}
            key = ",".join(str(i) for i, c in enumerate(ms._N1_NAMES) if c in q["sleeping"])
            logged = cal.get("tp_by_sleeping_set_mbps", {})
            tr.add(st, kv("How the mock produced this report", [
                ("radio model", "VIAVI-calibrated (mock_rsg/viavi_calibration.json)" if cal else "analytic formula"),
                ("UEs in the simulation", f"{q['n_ues']} (base 200 × the phase's load ratio)"),
                ("N1 cells asleep (sleeping-set key)", key or "(none)"),
                ("throughput", ("the value VIAVI logged for exactly this sleeping set" if key in logged else
                                "interpolated over the number of sleeping cells (no VIAVI run had this set)")
                 if cal else "formula _tp_per_ue")]))
        tr.add(st, code("Mock: per-cell report", ref_func(ms.MockSimulation._cell_reports)))
    else:
        import ocudu_rsg.scenario as osc
        cmds = [c for c in B.ocudu if c["phase"] == phase and c["call"] in ("set_cell", "du_command")]
        p = next((x for x in reversed(B.parse) if x["phase"] == phase), None)
        u = next((x for x in reversed(B.users) if x["phase"] == phase), None)
        tr.add(st, flow("Where the numbers come from", [
            {"label": "users_per_cell", "detail": "load ratio + sleeping set → users per cell", "kind": "code"},
            {"label": "test_mode_traffic_set", "detail": "DU test UEs per cell", "kind": "io"},
            {"label": "oCUDU DU scheduler", "detail": "real PDSCH scheduling, 1 s JSON reports", "kind": "io"},
            {"label": "parse_reports", "detail": "PRB % and per-user Mbit/s in VIAVI's columns", "kind": "code"},
            {"label": "_compute_kpis", "detail": "per sector", "kind": "code"}]))
        if cmds:
            tr.add(st, table("Commands sent to oCUDU", ["call", "what"], cmd_rows(cmds),
                             note="LiveSession.run_for: wake first, move the users with test_mode_traffic_set, then "
                                  "lock the cells that are now empty; then settle and measure."))
        if u:
            tr.add(st, table(f"Offered users per cell (load ratio {u['ratio']:.2f})", ["cell", "users"],
                             [[k, round(v, 1)] for k, v in u["users"].items()]))
        if p:
            tr.add(st, table(f"DU reports → KPIs ({p['n_reports']} reports of 1 s)",
                             ["cell", "pci", "reports", "DL slots", "mean PDSCH PRBs", "nof_prb", "PRB %", "DL Mbit/s",
                              "users", "locked"],
                             [[r["name"], r["pci"], r["reports"], r["dl_slots"], r["mean_prbs"], r["nof_prb"],
                               {"v": r["prb_pct"], "tone": "hi"}, r["dl_mbps"], r["users"], r["locked"]]
                              for r in p["rows"]]))
            if p.get("sample"):
                tr.add(st, text("One raw DU report (the last of the window, abridged)",
                                json.dumps(abridge(p["sample"]), indent=1, ensure_ascii=False)))
        if (kpis.get("extra") or {}).get("server_power"):
            tr.add(st, kv("Measured on the DU server (power meters)", kpis["extra"]["server_power"]))
        tr.add(st, code("oCUDU: reports to KPI tables", ref_func(osc.parse_reports)),
               code("oCUDU: one observation or Sim 2", ref_func(osc.LiveSession.run_for)))
    tr.add(st, kpi_table(kpis, "KPIs per sector (what _compute_kpis returns)"),
           code("Report tables to the KPI dict", ref_func(common._compute_kpis)))


# ── stage: observe (and the staging on the measurement) ──────────────────────

def stage_observe(real, actions):
    """DayLoop's sim_test_fn([]) at the start of the step: the measurement, and any staging on it."""
    import experiments.common as common
    if B.emitted & {"observe"}:
        return real(actions)
    B.emitted.add("observe")
    B.phase = "observe"
    tr, sc, loop, h = B.tr, B.sc, B.loop, B.harness
    pol = h.policy
    with tr.stage("observe") as st:
        summary, kpis = real(actions)
        keys = sorted(kpis["per_site"])
        B.result["keys"] = keys
        B.result["names"] = {str(i): k for i, k in enumerate(keys)}
        explain_network(st, "observe", kpis)
        stages = set(sc["stage"])
        tp = kpis.get("avg_throughput_mbps", 0.0)
        intent = float(loop.operator_intent.split()[0])
        if "neighbour_hot" in stages:
            stage_neighbour_hot(kpis)
        if "coverage_hot" in stages:
            asleep = [j for j, k in enumerate(keys) if kpis["per_site"][k]["n1_sleeping"]]
            if asleep:
                c = asleep[0]
                k = keys[c]
                old = kpis["per_site"][k]["n12_prb"]
                kpis["per_site"][k]["n12_prb"] = 93.0
                tr.staged(f"Coverage (N12) PRB of {k}, whose capacity cell {c} sleeps", "the measured KPIs",
                          f"{old}%", f"93% (over coverage_prb_max {h.ops.cfg.coverage_prb_max:g}%)")
                B.result["staged_cell"] = c
        if "auto_intent_guard" in stages and tp >= intent * pol.throughput_headroom:
            new = math.ceil(tp / pol.throughput_headroom * 10 + 1) / 10
            set_intent(new, f"measured {tp:.2f} Mbit/s had more than {(pol.throughput_headroom - 1) * 100:.0f}% "
                            f"headroom over {intent:g}")
        if "auto_intent_qos" in stages and tp >= intent:
            new = math.ceil(tp * 10 + 2) / 10
            set_intent(new, f"measured {tp:.2f} Mbit/s already met {intent:g}")
        if "auto_floor" in stages:
            stage_floor(kpis)
        intent = float(loop.operator_intent.split()[0])
        sleeping = [j for j, k in enumerate(keys) if kpis["per_site"][k]["n1_sleeping"]]
        wake = sorted(sleeping, key=lambda j: kpis["per_site"][keys[j]]["n12_prb"], reverse=True) \
            if kpis.get("avg_throughput_mbps", 0) < intent else []
        tr.add(st, text("The KPI table the Planner reads (\"### Current Network KPIs\")", common._kpi_to_text_viavi(kpis)),
               rule("Reactive wake candidates (the runner's)", "avg_throughput_mbps < intent → every sleeping cell, "
                    "the fullest coverage cell first", {"avg_throughput_mbps": kpis.get("avg_throughput_mbps"),
                                                        "intent": intent, "sleeping": sleeping},
                    wake, bool(wake), ref_text(R, "Reactive wake candidates", 0, 7), R,
                    "the harness wakes them when the Planner proposes no sleep (gr.qos_wake)"))
        B.result.update(tp=round(tp, 3), intent=intent, headroom=pol.throughput_headroom,
                        sleeping_before=sleeping, util={str(j): kpis["per_site"][k]["n1_prb"] for j, k in enumerate(keys)})
        st["summary"] = (f"{tp:.2f} Mbit/s per user · {len(sleeping)}/{len(keys)} capacity cells asleep · "
                         f"N1 PRB {min(B.result['util'].values()):.0f}–{max(B.result['util'].values()):.0f}%")
    B.phase = "step"
    return summary, kpis


def set_intent(mbps: float, why: str) -> None:
    """Stage the operator intent (the runner's, the harness's and the ops layer's copies)."""
    loop, h = B.loop, B.harness
    old = loop.operator_intent
    new = f"{mbps:g} Mbps"
    B.tr.staged("Operator intent", "DayLoop.operator_intent, AgentHarness.operator_intent, OpsLayer.intent_mbps",
                old, f"{new} ({why})")
    loop.operator_intent = h.operator_intent = new
    if h.ops:
        h.ops.intent_mbps = mbps


def stage_floor(kpis: dict) -> None:
    """Raise downtown's floor in memory when no downtown sector is near it (staged if needed)."""
    from agent.intent import sectors_of
    h, pol = B.harness, B.harness.policy
    keys = sorted(kpis["per_site"])
    intents = h.intents
    i = next((x for x in intents.intents if x.id == "qos-downtown"), None)
    if i is None:
        return
    secs = set(sectors_of(i.scope, keys))
    qos = {k: kpis["per_site"][k]["avg_qos"] for k in secs if kpis["per_site"][k].get("avg_qos")}
    if not qos or min(qos.values()) < i.target * pol.throughput_headroom:
        return                              # natural: a downtown sector is near its floor
    k_min = min(qos, key=qos.get)
    new = math.ceil((qos[k_min] / pol.throughput_headroom + 0.15) * 10) / 10
    B.tr.staged("Downtown's floor (intent qos-downtown)", "the IntentSet and its sector override in memory",
                f"{i.target:g} Mbit/s", f"{new:g} Mbit/s (the slowest downtown sector, {k_min}, measured "
                                       f"{qos[k_min]:.2f}: none was near {i.target:g})")
    intents.intents[intents.intents.index(i)] = dc_replace(i, target=new)
    h.spec = dc_replace(h.spec, overrides=[dc_replace(o, params={**o.params, "sector_floor_mbps": new})
                                           if o.name == f"intent {i.id}" else o for o in h.spec.overrides])


def stage_neighbour_hot(kpis: dict) -> None:
    """Raise one neighbour's N1 PRB so that a likely candidate would overload it if it slept."""
    from tools.interference import _MATRIX_PATH, _load_matrix
    h = B.harness
    keys = sorted(kpis["per_site"])
    util = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(keys)}
    asleep = {j for j, k in enumerate(keys) if kpis["per_site"][k]["n1_sleeping"]}
    gate = h.policy.prb_sleep_threshold
    pool = [c for c in util if c not in asleep and 0 < util[c] < gate]
    m = _load_matrix(str(_MATRIX_PATH))
    best = None
    for x in sorted(pool, key=lambda c: -util[c]):
        rows = m[m["sleeping_cell"] == x].sort_values("load_shift_fraction", ascending=False)
        for _, r in rows.iterrows():
            n = int(r["absorbing_cell"])
            if n in util and n not in asleep:
                best = (x, n, float(r["load_shift_fraction"]))
                break
        if best:
            break
    if not best:
        B.tr.staged("Neighbour PRB", "(nothing staged)", "no candidate with a neighbour", "-")
        return
    x, n, frac = best
    shift = frac * util[x]
    target = round(min(99.0, h.policy.overload_threshold_pct - shift + 3.0), 1)
    k = keys[n]
    B.tr.staged(f"N1 PRB of {k} (cell {n}, a neighbour of cell {x})", "the measured KPIs",
                f"{kpis['per_site'][k]['n1_prb']}%", f"{target}%: sleeping cell {x} would shift {frac:.3f} × "
                                                     f"{util[x]}% = {shift:.1f}% onto it")
    kpis["per_site"][k]["n1_prb"] = target
    B.result["staged_cell"] = x


# ── stage: verify (ops begin_step) ───────────────────────────────────────────

def stage_verify(real, self, iteration, timestamp, kpis, sleeping):
    """OpsLayer.begin_step: reconcile the ops state with the measurement, verify each sleeping cell."""
    depth_before = dict(self.depth)
    warming_before = dict(self.warming)
    with B.tr.stage("verify") as st:
        out = real(self, iteration, timestamp, kpis, sleeping)
        tr, cfg = B.tr, self.cfg
        per = (kpis or {}).get("per_site") or {}
        keys = sorted(per)
        rows, mine = [], set()
        for c in sorted(sleeping):
            k = keys[c] if c < len(keys) else "?"
            s = per.get(k, {})
            floor, src = self._floor(k)
            cov = s.get("n12_prb", 0.0) > cfg.coverage_prb_max
            low = 0.0 < s.get("avg_qos", 0.0) < floor
            area = any(k in secs for _, secs, _ in self._area_breaches(per))
            breach = (cov or low or area) and c not in self.warming
            if breach and cfg.verification:
                mine.add(c)
            rows.append([name_of(c), depth_before.get(c, "light (asleep before the run)"),
                         {"v": f"{s.get('n12_prb', 0):g}% > {cfg.coverage_prb_max:g}%" if cov else
                          f"{s.get('n12_prb', 0):g}% ≤ {cfg.coverage_prb_max:g}%", "tone": "bad" if cov else "ok"},
                         {"v": f"{s.get('avg_qos', 0):.2f} < {floor:.2f}{src}" if low else
                          f"{s.get('avg_qos', 0):.2f} ≥ {floor:.2f}{src}", "tone": "bad" if low else "ok"},
                         "warming up" if c in warming_before else "",
                         {"v": "ROLL BACK" if c in self.rollback else "keep", "tone": "bad" if c in self.rollback else "ok",
                          **({"new": "ops"} if c in self.rollback else {})}])
        tr.add(st, flow("What the ops layer checks at the start of every step", [
            {"label": "the measurement", "detail": "per sector, from the network", "kind": "io"},
            {"label": "reconcile", "detail": "depth, warm-ups, quarantine, deep window", "kind": "code"},
            {"label": "verify each sleeping cell", "detail": "its coverage cell and its users", "kind": "code"},
            {"label": "rollbacks", "detail": "forced wakes this step + quarantine", "kind": "code"}]))
        if rows:
            tr.add(st, table("Each sleeping cell against verify.rollback", ["cell", "depth", "coverage cell PRB",
                                                                            "sector users Mbit/s vs floor",
                                                                            "warm-up", "decision"], rows,
                             note=f"verify.rollback: a sleeping cell's coverage (N12) cell above coverage_prb_max, or "
                                  f"its sector's users under the floor (intent × sector_qos_floor "
                                  f"{cfg.sector_qos_floor:g}, or the intent's own), rolls the sleep back."))
        else:
            tr.add(st, note("No capacity cell is asleep: nothing to verify."))
        dl = self._record.get("deep_to_light") or []
        if dl:
            tr.add(st, rule("Deep window over: deep sleepers to light", f"the time is outside deep_sleep_window "
                            f"{tuple(cfg.deep_sleep_window)} and the cell is not warming up",
                            {"time": str(timestamp)[11:16], "deep cells": [name_of(c) for c in dl]},
                            "light (radio back to standby, on air within a step)", True,
                            ref_text(OPS, "radio back to standby", 2, 3), OPS, "these cells can wake at once now",
                            ))
            tr.data["stages"][-1]["sections"][-1]["new"] = "ops"
        if self.rollback:
            tr.add(st, items("Rolled back (forced wakes this step, then quarantined)",
                             [{"label": f"wake {name_of(c)}", "note": why, "tone": "warn", "new": "ops"}
                              for c, why in sorted(self.rollback.items())]))
        if self.quarantine:
            tr.add(st, table("Quarantine (no sleep until the step)", ["cell", "until step", "why"],
                             [[name_of(c), q[0], q[1]] for c, q in sorted(self.quarantine.items())]))
        tr.add(st, mirror("Rollbacks recomputed from the measurement", sorted(mine), sorted(self.rollback),
                          "coverage PRB over the limit, or the sector (or its intent's area) under its floor, for "
                          "every sleeping cell not warming up"),
               code("OpsLayer.begin_step", ref_func(type(self).begin_step)),
               code("The breach test", ref_func(type(self)._breach)))
        st["summary"] = (f"{len(sleeping)} asleep · rollback " + ", ".join(name_of(c) for c in self.rollback) if self.rollback else
                         f"{len(sleeping)} asleep, all verified" if sleeping else "nothing asleep") + \
                        (f" · deep→light {len(dl)}" if dl else "")
    return out


# ── stage: operator's events (governance begin_step) ─────────────────────────

def stage_operator(real, self, step, ops=None):
    """Governance.begin_step: the operator's new events and the overrides in force."""
    n0 = len(self.audit.entries)
    with B.tr.stage("operator") as st:
        out = real(self, step, ops)
        new = [e for e in self.audit.entries[n0:] if str(e.get("kind", "")).startswith("operator.")]
        B.tr.add(st, kv("Governance config", [("name", self.cfg.name), ("default level", self.cfg.default),
                                              ("scopes", [f"{sc} → {lv}" for sc, lv in self.cfg.scopes]),
                                              ("approval wait", f"{self.cfg.wait_s:g} s"),
                                              ("blast radius", {"max_changes_per_step": self.cfg.max_changes_per_step,
                                                                "deep_sleep": self.cfg.deep_sleep,
                                                                "after_quarantine": self.cfg.after_quarantine})]),
                 kv("Overrides in force", self.state),
                 table("Operator events read this step (RUN/governance/operator.jsonl → audit.jsonl)",
                       ["kind", "by", "data"], [[e.get("kind"), e.get("actor"), json.dumps(e.get("data"))[:120]]
                                                for e in new]) if new else note("No new operator event."),
                 code("Governance.begin_step", ref_func(type(self).begin_step)))
        st["summary"] = f"{len(new)} new event(s) · " + (", ".join(k for k, v in self.state.items() if v) or "no override")
    return out


# ── stage: intents (floors_at) ───────────────────────────────────────────────

def stage_intents(real, s, hour, sectors):
    """agent.intent.floors_at: the scoped floors active at this hour, for the ops layer."""
    with B.tr.stage("intents") as st:
        out = real(s, hour, sectors)
        tr, h = B.tr, B.harness
        tr.add(st, table("The intents (" + str(getattr(s, "path", "") or "intent file") + ")",
                         ["id", "scope", "kind", "target", "window", "active now"],
                         [[i.id, json.dumps(i.scope) if i.scope != "all" else "all", i.kind, i.target,
                           f"{i.window[0]:g}-{i.window[1]:g} h" if i.window else "all day",
                           {"v": i.active(hour), "tone": "ok" if i.active(hour) else "muted"}] for i in s.intents]),
               table("Floors active now (OpsLayer.floor_groups: area floors for verify and pre-check)",
                     ["intent", "floor Mbit/s", "sectors"], [[iid, f, ", ".join(sorted(secs))] for iid, f, secs in out]),
               table("Sector overrides from the intents (spec.overrides: $sector_floor_mbps per sector)",
                     ["override", "sectors", "params", "hours"],
                     [[o.name, ", ".join(o.sectors), json.dumps(o.params), o.hours] for o in h.spec.overrides
                      if o.source == "intents"]),
               note("The network floor (scope all) is the run's operator intent; each scoped floor becomes the "
                    "sectors' own $sector_floor_mbps (the rules blk.sector_floor and wake.sector_floor) and an area "
                    "floor the ops layer verifies.", ""),
               code("floors_at", ref_func(real)), code("overrides", ref_text("agent/intent.py", "def overrides(", 0, 12)))
        st["summary"] = f"{len(out)} floor(s) active: " + ", ".join(f"{iid} {f:g}" for iid, f, _ in out)
    return out


# ── stages after assemble: tools, rules, shape, levers, mode ─────────────────

def hook_assemble(real, **kw):
    """agent.context.assemble with its parts recorded; emits the tools, rules, shape, levers and mode stages."""
    B.phase = "assemble"
    try:
        ctx, block = real(**kw)
    finally:
        B.phase = "step"
    B.ctx, B.block, B.assemble_kw = ctx, block, kw
    emit_tools(ctx, block, kw)
    emit_rules(ctx, block, kw)
    emit_shape(ctx, block, kw)
    if ctx.get("levers") is not None or B.last("evaluate_levers") and B.last("evaluate_levers")["result"] is not None:
        emit_levers(ctx, kw)
    if B.harness.agentic:
        emit_mode(ctx)
    return ctx, block


def record_in_assemble(owner, attr: str, name: str) -> None:
    """Record owner.attr's calls made inside assemble under `name` (args, kwargs, result)."""
    def fn(real, *a, **k):
        """The real call, recorded when it happens inside assemble."""
        out = real(*a, **k)
        if B.phase == "assemble":
            B.rec(name, args=a, kwargs=k, result=out)
        return out
    around(owner, attr, fn)


def emit_tools(ctx: dict, block: str, kw: dict) -> None:
    """The tools stage: what each tool returned, from which data, and the lines it put in the prompt."""
    import pandas as pd
    import tools.alarm_fault as af
    import tools.energy_pricing as ep
    import tools.interference as itf
    import tools.traffic_prediction as tpred
    tr, pol = B.tr, B.harness.policy
    ts = pd.Timestamp(kw["timestamp"])
    util = kw["current_utilization"]
    with tr.stage("tools") as st:
        tr.add(st, flow("Tools and sources", [
            {"label": "historical KPI", "detail": "historical_kpi.csv, informational", "kind": "data"},
            {"label": "traffic forecast", "detail": "the traffic profile (an oracle)", "kind": "data"},
            {"label": "alarms", "detail": "faults.csv, or a live VES feed", "kind": "data"},
            {"label": "interference", "detail": "load-shift matrix + current PRB", "kind": "code"},
            {"label": "energy pricing", "detail": "energy_pricing.csv", "kind": "data"}]))
        d = ctx.get("traffic_forecast") or {}
        cur = d.get("current", {})
        if d:
            rows = [["now", ts.strftime("%H:%M"), cur.get("profile"), f"{cur.get('ue_ratio')}×", "-"]]
            for s_ in d.get("forecast", []):
                thr = cur.get("ue_ratio", 0) * pol.surge_ratio
                rows.append([f"t+{s_['step']}", (ts + pd.Timedelta(minutes=15 * s_["step"])).strftime("%H:%M"),
                             s_["profile"], f"{s_['ue_ratio']}×",
                             {"v": f"≥ {thr:g}: SURGE" if s_["surge"] else f"< {thr:g}",
                              "tone": "bad" if s_["surge"] else "ok"}])
            tr.add(st, table("Traffic forecast (tools/traffic_prediction.query)", ["step", "time", "phase", "ratio",
                                                                                   "surge test"], rows,
                             note=f"Surge: a future ratio ≥ surge_ratio ({pol.surge_ratio}) × now, within 3 steps. The "
                                  f"forecast is the traffic profile itself ({os.getenv('TRAFFIC_PROFILE') or 'weekday'})."),
                   code("traffic_prediction.query", ref_func(tpred.query, 40)))
        src = (ctx.get("sources") or {}).get("alarm_fault")
        a = ctx.get("alarm_fault") or {}
        act_ = sorted(c for c, v in a.items() if v["active"])
        if src is not None:
            age = src.get("age_s")
            B.result["feed_age"] = age
            tr.add(st, kv("Alarm source: a live VES feed (tools/ves.VesAlarms)", [
                ("source", src.get("source")), ("newest event", src.get("observed_at")),
                ("age", f"{age} s" if age is not None else "no event yet"),
                ("max_alarm_age_s", B.harness.params.get("max_alarm_age_s")), ("ok", src.get("ok")),
                ("active alarms", src.get("value") or "none")]), )
            tr.data["stages"][-1]["sections"][-1]["new"] = "sources"
            tr.add(st, code("VesAlarms.fetch", ref_func(B.harness.sources["alarm_fault"].fetch)))
        else:
            f, prov = data_file("faults.csv")
            tr.add(st, kv("Alarm source: the file at the step's time", [("file", f), ("provenance", prov),
                                                                        ("active", [name_of(c) for c in act_] or "none")]),
                   code("alarm_fault.query", ref_func(af.query, 40)))
        if act_:
            tr.add(st, table("Active alarms", ["cell", "fault", "severity"],
                             [[name_of(c), a[c]["fault_type"], a[c]["severity"]] for c in act_]))
        itf_ = ctx.get("interference") or {}
        rows = []
        for cid in sorted(itf_, key=lambda c: (itf_[c]["safe"], -max(itf_[c]["neighbor_load_pct"].values() or [0]))):
            r = itf_[cid]
            if not r["neighbor_load_pct"] and not r.get("coverage_load_pct"):
                continue
            worst = max(r["neighbor_load_pct"].items(), key=lambda x: x[1]) if r["neighbor_load_pct"] else ("-", "-")
            cov = list((r.get("coverage_load_pct") or {}).values())
            rows.append([name_of(cid), util.get(cid), f"cell {worst[0]} → {worst[1]}%", f"{cov[0]}%" if cov else "-",
                         {"v": "SAFE" if r["safe"] else "OVERLOAD RISK", "tone": "ok" if r["safe"] else "bad"}])
        f, prov = data_file("load_shift_matrix.csv")
        tr.add(st, table("Interference: if this cell slept alone (tools/interference.query)",
                         ["cell", "N1 PRB %", "worst neighbour after", "own coverage cell after", "verdict"], rows[:24],
                         note=f"{f}: a sleeping cell's load moves to its neighbours by these fractions, and to its own "
                              f"coverage (N12) cell (× coverage_capacity_ratio {pol.coverage_capacity_ratio:g}); a "
                              f"neighbour over {pol.overload_threshold_pct:g}% is an OVERLOAD RISK (blk.load_shift)."),
               code("interference.query", ref_func(itf.query, 50)))
        tr.data["stages"][-1]["sections"][-2]["new"] = "loadshift"
        p = ctx.get("energy_pricing") or {}
        if p:
            peak = p.get("current_tier") == "peak"
            gate = pol.prb_sleep_threshold_peak if (peak and pol.widen_gate_at_peak) else pol.prb_sleep_threshold
            B.result.update(tier=p.get("current_tier"), gate=gate, gate_base=pol.prb_sleep_threshold)
            tr.add(st, table("Energy pricing (tools/energy_pricing.query)", ["step", "$/kWh", "tier"],
                             [["now", p.get("current_price_per_kwh"), p.get("current_tier")]] +
                             [[f"t+{s_['step']}", s_["price_per_kwh"], s_["tier"]] for s_ in p.get("forecast", [])],
                             note=f"The PRB gate: {gate:g}% (widen_gate_at_peak {pol.widen_gate_at_peak}; the baseline "
                                  f"always widened to {pol.prb_sleep_threshold_peak:g}% at peak)."),
                   code("energy_pricing.query", ref_func(ep.query, 30)))
        if ctx.get("role_blocked") is not None:
            rb = ctx["role_blocked"]
            B.result["role_blocked"] = sorted({c for v in rb.values() for c in v})
            tr.add(st, kv("Certified datasets bound to a role (data/catalog_policy.yaml)",
                          {n: [name_of(c) for c in cs] or "none active" for n, cs in rb.items()}))
        tr.add(st, text("The tool block the Planner reads (first part of \"### Tool Context\")",
                        block.split("**Sleep guidance")[0].split("### Decision")[0][:6000]))
        st["summary"] = (f"{cur.get('profile', '?')} {cur.get('ue_ratio', '?')}× · "
                         f"alarms: {', '.join(name_of(c) for c in act_) or 'none'} · "
                         f"{sum(1 for r in itf_.values() if not r['safe'])} overload risk(s) · "
                         f"{p.get('current_tier', '?')} tier" + (f" · VES age {B.result.get('feed_age')} s"
                                                               if src is not None else ""))


def emit_rules(ctx: dict, block: str, kw: dict) -> None:
    """The policy engine stage: build_state, the carrier_sleep rules per cell, the guards, the set checks."""
    tr, h = B.tr, B.harness
    ev = B.last("evaluate")
    if not ev:
        return
    out = ev["result"]
    spec = ev["args"][0]
    rules_by = {r.id: r for r in spec.all_rules()}
    B.outcome = out
    B.result["candidates_raw"] = list(out.candidates)
    B.result["not_met"] = {k: list(v) for k, v in out.not_met.items()}
    with tr.stage("rules") as st:
        tr.add(st, flow("How policies/energy decides", [
            {"label": "build_state", "detail": "cell.* and net.* inputs from the measurement and the tools", "kind": "code"},
            {"label": "enter", "detail": "an awake cell qualifies (PRB gate, users, uplink)", "kind": "code"},
            {"label": "block", "detail": "a qualifying cell is blocked (alarm, surge, load shift, floor ...)", "kind": "code"},
            {"label": "guards", "detail": "network-wide: no sleep at all", "kind": "code"},
            {"label": "together", "detail": "the candidates as a set", "kind": "code"},
            {"label": "exits", "detail": "sleeping cells to wake", "kind": "code"}]))
        n = len(kw["cell_ids"])
        asleep = set(kw.get("sleeping_cell_ids") or [])
        util = kw["current_utilization"]
        why: dict[int, list[str]] = {}
        for grp in (out.not_met, out.blocked):
            for rid, cells in grp.items():
                for c in cells:
                    why.setdefault(c, []).append(rid)
        rows = []
        for c in range(n):
            if c in asleep:
                ex = [rid for rid, cells in out.exits.items() if c in cells]
                rows.append([name_of(c), util.get(c), "asleep", ", ".join(ex) or "-",
                             {"v": "WAKE" if ex else "stay asleep", "tone": "warn" if ex else "muted"}])
                continue
            reasons = why.get(c, [])
            cand = c in out.candidates
            cell = {"v": ", ".join(reasons) or "-"}
            nw = [S.new_of(r) for r in reasons if S.new_of(r)]
            if nw:
                cell["new"] = nw[0]
            rows.append([name_of(c), util.get(c), "awake", cell,
                         {"v": "CANDIDATE" if cand else "no", "tone": "ok" if cand else "muted"}])
        tr.add(st, table("Each cell through the rules", ["cell", "N1 PRB %", "state", "rules that held it out / woke it",
                                                         "result"], rows,
                         note="A cell can be held out by several rules; all are listed. A NEW chip marks a rule added "
                              "since the baseline."))
        if out.guards:
            tr.add(st, items("Guards that held (no new sleep anywhere)",
                             [{"label": g, "tone": "bad", **({"new": S.new_of(g)} if S.new_of(g) else {})}
                              for g in out.guards]))
        for rid, dropped in out.together.items():
            if dropped:
                tr.add(st, items(f"{rid}: dropped when checked as a set",
                                 [{"label": name_of(c), "note": w, "tone": "bad", "new": "loadshift"}
                                  for c, w in dropped.items()]))
        hits = out.rule_hits()
        shown = 0
        for rid, cells in hits.items():
            r = rules_by.get(rid)
            if r is None or shown >= 12:
                continue
            shown += 1
            sec = rule(rid, getattr(r.expr, "text", str(r.expr)), {"section": r.section, "group": r.group or "always on"},
                       [name_of(c) for c in cells] if isinstance(cells, list) else cells, True, rule_ref(rid), PR,
                       r.doc or r.label or "")
            if S.new_of(rid):
                sec["new"] = S.new_of(rid)
            tr.add(st, sec)
        if out.skipped:
            tr.add(st, kv("Rules not checked for want of data (this backend does not measure the input)",
                          {k: [name_of(c) for c in v] for k, v in out.skipped.items()}))
        tr.add(st, items("Sleep candidates (before the ops layer)", [name_of(c) for c in out.candidates]),
               items("Planned wakes / required wakes", [f"wake {name_of(c)}" for c in out.planned_wake] +
                     [f"must wake {name_of(c)}" for c in out.required_wake]))
        cm = sys.modules["agent.context"]
        tr.add(st, code("evaluate (agent/energy_policy)", ref_func(cm.evaluate, 60)),
               code("build_state", ref_func(cm.build_state, 40)))
        st["summary"] = (f"{len(out.candidates)} candidate(s)" + (": " + ", ".join(name_of(c) for c in out.candidates[:6])
                                                                  + ("…" if len(out.candidates) > 6 else "") if out.candidates else "")
                         + (f" · guards {', '.join(out.guards)}" if out.guards else "")
                         + (f" · wake {', '.join(name_of(c) for c in out.planned_wake[:6])}" if out.planned_wake else ""))


def emit_shape(ctx: dict, block: str, kw: dict) -> None:
    """The ops layer stage: hysteresis, dwell, quarantine, depth, rate and site limits, budget, wake stagger."""
    tr = B.tr
    rec = B.last("shape")
    if not rec:
        return
    sh = rec["result"]
    ops = rec["args"][0]
    raw_sleep = rec["kwargs"].get("raw_sleep") or []
    raw_wake = rec["kwargs"].get("raw_wake") or []
    if "lock" in B.sc["stage"] and sh.sleep and not B.harness.coord_locks:
        c = sh.sleep[0]
        B.harness.coord_locks = {c: "load-balancing (MLB): a CIO change in progress on this sector"}
        tr.staged(f"Coordination lock on {name_of(c)}", "AgentHarness.coord_locks (the coordinator's lock table)",
                  "no lock", "held by load-balancing (MLB) for a CIO change")
    with tr.stage("shape") as st:
        steps = []
        for c in raw_sleep:
            if c in sh.held:
                rid = sh.held_rule.get(c, "")
                steps.append((rid, c, sh.held[c]))
        by_rule: dict[str, list] = {}
        for rid, c, w in steps:
            by_rule.setdefault(rid, []).append({"label": f"sleep {name_of(c)}", "note": w})
        tr.add(st, chain("Sleep candidates through the ops stages", [f"sleep {name_of(c)}" for c in raw_sleep],
                         [{"name": rid, "condition": B.spec_doc(rid), "fired": True, "removed": lst,
                           "ref": rule_ref(rid), **({"new": S.new_of(rid)} if S.new_of(rid) else {})}
                          for rid, lst in by_rule.items()],
                         [{"label": f"sleep {name_of(c)}", "note": sh.depth.get(c, "")} for c in sh.sleep],
                         "the rules' candidates", "may sleep this step (with depth)"))
        if raw_wake or sh.wake or sh.wake_deferred or sh.forced_wake:
            tr.add(st, kv("Wakes", [("the rules' planned wakes", [name_of(c) for c in raw_wake]),
                                    ("wake now", [name_of(c) for c in sh.wake]),
                                    ("deferred (wake.stagger: later, by deadline)", [name_of(c) for c in sh.wake_deferred]),
                                    ("forced (rollbacks, finished warm-ups)", {name_of(c): w for c, w in
                                                                              sh.forced_wake.items()})]))
            tr.data["stages"][-1]["sections"][-1]["new"] = "ops"
        streak = ", ".join(f"{name_of(c)}: {s_}" for c, s_ in sorted(ops.streak.items()) if s_)
        tr.add(st, kv("Inputs the ops layer used", [
            ("hysteresis streaks (steps in a row as a candidate)", streak or "none"),
            ("sleep_entry_steps / min_dwell_steps", f"{ops.cfg.sleep_entry_steps} / {ops.cfg.min_dwell_steps}"),
            ("rate limit (sleeps per step)", ops._cap(len(kw['cell_ids']))),
            ("max_sleeps_per_site_per_step", ops.cfg.max_sleeps_per_site_per_step),
            ("coordinator's budget (step 12)", ops.step_budget if ops.step_budget is not None else "none"),
            ("deep-sleep window / wake lead", f"{tuple(ops.cfg.deep_sleep_window)} h / "
                                              f"{ops.model.deep_wake_lead_steps} step(s)"),
            ("expected sleep length (steps)", sh.expected_steps)]))
        if sh.depth:
            tr.add(st, table("Depth of each sleep (depth.choose: the depth that saves most kWh over the expected "
                             "sleep, net of the switch)", ["cell", "depth"],
                             [[name_of(c), {"v": d, "tone": "hi" if d == "deep" else ""}]
                              for c, d in sorted(sh.depth.items())]))
            tr.data["stages"][-1]["sections"][-1]["new"] = "ops"
        tr.add(st, text("The guidance lines in the prompt (what the Planner is told)",
                        "\n".join(l for l in (B.block or "").splitlines()
                                  if l.strip().startswith(("SLEEP", "WAKE", "HELD", "HOLD", "DEFERRED", "→", "  SLEEP",
                                                           "  WAKE")))[:3000] or paragraph(B.block, "### Decision")),
               code("OpsLayer.shape", ref_func(type(ops).shape, 120)))
        st["summary"] = (f"{len(raw_sleep)} → {len(sh.sleep)} sleep(s)" +
                         (f" · held {len(sh.held)}" if sh.held else "") +
                         (f" · wake {[name_of(c) for c in sh.wake]}" if sh.wake else "") +
                         (f" · deferred {len(sh.wake_deferred)}" if sh.wake_deferred else "") +
                         (f" · depth {', '.join(sorted(set(sh.depth.values())))}" if sh.depth else ""))


def emit_levers(ctx: dict, kw: dict) -> None:
    """The capacity-lever stage: what each awake cell may take and the solver's pick."""
    tr = B.tr
    lv = ctx.get("levers") or {}
    with tr.stage("levers") as st:
        rows = []
        for c in sorted(set(lv.get("allowed", {})) | set(lv.get("now", {})), key=int):
            rows.append([name_of(c), json.dumps(lv.get("now", {}).get(c, {})), ", ".join(lv.get("allowed", {}).get(c, [])) or "-"])
        tr.add(st, table("Options per awake cell (cl.* allow and block rules)", ["cell", "levers now", "options allowed"],
                         rows[:24]),
               items("The solver's plan", [act(a, a.get("reason", "")) for a in lv.get("plan", [])]),
               kv("Restores", {"cells going back to full": [name_of(c) for c in lv.get("restoring", [])]}))
        sl = B.last("solve_levers")
        if sl:
            tr.add(st, code("solve_levers", ref_func(sl.get("fn") or B.solve_levers_fn, 60)))
        st["summary"] = f"{len(lv.get('plan', []))} lever action(s) planned" if lv else "no lever options"


def emit_mode(ctx: dict) -> None:
    """The agentic layer's choice: the solver on a normal step, the Planner agent when an exception holds."""
    tr = B.tr
    ex = ctx.get("exceptions") or {}
    with tr.stage("mode") as st:
        mine = "agent" if ex else "solver"
        B.mode_mine = mine
        tr.add(st, table("Exception rules (rules.yaml exceptions: x.*)", ["rule", "says"],
                         [[rule_cell(rid), say] for rid, say in ex.items()]) if ex else
               note("No exception rule holds: a normal step."),
               rule("Mode", "agentic: \"agent\" if an exception holds else \"solver\"", {"exceptions": sorted(ex)},
                    mine, True, ref_text(H, "mode = (\"agent\" if exceptions else \"solver\")", 0, 0), H,
                    "solver: no LLM, the solver's plan and a code validator; agent: the Planner with tools and the "
                    "LLM Validator"))
        st["summary"] = f"{mine}" + (f": {', '.join(ex)}" if ex else ": no exception")


# ── stage: planner (LLM, agent, solver) ──────────────────────────────────────

def hook_plan(real, **kw):
    """agent.planner.plan with the LLM call streamed into the planner stage; inject_sleep staging."""
    import agent.planner as pl
    tr = B.tr
    llm = kw["llm"]
    with tr.stage("planner", title="Planner LLM", kind="model") as st:
        tr.add(st, flow("How the Planner's input is built and its answer read", [
            {"label": "tool block + guidance", "detail": "from assemble and the ops layer", "kind": "code"},
            {"label": "+ KPI table + intent", "detail": "\"### Current Network KPIs\", \"### Operator Intent\"", "kind": "data"},
            {"label": "system prompt", "detail": f"{B.harness.planner_prompt_id} (agent/prompts)", "kind": "code"},
            {"label": "LLM", "detail": getattr(llm, "model_name", "?"), "kind": "model"},
            {"label": "read_actions", "detail": f"reply schema {kw.get('reply')} (structured actions)", "kind": "code"}]))
        sec = messages("Messages", [{"role": "system", "content": kw.get("system_prompt") or ""},
                                    {"role": "user", "content": "(being built…)"},
                                    {"role": "assistant", "content": "", "reasoning": "", "streaming": True}])
        tr.add(st, sec)
        llm.on_start, llm.on_update = streamer(st, sec)
        n0 = len(llm.calls)
        acts, raw, el = real(**kw)
        call = llm.calls[-1] if len(llm.calls) > n0 else None
        status = B.harness_mod.status_of(raw, B.harness_mod.read_actions)
        info = kw.get("info") or {}
        tr.add(st, call_kv(call, [("reply format", info.get("format") or "?"), ("status", status)]),
               code("plan(): the user message and the parse", ref_func(real, 70)),
               items("Parsed actions (what plan() returns)", [act(a, a.get("reason", "")) for a in acts]))
        tr.data["stages"][-1]["sections"][-1]["new"] = "menu"
        if "planner_empty" in B.sc["stage"]:
            tr.add(st, note("Staged: the Planner's reply is [] (no call). A valid empty answer is not a failure, so "
                            "fail-closed does not apply: the harness's fallback acts next.", "staged"))
        if "inject_sleep" in B.sc["stage"]:
            acts = stage_inject(acts)
            tr.add(st, items("Parsed actions after the staged injection", [act(a, a.get("reason", "")) for a in acts]))
        sc_ = kw.get("sleep_candidates") or []
        sl = sorted(a["cell_id"] for a in acts if a["action"] == "sleep")
        if status in B.harness_mod.FAILED:
            tr.add(st, note(f"The reply is unusable ({status}" + (": the reasoning used the whole max_tokens budget "
                            "before the answer" if status == "cut_off" else "") + "). With fail-closed safety (plan "
                            "step 1) the harness makes no new sleeps or capacity cuts this step; its own wakes and "
                            "restores still go. The baseline read such a reply as [] and slept every candidate.", "bad"))
            tr.data["stages"][-1]["sections"][-1]["new"] = "failclosed"
        else:
            tr.add(st, note(f"The guidance said SLEEP {', '.join(name_of(c) for c in sorted(sc_)) or 'nothing'}; the "
                            f"Planner proposed sleep {', '.join(name_of(c) for c in sl) or 'nothing'}. " +
                            ("It followed the list." if sl == sorted(sc_) else
                             "It did not follow the list exactly; the harness rules come next."),
                            "ok" if sl == sorted(sc_) else "warn"))
        B.planner = {"acts": [dict(a) for a in acts], "raw": raw, "status": status, "mode": "llm"}
        st["summary"] = f"{status}: {len(acts)} action(s) in {el:.0f} s: " + \
                        ", ".join(f"{a['action']} {a['cell_id']}" for a in acts[:8]) + ("…" if len(acts) > 8 else "")
    B.emitted.add("planner")
    return acts, raw, el


def stage_inject(acts: list[dict]) -> list[dict]:
    """Add a sleep of the busiest awake non-candidate to the Planner's parsed answer (staged)."""
    ctx = B.ctx
    cands = set(ctx.get("sleep_candidates") or [])
    util = B.assemble_kw["current_utilization"]
    asleep = set(B.assemble_kw.get("sleeping_cell_ids") or [])
    pool = [c for c in B.assemble_kw["cell_ids"] if c not in cands and c not in asleep]
    if not pool:
        return acts
    x = max(pool, key=lambda c: util.get(c, 0))
    B.result["staged_cell"] = x
    B.tr.staged("The Planner's parsed actions", "agent.planner.plan's return value", f"{len(acts)} action(s)",
                f"the same + sleep {name_of(x)} (N1 PRB {util.get(x)}%, not a candidate)")
    from agent.energy_policy.actions import make
    return acts + [make("sleep", x, "staged: not a candidate", source="planner")]


def hook_run_agent(real, llm, tools, **kw):
    """agent.planner_agent.run_agent: every turn's messages and every tool call, streamed into the stage."""
    tr = B.tr
    with tr.stage("planner", title="Planner agent (tools)", kind="model", new="agentic") as st:
        tr.add(st, flow("The agent's loop (planner.v4)", [
            {"label": "context + solver's plan", "detail": "one user message", "kind": "code"},
            {"label": "LLM turn", "detail": "one JSON object: a tool call, answer, hold or escalate", "kind": "model"},
            {"label": "tool", "detail": "get_cell_state, get_options, simulate (Sim 1) ...", "kind": "code"},
            {"label": "next turn", "detail": "the calls so far appended", "kind": "code"}]))
        B.agent_turn = {"n": 0, "st": st, "sec": None, "base": kw.get("user_message", "")}
        sysmsg = kw.get("system_prompt", "")

        def on_start(msgs):
            """A new turn: a messages section with the system prompt on turn 1, the appended part after."""
            B.agent_turn["n"] += 1
            n = B.agent_turn["n"]
            user = msgs[-1]["content"]
            if n > 1:
                user = "(the first turn's message, then:)\n" + user[len(B.agent_turn["base"]):]
            sec = messages(f"Turn {n}", ([{"role": "system", "content": sysmsg}] if n == 1 else []) +
                           [{"role": "user", "content": user},
                            {"role": "assistant", "content": "", "reasoning": "", "streaming": True}])
            B.agent_turn["sec"] = sec
            tr.add(st, sec)

        last = [0.0]

        def on_update(call):
            """The turn's reply so far."""
            sec = B.agent_turn["sec"]
            sec["msgs"][-1] = {"role": "assistant", "content": call["content"], "reasoning": call["reasoning"],
                               "streaming": call.get("finish_reason") is None}
            st["summary"] = f"turn {B.agent_turn['n']} answering… {call.get('elapsed_s') or 0:.0f} s"
            if time.time() - last[0] > 0.8 or call.get("finish_reason") is not None:
                last[0] = time.time()
                tr.write()
        llm.on_start, llm.on_update = on_start, on_update
        acts, transcript, el, status, info = real(llm, tools, **kw)
        calls = B.calls.get("agent_tool", [])
        tr.add(st, table("Tool calls", ["#", "tool", "cell", "result (abridged)"],
                         [[i + 1, c["tool"], name_of(c["cell_id"]) if c.get("cell_id") is not None else "-",
                           json.dumps(c.get("result"), default=str)[:240]] for i, c in enumerate(calls)])
               if calls else note("No tool call: the agent gave its final reply (answer, hold or escalate) on its "
                                  "first turn."),
               kv("The agent's result", [("status", status), ("turns", info.get("turns")),
                                         ("escalate", info.get("escalate")), ("hold", info.get("hold")),
                                         ("format", info.get("format"))]),
               items("Its actions", [act(a, a.get("reason", "")) for a in acts]),
               code("run_agent", ref_func(real, 70)))
        B.planner = {"acts": [dict(a) for a in acts], "raw": transcript, "status": status, "mode": "agent"}
        B.result.update(agent_status=status, agent_turns=info.get("turns"))
        st["summary"] = f"{status} after {info.get('turns')} turn(s), {len(info.get('tool_calls', []))} tool call(s): " + \
                        ", ".join(f"{a['action']} {a['cell_id']}" for a in acts[:6])
    B.emitted.add("planner")
    return acts, transcript, el, status, info


def hook_tool_run(real, self, turn):
    """AgentTools.run: one tool call of the agent, recorded; its simulate is not the step's Sim 1."""
    B.phase = "agent_tool"
    try:
        out = real(self, turn)
    finally:
        B.phase = "step"
    B.rec("agent_tool", tool=turn.get("tool"), cell_id=turn.get("cell_id"), result=out)
    st = B.agent_turn["st"] if getattr(B, "agent_turn", None) else None
    if st is not None:
        B.tr.add(st, kv(f"Tool call: {turn.get('tool')}({'cell ' + str(turn.get('cell_id')) if turn.get('tool') != 'simulate' else str(len(turn.get('actions') or [])) + ' action(s)'})",
                        [("result", out)]))
    return out


def ensure_planner() -> None:
    """Emit the planner stage for a step that made no Planner call (the solver, or degraded mode)."""
    if "planner" in B.emitted:
        return
    B.emitted.add("planner")
    h = B.harness
    degraded = h.breaker.degraded(B.iteration)
    with B.tr.stage("planner", title="Solver (no LLM)" if not degraded else "Planner skipped (degraded)",
                    kind="code", new="agentic" if not degraded else "failclosed") as st:
        if degraded:
            B.tr.add(st, note(f"The circuit breaker is open until step {h.breaker.open_until}: the Planner is not "
                              "asked; no new sleeps, the harness's wakes only.", "warn"))
            B.planner = {"acts": [], "raw": "", "status": "skipped", "mode": "degraded"}
        else:
            B.tr.add(st, note("A normal step with $agentic: no exception rule holds, so no LLM is called. The "
                              "candidates the ops layer let through become the plan (the harness's fallback, with "
                              "the reason \"tool analysis\"), and a code validator checks Sim 1."),
                     text("The solver's plan as the agent would read it", B.solver_text()),
                     code("Where the harness takes the solver's path", ref_text(H, "elif mode == \"solver\":", 0, 2)))
            B.planner = {"acts": [], "raw": "[solver]", "status": "solver", "mode": "solver"}
        st["summary"] = "no LLM call: " + ("degraded" if degraded else "the solver's plan")


# ── stage: menu (the harness chain before Sim 1), mirrored ───────────────────

def emit_menu(sim_input: list[dict] | None, where: str) -> None:
    """The harness's rules from the Planner's answer to Sim 1's input, as a chain, mirrored step by step."""
    if "menu" in B.emitted:
        return
    ensure_planner()
    B.emitted.add("menu")
    import agent.harness as hm
    from agent.energy_policy.actions import make
    tr, h, ctx = B.tr, B.harness, B.ctx
    run = B.last("run_iteration")["kwargs"]
    p = B.planner
    status, mode = p["status"], p["mode"]
    degraded = mode == "degraded"
    static_wake = B.static_wake if getattr(B, "scoped", False) else run.get("static_wake_candidates")
    with tr.stage("menu") as st:
        steps = []
        cur = [dict(a) for a in p["acts"]]
        start = [act(a, a.get("reason", "")) for a in cur]
        failed = h.safety.fail_closed and (degraded or status in hm.FAILED)
        hold = failed or status in ("escalated", "held")
        if hold:
            why = (f"Planner reply {status}: fail closed" if failed else f"the agent {status}") + \
                  ": no new sleeps or capacity cuts; the harness's wakes and restores still go"
            steps.append({"name": "gr.fail_closed" if failed else f"agent {status}", "condition": why,
                          "fired": True, "removed": [act(a) for a in cur],
                          "new": "failclosed" if failed else "agentic",
                          "ref": ref_text(H, "planner_failed = self.safety.fail_closed", 0, 12)})
            if failed and not degraded:
                cur = []
        scr = [c for c in B.calls.get("screen", []) if c["phase"] == "menu"]
        if cur:
            rec = scr[0] if scr else None
            kept, rej = (rec["result"] if rec else (cur, []))
            steps.append({"name": "Menu: gr.on_menu, gr.only_candidates", "new": "menu",
                          "condition": "a known cell, lever and state, a real change, one action per cell; a sleep "
                                       "only from the SLEEP list", "fired": bool(rej),
                          "removed": [act(a, a.get("rejected_by")) for a in rej],
                          "ref": ref_func(type(rec["menu"]).screen) if rec else None})
            cur = [dict(a) for a in kept]
        answered = bool(cur)
        fb = ctx.get("sleep_candidates") or run.get("static_sleep_candidates")
        if not cur and fb and not hold:
            add = [make("sleep", c, "tool analysis") for c in fb]
            steps.append({"name": "Fallback: the candidates", "condition": "the Planner proposed nothing (or the "
                          "solver's step) and there are candidates", "fired": True, "added": [act(a) for a in add],
                          "ref": ref_text(H, "fallback_candidates = tool_ctx.get", 0, 11)})
            cur = add
        if not cur:
            src = (ctx.get("wake_candidates") or []) or (static_wake or [])
            if src:
                add = [make("wake", c, "wake fallback") for c in src]
                steps.append({"name": "Wake fallback: surge, else QoS", "condition": "nothing proposed: the forecast's "
                              "wakes, else the reactive QoS wakes", "fired": True, "added": [act(a) for a in add],
                              "ref": ref_text(H, "# Wake fallback: tool-derived surge", 0, 17)})
                cur = add
        if answered:
            have = {a["cell_id"] for a in cur if a["action"] == "wake"}
            add = []
            qos = [] if any(a["action"] == "sleep" for a in cur) else (static_wake or [])
            for cids in (ctx.get("wake_candidates") or [], qos):
                for c in cids:
                    if c not in have:
                        add.append(make("wake", c, "harness wake"))
                        have.add(c)
            steps.append({"name": "gr.harness_wakes / gr.qos_wake", "condition": "the wakes the rules ask for are "
                          "added when the Planner left them out", "fired": bool(add), "added": [act(a) for a in add],
                          "ref": ref_text(H, "if planner_answered:", 0, 11)})
            cur += add
        lv = ctx.get("levers")
        if lv and lv.get("plan"):
            have = {(a["cell_id"], a.get("lever")) for a in cur}
            switched = {a["cell_id"] for a in cur if a["action"] in ("sleep", "wake")}
            restoring = set(lv.get("restoring") or [])
            add = [dict(a) for a in lv["plan"] if (a["cell_id"], a["lever"]) not in have and a["cell_id"] not in switched
                   and (a["cell_id"] in restoring or (not answered and not hold))]
            why = {(w["args"][1]["cell_id"], w["args"][1].get("lever")): w["result"] for w in B.calls.get("why_not", [])}
            ok = [a for a in add if not why.get((a["cell_id"], a.get("lever")))]
            bad = [a for a in add if why.get((a["cell_id"], a.get("lever")))]
            cur += ok
            sl = [c for c in B.calls.get("screen_levers", [])]
            removed = [act(a, why[(a["cell_id"], a.get("lever"))][0]) for a in bad]
            if add and sl:
                kept, more = sl[-1]["result"]
                removed += [act(a, a.get("rejected_by")) for a in more]
                cur = [dict(a) for a in kept]
            steps.append({"name": "Capacity levers: restores, and the solver's cuts", "new": "levers",
                          "condition": "restores always; cuts when the Planner gave no answer of its own",
                          "fired": bool(add), "added": [act(a, a.get("reason", "")) for a in ok], "removed": removed,
                          "ref": ref_text(H, "# Capacity levers (plan step 5", 0, 22)})
        rb = ctx.get("role_blocked") or {}
        if rb:
            src = {c for cs in rb.values() for c in cs}
            rem = [a for a in cur if a["action"] == "sleep" and a["cell_id"] in src]
            cur = [a for a in cur if a not in rem]
            have = {a["cell_id"] for a in cur if a["action"] == "wake"}
            add = [make("wake", c, "must be on air") for c in ctx.get("required_wake") or [] if c not in have]
            cur += add
            steps.append({"name": "gr.certified", "condition": "no sleep on a cell a certified dataset lists; such a "
                          "cell asleep is woken", "fired": bool(rem or add), "removed": [act(a, "gr.certified") for a in rem],
                          "added": [act(a) for a in add], "ref": ref_text(H, "# Certified-blocker rule", 0, 15)})
        if h.ops:
            forced = ctx.get("ops_forced_wake") or {}
            have = {a["cell_id"] for a in cur if a["action"] == "wake"}
            rem = [a for a in cur if a["action"] == "sleep" and a["cell_id"] in forced]
            cur = [a for a in cur if a not in rem]
            add = [make("wake", c, w) for c, w in sorted(forced.items()) if c not in have]
            cur += add
            steps.append({"name": "Ops: forced wakes (verify.rollback, depth.warmup)", "new": "ops",
                          "condition": "rolled-back cells and finished warm-ups go back on air", "fired": bool(rem or add),
                          "removed": [act(a) for a in rem], "added": [act(a, a.get("reason")) for a in add],
                          "ref": ref_text(H, "# Ops layer: forced wakes (rollbacks", 0, 10)})
            gw = B.last("gate_wakes")
            if gw:
                kept, held = gw["result"]
                steps.append({"name": "Ops: wake gating (depth.warmup, cc.planner_wake_dwell)", "new": "ops",
                              "condition": "a deep cell's wake starts its warm-up instead; a Planner's own wake waits "
                                           "out the dwell", "fired": bool(held),
                              "removed": [act(a, a.get("reason")) for a in held], "ref": ref_func(type(h.ops).gate_wakes)})
                if keys_of(gw["args"][1]) != keys_of(cur):
                    tr.add(st, mirror("The chain's list before the wake gating", keys_of(cur), keys_of(gw["args"][1]),
                                      "what the explainer's copy of the inline rules gives vs gate_wakes' input"))
                cur = [dict(a) for a in kept]
            gl = B.last("gate_levers")
            if gl:
                out = gl["result"]
                rem = [a for a in cur if akey(a) not in {akey(x) for x in out}]
                steps.append({"name": "Ops: lever gating (cc.lever_dwell, verify.lever_hold)", "new": "ops",
                              "condition": "a cut waits out the dwell after a lever change, or a failed pre-check",
                              "fired": bool(rem), "removed": [act(a) for a in rem], "ref": ref_func(type(h.ops).gate_levers)})
                cur = [dict(a) for a in out]
        jc = B.last("joint_check")
        if jc:
            dropped = jc["result"][1]
            rem = [a for a in cur if a["action"] == "sleep" and a["cell_id"] in dropped]
            cur = [a for a in cur if a not in rem]
            steps.append({"name": "gr.load_shift_set", "new": "loadshift", "condition": "the sleeps actually proposed, "
                          "checked together on top of the cells that stay asleep", "fired": bool(rem),
                          "removed": [act(a, dropped.get(a["cell_id"], "")) for a in rem],
                          "ref": ref_text(H, "# Load-shift rule: the SLEEP list", 0, 16)})
        tr.add(st, chain("From the Planner's answer to " + where, start, steps, [act(a, a.get("reason", "")) for a in cur],
                         "the Planner's answer" if mode in ("llm", "agent") else "nothing (no Planner call)",
                         "to " + where))
        theirs = keys_of(sim_input) if sim_input is not None else None
        tr.add(st, mirror("The chain recomputed vs what the harness passed on", keys_of(cur), theirs,
                          f"the explainer's copy of the inline rules in AgentHarness._step, applied to the recorded "
                          f"calls, against {where}'s input"))
        B.proposed_mine = cur
        st["summary"] = f"{len(p['acts'])} → {len(cur)} action(s): " + ", ".join(
            f"{a['action']} {a['cell_id']}" for a in cur[:8]) + ("…" if len(cur) > 8 else "")


# ── Sim 1, pre-check, Validator, veto ────────────────────────────────────────

def sim_section(st: dict, actions: list[dict], summary: str, k: dict, phase: str) -> None:
    """A simulation's actions, where it ran and what it returned."""
    tr = B.tr
    tr.add(st, items("Actions", [act(a, a.get("reason", "")) for a in actions]))
    if phase == "sim1":
        tr.add(st, note("Sim 1 must not change the network. " + (
            "On oCUDU it runs on the twin: a capacity model of the same cells, refitted from every live measurement "
            "(ocudu_rsg/scenario.TwinScenario)." if B.variant == "ocudu" else
            "On the geo twin it is a fresh simulation of the same people at the same time, the accumulated state "
            "replayed (and handed over from), these actions added; the result is thrown away." if B.variant == "geo" else
            "On the mock it is a fresh simulation of the same calibrated model with the accumulated state replayed "
            "and these actions added; the result is thrown away.")),
            code("Which simulator runs Sim 1", ref_text(CM, "target = twin if (twin is not None", 0, 1)))
        tw = next((x for x in reversed(B.twin) if x["phase"] == "sim1"), None)
        if tw:
            tr.add(st, table("Twin prediction per cell", ["cell", "capacity Mbit/s (fitted)", "PRB %", "asleep"],
                             [[c["Viavi.Cell.Name"], tw["capacity"].get(c["Viavi.Cell.Name"]), c["RRU.PrbTotDl"],
                               bool(c["Viavi.isEnergySaving"])] for c in tw["cells"]]))
    else:
        explain_network(st, "sim2", k)
    tr.add(st, kpi_table(k, "Predicted KPIs per sector" if phase == "sim1" else "Measured after the change"),
           text("Summary returned to the harness" + (" (the Validator's \"### Simulation Results\")" if phase == "sim1"
                                                      else ""), summary))
    st["summary"] = f"{k.get('avg_throughput_mbps', 0):.2f} Mbit/s per user · " \
                    f"{k.get('sleeping_cells', 0)}/{k.get('total_cells', 0)} cells asleep"


def hook_sim1(real, actions):
    """The harness's sim_test_fn: Sim 1 (the agent's simulate tool passes through)."""
    import experiments.common as common
    if B.phase == "agent_tool":
        return real(actions)
    B.sim1_n += 1
    if B.sim1_n > 1:                       # Sim 1 again after the pre-check rejected some actions
        st = B.tr.find("precheck")
        summary, k = real(actions)
        if st is not None:
            B.tr.add(st, kv("Sim 1 again on what is left", [("actions", len(actions)),
                                                            ("throughput", k.get("avg_throughput_mbps"))]),
                     text("Its summary (what the Validator reads)", summary))
        B.sim1_last = (summary, k)
        return summary, k
    emit_menu(actions, "Sim 1")
    B.phase = "sim1"
    with B.tr.stage("sim1") as st:
        summary, k = real(actions)
        if "sim1_drop" in B.sc["stage"]:
            orig = k["avg_throughput_mbps"]
            k = json.loads(json.dumps(k))
            intent = float(B.harness.operator_intent.split()[0])
            k["avg_throughput_mbps"] = round(intent * 0.9, 3)
            summary = common._kpi_to_text_viavi(k)
            B.tr.staged("Sim 1's predicted throughput", "the summary and KPIs sim_test_fn returns to the harness",
                        f"{orig} Mbit/s", f"{k['avg_throughput_mbps']} Mbit/s (90% of the intent)")
        sim_section(st, actions, summary, k, "sim1")
    B.phase = "step"
    B.sim1_last = (summary, k)
    return summary, k


def hook_precheck(real, self, proposed, sim1_kpis):
    """OpsLayer.precheck: each sleep's and cut's own sector on Sim 1's prediction."""
    with B.tr.stage("precheck") as st:
        kept, rejected = real(self, proposed, sim1_kpis)
        per = (sim1_kpis or {}).get("per_site") or {}
        keys = sorted(per)
        rows = []
        for a in proposed:
            c = a["cell_id"]
            if a["action"] not in ("sleep", "set") or (a["action"] == "set" and not a.get("reduce")):
                continue
            s = per.get(keys[c], {}) if c < len(keys) else {}
            r = next((x for x in rejected if x["cell_id"] == c), None)
            rows.append([act(a)["label"], s.get("n12_prb"), s.get("n1_prb"), round(s.get("avg_qos", 0), 2),
                         {"v": "REJECT: " + r["reason"].split("predicts ")[-1] if r else "pass",
                          "tone": "bad" if r else "ok", **({"new": "ops"} if r else {})}])
        B.tr.add(st, table("Each sleep and cut on Sim 1's prediction", ["action", "coverage PRB %", "N1 PRB %",
                                                                         "sector Mbit/s", "verify.precheck"], rows,
                           note=f"A sleep fails if its sector's coverage cell goes over {self.cfg.coverage_prb_max:g}% or "
                                f"its users under the floor; a failed cell is quarantined. If any fails, Sim 1 runs again "
                                f"on the rest."),
                 code("OpsLayer.precheck", ref_func(type(self).precheck)))
        st["summary"] = f"{len(rejected)} rejected: " + ", ".join(name_of(r["cell_id"]) for r in rejected) if rejected \
            else f"all {len(rows)} pass"
    return kept, rejected


def hook_validate(real, **kw):
    """agent.validator.validate: the LLM Validator (streamed) or the code validator."""
    import agent.validator as va
    prop = kw["proposed_actions"]
    if "menu" not in B.emitted:
        emit_menu(prop, "the Validator (no Sim 1: nothing proposed)")
    llm = kw["llm"]
    code_v = callable(getattr(type(llm), "decide", None))
    tr = B.tr
    with tr.stage("validator", title="Code validator" if code_v else "Validator LLM",
                  kind="code" if code_v else "model", **({"new": "agentic"} if code_v and B.harness.agentic else {})) as st:
        if not prop:
            out = real(**kw)
            tr.add(st, note("Nothing proposed: validate() returns at once, no call."))
            st["summary"] = "skipped: nothing proposed"
            B.validator = {"kw": kw, "out": out}
            return out
        if code_v:
            n0 = len(B.calls.get("decide", []))
            out = real(**kw)
            d = (B.calls.get("decide") or [None])[-1] if len(B.calls.get("decide", [])) > n0 else None
            inp = d["args"][1] if d else None
            tr.add(st, rule("The code validator", "Sim 1's throughput (as the prompt rounds it) < intent → reject every "
                            "sleep and cut", {"Sim 1 throughput": getattr(inp, "sim_kpis", {}).get("avg_throughput_mbps")
                                              if inp else None,
                                              "intent": getattr(inp, "intent_mbps", None) if inp else None},
                            (d or {}).get("result"), True, ref_func(type(llm).decide), "agent/solver.py",
                            "the same primary check the Validator prompt gives the LLM, without a model"))
        else:
            sec = messages("Messages", [{"role": "system", "content": kw.get("system_prompt") or ""},
                                        {"role": "user", "content": "(being built…)"},
                                        {"role": "assistant", "content": "", "reasoning": "", "streaming": True}])
            tr.add(st, sec)
            llm.on_start, llm.on_update = streamer(st, sec)
            n0 = len(llm.calls)
            out = real(**kw)
            call = llm.calls[-1] if len(llm.calls) > n0 else None
            tr.add(st, call_kv(call, [("reply format", (kw.get("info") or {}).get("format"))]))
        approved, rejected, raw, el = out
        status = B.harness_mod.status_of(raw, B.harness_mod.read_decision)
        tr.add(st, kv("What validate() returns", [("status", status), ("approved", [act(a)["label"] for a in approved
                                                                                    if isinstance(a, dict) and "cell_id" in a]),
                                                  ("rejected", [f"{a.get('action')} {a.get('cell_id')}: {a.get('reason', '')}"
                                                                for a in rejected if isinstance(a, dict)])]),
               code("validate", ref_func(va.validate, 60)))
        B.validator = {"kw": kw, "out": out, "status": status}
        st["summary"] = f"{status}: rejected {len(rejected)} of {len(prop)} in {el:.0f} s"
    return out


def emit_veto(next_input: list[dict] | None, where: str) -> None:
    """Fail-closed and veto-only: approved = proposed − the sleeps and cuts the Validator rejected (mirrored);
    then the coordination locks (mirrored)."""
    if "veto" in B.emitted:
        return
    B.emitted.add("veto")
    import agent.harness as hm
    from agent.energy_policy.actions import as_cell_id
    tr, h = B.tr, B.harness
    v = getattr(B, "validator", None)
    with tr.stage("veto") as st:
        if not v:
            tr.add(st, note("No Validator answer (degraded mode): nothing approved."))
            st["summary"] = "nothing to apply"
            return
        prop = v["kw"]["proposed_actions"]
        approved_v, rejected, raw, _ = v["out"]
        status = v.get("status") or ("skipped" if not prop else hm.status_of(raw, hm.read_decision))
        sleeps = {a["cell_id"]: a for a in prop if a["action"] == "sleep"}
        cuts: dict[int, list] = {}
        for a in prop:
            if a["action"] == "set" and a.get("reduce"):
                cuts.setdefault(a["cell_id"], []).append(a)
        degraded = B.planner.get("mode") == "degraded"
        if h.safety.fail_closed and (degraded or status in hm.FAILED):
            rej = [{**a, "rejected_by": "gr.fail_closed"} for a in [*sleeps.values(), *(x for l in cuts.values() for x in l)]]
            why = f"fail closed: Validator {status}"
        else:
            vetoed: dict[int, list] = {}
            for r in rejected:
                kind = r.get("action") if isinstance(r, dict) else None
                c = as_cell_id(r.get("cell_id")) if kind in ("sleep", "set") else None
                if c is None or c in vetoed:
                    continue
                if kind == "sleep" and c in sleeps:
                    vetoed[c] = [{**sleeps[c], "rejected_by": "gr.validator_veto", "reason": r.get("reason", "")}]
                elif kind == "set" and c in cuts:
                    vetoed[c] = [{**a, "rejected_by": "gr.validator_veto"} for a in cuts[c]]
            rej = [x for l in vetoed.values() for x in l]
            why = "veto-only"
        ids = {r["cell_id"] for r in rej}
        appr = [a for a in prop if a["cell_id"] not in ids]
        tr.add(st, note("The harness does not take the Validator's approved list: approved = proposed minus the "
                        "sleeps and cuts it rejected. A wake cannot be vetoed (it only adds capacity). An unusable "
                        "Validator answer rejects every sleep and cut (fail closed, plan step 1)."),
               chain("Veto", [act(a) for a in prop],
                     [{"name": "gr.fail_closed" if why != "veto-only" else "gr.validator_veto", "condition": why,
                       "fired": bool(rej), "removed": [act(a, a.get("reason") or a["rejected_by"]) for a in rej],
                       "ref": ref_text(H, "# Veto-only semantics", 0, 9),
                       **({"new": "failclosed"} if why != "veto-only" else {})}],
                     [act(a) for a in appr], "proposed", "approved"))
        locks = h.coord_locks or {}
        if locks:
            keep, refused = [], []
            for a in appr:
                who = locks.get(a["cell_id"])
                (refused if who and (a["action"] == "sleep" or (a["action"] == "set" and a.get("reduce"))) else keep).append(a)
            B.coord_mine = {"refused": [a["cell_id"] for a in refused], "locks": dict(locks)}
            appr_after = keep
        else:
            appr_after = appr
        B.approved_mine = appr_after
        if next_input is not None:
            tr.add(st, mirror("Approved recomputed vs what the harness passed on", keys_of(appr_after),
                              keys_of(next_input), f"veto-only{' and the coordination locks' if locks else ''}, "
                                                   f"against {where}'s input"))
        st["summary"] = f"approve {len(appr)}" + (", rejected " + ", ".join(name_of(c) for c in sorted(ids)) if ids else "")


def hook_gate(real, self, step, timestamp, approved, names, sleeping, ops=None, make_wake=None):
    """Governance.gate: autonomy levels, the blast radius, approvals (waits for the operator), overrides."""
    emit_veto(approved, "Governance.gate")
    B.emitted.add("gate")
    tr = B.tr
    n0 = len(self.audit.entries)
    with tr.stage("gate") as st:
        emit_coord(st)
        sec = note("Governance is deciding (an approval request waits up to approval.wait_s for the operator)…")
        tr.add(st, sec)
        t0 = time.time()
        res = real(self, step, timestamp, approved, names, sleeping, ops, make_wake)
        ap = res.info.get("approval")
        sec["body"] = (f"Approval request {ap['request']} for {ap['actions']} action(s): {ap['outcome']}"
                       f"{' by ' + ap['by'] if ap.get('by') else ''}, after {time.time() - t0:.0f} s."
                       if ap else "No action needed approval: each went by its sector's level.")
        new = self.audit.entries[n0:]
        tr.add(st, table("Each approved action's autonomy level", ["action", "sector", "level"],
                         [[act(a)["label"], names.get(a["cell_id"]), self.level(names.get(a["cell_id"]))] for a in approved]),
               items("Applied", [act(a, ("approved by " + a["approved_by"]) if a.get("approved_by") else "") for a in res.apply]),
               items("Refused", [{**act(a, why), "tone": "bad", "new": "governance"} for a, rid, why in res.refused]),
               items("Recommended only (not applied)", [act(a, a.get("why")) for a in res.recommended]),
               table("Audit entries this step (RUN/governance/audit.jsonl, hash-chained)", ["kind", "by", "data"],
                     [[e.get("kind"), e.get("actor"), json.dumps(e.get("data"), default=str)[:200]] for e in new]),
               code("Governance.gate", ref_func(type(self).gate, 90)))
        st["summary"] = f"apply {len(res.apply)}" + (", refused " + ", ".join(name_of(a["cell_id"]) for a, _, _ in res.refused)
                                                     if res.refused else "") + \
                        (f", approval {res.info.get('approval', {}).get('outcome')}" if res.info.get("approval") else "")
    return res


def emit_coord(st: dict) -> None:
    """The coordination locks (inline in _step, mirrored in emit_veto) as sections of the gate stage."""
    cm = getattr(B, "coord_mine", None)
    if not cm:
        return
    B.tr.add(st, rule("coord.locked", "another automation function holds a lock on the sector: no sleep or cut "
                      "there (wakes go)", {"locks": {name_of(c): w for c, w in cm["locks"].items()}},
                      [name_of(c) for c in cm["refused"]], bool(cm["refused"]), rule_ref("coord.locked"), PR,
                      "refused before governance"))
    B.tr.data["stages"][-1]["sections"][-1]["new"] = "coordination"


def emit_gate_coord_only() -> None:
    """The gate stage when there are coordination locks but no governance."""
    if "gate" in B.emitted or not B.harness.coord_locks:
        return
    B.emitted.add("gate")
    with B.tr.stage("gate", title="Coordination locks", new="coordination") as st:
        emit_coord(st)
        st["summary"] = "refused " + (", ".join(name_of(c) for c in (getattr(B, "coord_mine", None) or {}).get("refused", []))
                                      or "none")


def hook_sim2(real, actions):
    """The harness's sim_apply_fn: Sim 2, the approved actions applied to the network."""
    emit_menu(None, "Sim 1")
    emit_veto(actions if not B.harness.gov else None, "Sim 2")
    emit_gate_coord_only()
    B.phase = "sim2"
    with B.tr.stage("sim2") as st:
        summary, k = real(actions)
        sim_section(st, actions, summary, k, "sim2")
    B.phase = "step"
    return summary, k


def hook_end_step(real, self, approved, state_kpis, price):
    """OpsLayer.end_step: what was applied is recorded, and the step's energy booked."""
    emit_menu(None, "Sim 1")
    emit_veto(approved if not B.harness.gov else None, "the ops layer's end_step")
    emit_gate_coord_only()
    with B.tr.stage("account") as st:
        rec = real(self, approved, state_kpis, price)
        e = rec.get("energy") or {}
        B.tr.add(st, kv("This step's energy (agent/energy_model.step_energy)", [
            ("asleep light / deep / warming up", f"{e.get('asleep_light')} / {e.get('asleep_deep')} / {e.get('warming')}"),
            ("saved", f"{e.get('saved_kwh')} kWh, €{e.get('saved_eur')}"),
            ("by lever", e.get("by_lever")), ("switching cost", f"{e.get('switch_kwh')} kWh"),
            ("symbol shutdown (booked)", f"{e.get('symbol_kwh')} kWh"), ("price", f"{price} $/kWh")]),
                 kv("The ops record of the step (logged as \"ops\")", {k: v for k, v in rec.items() if k != "energy"}),
                 code("OpsLayer.end_step", ref_func(type(self).end_step)))
        st["summary"] = f"saved {e.get('saved_kwh')} kWh this step · {e.get('asleep_light')} light, " \
                        f"{e.get('asleep_deep')} deep asleep"
    return rec


# ── setup, lead-in and staging before the step ───────────────────────────────

def build_plan(sc: dict, cfg: dict, agentic: bool, levers: bool) -> list[dict]:
    """The plan entries this scenario's configuration can have."""
    have = {"governance": bool(cfg.get("governance")), "intents": bool(cfg.get("intents")), "levers": levers,
            "agentic": agentic, "gate": bool(cfg.get("governance")) or "lock" in sc["stage"]}
    out = []
    for p in PLAN:
        if p.get("when") and not have[p["when"]]:
            continue
        out.append({k: v for k, v in p.items() if k != "when"})
    return out


def operator_thread(run_dir: Path) -> None:
    """The staged operator: rejects the first approval request governance writes (pending.json)."""
    from agent.governance import operator_event
    pend = run_dir / "governance" / "pending.json"

    def loop_():
        """Poll for the pending request, wait 4 s as a person would, reject it."""
        t_end = time.time() + 1800
        while time.time() < t_end:
            if pend.exists():
                try:
                    req = json.loads(pend.read_text())
                except ValueError:
                    time.sleep(0.2)
                    continue
                time.sleep(4)
                operator_event(run_dir, "decision", "explainer (staged operator)", "operator",
                               "staged by the explainer: keep the stadium on air", request=req["id"], decision="reject")
                return
            time.sleep(0.3)
    threading.Thread(target=loop_, daemon=True).start()


def run(sid: str, variant: str, out: Path) -> None:
    """Run the scenario's lead-in and its explained step, recording the trace to `out`."""
    sc = S.BY_ID[sid]
    cfg = sc["config"]
    if cfg.get("profile"):
        os.environ["TRAFFIC_PROFILE"] = cfg["profile"]
    if cfg.get("geo_day") and variant == "geo":      # read when the twin is built (connect_scenario below)
        os.environ["GEO_TWIN_DAY"] = cfg["geo_day"]
    t_step = S.pick(sc["time"], variant)
    lead = list(S.pick(sc["lead"], variant) or [])
    standin = os.getenv("EXPLAINER_STANDIN") == "1"
    logging.disable(logging.INFO)

    import pandas as pd
    import agent.context as context_mod
    import agent.harness as harness_mod
    import agent.intent as intent_mod
    import agent.planner_agent as pa
    import experiments.common as common
    import experiments.full_harness_vtzcycle as fh
    from agent.energy_policy.actions import Menu
    from agent.governance import Governance
    from agent.ops import OpsConfig, OpsLayer
    from agent.policy import DEFAULT_POLICY, load_policy
    from agent.solver import CodeValidator
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    policy = load_policy(ROOT / cfg["policy"]) if cfg.get("policy") else DEFAULT_POLICY
    if cfg.get("widen_gate"):
        policy = dc_replace(policy, widen_gate_at_peak=True)
    agentic = bool(getattr(policy, "agentic", False))
    levers = bool(getattr(policy, "multi_lever", False))
    tid = out.stem
    run_dir = ROOT / S.TRACE_DIR / "runs" / tid
    run_dir.mkdir(parents=True, exist_ok=True)
    model = "stand-ins (EXPLAINER_STANDIN=1)" if standin else (os.getenv("LLM_MODEL") or "nemotron")
    tr = Trace(out, {"scenario": sc, "variant": variant, "lanes": LANES,
                     "plan": build_plan(sc, cfg, agentic, levers),
                     "meta_line": [f"{t_step} virtual time", {"mock": "VIAVI mock", "ocudu": "oCUDU live", "geo": "geo twin"}[variant],
                                   f"lead-in {len(lead)} step(s)", f"Planner/Validator: {model}",
                                   "baseline " + S.BASELINE["commit"]]})
    B.tr, B.sc, B.variant = tr, sc, variant
    B.harness_mod = harness_mod
    B.spec_doc = lambda rid: (B.harness.spec.rule_doc(rid) if B.harness else "") or rid

    # the run's inputs
    intents = fh.load_intent_file(str(ROOT / cfg["intents"])) if cfg.get("intents") else None
    governance = fh.load_governance_file(str(ROOT / cfg["governance"])) if cfg.get("governance") else None
    sources = None
    if cfg.get("sources") == "ves":
        from tools import ves
        from tools.sources import load_sources
        spool = run_dir / "ves.jsonl"
        ves.append(spool, ves.event("heartbeat"))
        sources = load_sources({"sources": {"alarm_fault": {"adapter": "ves", "spool": str(spool)}}})
    memory, mem_note = None, ""
    if cfg.get("memory"):
        memory, mem_note = memory_record(variant, policy)
    bindings = None
    if cfg.get("bindings"):
        from agent.catalog import load_catalog
        cat = load_catalog()
        bindings = {n: cat[n]["binding"] for n in cfg["bindings"] if (cat.get(n) or {}).get("binding")}

    # hooks, installed once, active only while B.on
    if variant == "mock":
        install_mock_recorders()
    if variant == "geo":
        install_geo_recorders()
    scenario = common.connect_scenario("")
    B.scenario = scenario
    if variant == "ocudu":
        install_ocudu_recorders(scenario)
        from ocudu_rsg.night_batch import reset_load
        reset_load(scenario)
    around(harness_mod.AgentHarness, "run_iteration",
           lambda real, self, *a, **k: (B.rec("run_iteration", args=a, kwargs=k), real(self, *a, **k))[1])
    around(OpsLayer, "begin_step", stage_verify)
    around(Governance, "begin_step", stage_operator)
    around(Governance, "gate", hook_gate)
    around(intent_mod, "floors_at", stage_intents)
    for name in ("evaluate", "evaluate_exceptions", "build_state", "evaluate_levers", "solve_levers"):
        record_in_assemble(context_mod, name, name)
    B.solve_levers_fn = getattr(context_mod.solve_levers, "__wrapped__", context_mod.solve_levers)

    def shape_rec(real, self, *a, **k):
        """OpsLayer.shape, recorded (inside assemble)."""
        res = real(self, *a, **k)
        B.rec("shape", args=(self, *a), kwargs=k, result=res)
        return res
    around(OpsLayer, "shape", shape_rec)
    around(context_mod, "assemble", hook_assemble)
    around(harness_mod, "plan", hook_plan)
    around(harness_mod, "run_agent", hook_run_agent)
    around(pa.AgentTools, "run", hook_tool_run)

    def screen_rec(real, self, actions_):
        """Menu.screen, recorded with the phase (the agent's simulate screens too)."""
        acts_ = list(actions_)
        res = real(self, acts_)
        B.rec("screen", phase="agent" if B.phase == "agent_tool" else "menu", menu=self, args=(acts_,), result=res)
        return res
    around(Menu, "screen", screen_rec)
    around(Menu, "screen_levers", lambda real, self, kept: (lambda r: (B.rec("screen_levers", result=r), r)[1])(real(self, kept)))
    around(Menu, "why_not", lambda real, self, a: (lambda r: (B.rec("why_not", args=(self, a), result=r), r)[1])(real(self, a)))

    def gate_wakes_rec(real, self, proposed, harness_wakes, urgent=None):
        """OpsLayer.gate_wakes, recorded (input and result)."""
        ensure_planner()
        res = real(self, proposed, harness_wakes, urgent)
        B.rec("gate_wakes", args=(self, [dict(a) for a in proposed]), result=res)
        return res
    around(OpsLayer, "gate_wakes", gate_wakes_rec)
    around(OpsLayer, "gate_levers",
           lambda real, self, proposed: (lambda r: (B.rec("gate_levers", args=(self, proposed), result=r), r)[1])(real(self, proposed)))
    around(harness_mod, "interference_joint_check",
           lambda real, *a, **k: (lambda r: (B.rec("joint_check", args=a, kwargs=k, result=r), r)[1])(real(*a, **k)))
    around(harness_mod, "scope_qos_wakes",
           lambda real, *a, **k: (lambda r: (setattr(B, "static_wake", r), setattr(B, "scoped", True), r)[2])(real(*a, **k)))
    around(OpsLayer, "precheck", hook_precheck)
    around(harness_mod, "validate", hook_validate)
    around(CodeValidator, "decide", lambda real, self, inp: (lambda r: (B.rec("decide", args=(self, inp), result=r), r)[1])(real(self, inp)))
    around(OpsLayer, "end_step", hook_end_step)

    # the loop, with the stand-ins for the lead-in
    loop = fh.DayLoop(scenario, "5 Mbps", llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False,
                      run_dir=run_dir, policy=policy, ops=OpsConfig(), bindings=bindings, intents=intents,
                      governance=governance, sources=sources, memory=memory)
    B.loop, B.harness = loop, loop.harness
    h = loop.harness
    B.solver_text = lambda: pa.solver_plan_text(B.ctx)
    i_step = index_of(t_step)
    idx = [index_of(t) for t in lead]

    with tr.stage("setup") as st:
        tr.add(st, note(sc["story"]))
        ops_cfg = h.ops.cfg
        tr.add(st, kv("The run", [
            ("explained step", f"{t_step} (step {i_step + 1} of the virtual day)"),
            ("network", next(v for v in S.VARIANTS if v["id"] == variant)["blurb"]),
            ("operator intent", loop.operator_intent),
            ("policy", f"{cfg.get('policy') or 'policies/energy defaults'}" + (", widen_gate_at_peak: true" if cfg.get("widen_gate") else "")),
            ("ops layer (NEW)", f"on: change control, depth, verification; hysteresis {ops_cfg.sleep_entry_steps} steps, "
                                f"dwell {ops_cfg.min_dwell_steps}, deep window {tuple(ops_cfg.deep_sleep_window)} h"),
            ("safety (NEW)", f"fail closed: {h.safety.fail_closed}"),
            ("intents (NEW)", cfg.get("intents") or "none (one network intent)"),
            ("governance (NEW)", cfg.get("governance") or "none (every approved action applied)"),
            ("live sources (NEW)", "alarm_fault from a VES spool" if sources else "none (the tools' files)"),
            ("memory (NEW)", mem_note or "none"),
            ("certified bindings", list(bindings) if bindings else "none"),
            ("traffic profile", os.getenv("TRAFFIC_PROFILE") or "weekday"),
            ("Planner / Validator for the step", model),
            ("prompts", f"{h.planner_prompt_id} / {h.validator_prompt_id}" + (" / planner.v4 (agent)" if agentic else "")),
            ("policy hash / prompt hash", f"{h.policy_hash} / {h.prompt_hash}")]))
        from tools.traffic_profile import active_profiles
        prof = common._get_profile(pd.Timestamp("2026-01-01") + pd.Timedelta(minutes=15 * i_step))
        tr.add(st, table("The traffic profile (tools/traffic_profile.py)", ["phase", "hours", "load ratio"],
                         [[{"v": p["name"], "tone": "hi" if p["name"] == prof["name"] else ""},
                           f"{p['start_hour']:02d}:00–{p['start_hour'] + p['duration_hours']:02d}:00",
                           f"{p['ue_ratio']}×"] for p in active_profiles()],
                         note="One list drives the simulator's load and the forecast tool."))
        # the lead-in, with the stand-ins and no recording
        rows = []
        prev = None
        for i in idx:
            if prev is not None and i != prev + 1:
                tr.staged("Virtual clock", "DayLoop.step(i): the lead-in", f"every 15-min step from {hhmm(prev)}",
                          f"jump from {hhmm(prev)} to {hhmm(i)}: the steps between are not run; the network and the "
                          f"ops layer keep the state the lead-in left")
            r = loop.step(i)
            prev = i
            keys = sorted(r["pre_kpis"]["per_site"])
            hits = (r["tool_blocks"].get("rule_hits") or {})
            rows.append([hhmm(i), ", ".join(f"{a['action']} {keys[a['cell_id']]}" for a in r["approved_actions"]) or "-",
                         ", ".join(f"{k} {len(v)}" for k, v in hits.items() if k.startswith(("cc.", "depth", "wake.st"))
                                   and isinstance(v, list)) or "-",
                         round(r["pre_kpis"]["avg_throughput_mbps"], 2)])
        if prev is not None and i_step != prev + 1:
            tr.staged("Virtual clock", "DayLoop.step(i): the explained step", f"the step after {hhmm(prev)}",
                      f"jump from {hhmm(prev)} to {hhmm(i_step)}: the steps between are not run; the network and the "
                      f"ops layer keep the state the lead-in left")
        if rows:
            tr.add(st, table("The lead-in (stand-in Planner and Validator: experiments/tune_policy)",
                             ["time", "applied", "held by the ops layer", "Mbit/s per user"], rows,
                             note="FallbackPlanner answers [] so the harness acts on its candidates; RuleValidator is "
                                  "the code validator. Nothing is recorded; it only brings the network and the ops "
                                  "layer to the explained step."))
        else:
            tr.add(st, note("No lead-in: the explained step is the run's first."))
        asleep = {c: d for c, d in sorted(h.ops.depth.items())}
        tr.add(st, kv("State at the start of the explained step", [
            ("asleep (ops depth)", {name_of_raw(loop, c): d for c, d in asleep.items()} or "none"),
            ("warming up", h.ops.warming or "none"), ("quarantine", {str(c): q for c, q in h.ops.quarantine.items()} or "none"),
            ("hysteresis streaks", {str(c): s_ for c, s_ in h.ops.streak.items() if s_} or "none")]))
        # staging before the step
        if "budget" in sc["stage"]:
            h.ops.step_budget = 1
            tr.staged("This cluster's budget of new sleeps", "OpsLayer.step_budget (set by the coordinator)",
                      "none (one loop alone)", "1 per step")
        if "stale_feed" in sc["stage"] and h.sources.get("alarm_fault") is not None:
            src = h.sources["alarm_fault"]
            src.clock = lambda: time.time() + 3600
            tr.staged("The alarm feed's age", "tools/ves.VesAlarms.clock (the adapter's 'now')", "now",
                      "now + 1 h: the feed has sent nothing for an hour")
        if "operator_reject" in sc["stage"]:
            operator_thread(run_dir)
            tr.staged("The operator's decision", "RUN/governance/operator.jsonl (the dashboard's writer)",
                      "a person on the dashboard", "the explainer rejects the first request after 4 s")
        if mem_note.startswith("staged"):
            tr.staged("The memory record", "the record the run reads at its start (agent/memory.Memory.record)",
                      "no past day for this network", mem_note[len("staged: "):])
        tr.add(st, code("DayLoop.step (the runner's step)", ref_func(fh.DayLoop.step)))
        st["summary"] = f"{len(rows)} lead-in step(s) · {len(asleep)} asleep at the start" + \
                        (f" · {len(tr.data['staged'])} staged" if tr.data["staged"] else "")

    # swap in the recording clients and run the explained step
    if "planner_empty" in sc["stage"]:
        h.llm = StubLLM("[]")
        tr.staged("The Planner's reply", "the Planner client (AgentHarness.llm)", "Nemotron's answer", "[] (no call)")
    elif standin:
        h.llm = FallbackPlanner()
        h.llm.calls, h.llm.on_start, h.llm.on_update = [], None, None
    else:
        h.llm = RecordingLLM("planner")
    if not standin:
        h.validator_llm = RecordingLLM("validator")
    else:
        h.validator_llm = RuleValidator()
    B.static_wake = None
    B.iteration = i_step + 1
    B.on = True
    loop.sim_test_fn = lambda a, _r=loop.sim_test_fn: stage_observe(_r, a) if B.on else _r(a)
    real_sim1, real_sim2 = h.sim_test_fn, h.sim_apply_fn
    h.sim_test_fn = lambda a: hook_sim1(real_sim1, a) if B.on else real_sim1(a)
    h.sim_apply_fn = lambda a: hook_sim2(real_sim2, a) if B.on else real_sim2(a)
    row = loop.step(i_step)
    B.on = False
    finish(row, h, sid)


def name_of_raw(loop, c: int) -> str:
    """A cell id with its sector name before the explained step has measured (from the twin or the mock)."""
    keys = B.result.get("keys")
    if not keys and loop.harness.history:
        keys = sorted(loop.harness.history[-1].pre_kpis.get("per_site") or {})
        B.result["keys"] = keys
    return f"{c} {keys[c]}" if keys and c < len(keys) else str(c)


def span_name(s_: dict, spans: list[dict]) -> str:
    """A span's name indented by its depth in the tree (its parent chain)."""
    by = {x.get("id"): x for x in spans}
    d, p = 0, s_.get("parent")
    while p is not None and d < 8:
        d, p = d + 1, by.get(p, {}).get("parent")
    return "· " * d + str(s_.get("name"))


def memory_record(variant: str, policy) -> tuple[dict | None, str]:
    """The memory record for the memory scenario: the step 11 study's store on the mock (natural), else staged."""
    from agent.memory import Memory
    db = ROOT / "output" / "memory_days" / "step11" / "memory" / "mock_stadium_local.sqlite"
    if variant == "mock" and db.exists():
        m = Memory(db)
        try:
            rec = m.record("mock:data/synthetic", int(policy.memory_days))
        finally:
            m.close()
        if any(s.get("rollbacks") for s in rec.get("sectors", {}).values()):
            return rec, f"{db.relative_to(ROOT)}: {rec['days']} past day(s)"
    sector = "S2/C3" if variant == "ocudu" else "gNB02/C3"
    rec = {"network": f"{variant}:staged", "days": 4, "max_days": int(policy.memory_days), "runs": [],
           "network_events": 0,
           "sectors": {sector: {"days": 4, "sleeps": 6, "asleep_steps": 40, "rollbacks": [13.0, 13.0], "late_wakes": [],
                                "precheck": 0, "breach_steps": 2, "twin_err": None}}}
    return rec, f"staged: {sector} rolled back at 13:00 on 2 of the last 4 days"


def finish(row: dict, h, sid: str) -> None:
    """The log and outcome stages, the remaining mirrors and the verdict."""
    tr = B.tr
    emit_menu(None, "Sim 1")
    emit_veto(None, "-")
    if "mode" in B.emitted or tr.find("mode"):
        st = tr.find("mode")
        tr.add(st, mirror("Mode recomputed vs the harness's", getattr(B, "mode_mine", None), row.get("mode"),
                          "\"agent\" if an exception rule holds, else \"solver\""))
    with tr.stage("log") as st:
        t = row.get("trace") or {}
        spans = t.get("spans") or []
        tr.add(st, kv("The step's trace (agent/trace.step_trace)", [("trace id", t.get("trace_id")),
                                                                     ("spans", len(spans))]),
               table("Spans (in the order they opened; indented under their parent)", ["span", "at ms", "ms", "attributes"],
                     [[span_name(s_, spans), s_.get("at"), s_.get("ms"),
                       json.dumps({k: v for k, v in s_.items() if k not in ("name", "id", "parent", "at", "ms")},
                                  default=str)[:160]] for s_ in spans[:60]]),
               note("Exported to an OpenTelemetry collector when OTEL_EXPORTER_OTLP_ENDPOINT is set (agent/otlp.py); "
                    "the explainer runs without one, so the spans are only logged with the step.", ""),
               code("step_trace", ref_func(sys.modules["agent.trace"].step_trace)))
        if row.get("intents"):
            tr.add(st, kv("Intent report (agent/intent.step_report)", row["intents"]))
            tr.data["stages"][-1]["sections"][-1]["new"] = "intents"
        if row.get("governance"):
            tr.add(st, kv("Governance this step (audit entry)", row["governance"]))
            tr.data["stages"][-1]["sections"][-1]["new"] = "governance"
        if row.get("coordination"):
            tr.add(st, kv("Coordination this step", row["coordination"]))
            tr.data["stages"][-1]["sections"][-1]["new"] = "coordination"
        if row.get("sources"):
            tr.add(st, kv("Live sources this step", {k: {kk: vv for kk, vv in v.items() if kk != "value"}
                                                     for k, v in row["sources"].items()}))
            tr.data["stages"][-1]["sections"][-1]["new"] = "sources"
        tr.add(st, kv("Logged with the step (iterations.jsonl)", [
            ("planner_status / validator_status", f"{row.get('planner_status')} / {row.get('validator_status')}"),
            ("rejected_rules", row.get("rejected_rules")), ("policy_hash", row.get("policy_hash")),
            ("prompt_hash", row.get("prompt_hash"))]))
        st["summary"] = f"{len(spans)} spans · trace {str(t.get('trace_id'))[:12]}"
    tb = row.get("tool_blocks") or {}
    B.result.update(approved=[dict(a) for a in row.get("approved_actions") or []],
                    rejected=[dict(a) for a in row.get("rejected_actions") or []],
                    hits=tb.get("rule_hits") or {}, ops=row.get("ops") or {}, mode=row.get("mode"),
                    exceptions=sorted((row.get("exceptions") or {}).keys()) if isinstance(row.get("exceptions"), dict)
                    else row.get("exceptions"), planner_raw=row.get("planner_raw"),
                    guard="guard.throughput" in (tb.get("rule_hits") or {}))
    if B.variant == "geo":                            # what the geo scenarios' checks read
        post = row.get("post_kpis") or row.get("pre_kpis") or {}
        g = {k: v for k, v in ((post.get("extra") or {}).get("geo") or {}).items() if k != "ues"}
        slept = {k for k, v in (post.get("per_site") or {}).items() if v.get("n1_sleeping")}
        B.result.update(geo_post=g, stadium_users=(post.get("per_site") or {}).get("gNB02/C3", {}).get("n1_active_ues"),
                        ho_out_slept={k: v.get("n1_ho_out", 0) for k, v in (post.get("per_site") or {}).items()
                                      if k in slept and v.get("n1_ho_out")})
    met, why = S.check(sid, B.result)
    with tr.stage("outcome") as st:
        post = row.get("post_kpis") or {}
        tr.add(st, kv("What the step decided", [
            ("proposed (after the harness rules)", [act(a)["label"] for a in row.get("proposed_actions") or []]),
            ("applied", [act(a)["label"] for a in row.get("approved_actions") or []]),
            ("rejected", [f"{act(a)['label']}: {a.get('rejected_by')}" for a in row.get("rejected_actions") or []]),
            ("recommended only", [act(a)["label"] for a in row.get("recommended_actions") or []]),
            ("throughput before → after", f"{B.result.get('tp')} → {post.get('avg_throughput_mbps', B.result.get('tp'))}"),
            ("time: Planner / Validator / step", f"{row.get('planner_elapsed_s', 0):.1f} s / "
                                                 f"{row.get('validator_elapsed_s', 0):.1f} s / {row.get('total_elapsed_s', 0):.1f} s")]),
               note(f"Expected: {B.sc['expect']}. Observed: {why}.", "ok" if met else "bad"))
        st["summary"] = ("✓ " if met else "✗ ") + why
    tr.set(result={k: v for k, v in B.result.items() if k not in ("util",)}, iteration_row=row)
    tr.finish("done", verdict={"met": met, "why": why, "expect": B.sc["expect"]})


def main() -> None:
    """Parse the arguments, run the step, and record an error in the trace if it fails."""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenario", required=True, choices=sorted(S.BY_ID))
    p.add_argument("--variant", required=True, choices=[v["id"] for v in S.VARIANTS])
    p.add_argument("--out", required=True)
    a = p.parse_args()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        run(a.scenario, a.variant, out)
    except Exception as exc:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        try:
            data = json.loads(out.read_text())
            data.update(status="error", error=f"{exc}\n\n{tb}", finished=time.time())
            out.write_text(json.dumps(data, indent=1, default=str))
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
