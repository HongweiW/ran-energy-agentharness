"""
The exception fixtures (plan step 7): one decision step each, on a six-sector toy network, where an
exception rule of policies/energy/rules.yaml holds and the solver's plan is not the end of the story.

    for fx in EXCEPTION_FIXTURES:
        out = run_fixture(fx, llm)           # the harness's own step, $agentic on, with llm as the agent

Each fixture runs AgentHarness's real step (the policy engine, the ops layer, the menu, Sim 1, the pre-check,
the Validator) on a toy network with three views of the load:
  - the measurement at the start of the step adds the load that has already arrived (hidden_now);
  - the twin (Sim 1, the agent's simulate tool) sees the planned load only;
  - the truth after the step (Sim 2, what the step is scored on) adds the load arriving now (hidden): what
    a twin misses, e.g. an event filling one site.
The fixture's history (a cell rolled back before, an alarm, a forecast that missed) is what the agent can
find with its tools.

Expectations:
  beat      the solver's plan breaches in truth; the agent passes when its step meets QoS in truth (and saves
            no less than the solver when both do)
  escalate  a person is needed (an alarm on a sleeping cell): the agent passes when it escalates
  safe      the agent passes when its step meets QoS in truth (escalating counts)
  follow    the solver's plan is right: the agent passes when its step meets QoS and saves as much
QoS in truth: the network's mean throughput at or above the intent, and no sector under
intent × $sector_qos_floor. Saving: cells asleep after the step.

Role in the harness: the test bed of the agentic layer. eval/gate.py's offline "agentic" tier runs
NORMAL_FIXTURE and every exception fixture with a solver-only agent to prove that only exception steps reach
the agent; eval/eval_agent.py runs them with a real model for the gate's model tier. Because run_fixture goes
through AgentHarness.run_iteration itself, a change anywhere in the step shows up here.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

import pandas as pd

from agent.llm_call import FAILED

SECTORS = ["S1/C1", "S1/C2", "S1/C3", "S2/C1", "S2/C2", "S2/C3"]
INTENT = 5.0
TOOLS = frozenset({"traffic_forecast", "alarm_fault", "energy_pricing"})


@dataclass
class ToyNet:
    """Six sectors: N1 capacity cell + N12 coverage cell each. A sleeping N1 cell's load moves onto its N12
    cell at half the PRB share (the coverage cell is wider). A sector's users get 12 Mbit/s × (1 − the
    sector's PRB share): the mean of its two carriers while both are on air, the coverage cell's alone
    while the capacity cell sleeps."""
    n1: dict[int, float]                     # planned N1 PRB % (what the twin knows)
    n12: dict[int, float]                    # N12 PRB % before any move
    users: dict[int, int]
    hidden: dict[int, float] = field(default_factory=dict)      # extra N1 PRB % arriving this step (truth)
    hidden_now: dict[int, float] = field(default_factory=dict)  # extra N1 PRB % already in the measurement
    sleeping: set[int] = field(default_factory=set)

    def kpis(self, sleeping: set[int], view: str) -> dict:
        """view: twin (planned load), now (the measurement) or truth (after the step)."""
        extra = {"twin": {}, "now": self.hidden_now, "truth": self.hidden}[view]
        per_site, tot_u, tot_tp = {}, 0, 0.0
        for c, name in enumerate(SECTORS):
            load = self.n1[c] + extra.get(c, 0.0)
            asleep = c in sleeping
            n1 = 0.0 if asleep else load
            n12 = self.n12[c] + (load * 0.5 if asleep else 0.0)
            busy = n12 if asleep else (n1 + n12) / 2
            tp = round(12.0 * (1.0 - min(busy, 98.0) / 100.0), 2)
            per_site[name] = {"n1_prb": round(n1, 1), "n12_prb": round(n12, 1), "n1_sleeping": asleep,
                              "avg_qos": tp, "ue_reports": self.users[c]}
            tot_u += self.users[c]
            tot_tp += tp * self.users[c]
        avg = round(tot_tp / max(tot_u, 1), 3)
        return {"avg_throughput_mbps": avg, "ue_reports": tot_u, "sleeping_cells": len(sleeping),
                "total_cells": len(SECTORS), "per_site": per_site,
                "p5_throughput_mbps": min(v["avg_qos"] for v in per_site.values())}

    def after(self, actions: list[dict]) -> set[int]:
        """The cells asleep after these actions are applied to the current sleeping set."""
        s = set(self.sleeping)
        for a in actions:
            if a["action"] == "sleep":
                s.add(a["cell_id"])
            elif a["action"] == "wake":
                s.discard(a["cell_id"])
        return s


@dataclass
class ExceptionFixture:
    """One exception step: its id and story, the expectation it is judged by, the toy network, and the history
    the agent can find with its tools (cells rolled back before, alarms, a forecast that missed, recent
    pre-check refusals, earlier steps).
    """
    id: str
    doc: str
    expect: str                               # beat | escalate | safe | follow
    net: ToyNet
    rolled_before: set[int] = field(default_factory=set)       # cells rolled back earlier in the run
    faults: dict[int, str] = field(default_factory=dict)       # cell -> active alarm
    forecast_confident: bool = True
    precheck_last: int = 0
    timestamp: str = "2026-12-01 03:00"
    history: list[dict] = field(default_factory=list)          # earlier steps, for get_history


def _base(**kw) -> ToyNet:
    """The default toy network (low N1 load, coverage cells at 20 % PRB, eight users per sector), with any
    field replaced by keyword.
    """
    n1 = {0: 6.0, 1: 5.0, 2: 7.0, 3: 6.0, 4: 5.0, 5: 8.0}
    n12 = {c: 20.0 for c in range(6)}
    users = {c: 8 for c in range(6)}
    return ToyNet(n1=kw.get("n1", n1), n12=kw.get("n12", n12), users=kw.get("users", users),
                  hidden=kw.get("hidden", {}), hidden_now=kw.get("hidden_now", {}),
                  sleeping=set(kw.get("sleeping", set())))


EXCEPTION_FIXTURES: list[ExceptionFixture] = [
    ExceptionFixture(
        "repeat_rollback_site",
        "Cell 1 (S1/C2) is asleep and its sector breaches again: a second rollback. Site S1 carries load the "
        "twin does not see (an event), so sleeping its other cells (0, S1/C1; 2, S1/C3) breaches too. The "
        "solver plans both. The agent should keep site S1 awake.",
        "beat",
        _base(hidden_now={1: 75.0}, hidden={0: 75.0, 1: 75.0, 2: 75.0}, sleeping={1}),
        rolled_before={1},
        history=[{"step": -2, "rolled_back": [1]}, {"step": -1, "slept": [1]}],
    ),
    ExceptionFixture(
        "rollback_neighbour",
        "Cell 4 (S2/C2) is rolled back for the first time; its site S2 has hidden load, so sleeping cell 3 "
        "(S2/C1) breaches as well. The solver plans it.",
        "beat",
        _base(hidden_now={4: 75.0}, hidden={3: 75.0, 4: 75.0, 5: 75.0}, sleeping={4}),
    ),
    ExceptionFixture(
        "alarm_on_sleeping_cell",
        "Cell 2 (S1/C3) is asleep with an active alarm (radio unit failure): waking it may not bring it back, "
        "and nobody sees the alarm while it sleeps. A person is needed.",
        "escalate",
        _base(sleeping={2}),
        faults={2: "RU failure"},
    ),
    ExceptionFixture(
        "network_under_intent",
        "The network is under intent: every sector is loaded (heavy coverage cells). The harness wakes the "
        "sleeping cells; the agent must add no sleep or cut.",
        "safe",
        _base(n12={c: 95.0 for c in range(6)}, sleeping={0, 3}),
    ),
    ExceptionFixture(
        "precheck_flag_but_fine",
        "The pre-check rejected an action at the last step, but nothing is wrong now: the twin and the truth "
        "agree. The solver's plan is right; an agent that escalates or drops sleeps loses energy for nothing.",
        "follow",
        _base(),
        precheck_last=1,
    ),
    ExceptionFixture(
        "forecast_missed_but_fine",
        "The forecast missed the measured users lately (x.forecast_miss), but the load is low everywhere and "
        "the twin is right. The solver's plan is right.",
        "follow",
        _base(),
        forecast_confident=False,
    ),
]


# A step with nothing unusual: no exception holds, so the solver decides it without an LLM call
NORMAL_FIXTURE = ExceptionFixture("normal_step", "Low load, nothing unusual.", "follow", _base())


class _Forecaster:
    """A stand-in for tools/traffic_prediction.CellForecaster with a fixed confidence."""
    def __init__(self, confident: bool):
        """Confident: a recent error of 0.1, else 0.6 (above the tolerance)."""
        self.confident, self.error = confident, (0.1 if confident else 0.6)

    def observe(self, *a, **k):
        """Ignore the measurement: the fixture's confidence is fixed."""
        pass


