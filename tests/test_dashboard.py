"""
Tests for the demo dashboard's data layer and what it relies on: selectable
traffic profiles (tools/traffic_profile.py), the mock's blend between
calibrated traffic levels (mock_rsg/scenario.py), run normalisation
(dashboard/runs.py) and the launcher's argument checks (dashboard/server.py).
No network, browser or LLM needed.

Run from the project root:
    python -m pytest tests/test_dashboard.py

Role in the harness: what the demo dashboard shows must match the runs; these tests guard the data layer under
it and the traffic schedule every backend shares.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from dashboard.runs import LOAD_SLOPE_W, P0_W, P_SLEEP_W, normalize  # noqa: E402
from mock_rsg.scenario import _calibrated_profile, calibrated_throughput  # noqa: E402
from tools import traffic_profile  # noqa: E402


# ── traffic profiles ─────────────────────────────────────────────────────────

def test_default_profile_is_the_published_weekday_schedule(monkeypatch):
    """Without TRAFFIC_PROFILE the schedule is the published weekday, which every result so far was run on."""
    monkeypatch.delenv("TRAFFIC_PROFILE", raising=False)
    phases = traffic_profile.active_profiles()
    assert [p["ue_ratio"] for p in phases] == [0.1, 1.5, 1.0, 0.5, 2.0, 1.0, 0.1]
    assert traffic_profile.active_name() == "weekday"


def test_every_shipped_profile_covers_the_day():
    """Every shipped traffic profile tiles all 24 hours."""
    ids = [p["id"] for p in traffic_profile.available()]
    assert ids[0] == "weekday" and "stadium_event" in ids and "weekend" in ids
    for p in traffic_profile.available():
        assert sum(ph["duration_hours"] for ph in p["phases"]) == 24


def test_traffic_profile_env_selects_a_file(monkeypatch):
    """TRAFFIC_PROFILE switches the schedule (the stadium peak at 2.5x)."""
    monkeypatch.setenv("TRAFFIC_PROFILE", "stadium_event")
    assert max(p["ue_ratio"] for p in traffic_profile.active_profiles()) == 2.5


def test_a_profile_with_a_gap_is_refused(tmp_path):
    """A profile with a gap in the day is refused when loaded, not run with missing hours."""
    bad = tmp_path / "gap.yaml"
    bad.write_text("phases:\n  - {name: A, start_hour: 0, duration_hours: 10, ue_ratio: 1}\n"
                   "  - {name: B, start_hour: 12, duration_hours: 12, ue_ratio: 1}\n")
    with pytest.raises(ValueError, match="must start at hour 10"):
        traffic_profile.load(str(bad))


# ── mock: ratios between the calibrated levels ───────────────────────────────

CAL = {"profiles": {
    "1": {"tp_by_sleeping_mbps": {"0": 6.0}, "tp_drop_per_sleeping": 0.1, "n1_prb": [20.0, None]},
    "2": {"tp_by_sleeping_mbps": {"0": 4.0}, "tp_drop_per_sleeping": 0.1, "n1_prb": [40.0, 10.0]},
}}


def test_a_calibrated_ratio_is_used_as_it_is():
    """A load level VIAVI was calibrated at is used without blending."""
    assert _calibrated_profile(CAL, 1.02) is CAL["profiles"]["1"]


def test_a_ratio_between_levels_blends_them():
    """A level between two calibrated ones blends their throughput and PRB; a cell missing in one level stays
    uncalibrated.
    """
    p = _calibrated_profile(CAL, 1.5)
    assert abs(calibrated_throughput(p, 0) - 5.0) < 1e-9
    assert p["n1_prb"] == [30.0, None]          # a cell missing in one level stays uncalibrated


def test_a_ratio_past_the_highest_level_extrapolates_and_clamps_prb():
    """A level past the highest calibrated one extrapolates (PRB clamped to 100 %), and one below the lowest
    is clamped to it.
    """
    p = _calibrated_profile(CAL, 4.0)
    assert abs(calibrated_throughput(p, 0) - 0.0) < 1e-9     # 4.0 - 2 x 2.0
    assert p["n1_prb"][0] == 80.0
    assert _calibrated_profile(CAL, 0.05) is CAL["profiles"]["1"]   # below the lowest: clamped


# ── run normalisation ────────────────────────────────────────────────────────

def _state(sleep_c2: bool, tp: float) -> dict:
    """A two-sector KPI snapshot, the second sector's N1 asleep or not."""
    return {"avg_throughput_mbps": tp, "sleeping_cells": int(sleep_c2), "total_cells": 4,
            "per_site": {"S1/C1": {"n1_prb": 50.0, "n12_prb": 10.0, "avg_qos": tp, "n1_sleeping": False},
                         "S1/C2": {"n1_prb": 0.0, "n12_prb": 20.0, "avg_qos": 0.0, "n1_sleeping": sleep_c2}}}


