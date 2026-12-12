"""
The Planner agent (plan step 7): called on the steps where an exception rule of policies/energy/rules.yaml
holds ($agentic). On every other step the solver's plan applies without an LLM call.

    actions, raw, elapsed, info = run_agent(llm, tools, system_prompt=..., user_message=..., max_calls=4)

The agent reads the step's guidance, the exceptions and the solver's plan, and may call tools before it
answers:

  get_cell_state(cell_id)   the cell's inputs this step (policies/energy/inputs.yaml), its sector and the
                            rules that acted on it
  get_options(cell_id)      what the menu allows the cell (sleep, wake, the lever options with their saving)
                            and the solver's pick
  simulate(actions)         Sim 1 on a candidate plan (it does not change the network): throughput, the
                            slowest sector, and the actions the menu refuses
  get_forecast(cell_id)     the network forecast and the cell's own, with the forecast's recent error
  get_history(cell_id)      the cell's last steps: what was done to it, what was refused and by which rule,
                            rollbacks, its sector's throughput; with a memory store, its past days too
                            (rollbacks by time of day, late wakes, pre-check refusals, breaches)
  get_neighbours(cell_id)   the cells on the same site and the coverage cell's load
  escalate(reason)          hand the step to the NOC: no new sleeps or cuts, the harness's wakes still go
  hold(reason)              no new sleeps or cuts this step, the harness's wakes still go; no NOC page
  answer(actions, reason)   the plan; [] follows the solver

The protocol is plain JSON, one object per turn (agent/replies.py "planner.agent"), so it works on any
endpoint, with or without native tool calling: {"tool": <name>, "cell_id": <int>, "actions": [...],
"reason": <str>}; fields a tool does not use are 0, [] or "". Each turn is one fresh request: the step's
message with the calls made so far and their results appended ("### Your tool calls so far"), not a
multi-turn chat, so an endpoint's chat template cannot drop or garble the history (a local vLLM Nemotron
answered empty on the second turn of a chat). After max_calls tool calls the agent is told to answer; a
further tool call is no answer, and the step fails closed (agent/safety.py).

Each tool call is a span of the step's trace (agent/trace.py); each LLM turn is one through agent/llm_call.

Role in the harness: the "decide" step on exception steps only (plan step 7). AgentHarness.run_iteration
builds AgentTools from the step's policy state, context and menu, and calls run_agent() when an exception rule
of rules.yaml holds ($agentic on); otherwise the solver decides without an LLM. The actions it answers go
through the same menu screen, Validator, governance and ops layer as the solver's, so the agent can propose
but never apply anything the policy forbids. eval/eval_agent.py scores it against the solver on the exception
fixtures.

NOTE: the tools' descriptions the LLM reads are in its prompt (agent/prompts/planner.v4.md), not in the
docstrings below; eval/gate.py checks that the prompt names every tool of TOOLS.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from agent.energy_policy.expr import Unavailable
from agent.llm_call import call
from agent.llm_json import find_json
from agent.trace import span

TOOLS = ("get_cell_state", "get_options", "simulate", "get_forecast", "get_history", "get_neighbours",
         "escalate", "hold", "answer")
HISTORY_STEPS = 8


def is_agent_reply(v: Any) -> bool:
    """A turn of the agent: {"tool": ...}; a bare action list or {"actions": [...]} is an answer."""
    if isinstance(v, dict) and isinstance(v.get("tool"), str):
        return True
    if isinstance(v, dict) and isinstance(v.get("actions"), list):
        return True
    return isinstance(v, list) and all(isinstance(a, dict) for a in v)


def read_turn(text: str | None) -> dict | None:
    """The turn as {"tool", "cell_id", "actions", "reason"}, or None when the reply has none."""
    v = find_json(text, is_agent_reply)
    if v is None:
        return None
    if isinstance(v, list):
        return {"tool": "answer", "cell_id": 0, "actions": v, "reason": ""}
    out = {"tool": str(v.get("tool") or "answer"), "cell_id": v.get("cell_id", 0),
           "actions": v.get("actions") if isinstance(v.get("actions"), list) else [],
           "reason": str(v.get("reason") or "")}
    try:
        out["cell_id"] = int(out["cell_id"])
    except (TypeError, ValueError):
        out["cell_id"] = -1
    return out


@dataclass
class AgentTools:
    """What the tools read: the step's policy state and tool context, the menu, Sim 1, the run so far."""
    state: Any                                  # agent/energy_policy/state.State
    ctx: dict                                   # agent/context.assemble's context
    menu: Any                                   # agent/energy_policy/actions.Menu
    sim_test: Callable[[list[dict]], tuple[str, dict]]
    history: list = field(default_factory=list)  # the harness's IterationResults so far
    names: dict[int, str] = field(default_factory=dict)
    intent_mbps: float = 0.0
    ops: Any = None                             # agent/ops.OpsLayer, for depth and quarantine
    forecaster: Any = None                      # tools/traffic_prediction.CellForecaster
    memory: dict | None = None                  # the sectors' past days (agent/memory.py, plan step 11)

    # ── the tools ────────────────────────────────────────────────────────────
    def get_cell_state(self, cell_id: int) -> dict:
        """Tool get_cell_state: the cell's policy inputs this step (rounded), its sector, the rules that acted
        on it, and with the ops layer its sleep depth and quarantine.
        """
        if cell_id not in self.state.cells:
            return {"error": f"no cell {cell_id}"}
        out: dict[str, Any] = {"cell_id": cell_id, "sector": self.names.get(cell_id, "")}
        for name in sorted(self.state.cells[cell_id]):
            out[name] = _round(self.state.cells[cell_id][name])
        hits = (self.ctx.get("tool_blocks") or {}).get("rule_hits") or {}
        out["rules_on_cell"] = sorted(r for r, cells in hits.items() if cell_id in (cells or []))
        if self.ops is not None:
            out["depth"] = self.ops.depth.get(cell_id, "")
            q = self.ops.quarantine.get(cell_id)
            out["quarantined_until_step"] = q[0] if q else None
        return out

    def get_options(self, cell_id: int) -> dict:
        """Tool get_options: what the menu allows the cell this step (sleep or wake, and the capacity-lever
        options with their savings), whether the solver has it on its SLEEP or WAKE list, and the solver's
        lever pick for it.
        """
        if cell_id not in self.state.cells:
            return {"error": f"no cell {cell_id}"}
        m = self.menu
        asleep = cell_id in (m.sleeping or ())
        out: dict[str, Any] = {"cell_id": cell_id, "asleep": asleep,
                               "may_sleep": (not asleep) and (m.sleep_list is None or cell_id in m.sleep_list),
                               "wake_asked_by": m.wake_rules.get(cell_id, [])}
        lv = self.ctx.get("levers")
        if lv:
            out["lever_now"] = lv["now"].get(cell_id, {})
            out["lever_options"] = lv["allowed"].get(cell_id, [])
            out["solver_pick"] = [a for a in lv.get("plan") or [] if a["cell_id"] == cell_id]
        out["in_solver_sleep_list"] = cell_id in (self.ctx.get("sleep_candidates") or [])
        out["in_solver_wake_list"] = cell_id in (self.ctx.get("wake_candidates") or [])
        return out

    def simulate(self, actions: list[dict]) -> dict:
        """Tool simulate: screen a candidate plan with the menu, then run Sim 1 on what is left (the network
        is not changed): throughput, whether it meets the intent, the three slowest sectors, and the actions
        the menu refused with their rule.
        """
        from agent.energy_policy.actions import normalize
        acts = [a for a in map(normalize, actions or []) if a is not None]
        kept, refused = self.menu.screen(acts)
        out: dict[str, Any] = {"refused_by_menu": [{"cell_id": r["cell_id"], "rule": r.get("rejected_by"),
                                                     "why": r.get("reason", "")} for r in refused]}
        if not kept:
            out["result"] = "nothing to simulate"
            return out
        summary, kpis = self.sim_test(kept)
        out["throughput_mbps"] = _round(kpis.get("avg_throughput_mbps"))
        out["meets_intent"] = (kpis.get("avg_throughput_mbps") or 0.0) >= self.intent_mbps
        per = kpis.get("per_site") or {}
        slow = sorted(((v.get("avg_qos"), k) for k, v in per.items()
                       if v.get("avg_qos") is not None and v.get("ue_reports", 1)), key=lambda t: t[0])[:3]
        out["slowest_sectors"] = [{"sector": k, "mbps": _round(q)} for q, k in slow]
        out["simulated"] = len(kept)
        return out

    def get_forecast(self, cell_id: int) -> dict:
        """Tool get_forecast: the network forecast (ratio now, next steps, surge) and the cell's own forecast
        band, with whether the forecaster is confident and its recent error.
        """
        fc = self.ctx.get("traffic_forecast") or {}
        out: dict[str, Any] = {"network": {k: fc.get(k) for k in ("current_ratio", "forecast", "surge_imminent",
                                                                     "surge_step") if k in fc}}
        cf = (self.ctx.get("cell_forecast") or {}).get(cell_id)
        if cf:
            out["cell"] = {k: cf[k] for k in ("profile", "now", "p50", "p10", "p90", "surge_step", "local")}
        if self.forecaster is not None:
            out["confident"] = self.forecaster.confident
            out["recent_error"] = _round(self.forecaster.error)
        return out

    def get_history(self, cell_id: int) -> dict:
        """Tool get_history: the cell's last HISTORY_STEPS steps (done, refused and by which rule, rolled
        back, its sector's and the network's throughput) and, with a memory store, its sector's past days.
        """
        rows = []
        sector = self.names.get(cell_id)
        for r in self.history[-HISTORY_STEPS:]:
            did = [f"{a['action']}{'/' + a['state'] if a.get('action') == 'set' else ''}"
                   for a in r.approved_actions if a.get("cell_id") == cell_id]
            refused = [a.get("rejected_by") for a in r.rejected_actions if a.get("cell_id") == cell_id]
            rb = (r.ops or {}).get("rollback") or {}
            site = ((r.pre_kpis or {}).get("per_site") or {}).get(sector) if sector else None
            rows.append({"step": r.iteration, "time": str(r.timestamp)[11:16], "done": did, "refused": refused,
                         "rolled_back": str(cell_id) in rb,
                         "sector_mbps": _round(site.get("avg_qos")) if site else None,
                         "network_mbps": _round((r.pre_kpis or {}).get("avg_throughput_mbps"))})
        out = {"cell_id": cell_id, "steps": rows}
        if self.memory is not None:              # plan step 11: the sector's last days, from the store
            past = (self.memory.get("sectors") or {}).get(sector) or {}
            out["past_days"] = {"days": self.memory.get("days", 0), **{
                k: past.get(k) for k in ("sleeps", "rollbacks", "late_wakes", "precheck", "breach_steps",
                                         "twin_err")}}
        return out

    def get_neighbours(self, cell_id: int) -> dict:
        """Tool get_neighbours: the other cells on the same site (asleep or not, their N1 PRB) and the load on
        the cell's coverage cell.
        """
        name = self.names.get(cell_id)
        if not name:
            return {"cell_id": cell_id, "error": "no sector names in this run's measurement"}
        site = name.split("/")[0]
        same = [c for c, n in sorted(self.names.items()) if n.split("/")[0] == site and c != cell_id]
        return {"cell_id": cell_id, "site": site,
                "same_site": [{"cell_id": c, "sector": self.names[c], "asleep": c in self.state.sleeping,
                               "n1_prb": _round(_get(self.state, c, "n1.prb"))} for c in same],
                "coverage_n12_prb": _round(_get(self.state, cell_id, "n12.prb"))}

    def run(self, turn: dict) -> dict:
        """Dispatch one tool turn to its method; an unknown tool returns an error the agent reads."""
        tool, c = turn["tool"], turn["cell_id"]
        if tool == "simulate":
            return self.simulate(turn["actions"])
        fn = {"get_cell_state": self.get_cell_state, "get_options": self.get_options,
              "get_forecast": self.get_forecast, "get_history": self.get_history,
              "get_neighbours": self.get_neighbours}.get(tool)
        if fn is None:
            return {"error": f"unknown tool {tool!r}; tools: {', '.join(TOOLS)}"}
        return fn(c)


