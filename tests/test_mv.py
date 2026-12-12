"""Measured savings against a baseline (plan step 12, agent/mv.py).

Role in the harness: the regression tests of agent/mv.py on synthetic days with a known saving, so the
statistics that back the measured-savings claim are checked against the truth.
"""
from __future__ import annotations

import json
import math
import random

import pytest

from agent.mv import avoided, fit, report, to_markdown


def _day(path, watts, seed, applied=0, asleep=None):
    """A logged day: offered users follow a daily curve; power = 200 W + 0.5 W per user + noise - watts saved."""
    rng = random.Random(seed)
    path.mkdir()
    rows = []
    for i in range(96):
        users = 40 + 30 * math.sin(math.pi * i / 96) ** 2
        w = 200 + 0.5 * users + rng.gauss(0, 1.0) - watts(i)
        rows.append({"iteration": i + 1, "timestamp": f"2026-12-12 {i // 4:02d}:{15 * (i % 4):02d}:00",
                     "pre_kpis": {"extra": {"offered_users": {"S1": users / 2, "S2": users / 2},
                                            "server_power": {"module_w": w, "cpu_w": w / 4}},
                                  "sleeping_cells": (asleep or (lambda i: 0))(i), "avg_throughput_mbps": 8.0},
                     "post_kpis": {}, "approved_actions": [{}] * applied, "qos_violated": False,
                     "ops": {"energy": {"saved_kwh": 0.05 if watts(i) else 0.0}}})
    (path / "iterations.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    return path


def test_the_fit_finds_the_line_and_its_ashrae_statistics():
    """The baseline fit recovers an exact line with zero CV(RMSE)."""
    xs = list(range(50))
    m = fit(xs, [10 + 2 * x for x in xs])
    assert m["a"] == pytest.approx(10) and m["b"] == pytest.approx(2) and m["r2"] == pytest.approx(1)
    assert m["cv_rmse_pct"] == pytest.approx(0, abs=1e-9)


def test_a_known_saving_is_found_inside_its_interval_and_the_aa_check_passes(tmp_path):
    """A known 0.096 kWh night saving is found within its 90 % interval, the baseline fit meets ASHRAE
    Guideline 14, the A/A checks stay near zero, and CO2e, euros and the modelled radio saving are reported.
    """
    night = lambda i: 12.0 if i < 24 or i >= 88 else 0.0       # 12 W off for 32 steps = 0.096 kWh
    b1 = _day(tmp_path / "b1", lambda i: 0.0, 1)
    b2 = _day(tmp_path / "b2", lambda i: 0.0, 2)
    t = _day(tmp_path / "t", night, 3, applied=4, asleep=lambda i: 2 if night(i) else 0)
    rep = report([b1, b2], t)
    s = rep["meters"]["module_w"]["savings"]
    assert s["significant"] and abs(s["avoided_kwh"] - 0.096) < s["ci90_kwh"]
    assert rep["meters"]["module_w"]["fit_ok"]
    aa = rep["meters"]["module_w"]["aa_check"]          # nothing applied on either: noise only (90 %: 1 in 10 is out)
    assert len(aa) == 2 and all(abs(x["avoided_kwh"]) < 2 * x["ci90_kwh"] for x in aa)
    assert s["avoided_kg_co2e"] == pytest.approx(s["avoided_kwh"] * 0.25, abs=1e-4) and s["avoided_eur"] > 0
    assert rep["modelled"]["radio_saved_kwh"] == pytest.approx(1.6)
    md = to_markdown(rep)
    assert "nothing applied there" in md and "Modelled, not measured" in md


def test_a_day_with_actions_applied_is_flagged_as_no_baseline(tmp_path):
    """A "baseline" day on which actions were applied is flagged in the report."""
    b = _day(tmp_path / "b", lambda i: 0.0, 1, applied=1)
    t = _day(tmp_path / "t", lambda i: 0.0, 2)
    assert "not a baseline" in to_markdown(report([b], t))


def test_the_interval_widens_with_autocorrelated_noise():
    """Autocorrelated residuals widen the interval (fewer effective points), as Guideline 14 requires."""
    xs = [float(i % 10) for i in range(96)]
    smooth = [100 + x + 3 * math.sin(i / 8) for i, x in enumerate(xs)]
    white = [100 + x + 3 * (1 if i % 2 else -1) for i, x in enumerate(xs)]
    ms, mw = fit(xs, smooth), fit(xs, white)
    assert ms["rho"] > 0.8 and mw["rho"] == 0.0
    assert avoided(ms, xs, smooth)["ci90_kwh"] > 2 * avoided(mw, xs, white)["ci90_kwh"]


def test_day_drift_widens_the_day_level_interval_and_the_within_day_estimate_still_finds_each_cell(tmp_path):
    """Days at different levels (+2, -2, +1 W): the day-level comparison cannot tell; the within-day fit, with a
    level per day, finds the 6 W each sleeping cell takes off."""
    night = lambda i: i < 24 or i >= 88
    b1 = _day(tmp_path / "b1", lambda i: -2.0, 1)
    b2 = _day(tmp_path / "b2", lambda i: 2.0, 2)
    t = _day(tmp_path / "t", lambda i: -1.0 + (12.0 if night(i) else 0.0), 3, applied=4,
             asleep=lambda i: 2 if night(i) else 0)
    m = report([b1, b2], t)["meters"]["module_w"]
    assert m["savings"]["day_term"]["sd_w"] > 2 and not m["savings"]["significant"]
    pc = m["per_cell"]
    assert pc["significant"] and abs(pc["w_per_asleep_cell"] + 6.0) < pc["ci90_w"]
    assert abs(pc["avoided_kwh"] - 0.096) < pc["ci90_kwh"] and pc["asleep_cell_steps"] == 64
    assert "Within the day" in to_markdown(report([b1, b2], t))