def test_normalize_reads_rows_with_and_without_timestamps(tmp_path):
    """Old log rows without timestamps and new ones are both normalised: times, phases, sector names for cell
    ids, QoS, modelled power and the run's metrics.
    """
    (tmp_path / "run_config.json").write_text(json.dumps(
        {"condition": "full_harness_vtzcycle", "intent": "5 Mbps", "iterations": 2, "backend": "mock"}))
    rows = [
        # an old-style row: no timestamp, no pre_kpis (step 1 is 00:00)
        {"iteration": 1, "proposed_actions": [], "approved_actions": [], "rejected_actions": [],
         "post_kpis": _state(False, 6.0)},
        {"iteration": 2, "timestamp": "2026-01-01 00:15:00", "pre_kpis": _state(False, 6.0),
         "proposed_actions": [{"action": "sleep", "cell_id": 1, "reason": "low PRB"}],
         "approved_actions": [{"action": "sleep", "cell_id": 1, "reason": "low PRB"}], "rejected_actions": [],
         "post_kpis": _state(True, 4.0), "sim1_summary": "predicted", "tool_context_text": "ctx"},
    ]
    (tmp_path / "iterations.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    run = normalize(tmp_path)
    m, s = run["meta"], run["steps"]
    assert m["kind"] == "full" and m["backend"] == "mock" and m["cell_keys"] == ["S1/C1", "S1/C2"]
    assert [x["minute"] for x in s] == [0, 15] and s[0]["phase"] == "Night"
    assert s[1]["approved"][0]["cell"] == "S1/C2"           # cell_id resolved to the sector key
    assert s[1]["qos_ok"] is False and s[1]["asleep"] == 1
    assert s[1]["sim1_summary"] == "predicted" and s[0]["sim1_summary"] is None
    # modelled power: awake N1 at 50 %, sleeping N1, and two N12 cells
    expect = (P0_W + LOAD_SLOPE_W * 0.5) + P_SLEEP_W + (P0_W + LOAD_SLOPE_W * 0.1) + (P0_W + LOAD_SLOPE_W * 0.2)
    assert abs(s[1]["ran_w"] - expect) < 0.11
    assert abs(s[1]["ran_allon_w"] - s[1]["ran_w"] - (P0_W - P_SLEEP_W)) < 0.11
    assert m["metrics"]["switches"] == 1 and m["metrics"]["avoidable_violation_rate"] == 0.5
    assert normalize(tmp_path, since=1)["steps"][0]["i"] == 2


def test_a_run_without_config_says_its_backend_is_unknown(tmp_path):
    """A run folder without run_config.json is shown with its backend unknown, not guessed."""
    (tmp_path / "iterations.jsonl").write_text(json.dumps(
        {"iteration": 1, "approved_actions": [], "post_kpis": _state(False, 6.0)}) + "\n")
    assert normalize(tmp_path)["meta"]["backend"] == "unknown"


# ── launcher checks (nothing is started) ─────────────────────────────────────

def test_launch_refuses_combinations_that_cannot_run():
    """The launcher refuses a condition that needs an LLM with the stand-ins, and an unknown backend or
    condition, before starting anything.
    """
    from dashboard.server import launch
    with pytest.raises(ValueError, match="need an LLM"):
        launch({"backend": "mock", "condition": "twin", "llm": "standin"})
    with pytest.raises(ValueError, match="unknown backend"):
        launch({"backend": "nope", "condition": "rules"})
    with pytest.raises(ValueError, match="unknown condition"):
        launch({"backend": "mock", "condition": "nope"})


def test_a_geo_twin_run_carries_its_map_users_and_cell_columns(tmp_path):
    """A run on the geo twin (run_config radio_model geo) gets the map in meta and, per step, the users and
    the twin's CQI and handover columns per sector, for dashboard/static/app.js's geoMap."""
    from geo_twin.layout import load as load_world
    w = load_world()
    (tmp_path / "run_config.json").write_text(json.dumps(
        {"condition": "full_ops", "backend": "mock", "radio_model": "geo", "geo_world": w.path}))
    cell = {"n1_prb": 40.0, "n12_prb": 20.0, "avg_qos": 6.0, "n1_sleeping": False, "n1_cqi": 9.5,
            "n12_cqi": 7.25, "n1_ho_out": 2.0, "n1_rlf": 0.0}
    ues = {"x": [10, -300], "y": [5, 420], "cqi": [12, 3], "tp": [9.1, 0.0], "served": [1, 0], "indoor": [1, 0]}
    row = {"iteration": 1, "timestamp": "2026-12-12T10:00:00", "approved_actions": [],
           "post_kpis": {"avg_throughput_mbps": 6.0, "per_site": {"gNB01/C1": cell},
                         "extra": {"geo": {"cqi_mean": 9.0, "handovers": 2, "ues": ues}}}}
    (tmp_path / "iterations.jsonl").write_text(json.dumps(row) + "\n")
    out = normalize(tmp_path)
    geo = out["meta"]["geo"]
    assert [s["name"] for s in geo["sites"]] == [f"gNB0{i}" for i in range(1, 8)]
    assert geo["sites"][0]["sectors"] == {"C1": 0.0, "C2": 120.0, "C3": 240.0}
    assert {z["name"] for z in geo["zones"]} >= {"downtown", "stadium"} and len(geo["roads"]) == 2
    step = out["steps"][0]
    assert step["geo"]["ues"] == ues
    assert step["cells"]["gNB01/C1"]["n1_cqi"] == 9.5 and step["cells"]["gNB01/C1"]["n1_ho_out"] == 2.0


def test_a_run_on_another_model_has_no_geo_map(tmp_path):
    """Runs on the calibrated mock, VIAVI or oCUDU keep the schematic map."""
    (tmp_path / "run_config.json").write_text(json.dumps({"condition": "full", "backend": "mock"}))
    (tmp_path / "iterations.jsonl").write_text("")
    assert normalize(tmp_path)["meta"]["geo"] is None


def test_the_launcher_offers_the_geo_twin(monkeypatch):
    """The geo mock is a backend of its own that sets MOCK_RSG_MODEL=geo for the run."""
    from dashboard import server
    started = {}

    class _P:
        def __init__(self, args, cwd, env, stdout, stderr):
            started["env"] = env

        def poll(self):
            return None
    monkeypatch.setattr(server.subprocess, "Popen", _P)
    monkeypatch.setattr(server, "OUTPUT_DIR", Path(__import__("tempfile").mkdtemp()))
    server.launch({"backend": "mock_geo", "condition": "rules"})
    assert started["env"]["USE_MOCK_RSG"] == "1" and started["env"]["MOCK_RSG_MODEL"] == "geo"
    monkeypatch.setenv("MOCK_RSG_MODEL", "geo")
    server.launch({"backend": "mock", "condition": "rules"})
    assert "MOCK_RSG_MODEL" not in started["env"]        # the plain mock is the calibrated one
