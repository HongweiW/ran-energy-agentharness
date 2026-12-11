"""Run one scenario as one live, traced step of the full harness.

    python -m explainer.step --scenario night_sleep --backend mock --out output/explainer/x.json

Role in the explainer: the server (explainer/server.py) starts this in its
own process for every scenario run, with the backend's environment
(USE_MOCK_RSG=1, or RAN_BACKEND=ocudu + HARNESS_DATA_DIR=data/ocudu) and the
LLM endpoint. A process per step because the tools fix their data folder at
import time, so the mock (data/synthetic) and oCUDU (data/ocudu) cannot share
one.

What runs is the harness itself, unchanged: experiments/common.make_sim_fns,
agent.harness.AgentHarness.run_iteration, the five tools, the Planner and
Validator prompts, the mock RSG or oCUDU. The explainer only wraps functions
at runtime (agent.harness.assemble / plan / validate, the tool queries in
agent.context, the simulators, the oCUDU transport, the LLM) to record what
each read and returned. Two things it computes itself, and checks against
the harness's own result in the trace: the per-cell guidance breakdown and
the chain of harness rules between the Planner and Sim 1, which live inline
in agent/context.assemble and AgentHarness.run_iteration.

The per-iteration body of experiments/full_harness_vtzcycle.run (observe,
derived inputs, reactive wake candidates) is repeated here line for line,
since that loop runs a whole day and the explainer runs one step.
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from explainer.scenarios import BY_ID, check  # noqa: E402
from explainer.trace import (Trace, actions, code, flow, kv, messages, note, ref_block,  # noqa: E402
                             ref_func, ref_text, rule, table, text)

H = "agent/harness.py"
C = "agent/context.py"
PR = "policies/energy/rules.yaml"      # the rules agent/energy_policy evaluates
R = "experiments/full_harness_vtzcycle.py"
CM = "experiments/common.py"


# ── recording state shared by the wrappers ──────────────────────────────────

class Rec:
    """What the wrappers record during the step, by phase."""
    phase = "warmup"
    mock_queries: list[dict] = []
    ocudu: list[dict] = []          # transport calls
    parse: list[dict] = []          # parse_reports summaries
    users: list[dict] = []          # users_per_cell calls
    twin: list[dict] = []           # twin predictions
    tools: dict[str, list] = {}


def _phase(name: str) -> None:
    Rec.phase = name


# ── LLM recorder ─────────────────────────────────────────────────────────────

class RecordingLLM:
    """An OpenAI-compatible chat model with the call surface the harness uses
    (invoke(messages) -> .content). It sends the same request
    experiments/common.get_llm's ChatOpenAI would (temperature 0.1,
    LLM_MAX_TOKENS, the endpoint's model), streams it, and records the
    request, the reasoning the server returns separately (vLLM's reasoning
    parser), the answer, the token counts and the time. The harness gets only
    .content, as with ChatOpenAI."""

    def __init__(self, role: str) -> None:
        from openai import OpenAI
        self.role = role
        self.base = os.getenv("CDSW_API_URL", "http://localhost:8000/v1")
        self.model = os.getenv("LLM_MODEL", "nemotron")
        self.max_tokens = int(os.getenv("LLM_MAX_TOKENS", "8192"))
        self.timeout = float(os.getenv("LLM_TIMEOUT", "300"))
        self.client = OpenAI(base_url=self.base, api_key=os.getenv("CDSW_API_KEY") or "EMPTY",
                             timeout=self.timeout)
        self.calls: list[dict] = []
        self.on_update = None        # callback(call) while streaming
        self.response_format = None  # set by bind(): the reply schema the endpoint is asked to enforce

    def bind(self, response_format=None, **_):
        """The same recorder (same calls list) asking the endpoint to enforce a reply's JSON Schema,
        as agent/llm_call.call does with ChatOpenAI."""
        bound = copy.copy(self)
        bound.response_format = response_format
        return bound

    def invoke(self, msgs: list[dict]):
        rf = self.response_format
        call = {"role": self.role, "endpoint": self.base, "model": self.model, "temperature": 0.1,
                "max_tokens": self.max_tokens, "messages": msgs, "reasoning": "", "content": "",
                "finish_reason": None, "usage": None, "elapsed_s": None, "t0": time.time(),
                "response_format": rf["json_schema"]["name"] if rf else None}
        self.calls.append(call)
        stream = self.client.chat.completions.create(
            model=self.model, messages=msgs, temperature=0.1, max_tokens=self.max_tokens,
            stream=True, stream_options={"include_usage": True}, **({"response_format": rf} if rf else {}))
        for chunk in stream:
            if chunk.usage:
                call["usage"] = chunk.usage.model_dump()
            for ch in chunk.choices or []:
                d = ch.delta
                r = getattr(d, "reasoning", None) or getattr(d, "reasoning_content", None) \
                    or (d.model_extra or {}).get("reasoning") or (d.model_extra or {}).get("reasoning_content")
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
        return SimpleNamespace(content=call["content"])


class StubLLM:
    """A staged Planner that answers a fixed text without calling a model."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict] = []
        self.on_update = None

    def invoke(self, msgs):
        call = {"role": "planner", "endpoint": "(staged: no call)", "model": "stub", "messages": msgs,
                "reasoning": "", "content": self.reply, "finish_reason": "staged", "usage": None,
                "elapsed_s": 0.0}
        self.calls.append(call)
        if self.on_update:
            self.on_update(call)
        return SimpleNamespace(content=self.reply)


# ── helpers ──────────────────────────────────────────────────────────────────

def _paragraph(block: str, prefix: str) -> str:
    """The paragraph of a prompt block that starts with prefix (blank-line separated)."""
    for para in block.split("\n\n"):
        p = para.strip("\n")
        if p.startswith(prefix):
            return p
    return ""


def _acts(lst) -> list[dict]:
    return [dict(a) for a in (lst or [])]


def _data_file(name: str) -> tuple[str, str]:
    """(repo-relative path, provenance) of a tool's data file."""
    from tools.data_dir import DATA_DIR
    p = DATA_DIR / name
    rel = str(p.relative_to(PROJECT_ROOT)) if str(p).startswith(str(PROJECT_ROOT)) else str(p)
    prov = "synthetic: written by generators/ (python generators/generate_all.py)"
    pj = DATA_DIR / "PROVENANCE.json"
    if pj.exists():
        try:
            prov = json.loads(pj.read_text()).get(name, prov) + "  (data/ocudu/PROVENANCE.json, ocudu_rsg/build_data.py)"
        except ValueError:
            pass
    return rel, prov


def _ts_norm(df, ts):
    import pandas as pd
    ref = df["timestamp"].iloc[0].normalize()
    return ref + pd.Timedelta(hours=ts.hour, minutes=ts.minute)


# ── the step ─────────────────────────────────────────────────────────────────

