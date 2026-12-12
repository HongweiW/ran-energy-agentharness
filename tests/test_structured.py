"""
Structured actions and replies (docs/ENERGY_SAVING_PLAN.md step 3): the action form with lever, state and
rule ids (agent/energy_policy/actions.py), the reply schemas (agent/replies.py), schema-enforced calls with
a fallback to text (agent/llm_call.py), and the menu guardrail in the harness. No LLM or RSG needed.

Run from the project root:
    python -m pytest tests/test_structured.py

Role in the harness: the regression tests of plan step 3. They hold that every action is checked against the
menu in code before any simulation, that a reply schema is enforced where the endpoint can and falls back to
text where it cannot, and that a reply cut off at the token limit is a failure of its own.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd  # noqa: E402
from jsonschema import Draft202012Validator  # noqa: E402

import agent.harness as harness_mod  # noqa: E402
import agent.llm_call as llm_call  # noqa: E402
from agent.energy_policy import default_spec  # noqa: E402
from agent.energy_policy.actions import LEVER_STATES, Menu, make, normalize, shorthand  # noqa: E402
from agent.harness import AgentHarness  # noqa: E402
from agent.ops import OpsConfig  # noqa: E402
from agent.prompts import ids as prompt_ids, render, reply_of  # noqa: E402
from agent.replies import REPLIES, read_decision, read_planner  # noqa: E402

SPEC = default_spec()


# ── the reply schemas ─────────────────────────────────────────────────────────

EXAMPLES = {
    "planner.actions": [{"action": "sleep", "cell_id": 2, "reason": "low load"}],
    "planner.levers": {"actions": [{"cell_id": 2, "lever": "carrier_sleep", "state": "sleep", "reason": "x"}]},
    "planner.agent": {"tool": "simulate", "cell_id": 0, "reason": "",
                      "actions": [{"cell_id": 2, "lever": "carrier_sleep", "state": "sleep", "reason": "x"}]},
    "validator.decision": {"approved": [{"action": "sleep", "cell_id": 2}],
                           "rejected": [{"action": "sleep", "cell_id": 3, "reason": "fault"}]},
    "validator.levers": {"approved": [{"action": "set", "cell_id": 2}],
                         "rejected": [{"action": "sleep", "cell_id": 3, "reason": "fault"}]},
    "discovery.selection": {"selected": [{"dataset": "faults", "reason": "safety"}]},
    "catalog.draft": {"description": "d", "concepts": ["cell"], "columns": {"cell_id": "the cell"}},
    "policy.override": {"name": "n", "sectors": ["S1/C1"], "params": [{"name": "sector_floor_mbps", "value": 10}],
                        "hours": [7, 22], "doc": "d", "unclear": ""},
    "intent.set": {"intents": [{"id": "d", "place": "downtown", "sectors": [], "kind": "min_user_throughput_mbps",
                                "target": 5.5, "window": "07:00-22:00", "priority": 1}], "unclear": ""},
}


def test_each_reply_schema_is_valid_and_strict_where_it_says_so():
    """Valid JSON Schemas that accept their example; strict ones follow OpenAI's strict-mode rules
    (every property required, no others), so the same schema works on OpenAI and on vLLM."""
    assert set(EXAMPLES) == set(REPLIES)

    def strict_ok(node):
        """Walk the schema: every object must require all its properties and allow no others."""
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node.get("additionalProperties") is False and set(node["required"]) == set(node["properties"])
            for v in node.values():
                strict_ok(v)
        elif isinstance(node, list):
            for v in node:
                strict_ok(v)

    for rid, reply in REPLIES.items():
        Draft202012Validator.check_schema(reply.schema)
        Draft202012Validator(reply.schema).validate(EXAMPLES[rid])
        assert reply.accept(EXAMPLES[rid])
        if reply.strict:
            strict_ok(reply.schema)
        rf = reply.response_format
        assert rf["type"] == "json_schema" and rf["json_schema"]["schema"] is reply.schema


def test_every_prompt_names_a_known_reply_and_the_harness_asks_for_it():
    """A prompt's header names its reply, so the enforced shape is the one the prompt asks for."""
    for pid in prompt_ids():
        assert reply_of(pid) in REPLIES, pid
    assert {reply_of(p) for p in ("planner.v2", "planner.v1", "planner.blueprint")} == {"planner.actions"}
    h = AgentHarness(llm=None, sim_test_fn=None, sim_apply_fn=None, operator_intent="5 Mbps")
    assert (h.planner_reply, h.validator_reply) == ("planner.actions", "validator.decision")
    assert AgentHarness(llm=None, sim_test_fn=None, sim_apply_fn=None, operator_intent="5 Mbps",
                        planner_system_prompt="Answer in haiku.").planner_reply is None   # custom: not enforced


