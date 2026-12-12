"""Plan step 6: per-cell forecast and policy.

Local schedules in the traffic profiles, the per-cell quantile forecaster, the
per_cell rules (surge and slow sector per cell, the scoped throughput guard and
QoS wakes), the ops layer per cell, the overrides folder and `learn`, and the
local-event score.

Role in the harness: the regression tests of plan step 6. They hold that a local event (a stadium match) is
handled on its own cells only, that the rest of the network decides as before, and that a sector override
changes only its sectors.
"""
from __future__ import annotations

import json
import shutil

import pandas as pd
import pytest

from agent.energy_policy.rules import evaluate
from agent.energy_policy.spec import PolicyError, load_spec
from agent.energy_policy.state import build_state
from agent.policy import DEFAULT_POLICY, load_policy
from tools.traffic_prediction import CellForecaster, query
from tools.traffic_profile import cell_phases, load, local_multipliers

DAY = pd.Timestamp("2026-12-11")
STADIUM = load("stadium_local")


def at(h: int, m: int = 0) -> pd.Timestamp:
    """A time on the reference day."""
    return DAY + pd.Timedelta(hours=h, minutes=m)


# ── profiles ─────────────────────────────────────────────────────────────────

def test_a_local_schedule_moves_only_its_cells():
    """A profile's local schedule multiplies only its cells' users and only in its hours; the network-wide
    profiles have none.
    """
    assert STADIUM["local"][0]["cells"] == [4, 5]
    assert local_multipliers(12, STADIUM) == {}
    assert local_multipliers(13, STADIUM) == {4: 3.0, 5: 3.0}
    assert local_multipliers(14, STADIUM) == {4: 5.0, 5: 5.0}
    assert local_multipliers(17, STADIUM) == {}
    assert cell_phases(STADIUM, 0) is STADIUM["phases"]
    assert load("weekday")["local"] == [] and load("stadium_event")["local"] == []


def test_a_local_schedule_must_tile_the_day(tmp_path):
    """A local schedule with a gap in the day is refused."""
    bad = tmp_path / "bad.yaml"
    bad.write_text("phases: [{name: All, start_hour: 0, duration_hours: 24, ue_ratio: 1.0}]\n"
                   "local: [{cells: [1], phases: [{name: A, start_hour: 0, duration_hours: 20, ue_ratio: 1.0}]}]\n")
    with pytest.raises(ValueError, match="end at hour 20"):
        load(str(bad))


# ── the forecaster ───────────────────────────────────────────────────────────

def test_the_cell_forecast_sees_the_stadium_and_matches_the_network_elsewhere():
    """The per-cell forecast sees the stadium surge on its two cells, gives every other cell the network's
    surge, and honours a sector's own surge ratio.
    """
    f = CellForecaster(profile=STADIUM)
    q = f.query(at(12, 30), list(range(21)), horizon=3)
    assert {c for c, v in q.items() if v["surge_step"]} == {4, 5}
    assert q[4]["surge_step"] == 2 and q[4]["local"] and not q[0]["local"]
    assert q[4]["p90"][-1] == pytest.approx(q[4]["p50"][-1] * 1.2)
    # on the network's schedule a cell has the network forecast's surge, at 17:30 and 07:15 alike
    for ts in (at(17, 30), at(7, 15)):
        net = query(ts, horizon=3)
        assert all(v["surge_step"] == net["surge_step"] for v in f.query(ts, list(range(21))).values())
    # a sector's own surge ratio (an override)
    q = f.query(at(16, 45), [4], horizon=3, surge_ratio=1.5, surge_ratio_by_cell={4: 1.2})
    assert q[4]["surge_step"] is None          # 0.5 → 0.5 at 17:00, no rise at all