def run(scenario_id: str, backend: str, out: Path) -> None:
    sc = BY_ID[scenario_id]
    import pandas as pd

    model = os.getenv("LLM_MODEL", "nemotron")
    trace = Trace(out, {
        "id": out.stem, "scenario": sc, "backend": backend, "model": model,
        "time": sc["time"], "intent": sc["intent"],
        "backend_label": {"mock": "VIAVI mock (mock_rsg, calibrated on VIAVI runs)",
                          "ocudu": "oCUDU live (DU + CU-CP, ocudu_rsg)"}[backend],
    })
    logging.disable(logging.INFO)

    import agent.context as context_mod
    import agent.harness as harness_mod
    import experiments.common as common
    from agent.context import ALL_TOOLS
    from agent.harness import AgentHarness
    from agent.policy import DEFAULT_POLICY
    from tools.traffic_profile import active_profiles

    policy = DEFAULT_POLICY
    ts = pd.Timestamp.now().normalize() + pd.Timedelta(hours=int(sc["time"][:2]), minutes=int(sc["time"][3:]))
    intent = sc["intent"]
    stages = set(sc.get("stage", []))
    seed = sc["seed"].get(backend, [])
    result: dict = {"staged_cell": None}

    # ── Setup ────────────────────────────────────────────────────────────────
    with trace.stage("setup", "Scenario setup", "code", "harness",
                     f"{sc['time']} · seed {seed or 'all awake'}") as st:
        profile = common._get_profile(ts)
        trace.add(st, note(sc["story"]))
        trace.add(st, kv("The step", [
            ("Time of day (virtual clock)", sc["time"]),
            ("Traffic phase", f"{profile['name']}: {profile['ue_ratio']}x the base load "
                              f"({int(200 * profile['ue_ratio'])} UEs on the mock)"),
            ("Operator intent", f"{intent} (per-user DL throughput floor)"),
            ("Policy", f"{policy.name}: prb_sleep_threshold={policy.prb_sleep_threshold}%, "
                       f"prb_sleep_threshold_peak={policy.prb_sleep_threshold_peak}%, "
                       f"throughput_headroom={policy.throughput_headroom}, surge_ratio={policy.surge_ratio}, "
                       f"overload_threshold_pct={policy.overload_threshold_pct}%"),
            ("Tools enabled", ", ".join(sorted(ALL_TOOLS))),
            ("Cells asleep before the step", seed or "none"),
            ("Planner / Validator", f"{model} @ {os.getenv('CDSW_API_URL', '')}"),
        ]))
        trace.add(st, table("The 24 h traffic profile (tools/traffic_profile.py)",
                            ["phase", "hours", "load ratio"],
                            [[{"v": p["name"], "tone": "hi" if p is profile or p["name"] == profile["name"] else ""},
                              f"{p['start_hour']:02d}:00-{p['start_hour'] + p['duration_hours']:02d}:00",
                              f"{p['ue_ratio']}x"] for p in active_profiles()],
                            note="One list drives the simulator's load and the forecast tool."))
        trace.add(st, code("Where the thresholds are defined", ref_func(type(policy))),
                  code("How the load is set for this time", ref_func(common._get_profile),
                       "make_sim_fns scales the scenario's UE count by the phase's ue_ratio before every simulation."))

        scenario = common.connect_scenario("")
        if backend == "ocudu":
            _install_ocudu_recorders(scenario)
            from ocudu_rsg.night_batch import reset_load
            reset_load(scenario)
        else:
            _install_mock_recorders()

        seed_actions = [{"action": "sleep", "cell_id": c, "reason": "starting state"} for c in seed]
        _phase("warmup")
        sim_test_fn, sim_apply_fn, set_virtual_ts = common.make_sim_fns(scenario, replay_actions=seed_actions or None)
        trace.add(st, code("Building the simulation functions", ref_func(common.make_sim_fns, 60),
                           "Sim 1 (sim_test_fn) never changes the network state; Sim 2 (sim_apply_fn) commits. "
                           "A warm-up simulation maps cell ids to cell names; replay_actions put the starting "
                           "state in place." + (" On oCUDU, Sim 1 runs on the twin (scenario.twin) and "
                                                "observations and Sim 2 on the live network." if backend == "ocudu" else "")))
        bindings = None
        if sc.get("bindings"):
            from agent.catalog import load_catalog
            cat = load_catalog()
            bindings = {n: cat[n]["binding"] for n in sc["bindings"] if (cat.get(n) or {}).get("binding")}
            trace.add(st, kv("Certified datasets bound to a role (as discovery would choose them)",
                             {n: b for n, b in bindings.items()},
                             note="agent/catalog.load_catalog reads data/catalog_policy.yaml; the binding names "
                                  "the role reader (agent/roles.py) and maps the file's columns to its fields."))
        st["summary"] = f"{profile['name']} {profile['ue_ratio']}x · {len(seed)} cells asleep at start"

    # ── Observe ──────────────────────────────────────────────────────────────
    _phase("observe")
    with trace.stage("observe", "Network KPI report", "net", "network") as st:
        set_virtual_ts(ts)
        _, kpis = sim_test_fn([])
        _explain_observe(trace, st, backend, scenario, kpis)

        if "neighbour_hot" in stages:
            _stage_neighbour_hot(trace, kpis, ts, policy, intent, result, context_mod)

        site_keys = sorted(kpis["per_site"].keys())
        cell_ids = list(range(len(site_keys)))
        utilization = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(site_keys)}
        kpi_summary = common._kpi_to_text_viavi(kpis)
        sleeping_ids = [j for j, k in enumerate(site_keys) if kpis["per_site"][k]["n1_sleeping"]]
        tp = kpis.get("avg_throughput_mbps", 0)

        if "auto_intent_guard" in stages and tp >= float(intent.split()[0]) * policy.throughput_headroom:
            new = f"{math.ceil(tp / policy.throughput_headroom * 10 + 1) / 10:g} Mbps"
            trace.staged("Operator intent", "the intent string passed to AgentHarness",
                         intent, new + f" (measured {tp:.2f} Mbps had more than 10% headroom over {intent})")
            intent = new
        if "auto_intent_qos" in stages and tp >= float(intent.split()[0]):
            new = f"{math.ceil(tp * 10 + 2) / 10:g} Mbps"
            trace.staged("Operator intent", "the intent string passed to AgentHarness",
                         intent, new + f" (measured {tp:.2f} Mbps already met {intent})")
            intent = new
        intent_mbps = float(intent.split()[0])

        wake_cands = sorted(sleeping_ids, key=lambda j: kpis["per_site"][site_keys[j]]["n12_prb"],
                            reverse=True) if tp < intent_mbps else []

        trace.add(st, text("The KPI table the Planner reads (\"### Current Network KPIs\")", kpi_summary,
                           note="experiments/common._kpi_to_text_viavi. The same format is Sim 1's summary for the "
                                "Validator; its first line is quoted in the Validator's THROUGHPUT rule."),
                  code("KPI dict to prompt text", ref_func(common._kpi_to_text_viavi)))
        trace.add(st, kv("Inputs the runner derives for the harness", [
            ("cell_ids", cell_ids),
            ("current_utilization {cell: N1 PRB %}", utilization),
            ("sleeping_cell_ids", sleeping_ids),
            ("current_throughput_mbps", tp),
            ("static_wake_candidates (reactive)", wake_cands or None),
        ]), code("Where the runner derives them (per-iteration body)",
                 ref_text(R, "_, kpis = sim_test_fn([])", 0, 20)))
        trace.add(st, rule("Reactive wake candidates", "avg_throughput_mbps < intent  →  all sleeping cells, "
                           "most loaded N12 first",
                           {"avg_throughput_mbps": tp, "intent": intent_mbps, "sleeping": sleeping_ids},
                           wake_cands, bool(wake_cands), ref_text(R, "Reactive wake candidates", 0, 7),
                           "experiments/full_harness_vtzcycle.py (the runner, not the harness)",
                           "used by the harness's wake fallback and added to the Planner's own answer"))
        st["summary"] = (f"avg {tp:.2f} Mbps/user · {len(sleeping_ids)}/{len(cell_ids)} N1 asleep · "
                         f"PRB {min(utilization.values()):.0f}-{max(utilization.values()):.0f}%")
        st["outputs"] = "KPI table + utilization, sleeping set, throughput"
    result.update(cell_ids=cell_ids, utilization=utilization, sleeping_before=sleeping_ids, throughput=tp,
                  intent_mbps=intent_mbps, reactive_wake=wake_cands,
                  gate_base=policy.prb_sleep_threshold, gate_peak=policy.prb_sleep_threshold_peak)

    # ── wrappers around the harness's own steps ──────────────────────────────
    planner_llm = StubLLM("[]") if "planner_empty" in stages else RecordingLLM("planner")
    validator_llm = RecordingLLM("validator")
    if "planner_empty" in stages:
        trace.staged("Planner reply", "the Planner LLM (agent/planner.plan's llm.invoke)",
                     "Nemotron's answer", "[] (no call is made)")
    ctxbox: dict = {}
    real_assemble, real_plan, real_validate = harness_mod.assemble, harness_mod.plan, harness_mod.validate
    _install_tool_recorders(context_mod)

    def assemble_w(**kw):
        Rec.tools = {}
        ctx, block = real_assemble(**kw)
        ctxbox.update(ctx=ctx, block=block, kw=kw)
        _emit_tools(trace, ctx, block, kw, policy)
        _emit_guidance(trace, ctx, block, kw, policy, bindings)
        return ctx, block

    def plan_w(**kw):
        acts, raw, el = _run_planner(trace, real_plan, kw, planner_llm, stages)
        if "inject_sleep" in stages:
            ctx = ctxbox["ctx"]
            cands = set(ctx.get("sleep_candidates") or [])
            pool = [c for c in cell_ids if c not in cands and c not in sleeping_ids]
            x = max(pool, key=lambda c: utilization.get(c, 0)) if pool else None
            if x is not None:
                result["staged_cell"] = x
                inj = {"action": "sleep", "cell_id": x, "reason": "staged: not a candidate"}
                trace.staged("Planner's parsed actions", "agent.planner.plan's return value",
                             f"the {len(acts)} actions Nemotron proposed",
                             f"the same + sleep {x} (N1 PRB {utilization.get(x)}%, not a candidate)")
                acts = acts + [inj]
                st = trace.find("planner")
                trace.add(st, actions("Parsed actions after the staged injection", None, acts,
                                      note=f"Cell {x} (N1 PRB {utilization.get(x)}%, not a candidate) was added "
                                           "after the real reply was parsed."))
        ctxbox["planner_actions"] = _acts(acts)
        ctxbox["planner_raw"] = raw
        return acts, raw, el

    def sim1_w(actions_):
        _emit_rules(trace, ctxbox, sleeping_ids, wake_cands, actions_, cell_ids)
        _phase("sim1")
        with trace.stage("sim1", "Sim 1: digital-twin test", "net",
                         "twin" if backend == "ocudu" else "network") as st:
            summary, k = sim_test_fn(actions_)
            if "sim1_drop" in stages:
                orig = k["avg_throughput_mbps"]
                k = json.loads(json.dumps(k))
                k["avg_throughput_mbps"] = round(intent_mbps * 0.9, 3)
                summary = common._kpi_to_text_viavi(k)
                trace.staged("Sim 1 predicted throughput", "the summary sim_test_fn returns to the harness",
                             f"{orig} Mbps", f"{k['avg_throughput_mbps']} Mbps (90% of the intent)")
            _explain_sim(trace, st, backend, scenario, actions_, k, summary, "sim1")
            ctxbox["sim1"] = (summary, k)
        return summary, k

    def validate_w(**kw):
        if "rules" not in ctxbox:
            _emit_rules(trace, ctxbox, sleeping_ids, wake_cands, kw["proposed_actions"], cell_ids)
        out_ = _run_validator(trace, real_validate, kw, validator_llm, ctxbox)
        ctxbox["validator"] = out_
        return out_

    def sim2_w(actions_):
        _emit_veto(trace, ctxbox, actions_)
        _phase("sim2")
        with trace.stage("sim2", "Sim 2: apply to the network", "net", "network") as st:
            summary, k = sim_apply_fn(actions_)
            _explain_sim(trace, st, backend, scenario, actions_, k, summary, "sim2")
            ctxbox["sim2"] = (summary, k)
        return summary, k

    harness_mod.assemble, harness_mod.plan, harness_mod.validate = assemble_w, plan_w, validate_w
    harness = AgentHarness(llm=planner_llm, sim_test_fn=sim1_w, sim_apply_fn=sim2_w,
                           operator_intent=intent, enabled_tools=ALL_TOOLS, validator_llm=validator_llm,
                           policy=policy, bindings=bindings)
    it = harness.run_iteration(
        iteration=1, timestamp=ts, kpi_summary=kpi_summary, cell_ids=cell_ids,
        current_utilization=utilization, static_wake_candidates=wake_cands or None,
        sleeping_cell_ids=sleeping_ids, current_throughput_mbps=tp, pre_kpis=kpis)
    if "rules" not in ctxbox:
        _emit_rules(trace, ctxbox, sleeping_ids, wake_cands, it.proposed_actions)
    if "veto" not in ctxbox:
        _emit_veto(trace, ctxbox, it.approved_actions)
    _check_mirrors(trace, ctxbox, it)

    # ── Outcome ──────────────────────────────────────────────────────────────
    tb = it.tool_context.get("tool_blocks", {})
    result.update(tool_blocks=tb, approved=_acts(it.approved_actions), rejected=_acts(it.rejected_actions),
                  proposed=_acts(it.proposed_actions), planner_raw=it.planner_raw,
                  other_blocked=sorted(set(tb.get("fault_blocked", [])) | set(tb.get("interference_blocked", []))
                                       | set(tb.get("forecast_blocked", []))
                                       | {c for v in (tb.get("role_blocked") or {}).values() for c in v}))
    met, why = check(scenario_id, result)
    with trace.stage("outcome", "Outcome", "code", "harness") as st:
        post = it.post_kpis or {}
        trace.add(st, kv("What the step decided", [
            ("Proposed (after the harness rules)", [f"{a['action']} {a['cell_id']}" for a in it.proposed_actions]),
            ("Approved and applied", [f"{a['action']} {a['cell_id']}" for a in it.approved_actions]),
            ("Rejected", [f"{a.get('action', 'sleep')} {a['cell_id']}: {a.get('reason', '')}" for a in it.rejected_actions]),
            ("Throughput before → after", f"{tp:.2f} → {post.get('avg_throughput_mbps', tp):.2f} Mbps/user"
                                          + ("" if post else " (nothing applied)")),
            ("N1 cells asleep before → after", f"{len(sleeping_ids)} → "
                                               f"{sum(1 for s in post.get('per_site', {}).values() if s['n1_sleeping']) if post else len(sleeping_ids)}"),
            ("Time: Planner / Validator / whole step", f"{it.planner_elapsed_s:.1f} s / {it.validator_elapsed_s:.1f} s / {it.total_elapsed_s:.1f} s"),
        ]))
        trace.add(st, note(f"Expected: {sc['expect']}. Observed: {why}.", "ok" if met else "bad"))
        st["summary"] = ("✓ " if met else "✗ ") + why
    trace.set(verdict={"met": met, "why": why, "expect": sc["expect"]}, result=result,
              iteration_row=it.to_dict())
    trace.finish("done")


