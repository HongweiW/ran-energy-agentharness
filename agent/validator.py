"""
Validator Agent.

Reviews Planner actions against simulation results and tool context.
Returns approved actions, rejected actions, and a structured decision log.

Role in the blueprint: step 4 of the closed loop, the second LLM. It sees the
Sim 1 result (digital-twin test of the proposed actions) and the same tool
context as the Planner, and vetoes unsafe sleeps. AgentHarness treats its
answer as veto-only (approved = proposed minus rejected sleeps), so it can
block energy savings but never add an action. eval/eval_validator.py scores
it alone.

NOTE: the prompt is agent/prompts/validator.v1.md; the harness fills in its
{{overload_threshold_pct}} with the run's value. It quotes the Sim 1 summary
format ("avg_throughput=X.XX Mbps  sleeping=Y/Z") produced by the runners'
simulation functions; keep the two in step. The proposed actions are shown
in their shorthand (action, cell_id, reason), as they always were.

A code validator (experiments/tune_policy.RuleValidator) has a decide()
method: validate() hands it a ValidatorInput (the actions, the Sim 1 KPIs, the
intent) instead of the messages, so no code parses the prompt text. The reply
is validator.decision (agent/replies.py), enforced where the endpoint can.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from langchain_openai import ChatOpenAI

from agent.energy_policy.actions import shorthand
from agent.llm_call import call
from agent.prompts import render
from agent.replies import read_decision as _read_decision

SYSTEM_PROMPT = render("validator.v1")      # agent/prompts/validator.v1.md, default parameters

def read_decision(text: str | None) -> dict | None:
    """The decision in the LLM response, or None when it has none.

    The last JSON object with approved and rejected, after any reasoning
    (agent/llm_json.py). None means the Validator gave no readable answer;
    the harness then rejects every sleep (fails closed) instead of reading
    "no rejections" into it."""
    return _read_decision(text)


def _parse_decision(text: str) -> dict:
    """read_decision() with no answer read as empty lists: for callers that only need the lists."""
    return read_decision(text) or {"approved": [], "rejected": []}


@dataclass
class ValidatorInput:
    """What a code validator decides on: the data behind the Validator's prompt."""
    actions: list[dict]                  # the proposed actions, shorthand (action, cell_id, reason)
    sim_summary: str                     # the Sim 1 summary, as the LLM reads it
    sim_kpis: dict = field(default_factory=dict)   # the Sim 1 KPIs (avg_throughput_mbps, per_site, ...)
    intent_mbps: float = 0.0
    tool_context: str = ""


def validate(
    proposed_actions: list[dict],
    sim_result_summary: str,
    operator_intent: str,
    tool_context_block: str,
    llm: ChatOpenAI,
    system_prompt: str | None = None,
    sim_kpis: dict | None = None,
    reply: str | None = "validator.decision",
    info: dict | None = None,
) -> tuple[list[dict], list[dict], str, float]:
    """
    Ask the Validator LLM to approve or reject the proposed actions.

    Returns (approved_actions, rejected_actions, raw_response, elapsed_seconds).

    No proposals means no LLM call: returns ([], [], "[]", 0.0). An
    unreadable reply gives empty approved/rejected lists; the harness tells
    it apart with agent/llm_call.status_of(raw, read_decision) and, unless
    run permissively, rejects every sleep. A failed call returns the marked
    raw text of agent/llm_call.py.

    sim_kpis: the Sim 1 KPIs, for a code validator (llm.decide). reply: the
    reply id the endpoint is asked to enforce (None: plain text). info, when
    given, gets "format": "json_schema", "text" or "code".
    """
    if not proposed_actions:
        return [], [], "[]", 0.0

    shown = shorthand(proposed_actions)
    if callable(getattr(type(llm), "decide", None)):   # a code validator: the data, not the prompt
        t0 = time.time()
        decision = llm.decide(ValidatorInput(actions=shown, sim_summary=sim_result_summary,
                                             sim_kpis=sim_kpis or {},
                                             intent_mbps=float(operator_intent.split()[0]),
                                             tool_context=tool_context_block))
        if info is not None:
            info["format"] = "code"
        raw = json.dumps(decision)
        d = _parse_decision(raw)
        return d["approved"], d["rejected"], raw, time.time() - t0

    actions_json = json.dumps(shown, indent=2)
    user_message = (
        f"{tool_context_block}\n\n"
        f"### Proposed Actions\n```json\n{actions_json}\n```\n\n"
        f"### Simulation Results\n{sim_result_summary}\n\n"
        f"### Operator Intent\n{operator_intent}\n\n"
        f"Respond with the approve/reject JSON object."
    )

    answer = call(llm, [
        {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
        {"role": "user",   "content": user_message},
    ], reply=reply)
    if info is not None:
        info["format"] = answer.format
    decision = _parse_decision(answer.raw)
    return decision["approved"], decision["rejected"], answer.raw, answer.elapsed_s
