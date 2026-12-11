"""
Planner Agent.

Takes current network KPIs, operator intent, and assembled tool context,
returns a list of recommended sleep/wake actions.

Role in the blueprint: step 2 of the closed loop. AgentHarness.run_iteration
calls plan() with the context block from agent/context.py; its actions then go
through the harness rules, Sim 1 and the Validator. The open-loop baselines
(experiments/baseline_openloop*.py) call plan() directly and apply its
answer with no test and no Validator. eval/eval_planner.py scores it alone on
fixed scenarios.

NOTE: the prompts are files in agent/prompts/ (planner.v2.md, planner.v1.md,
planner.blueprint.md), sent to the LLM verbatim apart from planner.v2's
{{parameters}}, which the harness fills in with the run's values. Editing them
changes experiment results and the eval baselines; they also quote section
headings produced by agent/energy_policy/render.py. A new wording should be a
new file and id.
"""
from __future__ import annotations

import json

from langchain_openai import ChatOpenAI

from agent.llm_call import call
from agent.llm_json import find_json, is_action_list
from agent.prompts import load, render

# Full-harness prompt (planner.v2): CASE A is the tool-guided path; CASE B
# applies when agent/context.py builds no guidance section, i.e. a run with no
# tools and no role bindings (e.g. --tools with an empty list, or discovery
# choosing nothing usable). Since 2026-12-11 CASE A no longer tells the model
# to wake every Sleeping cell with N12_PRB > 60 %. With a real LLM that rule
# was the main cause of ping-pong (COMMERCIAL_OPS.md §4 item 2): the model
# woke the cell, the guidance proposed it for sleep again the next step.
# planner.v1 is the earlier prompt, kept verbatim for --legacy runs.
#
# Blueprint-equivalent prompt: mirrors the PRB thresholds from the blueprint
# notebook's SQL decision rules. Used for baseline_digital_twin and
# baseline_openloop so they replicate the existing PoC's decision logic.
SYSTEM_PROMPT = render("planner.v2")                  # default parameters; the harness renders the run's
LEGACY_SYSTEM_PROMPT = load("planner.v1")
BLUEPRINT_SYSTEM_PROMPT = load("planner.blueprint")

PROMPT_IDS = {SYSTEM_PROMPT: "planner.v2", LEGACY_SYSTEM_PROMPT: "planner.v1",
              BLUEPRINT_SYSTEM_PROMPT: "planner.blueprint"}


def prompt_id(system_prompt: str | None) -> str:
    """The id of a Planner system prompt as rendered with the default
    parameters, for the logs ("custom" if unknown; the harness records the id
    of the template it rendered itself)."""
    return PROMPT_IDS.get(system_prompt if system_prompt is not None else SYSTEM_PROMPT, "custom")


def read_actions(text: str | None) -> list[dict] | None:
    """The action list in the LLM response, or None when it has none.

    The last JSON array of objects, after any reasoning (agent/llm_json.py).
    None (no answer) and [] (a deliberate "no actions") are different: the
    harness fails closed on the first and acts on the second."""
    actions = find_json(text, is_action_list)
    if actions is None:
        return None
    return [a for a in actions if "action" in a and "cell_id" in a]


def _parse_actions(text: str) -> list[dict]:
    """read_actions() with no answer read as []: for callers that only need the actions."""
    return read_actions(text) or []


def plan(
    kpi_summary: str,
    operator_intent: str,
    tool_context_block: str,
    llm: ChatOpenAI,
    sleep_candidates: list[int] | None = None,
    system_prompt: str | None = None,
) -> tuple[list[dict], str, float]:
    """
    Ask the Planner LLM for sleep/wake actions for the current cycle.

    Returns (actions, raw_response, elapsed_seconds).

    actions: [{"action": "sleep"|"wake", "cell_id": int, "reason": str}],
    [] when the reply has no readable answer. raw_response is kept for the
    log and for eval/audit_parsing.py; when the call itself failed it is the
    marked text of agent/llm_call.py ("[llm-timeout] ...", "[llm-error] ..."),
    and agent/llm_call.status_of(raw, read_actions) tells the harness which
    case it is. One LLM call (agent/llm_call.call: time budget, retries);
    elapsed is its latency.
    """
    # If tool analysis pre-computed sleep candidates, add them as a final
    # directive immediately before the response request so the model sees
    # them as the most recent instruction.
    if sleep_candidates:
        example = json.dumps(
            [{"action": "sleep", "cell_id": cid, "reason": "low N1_PRB, tool signals clear"}
             for cid in sleep_candidates[:2]]
        )
        candidates_directive = (
            f"\n### Final Instruction\n"
            f"Tool analysis has determined the following cells are safe to sleep: {sleep_candidates}\n"
            f"Output a sleep action for each of these cell_ids. Example format: {example}, ...\n"
        )
    else:
        candidates_directive = ""

    user_message = (
        f"{tool_context_block}\n\n"
        f"### Current Network KPIs\n{kpi_summary}\n\n"
        f"### Operator Intent\n{operator_intent}\n"
        f"{candidates_directive}\n"
        f"Respond with a JSON array of sleep/wake actions."
    )

    active_system_prompt = system_prompt if system_prompt is not None else SYSTEM_PROMPT

    reply = call(llm, [
        {"role": "system",  "content": active_system_prompt},
        {"role": "user",    "content": user_message},
    ])
    return _parse_actions(reply.raw), reply.raw, reply.elapsed_s