def test_the_planner_reader_takes_both_forms_into_one():
    """Shorthand and lever form read the same; cell ids are coerced; items without a cell are dropped;
    an unknown action is kept so the menu can reject it with a reason."""
    short = read_planner('<think>[1]</think>[{"action": "sleep", "cell_id": "2", "reason": "low"},'
                         ' {"action": "wake", "cell_id": 7.0}, {"action": "sleep"}]')
    lever = read_planner('{"actions": [{"cell_id": 2, "lever": "carrier_sleep", "state": "sleep", "reason": "low"},'
                         ' {"cell_id": 7, "lever": "carrier_sleep", "state": "awake"}]}')
    assert short == lever == [make("sleep", 2, "low", source="planner"), make("wake", 7, "", source="planner")]
    assert read_planner("[]") == [] and read_planner("I would sleep cell 3.") is None
    assert read_planner('[{"action": "turn_off", "cell_id": 3}]')[0]["lever"] is None
    assert normalize({"cell_id": 4, "lever": "rf_channels", "state": "2T2R"})["action"] == "set"
    assert read_decision('{"approved": [], "rejected": "none"}') == {"approved": [], "rejected": []}


def test_the_prompts_see_the_shorthand_only():
    """The Validator's prompt shows action, cell_id and reason, as before the action form had more fields."""
    a = make("sleep", 3, "tool analysis", ["cs.awake"])
    assert shorthand([a]) == [{"action": "sleep", "cell_id": 3, "reason": "tool analysis"}]
    assert shorthand([{"action": "sleep", "cell_id": 3}]) == [{"action": "sleep", "cell_id": 3}]


def test_the_prompts_quote_headings_the_guidance_still_writes():
    """planner.v2's CASE A keys off the guidance section's heading and list names: renaming one in
    agent/energy_policy/render.py without the prompt would silently change what the Planner does."""
    from agent.context import assemble
    _, text = assemble(timestamp=pd.Timestamp("2024-01-01 03:00"), cell_ids=list(range(4)),
                       current_utilization={0: 3.0, 1: 50.0, 2: 0.0, 3: 5.0}, enabled_tools=frozenset({"interference"}),
                       sleeping_cell_ids=[2], current_throughput_mbps=8.0, intent_mbps=5.0)
    prompt = render("planner.v2")
    for quoted in ("### Pre-computed Action Guidance", "SLEEP these cells"):
        assert quoted in prompt and quoted in text, quoted


# ── the menu ──────────────────────────────────────────────────────────────────

def _menu(**kw):
    """The menu of an eight-cell step (5, 6, 7 asleep; 7 owed a QoS wake), with context replaced by keyword.
    """
    ctx = {"sleep_candidates": [0, 1], "wake_rules": {5: ["wake.surge"], 6: ["verify.rollback"]}}
    return Menu.build(SPEC, {**ctx, **kw}, range(8), sleeping=[5, 6, 7], qos_wake=[7])