def test_the_forecast_loses_confidence_after_a_miss_and_regains_it():
    """A forecast that missed loses confidence (so deep sleep is not risked) and regains it after a window of
    good steps; an empty measurement is ignored.
    """
    f = CellForecaster(profile=load("weekday"), tol=0.25, window=4)
    for i, users in enumerate([100, 100, 100]):               # afternoon, as forecast
        f.observe(at(16, 15 * i), users)
    assert f.confident and f.error == 0.0
    f.observe(at(16, 45), 300)                                # ×3 where the forecast said ×1
    assert not f.confident and f.error == pytest.approx(2.0)
    assert f.query(at(16, 45), [0])[0]["confident"] is False
    for k in range(4):                                        # it tracks again for a window
        f.observe(at(17, 15 * k), 300)
    assert f.confident
    f.observe(at(18, 0), 0)                                   # nothing measured: ignored
    assert f.confident


# ── the simulators ───────────────────────────────────────────────────────────

def _mock_reports(ratio: float, mult: dict, sleep=()):
    """The mock's UE reports at this load with local multipliers and cells asleep; returns the module, the
    table and each cell's mean throughput.
    """
    from mock_rsg import scenario as ms
    scn = ms.Scenario("ai_rsg_config/config.conf", "mock://")
    sim = ms.MockSimulation("t", int(200 * ratio), ms._calibrated_profile(scn.calibration, ratio), mult,
                            scn.calibration)
    sim.start()
    for c in sleep:
        sim.command("turn_off", cell=ms._N1_NAMES[c])
    sim.run_for("1s")
    ue = sim.query("UEReports")
    return ms, ue, ue.groupby("Viavi.Cell.Name")["DRB.UEThpDl"].mean()


def test_the_mock_serves_a_local_event_at_its_own_level():
    """On the mock the event's users come on top and slow only their cells; sleeping elsewhere does not push
    users onto them; sleeping the event cell moves its users to the slower coverage cell.
    """
    ms, ue, tp = _mock_reports(0.5, {4: 5.0, 5: 5.0})
    assert len(ue) == 100 + 2 * round(100 / 21 * 4)           # the event's users come on top
    assert tp[ms._N1_NAMES[4]] < 3.0 < 6.5 < tp[ms._N1_NAMES[0]]
    _, _, tp_others = _mock_reports(0.5, {4: 5.0, 5: 5.0}, sleep=(0, 1))
    assert tp_others[ms._N1_NAMES[4]] == pytest.approx(tp[ms._N1_NAMES[4]], rel=0.03)   # no users pushed onto it
    _, _, tp_own = _mock_reports(0.5, {4: 5.0, 5: 5.0}, sleep=(4,))
    assert tp_own[ms._N12_NAMES[4]] < tp[ms._N1_NAMES[4]]   # its users on the coverage cell, slower


def test_ocudu_scales_a_sectors_users():
    """On oCUDU a local multiplier scales only that sector's users."""
    from ocudu_rsg import topology
    from ocudu_rsg.traffic import users_per_cell
    topo = topology.load(None)
    base = users_per_cell(topo, 0.5, set())
    local = users_per_cell(topo, 0.5, set(), {4: 5.0})
    n1 = {c.sector_idx: c.name for c in topo.n1}
    assert local[n1[4]] == pytest.approx(5 * base[n1[4]]) and local[n1[0]] == base[n1[0]]


# ── the rules ────────────────────────────────────────────────────────────────

def _state(spec, *, sleeping=(), tp=6.0, sector_tp=None, cell_fc=None, util=None, sector=6.0):
    """The policy state of the 21-cell network at 12:30, with sector throughputs and an optional per-cell
    forecast.
    """
    cells = list(range(21))
    kpi = {c: {"n1_prb": 5.0, "n12_prb": 10.0, "avg_qos": (sector_tp or {}).get(c, sector), "ue_reports": 5,
               "n1_sleeping": c in sleeping} for c in cells}
    tools = frozenset({"traffic_forecast", "interference"})
    data = {"traffic_forecast": query(at(12, 30)), "interference": {}}
    if cell_fc is not None:
        data["cell_forecast"] = cell_fc
    return build_state(spec, cell_ids=cells, utilization=util or {c: 5.0 for c in cells}, sleeping=list(sleeping),
                       n12_prb={c: 10.0 for c in cells}, enabled_tools=tools, tool_data=data, role_blocked=None,
                       throughput_mbps=tp, intent_mbps=5.0, kpi_cells=kpi, names={c: f"S/C{c}" for c in cells})


