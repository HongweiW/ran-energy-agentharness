"""
Plan step 4: users, uplink, services and terminals as decision inputs, the
user-aware rule group (off by default), the explicit peak-price gate, and the
backends that report the new KPIs.

Role in the harness: the regression tests of plan step 4. They hold that the user-aware rules change nothing
unless switched on, that a missing measurement is said, not read as zero, and that a sleep never moves calls,
priority or URLLC users when the group is on.
"""
from __future__ import annotations

import logging
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent.context import ALL_TOOLS, assemble  # noqa: E402
from agent.energy_policy import PolicyError, default_spec, load_spec, params_for  # noqa: E402
from agent.energy_policy.render import guidance_lines  # noqa: E402
from agent.energy_policy.rules import evaluate  # noqa: E402
from agent.energy_policy.state import build_state  # noqa: E402
from agent.policy import DEFAULT_POLICY, load_policy  # noqa: E402
from experiments.common import _compute_kpis  # noqa: E402
from experiments.ops_report import user_metrics  # noqa: E402
from generators.generate_service_mix import generate  # noqa: E402

ROOT = Path(__file__).parent.parent
SPEC = default_spec()
GROUP = SPEC.groups()["user_aware"]
ON = params_for(replace(DEFAULT_POLICY, user_aware=True))
OFF = params_for(DEFAULT_POLICY)


def _state(cells: dict[int, dict], service: dict | None = None, sleeping=(), peak=False, tp=8.0):
    """Four cells at 5 % PRB unless cells says otherwise; kpi_cells from cells."""
    util = {c: cells.get(c, {}).get("n1_prb", 5.0) for c in range(4)}
    tools = frozenset({"energy_pricing"})
    return build_state(SPEC, cell_ids=list(range(4)), utilization=util, sleeping=list(sleeping),
                       n12_prb={c: cells.get(c, {}).get("n12_prb", 10.0) for c in range(4)}, enabled_tools=tools,
                       tool_data={"energy_pricing": {"current_tier": "peak" if peak else "off_peak"}},
                       role_blocked=None, throughput_mbps=tp, intent_mbps=5.0,
                       kpi_cells={c: {"n1_ues": 2.0, "n12_ues": 3.0, "n1_ul_prb": 2.0, "n12_ul_prb": 5.0,
                                      "p5_qos": 7.0, **cells.get(c, {})} for c in range(4)},
                       service=service)


QUIET = {"voice_ues": 0, "priority_ues": 0, "urllc_ues": 0, "n1_only_share": 0.01, "co_coverage": 1.0}


# ── the switch and the group ─────────────────────────────────────────────────

def test_the_group_is_off_by_default_and_its_rules_are_then_not_evaluated():
    """Off by default, the group's rules are not even evaluated: the candidates are as before."""
    assert not OFF["user_aware"] and ON["user_aware"]
    assert set(GROUP) >= {"cs.ues", "cs.ul_prb", "cs.pair_dl", "blk.voice", "blk.urllc", "wake.pair_ues"}
    assert not {r.id for r in SPEC.active(OFF).enter} & set(GROUP)
    out = evaluate(SPEC, _state({0: {"n1_ues": 40.0}}), OFF)
    assert out.candidates == [0, 1, 2, 3] and not out.skipped
    assert not any(r in out.rule_hits() for r in GROUP)


