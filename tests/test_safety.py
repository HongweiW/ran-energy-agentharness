"""
Tests for failing closed (agent/safety.py, agent/llm_call.py, agent/harness.py):
an LLM that gives no usable answer must not let a sleep through, the wakes the
harness asks for must still go, repeated failures open the circuit breaker,
and fallback="permissive" keeps the old behaviour. No LLM or RSG needed.

Run from the project root:
    python -m pytest tests/test_safety.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd  # noqa: E402

import agent.harness as harness_mod  # noqa: E402
from agent.harness import AgentHarness  # noqa: E402
from agent.llm_call import call, status_of  # noqa: E402
from agent.planner import read_actions  # noqa: E402
from agent.safety import PERMISSIVE, SafetyConfig  # noqa: E402
from agent.validator import read_decision  # noqa: E402

OK_DECISION = '{"approved": [], "rejected": []}'


class _Reply:
    def __init__(self, content):
        self.content = content


class _LLM:
    """Replies with each item of `replies` in turn (the last one repeats); an
    Exception item is raised, a float item is a delay in seconds before "[]"."""
    model_name = "stub"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0

    def invoke(self, messages):
        r = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        if isinstance(r, Exception):
            raise r
        if isinstance(r, float):
            time.sleep(r)
            return _Reply("[]")
        return _Reply(r)


def _harness(planner, validator, safety=None):
    applied: list[dict] = []
    sim = lambda actions: ("avg_throughput=9.00 Mbps  sleeping=0/42", {})  # noqa: E731

    def apply(actions):
        applied.extend(actions)
        return sim(actions)

    h = AgentHarness(llm=planner, sim_test_fn=sim, sim_apply_fn=apply, operator_intent="5 Mbps",
                     validator_llm=validator, safety=safety)
    return h, applied


def _step(h, i, ctx, sleeping=()):
    with mock.patch.object(harness_mod, "assemble", return_value=(ctx, "### Pre-computed Action Guidance\n")):
        return h.run_iteration(i, pd.Timestamp("2026-11-20 08:00") + pd.Timedelta(minutes=15 * i), "kpis",
                               list(range(6)), {c: 5.0 for c in range(6)}, sleeping_cell_ids=list(sleeping),
                               current_throughput_mbps=9.0)


SLEEP_0_1 = json.dumps([{"action": "sleep", "cell_id": 0}, {"action": "sleep", "cell_id": 1}])
CTX = {"sleep_candidates": [0, 1], "wake_candidates": []}


def test_status_of_tells_no_answer_from_an_empty_one():
    assert status_of("[]", read_actions) == "empty"
    assert status_of("thinking... no json here", read_actions) == "unreadable"
    assert status_of(SLEEP_0_1, read_actions) == "ok"
    assert status_of("[llm-timeout] no reply", read_actions) == "timeout"
    assert status_of("[llm-error] ConnectionError", read_decision) == "error"
    assert status_of(OK_DECISION, read_decision) == "ok"
    assert status_of("I approve everything", read_decision) == "unreadable"


def test_unreadable_validator_rejects_every_sleep():
    h, applied = _harness(_LLM(SLEEP_0_1), _LLM("Looks fine to me."))
    r = _step(h, 1, CTX)
    assert applied == [] and r.validator_status == "unreadable"
    assert {x["reason"] for x in r.rejected_actions} == {"validator_unavailable: unreadable"}


def test_permissive_keeps_the_old_fail_open_behaviour():
    h, applied = _harness(_LLM(SLEEP_0_1), _LLM("Looks fine to me."), safety=PERMISSIVE)
    r = _step(h, 1, CTX)
    assert sorted(a["cell_id"] for a in applied) == [0, 1] and r.fallback_mode == "permissive"


def test_unreadable_planner_sleeps_nothing_but_harness_wakes_still_go():
    ctx = {"sleep_candidates": [0, 1], "wake_candidates": [4]}
    h, applied = _harness(_LLM("I think cells 0 and 1 could sleep"), _LLM(OK_DECISION))
    r = _step(h, 1, ctx, sleeping=[4])
    assert [(a["action"], a["cell_id"]) for a in applied] == [("wake", 4)]
    assert r.planner_status == "unreadable" and "safe mode" in r.planner_raw


def test_an_empty_answer_still_acts_on_the_candidates():
    h, applied = _harness(_LLM("[]"), _LLM(OK_DECISION))
    r = _step(h, 1, CTX)
    assert sorted(a["cell_id"] for a in applied) == [0, 1]
    assert r.planner_status == "empty" and r.planner_raw.startswith("[fallback]")


def test_timeout_and_error_are_reported(monkeypatch):
    assert call(_LLM(0.5), [], timeout_s=0.05).status == "timeout"
    flaky = _LLM(RuntimeError("503"), "[]")
    reply = call(flaky, [], retries=1, backoff_s=0.0)
    assert reply.status == "ok" and reply.attempts == 2
    reply = call(_LLM(RuntimeError("down")), [], retries=1, backoff_s=0.0)
    assert reply.status == "error" and "down" in reply.raw

    monkeypatch.setenv("LLM_CALL_RETRIES", "0")
    h, applied = _harness(_LLM(RuntimeError("down")), _LLM(OK_DECISION))
    r = _step(h, 1, CTX)
    assert applied == [] and r.planner_status == "error"


def test_breaker_opens_holds_and_recovers(monkeypatch):
    monkeypatch.setenv("LLM_CALL_RETRIES", "0")
    planner = _LLM("no json", "no json", "no json", SLEEP_0_1)
    h, applied = _harness(planner, _LLM(OK_DECISION),
                          safety=SafetyConfig(breaker_failures=3, breaker_hold_steps=2))
    rows = [_step(h, i, CTX) for i in range(1, 7)]
    assert [r.degraded_mode for r in rows] == [False, False, False, True, True, False]
    assert planner.calls == 4                       # not asked on steps 4 and 5
    assert any("breaker open" in e for e in rows[2].safety_events)
    assert any("half-open" in e for e in rows[4].safety_events)
    assert rows[5].planner_status == "ok" and sorted(a["cell_id"] for a in applied) == [0, 1]


def test_breaker_reopens_on_the_first_failure_after_the_hold(monkeypatch):
    monkeypatch.setenv("LLM_CALL_RETRIES", "0")
    h, _ = _harness(_LLM("no json"), _LLM(OK_DECISION),
                    safety=SafetyConfig(breaker_failures=2, breaker_hold_steps=1))
    rows = [_step(h, i, CTX) for i in range(1, 6)]
    assert [r.degraded_mode for r in rows] == [False, False, True, False, True]


def test_safety_config_rejects_unknown_modes():
    try:
        SafetyConfig(fallback="yolo")
    except ValueError:
        return
    raise AssertionError("an unknown fallback mode was accepted")


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
