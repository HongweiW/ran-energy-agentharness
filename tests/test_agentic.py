"""The agentic layer (plan step 7): solver on normal steps, the Planner agent with tools on exceptions,
tracing, the sub-agents and the eval gate.

Role in the harness: the regression tests of plan step 7, run with the rest of tests/ before every commit.
They pin the promise of the agentic layer: no LLM call on a normal step, the agent only on exceptions, and
nothing the agent says reaching the network unless the menu, the Validator and the ops layer allow it.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent.energy_policy import default_spec, load_spec, params_for
from agent.energy_policy.rules import evaluate_exceptions
from agent.energy_policy.state import build_state
from agent.planner_agent import read_turn
from agent.policy import DEFAULT_POLICY
from agent.trace import span, step_trace
from eval.eval_agent import FollowSolver
from eval.fixtures.exceptions import EXCEPTION_FIXTURES, NORMAL_FIXTURE, judge, run_fixture

ROOT = Path(__file__).resolve().parent.parent
FX = {f.id: f for f in EXCEPTION_FIXTURES}


class Script:
    """An LLM stand-in that replies with the given JSON turns in order (the last one repeats)."""
    model_name = "script"

    def __init__(self, *turns):
        """Keep the turns as JSON text and the messages each call was sent."""
        self.turns, self.seen = [json.dumps(t) if not isinstance(t, str) else t for t in turns], []

    def invoke(self, messages):
        """Record the request and answer with the next scripted turn."""
        self.seen.append(messages)
        text = self.turns[min(len(self.seen) - 1, len(self.turns) - 1)]

        class R:
            """The reply object: only .content is read."""
            content = text
        return R()


class NoLLM:
    """An LLM that must not be called: the test fails if a normal step asks it anything."""
    model_name = "no-llm"

    def invoke(self, messages):
        """Fail the test: a normal step reached an LLM."""
        raise AssertionError("an LLM was called on a normal step")


def turn(tool, cell_id=0, actions=(), reason=""):
    """One agent turn in the planner.agent reply form."""
    return {"tool": tool, "cell_id": cell_id, "actions": list(actions), "reason": reason}


# ── tracing ──────────────────────────────────────────────────────────────────

def test_spans_are_recorded_only_inside_a_step_trace():
    """A span opened outside a step (a test, the replay) must not leak into the next step's trace, and a
    span's extra attributes are kept.
    """
    with span("outside"):
        pass
    with step_trace(3) as tr:
        with span("sim1", actions=2) as sp:
            sp["extra"] = 1
    assert [s["name"] for s in tr.spans] == ["sim1"] and tr.spans[0]["extra"] == 1 and "ms" in tr.spans[0]
    assert tr.as_dict()["trace_id"] == tr.trace_id and tr.as_dict()["step"] == 3


# ── the exceptions ───────────────────────────────────────────────────────────

def _state(harness=None, faults=None, sleeping=(2,)):
    """The policy state of a three-cell network (cell 2 asleep) with the given harness record and alarms."""
    spec = default_spec()
    return spec, build_state(spec, cell_ids=[0, 1, 2], utilization={0: 5.0, 1: 5.0, 2: 0.0}, sleeping=list(sleeping),
                             n12_prb=None, enabled_tools={"alarm_fault"},
                             tool_data={"alarm_fault": faults or {}}, role_blocked=None, throughput_mbps=9.0,
                             intent_mbps=5.0, harness=harness)


def test_exceptions_hold_only_with_the_switch_on_and_read_the_harness_record():
    """The exception rules hand a step to the agent only with $agentic on, only on a new alarm onset of high
    severity on a sleeping cell, and never when the harness has no record yet.
    """
    rec = {"rollbacks": 1, "repeat_rollbacks": 1, "precheck_rejected": 0, "forecast_confident": True,
           "alarms_asleep": set()}
    spec, st = _state(rec, {2: {"active": True, "severity": "high"}})
    assert evaluate_exceptions(spec, st, params_for(DEFAULT_POLICY, spec=spec)) == {}
    on = evaluate_exceptions(spec, st, params_for(replace(DEFAULT_POLICY, agentic=True), spec=spec))
    assert set(on) == {"x.rollback", "x.repeat_rollback", "x.alarm_asleep"}
    assert "1 cell(s) rolled back again" in on["x.repeat_rollback"]
    # the alarm was on the sleeping cell at the last step already: no new onset
    spec, st = _state({**rec, "alarms_asleep": {2}}, {2: {"active": True, "severity": "high"}})
    assert "x.alarm_asleep" not in evaluate_exceptions(spec, st, params_for(replace(DEFAULT_POLICY, agentic=True),
                                                                           spec=spec))
    spec, st = _state(rec, {2: {"active": True, "severity": "medium"}})     # a minor alarm needs no person
    assert "x.alarm_asleep" not in evaluate_exceptions(spec, st, params_for(replace(DEFAULT_POLICY, agentic=True),
                                                                           spec=spec))
    spec, st = _state(None, {})          # no record (the switch was off): nothing holds, nothing breaks
    assert evaluate_exceptions(spec, st, params_for(replace(DEFAULT_POLICY, agentic=True), spec=spec)) == {}


# ── solver on normal steps, agent on exceptions ──────────────────────────────

def test_a_normal_step_makes_no_llm_call_and_applies_the_solvers_plan():
    """The cost promise: a step with no exception is decided by the solver without any LLM call."""
    out = run_fixture(NORMAL_FIXTURE, NoLLM())
    assert out["mode"] == "solver" and out["llm_calls"] == 0 and out["status"] == "solver"
    assert ("sleep", 1) in out["approved"] and out["qos_ok"]


def test_every_exception_fixture_reaches_the_agent():
    """Every exception the fixtures stage reaches the agent, and an empty answer follows the solver."""
    for fx in EXCEPTION_FIXTURES:
        out = run_fixture(fx, FollowSolver())
        assert out["mode"] == "agent" and out["exceptions"], fx.id
        assert out["llm_calls"] == 1 and out["status"] == "empty", fx.id      # [] follows the solver


def test_the_agent_uses_tools_then_answers_and_its_plan_goes_through_the_menu():
    """An agent that calls tools then answers gets its plan applied only through the menu (an off-list sleep
    is dropped, the rollback's wake still goes), and each turn is a fresh request carrying the calls so far.
    """
    fx = FX["repeat_rollback_site"]
    llm = Script(turn("get_history", 1), turn("get_neighbours", 1),
                 turn("simulate", actions=[{"cell_id": 4, "lever": "carrier_sleep", "state": "sleep", "reason": "r"}]),
                 turn("answer", actions=[{"cell_id": 4, "lever": "carrier_sleep", "state": "sleep", "reason": "S2 ok"},
                                         {"cell_id": 0, "lever": "carrier_sleep", "state": "awake", "reason": "x"}]))
    out = run_fixture(fx, llm)
    assert out["tool_calls"] == ["get_history", "get_neighbours", "simulate"] and out["llm_calls"] == 4
    assert ("sleep", 4) in out["approved"] and ("sleep", 0) not in out["approved"]
    assert ("wake", 1) in out["approved"]                 # the rollback's forced wake still goes
    assert out["qos_ok"] and judge(out, run_fixture(fx, FollowSolver()))
    # each turn is one fresh request: the step's message, then the calls so far with what they answered
    last = llm.seen[-1]
    assert [m["role"] for m in last] == ["system", "user"]
    calls = last[1]["content"].split("### Your tool calls so far")[1]
    assert "1. get_history(cell_id=1)" in calls and '"rolled_back": true' in calls and '"site": "S1"' in calls
    assert "3. simulate(1 action(s)" in calls and "throughput_mbps" in calls and "1 tool call(s) left" in calls


def test_escalation_holds_new_sleeps_but_the_harness_wakes_go():
    """An escalation pages a person and stops new sleeps, but never the wakes the harness needs for QoS."""
    fx = FX["repeat_rollback_site"]
    out = run_fixture(fx, Script(turn("escalate", reason="site S1 keeps breaching")))
    assert out["escalated"] and out["approved"] == [("wake", 1)] and out["qos_ok"]
    alarm = run_fixture(FX["alarm_on_sleeping_cell"], Script(turn("escalate", reason="RU alarm")))
    assert alarm["escalated"] and judge(alarm, run_fixture(FX["alarm_on_sleeping_cell"], FollowSolver()))


def test_hold_drops_the_solvers_sleeps_without_paging_the_noc():
    """A hold keeps cells awake this step without paging the NOC; the harness's wakes still go."""
    out = run_fixture(FX["rollback_neighbour"], Script(turn("get_neighbours", 4), turn("hold", reason="site S2")))
    assert out["status"] == "held" and not out["escalated"] and out["approved"] == [("wake", 4)]
    assert out["qos_ok"] and out["tool_calls"] == ["get_neighbours"]


def test_an_agent_that_never_answers_fails_closed():
    """An agent that only calls tools is stopped at the tool budget and the step fails closed: no sleep."""
    out = run_fixture(FX["precheck_flag_but_fine"], Script(turn("get_cell_state", 1)))
    assert out["status"] == "unreadable" and not any(a == "sleep" for a, _ in out["approved"])
    assert len(out["tool_calls"]) == int(params_for()["agent_max_tool_calls"])


def test_off_menu_agent_actions_are_refused_in_code():
    """A sleep the agent proposes outside the SLEEP list is refused in code."""
    out = run_fixture(FX["precheck_flag_but_fine"], Script(turn("answer", actions=[
        {"cell_id": 5, "lever": "carrier_sleep", "state": "sleep", "reason": "not on the SLEEP list"}])))
    assert ("sleep", 5) not in out["approved"]


def test_reading_turns_old_and_new_forms():
    """A bare action list, a string cell id and a reply without JSON are each read the way the agent loop
    expects.
    """
    assert read_turn("[]") == {"tool": "answer", "cell_id": 0, "actions": [], "reason": ""}
    assert read_turn('{"tool": "get_options", "cell_id": "3"}')["cell_id"] == 3
    assert read_turn("no json here") is None


# ── sub-agents ───────────────────────────────────────────────────────────────

def test_the_investigator_quarantines_and_proposes_an_override():
    """After a repeat rollback with the coverage cell overloaded, the investigator names that cause, extends
    the quarantine and proposes a disabled override.
    """
    from agent.harness import IterationResult
    from agent.ops import OpsConfig, OpsLayer
    from agent.subagents.investigator import investigate
    import pandas as pd
    names = {0: "S1/C1", 1: "S1/C2"}
    per = {"S1/C1": {"avg_qos": 9.0, "n12_prb": 30.0}, "S1/C2": {"avg_qos": 3.0, "n12_prb": 90.0}}

    def row(i, slept=(), rb=()):
        """A minimal log row: cells slept and rolled back at step i."""
        return IterationResult(iteration=i, timestamp=pd.Timestamp("2026-12-01") + pd.Timedelta(minutes=15 * i),
                               tools_used=[], tool_context={}, proposed_actions=[], rejected_actions=[],
                               approved_actions=[{"action": "sleep", "cell_id": c} for c in slept],
                               sim1_summary="", sim2_summary="", planner_raw="", validator_raw="",
                               planner_elapsed_s=0, validator_elapsed_s=0, total_elapsed_s=0,
                               pre_kpis={"per_site": per}, ops={"rollback": {str(c): "x" for c in rb}})
    ops = OpsLayer(OpsConfig(), 5.0)
    f = investigate([1], [row(1, slept=[1]), row(2, rb=[1]), row(12, slept=[1]), row(14, rb=[1])], ops, names, 15, 5.0)
    c = f["cells"][0]
    assert "coverage cell loaded to 90%" in c["cause"] and c["override"]["sectors"] == ["S1/C2"]
    assert c["override"]["enabled"] is False and ops.quarantine[1][0] == 15 + 4 * ops.cfg.quarantine_steps


def test_the_explainer_line_and_report():
    """The NOC line names the agent, its tools, the escalation, the rule ids and the throughput; the daily
    report counts solver and agent steps and lists escalations.
    """
    from agent.subagents.explainer import explain_step, noc_report
    row = {"timestamp": "2026-12-01 13:15:00", "mode": "agent", "exceptions": {"x.rollback": "1 cell"},
           "agent": {"tool_calls": [{"tool": "get_history"}], "escalate": "site S1"},
           "approved_actions": [{"action": "wake", "cell_id": 1, "rule_ids": ["verify.rollback"]}],
           "rejected_actions": [{"cell_id": 0, "rejected_by": "gr.on_menu"}],
           "ops": {"rollback": {"1": "x"}, "energy": {"saved_kwh": 0.1}}, "post_kpis": {"avg_throughput_mbps": 7.5},
           "trace": {"spans": [{"name": "llm.planner.agent"}, {"name": "sim1"}]}}
    line = explain_step(row)
    assert line.startswith("13:15 agent on x.rollback (tools: get_history), ESCALATED: site S1:")
    assert "woke 1 [verify.rollback]" in line and "refused 1 by gr.on_menu" in line and "7.50 Mbit/s" in line
    rep = noc_report([row, {**row, "mode": "solver", "exceptions": {}, "agent": {}, "trace": {"spans": []}}], 5.0)
    assert "decided by the solver 1, by the agent 1" in rep and "LLM calls: 1" in rep and "## Escalations" in rep


def test_the_harness_runs_the_sub_agents_it_is_given():
    """The harness runs the investigator and the explainer when switched on, logs their output in the row, and
    traces the investigator.
    """
    from eval.fixtures import exceptions as X
    import agent.harness as H
    seen = {}
    orig = H.AgentHarness.__init__

    def init(self, *a, **k):
        """AgentHarness.__init__ with both sub-agents on, keeping the harness for the test."""
        orig(self, *a, **{**k, "agents": {"explainer", "investigator"}})
        seen["h"] = self
    H.AgentHarness.__init__ = init
    try:
        X.run_fixture(FX["repeat_rollback_site"], FollowSolver())
    finally:
        H.AgentHarness.__init__ = orig
    row = seen["h"].history[-1].to_dict()
    assert row["investigation"]["cells"][0]["cell_id"] == 1 and row["explanation"].startswith("03:00 agent on")
    assert row["trace"]["spans"][0]["name"].startswith("subagent.investigator")


# ── the policy author and overrides with hours ───────────────────────────────

def test_the_author_grammar_drafts_a_floor_with_hours():
    """The author's grammar turns "keep downtown above 10 Mbit/s by day" into a disabled per-cell floor
    override with hours, resolves sites and the network, and says unclear for an unknown place.
    """
    from agent.subagents.author import draft_rules, resolve
    sectors = ["S1/C1", "S1/C2", "S2/C1", "gNB01/C1"]
    d = draft_rules("Keep downtown above 10 Mbit/s by day.", sectors)["override"]
    assert d["params"] == {"sector_floor_mbps": 10.0} and d["hours"] == [7, 22] and d["group"] == "per_cell"
    assert "S1/C1" in d["sectors"] and d["enabled"] is False
    assert resolve("site S2", sectors) == ["S2/C1"] and resolve("the network", sectors) == sectors
    assert "unknown place" in draft_rules("keep uptown above 3 Mbps", sectors)["unclear"]
    assert draft_rules("keep S1 above 8 Mbps from 8 to 18", sectors)["override"]["hours"] == [8, 18]


def test_the_author_gate_refuses_an_out_of_bounds_floor_and_replays_a_good_one():
    """A drafted floor outside the parameter's bounds is refused by the policy checks; a sound one passes."""
    from agent.subagents.author import gate
    bad = gate({"name": "x", "sectors": ["S1/C1"], "params": {"sector_floor_mbps": 80.0}, "group": "per_cell"}, [])
    assert bad["errors"] and "sector_floor_mbps" in bad["errors"][0]
    ok = gate({"name": "x", "sectors": ["S1/C1"], "params": {"sector_floor_mbps": 8.0}, "group": "per_cell"}, [])
    assert ok == {"errors": [], "replay": []}


def test_override_hours_and_the_sector_floor_rule(tmp_path):
    """An override with hours wrapping midnight applies only in them: at night the floored sector is blocked
    from sleep and woken; by day it may sleep.
    """
    import shutil
    import yaml
    from agent.energy_policy.rules import evaluate
    folder = tmp_path / "energy"
    shutil.copytree(ROOT / "policies" / "energy", folder)
    (folder / "overrides" / "zz.yaml").write_text(yaml.safe_dump(
        {"name": "night floor", "sectors": ["S1/C1"], "params": {"sector_floor_mbps": 8.0},
         "group": "per_cell", "hours": [22, 6]}))
    spec = load_spec(folder)
    o = spec.overrides[-1]
    assert o.applies_at(23.5) and o.applies_at(2) and not o.applies_at(12) and o.applies_at(None)
    params = params_for(replace(DEFAULT_POLICY, per_cell=True), spec=spec)

    def state(hour, sleeping=()):
        """The two-cell state at this hour."""
        return build_state(spec, cell_ids=[0, 1], utilization={0: 3.0, 1: 3.0}, sleeping=list(sleeping),
                           n12_prb={0: 10.0, 1: 10.0}, enabled_tools=set(), tool_data={}, role_blocked=None,
                           throughput_mbps=9.0, intent_mbps=5.0,
                           kpi_cells={0: {"avg_qos": 6.0, "ue_reports": 3}, 1: {"avg_qos": 6.0, "ue_reports": 3}},
                           names={0: "S1/C1", 1: "S1/C2"}, hour=hour)
    night = evaluate(spec, state(23), params)
    assert 0 in night.blocked.get("blk.sector_floor", []) and 0 not in night.candidates and 1 in night.candidates
    assert 0 in evaluate(spec, state(12), params).candidates
    assert 0 in evaluate(spec, state(1, sleeping=[0]), params).planned_wake


# ── the gate ─────────────────────────────────────────────────────────────────

def test_the_gate_passes_our_prompts_and_fails_broken_ones(tmp_path, capsys):
    """The eval gate passes the shipped prompts and fails a prompt with an unknown reply, an undescribed tool,
    a bad example or an unknown parameter, and restores the prompt folder afterwards.
    """
    from eval import gate
    import agent.prompts as P
    orig = P.PROMPTS_DIR
    assert gate.main([]) == 0
    text = (orig / "planner.v4.md").read_text()
    broken = {
        "no_reply": text.replace("reply: planner.agent", "reply: none"),
        "no_simulate": "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("simulate ")),
        "bad_example": text.replace('"tool": "get_history", "cell_id": 4', '"tool": "get_history", "cell": 4'),
        "unknown_field": text.replace("{{agent_max_tool_calls}}", "{{agent_max_calls}}"),
    }
    for name, body in broken.items():
        d = tmp_path / name
        d.mkdir()
        (d / "planner.v4.md").write_text(body)
        assert gate.main(["--prompts", str(d)]) == 1, name
        assert P.PROMPTS_DIR == orig
    out = capsys.readouterr().out
    assert "header names no known reply" in out and "tools not described: ['simulate']" in out
    assert "example breaks the planner.agent schema" in out and "not parameters: ['agent_max_calls']" in out


def test_an_agentic_stand_in_day_matches_full_ops_calls_no_llm_on_normal_steps_and_replays(tmp_path, monkeypatch):
    """A mock weekday morning with $agentic on and the stand-ins: the same decisions as without it, no LLM call
    on a solver step, a trace on every step, and the replay (exceptions included) matches at every step."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    import experiments.common as common
    from agent.energy_policy.replay import replay
    from agent.ops import OpsConfig
    from agent.policy import load_policy, policy_record
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    pol = load_policy(str(ROOT / "policies" / "agentic.yaml"))
    kw = dict(llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False, ops=OpsConfig())
    rows = run(common.connect_scenario(""), "5 Mbps", 40, policy=pol, agents={"explainer"}, **kw)
    base = run(common.connect_scenario(""), "5 Mbps", 40, **kw)

    def key(r):
        """A step's decisions: the approved actions and the rejections with their rules."""
        return ([(a["action"], a["cell_id"]) for a in r["approved_actions"]],
                [(a["cell_id"], a.get("rejected_by")) for a in r["rejected_actions"]])
    assert [key(r) for r in rows] == [key(r) for r in base]
    assert {r["mode"] for r in rows} <= {"solver", "agent"} and any(r["mode"] == "solver" for r in rows)
    for r in rows:
        llm = [s for s in r["trace"]["spans"] if s["name"].startswith("llm.")]
        assert len(llm) == (1 if r["mode"] == "agent" else 0) and r["trace"]["trace_id"]
        assert r["explanation"].startswith(str(r["timestamp"])[11:16])
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "policy": policy_record(pol),
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert not any(same["steps_differing"].values()), same["examples"]
