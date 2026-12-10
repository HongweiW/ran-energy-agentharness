"""
Tests for the commercial operations layer (agent/ops.py, agent/energy_model.py)
and its wiring into the harness. No LLM or RSG needed: the layer is driven
directly, and the full loop runs on the mock RSG with the tuner's stand-ins.

Run from the project root:
    python -m pytest tests/test_ops.py
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd  # noqa: E402

from agent.energy_model import PowerModel, choose_depth, episode_energy  # noqa: E402
from agent.ops import OpsConfig, OpsLayer, load_ops  # noqa: E402

NIGHT = pd.Timestamp("2026-01-01 01:00")      # weekday profile: next surge at 08:00 (28 steps)


def _kpis(n_sites=4, asleep=(), n12=None, qos=None):
    """A per_site KPI dict: n_sites sites x 2 sectors, cell_id = sorted index."""
    keys = [f"S{s}/C{c}" for s in range(1, n_sites + 1) for c in (1, 2)]
    return {"avg_throughput_mbps": 8.0, "sleeping_cells": len(asleep), "total_cells": 2 * len(keys),
            "per_site": {k: {"n1_prb": 5.0, "n12_prb": (n12 or {}).get(i, 20.0),
                             "avg_qos": (qos or {}).get(i, 8.0), "n1_sleeping": i in asleep}
                         for i, k in enumerate(keys)}}


def _layer(**cfg):
    return OpsLayer(replace(OpsConfig(), **cfg), intent_mbps=5.0)


def _shape(ops, step, ts, raw_sleep, sleeping=(), raw_wake=(), surge_step=None, kpis=None):
    kpis = kpis or _kpis(asleep=sleeping)
    ops.begin_step(step, ts, kpis, list(sleeping))
    cells = list(range(len(kpis["per_site"])))
    return ops.shape(cells, list(raw_sleep), list(raw_wake), surge_step, {c: 5.0 + c for c in cells},
                     set(sleeping), 1.5)


# ── energy model ──────────────────────────────────────────────────────────────

def test_depth_follows_the_expected_sleep():
    m = PowerModel()
    assert choose_depth(m, 1)[0] == "light"       # no room for the deep warm-up
    assert choose_depth(m, 32)[0] == "deep"       # a night asleep
    assert choose_depth(m, 0)[0] is None          # nothing to gain
    # 8 h deep: 31 steps x 110 W x 0.25 h - 0.011 kWh
    assert m.saving_kwh("deep", 32) == pytest.approx(31 * 110 * 0.25 / 1000 - 0.011)


def test_episode_energy_scores_old_runs_as_light_sleep():
    rows = [{"timestamp": "2026-01-01 01:00", "post_kpis": {"sleeping_cells": 4},
             "approved_actions": [{"action": "sleep", "cell_id": c} for c in range(4)]}]
    e = episode_energy(rows)
    assert e["light_cell_hours"] == 1.0 and e["deep_cell_hours"] == 0
    assert e["saved_kwh"] == pytest.approx(4 * 55 * 0.25 / 1000 - 4 * 0.002, abs=1e-3)


# ── 1. change control ─────────────────────────────────────────────────────────

def test_hysteresis_rate_limit_and_one_change_per_site():
    ops = _layer()
    first = _shape(ops, 1, NIGHT, range(8))
    assert first.sleep == [] and all("hysteresis" in r for r in first.held.values())
    second = _shape(ops, 2, NIGHT + pd.Timedelta(minutes=15), range(8))
    # cap = ceil(0.25 x 8) = 2, one per site, coldest first (cells 0 and 2, sites S1 and S2)
    assert second.sleep == [0, 2]
    assert "one change per site" in second.held[1] and "rate limit" in second.held[4]


def test_dwell_holds_a_sleep_right_after_a_wake():
    ops = _layer(sleep_entry_steps=1)
    _shape(ops, 1, NIGHT, [])
    ops.end_step([{"action": "wake", "cell_id": 3}], _kpis(), 0.1)
    s = _shape(ops, 2, NIGHT, [3])
    assert s.sleep == [] and s.held[3].startswith("dwell")
    s = _shape(ops, 5, NIGHT, [3])          # 4 steps after the wake
    assert s.sleep == [3]


def test_wake_ramp_before_a_surge_respects_the_cap_and_warm_up():
    """At 06:45 the 08:00 surge is 5 steps away: 8 deep cells at 2 per step must start now."""
    ops = _layer()
    asleep = list(range(8))
    ops.depth = {c: "deep" for c in asleep}
    s = _shape(ops, 1, pd.Timestamp("2026-01-01 06:45"), [], sleeping=asleep)
    assert len(s.wake) == 2 and len(s.wake_deferred) == 6
    # an hour earlier no ramp yet
    ops2 = _layer()
    ops2.depth = {c: "deep" for c in asleep}
    assert _shape(ops2, 1, pd.Timestamp("2026-01-01 05:45"), [], sleeping=asleep).wake == []


def test_sleeps_are_held_during_the_ramp_and_before_a_near_surge():
    ops = _layer(sleep_entry_steps=1)
    s = _shape(ops, 1, pd.Timestamp("2026-01-01 07:15"), [5])   # surge in 3 steps < 4-step dwell
    assert s.sleep == [] and "dwell" in s.held[5]


# ── 2. sleep depth and the deep warm-up ───────────────────────────────────────

def test_deep_wake_takes_its_warm_up():
    ops = _layer(sleep_entry_steps=1)
    s = _shape(ops, 1, NIGHT, [0])
    assert s.depth == {0: "deep"}
    ops.end_step([{"action": "sleep", "cell_id": 0}], _kpis(asleep=[0]), 0.1)
    _shape(ops, 2, NIGHT, [], sleeping=[0])
    kept, held = ops.gate_wakes([{"action": "wake", "cell_id": 0, "reason": "QoS below intent"}], {0}, {0})
    assert kept == [] and "warm-up started" in held[0]["reason"]
    rec = ops.end_step([], _kpis(asleep=[0]), 0.1)
    assert rec["late_wakes"] == [0] and rec["energy"]["warming"] == 1 and rec["energy"]["asleep_deep"] == 0
    s = _shape(ops, 3, NIGHT, [], sleeping=[0])
    assert 0 in s.forced_wake
    kept, _ = ops.gate_wakes([{"action": "wake", "cell_id": 0, "reason": s.forced_wake[0]}], {0})
    assert kept and kept[0]["cell_id"] == 0


def test_planner_wake_is_held_in_the_dwell_but_harness_wakes_are_not():
    ops = _layer(sleep_entry_steps=1, deep_sleep=False)
    _shape(ops, 1, NIGHT, [2])
    ops.end_step([{"action": "sleep", "cell_id": 2}], _kpis(asleep=[2]), 0.1)
    _shape(ops, 2, NIGHT, [], sleeping=[2])
    wake = [{"action": "wake", "cell_id": 2, "reason": "planner"}]
    assert ops.gate_wakes(wake, set())[0] == []
    assert ops.gate_wakes(wake, {2})[0] == wake


# ── 3. verification and rollback ──────────────────────────────────────────────

def test_breaching_sector_is_rolled_back_and_quarantined():
    ops = _layer(sleep_entry_steps=1)
    ops.depth = {1: "light"}
    s = _shape(ops, 1, NIGHT, [1, 3], sleeping=[1], kpis=_kpis(asleep=[1], n12={1: 93.0}))
    assert 1 in s.forced_wake and "coverage cell at 93%" in s.forced_wake[1]
    s = _shape(ops, 2, NIGHT, [1, 3], kpis=_kpis())
    assert 1 not in s.sleep and "quarantined" in s.held[1]


def test_low_sector_throughput_is_a_breach_too():
    ops = _layer()
    s = _shape(ops, 1, NIGHT, [], sleeping=[4], kpis=_kpis(asleep=[4], qos={4: 3.1}))
    assert "3.10 Mbps < 5.00" in s.forced_wake[4]


def test_precheck_rejects_a_sleep_the_twin_predicts_breaches():
    ops = _layer()
    _shape(ops, 1, NIGHT, [])
    proposed = [{"action": "sleep", "cell_id": 0}, {"action": "sleep", "cell_id": 5},
                {"action": "wake", "cell_id": 6}]
    kept, rejected = ops.precheck(proposed, _kpis(asleep=[0, 5], n12={5: 99.0}))
    assert [a["cell_id"] for a in kept] == [0, 6]
    assert rejected[0]["cell_id"] == 5 and "pre-check" in rejected[0]["reason"]


def test_load_ops_rejects_unknown_fields(tmp_path):
    p = tmp_path / "x.yaml"
    p.write_text("max_sleeps_per_step: 3\n")
    with pytest.raises(ValueError):
        load_ops(p)
    assert load_ops(None) is None
    assert load_ops(Path(__file__).parent.parent / "policies" / "ops_commercial.yaml") == OpsConfig()


# ── the whole loop on the mock ────────────────────────────────────────────────

@pytest.fixture
def mock_scenario(monkeypatch):
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from experiments.common import connect_scenario
    return connect_scenario("")


def test_day_on_the_mock_keeps_the_change_rules(mock_scenario):
    from experiments.full_harness_vtzcycle import run
    from experiments.ops_report import score
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    rows = run(mock_scenario, "5 Mbps", 96, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig())
    m = score(rows, 5.0)
    assert m["max_switch_step"] <= 6               # ceil(0.25 x 21)
    assert m["pingpong"] == 0
    assert m["late_wakes"] == 0                    # every deep cell woken before the surges
    assert m["deep_cell_h"] > 0 and m["kwh_per_day"] > 0
    assert all("ops" in r for r in rows)


def test_without_ops_the_log_is_unchanged(mock_scenario):
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    rows = run(mock_scenario, "5 Mbps", 4, llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False)
    assert all("ops" not in r for r in rows)


# ── regressions found in the A/B study ────────────────────────────────────────

def test_deep_sleep_only_in_its_window():
    ops = _layer(sleep_entry_steps=1)
    noon = pd.Timestamp("2026-01-01 13:00")      # Afternoon, 5 h to the evening surge
    assert _shape(ops, 1, noon, [0]).depth == {0: "light"}
    ops2 = _layer()
    ops2.depth = {3: "deep"}
    _shape(ops2, 1, pd.Timestamp("2026-01-01 07:00"), [], sleeping=[3])
    assert ops2.depth[3] == "light"              # window over: radio back to standby


def test_slow_rise_wakes_against_the_load_at_sleep(monkeypatch):
    """Each step is < 1.5x the one before, so the harness never sees a surge; the
    cell asleep since load 0.2 must still be woken before the load passes 0.3."""
    import tools.traffic_prediction as tp
    monkeypatch.setattr(tp, "_TRAFFIC_PROFILES", [
        {"name": "a", "start_hour": 0, "duration_hours": 6, "ue_ratio": 0.2},
        {"name": "b", "start_hour": 6, "duration_hours": 6, "ue_ratio": 0.28},
        {"name": "c", "start_hour": 12, "duration_hours": 6, "ue_ratio": 0.39},
        {"name": "d", "start_hour": 18, "duration_hours": 6, "ue_ratio": 0.55}])
    ops = _layer()
    ops.depth, ops.sleep_ratio = {2: "light"}, {2: 0.2}
    s = _shape(ops, 1, pd.Timestamp("2026-01-01 11:45"), [], sleeping=[2], raw_wake=[])
    assert s.wake == [2]


def test_ramp_with_every_sleeper_forced_does_not_fail():
    ops = _layer()
    ops.depth = {0: "light", 1: "light"}
    s = _shape(ops, 1, pd.Timestamp("2026-01-01 07:30"), [], sleeping=[0, 1], raw_wake=[0, 1],
               kpis=_kpis(asleep=[0, 1], n12={0: 99.0, 1: 99.0}))
    assert set(s.forced_wake) == {0, 1} and s.wake == []
