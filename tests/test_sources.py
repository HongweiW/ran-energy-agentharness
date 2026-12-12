"""Live data with freshness (plan step 10, tools/sources.py, tools/ves.py): the VES alarm adapter, a stale or
missing alarm feed holding every sleep, an alarm from the feed holding its cell, a silent oCUDU cell not put to
sleep, and replay of a run with a live source.

Role in the harness: the regression tests of plan step 10. They hold that the loop never sleeps a cell on data
it cannot trust: a stale or missing alarm feed, or a cell whose reports stopped, holds the sleep, and a run
with a live source still replays from its log.
"""
from __future__ import annotations

import json
import math

import pytest

from tools.sources import Recorded, SourcesError, load_sources
from tools.ves import VesAlarms, append, event

MOCK = {j: f"gNB{s:02d}/C{c}" for j, (s, c) in enumerate((s, c) for s in range(1, 8) for c in (1, 2, 3))}


def test_the_ves_adapter_follows_faults_clears_and_heartbeats(tmp_path):
    """The VES adapter maps faults to cells (a DU fault to its sectors), clears them, ages the feed by its
    last event, waits for a half-written line, counts a broken one, survives rotation, and its observation
    replays from the log.
    """
    sp, now = tmp_path / "ves.jsonl", [1000.0]
    v = VesAlarms(sp, clock=lambda: now[0])
    o = v.fetch(None, names=MOCK)
    assert not o.ok and o.age == math.inf and "no spool" in o.error
    append(sp, event("heartbeat", now=990.0))
    o = v.fetch(None, names=MOCK)
    assert o.ok and o.age_s == 10.0 and o.value == {}
    append(sp, event("fault", "du-1", condition="RU temperature high", severity="CRITICAL", interface="gNB01/N1/C2",
                     now=995.0))
    append(sp, event("fault", "du-1", condition="DU link down", severity="MAJOR", interface="gNB03", now=996.0))
    append(sp, event("fault", "du-1", condition="x", severity="MINOR", interface="harbour", now=997.0))
    with sp.open("a") as f:
        f.write('{"event": {"commonEventHeader"')             # a line still being written waits
    o = v.fetch(None, names=MOCK)
    assert o.value[1] == {"active": True, "fault_type": "RU temperature high", "severity": "critical"}
    assert {6, 7, 8} <= set(o.value) and o.value[6]["severity"] == "high" and len(o.value) == 4
    assert o.extra["unmapped"][0]["target"] == "harbour" and o.age_s == 3.0
    with sp.open("a") as f:
        f.write(': "broken"}}\n')                             # ... and if it ends broken, it is counted
    append(sp, event("fault", "du-1", condition="DU link down", severity="NORMAL", interface="gNB03", now=998.0))
    o = v.fetch(None, names=MOCK)
    assert set(o.value) == {1} and o.extra["bad_lines"] == 1 and o.age_s == 2.0
    sp.write_text(json.dumps(event("heartbeat", now=999.0)) + "\n")      # rotated: read from the start
    assert v.fetch(None, names=MOCK).value == {}
    r = Recorded("alarm_fault", {**o.meta(), "value": json.loads(json.dumps(o.value))})
    assert r.fetch(None).value == o.value and r.fetch(None).age_s == 2.0


def test_a_sources_file_is_checked():
    """A sources file with an unknown adapter or a tool without a live adapter is refused."""
    assert load_sources({"sources": {"alarm_fault": {"adapter": "ves", "spool": "x.jsonl"}}})
    with pytest.raises(SourcesError) as e:
        load_sources({"sources": {"alarm_fault": {"adapter": "kafka"}, "energy_pricing": {"adapter": "ves"}}})
    assert "adapter 'kafka'" in str(e.value) and "energy_pricing: no live adapter" in str(e.value)