def _params(spec, **kw):
    """The rule parameters with policy fields replaced by keyword."""
    from dataclasses import replace

    from agent.energy_policy import params_for
    return params_for(replace(DEFAULT_POLICY, **kw), spec=spec)


def test_a_local_surge_blocks_and_wakes_its_own_cells_only():
    """With $per_cell on, a local surge blocks and wakes its own cells only; with it off the rules behave as
    before.
    """
    spec = load_spec()
    fc = CellForecaster(profile=STADIUM).query(at(12, 30), list(range(21)))
    out = evaluate(spec, _state(spec, sleeping=(5, 9), cell_fc=fc), _params(spec, per_cell=True))
    assert out.blocked["blk.cell_surge"] == [4, 5] and not out.blocked.get("blk.surge")
    assert out.exits["wake.cell_surge"] == [5] and 9 not in out.planned_wake
    assert 4 not in out.candidates and 0 in out.candidates
    off = evaluate(spec, _state(spec, sleeping=(5, 9), cell_fc=fc), _params(spec))
    assert "blk.cell_surge" not in off.blocked and 4 in off.candidates      # the switch off: as before


def test_the_guard_holds_the_network_only_for_a_shortfall_that_is_not_local():
    """A shortfall caused by two slow sectors blocks only them; one spread over the network stops every sleep.
    """
    spec = load_spec()
    slow = {4: 2.8, 5: 2.8}                       # the mean is 5.45, under the 5.5 floor; the median 6.0
    on, off = _params(spec, per_cell=True), _params(spec)
    local = evaluate(spec, _state(spec, tp=5.45, sector_tp=slow), on)
    assert "guard.throughput" not in local.guards and local.blocked["blk.slow_sector"] == [4, 5]
    assert set(local.candidates) == set(range(21)) - {4, 5}
    assert "guard.throughput" in evaluate(spec, _state(spec, tp=5.45, sector_tp=slow), off).guards
    wide = evaluate(spec, _state(spec, tp=5.3, sector_tp={c: 5.3 for c in range(21)}), on)
    assert "guard.throughput" in wide.guards and wide.candidates == []


def test_the_qos_wakes_are_scoped_to_the_slow_sectors_when_the_shortfall_is_local():
    """QoS wakes go only to the slow sectors when the shortfall is local, to all candidates when it is wide or
    unknown.
    """
    from agent.harness import scope_qos_wakes
    kpi = {c: {"avg_qos": 6.0, "ue_reports": 3} for c in range(6)}
    kpi[4] = {"avg_qos": 3.0, "ue_reports": 3}
    kpi[2] = {"avg_qos": 0.0}                     # asleep, no users measured
    assert scope_qos_wakes([2, 4], kpi, 5.0) == [4]
    assert scope_qos_wakes([2, 4], {c: {"avg_qos": 4.0, "ue_reports": 3} for c in range(6)}, 5.0) == [2, 4]
    assert scope_qos_wakes([2, 4], None, 5.0) == [2, 4]


# ── the ops layer ────────────────────────────────────────────────────────────

def test_ops_holds_a_sleep_its_own_forecast_ends_soon_and_deep_needs_confidence():
    """The ops layer holds a sleep its cell's own forecast would end soon, and puts a cell whose forecast is
    not confident into light sleep only.
    """
    from agent.ops import OpsConfig, OpsLayer
    layer = OpsLayer(OpsConfig(sleep_entry_steps=1), 5.0)
    layer.begin_step(1, at(23, 0), {"per_site": {f"S{c // 3}/C{c % 3}": {} for c in range(6)}}, [])
    flat = [0.1] * 40
    layer.forecast_cells = {c: (0.1, flat, flat, True, 1.5) for c in range(6)}
    layer.forecast_cells[4] = (0.1, [0.1, 0.5] + flat, [0.1, 0.5] + flat, True, 1.5)   # its own surge in 2
    layer.forecast_cells[3] = (0.1, flat, flat, False, 1.5)                            # not confident
    sh = layer.shape(list(range(6)), [0, 3, 4], [], None, {c: 1.0 for c in range(6)}, set(), 1.5)
    assert sh.held_rule.get(4) == "cc.short_sleep" and sh.sleep == [0, 3]
    assert sh.depth == {0: "deep", 3: "light"}