def test_switched_on_the_rules_hold_cells_out_block_and_wake():
    """Switched on, too many users or uplink hold a cell out, a call or a URLLC slice blocks it, and a
    sleeping cell wakes when its coverage cell's users pass the exit limit (with hysteresis).
    """
    svc = {c: dict(QUIET) for c in range(4)}
    svc[1]["voice_ues"] = 1
    svc[2]["urllc_ues"] = 3
    cells = {0: {"n1_ues": 9.0}, 3: {"n1_ul_prb": 20.0}}
    out = evaluate(SPEC, _state(cells, svc), ON)
    assert out.candidates == []
    assert out.not_met["cs.ues"] == [0] and out.not_met["cs.ul_prb"] == [3]
    assert out.blocked["blk.voice"] == [1] and out.blocked["blk.urllc"] == [2]

    # a sleeping cell wakes (planned) when its coverage cell passes the entry limit + the offset
    asleep = {3: {"n1_prb": 0.0, "n1_ues": 0.0, "n12_ues": 21.0}}
    out = evaluate(SPEC, _state(asleep, {c: dict(QUIET) for c in range(4)}, sleeping=[3]), ON)
    assert out.exits["wake.pair_ues"] == [3] and out.planned_wake == [3]
    asleep[3]["n12_ues"] = 19.0                       # above the entry limit, below the exit: stays asleep
    assert evaluate(SPEC, _state(asleep, {c: dict(QUIET) for c in range(4)}, sleeping=[3]), ON).planned_wake == []


def test_service_counts_are_capped_at_the_cells_users():
    """A cell cannot have more calls than users: service counts are capped by the users measured."""
    svc = {c: dict(QUIET) for c in range(4)}
    svc[0]["voice_ues"] = 3
    st = _state({0: {"n1_ues": 1.2}}, svc)
    assert st.get(0, "cell.voice_ues") == 1
    st = _state({0: {"n1_ues": 0.0}}, svc)
    assert st.get(0, "cell.voice_ues") == 0


def test_an_input_the_backend_does_not_measure_is_skipped_logged_and_said():
    """A rule whose input the backend does not measure is skipped, logged and named in the guidance; it does
    not hold the cell out. A tool switched off is not "skipped".
    """
    st = build_state(SPEC, cell_ids=[0, 1], utilization={0: 5.0, 1: 5.0}, sleeping=[], n12_prb={0: 5.0, 1: 5.0},
                     enabled_tools=frozenset({"energy_pricing"}), tool_data={}, role_blocked=None,
                     throughput_mbps=8.0, intent_mbps=5.0, kpi_cells={0: {}, 1: {}},
                     service={0: dict(QUIET), 1: dict(QUIET)})
    out = evaluate(SPEC, st, ON)
    assert out.candidates == [0, 1]                    # enter rules skip, they do not hold cells out
    assert out.skipped["cs.ues"] == [0, 1] and "blk.voice" not in out.skipped   # the dataset is there
    text = "\n".join(guidance_lines(SPEC, out, st, ON, sleep=out.candidates, wake=[], required=[]))
    assert "Not checked, no measurement: " in text and "cs.ues (cells [0, 1])" in text
    # a rule whose tool the run switched off is not "skipped": that is the ablation, not missing data
    assert "blk.fault" not in out.skipped and "blk.load_shift" not in out.skipped


def test_the_peak_price_gate_is_an_explicit_switch_off_by_default():
    """The PRB gate widens at peak prices only with $widen_gate_at_peak, which is off by default."""
    st = _state({c: {"n1_prb": 18.0} for c in range(4)}, peak=True)
    assert evaluate(SPEC, st, OFF).values["prb_gate"] == 12.0
    assert evaluate(SPEC, st, OFF).candidates == []
    widened = params_for(replace(DEFAULT_POLICY, widen_gate_at_peak=True))
    assert evaluate(SPEC, st, widened).values["prb_gate"] == 25.0
    assert evaluate(SPEC, st, widened).candidates == [0, 1, 2, 3]


def test_a_group_must_name_a_switch_and_cannot_hold_a_safety_rule(tmp_path):
    """A fixed safety rule cannot be put in a group, and a group must name a true/false parameter."""
    import shutil
    folder = tmp_path / "energy"
    shutil.copytree(ROOT / "policies" / "energy", folder)
    path = folder / "rules.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["carrier_sleep"]["block"][0]["group"] = "user_aware"            # blk.fault is fixed
    raw["carrier_sleep"]["enter"][2]["group"] = "ue_sleep_max"          # a number, not a switch
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    with pytest.raises(PolicyError) as e:
        load_spec(folder)
    assert "a fixed safety rule cannot be in a group" in str(e.value)
    assert "group 'ue_sleep_max' must name a true/false parameter" in str(e.value)


