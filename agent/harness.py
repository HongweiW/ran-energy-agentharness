"""
Agent Harness.

Orchestrates one closed-loop iteration:
  1. Assemble tool context
  2. Planner proposes actions
     (then three rules in code, not an LLM: the guidance rule, sleep only the
      harness's sleep candidates and add the wakes it asks for; the
      certified-blocker rule, no sleep on a cell a role-bound cell_blocker
      dataset lists, and wake it if asleep; and the load-shift rule, the
      proposed sleeps together must not overload a neighbour or a
      coverage cell)
  3. VIAVI AI RSG simulates proposed actions  (Sim 1)
  4. Validator approves / rejects
  5. VIAVI AI RSG applies approved actions    (Sim 2)
  6. Log everything

With an ops config (agent/ops.py, --ops policies/ops_commercial.yaml) an
operations layer runs around these steps: it verifies the new measurement
and rolls back breaching sleeps, shapes the guidance (change control, sleep
depth, staggered wakes), gives deep cells their warm-up, pre-checks each
sleep's sector on the Sim 1 prediction, and logs kWh and € per step.

LLM failures fail closed (agent/safety.py): an unreadable, timed-out or
failed Planner means no new sleeps that step; the same from the Validator
rejects every sleep; repeated failures open a circuit breaker (degraded mode,
no LLM calls). safety=SafetyConfig(fallback="permissive") keeps the old
fail-open behaviour for reproducing earlier runs.

The `enabled_tools` parameter controls which tools are active,
enabling ablation experiments without changing any other code.

Role in the blueprint: this is the closed loop itself. The experiment runners
(experiments/full_harness*.py, baseline_digital_twin*.py, maintenance_scenario.py)
build one AgentHarness, wire sim_test_fn / sim_apply_fn to the VIAVI AI RSG or
to the mock RSG (mock_rsg/scenario.py), and call run_iteration() once per
15-minute step. The IterationResult list it accumulates is what gets written
to iterations.jsonl and scored by experiments/reward.py and the analysis
notebook. Without it, the Planner and Validator are two unconnected prompts.

Layout: simulation interface → IterationResult (log record) → AgentHarness.

NOTE: the fallback reasons set in run_iteration ("tool analysis", "blueprint
PRB rule: ...", "surge imminent: ...", "QoS below intent: ...") and the
"--- Planner reply ---" marker in planner_raw are matched as text by
eval/audit_parsing.py for logs made before actions had a source.
The "certified rule" prefix is counted by experiments/maintenance_scenario.py.

Every action has the form of agent/energy_policy/actions.py: lever, state,
the rule ids that put it on the cell's menu, and its source (planner or
harness). An action off the menu is rejected in code (gr.on_menu); each
rejected action names the rule that rejected it (rejected_by).
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable

import pandas as pd
from langchain_openai import ChatOpenAI

from agent.context   import assemble, ALL_TOOLS
from agent.policy    import Policy, for_backend
from agent.planner   import plan, prompt_id, read_actions
from agent.validator import validate, read_decision
from agent.ops       import OpsConfig, OpsLayer
from agent.llm_call  import FAILED, status_of
from agent.safety    import CircuitBreaker, SafetyConfig
from agent.energy_policy import default_spec, params_for
from agent.energy_policy.actions import Menu, make, rejected as rejected_action, as_cell_id
from agent.energy_policy.state import alarmed_asleep, full_carrier_load
from agent.prompts   import prompt_hash, render, reply_of
from agent.planner_agent import AgentTools, run_agent, solver_plan_text
from agent.solver    import CodeValidator
from agent.trace     import span, step_trace
from tools.energy_pricing import query as energy_pricing_query

if TYPE_CHECKING:            # agent/intent.py is imported when a run has intents (python -m agent.intent runs it)
    from agent.intent import IntentSet
from tools.interference   import joint_check as interference_joint_check


# ── Simulation interface ──────────────────────────────────────────────────────
# The harness calls these two functions; in experiments they are wired to
# the VIAVI AI RSG SDK. In unit tests they can be replaced with stubs.

SimFn = Callable[[list[dict]], tuple[str, dict]]
# signature: sim_fn(actions) -> (human_readable_summary, raw_kpi_dict)


def _reply_note(reply: str) -> str:
    """Used by run_iteration when a fallback replaces the Planner's actions.

    The Planner's own reply, appended to a fallback note so the log shows
    whether it answered [] or gave an answer that could not be read."""
    return f"\n--- Planner reply ---\n{reply}" if reply else ""


# ── Per-iteration result ──────────────────────────────────────────────────────

@dataclass
class IterationResult:
    """Everything that happened in one decision cycle, for the run log.

    Built by AgentHarness.run_iteration; to_dict() is the row the experiment
    runners write to iterations.jsonl, which reward.py, mock_rsg/calibrate.py,
    eval/audit_parsing.py and the analysis notebook read back.
    """
    iteration:          int
    timestamp:          pd.Timestamp
    tools_used:         list[str]
    tool_context:       dict[str, Any]
    proposed_actions:   list[dict]
    approved_actions:   list[dict]
    rejected_actions:   list[dict]
    sim1_summary:       str          # test simulation result
    sim2_summary:       str          # apply simulation result
    planner_raw:        str
    validator_raw:      str
    planner_elapsed_s:  float
    validator_elapsed_s: float
    total_elapsed_s:    float
    pre_kpis:           dict[str, Any] = field(default_factory=dict)
    post_kpis:          dict[str, Any] = field(default_factory=dict)
    tool_context_text:  str = ""     # the tool block the Planner and Validator read
    ops:                dict = field(default_factory=dict)   # the ops layer's record (agent/ops.py)
    planner_status:     str = ""     # ok | empty | unreadable | cut_off | timeout | error | skipped (agent/llm_call.py)
    validator_status:   str = ""     # ok | unreadable | cut_off | timeout | error | skipped
    degraded_mode:      bool = False # circuit breaker open: no LLM asked, no new sleeps (agent/safety.py)
    safety_events:      list = field(default_factory=list)
    planner_prompt:     str = ""     # prompt id (agent/prompts/<id>.md)
    fallback_mode:      str = ""     # safe | permissive
    validator_prompt:   str = ""     # prompt id
    prompt_hash:        str = ""     # both system prompts as sent (with the run's parameters)
    policy_hash:        str = ""     # policies/energy + the run's values (agent/energy_policy/spec.py)
    rejected_rules:     dict = field(default_factory=dict)   # rejected cell -> rule id
    planner_format:     str = ""     # json_schema | text: how the reply was asked for (agent/llm_call.py)
    validator_format:   str = ""     # json_schema | text | code (a code validator's decide())
    # the agentic layer (plan step 7)
    mode:               str = ""     # llm (before step 7) | solver (normal step, no LLM) | agent (an exception)
    exceptions:         dict = field(default_factory=dict)   # exception rule id -> its text
    agent:              dict = field(default_factory=dict)   # tool calls, escalation, turns
    trace:              dict = field(default_factory=dict)   # agent/trace.py: trace id and spans
    subagents:          dict = field(default_factory=dict)   # explainer line, investigation (agent/subagents)
    intents:            dict = field(default_factory=dict)   # intent id -> met | at_risk | missed ... (plan step 8)
    # governance (plan step 9, agent/governance.py): what was not applied and why
    recommended_actions: list = field(default_factory=list)  # approved by the loop, not applied (recommend, paused)
    governance:         dict = field(default_factory=dict)   # levels in play, approval request and outcome, overrides
    # live data (plan step 10, tools/sources.py): what each live source returned, when, how old
    sources:            dict = field(default_factory=dict)
    # scale (plan step 12, agent/coordination.py): the coordinator's plan for this step (budget, locks)
    coordination:       dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        """JSON-safe log row. Keys are read by the analysis notebook and
        reward.py, so renaming one breaks downstream scoring."""
        return {
            "iteration":            self.iteration,
            "timestamp":            str(self.timestamp),
            "tools_used":           self.tools_used,
            "tool_blocks":          self.tool_context.get("tool_blocks", {}),
            "pricing_tier":         (self.tool_context.get("tool_blocks") or {}).get("pricing_tier", ""),
            "n_proposed":           len(self.proposed_actions),
            "n_approved":           len(self.approved_actions),
            "n_rejected":           len(self.rejected_actions),
            "proposed_actions":     self.proposed_actions,
            "approved_actions":     self.approved_actions,
            "rejected_actions":     self.rejected_actions,
            "planner_raw":          self.planner_raw,      # the replies, so parsing can be audited
            "validator_raw":        self.validator_raw,    # (eval/audit_parsing.py)
            "tool_context_text":    self.tool_context_text,  # the messages between the agents,
            "sim1_summary":         self.sim1_summary,       # for the dashboard's flow view
            "sim2_summary":         self.sim2_summary,
            "planner_elapsed_s":    round(self.planner_elapsed_s,  2),
            "validator_elapsed_s":  round(self.validator_elapsed_s, 2),
            "total_elapsed_s":      round(self.total_elapsed_s,    2),
            "pre_kpis":             self.pre_kpis,
            "post_kpis":            self.post_kpis,
            "planner_status":       self.planner_status,
            "validator_status":     self.validator_status,
            "degraded_mode":        self.degraded_mode,
            "safety_events":        self.safety_events,
            "planner_prompt":       self.planner_prompt,
            "validator_prompt":     self.validator_prompt,
            "prompt_hash":          self.prompt_hash,
            "policy_hash":          self.policy_hash,
            "rejected_rules":       {str(c): r for c, r in self.rejected_rules.items()},
            "planner_format":       self.planner_format,
            "validator_format":     self.validator_format,
            "fallback_mode":        self.fallback_mode,
            **({"ops": self.ops} if self.ops else {}),
            **({"mode": self.mode} if self.mode else {}),
            **({"exceptions": self.exceptions} if self.exceptions else {}),
            **({"agent": self.agent} if self.agent else {}),
            **({"trace": self.trace} if self.trace else {}),
            **({"intents": self.intents} if self.intents else {}),
            **({"recommended_actions": self.recommended_actions} if self.recommended_actions else {}),
            **({"governance": self.governance} if self.governance else {}),
            **({"sources": self.sources} if self.sources else {}),
            **({"coordination": self.coordination} if self.coordination else {}),
            **(self.subagents or {}),
        }


# ── Harness ───────────────────────────────────────────────────────────────────

def _intent_report(intents, timestamp, kpis: dict, saved_kwh: float, intent_mbps: float) -> dict:
    """The step's intent report (agent/intent.step_report), logged under `intents`: each intent met, at risk,
    missed or inactive.
    """
    from agent.intent import step_report
    return step_report(intents, timestamp, kpis, saved_kwh, intent_mbps)


def scope_qos_wakes(cands: list[int] | None, kpi_cells: dict[int, dict] | None,
                    intent_mbps: float) -> list[int] | None:
    """The reactive QoS wake candidates ($per_cell, plan step 6): all of them when the shortfall is
    network-wide (the median sector's users under intent) or the backend reports no users per sector;
    else only the cells whose own sector's users are under intent."""
    if not cands or not kpi_cells:
        return cands
    measured = {c: float(k["avg_qos"]) for c, k in kpi_cells.items() if k and k.get("ue_reports")}
    if not measured:
        return cands
    vals = sorted(measured.values())
    mid = len(vals) // 2
    median = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2
    if median < intent_mbps:
        return cands
    return [c for c in cands if measured.get(c, intent_mbps) < intent_mbps]


class AgentHarness:
    """The dual-LLM closed loop for one experiment run.

    One instance per run; it keeps the history of every iteration. The
    caller (an experiment runner or a test) owns the network state and the
    simulator: the harness only decides, tests and applies via the two
    SimFn callbacks.
    """
    def __init__(
        self,
        llm: ChatOpenAI,
        sim_test_fn: SimFn,
        sim_apply_fn: SimFn,
        operator_intent: str,
        enabled_tools: frozenset[str] = ALL_TOOLS,
        planner_system_prompt: str | None = None,
        validator_llm: ChatOpenAI | None = None,
        policy: Policy | None = None,
        bindings: dict[str, dict] | None = None,
        ops: OpsConfig | None = None,
        safety: SafetyConfig | None = None,
        agents: frozenset[str] | set[str] = frozenset(),
        intents: "IntentSet | None" = None,
        governance=None,
        sources: dict | None = None,
        memory: dict | None = None,
    ):
        """Wire the loop together.

        llm / validator_llm: Planner and Validator models (the Validator
        reuses the Planner's model when None).
        sim_test_fn: Sim 1, must not change network state.
        sim_apply_fn: Sim 2, commits the approved actions.
        operator_intent: e.g. "5 Mbps"; its first token is parsed as the
        throughput floor used by the throughput guard.
        enabled_tools: the ablation knob (subset of ALL_TOOLS).
        planner_system_prompt: None uses planner.SYSTEM_PROMPT; the
        digital-twin baseline passes BLUEPRINT_SYSTEM_PROMPT.
        policy: thresholds from policies/*.yaml (None = defaults).
        bindings: role-bound datasets chosen by discovery (agent/roles.py).
        ops: the operations layer's config (agent/ops.py); None runs the
        loop without it.
        safety: how LLM failures are handled (agent/safety.py); None is
        fail-closed with the default breaker.
        agents: the sub-agents switched on (agent/subagents: "explainer",
        "investigator"); the policy author runs offline.
        intents: the operator's structured intents (agent/intent.py, plan step 8). The network floor is
        operator_intent (the runner sets it from the file); the scoped floors become sector overrides
        of $sector_floor_mbps and the ops layer's floors, which need the per-cell policy, so they switch
        it on; every step is reported against each intent (the log's "intents").
        governance: an agent/governance.Governance (plan step 9): autonomy levels, approvals, operator
        overrides and the audit log, applied between the Validator and Sim 2; None applies what is approved.
        sources: {tool: tools/sources.DataSource}, the live feeds that replace a tool's synthetic file (plan
        step 10); what they return is logged per step as `sources`.
        memory: the record the run read from the memory store when it started (agent/memory.py, plan step
        11): the sectors' past days, for the rules (cell.past_*), the ops layer and the agent's get_history.
        """
        self.llm                    = llm
        self.validator_llm          = validator_llm or llm
        self.sim_test_fn            = sim_test_fn
        self.sim_apply_fn           = sim_apply_fn
        self.operator_intent        = operator_intent
        self.enabled_tools          = enabled_tools
        self.planner_system_prompt  = planner_system_prompt
        self.policy                 = for_backend(policy)   # + oCUDU's coverage-cell ratio
        self.intents                = intents
        self.gov                    = governance
        self.sources                = dict(sources or {})
        self.memory                 = memory
        # scale (plan step 12, agent/coordination.py): {cell_id: who holds it}, set by the coordinator each step
        self.coord_locks: dict[int, str] = {}
        # plan step 13: attributes of every step's root span in the exported trace (agent/otlp.py), e.g. the run
        self.trace_attrs: dict = {}
        if intents is not None and intents.scoped() and not self.policy.per_cell:
            self.policy = replace(self.policy, per_cell=True)     # sector floors are per-cell rules
        if memory is not None and not self.policy.memory:
            self.policy = replace(self.policy, memory=True)       # a store: its rules read the past days
        self._intents_applied       = False
        self._saved_kwh             = 0.0       # the ops layer's saving so far, for the energy intents
        self.bindings               = bindings or {}
        self.history: list[IterationResult] = []
        self.ops = OpsLayer(ops, float(operator_intent.split()[0])) if ops else None
        self.safety                 = safety or SafetyConfig()
        self.breaker                = CircuitBreaker(self.safety)
        # The policy folder (policies/energy) with this run's values, and the
        # system prompts rendered with them (agent/prompts)
        self.spec                   = default_spec()
        self.params                 = params_for(self.policy, ops, self.spec)
        # The per-cell forecast ($per_cell, plan step 6): one per run, it tracks its own error.
        # The agentic layer ($agentic) reads its confidence (the exception x.forecast_miss).
        self.cell_forecaster = None
        if self.params.get("per_cell") or self.params.get("agentic"):
            from tools.traffic_prediction import CellForecaster
            self.cell_forecaster = CellForecaster(band=float(self.params["forecast_band"]),
                                                  tol=float(self.params["forecast_tol"]),
                                                  window=int(self.params["forecast_window"]))
        # With the capacity levers on ($multi_lever), the lever prompts (planner.v3, validator.v2)
        levers_on = bool(self.params.get("multi_lever"))
        if planner_system_prompt is None:
            self.planner_prompt_id = "planner.v3" if levers_on else "planner.v2"
            self.planner_text = render(self.planner_prompt_id, self.params)
        else:
            self.planner_prompt_id, self.planner_text = prompt_id(planner_system_prompt), planner_system_prompt
        self.validator_prompt_id    = "validator.v2" if levers_on else "validator.v1"
        self.validator_text         = render(self.validator_prompt_id, self.params)
        # The replies the prompts ask for (agent/replies.py), enforced where the endpoint can
        self.planner_reply          = None if self.planner_prompt_id == "custom" else reply_of(self.planner_prompt_id)
        self.validator_reply        = reply_of(self.validator_prompt_id)
        # The agentic layer (plan step 7): the solver and a code validator on normal steps, the Planner
        # agent (planner.v4, with tools) and the LLM Validator on the steps an exception rule holds
        self.agentic                = bool(self.params.get("agentic"))
        self.code_validator         = CodeValidator()
        self.agent_text             = render("planner.v4", self.params) if self.agentic else ""
        self.agents                 = frozenset(agents or ())
        self._rolled_back: set[int] = set()     # every cell rolled back so far in this run
        self._precheck_last         = 0         # actions the ops pre-check rejected at the last step
        self._alarms_asleep: set[int] = set()   # sleeping cells with an alarm at the last step
        self.prompt_hash            = prompt_hash(self.planner_text + "\n\n" + self.validator_text
                                                  + ("\n\n" + self.agent_text if self.agentic else ""))
        self.policy_hash            = self.spec.hash({"params": self.params, "policy": self.policy.name,
                                                      "ops": asdict(ops) if ops else None,
                                                      **({"intents": intents.to_dict()["intents"]}
                                                         if intents is not None else {})})

    def run_iteration(self, iteration: int, timestamp: pd.Timestamp, *args, **kwargs) -> IterationResult:
        """One decision cycle (_step, its arguments below), inside a trace of its own (agent/trace.py):
        one trace id across the tools, the solver, the LLM calls and the Sims, logged with the step."""
        with step_trace(iteration) as tr:
            result = self._step(iteration, timestamp, *args, **kwargs)
        result.trace = tr.as_dict()
        if self.gov is not None:
            self.gov.end_step(result.to_dict())
        from agent import otlp               # plan step 13: to an OpenTelemetry collector, when one is set
        otlp.export(result.trace, {**self.trace_attrs, "timestamp": str(timestamp), "mode": result.mode or None,
                                   "planner_status": result.planner_status, "approved": len(result.approved_actions),
                                   "rejected": len(result.rejected_actions), "policy_hash": self.policy_hash,
                                   "prompt_hash": self.prompt_hash})
        return result

    def _step(
        self,
        iteration: int,
        timestamp: pd.Timestamp,
        kpi_summary: str,
        cell_ids: list[int],
        current_utilization: dict[int, float],
        static_sleep_candidates:  list[int] | None = None,
        static_wake_candidates:   list[int] | None = None,
        sleeping_cell_ids:        list[int] | None = None,
        current_throughput_mbps:  float | None = None,
        pre_kpis:                 dict | None = None,
    ) -> IterationResult:
        """Run one decision cycle and append its result to self.history.

        kpi_summary is the per-cell text table the Planner reads;
        current_utilization ({cell_id: N1_PRB %}) feeds the interference
        model and the PRB gate. static_sleep/wake_candidates are the
        blueprint PRB-rule answers, used only as fallbacks when the Planner
        returns nothing (they matter for the digital-twin baseline, which
        has no tool guidance). current_throughput_mbps drives the
        throughput guard; pre_kpis is only copied into the log.

        Side effects: up to two simulator calls (Sim 1, Sim 2) and up to two
        LLM calls. Returns the IterationResult; post_kpis is the Sim 2 KPI
        dict, or {} when nothing was approved.

        With $agentic on (plan step 7) a step where no exception rule holds
        makes no LLM call: the solver's plan, a code validator. A step where
        one holds goes to the Planner agent (more LLM calls, one per tool
        turn; the agent's simulate tool calls Sim 1) and the LLM Validator.
        """
        t_start = time.time()

        intent_mbps = float(self.operator_intent.split()[0])

        # Structured intents (plan step 8): the scoped floors become sector overrides once the sector names
        # are known, and the ops layer's floors for this hour
        if self.intents is not None and pre_kpis and pre_kpis.get("per_site"):
            from agent.intent import floors_at, overrides as intent_overrides
            keys = sorted(pre_kpis["per_site"])
            if not self._intents_applied:
                self.spec = replace(self.spec, overrides=[*self.spec.overrides,
                                                          *intent_overrides(self.intents, keys)])
                self._intents_applied = True
            if self.ops:
                ts = pd.Timestamp(timestamp)
                self.ops.floor_groups = floors_at(self.intents, ts.hour + ts.minute / 60, keys)

        # Ops layer: verify the new measurement (rollbacks) before deciding
        if self.ops:
            self.ops.begin_step(iteration, timestamp, pre_kpis, sleeping_cell_ids or [])
        # Governance: the operator's new events (decisions, pins, pause, safe mode) into the audit log
        if self.gov is not None:
            self.gov.begin_step(iteration, self.ops)
        n12 = kpi_cells = names = None
        if pre_kpis and pre_kpis.get("per_site"):
            kpi_cells = {j: v for j, (_, v) in enumerate(sorted(pre_kpis["per_site"].items()))}
            names = dict(enumerate(sorted(pre_kpis["per_site"])))     # sector names, for the overrides
            n12 = {j: v["n12_prb"] for j, v in kpi_cells.items()}
            # a cell a capacity lever cut: its load as a share of the full carrier (inputs.yaml n1.prb)
            current_utilization = full_carrier_load(current_utilization, kpi_cells)
        if self.cell_forecaster is not None:
            self.cell_forecaster.observe(timestamp, (pre_kpis or {}).get("ue_reports"))
        if self.params.get("per_cell"):
            # The reactive QoS wakes, scoped ($per_cell): when the shortfall is local (the median
            # sector meets the intent), only the sleeping cells of the slow sectors
            static_wake_candidates = scope_qos_wakes(static_wake_candidates, kpi_cells, intent_mbps)

        # The harness's record of the run so far, for the exception rules ($agentic): this step's
        # rollbacks, the cells rolled back before, the last step's pre-check, the forecast's tracking
        record, subagents = None, {}
        if self.agentic:
            rolled = set(self.ops.rollback) if self.ops else set()
            repeat = sorted(rolled & self._rolled_back)
            self._rolled_back |= rolled
            record = {"rollbacks": len(rolled), "repeat_rollbacks": len(repeat),
                      "precheck_rejected": self._precheck_last,
                      "forecast_confident": self.cell_forecaster.confident if self.cell_forecaster else None,
                      "alarms_asleep": set(self._alarms_asleep)}
            if repeat and "investigator" in self.agents:
                from agent.subagents.investigator import investigate
                with span("subagent.investigator", cells=len(repeat)):
                    subagents["investigation"] = investigate(repeat, self.history, self.ops, names or {},
                                                             iteration, intent_mbps)

        # Step 1 — assemble tool context
        with span("assemble"):
            tool_ctx, tool_block = assemble(
                timestamp=timestamp,
                cell_ids=cell_ids,
                current_utilization=current_utilization,
                enabled_tools=self.enabled_tools,
                sleeping_cell_ids=sleeping_cell_ids,
                current_throughput_mbps=current_throughput_mbps,
                intent_mbps=intent_mbps,
                policy=self.policy,
                bindings=self.bindings,
                ops=self.ops,
                n12_prb=n12,
                kpi_cells=kpi_cells,
                forecaster=self.cell_forecaster,
                names=names,
                harness=record,
                spec=self.spec,
                sources=self.sources,
                memory=self.memory,
            )

        # Step 2 — planner proposes actions (unless the circuit breaker is open). With $agentic on: the
        # solver on a normal step (no LLM, so an open breaker does not stop it), the agent on an exception.
        exceptions = tool_ctx.get("exceptions") or {}
        if self.agentic:
            self._alarms_asleep = alarmed_asleep(tool_ctx.get("alarm_fault") or {}, sleeping_cell_ids or [])
        mode = ("agent" if exceptions else "solver") if self.agentic else "llm"
        degraded = self.breaker.degraded(iteration) and mode != "solver"
        planner_info: dict = {}
        agent_info: dict = {}
        if degraded:
            proposed, t_plan, planner_status = [], 0.0, "skipped"
            planner_raw = (f"[degraded-mode] circuit breaker open until step {self.breaker.open_until}: "
                           f"Planner not asked, no new sleeps")
        elif mode == "solver":
            proposed, t_plan, planner_status = [], 0.0, "solver"
            planner_raw = "[solver] normal step: no exception rule holds, no LLM call"
        elif mode == "agent":
            tools = AgentTools(state=tool_ctx["policy_state"], ctx=tool_ctx,
                               menu=Menu.build(self.spec.active(self.params), tool_ctx, cell_ids,
                                               sleeping_cell_ids, static_wake_candidates or ()),
                               sim_test=self.sim_test_fn, history=self.history, names=names or {},
                               intent_mbps=intent_mbps, ops=self.ops, forecaster=self.cell_forecaster,
                               memory=self.memory)
            message = (f"{tool_block}\n\n### Current Network KPIs\n{kpi_summary}\n\n"
                       f"### Operator Intent\n{self.operator_intent}\n\n"
                       f"### The solver's plan\n{solver_plan_text(tool_ctx)}\n\n"
                       f"Reply with one JSON object.")
            with span("agent", exceptions=sorted(exceptions)):
                proposed, planner_raw, t_plan, planner_status, agent_info = run_agent(
                    self.llm, tools, system_prompt=self.agent_text, user_message=message,
                    max_calls=int(self.params["agent_max_tool_calls"]))
            planner_info["format"] = agent_info.get("format", "")
        else:
            with span("planner"):
                proposed, planner_raw, t_plan = plan(
                    kpi_summary=kpi_summary,
                    operator_intent=self.operator_intent,
                    tool_context_block=tool_block,
                    llm=self.llm,
                    sleep_candidates=tool_ctx.get("sleep_candidates"),
                    system_prompt=self.planner_text,
                    reply=self.planner_reply,
                    info=planner_info,
                )
            planner_status = status_of(planner_raw, read_actions)
        llm_reply = planner_raw   # kept in the log even when a fallback replaces the actions
        # Fail closed: a Planner with no usable answer means no new sleeps this
        # step; the harness's own wakes below still go (agent/safety.py)
        planner_failed = self.safety.fail_closed and (degraded or planner_status in FAILED)
        if planner_failed and not degraded:
            proposed = []
            planner_raw = (f"[safe-mode] Planner reply {planner_status}: no new sleeps, harness wakes only"
                           f"{_reply_note(llm_reply)}")
        # The agent escalated to the NOC, or held: like fail-closed, no new sleeps or cuts, the harness's wakes go
        escalated = planner_status == "escalated"
        hold = planner_failed or escalated or planner_status == "held"
        if escalated or planner_status == "held":
            why = agent_info.get("escalate") or agent_info.get("hold")
            planner_raw += f"\n[{planner_status}] {why}: no new sleeps or cuts, harness wakes only"

        # The menu (agent/energy_policy/actions.py): an action must be on it, or
        # it is rejected in code. Off the menu: an unknown cell, lever or state;
        # an action that changes nothing (sleeping a sleeping cell; such no-ops
        # inflated n_proposed and confused the Validator); a second action for a
        # cell; and, when the context has the pre-computed guidance, a sleep
        # outside the SLEEP list (gr.only_candidates: the list already accounts
        # for faults, surges, interference, pricing, maintenance and the
        # throughput guard). The actions kept get the rule ids behind them.
        menu = Menu.build(self.spec.active(params_for(self.policy, spec=self.spec)), tool_ctx, cell_ids,
                          sleeping_cell_ids, static_wake_candidates or ())
        rule_rejected: list[dict] = []
        if proposed:
            proposed, rule_rejected = menu.screen(proposed)
        planner_answered = bool(proposed)   # the Planner's own actions survived the menu

        def harness(action: str, cid: int, reason: str) -> dict:
            """An action the harness adds, with the rule ids behind it."""
            a = make(action, cid, reason)
            a["rule_ids"] = menu.rule_ids(a)
            return a

        # Fallback: if the LLM proposes nothing but candidates are available
        # (from tool pre-analysis for full_harness, or from static PRB rules for
        # baseline_digital_twin), use those directly.
        fallback_candidates = tool_ctx.get("sleep_candidates") or static_sleep_candidates
        if not proposed and fallback_candidates and not hold:
            candidates = fallback_candidates
            source = "tool analysis" if tool_ctx.get("sleep_candidates") else "blueprint PRB rule: N1_PRB < 12%"
            proposed = [harness("sleep", cid, source) for cid in candidates]
            planner_raw = ((f"[solver] no LLM call; using {len(proposed)} candidates: {candidates}"
                            if mode == "solver" else
                            f"[fallback] LLM returned []; using {len(proposed)} candidates: {candidates}")
                           + ("" if mode == "solver" else _reply_note(llm_reply)))

        # Wake fallback: tool-derived surge warning takes priority over reactive
        # QoS-based wake, since it acts before throughput has already dropped.
        if not proposed:
            tool_wake = tool_ctx.get("wake_candidates") or []
            reactive_wake = static_wake_candidates or []
            wake_source = tool_wake or reactive_wake
            if wake_source:
                reason = (
                    "surge imminent: proactive capacity restore"
                    if tool_wake else "QoS below intent: restoring capacity"
                )
                proposed = [harness("wake", cid, reason) for cid in wake_source]
                cause = (f"safe mode, Planner {planner_status}" if planner_failed else
                         planner_status if hold else "solver" if mode == "solver" else "LLM returned []")
                planner_raw = (
                    f"[{'surge' if tool_wake else 'qos'}-wake-fallback] {cause}; "
                    f"waking {len(proposed)} cells: {wake_source}{_reply_note(llm_reply)}"
                )

        # Wakes the harness asks for are added when the Planner's own answer left
        # them out: waking only adds capacity, so this never makes a step riskier
        if planner_answered:
            have_wake = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            surge_wake = tool_ctx.get("wake_candidates") or []
            qos_wake = [] if any(a["action"] == "sleep" for a in proposed) else (static_wake_candidates or [])
            for cids, reason in ((surge_wake, "surge imminent: proactive capacity restore"),
                                 (qos_wake, "QoS below intent: restoring capacity")):
                for cid in cids:
                    if cid not in have_wake:
                        proposed.append(harness("wake", cid, reason))
                        have_wake.add(cid)

        # Capacity levers (plan step 5, $multi_lever): the restores the rules ask for always go (they
        # only add capacity), like the harness's wakes; the solver's cuts go when the Planner gave no
        # answer of its own (the stand-in, or an empty reply), as the sleep candidates do.
        levers = tool_ctx.get("levers")
        if levers and levers.get("plan"):
            have = {(a["cell_id"], a["lever"]) for a in proposed}
            switched = {a["cell_id"] for a in proposed if a["action"] in ("sleep", "wake")}
            restoring = set(levers.get("restoring") or [])
            add = [dict(a) for a in levers["plan"]
                   if (a["cell_id"], a["lever"]) not in have and a["cell_id"] not in switched
                   and (a["cell_id"] in restoring or (not planner_answered and not hold))]
            for a in add:
                why = menu.why_not(a)
                if why:
                    rule_rejected.append(rejected_action(a, *why))
                else:
                    proposed.append(a)
            if add:
                proposed, more = menu.screen_levers(proposed)
                rule_rejected += more
                if not planner_answered and not hold and any(a.get("reduce") for a in add):
                    plan_keys = tool_ctx.get("tool_blocks", {}).get("lever_plan", {})
                    planner_raw += f"\n[lever-plan] harness applies the solver's capacity plan: {plan_keys}"

        # Certified-blocker rule: enforced here, before Sim 1 and the Validator,
        # so neither LLM can sleep a cell that must be on air
        role_blocked = tool_ctx.get("role_blocked") or {}
        if role_blocked:
            source = {cid: name for name, cells in role_blocked.items() for cid in cells}
            rule_rejected += [
                rejected_action(a, "gr.certified", f"certified rule: {source[a['cell_id']]} lists the cell as active")
                for a in proposed if a["action"] == "sleep" and a["cell_id"] in source
            ]
            proposed = [a for a in proposed
                        if not (a["action"] == "sleep" and a["cell_id"] in source)]
            have_wake = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            proposed += [
                harness("wake", cid, f"must be on air: {source[cid]}")
                for cid in tool_ctx.get("required_wake") or [] if cid not in have_wake
            ]

        # Ops layer: forced wakes (rollbacks, finished warm-ups), then wake
        # gating (deep warm-up, dwell on the Planner's own wakes)
        if self.ops:
            forced = tool_ctx.get("ops_forced_wake") or {}
            have_wake = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            proposed = [a for a in proposed if not (a["action"] == "sleep" and a["cell_id"] in forced)]
            proposed += [harness("wake", cid, why) for cid, why in sorted(forced.items()) if cid not in have_wake]
            harness_wakes = (set(forced) | set(tool_ctx.get("wake_candidates") or [])
                             | set(static_wake_candidates or []) | set(tool_ctx.get("required_wake") or []))
            proposed, _ = self.ops.gate_wakes(proposed, harness_wakes, set(static_wake_candidates or []))
            proposed = self.ops.gate_levers(proposed)

        # Load-shift rule: the SLEEP list was checked as a whole, but the Planner
        # may pick a subset or a different mix, so check the sleeps actually
        # proposed together (in the Planner's order), on top of the cells that
        # stay asleep. Enforced in code, like the guidance rule.
        if "interference" in tool_ctx and any(a["action"] == "sleep" for a in proposed):
            policy = self.policy
            woken = {a["cell_id"] for a in proposed if a["action"] == "wake"}
            _, dropped = interference_joint_check(
                [a["cell_id"] for a in proposed if a["action"] == "sleep"],
                current_utilization, policy.overload_threshold_pct,
                already_sleeping=set(sleeping_cell_ids or []) - woken, coverage_prb=n12,
                coverage_ratio=policy.coverage_capacity_ratio)
            sleeps = {a["cell_id"]: a for a in proposed if a["action"] == "sleep"}
            rule_rejected += [rejected_action(sleeps[c], "gr.load_shift_set", f"load-shift rule: {why}")
                              for c, why in dropped.items()]
            proposed = [a for a in proposed if not (a["action"] == "sleep" and a["cell_id"] in dropped)]

        # Step 3 — simulate proposed actions (Sim 1)
        sim1_kpis: dict = {}
        if proposed:
            with span("sim1", actions=len(proposed)):
                sim1_summary, sim1_kpis = self.sim_test_fn(proposed)
        else:
            sim1_summary = "No actions proposed — simulation skipped."

        # Ops layer: pre-check each sleep's sector on the Sim 1 prediction;
        # if one is rejected, test the rest again so the Validator sees them
        self._precheck_last = 0
        if self.ops and proposed:
            proposed, pre_rejected = self.ops.precheck(proposed, sim1_kpis)
            self._precheck_last = len(pre_rejected)
            if pre_rejected:
                rule_rejected += [rejected_action(r, "verify.precheck", r["reason"]) for r in pre_rejected]
                if proposed:
                    with span("sim1", actions=len(proposed), after="precheck"):
                        sim1_summary, sim1_kpis = self.sim_test_fn(proposed)
                else:
                    sim1_summary = "All proposed actions failed the verification pre-check — simulation skipped."

        # Step 4 — validator approves / rejects (not asked in degraded mode)
        validator_info: dict = {}
        if degraded:
            validator_approved, rejected, t_val, validator_status = [], [], 0.0, "skipped"
            validator_raw = "[degraded-mode] Validator not asked"
        else:
            with span("validator", code=mode == "solver"):
                validator_approved, rejected, validator_raw, t_val = validate(
                    proposed_actions=proposed,
                    sim_result_summary=sim1_summary,
                    operator_intent=self.operator_intent,
                    tool_context_block=tool_block,
                    llm=self.code_validator if mode == "solver" else self.validator_llm,
                    system_prompt=self.validator_text,
                    sim_kpis=sim1_kpis,
                    reply=self.validator_reply,
                    info=validator_info,
                )
            validator_status = status_of(validator_raw, read_decision) if proposed else "skipped"
        # Fail closed: no usable Validator answer rejects every sleep and every capacity cut (wakes
        # and restores stay approved)
        sleeps = {a["cell_id"]: a for a in proposed if a["action"] == "sleep"}
        cuts: dict[int, list[dict]] = {}
        for a in proposed:
            if a["action"] == "set" and a.get("reduce"):
                cuts.setdefault(a["cell_id"], []).append(a)
        if self.safety.fail_closed and (degraded or validator_status in FAILED):
            why = "degraded mode" if degraded else validator_status
            rejected = [rejected_action(a, "gr.fail_closed", f"validator_unavailable: {why}")
                        for a in [*sleeps.values(), *(x for acts in cuts.values() for x in acts)]]
        else:
            # The Validator's rejections of proposed sleeps and cuts, as those actions; a
            # rejection of an action nobody proposed (or of a wake) changes nothing
            vetoed: dict[int, list[dict]] = {}
            for r in rejected:
                kind = r.get("action") if isinstance(r, dict) else None
                c = as_cell_id(r.get("cell_id")) if kind in ("sleep", "set") else None
                if c is None or c in vetoed:
                    continue
                if kind == "sleep" and c in sleeps:
                    vetoed[c] = [rejected_action(sleeps[c], "gr.validator_veto", str(r.get("reason") or ""))]
                elif kind == "set" and c in cuts:
                    vetoed[c] = [rejected_action(a, "gr.validator_veto", str(r.get("reason") or ""))
                                 for a in cuts[c]]
            rejected = [x for acts in vetoed.values() for x in acts]
        # Veto-only semantics: approved = proposed minus explicitly rejected.
        # This is robust against the model omitting safe actions from "approved".
        #
        # Wake actions are monotonically safe — restoring a sleeping cell can
        # only add capacity, never reduce throughput. Restricting the validator's
        # veto to sleep proposals prevents false rejections during capacity-
        # constrained periods (e.g. Evening Peak) where Sim 1 shows sub-intent
        # throughput regardless of whether cells are woken or not.
        rejected_ids = {r["cell_id"] for r in rejected}
        approved = [a for a in proposed if a["cell_id"] not in rejected_ids]
        rejected = rule_rejected + rejected

        # Governance (plan step 9): the autonomy level of each action's sector, the blast radius and the
        # operator's overrides decide what is applied now, what waits for (or failed to get) approval and
        # what is only recommended
        # Coordination (plan step 12): another automation function holds a conflicting lock on the sector
        if self.coord_locks:
            keep = []
            for a in approved:
                who = self.coord_locks.get(a["cell_id"])
                if who and (a["action"] == "sleep" or (a["action"] == "set" and a.get("reduce"))):
                    rejected.append(rejected_action(a, "coord.locked", f"locked by {who}"))
                else:
                    keep.append(a)
            approved = keep

        recommended: list[dict] = []
        gov_info: dict = {}
        if self.gov is not None:
            g = self.gov.gate(iteration, timestamp, approved, names or {}, sleeping_cell_ids or [], self.ops,
                              make_wake=lambda c, why: harness("wake", c, why))
            approved, recommended, gov_info = g.apply, g.recommended, g.info
            rejected += [rejected_action(a, rule, why) for a, rule, why in g.refused]
        rule_of = {r["cell_id"]: r["rejected_by"] for r in rejected}   # rejected cell -> rule id

        # Step 5 — apply approved actions (Sim 2)
        if approved:
            with span("sim2", actions=len(approved)):
                sim2_summary, post_kpis = self.sim_apply_fn(approved)
        else:
            sim2_summary = "No actions approved — nothing applied."
            post_kpis    = {}

        ops_record: dict = {}
        if self.ops:
            state = post_kpis or pre_kpis or {}
            price = energy_pricing_query(timestamp)["current_price_per_kwh"]
            ops_record = self.ops.end_step(approved, state, price)
            self._saved_kwh += float((ops_record.get("energy") or {}).get("saved_kwh") or 0.0)

        result = IterationResult(
            iteration=iteration,
            timestamp=timestamp,
            tools_used=list(self.enabled_tools),
            tool_context=tool_ctx,
            proposed_actions=proposed,
            approved_actions=approved,
            rejected_actions=rejected,
            sim1_summary=sim1_summary,
            sim2_summary=sim2_summary,
            planner_raw=planner_raw,
            validator_raw=validator_raw,
            planner_elapsed_s=t_plan,
            validator_elapsed_s=t_val,
            total_elapsed_s=time.time() - t_start,
            pre_kpis=pre_kpis or {},
            post_kpis=post_kpis,
            tool_context_text=tool_block,
            ops=ops_record,
            planner_status=planner_status,
            validator_status=validator_status,
            degraded_mode=degraded,
            safety_events=self.breaker.record(iteration, [planner_status, validator_status]),
            planner_prompt=self.planner_prompt_id,
            fallback_mode=self.safety.fallback,
            validator_prompt=self.validator_prompt_id,
            prompt_hash=self.prompt_hash,
            policy_hash=self.policy_hash,
            rejected_rules=rule_of,
            planner_format=planner_info.get("format", ""),
            validator_format=validator_info.get("format", ""),
            mode=mode if self.agentic else "",
            exceptions=dict(exceptions),
            agent=({"status": planner_status, "turns": agent_info.get("turns", 0),
                    "tool_calls": agent_info.get("tool_calls", []),
                    **{k: agent_info[k] for k in ("escalate", "hold") if agent_info.get(k)}}
                   if mode == "agent" else {}),
            subagents=subagents,
            intents=(_intent_report(self.intents, timestamp, post_kpis or pre_kpis or {}, self._saved_kwh,
                                    intent_mbps) if self.intents is not None else {}),
            recommended_actions=recommended,
            governance=gov_info,
            sources=tool_ctx.get("sources") or {},
            coordination=self._coordination(rejected),
        )
        if "explainer" in self.agents:
            from agent.subagents.explainer import explain_step
            result.subagents["explanation"] = explain_step(result.to_dict(), self.spec)
        self.history.append(result)
        return result

    def _coordination(self, rejected: list[dict]) -> dict:
        """The coordinator's plan this step and what it held (plan step 12); {} without a coordinator."""
        budget = self.ops.step_budget if self.ops else None
        if budget is None and not self.coord_locks:
            return {}
        held = ((self.ops.shaped.held_rule if self.ops and self.ops.shaped else {}) or {})
        return {"budget": budget,
                "held_by_budget": sorted(c for c, rid in held.items() if rid == "coord.budget"),
                "locked": {str(c): who for c, who in sorted(self.coord_locks.items())},
                "refused_locked": sorted(r["cell_id"] for r in rejected if r.get("rejected_by") == "coord.locked")}

    def summary(self) -> list[dict]:
        """All iterations as log rows; the runners dump this to iterations.jsonl."""
        return [r.to_dict() for r in self.history]