# ── recorders installed on the backend ──────────────────────────────────────

def _install_mock_recorders() -> None:
    import mock_rsg.scenario as ms
    real_query = ms.MockSimulation.query

    def query(self, table_, start=0, stop=10):
        df = real_query(self, table_, start, stop)
        Rec.mock_queries.append({"phase": Rec.phase, "table": table_, "n_ues": self._n_ues,
                                 "sleeping": sorted(self._sleeping), "cal": self._cal, "df": df})
        return df
    query.__wrapped__ = real_query
    ms.MockSimulation.query = query


def _install_ocudu_recorders(scenario) -> None:
    import ocudu_rsg.scenario as osc
    t = scenario.transport

    class RecT:
        def __getattr__(self, name):
            return getattr(t, name)

        def du_command(self, cmd):
            Rec.ocudu.append({"phase": Rec.phase, "call": "du_command", "cmd": cmd, "t": time.time()})
            return t.du_command(cmd)

        def set_cell(self, cgi, on):
            Rec.ocudu.append({"phase": Rec.phase, "call": "set_cell", "cgi": cgi, "on": on, "t": time.time()})
            return t.set_cell(cgi, on)

        def du_metrics(self, seconds):
            out = t.du_metrics(seconds)
            Rec.ocudu.append({"phase": Rec.phase, "call": "du_metrics", "seconds": seconds,
                              "n": len(out), "sample": out[-1] if out else None, "t": time.time()})
            return out

        def wait(self, s):
            Rec.ocudu.append({"phase": Rec.phase, "call": "wait", "seconds": s})
            return t.wait(s)
    scenario.transport = RecT()

    real_parse, real_users = osc.parse_reports, osc.users_per_cell

    def parse_reports(topo, reports, users, locked):
        ue, cell = real_parse(topo, reports, users, locked)
        rows = []
        for c in topo.cells:
            slots = [cm.get("cell_metrics", {}).get("pdsch_prbs_used_per_tdd_slot_idx") or []
                     for m in reports for cm in m.get("cells", []) if cm.get("cell_metrics", {}).get("pci") == c.pci]
            rates = [sum(u.get("dl_brate", 0.0) for u in cm.get("ue_list", []))
                     for m in reports for cm in m.get("cells", []) if cm.get("cell_metrics", {}).get("pci") == c.pci]
            nues = [len(cm.get("ue_list", [])) for m in reports for cm in m.get("cells", [])
                    if cm.get("cell_metrics", {}).get("pci") == c.pci]
            width = max((len(r) for r in slots), default=0)
            dl_idx = [i for i in range(width) if any(i < len(r) and r[i] > 0 for r in slots)]
            vals = [r[i] for r in slots for i in dl_idx if i < len(r)]
            prow = cell[cell["Viavi.Cell.Name"] == c.name].iloc[0]
            rows.append({"name": c.name, "pci": c.pci, "layer": c.layer, "reports": len(slots),
                         "dl_slots": len(dl_idx), "mean_prbs": round(sum(vals) / len(vals), 1) if vals else 0.0,
                         "nof_prb": topo.layers[c.layer]["nof_prb"], "prb_pct": float(prow["RRU.PrbTotDl"]),
                         "dl_mbps": round(sum(rates) / max(1, len(rates)) / 1e6, 1) if rates else 0.0,
                         "test_ues": round(sum(nues) / max(1, len(nues)), 1) if nues else 0,
                         "users": round(users.get(c.name, 0.0), 1), "locked": c.name in locked})
        Rec.parse.append({"phase": Rec.phase, "n_reports": len(reports), "rows": rows,
                          "sample": reports[-1] if reports else None})
        return ue, cell

    def users_per_cell(topo, ratio, sleeping):
        out = real_users(topo, ratio, sleeping)
        Rec.users.append({"phase": Rec.phase, "ratio": ratio, "sleeping": sorted(sleeping), "users": out})
        return out
    parse_reports.__wrapped__, users_per_cell.__wrapped__ = real_parse, real_users
    osc.parse_reports, osc.users_per_cell = parse_reports, users_per_cell

    real_twin_run = osc.TwinSession.run_for

    def twin_run(self, duration):
        real_twin_run(self, duration)
        Rec.twin.append({"phase": Rec.phase, "sleeping": sorted(self.sleeping),
                         "capacity": dict(self.twin.capacity), "cells": self._cell.to_dict("records"),
                         "ratio": osc._ratio(self.twin.config)})
    twin_run.__wrapped__ = real_twin_run
    osc.TwinSession.run_for = twin_run


def _install_tool_recorders(context_mod) -> None:
    for name in ("historical_kpi_query", "traffic_forecast_query", "alarm_fault_query",
                 "interference_query", "energy_pricing_query"):
        real = getattr(context_mod, name)

        def wrapper(*a, _real=real, _name=name, **kw):
            out = _real(*a, **kw)
            Rec.tools.setdefault(_name, []).append({"args": a, "kwargs": kw, "out": out})
            return out
        wrapper.__wrapped__ = real
        setattr(context_mod, name, wrapper)


# ── stage writers ────────────────────────────────────────────────────────────