def test_off_menu_actions_are_rejected_with_a_reason_and_a_rule():
    """Every way off the menu (unknown lever, state or action, no such cell, a no-op, a second action on a
    cell, a sleep outside the candidates) is refused with a reason and a rule id; what is kept carries the
    rules that allow it.
    """
    kept, rejected = _menu().screen([
        make("sleep", 0, "a", source="planner"),
        normalize({"cell_id": 1, "lever": "rf_channels", "state": "2T2R"}),
        normalize({"cell_id": 1, "lever": "carrier_sleep", "state": "deep"}),
        normalize({"cell_id": 1, "action": "turn_off"}),
        make("sleep", 9, "no such cell"),
        make("sleep", 5, "already asleep"),
        make("wake", 2, "already awake"),
        make("sleep", 0, "second"),
        make("sleep", 3, "not a candidate"),
        make("wake", 5, "surge"), make("wake", 6, "rollback"), make("wake", 7, "qos"),
    ])
    assert [(r["cell_id"], r["rejected_by"]) for r in rejected] == [
        (1, "gr.on_menu"), (1, "gr.on_menu"), (1, "gr.on_menu"), (9, "gr.on_menu"), (5, "gr.on_menu"),
        (2, "gr.on_menu"), (0, "gr.on_menu"), (3, "gr.only_candidates")]
    assert [r["reason"] for r in rejected[:3]] == [
        "not on the menu: no lever 'rf_channels'", "not on the menu: carrier_sleep has no state 'deep'",
        "not on the menu: unknown action 'turn_off'"]
    enter = [r.id for r in SPEC.enter]
    assert [(a["cell_id"], a["rule_ids"]) for a in kept] == [
        (0, enter), (5, ["wake.surge"]), (6, ["verify.rollback"]), (7, ["gr.qos_wake"])]


def test_without_guidance_any_awake_cell_may_sleep_and_unknown_state_checks_nothing():
    """The digital-twin baseline has no SLEEP list; a caller without the cells' state gets no no-op check."""
    m = Menu.build(SPEC, {}, range(4), sleeping=None)
    kept, rejected = m.screen([make("sleep", 3, "x"), make("wake", 2, "y")])
    assert [a["cell_id"] for a in kept] == [3, 2] and not rejected and kept[0]["rule_ids"] == []


def test_the_menu_levers_exist_in_the_policy():
    """Every lever the menu knows is in the policy's levers.yaml."""
    assert set(LEVER_STATES) <= set(SPEC.levers)


# ── schema-enforced calls ─────────────────────────────────────────────────────

class _Client:
    """A chat client with bind(), like ChatOpenAI; fail_bound makes the bound call raise."""
    model_name, openai_api_base = "m", "http://x"

    def __init__(self, content="[]", fail_bound=None):
        """Keep the reply, an optional error for bound calls, and the binds made."""
        self.content, self.fail_bound, self.bound = content, fail_bound, []

    def bind(self, **kw):
        """Record the bind arguments and return a bound client."""
        self.bound.append(kw)
        outer = self

        class Bound:
            """The client with a response format bound."""
            def invoke(self, messages):
                """Raise the configured error, or answer."""
                if outer.fail_bound:
                    raise outer.fail_bound
                return mock.Mock(content=outer.content)
        return Bound()

    def invoke(self, messages):
        """The plain (unbound) call."""
        return mock.Mock(content=self.content)


class _Refused(Exception):
    """An endpoint's 400 refusal."""
    status_code = 400


@pytest.fixture(autouse=True)
def _fresh_refusals(monkeypatch):
    """Each test starts with no endpoint remembered as refusing schemas and LLM_STRUCTURED unset."""
    monkeypatch.setattr(llm_call, "_REFUSED", set())
    monkeypatch.delenv("LLM_STRUCTURED", raising=False)


