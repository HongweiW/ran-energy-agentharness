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
simulation functions; keep the two in step. The user message layout built
in validate() ("### Simulation Results", the ```json block, "### Operator
Intent") is parsed by regex in experiments/tune_policy.RuleValidator, the
code stand-in used for tuning; change both together.
"""
from __future__ import annotations

import json

from langchain_openai import ChatOpenAI

from agent.llm_call import call
from agent.llm_json import find_json, is_decision
from agent.prompts import render

SYSTEM_PROMPT = render("validator.v1")      # agent/prompts/validator.v1.md, default parameters

def read_decision(text: str | None) -> dict | None:
    """The decision in the LLM response, or None when it has none.

    The last JSON object with approved and rejected, after any reasoning
    (agent/llm_json.py). None means the Validator gave no readable answer;
    the harness then rejects every sleep (fails closed) instead of reading
    "no rejections" into it."""
    d = find_json(text, is_decision)
    if d is None:
        return None
    return {
        "approved": d.get("approved", []) if isinstance(d.get("approved"), list) else [],
        "rejected": d.get("rejected", []) if isinstance(d.get("rejected"), list) else [],
    }


def _parse_decision(text: str) -> dict:
    """read_decision() with no answer read as empty lists: for callers that only need the lists."""
    return read_decision(text) or {"approved": [], "rejected": []}


def validate(
    proposed_actions: list[dict],
    sim_result_summary: str,
    operator_intent: str,
    tool_context_block: str,
    llm: ChatOpenAI,
    system_prompt: str | None = None,
) -> tuple[list[dict], list[dict], str, float]:
    """
    Ask the Validator LLM to approve or reject the proposed actions.

    Returns (approved_actions, rejected_actions, raw_response, elapsed_seconds).

    No proposals means no LLM call: returns ([], [], "[]", 0.0). An
    unreadable reply gives empty approved/rejected lists; the harness tells
    it apart with agent/llm_call.status_of(raw, read_decision) and, unless
    run permissively, rejects every sleep. A failed call returns the marked
    raw text of agent/llm_call.py.
    """
    if not proposed_actions:
        return [], [], "[]", 0.0

    actions_json = json.dumps(proposed_actions, indent=2)
    user_message = (
        f"{tool_context_block}\n\n"
        f"### Proposed Actions\n```json\n{actions_json}\n```\n\n"
        f"### Simulation Results\n{sim_result_summary}\n\n"
        f"### Operator Intent\n{operator_intent}\n\n"
        f"Respond with the approve/reject JSON object."
    )

    reply = call(llm, [
        {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
        {"role": "user",   "content": user_message},
    ])
    decision = _parse_decision(reply.raw)
    return decision["approved"], decision["rejected"], reply.raw, reply.elapsed_s
