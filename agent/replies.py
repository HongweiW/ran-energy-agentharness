"""
The replies the LLMs give, defined once: a JSON Schema per reply, and the reader of each.

  reply id             prompts                          shape
  planner.actions      planner.v2, planner.v1,          [{"action": "sleep"|"wake", "cell_id": int, "reason": str}]
                       planner.blueprint
  planner.levers       planner.v3                       {"actions": [{"cell_id": int, "lever": str, "state": str,
                                                                      "reason": str}]}
  validator.decision   validator.v1                     {"approved": [{"action", "cell_id"}],
                                                         "rejected": [{"action", "cell_id", "reason"}]}
  validator.levers     validator.v2                     the same, action "sleep" | "wake" | "set"
  planner.agent        planner.v4 (the agent, $agentic)  {"tool": str, "cell_id": int, "actions": [lever actions],
                                                         "reason": str}: one turn of agent/planner_agent.py
  discovery.selection  discovery.v1                     {"selected": [{"dataset": str, "reason": str}]}
  policy.override      author.v1                        {"name", "sectors": [str], "params": [{"name", "value"}],
                                                         "hours": [num], "doc", "unclear"}
  intent.set           intent.v1                        {"intents": [{"id", "place", "sectors": [str], "kind",
                                                         "target": num, "window", "priority": int}], "unclear"}
  catalog.draft        catalog_draft.v1                 {"description": str, "concepts": [str], "columns": {str: str}}

A prompt file names its reply in its header ("reply: planner.actions", agent/prompts), so the schema an
endpoint enforces is the one the prompt asks for. agent/llm_call.call(llm, messages, reply=id) asks the
endpoint to enforce it (response_format json_schema; guided decoding on vLLM) and falls back to plain
text where the endpoint refuses. Either way the answer is then read from the text by agent/llm_json.find_json
(the last JSON value of the right shape, after any reasoning): with enforcement the reply is that value,
without it the reader is the tolerant one it always was.

Both Planner forms are read by read_planner(), into the action form of agent/energy_policy/actions.py.

Role in the harness: the contract between the prompts and the code (plan step 3). agent/llm_call.call looks up
REPLIES[id] to ask the endpoint for that shape; agent/planner.py, agent/validator.py, the Planner agent,
discovery and the sub-agents read their answers with the readers here; eval/gate.py checks that every prompt
names a reply that exists. A reply that does not parse is "unreadable" and the step fails closed
(agent/safety.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from agent.energy_policy import default_spec
from agent.energy_policy.actions import normalize
from agent.energy_policy.levers import lever_states
from agent.llm_json import find_json, is_action_list, is_decision
from agent.planner_agent import TOOLS as AGENT_TOOLS, is_agent_reply


@dataclass(frozen=True)
class Reply:
    """One kind of LLM answer: its id (named in the prompt's header), the JSON Schema an endpoint is asked to
    enforce, and the find_json filter that recognises it in free text.
    """
    id: str
    schema: dict
    accept: Callable[[Any], bool]       # find_json filter: is this value an answer of this kind?
    strict: bool = True                 # OpenAI strict mode: every property required, no others

    @property
    def response_format(self) -> dict:
        """The OpenAI response_format that asks an endpoint to enforce the schema."""
        return {"type": "json_schema",
                "json_schema": {"name": self.id.replace(".", "_"), "schema": self.schema, "strict": self.strict}}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    """A JSON Schema object with these properties, all required by default and no others (OpenAI strict mode).
    """
    return {"type": "object", "properties": props, "required": required or list(props),
            "additionalProperties": False}


_STR, _INT = {"type": "string"}, {"type": "integer"}
_SHORT = {"type": "string", "enum": ["sleep", "wake"]}
_LEVERS = lever_states(default_spec())       # every lever of policies/energy/levers.yaml and its states
_STATES = sorted({s for states in _LEVERS.values() for s in states})
_SET = {"type": "string", "enum": ["sleep", "wake", "set"]}


def _is_lever_reply(v: Any) -> bool:
    """A lever-form Planner answer: {"actions": [objects]}."""
    return isinstance(v, dict) and isinstance(v.get("actions"), list) and all(isinstance(a, dict) for a in v["actions"])


def is_planner_reply(v: Any) -> bool:
    """A Planner answer in either form: a list of actions, or {"actions": [...]}."""
    return is_action_list(v) or _is_lever_reply(v)


def is_selection(v: Any) -> bool:
    """A discovery answer: {"selected": [...]} or a bare list of names or {"dataset": ...} objects."""
    if isinstance(v, dict):
        return isinstance(v.get("selected"), list)
    return isinstance(v, list) and all(isinstance(x, str) or (isinstance(x, dict) and "dataset" in x) for x in v)


def is_draft(v: Any) -> bool:
    """A catalog-draft answer: an object with a description or column meanings."""
    return isinstance(v, dict) and ("description" in v or "columns" in v)


REPLIES: dict[str, Reply] = {r.id: r for r in [
    Reply("planner.actions",
          {"type": "array", "items": _obj({"action": _SHORT, "cell_id": _INT, "reason": _STR})},
          is_action_list),
    Reply("planner.levers",
          _obj({"actions": {"type": "array", "items": _obj({
              "cell_id": _INT, "lever": {"type": "string", "enum": sorted(_LEVERS)},
              "state": {"type": "string", "enum": _STATES}, "reason": _STR})}}),
          _is_lever_reply),
    Reply("planner.agent",
          _obj({"tool": {"type": "string", "enum": list(AGENT_TOOLS)}, "cell_id": _INT,
                "actions": {"type": "array", "items": _obj({
                    "cell_id": _INT, "lever": {"type": "string", "enum": sorted(_LEVERS)},
                    "state": {"type": "string", "enum": _STATES}, "reason": _STR})},
                "reason": _STR}),
          is_agent_reply),
    Reply("validator.decision",
          _obj({"approved": {"type": "array", "items": _obj({"action": _SHORT, "cell_id": _INT})},
                "rejected": {"type": "array", "items": _obj({"action": _SHORT, "cell_id": _INT, "reason": _STR})}}),
          is_decision),
    Reply("validator.levers",
          _obj({"approved": {"type": "array", "items": _obj({"action": _SET, "cell_id": _INT})},
                "rejected": {"type": "array", "items": _obj({"action": _SET, "cell_id": _INT, "reason": _STR})}}),
          is_decision),
    Reply("discovery.selection",
          _obj({"selected": {"type": "array", "items": _obj({"dataset": _STR, "reason": _STR})}}),
          is_selection),
    Reply("policy.override",
          _obj({"name": _STR, "sectors": {"type": "array", "items": _STR},
                "params": {"type": "array", "items": _obj({"name": _STR, "value": {"type": "number"}})},
                "hours": {"type": "array", "items": {"type": "number"}}, "doc": _STR, "unclear": _STR}),
          lambda v: isinstance(v, dict) and isinstance(v.get("sectors"), list) and "params" in v),
    Reply("intent.set",
          _obj({"intents": {"type": "array", "items": _obj({
                    "id": _STR, "place": _STR, "sectors": {"type": "array", "items": _STR},
                    "kind": {"type": "string", "enum": ["min_user_throughput_mbps", "energy_saving_kwh_day"]},
                    "target": {"type": "number"}, "window": _STR, "priority": _INT})},
                "unclear": _STR}),
          lambda v: isinstance(v, dict) and isinstance(v.get("intents"), list)),
    Reply("catalog.draft",
          {"type": "object", "properties": {"description": _STR, "concepts": {"type": "array", "items": _STR},
                                            "columns": {"type": "object", "additionalProperties": _STR}},
           "required": ["description", "concepts", "columns"]},
          is_draft, strict=False),            # column names are the keys: not expressible in strict mode
]}


def read_planner(text: str | None) -> list[dict] | None:
    """The Planner's actions in the form of agent/energy_policy/actions.py, or None when the reply has
    no answer. [] is a deliberate "no actions". Items that name no cell are dropped."""
    v = find_json(text, is_planner_reply)
    if v is None:
        return None
    items = v["actions"] if isinstance(v, dict) else v
    return [a for a in map(normalize, items) if a is not None]


def read_decision(text: str | None) -> dict | None:
    """The Validator's {"approved": [...], "rejected": [...]}, or None when the reply has none."""
    d = find_json(text, is_decision)
    if d is None:
        return None
    return {k: d.get(k) if isinstance(d.get(k), list) else [] for k in ("approved", "rejected")}
