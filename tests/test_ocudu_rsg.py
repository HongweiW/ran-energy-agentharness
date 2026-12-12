"""
Tests for the oCUDU backend (ocudu_rsg/) on its offline FakeTransport.
No oCUDU, VIAVI or LLM endpoint needed.

Role in the harness: the backend drives a real network, where a mistake
locks the wrong cell or probes the network during Sim 1. These tests pin
the commands it sends (and does not send) and that the runners work on it
unchanged.

Run from the project root:
    python -m pytest tests/test_ocudu_rsg.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from experiments.common import make_sim_fns  # noqa: E402
from ocudu_rsg import topology  # noqa: E402
from ocudu_rsg.scenario import Scenario, parse_reports  # noqa: E402
from ocudu_rsg.traffic import du_traffic_command, users_per_cell  # noqa: E402
from ocudu_rsg.transport import FakeTransport  # noqa: E402


@pytest.fixture
def scn():
    """An oCUDU scenario over FakeTransport: the live code paths with the commands logged, no network."""
    topo = topology.load()
    return Scenario(transport=FakeTransport(topo))


def _cell_cmds(scn):
    """The cell switch commands the scenario sent, in order."""
    return [c for c in scn.transport.log if c["cmd"] in ("cell_deactivate", "cell_activate")]


def test_topology_ids():
    """NCI follows oCUDU's gnb_id << (36 - bits) | sector_id; the DU order is PCI order."""
    t = topology.load()
    assert len(t.n1) == 6 and len(t.n12) == 6
    c = t.by_name("S1/N1/C1")
    assert c.nci == (411 << 14) | 0 and c.du_index == 0
    assert t.by_name("S2/N12/C3").du_index == 11


def test_users_conserved_when_cells_sleep():
    """Sleeping moves users to neighbours / N12, it never loses or adds any."""
    t = topology.load()
    total = sum(users_per_cell(t, 1.0, set()).values())
    asleep = {"S1/N1/C1", "S1/N1/C2", "S2/N1/C3"}
    moved = users_per_cell(t, 1.0, asleep)
    assert sum(moved.values()) == pytest.approx(total)
    assert all(moved[n] == 0 for n in asleep)


def test_test_mode_command_shape():
    """One active count per DU cell, one DL rate per test-UE slot, nothing on locked cells."""
    t = topology.load()
    users = users_per_cell(t, 2.0, {"S1/N1/C1"})
    cmd = du_traffic_command(t, users, {"S1/N1/C1"})
    assert len(cmd["active_ues"]) == 12 and len(cmd["dl_mbps"]) == 12 * t.test_ues_per_cell
    assert cmd["active_ues"][0] == 0
    for c in t.cells:                    # offered = users x per-user rate
        n = cmd["active_ues"][c.du_index]
        lo = c.du_index * t.test_ues_per_cell
        assert sum(cmd["dl_mbps"][lo:lo + n]) == pytest.approx(
            users[c.name] * t.user_rate_mbps * (c.name != "S1/N1/C1"), rel=1e-3)


def test_parse_reports_prb_over_dl_slots():
    """PRB % averages only TDD slots that carried PDSCH, and per-user throughput divides by users."""
    t = topology.load()
    rep = [{"cells": [{"cell_metrics": {"pci": 1, "pdsch_prbs_used_per_tdd_slot_idx": [136.5] * 6 + [0] * 4},
                       "ue_list": [{"dl_brate": 40e6}, {"dl_brate": 40e6}]}]}]
    ue, cell = parse_reports(t, rep, {"S1/N1/C1": 10.0}, set())
    assert cell.set_index("Viavi.Cell.Name").loc["S1/N1/C1", "RRU.PrbTotDl"] == 50.0
    assert len(ue) == 10 and ue["DRB.UEThpDl"].iloc[0] == pytest.approx(8.0)


def test_sim1_runs_on_twin_and_sim2_locks(scn):
    """Sim 1 never touches the network; Sim 2 deactivates, and a later wake activates before moving traffic."""
    test_fn, apply_fn, set_ts = make_sim_fns(scn)
    set_ts(pd.Timestamp("2026-01-01 03:00"))
    scn.transport.log.clear()

    _, k1 = test_fn([{"cell_id": 0, "action": "sleep"}])
    assert _cell_cmds(scn) == [] and k1["extra"] == {"predicted_by": "twin"}
    assert k1["per_site"]["S1/C1"]["n1_sleeping"] is True

    _, k2 = apply_fn([{"cell_id": 0, "action": "sleep"}])
    assert [c["cmd"] for c in _cell_cmds(scn)] == ["cell_deactivate"]
    assert set(k2["extra"]["twin_error"]) == {"throughput_mbps", "n1_prb_mae", "per_sector"}   # Sim 1 vs Sim 2
    assert set(k2["extra"]["twin_error"]["per_sector"]) == set(k2["per_site"])
    assert k2["per_site"]["S1/C1"]["n1_sleeping"] and k2["per_site"]["S1/C1"]["n1_prb"] == 0.0
    assert "server_power" in k2["extra"]

    scn.transport.log.clear()
    _, k3 = test_fn([])                  # an observation replays the state: no command
    assert _cell_cmds(scn) == [] and k3["sleeping_cells"] == 1

    scn.transport.log.clear()
    apply_fn([{"cell_id": 0, "action": "wake"}])
    cmds = [c["cmd"] for c in scn.transport.log]
    assert cmds[0] == "cell_activate" and cmds[1] == "test_mode_traffic_set"