def _explain_observe(trace, st, backend, scenario, kpis) -> None:
    import experiments.common as common
    if backend == "mock":
        import mock_rsg.scenario as ms
        cell_q = next((q for q in reversed(Rec.mock_queries) if q["phase"] == "observe" and q["table"] == "CellReports"), None)
        ue_q = next((q for q in reversed(Rec.mock_queries) if q["phase"] == "observe" and q["table"] == "UEReports"), None)
        trace.add(st, flow("Where the numbers come from", [
            {"label": "Mock RSG", "detail": "mock_rsg/scenario.py, calibrated on 9 VIAVI runs", "kind": "net"},
            {"label": "CellReports / UEReports", "detail": "VIAVI-shaped tables", "kind": "data"},
            {"label": "_compute_kpis", "detail": "per site+sector: N1 PRB, N12 PRB, QoS", "kind": "code"},
            {"label": "_kpi_to_text_viavi", "detail": "the table in the prompt", "kind": "code"},
        ]))
        if cell_q:
            cal = cell_q["cal"] or {}
            key = ",".join(str(i) for i, c in enumerate(ms._N1_NAMES) if c in cell_q["sleeping"])
            logged = cal.get("tp_by_sleeping_set_mbps", {})
            trace.add(st, kv("How the mock produced this report", [
                ("Radio model", "VIAVI-calibrated (mock_rsg/viavi_calibration.json)" if cal else "analytic formula"),
                ("UEs in the simulation", f"{cell_q['n_ues']} (base 200 x the phase's load ratio)"),
                ("Calibrated traffic level", "the level whose ratio matches the UE count (5 levels: 0.1, 0.5, 1, 1.5, 2)"),
                ("N1 cells asleep (sleeping-set key)", key or "(none)"),
                ("Throughput source", ("the value VIAVI logged for exactly this sleeping set" if key in logged
                                       else "interpolated over the number of sleeping cells (no VIAVI run had this exact set)")
                 if cal else "formula _tp_per_ue"),
                ("N1 PRB per cell", "the PRB VIAVI logged for each cell at this level (0 when asleep)" if cal
                 else "network PRB x per-cell load factor"),
                ("N12 PRB", "analytic: displaced UEs from sleeping N1 cells + 40% normal offload (_n12_prb)"),
            ]))
            df = cell_q["df"]
            n1 = df[df["Viavi.Cell.Name"].str.contains("/N1/")]
            n12 = df[df["Viavi.Cell.Name"].str.contains("/N12/")]
            trace.add(st, table("Raw CellReports (the 21 N1 rows; every N12 row reads "
                                f"{n12['RRU.PrbTotDl'].iloc[0] if len(n12) else 0}%)",
                                ["Viavi.Cell.Name", "RRU.PrbTotDl", "Viavi.isEnergySaving"],
                                [[r["Viavi.Cell.Name"], r["RRU.PrbTotDl"], r["Viavi.isEnergySaving"]] for _, r in n1.iterrows()]))
        if ue_q:
            df = ue_q["df"]
            trace.add(st, kv("Raw UEReports", [("rows (one per UE)", len(df)),
                                               ("mean DRB.UEThpDl → avg_throughput_mbps", round(float(df["DRB.UEThpDl"].mean()), 3) if len(df) else 0)]))
        trace.add(st, code("Mock: per-cell report", ref_func(ms.MockSimulation._cell_reports)),
                  code("Mock: calibrated throughput lookup", ref_func(ms.calibrated_throughput)))
    else:
        import ocudu_rsg.scenario as osc
        cmds = [c for c in Rec.ocudu if c["phase"] == "observe" and c["call"] in ("set_cell", "du_command")]
        p = next((x for x in reversed(Rec.parse) if x["phase"] == "observe"), None)
        u = next((x for x in reversed(Rec.users) if x["phase"] == "observe"), None)
        trace.add(st, flow("Where the numbers come from", [
            {"label": "users_per_cell", "detail": "load ratio + sleeping set → users per cell (emulated reselection)", "kind": "code"},
            {"label": "test_mode_traffic_set", "detail": "DU test UEs per cell, Mbit/s per UE", "kind": "net"},
            {"label": "oCUDU DU scheduler", "detail": "real PDSCH scheduling, 1 s JSON reports", "kind": "net"},
            {"label": "parse_reports", "detail": "PRB % and per-user Mbit/s in VIAVI's columns", "kind": "code"},
            {"label": "_compute_kpis", "detail": "per sector: N1 PRB, N12 PRB, QoS", "kind": "code"},
            {"label": "_kpi_to_text_viavi", "detail": "the table in the prompt", "kind": "code"},
        ]))
        if cmds:
            trace.add(st, table("Commands sent to oCUDU to reach the starting state",
                                ["call", "what"],
                                _cmd_rows(scenario, cmds),
                                note="LiveSession.run_for: wake first, move the users, then lock the empty cells."))
        if u:
            trace.add(st, table(f"Offered users per cell (load ratio {u['ratio']:.2f})",
                                ["cell", "users"], [[k, round(v, 1)] for k, v in u["users"].items()],
                                note="ocudu_rsg/traffic.users_per_cell: a sector's users split 70/30 between its "
                                     "N1 and N12 cell; a sleeping N1 cell's users move to its neighbours or N12."))
        if p:
            trace.add(st, table(f"DU reports → KPIs ({p['n_reports']} reports of 1 s)",
                                ["cell", "pci", "reports", "DL slots", "mean PDSCH PRBs", "nof_prb", "PRB %",
                                 "DL Mbit/s", "test UEs", "users", "locked"],
                                [[r["name"], r["pci"], r["reports"], r["dl_slots"], r["mean_prbs"], r["nof_prb"],
                                  {"v": r["prb_pct"], "tone": "hi"}, r["dl_mbps"], r["test_ues"], r["users"],
                                  r["locked"]] for r in p["rows"]],
                                note="PRB % = mean PDSCH PRBs over the DL slots / nof_prb. Per-user throughput = "
                                     "the cell's DL rate / the users it stands for."))
            if p.get("sample"):
                trace.add(st, text("One raw DU report (the last of the window, abridged)",
                                   json.dumps(_abridge_report(p["sample"]), indent=1), lang="json"))
        extra = kpis.get("extra", {})
        if extra.get("server_power"):
            trace.add(st, kv("Measured on the DU server (Grace power meters)", extra["server_power"]))
        trace.add(st, code("oCUDU: reports to KPI tables", ref_func(osc.parse_reports)),
                  code("oCUDU: one observation / Sim 2", ref_func(osc.LiveSession.run_for)))
    trace.add(st, table("KPI dict per sector (what _compute_kpis returns)",
                        ["cell_id", "site/sector", "N1 PRB %", "N12 PRB %", "QoS Mbps/user", "N1 asleep"],
                        [[i, k, s["n1_prb"], s["n12_prb"], round(s["avg_qos"], 2), s["n1_sleeping"]]
                         for i, (k, s) in enumerate(sorted(kpis["per_site"].items()))],
                        note=f"avg_throughput_mbps = {kpis['avg_throughput_mbps']} (mean per-user DL throughput); "
                             f"the sorted site keys define the integer cell_id the LLMs use."),
              code("Report tables to the KPI dict", ref_func(common._compute_kpis)))


def _cmd_rows(scenario, cmds) -> list[list]:
    """Transport calls as table rows, with the cell name for each NCI."""
    names = {scenario.topo.cgi(c)["nci"]: c.name for c in scenario.topo.cells}
    rows = []
    for c in cmds:
        if c["call"] == "set_cell":
            nci = c["cgi"].get("nci")
            rows.append([c["call"], f"{'activate (wake)' if c['on'] else 'deactivate (sleep)'} {names.get(nci, '?')}  (nci {nci})"])
        else:
            rows.append([c["call"], _short_cmd(c["cmd"])])
    return rows


def _short_cmd(cmd: dict) -> str:
    if cmd.get("cmd") == "test_mode_traffic_set":
        return f"test_mode_traffic_set active_ues={cmd.get('active_ues')}"
    return json.dumps(cmd)[:160]


def _abridge_report(m: dict) -> dict:
    out = {k: v for k, v in m.items() if k != "cells"}
    out["cells"] = []
    for c in m.get("cells", [])[:3]:
        cm = c.get("cell_metrics", {})
        keep = {k: cm[k] for k in ("pci", "pdsch_prbs_used_per_tdd_slot_idx", "dl_brate", "nof_prb") if k in cm}
        keep["…"] = f"{len(cm) - len(keep)} other fields not read by parse_reports"
        out["cells"].append({"cell_metrics": keep,
                             "ue_list": f"[{len(c.get('ue_list', []))} UEs, e.g. dl_brate="
                                        f"{(c.get('ue_list') or [{}])[0].get('dl_brate')}]"})
    out["cells"].append(f"... {len(m.get('cells', []))} cells in all")
    return out


def _stage_neighbour_hot(trace, kpis, ts, policy, intent, result, context_mod) -> None:
    """Raise one neighbour's N1 PRB so sleeping a candidate would overload it."""
    import pandas as pd
    from tools.interference import _MATRIX_PATH, _load_matrix
    keys = sorted(kpis["per_site"])
    util = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(keys)}
    sleeping = [j for j, k in enumerate(keys) if kpis["per_site"][k]["n1_sleeping"]]
    ctx, _ = context_mod.assemble(timestamp=ts, cell_ids=list(range(len(keys))), current_utilization=util,
                                  sleeping_cell_ids=sleeping, current_throughput_mbps=kpis["avg_throughput_mbps"],
                                  intent_mbps=float(intent.split()[0]), policy=policy)
    cands = ctx.get("sleep_candidates") or []
    m = _load_matrix(str(_MATRIX_PATH))
    best = None
    for x in sorted(cands, key=lambda c: -util[c]):
        rows = m[m["sleeping_cell"] == x]
        for _, r in rows.sort_values("load_shift_fraction", ascending=False).iterrows():
            n = int(r["absorbing_cell"])
            if n in util and util[x] > 0:
                best = (x, n, float(r["load_shift_fraction"]))
                break
        if best:
            break
    if not best:
        trace.staged("Neighbour PRB", "(nothing staged)", "no candidate with load to shift", "-")
        return
    x, n, frac = best
    shift = frac * util[x]
    target = round(min(99.0, policy.overload_threshold_pct - shift + 3.0), 1)
    k = keys[n]
    trace.staged(f"N1 PRB of cell {n} (neighbour of cell {x})", "the observed KPIs (kpis['per_site'])",
                 f"{kpis['per_site'][k]['n1_prb']}%", f"{target}%: sleeping cell {x} would shift "
                 f"{frac:.3f} x {util[x]}% = {shift:.1f}% onto it")
    kpis["per_site"][k]["n1_prb"] = target
    result["staged_cell"] = x


