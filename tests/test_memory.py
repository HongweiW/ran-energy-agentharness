"""Memory across days (plan step 11, agent/memory.py): the store, the memory rules at a past rollback's hour,
light sleep where deep warmed up late, reactive planned wakes under change control, the shadow replay report
a policy change ships with, and three stadium days in a row where the third holds the stadium sector.

Role in the harness: the regression tests of plan step 11. They show the loop learns across days what it
should (a sector rolled back at the same hour, a deep sleep that warmed up late, the twin's capacity), forgets
what it should (network-wide events, other networks), and that a policy change is refused without its replay
report.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pandas as pd
import pytest

from agent.memory import Memory, near, summarize

KEYS = ["S1/C1", "S1/C2", "S2/C1", "S2/C2"]


def _day(path, rolled=(), network_wide_at=None, late=(), precheck=(), backend="mock", twin=None):
    """A minimal finished run: 8 steps (00:00-01:45) on four sectors. rolled / late / precheck: (step, cell)."""
    path.mkdir(parents=True)
    (path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": backend,
                                                      "data_dir": "data/x", "traffic_profile": "weekday"}))
    rows = []
    for i in range(8):
        ts = pd.Timestamp("2026-12-12") + pd.Timedelta(minutes=15 * i)
        per = {k: {"n1_prb": 5.0, "n12_prb": 30.0, "avg_qos": 8.0, "n1_sleeping": j == 1 and i >= 2}
               for j, k in enumerate(KEYS)}
        ops = {"rollback": {str(c): "breach" for s, c in rolled if s == i}}
        if i == network_wide_at:
            ops["rollback"] = {"0": "x", "1": "x", "2": "x"}
        ops["late_wakes"] = [c for s, c in late if s == i]
        ops["precheck_rejected"] = [c for s, c in precheck if s == i]
        post = {"per_site": per}
        if twin:
            post["extra"] = {"twin_error": {"per_sector": {k: twin for k in KEYS}}}
        rows.append({"iteration": i + 1, "timestamp": str(ts), "pre_kpis": {"per_site": per}, "post_kpis": post,
                     "ops": ops, "approved_actions": [{"action": "sleep", "cell_id": 1}] if i == 2 else []})
    (path / "iterations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_the_store_keeps_each_sectors_days_and_leaves_network_wide_events_out(tmp_path):
    """The store summarises each day per sector (rollback hours, late wakes, prechecks, twin error), leaves
    out events that hit the whole network, keeps networks apart, re-ingests a day as the newest, and forgets
    one on request.
    """
    mem = Memory(tmp_path / "m.sqlite")
    d1 = _day(tmp_path / "d1", rolled=[(4, 2)], network_wide_at=6, late=[(5, 1)], precheck=[(3, 3)], twin=2.0)
    d2 = _day(tmp_path / "d2", rolled=[(5, 2)], twin=4.0)
    other = _day(tmp_path / "o", rolled=[(1, 0)], backend="ocudu")
    for d in (d1, d2, other):
        mem.ingest(d)
    day = summarize(d1)
    assert day["network"] == "mock:data/x" and day["network_events"] == 1
    assert day["sectors"]["S2/C1"]["rollbacks"] == [1.0]          # step 4 = 01:00; step 6 was everyone's
    assert day["sectors"]["S1/C2"] == {"sleeps": 1, "asleep_steps": 6, "rollbacks": [], "late_wakes": [1.25],
                                       "precheck": 0, "breach_steps": 0, "twin_err": 2.0}
    assert day["sectors"]["S2/C2"]["precheck"] == 1                # logged as cell ids
    rec = mem.record("mock:data/x", 7)
    assert rec["days"] == 2 and rec["runs"] == ["d1", "d2"] and rec["network_events"] == 1
    s = rec["sectors"]["S2/C1"]
    assert s["rollbacks"] == [1.0, 1.25] and s["days"] == 2 and s["twin_err"] == 3.0
    assert mem.record("mock:data/x", 1)["sectors"]["S2/C1"]["rollbacks"] == [1.25]     # the newest day only
    assert mem.record("ocudu:data/x", 7)["sectors"]["S1/C1"]["rollbacks"] == [0.25]    # its own network
    mem.ingest(d1)                                                 # again: replaced, now the newest day
    assert mem.record("mock:data/x", 7)["runs"] == ["d2", "d1"]
    assert mem.forget(d2) and mem.record("mock:data/x", 7)["days"] == 1
    mem.close()


def test_near_counts_across_midnight():
    """Hours one apart across midnight count as near."""
    assert near([23.75, 13.0], 0.25, 1.0) == 1
    assert near([13.0, 13.0], 12.0, 1.0) == 2 and near([13.0], 11.75, 1.0) == 0


MOCK = {j: f"gNB{s:02d}/C{c}" for j, (s, c) in enumerate((s, c) for s in range(1, 8) for c in (1, 2, 3))}


def _assemble(hour, memory, on=True, ts="2026-12-12"):
    """The guidance for the 21-cell mock at this hour, with the memory record given and $memory on or off."""
    from agent.context import assemble
    from agent.policy import DEFAULT_POLICY
    ctx, text = assemble(timestamp=pd.Timestamp(ts) + pd.Timedelta(hours=hour), cell_ids=list(MOCK),
                         current_utilization={c: 2.0 for c in MOCK}, sleeping_cell_ids=[5],
                         current_throughput_mbps=9.0, intent_mbps=5.0, names=MOCK, memory=memory,
                         policy=replace(DEFAULT_POLICY, memory=on), n12_prb={c: 20.0 for c in MOCK})
    return ctx, text


def test_a_sector_rolled_back_twice_at_an_hour_is_held_and_woken_around_it():
    """A sector rolled back at the same hour on two days is held from sleep, and woken if asleep, around that
    hour only; once is not enough; without a store the memory rules are off; a cell whose twin error is large
    is not trusted.
    """
    rec = {"days": 2, "sectors": {"gNB02/C2": {"rollbacks": [13.0, 13.0]}, "gNB02/C3": {"rollbacks": [13.0, 13.25]},
                                  "gNB03/C1": {"rollbacks": [13.0]}}}
    ctx, text = _assemble(12.25, rec)
    hits = ctx["tool_blocks"]["rule_hits"]
    assert hits["blk.past_rollbacks"] == [4, 5]                   # gNB02/C2 held (and C3); gNB03/C1 once only
    assert hits["wake.past_rollbacks"] == [5] and 5 in ctx["wake_candidates"]
    assert "rolled back around this hour on past days" in text
    assert 4 not in ctx["sleep_candidates"] and ctx["sleep_candidates"]
    later, _ = _assemble(15.5, rec)                               # outside the window: as without memory
    assert not later["tool_blocks"]["rule_hits"].get("blk.past_rollbacks") and 4 in later["sleep_candidates"]
    for ctx_, text_ in (_assemble(12.25, None, on=False), _assemble(12.25, None)):
        assert not ctx_["tool_blocks"]["rule_hits"].get("blk.past_rollbacks")
        assert "past_rollbacks" not in json.dumps(ctx_["tool_blocks"].get("rule_skipped") or {})
        assert "rolled back around this hour" not in text_       # the group is off without a store
    untrusted, _ = _assemble(12.25, {"days": 1, "sectors": {"gNB01/C1": {"twin_err": 40.0}}})
    assert untrusted["tool_blocks"]["rule_hits"]["blk.twin_untrusted"] == [0]


def test_a_sleep_running_into_an_hour_its_deep_sleep_warmed_up_late_is_light():
    """A sleep that would run into an hour where this cell's deep sleep woke late is light instead; a late
    hour outside the sleep changes nothing.
    """
    from agent.ops import OpsConfig, OpsLayer
    night = pd.Timestamp("2026-01-01 01:00")       # weekday: asleep until the 08:00 surge
    out = {}
    for name, hours in (("late at 06:00", {0: [6.0]}), ("late at 13:00", {0: [13.0]}), ("none", {})):
        ops = OpsLayer(replace(OpsConfig(), sleep_entry_steps=1), intent_mbps=5.0)
        ops.late_hours = hours
        kpis = {"avg_throughput_mbps": 8.0, "per_site": {f"S{s}/C1": {"n1_prb": 5.0, "n12_prb": 20.0,
                                                                     "avg_qos": 8.0, "n1_sleeping": False}
                                                        for s in range(1, 5)}}
        ops.begin_step(1, night, kpis, [])
        s = ops.shape(list(range(4)), [0], [], None, {c: 5.0 for c in range(4)}, set(), 1.5)
        out[name] = (s.depth.get(0), ops._record.get("memory_light"))
    assert out == {"late at 06:00": ("light", [0]), "late at 13:00": ("deep", None), "none": ("deep", None)}


def test_a_reactive_planned_wake_goes_at_once_under_change_control():
    """The staggered schedule knows the forecast's deadlines only; an exit that is not the forecast's
    (a past rollback hour, a coverage cell over its limit) used to be dropped."""
    from agent.ops import OpsConfig, OpsLayer
    night = pd.Timestamp("2026-01-01 01:00")
    kpis = {"avg_throughput_mbps": 8.0, "per_site": {f"S{s}/C1": {"n1_prb": 0.0, "n12_prb": 20.0, "avg_qos": 8.0,
                                                                 "n1_sleeping": s == 1} for s in range(1, 5)}}
    for due, want in ((None, []), ({0}, [0])):
        ops = OpsLayer(OpsConfig(), intent_mbps=5.0)
        ops.begin_step(1, night, kpis, [0])
        s = ops.shape(list(range(4)), [], [0], None, {c: 0.0 for c in range(4)}, {0}, 1.5, due_now=due)
        assert s.wake == want


def _stadium_days(tmp_path, monkeypatch, n=3, steps=58):
    """Run n stadium days on the mock in a row with the memory store between them; returns each day's log
    rows.
    """
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    monkeypatch.setenv("TRAFFIC_PROFILE", "stadium_local")
    import experiments.common as common
    import tools.traffic_prediction as tp
    from agent.ops import OpsConfig
    from agent.policy import DEFAULT_POLICY, policy_record
    from experiments.full_harness_vtzcycle import memory_end, memory_start, run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from tools.traffic_profile import load
    stadium = load("stadium_local")
    monkeypatch.setattr(common, "_TRAFFIC_PROFILES", stadium["phases"])
    monkeypatch.setattr(common, "_ACTIVE_PROFILE", stadium)
    monkeypatch.setattr(tp, "_TRAFFIC_PROFILES", stadium["phases"])
    db, days = tmp_path / "memory.sqlite", []
    for i in range(1, n + 1):
        d = tmp_path / f"day{i}"
        d.mkdir()
        (d / "run_config.json").write_text(json.dumps({
            "intent": "5 Mbps", "backend": "mock", "data_dir": "data/synthetic", "traffic_profile": "stadium_local",
            "policy": policy_record(DEFAULT_POLICY), "ops": {**OpsConfig().__dict__}}))
        record = memory_start(str(db), d, DEFAULT_POLICY)
        run(common.connect_scenario(""), "5 Mbps", steps, llm=FallbackPlanner(), validator_llm=RuleValidator(),
            verbose=False, ops=OpsConfig(), run_dir=d, memory=record)
        memory_end(str(db), d)
        days.append([json.loads(x) for x in (d / "iterations.jsonl").read_text().splitlines()])
    return days


def test_a_sector_rolled_back_on_two_days_is_held_on_the_third_and_replays(tmp_path, monkeypatch):
    """Three stadium days: the sector rolled back at 13:00 on the first two is woken at 12:00 and held
    12:00-14:00 on the third, is on air at kickoff, and the day replays; the shadow what-if with a looser
    limit shows the sleep it would have risked.
    """
    from agent.energy_policy.replay import replay
    from agent.energy_policy.shadow import shadow_day
    from agent.policy import DEFAULT_POLICY
    days = _stadium_days(tmp_path, monkeypatch)
    stadium = 5                                                          # gNB02/C3

    def rolled(rows):
        """The (time, cell) of each rollback in a day."""
        return [(r["timestamp"][11:16], c) for r in rows for c in (r["ops"].get("rollback") or {})]
    assert rolled(days[0]) == rolled(days[1]) == [("13:00", str(stadium))]
    cfg = json.loads((tmp_path / "day3" / "run_config.json").read_text())
    assert cfg["memory"]["record"]["days"] == 2
    assert cfg["memory"]["record"]["sectors"]["gNB02/C3"]["rollbacks"] == [13.0, 13.0]
    third = days[2]
    assert rolled(third) == []                                           # treated differently, in the log:
    noon = next(r for r in third if r["timestamp"][11:16] == "12:00")
    assert noon["tool_blocks"]["rule_hits"]["wake.past_rollbacks"] == [stadium]
    assert {"action": "wake", "cell_id": stadium} in [{k: a[k] for k in ("action", "cell_id")}
                                                      for a in noon["approved_actions"]]
    held = [r["timestamp"][11:16] for r in third if stadium in r["tool_blocks"]["rule_hits"].get(
        "blk.past_rollbacks", [])]
    assert held[0] == "12:00" and held[-1] == "14:00" and len(held) == 9
    kickoff = next(r for r in third if r["timestamp"][11:16] == "13:00")["pre_kpis"]["per_site"]["gNB02/C3"]
    assert not kickoff["n1_sleeping"]
    rep = replay(tmp_path / "day3")                                      # the record is read from run_config
    assert rep["compared"] == len(third) and not any(rep["steps_differing"].values()), rep["examples"]
    # a what-if: needing three rollbacks, the policy would have slept the stadium sector before the match
    what_if = replay(tmp_path / "day3", policy=replace(DEFAULT_POLICY, max_past_rollbacks=3), capture=True)
    sh = shadow_day(tmp_path / "day3", what_if)
    assert sh["new_sleeps"] >= 1 and sh["new_near_trouble"] >= 1
    assert "candidates" not in sh and sh["steps_differing"]


def test_a_policy_change_ships_with_its_replay_report(tmp_path):
    """`check` refuses a policy folder whose files changed since its replay report, and accepts it once the
    report is written.
    """
    from agent.energy_policy.__main__ import check
    from agent.energy_policy.shadow import check_report, report, to_markdown, write
    assert check(None) == []                                             # the shipped folder has its report
    rep = report([{"run": "d", "network": "mock", "profile": "weekday", "steps": 96, "compared": 96,
                   "steps_differing": {}, "sleeps_logged": 3, "given_up": 0, "given_up_asleep_h": 0.0,
                   "given_up_kwh_est": 0.0, "given_up_rolled_back": 0, "given_up_breach_steps": 0,
                   "rolled_back_logged": 0, "new_sleeps": 0, "new_near_trouble": 0, "wake_steps_differing": 0,
                   "kwh_saved_logged": 1.0}], "abc")
    assert "same decisions" in to_markdown(rep)
    assert "missing" in check_report(tmp_path, "abc")
    write(rep, tmp_path)
    assert check_report(tmp_path, "abc") is None
    assert "changed since their replay report (report abc, files def)" in check_report(tmp_path, "def")


def test_learn_reads_precheck_refusals_logged_as_cell_ids(tmp_path):
    """`learn` reads precheck refusals logged as cell ids and names their sectors."""
    from agent.energy_policy.__main__ import learn
    d = _day(tmp_path / "d", precheck=[(2, 3), (5, 3)])
    assert learn([str(d)])["sectors"] == ["S2/C2"]


@pytest.mark.parametrize("hours,steps,want", [([13.0], 28, False), ([6.0], 4, False), ([6.0], 20, True)])
def test_late_ahead_spans_the_expected_sleep(hours, steps, want):
    """A late hour counts only if the expected sleep reaches it."""
    from agent.ops import OpsConfig, OpsLayer
    ops = OpsLayer(OpsConfig(), intent_mbps=5.0)
    ops.timestamp, ops.late_hours = pd.Timestamp("2026-01-01 01:00"), {0: hours}
    assert ops._late_ahead(0, steps) is want


def test_the_ocudu_twin_starts_from_the_capacity_it_kept(tmp_path, monkeypatch):
    """The twin starts the day from the capacities the store kept, not the topology's: it learns only from
    a cell busy enough to measure (PRB 5-99 %), a few steps at a time."""
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from ocudu_rsg import topology
    from ocudu_rsg.scenario import Scenario
    from ocudu_rsg.transport import FakeTransport
    monkeypatch.setenv("RAN_BACKEND", "ocudu")
    out = {}
    for name, memory in (("kept", {"days": 1, "sectors": {}, "twin_capacity": {"S1/N1/C1": 700.0}}), ("none", None)):
        d = tmp_path / name
        d.mkdir()
        run(Scenario(transport=FakeTransport(topology.load())), "5 Mbps", 2, llm=FallbackPlanner(),
            validator_llm=RuleValidator(), verbose=False, run_dir=d, memory=memory)
        out[name] = json.loads((d / "twin_capacity.json").read_text())
    assert out["kept"]["S1/N1/C1"] < 900.0 and abs(out["none"]["S1/N1/C1"] - 1200.0) < 50.0
