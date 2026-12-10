"""
Tool: Traffic Prediction (VTZ-aware)

Computes N-step-ahead load forecast directly from the VTZ traffic-profile
schedule so the Planner can anticipate surges and proactively wake cells
before QoS degrades — rather than reacting after throughput has already fallen.

Key transitions detected as surges (ue_ratio ≥ 1.5 × current):
    Night  (0.1×) → Early     (1.5×)  at 08:00
    Afternoon (0.5×) → Evening_1 (2.0×) at 18:00

Role in the blueprint: the proactive signal. agent/context.py blocks every
new sleep while surge_imminent is true and lists the sleeping cells as
wake_candidates; the harness turns those into wake actions even when the
Planner returns nothing ("surge-wake-fallback").

NOTE: this tool does not read data/synthetic/traffic_forecast.csv. It
recomputes the forecast from _TRAFFIC_PROFILES, the schedule that also drives
the RSG traffic level (tools/traffic_profile.py; TRAFFIC_PROFILE selects it).
The CSV is used only by the data catalog.
"""
from __future__ import annotations

import pandas as pd

_BASE_UES = 200   # 50 indoor + 150 outdoor at 1.0×, matching common.py

# Daily traffic schedule: the UE count is _BASE_UES × ue_ratio. The same list
# experiments/common.py drives the simulator with (tools/traffic_profile.py).
# FORECAST_PROFILE (an experiment knob, unset normally) makes the forecast
# assume another profile than the network runs: a forecast that is wrong, as a
# real one sometimes is (experiments/ops_ab.py uses it to stress deep sleep).
import os  # noqa: E402

from tools.traffic_profile import active_profiles as _active_profiles, load as _load_profile  # noqa: E402

_TRAFFIC_PROFILES = (_load_profile(os.environ["FORECAST_PROFILE"])["phases"]
                     if os.getenv("FORECAST_PROFILE", "").strip() else _active_profiles())


def _get_profile(ts: pd.Timestamp) -> dict:
    """The schedule entry active at ts's hour (date ignored)."""
    hour = ts.hour
    for p in _TRAFFIC_PROFILES:
        if p["start_hour"] <= hour < p["start_hour"] + p["duration_hours"]:
            return p
    return _TRAFFIC_PROFILES[0]


def query(
    timestamp: pd.Timestamp | str,
    cell_id: int | None = None,   # unused; network-wide forecast — kept for interface compat
    horizon: int = 3,
    step_minutes: int = 15,
    surge_ratio: float = 1.5,
) -> dict:
    """
    Return load forecast for the next `horizon` steps (each `step_minutes` apart).

    Returns a network-wide dict:
        {
            "current":        {"profile": str, "ue_ratio": float, "ues": int},
            "forecast":       [
                {"step": 1, "profile": str, "ue_ratio": float, "ues": int, "surge": bool},
                ...
            ],
            "surge_imminent": bool,
            "surge_step":     int | None,   # first step where a surge occurs, or None
        }

    A step is flagged as a surge when its ue_ratio >= surge_ratio × current ue_ratio,
    giving the Planner clear advance warning to wake sleeping cells before the
    load transition hits.
    """
    ts              = pd.Timestamp(timestamp)
    current_profile = _get_profile(ts)
    current_ratio   = current_profile["ue_ratio"]

    forecast_steps: list[dict] = []
    surge_step: int | None = None

    for step in range(1, horizon + 1):
        future_ts      = ts + pd.Timedelta(minutes=step_minutes * step)
        future_profile = _get_profile(future_ts)
        is_surge       = future_profile["ue_ratio"] >= current_ratio * surge_ratio
        if is_surge and surge_step is None:
            surge_step = step
        forecast_steps.append({
            "step":     step,
            "profile":  future_profile["name"],
            "ue_ratio": future_profile["ue_ratio"],
            "ues":      int(_BASE_UES * future_profile["ue_ratio"]),
            "surge":    is_surge,
        })

    return {
        "current": {
            "profile":  current_profile["name"],
            "ue_ratio": current_ratio,
            "ues":      int(_BASE_UES * current_ratio),
        },
        "forecast":       forecast_steps,
        "surge_imminent": surge_step is not None,
        "surge_step":     surge_step,
    }
