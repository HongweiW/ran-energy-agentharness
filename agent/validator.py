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

NOTE: SYSTEM_PROMPT is sent to the LLM verbatim and quotes the Sim 1 summary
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

SYSTEM_PROMPT = """\
You are a 5G RAN safety validator.
Your role is to approve or reject energy-saving actions proposed by the Planner,
using simulation results and additional tool context as evidence.

You will be given:
1. Proposed actions from the Planner
2. Simulation results showing the impact of those actions on network KPIs
3. Tool context (same signals the Planner used)
4. Operator QoS intent (minimum acceptable throughput)

Respond with a JSON object only — no explanation, no markdown fences:
{
  "approved": [{"action": "sleep"|"wake", "cell_id": <int>}],
  "rejected": [{"action": "sleep"|"wake", "cell_id": <int>, "reason": "<why rejected>"}]
}

Check every proposed SLEEP action against all three rules. Reject it if ANY rule applies:
  1. FAULT: the tool context lists an active fault on that cell, or lists the cell under
     "DO NOT sleep". Reject that cell, WHATEVER the simulated throughput.
  2. INTERFERENCE: the inter-cell load shift data in the tool context marks that cell
     OVERLOAD RISK (a neighbour or its own coverage cell above 85% PRB), or the guidance says
     the cell is "held back by the combined load shift". Reject that cell. Skip this rule if
     there is no load shift data.
  3. THROUGHPUT: the first line of the simulation results shows
     "avg_throughput=X.XX Mbps  sleeping=Y/Z". If X.XX is NUMERICALLY BELOW the operator
     threshold (e.g. 4.90 < 5), reject every sleep action. If X.XX is at or above the
     threshold, this rule does not apply (7.00 is ABOVE 5 and is NOT a violation).

Approve every action no rule rejects. Approve every WAKE action: waking a cell only adds capacity.

NEVER reject based on:
- A sleeping cell's per-cell QoS (sleeping cells show QoS=0.00 — that is expected)
- High N12_PRB% on a cell (even 100% N12 utilization is NOT a rejection reason unless
  avg_throughput drops below the threshold)
- Traffic forecast concerns (the Planner's guidance already accounts for the forecast)
"""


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
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user",   "content": user_message},
    ])
    decision = _parse_decision(reply.raw)
    return decision["approved"], decision["rejected"], reply.raw, reply.elapsed_s