def test_the_policy_file_switches_the_group_on():
    """policies/user_aware.yaml turns the group on and leaves the peak gate off."""
    p = load_policy(ROOT / "policies" / "user_aware.yaml")
    assert p.user_aware and not p.widen_gate_at_peak and p.ue_sleep_max == 6.0


def test_default_runs_read_no_service_mix_and_show_no_new_rule():
    """A default run reads no service mix and its guidance shows no new rule; switched on, both appear."""
    kw = dict(timestamp=pd.Timestamp("2024-01-01 03:00"), cell_ids=list(range(4)),
              current_utilization={c: 5.0 for c in range(4)}, enabled_tools=ALL_TOOLS, sleeping_cell_ids=[],
              current_throughput_mbps=8.0, intent_mbps=5.0,
              kpi_cells={c: {"n1_ues": 2.0, "n12_ues": 1.0, "n1_ul_prb": 1.0, "n12_ul_prb": 1.0} for c in range(4)})
    ctx, text = assemble(**kw)
    assert "service_mix" not in ctx and "users ≤" not in text and "rule_skipped" not in ctx["tool_blocks"]
    ctx, text = assemble(**kw, policy=replace(DEFAULT_POLICY, user_aware=True))
    assert "users ≤ 6" in text and "service_mix" in ctx


# ── the service mix ──────────────────────────────────────────────────────────

def test_the_service_mix_is_reproducible_and_carries_one_feature_per_low_cell():
    """The generated service mix is reproducible and puts one feature on each of cells 0-5 (so the 6-cell
    oCUDU copy has them).
    """
    a, b = generate(21, 42), generate(21, 42)
    assert a.equals(b) and len(a) == 21 * 96
    at = lambda h, c: a[(a.timestamp == pd.Timestamp("2024-01-01") + pd.Timedelta(hours=h)) & (a.cell_id == c)].iloc[0]  # noqa: E731
    assert at(2.5, 0).priority_ues == 3 and at(4, 0).priority_ues == 0
    assert at(10, 4).urllc_ues == 2 and at(23, 4).urllc_ues == 0
    assert at(0, 1).n1_only_share == 0.12 and at(0, 2).co_coverage == 0.82


def test_the_tool_reads_the_row_at_the_time_of_day(tmp_path):
    """The tool reads the row for the time of day, whatever the date; a missing file gives nothing."""
    from tools.service_mix import query
    path = tmp_path / "service_mix.csv"
    generate(6, 42).to_csv(path, index=False)
    got = query(pd.Timestamp("2026-12-11 10:07"), path)          # another date: time of day only
    assert sorted(got) == list(range(6)) and got[4]["urllc_ues"] == 2
    assert query("2026-12-11 10:00", tmp_path / "missing.csv") == {}


# ── the backends ─────────────────────────────────────────────────────────────

def test_the_mock_reports_users_and_uplink_and_moves_a_sleeping_cells_users():
    """The mock reports users and uplink per cell and moves a sleeping cell's users to its coverage cell."""
    logging.disable(logging.INFO)
    from mock_rsg.scenario import Scenario
    scn = Scenario("t")
    scn.config["UE_Configuration"]["UE_Groups"][0]["distribution"][0]["ues"] = 100
    sim = scn.simulation()
    sim.start()
    sim.command("turn_off", cell="gNB01/N1/C1")
    sim.run_for("10s")
    k = _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))
    s0, s1 = k["per_site"]["gNB01/C1"], k["per_site"]["gNB01/C2"]
    assert s0["n1_sleeping"] and s0["n1_ues"] == 0.0 and s0["n1_ul_prb"] == 0.0
    assert s0["n12_ues"] > s1["n12_ues"] and s0["n12_ul_prb"] > s1["n12_ul_prb"]
    assert "p5_qos" in s1 and "p5_throughput_mbps" in k


