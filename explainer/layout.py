"""The sequence diagram's geometry: the lanes (actors) and every stage a step can have, with its arrow.

Role in the harness: shared by explainer/step.py (the recorder writes LANES and the plan into each trace) and by
explainer/server.py and explainer/export.py, which call relayout() on every trace they serve, so a trace recorded
before a change here is drawn with the current arrows. Only the drawing fields (lanes, frm, to, via) are
replaced; what a stage recorded is not touched.

An arrow is a call, drawn from the caller to the actor that does the work; its label carries what came back.
AgentHarness._step is the orchestrator: from "verify" to "account" every stage is a call it makes, or a result
it passes on. When a stage starts on a different lane from the one where the last arrow ended, the page draws a
dashed arrow between them, labelled with the stage's `via`, so the diagram has no gap.
"""
from __future__ import annotations

LANES = [
    {"id": "runner", "title": "Runner", "sub": "DayLoop.step", "kind": "data"},
    {"id": "network", "title": "Network", "sub": "mock / oCUDU / geo twin", "kind": "io"},
    {"id": "ops", "title": "Ops layer", "sub": "agent/ops.py · NEW", "kind": "code"},
    {"id": "data", "title": "Tools & sources", "sub": "tools/", "kind": "data"},
    {"id": "policy", "title": "Policy engine", "sub": "policies/energy", "kind": "code"},
    {"id": "harness", "title": "Harness (orchestrator)", "sub": "AgentHarness._step · its rules", "kind": "code"},
    {"id": "planner", "title": "Planner", "sub": "LLM / agent / solver", "kind": "model"},
    {"id": "twin", "title": "Sim 1", "sub": "dry run: twin / mock", "kind": "io"},
    {"id": "validator", "title": "Validator", "sub": "LLM / code", "kind": "model"},
    {"id": "gov", "title": "Governance", "sub": "gate · NEW", "kind": "code"},
]

# Every stage a step can have, in the harness's order; `when` says which configuration has it.
# via: the label of the dashed hand-off into this stage when the last arrow ended on another lane, or such labels
# by that lane; else VIA by the two lanes.
PLAN = [
    {"key": "setup", "title": "Scenario and lead-in", "kind": "data", "frm": "runner", "to": "runner"},
    {"key": "observe", "title": "Measure the network", "kind": "io", "frm": "runner", "to": "network"},
    {"key": "verify", "title": "Verify the sleeping cells", "kind": "code", "frm": "harness", "to": "ops", "new": "ops"},
    {"key": "operator", "title": "Operator's events", "kind": "data", "frm": "harness", "to": "gov",
     "new": "governance", "when": "governance"},
    {"key": "intents", "title": "Intents to floors", "kind": "data", "frm": "harness", "to": "policy",
     "new": "intents", "when": "intents"},
    {"key": "tools", "title": "Tools and sources", "kind": "data", "frm": "harness", "to": "data"},
    {"key": "rules", "title": "Policy rules", "kind": "code", "frm": "data", "to": "policy"},
    {"key": "shape", "title": "Ops layer shapes the guidance", "kind": "code", "frm": "policy", "to": "ops",
     "new": "ops"},
    {"key": "levers", "title": "Capacity levers", "kind": "code", "frm": "ops", "to": "policy", "new": "levers",
     "when": "levers"},
    {"key": "mode", "title": "Exceptions decide the mode", "kind": "code", "frm": "harness", "to": "harness",
     "new": "agentic", "when": "agentic"},
    {"key": "planner", "title": "Planner", "kind": "model", "frm": "harness", "to": "planner",
     "via": "SLEEP list → harness"},
    {"key": "menu", "title": "Harness rules before Sim 1", "kind": "code", "frm": "planner", "to": "harness"},
    {"key": "sim1", "title": "Sim 1: test", "kind": "io", "frm": "harness", "to": "twin"},
    {"key": "precheck", "title": "Pre-check per sector", "kind": "code", "frm": "twin", "to": "ops", "new": "ops"},
    {"key": "validator", "title": "Validator", "kind": "model", "frm": "harness", "to": "validator",
     "via": "pre-check result → harness"},
    {"key": "veto", "title": "Veto-only and fail-closed", "kind": "code", "frm": "validator", "to": "harness"},
    {"key": "gate", "title": "Coordination and governance", "kind": "code", "frm": "harness", "to": "gov",
     "new": "governance", "when": "gate"},
    {"key": "sim2", "title": "Sim 2: apply", "kind": "io", "frm": "harness", "to": "network",
     "via": {"gov": "approved set → harness", "validator": "approved set → harness"}},
    {"key": "account", "title": "Energy booked", "kind": "code", "frm": "harness", "to": "ops", "new": "ops",
     "via": {"network": "Sim 2 KPIs → harness"}},
    {"key": "log", "title": "Trace and log", "kind": "data", "frm": "runner", "to": "runner", "new": "observability"},
    {"key": "outcome", "title": "Outcome", "kind": "code", "frm": "runner", "to": "runner"},
]

# How the actors relate, shown above every step's sequence diagram (the page reads it from the trace).
ROLES = [
    ["Harness (orchestrator)", "AgentHarness._step runs the step: it calls every other actor in turn and owns "
     "the hard rules (the menu, the load-shift set, certified cells, veto-only, fail-closed). Nothing reaches "
     "the network except through it."],
    ["Policy engine + ops layer", "Code, before any LLM: the tools' data becomes a SLEEP list that is safe by "
     "its own estimate (the load-shift matrix), then the ops layer holds back what change control does not "
     "allow yet."],
    ["Planner", "Proposes actions from that list. It is advisory: the harness screens its answer and falls back "
     "to the list when it answers nothing."],
    ["Sim 1", "A dry run of the proposed set on the twin or mock: where the users really go and what that does "
     "to the load. It is evidence for the ops pre-check and the Validator, not for the Planner (except the "
     "Planner agent on an exception step, whose simulate tool calls Sim 1)."],
    ["Validator", "Judges the set with Sim 1's result in hand. It can only remove actions (veto-only)."],
    ["Sim 2", "Applies what is left to the network."],
]

# The hand-off's label by (lane the last arrow ended on, lane this stage starts on), when the stage has no via.
VIA = {
    ("network", "harness"): "KPIs → AgentHarness.step",
    ("runner", "harness"): "KPIs → AgentHarness.step",
    ("ops", "harness"): "result → harness",
    ("policy", "harness"): "back to the harness",
    ("gov", "harness"): "back to the harness",
    ("data", "harness"): "back to the harness",
    ("ops", "runner"): "IterationResult → DayLoop",
    ("harness", "runner"): "IterationResult → DayLoop",
    ("network", "runner"): "IterationResult → DayLoop",
}

_GEOM = {p["key"]: p for p in PLAN}


def relayout(d: dict) -> dict:
    """Give a trace the current lanes, roles and arrows (frm, to, via), by stage key; returns d."""
    d["lanes"] = LANES
    d["roles"] = ROLES
    for s in [*(d.get("plan") or []), *(d.get("stages") or [])]:
        g = _GEOM.get(s.get("key"))
        if g:
            s["frm"], s["to"] = g["frm"], g["to"]
    last = None
    for s in d.get("stages") or []:          # the hand-off into each stage, from the stages that happened
        s.pop("via", None)
        if last and s.get("frm") != last:
            v = _GEOM.get(s.get("key"), {}).get("via")
            v = v.get(last) if isinstance(v, dict) else v
            s["via"] = v or VIA.get((last, s.get("frm")), "")
        last = s.get("to")
    return d