def test_a_named_reply_is_enforced_where_the_client_can():
    """A named reply is sent as a JSON schema where the client can bind one; without a reply name or a bind it
    is plain text.
    """
    c = _Client('[{"action": "sleep", "cell_id": 1, "reason": "r"}]')
    r = llm_call.call(c, [], reply="planner.actions")
    assert r.format == "json_schema" and c.bound[0]["response_format"] == REPLIES["planner.actions"].response_format
    assert llm_call.call(c, []).format == "text"                       # no reply named
    assert llm_call.call(mock.Mock(), [], reply="planner.actions").format == "text"   # no bind on the class


def test_llm_structured_off_asks_for_text(monkeypatch):
    """LLM_STRUCTURED=off sends plain text even for a named reply."""
    monkeypatch.setenv("LLM_STRUCTURED", "off")
    c = _Client()
    assert llm_call.call(c, [], reply="planner.actions").format == "text" and not c.bound


def test_a_refused_schema_falls_back_to_text_and_is_not_asked_again():
    """An endpoint that refuses the schema is asked again in plain text, and remembered so the schema is not
    sent again.
    """
    c = _Client("[]", fail_bound=_Refused("response_format not supported"))
    r = llm_call.call(c, [], reply="planner.actions", retries=0)
    assert (r.status, r.format, r.content) == ("ok", "text", "[]")
    assert llm_call.call(c, [], reply="planner.actions").format == "text" and len(c.bound) == 1


def test_a_refusal_is_remembered_only_when_plain_text_works():
    """A 400 for another reason (the plain call fails too) does not stop later calls asking for the schema."""
    c = _Client("[]", fail_bound=_Refused("too long"))
    c.invoke = mock.Mock(side_effect=_Refused("too long"))
    assert llm_call.call(c, [], reply="planner.actions", retries=0, backoff_s=0).status == "error"
    assert llm_call._endpoint(c) not in llm_call._REFUSED


def test_a_reply_cut_off_at_the_token_limit_is_its_own_failure():
    """A reasoning model can spend the whole token budget thinking. With a schema the client raises; plain,
    the reply ends with finish_reason "length". Either way: cut_off (a failure, like unreadable, but its fix
    is LLM_MAX_TOKENS), unless an answer can still be read from what arrived."""
    class LengthFinishReasonError(Exception):
        """The client's error when the token limit cut the reply, with the partial reply."""
        completion = mock.Mock(choices=[mock.Mock(message=mock.Mock(content='[{"action": "sl'))])
    c = _Client(fail_bound=LengthFinishReasonError())
    r = llm_call.call(c, [], reply="planner.actions")
    assert r.status == "ok" and r.cut_off and r.raw.endswith('[{"action": "sl')
    assert llm_call.status_of(r.raw, read_planner) == "cut_off" and "cut_off" in llm_call.FAILED
    plain = _Client()
    plain.invoke = lambda m: mock.Mock(content="", response_metadata={"finish_reason": "length"})
    assert llm_call.status_of(llm_call.call(plain, []).raw, read_planner) == "cut_off"
    plain.invoke = lambda m: mock.Mock(content="[]", response_metadata={"finish_reason": "length"})
    assert llm_call.status_of(llm_call.call(plain, []).raw, read_planner) == "empty"
    plain.invoke = lambda m: mock.Mock(content="[]", response_metadata={"finish_reason": "stop"})
    assert llm_call.call(plain, []).raw == "[]"


# ── the harness ───────────────────────────────────────────────────────────────

class _LLM:
    """An LLM stand-in that keeps what it was sent and answers a fixed reply."""
    model_name = "stub"

    def __init__(self, reply):
        """Keep the reply; start the list of requests."""
        self.reply, self.seen = reply, []

    def invoke(self, messages):
        """Record the request and answer the fixed reply."""
        self.seen.append(messages)
        return mock.Mock(content=self.reply)