def _emit_tools(trace, ctx, block, kw, policy) -> None:
    import pandas as pd
    import tools.alarm_fault as af
    import tools.energy_pricing as ep
    import tools.historical_kpi as hk
    import tools.interference as itf
    import tools.traffic_prediction as tpred
    ts = pd.Timestamp(kw["timestamp"])
    util = kw["current_utilization"]

    # historical KPI
    with trace.stage("tool_historical_kpi", "Tool: historical KPI", "data", "tools") as st:
        data = ctx.get("historical_kpi", {})
        f, prov = _data_file("historical_kpi.csv")
        df = hk._load(str(hk._DEFAULT_PATH))
        trace.add(st, flow("Data path", [
            {"label": f, "detail": f"{len(df)} rows, 15-min intervals per cell", "kind": "data"},
            {"label": "tail(96) per cell", "detail": "the last 24 h of the record", "kind": "code"},
            {"label": "mean / quantiles", "detail": "throughput, utilization, sleep rate", "kind": "code"},
            {"label": "prompt block", "detail": "\"Historical KPI\" lines", "kind": "code"},
        ]), kv("Source", [("file", f), ("provenance", prov), ("columns", list(df.columns))]))
        trace.add(st, table("Statistics per cell (query output)", ["cell", "mean Mbps", "mean util %", "sleep rate", "p10", "p90"],
                            [[c, d["mean_throughput_mbps"], d["mean_utilization_pct"], d["sleep_rate"],
                              d["p10_throughput_mbps"], d["p90_throughput_mbps"]] for c, d in sorted(data.items())]))
        trace.add(st, note("Informational only: these numbers go into the prompt but not into the pre-computed "
                           "guidance. They can only change a decision through the Planner reading them. The lookback "
                           "is the end of the file, not the time of this step."),
                  text("Lines in the prompt", _paragraph(block, "**Historical KPI")),
                  code("tools/historical_kpi.query", ref_func(hk.query)))
        st["summary"] = f"{len(data)} cells · informational"

    # traffic forecast
    with trace.stage("tool_traffic_forecast", "Tool: traffic forecast", "data", "tools") as st:
        d = ctx.get("traffic_forecast", {})
        cur = d.get("current", {})
        trace.add(st, flow("Data path", [
            {"label": "tools/traffic_profile.py", "detail": "the 24 h phase list (not a CSV)", "kind": "data"},
            {"label": "phase at t, t+15, t+30, t+45", "detail": "_get_profile by hour", "kind": "code"},
            {"label": "surge test", "detail": f"ratio ≥ {policy.surge_ratio} x current", "kind": "code"},
            {"label": "surge_imminent", "detail": "blocks all new sleeps, wakes sleeping cells", "kind": "code"},
        ]), kv("Source", [("schedule", "tools/traffic_profile.active_profiles() (TRAFFIC_PROFILE, default weekday)"),
                          ("note", "data/synthetic/traffic_forecast.csv is NOT read: the forecast is the schedule itself "
                                   "(an oracle), the same list that sets the simulator's load")]))
        rows = [["now", (ts).strftime("%H:%M"), cur.get("profile"), f"{cur.get('ue_ratio')}x", cur.get("ues"), "-"]]
        for s_ in d.get("forecast", []):
            t_ = ts + pd.Timedelta(minutes=15 * s_["step"])
            thr = cur.get("ue_ratio", 0) * policy.surge_ratio
            rows.append([f"t+{s_['step']}", t_.strftime("%H:%M"), s_["profile"], f"{s_['ue_ratio']}x", s_["ues"],
                         {"v": f"{s_['ue_ratio']} ≥ {thr:g}: SURGE" if s_["surge"] else f"{s_['ue_ratio']} < {thr:g}",
                          "tone": "bad" if s_["surge"] else "ok"}])
        trace.add(st, table("Forecast (query output)", ["step", "time", "phase", "ratio", "UEs", "surge test"], rows))
        trace.add(st, rule("Surge", f"future ue_ratio ≥ surge_ratio ({policy.surge_ratio}) x current ue_ratio, within 3 steps",
                           {"current": cur.get("ue_ratio"), "next": [s_["ue_ratio"] for s_ in d.get("forecast", [])]},
                           {"surge_imminent": d.get("surge_imminent"), "surge_step": d.get("surge_step")},
                           d.get("surge_imminent", False),
                           ref_text("tools/traffic_prediction.py", "is_surge       =", 0, 3),
                           "tools/traffic_prediction.py; surge_ratio from policies/energy/parameters.yaml",
                           "guidance blocks every new sleep and lists sleeping cells as WAKE"),
                  text("Lines in the prompt", _paragraph(block, "**Traffic forecast")),
                  code("tools/traffic_prediction.query", ref_func(tpred.query)))
        st["summary"] = (f"SURGE in t+{d.get('surge_step')}" if d.get("surge_imminent")
                         else f"{cur.get('profile')} {cur.get('ue_ratio')}x, no surge")

    # alarms
    with trace.stage("tool_alarm_fault", "Tool: alarm / fault feed", "data", "tools") as st:
        d = ctx.get("alarm_fault", {})
        f, prov = _data_file("faults.csv")
        df = af._load(str(af._DEFAULT_PATH))
        tn = _ts_norm(df, ts)
        trace.add(st, flow("Data path", [
            {"label": f, "detail": f"{len(df)} state changes", "kind": "data"},
            {"label": "time of day", "detail": f"{ts:%H:%M} → {tn}", "kind": "code"},
            {"label": "latest record ≤ t per cell", "detail": "active True/False", "kind": "code"},
            {"label": "fault_blocked", "detail": "never a sleep candidate", "kind": "code"},
        ]), kv("Source", [("file", f), ("provenance", prov)]))
        rows = []
        for cid in sorted(d):
            g = df[(df["cell_id"] == cid) & (df["timestamp"] <= tn)]
            last = g.iloc[-1] if len(g) else None
            v = d[cid]
            rows.append([cid, str(last["timestamp"]) if last is not None else "-",
                         last["fault_type"] if last is not None else "-", last["severity"] if last is not None else "-",
                         {"v": "ACTIVE" if v["active"] else "clear", "tone": "bad" if v["active"] else "ok"}])
        trace.add(st, table("Latest record at or before this time, per cell", ["cell", "record time", "fault type", "severity", "state"], rows,
                            note="Cells without any record up to now are treated as fault-free."))
        act = sorted(c for c, v in d.items() if v["active"])
        trace.add(st, rule("Fault block", "latest record for the cell is active", {"active_cells": act},
                           act, bool(act), ref_text(PR, "id: blk.fault", 0, 3), PR,
                           "every active-fault cell is left out of the sleep candidates; the Validator's FAULT rule "
                           "checks the same list"),
                  text("Lines in the prompt", _paragraph(block, "**Active faults")),
                  code("tools/alarm_fault.query", ref_func(af.query)))
        st["summary"] = f"active: {act}" if act else "no active fault"

    # interference
    with trace.stage("tool_interference", "Tool: interference model", "data", "tools") as st:
        d = ctx.get("interference", {})
        f, prov = _data_file("load_shift_matrix.csv")
        m = itf._load_matrix(str(itf._MATRIX_PATH))
        trace.add(st, flow("Data path", [
            {"label": f, "detail": f"{len(m)} (sleeping, absorbing, fraction) rows", "kind": "data"},
            {"label": "current N1 PRB", "detail": "from the KPI report", "kind": "data"},
            {"label": "per cell X: shift = fraction x PRB(X)", "detail": "added to each neighbour", "kind": "code"},
            {"label": f"neighbour > {policy.overload_threshold_pct:g}%?", "detail": "OVERLOAD RISK → blocked", "kind": "code"},
        ]), kv("Source", [("file", f), ("provenance", prov),
                          ("how it is used", "agent/context.assemble asks once per cell: 'if only this cell slept'")]))
        rows = []
        for cid in sorted(d, key=lambda c: (d[c]["safe"], -max(d[c]["neighbor_load_pct"].values() or [0]))):
            r = d[cid]
            if not r["neighbor_load_pct"]:
                continue
            mx = max(r["neighbor_load_pct"].items(), key=lambda kv_: kv_[1])
            shifts = m[m["sleeping_cell"] == cid]
            parts = ", ".join(f"{int(a)}: {util.get(int(a), 0):g}+{fr:.3f}x{util.get(cid, 0):g}"
                              for a, fr in zip(shifts["absorbing_cell"], shifts["load_shift_fraction"]))
            rows.append([cid, util.get(cid), parts, f"cell {mx[0]} → {mx[1]}%",
                         {"v": "SAFE" if r["safe"] else "OVERLOAD RISK", "tone": "ok" if r["safe"] else "bad"}])
        trace.add(st, table("If this cell slept alone", ["cell X", "PRB(X) %", "neighbour: own + fraction x PRB(X)",
                                                         "worst neighbour", "verdict"], rows))
        blocked = sorted(c for c, r in d.items() if not r["safe"])
        trace.add(st, rule("Interference block", f"some neighbour's PRB after the shift > overload_threshold_pct ({policy.overload_threshold_pct:g}%)",
                           {"threshold": policy.overload_threshold_pct}, blocked, bool(blocked),
                           ref_text("tools/interference.py", "overloaded = [c for c", 0, 1),
                           "tools/interference.py; threshold from policies/energy/parameters.yaml",
                           "blocked from the sleep candidates; the Validator's INTERFERENCE rule checks it too"),
                  text("Lines in the prompt", _paragraph(block, "**Inter-cell load shift")),
                  code("tools/interference.query", ref_func(itf.query)))
        st["summary"] = f"OVERLOAD RISK: {blocked}" if blocked else "all safe"

    # pricing
    with trace.stage("tool_energy_pricing", "Tool: energy pricing", "data", "tools") as st:
        d = ctx.get("energy_pricing", {})
        f, prov = _data_file("energy_pricing.csv")
        df = ep._load(str(ep._DEFAULT_PATH))
        tn = _ts_norm(df, ts)
        row = df[df["timestamp"] <= tn].iloc[-1]
        peak = d.get("current_tier") == "peak"
        trace.add(st, flow("Data path", [
            {"label": f, "detail": f"{len(df)} rows of tier + price", "kind": "data"},
            {"label": "latest row ≤ time of day", "detail": f"{row['timestamp']}", "kind": "code"},
            {"label": "current_tier", "detail": d.get("current_tier"), "kind": "code"},
            {"label": "PRB gate", "detail": f"{policy.prb_sleep_threshold_peak if peak else policy.prb_sleep_threshold:g}%", "kind": "code"},
        ]), kv("Source", [("file", f), ("provenance", prov), ("matched row", f"{row['timestamp']}  {row['tier']}  ${row['price_per_kwh']}/kWh")]))
        trace.add(st, table("Price forecast", ["step", "price $/kWh", "tier"],
                            [["now", d.get("current_price_per_kwh"), d.get("current_tier")]] +
                            [[f"t+{s_['step']}", s_["price_per_kwh"], s_["tier"]] for s_ in d.get("forecast", [])]))
        trace.add(st, rule("Peak widens the PRB gate", "current_tier == 'peak'  →  prb_sleep_threshold_peak, else prb_sleep_threshold",
                           {"tier": d.get("current_tier"), "base": policy.prb_sleep_threshold, "peak": policy.prb_sleep_threshold_peak},
                           f"gate = {policy.prb_sleep_threshold_peak if peak else policy.prb_sleep_threshold:g}%", peak,
                           ref_text(PR, "prb_gate: $prb", 0, 0), PR + " (thresholds in policies/energy/parameters.yaml)",
                           "the only tool that makes the harness more aggressive instead of vetoing a cell"),
                  text("Lines in the prompt", _paragraph(block, "**Energy pricing")),
                  code("tools/energy_pricing.query", ref_func(ep.query)))
        st["summary"] = f"{d.get('current_tier')} ${d.get('current_price_per_kwh')}/kWh"