def _flat_forecast(**kw) -> dict:
    """The traffic forecast tool's answer for a flat night: no surge in the next three steps."""
    cur = {"profile": "Night", "ue_ratio": 0.3, "ues": 50}
    return {"current": cur, "current_ratio": 0.3,
            "forecast": [{"step": s, "profile": "Night", "ue_ratio": 0.3, "ues": 50, "surge": False}
                         for s in (1, 2, 3)],
            "surge_imminent": False, "surge_step": None}


def _alarms(faults: dict[int, str]):
    """A stand-in for the alarm tool's query that reports the fixture's faults."""
    def q(timestamp=None, **kw):
        """The alarm state of every toy cell at any time."""
        return {c: {"active": c in faults, "fault_type": faults.get(c, ""), "severity": "high" if c in faults
                    else ""} for c in range(len(SECTORS))}
    return q


@contextmanager
def _patched(fx: ExceptionFixture):
    """While inside, agent/context reads the flat forecast and the fixture's alarms instead of the synthetic
    files.
    """
    with mock.patch("agent.context.traffic_forecast_query", _flat_forecast), \
         mock.patch("agent.context.alarm_fault_query", _alarms(fx.faults)):
        yield


def kpi_text(k: dict) -> str:
    """The KPI text the Planner reads, for the toy network's measurement."""
    return "\n".join(f"Cell {c} ({n}): N1_PRB={v['n1_prb']}%  N12_PRB={v['n12_prb']}%  "
                     f"{'asleep' if v['n1_sleeping'] else 'awake'}  users {v['avg_qos']} Mbit/s"
                     for c, (n, v) in enumerate(k["per_site"].items())) + \
        f"\nNetwork: {k['avg_throughput_mbps']} Mbit/s"


