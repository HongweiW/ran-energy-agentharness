"""Structured operator intents (plan step 8, agent/intent.py): the schema and conflict check, the feasibility check
on recorded runs, the compilation into sector overrides and ops floors, the step and day reports, the
natural-language drafts, and a stand-in morning where two intents of different scopes decide differently.

Role in the harness: the regression tests of plan step 8. They prove that a bad intent set is refused before a
run, that a floor the network never delivered is called infeasible, and that a scoped floor changes the
decisions only in its scope and hours.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.intent import (IntentError, day_report, draft, draft_llm, feasibility, floors_at, load, overrides,
                          sectors_of, step_report)

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(__file__).resolve().parent / "data" / "intents"
EXAMPLE = ROOT / "policies" / "intents" / "downtown_day.yaml"
MOCK = [f"gNB{s:02d}/C{c}" for s in range(1, 8) for c in (1, 2, 3)]


def test_the_example_is_valid_and_says_what_it_means():
    """The shipped example loads on both networks and means what it says: a network floor of 5, a downtown
    floor from 07:00 to 22:00 on gNB01 and gNB03, and an energy target.
    """
    s = load(EXAMPLE, "mock")
    assert s.network_mbps() == 5.0
    assert [i.id for i in s.scoped()] == ["qos-downtown"] and [i.id for i in s.energy] == ["energy-day"]
    down = s.scoped()[0]
    assert down.window == (7.0, 22.0) and down.active(7) and down.active(21.9) and not down.active(22)
    assert sectors_of(down.scope, MOCK) == [f"gNB0{s}/C{c}" for s in (1, 3) for c in (1, 2, 3)]
    assert load(EXAMPLE, "ocudu").network_mbps() == 5.0      # 12 kWh is under oCUDU's 15.8 kWh ceiling


@pytest.mark.parametrize("name, says", [
    ("conflict_same_scope.yaml", ["two floors for the same sectors and hours", "which one is meant"]),
    ("energy_over_qos.yaml", ["may not rank with or above QoS intents ['qos-network']",
                              "80 kWh/day is more than this network can save", "55.4 kWh"]),
    ("unknown_place.yaml", ["unknown place(s) ['harbour']", "expectation must be one of",
                            "hours run from 00:00 to 24:00"]),
])
def test_a_conflicting_or_invalid_set_is_rejected_with_the_reasons(name, says):
    """Two floors for the same sectors and hours, an energy target ranked with QoS or above what the network
    can save, an unknown place, an unknown expectation or bad hours are refused with every reason named.
    """
    with pytest.raises(IntentError) as e:
        load(DATA / name, "mock")
    for text in says:
        assert text in str(e.value)


def test_overlapping_floors_are_allowed_with_a_note_and_the_stricter_one_applies():
    """Overlapping floors of different scopes load with a note; where both apply the stricter one wins, and
    outside their hours neither applies.
    """
    s = load(DATA / "overlap_note.yaml", "mock")
    assert any("stricter floor (9 Mbit/s)" in w for w in s.warnings)
    groups = {i: (f, secs) for i, f, secs in floors_at(s, 19.0, MOCK)}
    assert set(groups) == {"qos-downtown", "qos-gnb01-evening"}
    assert {i for i, _, _ in floors_at(s, 22.5, MOCK)} == {"qos-gnb01-evening"}
    assert floors_at(s, 3.0, MOCK) == []
    ov = overrides(s, MOCK)                     # lowest floor first: the later, stricter one wins in cell_params
    assert [o.params["sector_floor_mbps"] for o in ov] == [7.0, 9.0]
    assert ov[0].hours == (7.0, 22.0) and ov[0].group == "per_cell" and ov[0].source == "intents"
    # an energy target outranked by QoS needs no window; a network floor and a sector floor do not conflict
    load({"intents": [{"id": "n", "scope": "all", "expectation": {"min_user_throughput_mbps": 5}},
                      {"id": "d", "scope": {"places": ["downtown"]}, "expectation": {"min_user_throughput_mbps": 7}}]})


def _run(tmp_path, values: dict[str, float], asleep: bool = False):
    """A recorded run: one step per hour, every sector at values[hour] (and asleep or not)."""
    rows = [{"iteration": h + 1, "timestamp": f"2026-12-11 {h:02d}:00:00",
             "pre_kpis": {"avg_throughput_mbps": v, "per_site": {k: {"avg_qos": v, "ue_reports": 5, "n1_sleeping": asleep}
                                                                 for k in MOCK}}}
            for h, v in values.items()]
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return tmp_path


def test_feasibility_rejects_a_floor_the_network_never_delivered_with_every_cell_on(tmp_path):
    """A floor above what the recorded runs delivered with every cell on is infeasible; one often missed only
    warns; steps with a cell asleep are not evidence.
    """
    run = _run(tmp_path, {h: (7.6 if h < 7 or h >= 22 else 5.0 if h % 2 else 5.8) for h in range(24)})
    with pytest.raises(IntentError, match="qos-downtown: infeasible.*at most 5.80 Mbit/s"):
        load({"intents": [{"id": "qos-downtown", "scope": {"places": ["downtown"]},
                           "expectation": {"min_user_throughput_mbps": 7}, "window": "07:00-22:00"}]}, runs=[run])
    s = load({"intents": [{"id": "qos-downtown", "scope": {"places": ["downtown"]},
                           "expectation": {"min_user_throughput_mbps": 5.5}, "window": "07:00-22:00"}]}, runs=[run])
    assert any("missed at 8 of 15 recorded steps" in w for w in s.warnings)
    # steps with a cell asleep say nothing about what the network could deliver
    asleep = _run(tmp_path, {h: 1.0 for h in range(24)}, asleep=True)
    assert feasibility(load({"intents": [{"id": "x", "scope": "all", "expectation": {"min_user_throughput_mbps": 9}}]}),
                       [asleep]) == []


def test_the_step_report_says_met_at_risk_missed_or_inactive_and_why():
    """Each step's report says met, at risk, missed or inactive per intent, names the worst sector and the
    cells asleep in scope, judges the energy target against an even pace, and the day report adds them up.
    """
    s = load(EXAMPLE)
    per = {k: {"avg_qos": 6.4, "ue_reports": 4, "n1_sleeping": False} for k in MOCK}
    per["gNB03/C2"] = {"avg_qos": 5.2, "ue_reports": 4, "n1_sleeping": False}
    per["gNB03/C3"] = {"avg_qos": 0.0, "ue_reports": 0, "n1_sleeping": True}       # asleep: no users to measure
    rep = step_report(s, "2026-12-11 10:00:00", {"avg_throughput_mbps": 6.3, "per_site": per}, 3.0, 5.0)
    assert rep["qos-network"]["status"] == "met" and rep["qos-network"]["value"] == 6.3
    assert rep["qos-downtown"]["status"] == "missed" and rep["qos-downtown"]["value"] == 5.2
    assert rep["qos-downtown"]["why"] == "gNB03/C2 at 5.20 Mbit/s, 1 capacity cell(s) in scope asleep"
    assert rep["energy-day"]["status"] == "at_risk"          # 3.0 kWh by 10:15, 5.12 at an even pace
    per["gNB03/C2"]["avg_qos"] = 5.9
    assert step_report(s, "2026-12-11 10:00:00", {"avg_throughput_mbps": 6.3, "per_site": per}, 9.0, 5.0)[
        "qos-downtown"]["status"] == "at_risk"                # within 10 % of the floor
    night = step_report(s, "2026-12-11 23:45:00", {"avg_throughput_mbps": 7.6, "per_site": per}, 11.0, 5.0)
    assert night["qos-downtown"]["status"] == "inactive" and night["energy-day"]["status"] == "missed"
    rows = [{"intents": rep}, {"intents": night}]
    d = day_report(rows)
    assert d["qos-downtown"]["active_steps"] == 1 and d["qos-downtown"]["met_share"] == 0.0
    assert d["qos-network"]["met_share"] == 1.0 and d["energy-day"]["final"]["status"] == "missed"


def test_the_grammar_drafts_a_valid_set_and_says_what_it_cannot_express():
    """The offline grammar turns a plain sentence into a valid set (energy ranked below QoS) and notes what it
    cannot express.
    """
    res = draft("keep the network above 5 Mbps, keep downtown above 5.5 Mbps by day and save 12 kWh a day")
    s = load(res)
    assert s.network_mbps() == 5.0 and s.scoped()[0].window == (7.0, 22.0) and s.energy[0].target == 12.0
    assert s.energy[0].priority > max(i.priority for i in s.qos)
    assert "unclear" in draft("keep latency under 20 ms downtown")
    assert draft("keep the stadium above 8 Mbps and save what you can")["notes"]


class _Scripted:
    """An LLM stand-in that returns one reply (agent/llm_call.call reads .invoke(...).content)."""
    model_name = "script"

    def __init__(self, reply: dict):
        """Keep the reply as JSON text."""
        self.reply = json.dumps(reply)

    def invoke(self, messages):
        """Answer with the scripted reply."""
        return type("R", (), {"content": self.reply})()


def test_the_llm_draft_is_read_into_the_same_form_and_checked():
    """An LLM draft is read into the same form as the grammar's and loads; what the model found unclear is
    passed on as a note.
    """
    reply = {"intents": [
        {"id": "net", "place": "all", "sectors": [], "kind": "min_user_throughput_mbps", "target": 5,
         "window": "", "priority": 1},
        {"id": "stadium-evening", "place": "Stadium", "sectors": [], "kind": "min_user_throughput_mbps",
         "target": 8, "window": "17:00-22:00", "priority": 1},
        {"id": "energy", "place": "all", "sectors": [], "kind": "energy_saving_kwh_day", "target": 12,
         "window": "", "priority": 2}], "unclear": "latency is not an expectation this system knows"}
    res = draft_llm("...", _Scripted(reply))
    s = load(res)
    assert s.network_mbps() == 5.0 and s.scoped()[0].scope == {"places": ["stadium"]}
    assert res["notes"] == ["unclear: latency is not an expectation this system knows"]
    assert "unclear" in draft_llm("...", _Scripted({"intents": [], "unclear": "nothing to do"}))


def test_two_intents_of_different_scopes_decide_differently_in_one_morning(tmp_path, monkeypatch):
    """A mock weekday to 09:45 with the stand-ins, per-cell policy, with and without a downtown floor of 5.5 by
    day: the network floor (5) still lets the rest of the network sleep; downtown keeps its cells on air where
    the network without the floor slept one; every step carries the intent report; the run replays."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    import experiments.common as common
    from agent.ops import OpsConfig
    from agent.policy import load_policy
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    pol = load_policy(str(ROOT / "policies" / "per_cell.yaml"))
    kw = dict(llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False, ops=OpsConfig(), policy=pol)
    s = load(EXAMPLE, "mock")
    rows = run(common.connect_scenario(""), "5 Mbps", 40, intents=s, **kw)
    base = run(common.connect_scenario(""), "5 Mbps", 40, **kw)
    down = {j for j, k in enumerate(MOCK) if k.split("/")[0] in ("gNB01", "gNB03")}

    def sleeps(rs, cells):
        """The cells among cells each step put to sleep."""
        return [sorted(a["cell_id"] for a in r["approved_actions"] if a["action"] == "sleep" and a["cell_id"] in cells)
                for r in rs]
    assert sleeps(rows, set(range(21)) - down) == sleeps(base, set(range(21)) - down)
    by_day = slice(28, 40)                                               # 07:00-09:45
    assert sum(map(len, sleeps(base[by_day], down))) > sum(map(len, sleeps(rows[by_day], down))) == 0
    assert all(set(r["intents"]) == {"qos-network", "qos-downtown", "energy-day"} for r in rows)
    assert rows[0]["intents"]["qos-downtown"]["status"] == "inactive"
    assert rows[30]["intents"]["qos-downtown"]["status"] in ("met", "at_risk", "missed")
    from agent.energy_policy.replay import replay
    from agent.policy import policy_record
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "policy": policy_record(pol), "intents": s.to_dict(),
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert same["compared"] == 40 and not any(same["steps_differing"].values()), same["examples"]