# ── overrides ────────────────────────────────────────────────────────────────

def _folder(tmp_path, text: str):
    """A copy of the policy folder whose only override is the given YAML text."""
    from agent.energy_policy.spec import POLICY_DIR
    dst = tmp_path / "energy"
    shutil.copytree(POLICY_DIR, dst)
    for f in (dst / "overrides").glob("*.yaml"):
        f.unlink()
    (dst / "overrides" / "x.yaml").write_text(text)
    return dst


def test_the_shipped_override_is_off_and_valid():
    """The shipped override loads, is disabled and changes nothing."""
    spec = load_spec()
    (o,) = spec.overrides
    assert o.enabled is False and o.group == "per_cell" and "gNB02/C2" in o.sectors
    assert spec.cell_params({"per_cell": True}, "gNB02/C2") is None


def test_an_override_changes_its_sectors_rules_only(tmp_path):
    """An override changes the rules for its sectors only."""
    spec = load_spec(_folder(tmp_path, "sectors: [S/C3]\nparams: {prb_sleep_threshold: 5.0}\n"))
    st = _state(spec, util={c: 6.0 for c in range(21)})
    out = evaluate(spec, st, _params(spec))
    assert 3 not in out.candidates and 2 in out.candidates          # 6 % < 12 % everywhere, not < 5 % for S/C3
    assert out.not_met["cs.prb_gate"] == [3]
    assert spec.cell_params({"prb_sleep_threshold": 12.0}, "S/C3")["prb_sleep_threshold"] == 5.0
    assert spec.cell_params({"prb_sleep_threshold": 12.0}, "S/C4") is None


def test_an_override_with_a_group_applies_only_while_its_switch_is_on(tmp_path):
    """An override in a group applies only while that group's switch is on."""
    spec = load_spec(_folder(tmp_path, "sectors: [S/C3]\nparams: {prb_sleep_threshold: 5.0}\ngroup: per_cell\n"))
    assert spec.cell_params({"per_cell": False}, "S/C3") is None
    assert spec.cell_params({"per_cell": True}, "S/C3") == {"per_cell": True, "prb_sleep_threshold": 5.0}


@pytest.mark.parametrize("text,msg", [
    ("sectors: [A/C1]\nparams: {user_aware: true}\n", "cannot differ per sector"),
    ("sectors: [A/C1]\nparams: {nonsense: 1}\n", "unknown parameter nonsense"),
    ("sectors: [A/C1]\nparams: {prb_sleep_threshold: 500}\n", "outside"),
    ("sectors: []\nparams: {prb_sleep_threshold: 5}\n", "sectors must be"),
    ("sectors: [A/C1]\nparams: {prb_sleep_threshold: 5}\ngroup: nope\n", "group 'nope'"),
])
def test_a_bad_override_is_refused(tmp_path, text, msg):
    """An override that sets a switch, an unknown or out-of-bounds parameter, no sectors or an unknown group
    is refused.
    """
    with pytest.raises(PolicyError, match=msg):
        load_spec(_folder(tmp_path, text))