def _emit_guidance(trace, ctx, block, kw, policy, bindings) -> None:
    tb = ctx.get("tool_blocks", {})
    util, sleeping = kw["current_utilization"], set(kw.get("sleeping_cell_ids") or [])
    tier = tb.get("pricing_tier", "")
    gate = policy.prb_sleep_threshold_peak if tier == "peak" else policy.prb_sleep_threshold
    tpb = tb.get("throughput_blocked")
    role = {c: n for n, cells in (ctx.get("role_blocked") or {}).items() for c in cells}
    with trace.stage("guidance", "Pre-computed guidance", "code", "guidance") as st:
        trace.add(st, note("Not an LLM: the rules in policies/energy/rules.yaml, evaluated by agent/energy_policy, "
                           "combine the tool answers into one list of sleep candidates and wake lists, in code. A cell is a candidate only if it is awake, under the "
                           "PRB gate, and no signal blocks it. The Planner is told this list is binding, and the "
                           "harness enforces it after the Planner answers (the guidance rule)."))
        rows, mine = [], []
        for c in kw["cell_ids"]:
            reasons = []
            if c in sleeping:
                reasons.append("asleep")
            if util.get(c, 100) >= gate:
                reasons.append(f"PRB {util.get(c)} ≥ {gate:g}")
            if c in tb.get("fault_blocked", []):
                reasons.append("fault")
            if c in tb.get("forecast_blocked", []):
                reasons.append("surge")
            if c in tb.get("interference_blocked", []):
                reasons.append("interference")
            if c in role:
                reasons.append(f"certified: {role[c]}")
            if tpb:
                reasons.append("throughput guard")
            cand = not reasons
            if cand:
                mine.append(c)
            def mark(cond, txt="✗"):
                return {"v": txt, "tone": "bad"} if cond else {"v": "·", "tone": "muted"}
            rows.append([c, "asleep" if c in sleeping else "awake",
                         {"v": util.get(c), "tone": "bad" if util.get(c, 100) >= gate else "ok"},
                         mark(c in tb.get("fault_blocked", [])), mark(c in tb.get("forecast_blocked", [])),
                         mark(c in tb.get("interference_blocked", [])), mark(c in role), mark(tpb),
                         {"v": "SLEEP candidate" if cand else ("WAKE" if c in (tb.get("wake_candidates") or []) + (ctx.get("required_wake") or []) else ", ".join(reasons)),
                          "tone": "ok" if cand else ("hi" if c in (tb.get("wake_candidates") or []) + (ctx.get("required_wake") or []) else "muted")}])
        trace.add(st, table(f"Per cell: why it is or is not a sleep candidate (PRB gate {gate:g}%, tier {tier or '-'})",
                            ["cell", "state", "N1 PRB %", "fault", "surge", "interf.", "certified", "tp guard", "result"], rows))
        same = sorted(mine) == sorted(ctx.get("sleep_candidates") or [])
        trace.add(st, note(f"Check: this breakdown gives {sorted(mine)}; agent/context.assemble returned "
                           f"{ctx.get('sleep_candidates')}. " + ("They match." if same else "They DIFFER: the explainer's "
                           "reading of the rules is out of date."), "ok" if same else "bad"))
        thr = kw.get("intent_mbps", 0) * policy.throughput_headroom if kw.get("intent_mbps") else None
        trace.add(st,
                  rule("PRB gate", f"N1 PRB < gate (gate = {policy.prb_sleep_threshold:g}%, or {policy.prb_sleep_threshold_peak:g}% at peak price)",
                       {"tier": tier, "gate": gate}, f"{sum(1 for c in kw['cell_ids'] if util.get(c, 100) < gate and c not in sleeping)} awake cells under the gate",
                       True, ref_text(PR, "id: cs.prb_gate", 0, 3), PR),
                  rule("Throughput guard", f"current throughput < intent x throughput_headroom ({policy.throughput_headroom:g})",
                       {"throughput": kw.get("current_throughput_mbps"), "intent": kw.get("intent_mbps"), "threshold": thr},
                       "all sleep candidates suppressed" if tpb else "no effect", bool(tpb),
                       ref_text(PR, "id: guard.throughput", 0, 8), PR,
                       "near the intent, low-PRB cells are an artefact of users shedding to neighbours"),
                  rule("Surge blocks all new sleeps", "traffic forecast surge_imminent", {"surge_imminent": tb.get("surge_imminent")},
                       tb.get("forecast_blocked"), bool(tb.get("surge_imminent")),
                       ref_text(PR, "id: blk.surge", 0, 3), PR),
                  rule("Proactive wake", "surge imminent and cells asleep  →  WAKE all sleeping cells",
                       {"surge_imminent": tb.get("surge_imminent"), "sleeping": sorted(sleeping)},
                       tb.get("wake_candidates"), bool(tb.get("wake_candidates")),
                       ref_text(PR, "id: wake.surge", 0, 3), PR))
        if bindings:
            trace.add(st, rule("Certified cell_blocker", "a role-bound dataset lists the cell as active now",
                               {"role_blocked": ctx.get("role_blocked")},
                               {"blocked": sorted(role), "required_wake": ctx.get("required_wake")}, bool(role),
                               ref_text(C, "for name, cells in blocked_cells(timestamp, bindings)", 0, 7), C + " + agent/roles.py",
                               "kept out of the candidates here, and enforced again in the harness after the Planner"),
                      code("The role reader", ref_func(__import__("agent.roles", fromlist=["cell_blocker"]).cell_blocker)))
        trace.add(st, text("The guidance section of the prompt", _paragraph(block, "### Pre-computed Action Guidance")),
                  text("The whole tool context block (sent to both the Planner and the Validator)", block),
                  kv("tool_blocks (logged to iterations.jsonl)", tb),
                  code("The guidance code", ref_block(C, "# Pre-computed decision summary", "return ctx,")))
        st["summary"] = (f"SLEEP {ctx.get('sleep_candidates')}" +
                         (f" · WAKE {tb.get('wake_candidates')}" if tb.get("wake_candidates") else "") +
                         (f" · must wake {ctx.get('required_wake')}" if ctx.get("required_wake") else "") +
                         (" · tp guard ON" if tpb else ""))
        st["outputs"] = "sleep_candidates, wake_candidates, prompt block"


def _llm_updater(trace, st, sec):
    def upd(call):
        sec["msgs"][-1] = {"role": "assistant", "content": call["content"], "reasoning": call["reasoning"],
                           "streaming": call.get("finish_reason") is None}
        st["summary"] = f"{call['role']} answering… {call['elapsed_s'] or 0:.0f} s, " \
                        f"{len(call['reasoning']) + len(call['content'])} chars"
        trace.write(throttle=0.8)
    return upd


def _llm_call_kv(call) -> dict:
    u = call.get("usage") or {}
    return kv("The LLM call", [
        ("endpoint", call["endpoint"]), ("model", call["model"]),
        ("temperature / max_tokens", f"{call.get('temperature')} / {call.get('max_tokens')}"),
        ("time", f"{call.get('elapsed_s')} s"),
        ("tokens in / out", f"{u.get('prompt_tokens', '?')} / {u.get('completion_tokens', '?')}"),
        ("finish reason", call.get("finish_reason")),
        ("reasoning", f"{len(call.get('reasoning') or '')} chars, returned separately by vLLM's reasoning parser; "
                      "the harness never sees it (ChatOpenAI keeps only content)"),
    ])