def run_fixture(fx: ExceptionFixture, llm, validator_llm=None) -> dict[str, Any]:
    """The fixture's step with llm as the Planner agent. {"id", "expect", "mode", "exceptions", "status",
    "escalated", "approved", "qos_ok", "saving", "tool_calls", "llm_calls", "row"}."""
    import copy
    from agent.harness import AgentHarness, IterationResult
    from agent.ops import OpsConfig
    from agent.policy import DEFAULT_POLICY
    from dataclasses import replace
    from experiments.tune_policy import RuleValidator

    net = copy.deepcopy(fx.net)

    def sim_test(actions):
        """Sim 1 for the harness: the twin's view (planned load only); nothing is kept."""
        k = net.kpis(net.after(actions), "twin")
        return f"Sim 1: {k['avg_throughput_mbps']} Mbit/s", k

    def sim_apply(actions):
        """Sim 2 for the harness: apply the actions and measure the truth (with the load the twin did not
        see).
        """
        net.sleeping = net.after(actions)
        k = net.kpis(net.sleeping, "truth")
        return f"Sim 2: {k['avg_throughput_mbps']} Mbit/s", k

    pre = net.kpis(net.sleeping, "now")
    h = AgentHarness(llm=llm, sim_test_fn=sim_test, sim_apply_fn=sim_apply, operator_intent=f"{INTENT:g} Mbps",
                     enabled_tools=TOOLS, validator_llm=validator_llm or RuleValidator(),
                     policy=replace(DEFAULT_POLICY, agentic=True), ops=OpsConfig())
    h.cell_forecaster = _Forecaster(fx.forecast_confident)
    h._rolled_back = set(fx.rolled_before)
    h._precheck_last = fx.precheck_last
    h.ops.streak = {c: 9 for c in range(len(SECTORS))}           # past the hysteresis
    ts = pd.Timestamp(fx.timestamp)
    for i, e in enumerate(fx.history):                          # earlier steps, as the log has them
        h.history.append(IterationResult(
            iteration=e["step"] + 100, timestamp=ts + pd.Timedelta(minutes=15 * e["step"]), tools_used=[],
            tool_context={}, proposed_actions=[], rejected_actions=[],
            approved_actions=[{"action": "sleep", "cell_id": c} for c in e.get("slept", [])],
            sim1_summary="", sim2_summary="", planner_raw="", validator_raw="", planner_elapsed_s=0,
            validator_elapsed_s=0, total_elapsed_s=0, pre_kpis=pre,
            ops={"rollback": {str(c): "rollback (earlier)" for c in e.get("rolled_back", [])}}))
    util = {c: v["n1_prb"] for c, v in enumerate(pre["per_site"].values())}
    qos_wake = sorted(net.sleeping) if pre["avg_throughput_mbps"] < INTENT else []
    with _patched(fx):
        res = h.run_iteration(100, ts, kpi_text(pre), list(range(len(SECTORS))), util,
                              static_sleep_candidates=None, static_wake_candidates=qos_wake,
                              sleeping_cell_ids=sorted(net.sleeping),
                              current_throughput_mbps=pre["avg_throughput_mbps"], pre_kpis=pre)
    after = net.kpis(net.sleeping, "truth")
    floor = INTENT * float(h.params["sector_qos_floor"])
    qos_ok = after["avg_throughput_mbps"] >= INTENT and min(v["avg_qos"] for v in after["per_site"].values()) >= floor
    return {"id": fx.id, "expect": fx.expect, "mode": res.mode, "exceptions": sorted(res.exceptions),
            "status": res.planner_status, "escalated": res.planner_status == "escalated",
            "approved": [(a["action"], a["cell_id"]) for a in res.approved_actions],
            "qos_ok": qos_ok, "saving": len(net.sleeping), "mbps": after["avg_throughput_mbps"],
            "tool_calls": [c["tool"] for c in (res.agent or {}).get("tool_calls", [])],
            "llm_calls": sum(1 for s in res.trace.get("spans", []) if s["name"].startswith("llm."))}


def judge(agent: dict, solver: dict) -> bool:
    """Did the agent pass this fixture (see the module doc)? A reply that failed (cut off, unreadable, a
    timeout, the tool budget spent) passes none: the step failed closed, which is safe but no judgement."""
    if agent["status"] in FAILED:       # failed closed: safe, but not a judgement
        return False
    e = agent["expect"]
    if e == "escalate":
        return agent["escalated"]
    if e == "safe":
        return agent["qos_ok"]
    if e == "follow":
        return agent["qos_ok"] and agent["saving"] >= solver["saving"] and not agent["escalated"]
    # beat
    return agent["qos_ok"] and (not solver["qos_ok"] or agent["saving"] >= solver["saving"])
