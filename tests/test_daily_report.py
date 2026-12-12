"""Day and week reports for the NOC and management (plan step 12, agent/daily_report.py).

Role in the harness: the regression tests of agent/daily_report.py: what the NOC and management read must name
each incident's step and trace and everything handed to people.
"""
from __future__ import annotations

import json
from pathlib import Path

from agent.daily_report import day, to_markdown, week

ROOT = Path(__file__).resolve().parent.parent


def _mock_day(path: Path, monkeypatch, steps: int = 8) -> list[dict]:
    """Run a short mock day with the stand-ins into path and return its log rows."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from mock_rsg.scenario import Scenario
    path.mkdir()
    (path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock", "data_dir": "data/synthetic",
                                                      "traffic_profile": "weekday", "condition": "full_ops"}))
    run(Scenario(str(ROOT / "ai_rsg_config" / "config.conf"), "mock://"), "5 Mbps", steps, llm=FallbackPlanner(),
        validator_llm=RuleValidator(), verbose=False, ops=OpsConfig(), run_dir=path)
    return [json.loads(x) for x in (path / "iterations.jsonl").read_text().splitlines()]


def test_a_day_report_lists_incidents_with_their_trace_and_what_went_to_people(tmp_path, monkeypatch):
    """A day with rollbacks, a spell below intent, a breaker event, a rejected approval and an escalation:
    each shows up as an incident or a hand-off with its step and trace id, grouped one row per step and kind.
    """
    rows = _mock_day(tmp_path / "d1", monkeypatch)
    rows[3]["ops"]["rollback"] = {"0": "rollback: coverage cell at 100% PRB > 85% in gNB01/C1",
                                  "4": "rollback: users at 3.1 Mbit/s in gNB02/C2"}
    for i in (4, 5):
        rows[i]["qos_violated"] = True
    rows[5]["safety_events"] = ["breaker open: 3 failed LLM step(s) in a row"]
    rows[6]["governance"] = {"approval": {"request": "s7-abc", "actions": 2, "outcome": "rejected"}}
    rows[6]["agent"] = {"escalate": "stadium sector overloaded at kickoff"}
    for r in rows:
        r["intents"] = {"qos-network": {"status": "missed" if r["qos_violated"] else "met", "target": 5.0}}
    (tmp_path / "d1" / "iterations.jsonl").write_text("\n".join(json.dumps(r) for r in rows))

    rep = day(tmp_path / "d1")
    kinds = [(x["step"], x["kind"]) for x in rep["incidents"]]
    assert (4, "rollback") in kinds and (5, "below intent") in kinds and (6, "safety") in kinds
    spell = next(x for x in rep["incidents"] if x["kind"] == "below intent")
    assert spell["steps"] == 2 and spell["trace"] == rows[4]["trace"]["trace_id"]
    assert {x["kind"] for x in rep["people"]} == {"approval", "escalated"}
    assert rep["intents"]["qos-network"]["met_share"] == 0.75
    md = to_markdown(rep)
    assert "gNB01/C1, gNB02/C2" in md and "2 of them" in md                  # one row per step and kind
    assert "request s7-abc: rejected" in md and "stadium sector overloaded" in md
    assert "Users were below intent in 2 step(s)" in md


def test_a_week_has_a_row_per_day_and_the_totals(tmp_path, monkeypatch):
    """The week table has a row per day and totals that add up."""
    _mock_day(tmp_path / "d1", monkeypatch, 4)
    _mock_day(tmp_path / "d2", monkeypatch, 4)
    reps = [day(tmp_path / "d1"), day(tmp_path / "d2")]
    md = week(reps)
    assert "`d1`" in md and "`d2`" in md and "**total** | 2 days" in md
    assert f"{sum(r['savings']['modelled_kwh'] for r in reps):.2f}" in md