def _run_planner(trace, real_plan, kw, llm, stages):
    import agent.planner as pl
    from agent.llm_json import find_json
    with trace.stage("planner", "Planner LLM", "llm", "planner") as st:
        trace.add(st, flow("How the Planner's input is built and its answer read", [
            {"label": "tool context block", "detail": "from the guidance step", "kind": "code"},
            {"label": "+ KPI table + intent", "detail": "\"### Current Network KPIs\", \"### Operator Intent\"", "kind": "data"},
            {"label": "+ Final Instruction", "detail": "only when there are sleep candidates", "kind": "code"},
            {"label": "SYSTEM_PROMPT (CASE A)", "detail": "agent/planner.py", "kind": "code"},
            {"label": "LLM", "detail": llm.calls and "" or "Nemotron on vLLM", "kind": "llm"},
            {"label": "find_json", "detail": "last JSON array after </think>", "kind": "code"},
        ]))
        sec = messages("Messages", [{"role": "system", "content": kw.get("system_prompt") or pl.SYSTEM_PROMPT},
                                    {"role": "user", "content": "(being built…)"},
                                    {"role": "assistant", "content": "", "reasoning": "", "streaming": True}])
        trace.add(st, sec)
        llm.on_update = _llm_updater(trace, st, sec)
        real_invoke = llm.invoke

        def invoke(msgs):
            sec["msgs"][1] = {"role": "user", "content": msgs[1]["content"]}
            trace.write()
            return real_invoke(msgs)
        llm.invoke = invoke
        acts, raw, el = real_plan(**kw)
        llm.invoke = real_invoke
        call = llm.calls[-1]
        trace.add(st, _llm_call_kv(call),
                  code("How the user message is built", ref_block("agent/planner.py", "if sleep_candidates:", "Respond with a JSON array of sleep/wake actions.\"")),
                  rule("Reading the answer", "the last JSON array of objects after the last </think>; else in the whole reply; "
                       "keep items with action and cell_id", {"reply chars": len(raw or "")}, acts, True,
                       ref_func(find_json), "agent/llm_json.py",
                       "an unreadable reply gives [], which the harness's fallback then handles"),
                  actions("Parsed actions (what plan() returns)", None, _acts(acts)))
        sc = kw.get("sleep_candidates") or []
        sl = sorted(a["cell_id"] for a in acts if a["action"] == "sleep")
        follows = sl == sorted(sc)
        trace.add(st, note(f"The guidance said SLEEP {sorted(sc)}; the Planner proposed sleep {sl}"
                           f"{' and wake ' + str(sorted(a['cell_id'] for a in acts if a['action'] == 'wake')) if any(a['action'] == 'wake' for a in acts) else ''}. "
                           + ("It followed the list." if follows else "It did not follow the list exactly; the harness rules come next."),
                           "ok" if follows else "warn"))
        st["summary"] = f"{len(acts)} actions in {el:.0f} s: " + ", ".join(f"{a['action']} {a['cell_id']}" for a in acts[:8]) + \
                        ("…" if len(acts) > 8 else "")
    return acts, raw, el


def _emit_rules(trace, box, sleeping_ids, static_wake, final_actions, cell_ids=None) -> None:
    """The harness's rules between the Planner and Sim 1, recomputed step by step."""
    if "rules" in box:
        return
    box["rules"] = True
    ctx = box.get("ctx", {})
    proposed = _acts(box.get("planner_actions"))
    raw = box.get("planner_raw", "")
    with trace.stage("rules", "Harness rules (code)", "code", "rules") as st:
        trace.add(st, note("Code in AgentHarness.run_iteration, between the Planner's answer and Sim 1, in the order "
                           "it runs. Each rule shows what it removed or added; a rule with no effect left the list as "
                           "it was. No LLM can override these."))
        steps, rule_rejected = [], []

        before = list(proposed)
        if proposed:                       # the harness's own menu check (agent/energy_policy/actions.py)
            from agent.energy_policy import default_spec, params_for
            from agent.energy_policy.actions import Menu
            cells = cell_ids if cell_ids is not None else sorted({a["cell_id"] for a in proposed} | set(sleeping_ids))
            spec = default_spec().active(params_for())        # the explainer runs the default policy
            proposed, rr = Menu.build(spec, ctx, cells, sleeping_ids, static_wake or ()).screen(proposed)
            rule_rejected += rr
        steps.append(("1. Menu", "an action must be on its cell's menu: a known cell, lever and state, a change of "
                      f"state, one per cell; a sleep must be in sleep_candidates {ctx.get('sleep_candidates')}",
                      before, list(proposed), ref_text(H, "# The menu (agent/energy_policy/actions.py)", 0, 12)))
        answered = bool(proposed)

        before = list(proposed)
        cands = ctx.get("sleep_candidates")
        if not proposed and cands:
            proposed = [{"action": "sleep", "cell_id": c, "reason": "tool analysis"} for c in cands]
        steps.append(("2. Sleep fallback", "nothing left and candidates exist → propose the candidates", before,
                      list(proposed), ref_text(H, "# Fallback: if the LLM proposes nothing", 0, 14)))

        before = list(proposed)
        if not proposed:
            tw = ctx.get("wake_candidates") or []
            src = tw or (static_wake or [])
            if src:
                reason = "surge imminent: proactive capacity restore" if tw else "QoS below intent: restoring capacity"
                proposed = [{"action": "wake", "cell_id": c, "reason": reason} for c in src]
        steps.append(("3. Wake fallback", "still nothing → surge wake candidates, else reactive (QoS) wake candidates",
                      before, list(proposed), ref_text(H, "# Wake fallback:", 0, 20)))

        before = list(proposed)
        if answered:
            have = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            qos = [] if any(a["action"] == "sleep" for a in proposed) else (static_wake or [])
            for cids, reason in ((ctx.get("wake_candidates") or [], "surge imminent: proactive capacity restore"),
                                 (qos, "QoS below intent: restoring capacity")):
                for c in cids:
                    if c not in have:
                        proposed.append({"action": "wake", "cell_id": c, "reason": reason})
                        have.add(c)
        steps.append(("4. Add the wakes the harness asks for", "Planner answered → add surge wakes, and QoS wakes "
                      "when it proposed no sleep", before, list(proposed), ref_text(H, "# Wakes the harness asks for", 0, 12)))

        before = list(proposed)
        rb = ctx.get("role_blocked") or {}
        if rb:
            src = {c: n for n, cells in rb.items() for c in cells}
            rule_rejected += [{"action": "sleep", "cell_id": a["cell_id"], "reason": f"certified rule: {src[a['cell_id']]} lists the cell as active"}
                              for a in proposed if a["action"] == "sleep" and a["cell_id"] in src]
            proposed = [a for a in proposed if not (a["action"] == "sleep" and a["cell_id"] in src)]
            have = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            proposed += [{"action": "wake", "cell_id": c, "reason": f"must be on air: {src[c]}"}
                         for c in ctx.get("required_wake") or [] if c not in have]
        steps.append(("5. Certified-blocker rule", "no sleep on a cell a cell_blocker dataset lists; wake it if asleep",
                      before, list(proposed), ref_text(H, "# Certified-blocker rule:", 0, 18)))

        def key(x):
            return (x["action"], x["cell_id"])
        chain = []
        for name, cond, b, a, ref in steps:
            bk, ak = [key(x) for x in b], [key(x) for x in a]
            removed = [x for x in b if key(x) not in ak]
            added = [x for x in a if key(x) not in bk]
            chain.append({"name": name, "condition": cond, "fired": bool(removed or added),
                          "removed": _acts(removed), "added": _acts(added), "ref": ref,
                          "rejected": [y for y in rule_rejected if (y["action"], y["cell_id"]) in {key(z) for z in removed}]})
        trace.add(st, {"type": "chain", "title": "From the Planner's answer to Sim 1",
                       "start": _acts(box.get("planner_actions")), "steps": chain, "end": _acts(proposed),
                       "defined": "agent/harness.py AgentHarness.run_iteration"})
        if rule_rejected:
            trace.add(st, actions("Rejected by the rules (never reach Sim 1 or the Validator)", None, rule_rejected))
        box["mirror_proposed"], box["mirror_rule_rejected"] = proposed, rule_rejected
        fired = [n for n, _, b, a, _ in steps if [x["cell_id"] for x in b] != [x["cell_id"] for x in a]]
        st["summary"] = ("fired: " + ", ".join(n.split(". ", 1)[1] for n in fired)) if fired else "no rule changed the list"
        box["rules_stage"] = st