def test_twin_learns_capacity(scn):
    """The twin refits a cell's capacity from what the network measured."""
    test_fn, apply_fn, set_ts = make_sim_fns(scn)
    set_ts(pd.Timestamp("2026-01-01 19:00"))    # Evening_1, 2.0x
    before = dict(scn.twin.capacity)
    scn.transport.topo.layers["N12"]["dl_capacity_mbps"] = 200   # the "real" N12 is narrower than the twin's 300
    for _ in range(6):
        test_fn([])
    # S1/N12/C2 runs at ~50 % PRB; the twin does not learn from a saturated cell (PRB ≥ 99 %)
    assert scn.twin.capacity["S1/N12/C2"] < before["S1/N12/C2"]


def test_full_loop_on_fake_ocudu(tmp_path, scn):
    """The VTZ runner runs on the oCUDU backend unchanged (stand-in LLMs) and logs the backend."""
    import os
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    os.environ["RAN_BACKEND"] = "ocudu"
    try:
        results = run(scn, "5 Mbps", 8, llm=FallbackPlanner(), validator_llm=RuleValidator(),
                      run_dir=tmp_path)
    finally:
        os.environ.pop("RAN_BACKEND")
    assert len(results) == 8
    rows = [json.loads(x) for x in (tmp_path / "iterations.jsonl").read_text().splitlines()]
    assert rows[0]["pre_kpis"]["total_cells"] == 12
    assert any(r["post_kpis"]["sleeping_cells"] > 0 for r in rows)    # night: cells do sleep


# ── users from the geo twin (docs/DATA_LAYER_PLAN.md step 5) ────────────────

def test_geo_users_follow_the_twins_people_and_signal():
    """OCUDU_USERS=geo: each oCUDU cell serves what its twin cell serves (S1 = gNB01, S2 = gNB04), scaled to
    the topology's users per sector; the night is nearly empty, the morning is not; a sleeping cell's users go
    where the twin sends them, and each active test UE gets a CQI and rank of the twin's users."""
    import pandas as pd
    from geo_twin.twin import Twin
    from ocudu_rsg.geo_users import GeoUsers
    t = topology.load()
    g = GeoUsers(t, Twin(day="reference"))
    assert g.to_twin["S2/N12/C3"] == "gNB04/N12/C3"
    day = pd.Timestamp.now().normalize()
    night = g.users(day + pd.Timedelta(hours=3), 0.1, set())
    morning = g.users(day + pd.Timedelta(hours=10), 1.0, set())
    assert sum(morning.values()) > 5 * sum(night.values()) > 0
    assert len({round(v) for k, v in morning.items() if "/N1/" in k}) >= 4          # not one weight per sector
    busy = max((c.name for c in t.n1), key=lambda n: morning[n])
    after = g.users(day + pd.Timedelta(hours=10), 1.0, {busy})
    assert after[busy] == 0.0
    assert sum(after.values()) <= sum(morning.values()) + 1e-6                       # some leave for other sites
    assert sum(after.values()) > sum(morning.values()) - morning[busy] + 1          # most stay in the lab
    csi = g.last_csi
    assert csi and all(1 <= q <= 15 and r in (1, 2) for v in csi.values() for q, r in v)
    cmd = du_traffic_command(t, after, {busy}, csi)
    n = t.test_ues_per_cell
    assert len(cmd["cqi"]) == len(cmd["dl_mbps"]) == n * len(t.cells)
    for c in t.cells:
        k = c.du_index
        active = cmd["active_ues"][k]
        assert all(q > 0 for q in cmd["cqi"][k * n:k * n + active]) and not any(cmd["cqi"][k * n + active:(k + 1) * n])
    assert "cqi" not in du_traffic_command(t, after, {busy})


def test_ocudu_users_mode_is_checked(monkeypatch):
    """OCUDU_USERS takes topology (default) or geo; anything else is refused."""
    monkeypatch.setenv("OCUDU_FAKE", "1")
    monkeypatch.setenv("OCUDU_USERS", "nope")
    from ocudu_rsg.scenario import Scenario
    with pytest.raises(ValueError, match="OCUDU_USERS"):
        Scenario()
    monkeypatch.setenv("OCUDU_USERS", "geo")
    assert Scenario().geo is not None