def _get(state, cell, name):
    """An input of the step's state, or None when it is unavailable."""
    try:
        return state.get(cell, name)
    except Unavailable:
        return None


def _round(v):
    """A float rounded to 2 decimals for the agent to read; other values as they are."""
    return round(v, 2) if isinstance(v, float) else v


def solver_plan_text(ctx: dict) -> str:
    """The solver's plan as the agent reads it."""
    lines = [f"sleep: {ctx.get('sleep_candidates') or []}",
             f"wake: {sorted(set(ctx.get('wake_candidates') or []) | set((ctx.get('ops_forced_wake') or {})))}"]
    forced = ctx.get("ops_forced_wake") or {}
    if forced:
        lines.append("forced wakes: " + "; ".join(f"cell {c}: {why}" for c, why in sorted(forced.items())))
    lv = ctx.get("levers")
    if lv and lv.get("plan"):
        lines.append("levers: " + ", ".join(f"cell {a['cell_id']} {a['lever']}={a['state']}" for a in lv["plan"]))
    return "\n".join(lines)


def run_agent(llm, tools: AgentTools, *, system_prompt: str, user_message: str, max_calls: int = 4,
              reply: str | None = "planner.agent") -> tuple[list[dict], str, float, str, dict]:
    """The agent's step: (actions, transcript, elapsed s, status, info).

    status: ok (an answer with actions), empty (answer [], the solver's plan applies), held, escalated, or the
    failure statuses of agent/llm_call (unreadable, cut_off, timeout, error). info: "tool_calls" (the
    calls made), "escalate" (the reason, when escalated), "format", "turns"."""
    from agent.energy_policy.actions import normalize
    done: list[str] = []                 # the calls made so far, with their results
    info: dict[str, Any] = {"tool_calls": [], "escalate": None, "format": "", "turns": 0}
    transcript: list[str] = []
    t0 = time.time()
    calls = 0
    while True:
        text = user_message
        if done:
            left = max_calls - calls
            text += ("\n\n### Your tool calls so far\n" + "\n".join(done) + "\n\n"
                     + (f"{left} tool call(s) left. Reply with your next JSON object." if left else
                        'No tool calls left: reply with tool "answer", "hold" or "escalate" now.'))
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": text}]
        out = call(llm, messages, reply=reply)
        info["turns"] += 1
        info["format"] = out.format
        if out.status != "ok":
            transcript.append(f"[llm-{out.status}] {out.error}")
            return [], "\n".join(transcript), time.time() - t0, out.status, info
        transcript.append(out.content)
        turn = read_turn(out.content)
        if turn is None:
            return [], "\n".join(transcript), time.time() - t0, "cut_off" if out.cut_off else "unreadable", info
        if turn["tool"] == "answer":
            acts = [a for a in map(normalize, turn["actions"]) if a is not None]
            return acts, "\n".join(transcript), time.time() - t0, "ok" if acts else "empty", info
        if turn["tool"] == "escalate":
            info["escalate"] = turn["reason"] or "no reason given"
            return [], "\n".join(transcript), time.time() - t0, "escalated", info
        if turn["tool"] == "hold":
            info["hold"] = turn["reason"] or "no reason given"
            return [], "\n".join(transcript), time.time() - t0, "held", info
        if calls >= max_calls:
            transcript.append(f"[agent] tool budget of {max_calls} spent without an answer")
            return [], "\n".join(transcript), time.time() - t0, "unreadable", info
        calls += 1
        with span(f"tool.{turn['tool']}", cell_id=turn["cell_id"]):
            result = tools.run(turn)
        info["tool_calls"].append({"tool": turn["tool"], "cell_id": turn["cell_id"],
                                   **({"actions": len(turn["actions"])} if turn["tool"] == "simulate" else {})})
        args = (f"{len(turn['actions'])} action(s): " + json.dumps(turn["actions"]) if turn["tool"] == "simulate"
                else f"cell_id={turn['cell_id']}")
        done.append(f"{calls}. {turn['tool']}({args}) -> {json.dumps(result, default=str)}")