def _run(planner_reply, validator_reply='{"approved": [], "rejected": []}', ctx=None, sleeping=()):
    """One harness step with these LLM replies and the guidance replaced by ctx; returns the step, the applied
    actions and the Validator stand-in.
    """
    applied = []
    sim = lambda actions: ("avg_throughput=9.00 Mbps  sleeping=0/42", {})  # noqa: E731

    def apply(actions):
        """Sim 2: record the applied actions."""
        applied.extend(actions)
        return sim(actions)

    v = _LLM(validator_reply)
    h = AgentHarness(llm=_LLM(planner_reply), sim_test_fn=sim, sim_apply_fn=apply,
                     operator_intent="5 Mbps", validator_llm=v)
    ctx = ctx or {"sleep_candidates": [0, 1, 2], "wake_candidates": [], "wake_rules": {}}
    with mock.patch.object(harness_mod, "assemble", return_value=(ctx, "### Pre-computed Action Guidance\n")):
        r = h.run_iteration(1, pd.Timestamp("2026-11-20 08:00"), "kpis", list(range(6)),
                            {c: 5.0 for c in range(6)}, sleeping_cell_ids=list(sleeping), current_throughput_mbps=9.0)
    return r, applied, v


def test_an_off_menu_action_is_rejected_in_code_before_any_simulation():
    """Off-menu Planner actions are refused in code before Sim 1, with their rule; only the menu's sleep
    reaches the network, with its rule ids.
    """
    r, applied, _ = _run(json.dumps([{"action": "sleep", "cell_id": 0, "reason": "low"},
                                     {"cell_id": 1, "lever": "rf_channels", "state": "2T2R", "reason": "x"},
                                     {"action": "sleep", "cell_id": 3, "reason": "asleep"}]), sleeping=[3])
    assert [(a["cell_id"], a["source"], a["rule_ids"]) for a in applied] == [(0, "planner", ["cs.awake", "cs.prb_gate"])]
    assert [(x["cell_id"], x["rejected_by"]) for x in r.rejected_actions] == [(1, "gr.on_menu"), (3, "gr.on_menu")]
    assert r.rejected_rules == {1: "gr.on_menu", 3: "gr.on_menu"}
    assert r.to_dict()["planner_format"] == "text"                      # the stub cannot bind a schema


def test_the_validator_sees_the_shorthand_and_vetoes_only_what_was_proposed():
    """Its prompt shows action, cell_id and reason; a rejection naming the cell as a string still
    counts, and a rejection of a cell nobody proposed changes nothing."""
    r, applied, v = _run(json.dumps([{"action": "sleep", "cell_id": 0, "reason": "low"},
                                     {"action": "sleep", "cell_id": 1, "reason": "low"}]),
                         validator_reply=json.dumps({"approved": [], "rejected": [
                             {"action": "sleep", "cell_id": "1", "reason": "fault"},
                             {"action": "sleep", "cell_id": 4, "reason": "made up"}]}))
    user = v.seen[0][1]["content"]
    shown = json.loads(user.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert shown == [{"action": "sleep", "cell_id": 0, "reason": "low"}, {"action": "sleep", "cell_id": 1, "reason": "low"}]
    assert [a["cell_id"] for a in applied] == [0]
    assert [(x["cell_id"], x["rejected_by"], x["reason"]) for x in r.rejected_actions] == [(1, "gr.validator_veto", "fault")]


def test_every_action_of_a_day_names_known_rules(monkeypatch):
    """On a mock day with the ops layer, each harness action names the rules behind it, and every
    rule id in the log (rule_ids, rejected_by) is one of policies/energy."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from experiments.common import connect_scenario
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    rows = run(connect_scenario(""), "5 Mbps", 96, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig())
    known = set(SPEC.rule_ids())
    acts = [a for r in rows for a in r["approved_actions"]]
    assert acts and all(a["source"] == "harness" and a["rule_ids"] and set(a["rule_ids"]) <= known for a in acts)
    assert {a["action"] for a in acts} == {"sleep", "wake"}
    assert all(x["rejected_by"] in known for r in rows for x in r["rejected_actions"])
    assert {r["validator_format"] for r in rows if r["n_proposed"]} == {"code"}