def _run_validator(trace, real_validate, kw, llm, box):
    import agent.validator as va
    from agent.llm_json import find_json
    with trace.stage("validator", "Validator LLM", "llm", "validator") as st:
        prop = kw["proposed_actions"]
        if not prop:
            trace.add(st, note("No actions were proposed, so validate() returns at once without calling the LLM."))
            out = real_validate(**kw)
            st["summary"] = "skipped: nothing proposed"
            return out
        trace.add(st, flow("How the Validator's input is built and its answer read", [
            {"label": "tool context block", "detail": "the same one the Planner read", "kind": "code"},
            {"label": "+ proposed actions", "detail": "after the harness rules", "kind": "code"},
            {"label": "+ Sim 1 summary", "detail": "\"### Simulation Results\"", "kind": "net"},
            {"label": "SYSTEM_PROMPT", "detail": "FAULT / INTERFERENCE / THROUGHPUT rules", "kind": "code"},
            {"label": "LLM", "detail": "Nemotron on vLLM", "kind": "llm"},
            {"label": "find_json", "detail": "last {approved, rejected} object", "kind": "code"},
        ]))
        sec = messages("Messages", [{"role": "system", "content": kw.get("system_prompt") or va.SYSTEM_PROMPT},
                                    {"role": "user", "content": "(being built…)"},
                                    {"role": "assistant", "content": "", "reasoning": "", "streaming": True}])
        trace.add(st, sec)
        llm.on_update = _llm_updater(trace, st, sec)
        real_invoke = llm.invoke

        def invoke(msgs):
            sec["msgs"][1] = {"role": "user", "content": msgs[1]["content"]}
            trace.write()
            return real_invoke(msgs)
        llm.invoke = invoke
        out = real_validate(**kw)
        llm.invoke = real_invoke
        approved, rejected, raw, el = out
        call = llm.calls[-1]

        # what the prompt's three rules say for each proposed sleep
        ctx = box.get("ctx", {})
        tb = ctx.get("tool_blocks", {})
        import re
        m = re.search(r"avg_throughput=([\d.]+)", kw["sim_result_summary"])
        sim_tp = float(m.group(1)) if m else None
        intent = float(kw["operator_intent"].split()[0])
        rows = []
        rej_ids = {r.get("cell_id") for r in rejected}
        for a in prop:
            if a["action"] != "sleep":
                rows.append([f"wake {a['cell_id']}", "·", "·", "·", "approve (wakes are always safe)",
                             {"v": "rejected" if a["cell_id"] in rej_ids else "approved", "tone": "muted"}])
                continue
            f = a["cell_id"] in tb.get("fault_blocked", [])
            i = a["cell_id"] in tb.get("interference_blocked", [])
            t = sim_tp is not None and sim_tp < intent
            want = "reject" if (f or i or t) else "approve"
            got = "rejected" if a["cell_id"] in rej_ids else "approved"
            rows.append([f"sleep {a['cell_id']}", {"v": "✗" if f else "·", "tone": "bad" if f else "muted"},
                         {"v": "✗" if i else "·", "tone": "bad" if i else "muted"},
                         {"v": f"{sim_tp} < {intent:g}" if t else f"{sim_tp} ≥ {intent:g}", "tone": "bad" if t else "ok"},
                         want, {"v": got, "tone": "ok" if want[:4] == got[:4] else "bad"}])
        trace.add(st, _llm_call_kv(call),
                  code("How the user message is built", ref_block("agent/validator.py", "actions_json = json.dumps", "Respond with the approve/reject JSON object.")),
                  rule("Reading the answer", "the last JSON object with approved and rejected, after </think>",
                       {"reply chars": len(raw or "")}, {"approved": approved, "rejected": rejected}, True,
                       ref_func(find_json), "agent/llm_json.py",
                       "an unreadable reply gives empty lists, which the veto-only rule turns into approve-all"),
                  table("The prompt's rules applied by hand vs. the LLM's decision",
                        ["action", "FAULT", "INTERFERENCE", "THROUGHPUT (Sim 1)", "rules say", "LLM said"], rows,
                        note="Computed by the explainer from the same inputs, to show whether the LLM followed its "
                             "instructions. The harness itself only uses the LLM's answer."))
        st["summary"] = f"approved {len(approved)}, rejected {len(rejected)} in {el:.0f} s"
        return out


def _emit_veto(trace, box, approved_final) -> None:
    if "veto" in box:
        return
    box["veto"] = True
    v = box.get("validator")
    prop = box.get("mirror_proposed", [])
    with trace.stage("veto", "Veto-only rule (code)", "code", "rules") as st:
        if not v:
            trace.add(st, note("No Validator answer: nothing to apply."))
            st["summary"] = "nothing to apply"
            return
        approved, rejected, _, _ = v
        rej = [r for r in rejected if r.get("action") == "sleep"]
        ids = {r["cell_id"] for r in rej}
        appr = [a for a in prop if a["cell_id"] not in ids]
        trace.add(st, note("The harness does not take the Validator's \"approved\" list. It takes every proposed "
                           "action minus the sleeps the Validator rejected: a model that forgets to list a safe "
                           "action cannot drop it, and a rejected wake is ignored (waking only adds capacity)."),
                  rule("Veto-only semantics", "approved = proposed − rejected sleeps",
                       {"proposed": [f"{a['action']} {a['cell_id']}" for a in prop],
                        "validator approved": [f"{a.get('action')} {a.get('cell_id')}" for a in approved],
                        "validator rejected": [f"{a.get('action')} {a.get('cell_id')}" for a in rejected]},
                       [f"{a['action']} {a['cell_id']}" for a in appr], bool(rej) or len(rejected) != len(rej),
                       ref_text(H, "# Veto-only semantics", 0, 14), "agent/harness.py AgentHarness.run_iteration"),
                  actions("Applied in Sim 2", None, _acts(appr)))
        st["summary"] = f"apply {len(appr)}" + (f", vetoed {sorted(ids)}" if ids else "")
        box["mirror_approved"] = appr


def _explain_sim(trace, st, backend, scenario, acts_, k, summary, phase) -> None:
    import experiments.common as common
    trace.add(st, actions("Actions", None, _acts(acts_)))
    if phase == "sim1":
        trace.add(st, note("Sim 1 must not change the network. " + (
            "On oCUDU it runs on the twin: a capacity model of the same cells, refitted from every live "
            "measurement (ocudu_rsg/scenario.TwinScenario). Locking a live cell just to see what happens "
            "would be the very disruption the Validator exists to prevent." if backend == "ocudu" else
            "On the mock it is a fresh simulation of the same calibrated model with the accumulated state "
            "replayed and these actions added; the result is thrown away.")),
            code("Which simulator runs Sim 1", ref_text(CM, "target = twin if (twin is not None", 0, 1)))
    if backend == "ocudu" and phase == "sim1":
        import ocudu_rsg.scenario as osc
        tw = next((x for x in reversed(Rec.twin) if x["phase"] == "sim1"), None)
        u = next((x for x in reversed(Rec.users) if x["phase"] == "sim1"), None)
        if tw:
            trace.add(st, table("Twin prediction per cell", ["cell", "capacity Mbit/s (fitted)", "users", "offered Mbit/s", "PRB % = offered / capacity", "asleep"],
                                [[c["Viavi.Cell.Name"], tw["capacity"].get(c["Viavi.Cell.Name"]),
                                  round((u or {}).get("users", {}).get(c["Viavi.Cell.Name"], 0), 1) if u else "-",
                                  round((u or {}).get("users", {}).get(c["Viavi.Cell.Name"], 0) * scenario.topo.user_rate_mbps, 1) if u else "-",
                                  c["RRU.PrbTotDl"], bool(c["Viavi.isEnergySaving"])] for c in tw["cells"]],
                                note="capacity is refitted after every live measurement: 0.7 x old + 0.3 x (offered / PRB share)."),
                      code("The twin", ref_func(osc.TwinSession.run_for)), code("The twin's refit", ref_func(osc.TwinScenario.learn)))
    if backend == "ocudu" and phase == "sim2":
        cmds = [c for c in Rec.ocudu if c["phase"] == "sim2" and c["call"] in ("set_cell", "du_command")]
        trace.add(st, table("Commands sent to oCUDU", ["call", "what"],
                            _cmd_rows(scenario, cmds),
                            note="LiveSession.run_for: wake first, move the users with test_mode_traffic_set, then "
                                 "lock the cells that are now empty; then verify, settle and measure."))
        p = next((x for x in reversed(Rec.parse) if x["phase"] == "sim2"), None)
        if p:
            trace.add(st, table(f"Measured after the change ({p['n_reports']} DU reports)",
                                ["cell", "PRB %", "DL Mbit/s", "users", "locked"],
                                [[r["name"], r["prb_pct"], r["dl_mbps"], r["users"], r["locked"]] for r in p["rows"]]))
        ex = k.get("extra", {})
        if ex.get("twin_error"):
            trace.add(st, kv("Twin error (Sim 1 prediction − measurement)", ex["twin_error"]))
        if ex.get("server_power"):
            trace.add(st, kv("DU server power after the change", ex["server_power"]))
    if backend == "mock" and phase == "sim2":
        trace.add(st, note("On the mock, Sim 2 is another simulation with the approved actions; make_sim_fns then "
                           "records them in cell_sleep_state, the state every later simulation replays."))
    trace.add(st, text("Summary returned to the harness" + (" (the Validator's \"### Simulation Results\")" if phase == "sim1" else ""), summary))
    st["summary"] = f"avg {k.get('avg_throughput_mbps', 0):.2f} Mbps/user · {k.get('sleeping_cells', 0)}/{k.get('total_cells', 0)} cells asleep"


def _check_mirrors(trace, box, it) -> None:
    st = box.get("rules_stage")
    if st is not None:
        mine = [(a["action"], a["cell_id"]) for a in box.get("mirror_proposed", [])]
        real = [(a["action"], a["cell_id"]) for a in it.proposed_actions]
        ok = mine == real
        trace.add(st, note(f"Check against the harness: run_iteration proposed {real}. " +
                           ("The recomputed chain matches." if ok else f"MISMATCH: recomputed {mine}; the explainer's "
                            "copy of the rules is out of date."), "ok" if ok else "bad"))


# ── entry point ──────────────────────────────────────────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenario", required=True, choices=sorted(BY_ID))
    p.add_argument("--backend", required=True, choices=["mock", "ocudu"])
    p.add_argument("--out", required=True)
    a = p.parse_args()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        run(a.scenario, a.backend, out)
    except Exception as exc:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        try:
            data = json.loads(out.read_text())
            data.update(status="error", error=f"{exc}\n\n{tb}", finished=time.time())
            out.write_text(json.dumps(data, indent=1))
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