def _night(tmp_path, monkeypatch, spool_lines, steps=8):
    """Run a mock night with the alarm feed from a spool holding these events; returns the log rows."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    import experiments.common as common
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    sp = tmp_path / "ves.jsonl"
    for ev in spool_lines:
        append(sp, ev)
    run(common.connect_scenario(""), "5 Mbps", steps, llm=FallbackPlanner(), validator_llm=RuleValidator(),
        verbose=False, ops=OpsConfig(), run_dir=tmp_path,
        sources=load_sources({"sources": {"alarm_fault": {"adapter": "ves", "spool": str(sp)}}}))
    return [json.loads(x) for x in (tmp_path / "iterations.jsonl").read_text().splitlines()]


def _replays(tmp_path, rows):
    """Check the run replays at every step from its log, the live source included."""
    from agent.energy_policy.replay import replay
    from agent.ops import OpsConfig
    from agent.policy import DEFAULT_POLICY, policy_record
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "policy": policy_record(DEFAULT_POLICY),
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert same["compared"] == len(rows) and not any(same["steps_differing"].values()), same["examples"]


def test_a_stale_alarm_feed_holds_every_sleep(tmp_path, monkeypatch):
    """An alarm feed silent for an hour holds every sleep, says so in the guidance, logs its age, and the day
    replays.
    """
    import time
    rows = _night(tmp_path, monkeypatch, [event("heartbeat", now=time.time() - 3600)])
    assert all(not [a for a in r["approved_actions"] if a["action"] == "sleep"] for r in rows)
    assert all(r["tool_blocks"]["rule_hits"].get("guard.alarm_feed") for r in rows)
    assert "ALARM FEED STALE: last event" in rows[0]["tool_context_text"]
    assert rows[0]["sources"]["alarm_fault"]["age_s"] >= 3600 and rows[0]["sources"]["alarm_fault"]["ok"]
    _replays(tmp_path, rows)


def test_a_missing_alarm_feed_holds_every_sleep(tmp_path, monkeypatch):
    """No alarm feed at all holds every sleep."""
    rows = _night(tmp_path, monkeypatch, [], steps=4)
    assert all(not r["approved_actions"] for r in rows)
    assert "ALARM FEED DOWN: no spool file" in rows[0]["tool_context_text"]
    assert rows[0]["sources"]["alarm_fault"]["ok"] is False and rows[0]["sources"]["alarm_fault"]["age_s"] is None


def test_an_alarm_from_the_feed_holds_its_cell_and_the_rest_sleeps(tmp_path, monkeypatch):
    """A fault from the live feed blocks its cell only; the rest of the network sleeps, and the day replays.
    """
    import time
    rows = _night(tmp_path, monkeypatch, [event("heartbeat", now=time.time()),
                                          event("fault", "du-1", condition="RU temperature high", severity="MAJOR",
                                                interface="gNB01/N1/C1")])
    slept = {a["cell_id"] for r in rows for a in r["approved_actions"] if a["action"] == "sleep"}
    assert slept and 0 not in slept
    assert all(0 in r["tool_blocks"]["rule_hits"].get("blk.fault", []) for r in rows)
    assert not any(r["tool_blocks"]["rule_hits"].get("guard.alarm_feed") for r in rows)
    assert rows[0]["sources"]["alarm_fault"]["value"] == {"0": {"active": True, "fault_type": "RU temperature high",
                                                               "severity": "high"}}
    _replays(tmp_path, rows)


def test_a_silent_ocudu_cell_is_not_put_to_sleep(tmp_path, monkeypatch):
    """A cell on air whose reports stop reads 0 % PRB, the best-looking cell to sleep. Its measurement is
    infinitely old instead, and blk.pm_stale holds it; without the silence it sleeps at night."""
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from ocudu_rsg import topology
    from ocudu_rsg.scenario import Scenario
    from ocudu_rsg.transport import FakeTransport
    monkeypatch.setenv("RAN_BACKEND", "ocudu")
    topo = topology.load()
    out = {}
    for name, silent in (("silent", {topo.by_name("S1/N1/C1").pci}), ("normal", set())):
        fake = FakeTransport(topo)
        fake.silent = silent
        d = tmp_path / name
        d.mkdir()
        run(Scenario(transport=fake), "5 Mbps", 6, llm=FallbackPlanner(), validator_llm=RuleValidator(),
            verbose=False, run_dir=d)
        out[name] = [json.loads(x) for x in (d / "iterations.jsonl").read_text().splitlines()]
    slept = {k: {a["cell_id"] for r in rows for a in r["approved_actions"] if a["action"] == "sleep"}
             for k, rows in out.items()}
    assert 0 in slept["normal"] and 0 not in slept["silent"] and slept["silent"]
    first = out["silent"][0]
    assert first["pre_kpis"]["per_site"]["S1/C1"]["n1_pm_age_s"] is None
    assert first["pre_kpis"]["per_site"]["S1/C2"]["n1_pm_age_s"] is not None
    assert 0 in first["tool_blocks"]["rule_hits"]["blk.pm_stale"]