def _run(tmp_path, name: str, rows: list[dict]):
    """Write rows as a run folder's iterations.jsonl; returns the folder."""
    d = tmp_path / name
    d.mkdir()
    (d / "iterations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(d)


def test_learn_proposes_overrides_for_troubled_sectors_not_network_events(tmp_path):
    """`learn` proposes a disabled, stricter override for a sector with repeat trouble, and ignores events
    that hit the whole network.
    """
    from agent.energy_policy.__main__ import learn
    per_site = {f"S{i // 3}/C{i % 3}": {} for i in range(6)}
    rows = [{"pre_kpis": {"per_site": per_site}, "ops": {"rollback": {"4": "x"}}},
            {"pre_kpis": {"per_site": per_site}, "ops": {"late_wakes": [4]}},
            {"pre_kpis": {"per_site": per_site}, "ops": {"rollback": {str(c): "x" for c in range(5)}}}]
    p = learn([_run(tmp_path, "a", rows)])
    assert p["sectors"] == ["S1/C1"] and p["enabled"] is False
    assert p["params"]["prb_sleep_threshold"] == DEFAULT_POLICY.prb_sleep_threshold / 2
    assert "1 late_wake" in p["doc"] and "1 rollback" in p["doc"]
    assert learn([_run(tmp_path, "b", rows[2:])]) is None


# ── scoring ──────────────────────────────────────────────────────────────────

def test_the_local_event_score_names_the_cells_touched():
    """The local-event score counts the cells touched in the event's window, those outside the event, guard
    steps and sector violations.
    """
    from experiments.ops_report import event_window, local_event
    cells, steps = event_window(STADIUM)
    assert cells == [4, 5] and steps == list(range(52, 68))
    per_site = {f"S/C{c:02d}": {"avg_qos": 6.0, "ue_reports": 3, "n1_sleeping": False} for c in range(21)}
    slow = {**per_site, "S/C04": {"avg_qos": 3.0, "ue_reports": 3, "n1_sleeping": False}}
    rows = [{"approved_actions": [], "tool_blocks": {}, "pre_kpis": {"per_site": per_site}} for _ in range(96)]
    rows[50]["approved_actions"] = [{"cell_id": 5, "action": "wake"}]            # ahead of it
    rows[53]["tool_blocks"] = {"rule_hits": {"blk.cell_surge": [4, 5], "guard.throughput": True}}
    rows[54]["pre_kpis"] = {"per_site": slow}
    rows[60]["approved_actions"] = [{"cell_id": 9, "action": "wake"}]
    got = local_event(rows, cells, steps, 5.0)
    assert got == {"event_cells": [4, 5, 9], "event_others": [9], "event_guard_steps": 1,
                   "event_sector_viol": 1, "event_cells_asleep": 0}


def test_the_per_cell_policy_file_switches_it_on():
    """policies/per_cell.yaml turns $per_cell on; the default keeps it off."""
    assert load_policy("policies/per_cell.yaml").per_cell is True and DEFAULT_POLICY.per_cell is False


def test_a_per_cell_stadium_day_holds_only_the_stadium_and_replays_step_for_step(tmp_path, monkeypatch):
    """The stand-in day on stadium_local with per_cell on: the stadium cells are woken ahead of the
    match and held through it, no other cell is held by a surge or throughput rule, and the replay
    of its own policy matches at every step."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    monkeypatch.setenv("TRAFFIC_PROFILE", "stadium_local")
    import experiments.common as common
    import tools.traffic_prediction as tp
    from agent.energy_policy.replay import replay
    from agent.ops import OpsConfig
    from agent.policy import policy_record
    from experiments.full_harness_vtzcycle import run
    from experiments.ops_report import event_window, local_event
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    monkeypatch.setattr(common, "_TRAFFIC_PROFILES", STADIUM["phases"])
    monkeypatch.setattr(common, "_ACTIVE_PROFILE", STADIUM)
    monkeypatch.setattr(tp, "_TRAFFIC_PROFILES", STADIUM["phases"])

    pol = load_policy("policies/per_cell.yaml")
    rows = run(common.connect_scenario(""), "5 Mbps", 72, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig(), policy=pol)
    cells, steps = event_window(STADIUM)
    ev = local_event(rows, cells, steps, 5.0)
    assert ev["event_others"] == [] and ev["event_guard_steps"] == 0 and ev["event_cells_asleep"] == 0
    assert any("Local forecast" in r["tool_context_text"] for r in rows)
    assert {c for r in rows for c in (r["tool_blocks"].get("cell_surge") or {})} >= {"4", "5"}
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "traffic_profile": "stadium_local",
                                                          "policy": policy_record(pol),
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert not any(same["steps_differing"].values()), same["examples"]