def test_the_ocudu_twin_reports_the_users_the_traffic_model_moves():
    """The oCUDU twin moves a sleeping cell's users to the coverage cell without losing any, and shows the
    uplink-heavy sector.
    """
    logging.disable(logging.INFO)
    from ocudu_rsg.scenario import TwinScenario, Scenario
    from ocudu_rsg.transport import FakeTransport
    from ocudu_rsg import topology
    topo = topology.load()
    live = Scenario.__new__(Scenario)
    live.topo, live.config = topo, {"UE_Configuration": {"UE_Groups": [{"distribution": [{"ues": 100}]}]}}
    twin = TwinScenario(live)
    out = {}
    for asleep in ((), ("S1/N1/C1",)):
        sim = twin.simulation()
        sim.start()
        for c in asleep:
            sim.command("turn_off", cell=c)
        sim.run_for("1s")
        out[asleep] = _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))["per_site"]
    awake, slept = out[()], out[("S1/N1/C1",)]
    assert slept["S1/C1"]["n1_ues"] == 0.0 and slept["S1/C1"]["n12_ues"] > awake["S1/C1"]["n12_ues"]
    total = lambda ps: sum(v["n1_ues"] + v["n12_ues"] for v in ps.values())  # noqa: E731
    assert total(slept) == pytest.approx(total(awake), abs=0.3)           # users move, none vanish
    assert awake["S1/C2"]["n1_ul_prb"] > awake["S1/C1"]["n1_ul_prb"]      # sector 1 is uplink-heavy


def test_a_backend_without_the_columns_gives_no_new_kpis():
    """A backend without user or uplink columns (VIAVI) gives the old KPIs only, not zeros."""
    ue = pd.DataFrame([{"DRB.UEThpDl": 6.0, "Viavi.Cell.Name": "A/N1/C1"}])
    cell = pd.DataFrame([{"Viavi.Cell.Name": "A/N1/C1", "RRU.PrbTotDl": 5.0, "Viavi.isEnergySaving": 0},
                         {"Viavi.Cell.Name": "A/N12/C1", "RRU.PrbTotDl": 9.0, "Viavi.isEnergySaving": 0}])
    k = _compute_kpis(ue, cell)
    # ue_reports counts the UE rows, which every backend has (the per-cell forecast's tracking, step 6)
    assert set(k["per_site"]["A/C1"]) == {"n1_prb", "n12_prb", "avg_qos", "n1_sleeping", "ue_reports"}
    assert "p5_throughput_mbps" not in k


# ── scoring ──────────────────────────────────────────────────────────────────

def test_user_metrics_count_the_users_and_the_protected_users_a_sleep_moves(tmp_path):
    """The user metrics count the users each sleep moved, the sleeps that moved protected users, and the
    5th-percentile throughput.
    """
    path = tmp_path / "service_mix.csv"
    generate(6, 42).to_csv(path, index=False)
    per = lambda ues: {f"S{i}": {"n1_ues": u, "n1_sleeping": False} for i, u in enumerate(ues)}  # noqa: E731
    rows = [{"timestamp": "2024-01-01 10:00", "pre_kpis": {"per_site": per([0, 0, 0, 0, 5.0, 0])},
             "post_kpis": {"p5_throughput_mbps": 6.0},
             "approved_actions": [{"action": "sleep", "cell_id": 4}]},           # URLLC users at 10:00
            {"timestamp": "2024-01-01 23:00", "pre_kpis": {"per_site": per([0.4, 0, 0, 0, 0, 0])},
             "post_kpis": {"p5_throughput_mbps": 4.0},
             "approved_actions": [{"action": "sleep", "cell_id": 0}, {"action": "wake", "cell_id": 4}]}]
    m = user_metrics(rows, 5.0, path)
    assert m == {"users_slept": 5.4, "users_per_sleep": 2.7, "sleeps_with_users": 1, "protected_sleeps": 1,
                 "p5_mbps": 5.0, "p5_below_intent": 1}
    assert user_metrics([{"timestamp": "2024-01-01 10:00", "pre_kpis": {}, "approved_actions": []}], 5.0) == {}
