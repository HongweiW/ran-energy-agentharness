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

CellForecaster (below, plan step 6) is the per-cell forecast: each cell's own
schedule (a profile's local schedules included), a p10/p90 band and a
confidence from the recent tracking error. agent/harness.py keeps one per run
while the policy's per_cell switch is on.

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


# ── Per-cell quantile forecast (plan step 6) ──────────────────────────────────

class CellForecaster:
    """A forecast per cell, with a band and a confidence.

    p50   each cell's own schedule: the profile's phases, or the phases of the
          local schedule the cell is in (tools/traffic_profile.py: the calendar
          of known events, e.g. a match at the stadium next to two sectors).
          FORECAST_PROFILE makes it assume another day, as query() does.
    p10 / p90  p50 × (1 ∓ band), band = `band` widened by the recent tracking
          error (a forecast that was wrong lately is less sure of itself).
    surge the same test as query(), on the cell's own p50: a step whose ratio
          is ≥ surge_ratio × the cell's ratio now. A cell on the network's
          schedule gets exactly the network forecast's surge.
    confident  the forecast tracked the measured load over the last `window`
          steps: every step's measured change (users reported, network-wide)
          within a factor (1 + tol) of the forecast's change. A forecast that
          missed a surge is not trusted with a deep sleep for `window` steps.

    The tracking is network-wide: per-sector user counts move with sleeps and,
    on the VIAVI-calibrated mock, with VIAVI's per-cell PRB, so they would read
    as forecast errors where there are none. One instance per run
    (agent/harness.py); observe() once per step, before query().
    """

    def __init__(self, band: float = 0.2, tol: float = 0.25, window: int = 8,
                 profile: dict | None = None) -> None:
        """Load the forecast profile (FORECAST_PROFILE, else the active traffic profile) and start with no
        tracking history. band: the p10-p90 spread; tol: the error above which it is not confident; window:
        the steps the error is judged over.
        """
        from tools.traffic_profile import active_name, load
        name = os.getenv("FORECAST_PROFILE", "").strip() or active_name()
        self.profile = profile or load(name)
        self.band, self.tol, self.window = band, tol, window
        self._obs: list[tuple[float, float]] = []     # (forecast network ratio, users measured)
        self.errors: list[float] = []                 # |log measured change - log forecast change|

    def _ratio(self, ts: pd.Timestamp, cell: int | None = None) -> tuple[str, float]:
        """The phase name and user ratio the profile gives at this time, for the network or, with a cell, for
        that cell's own (local) schedule.
        """
        from tools.traffic_profile import cell_phases
        phases = self.profile["phases"] if cell is None else cell_phases(self.profile, cell)
        hour = ts.hour
        for p in phases:
            if p["start_hour"] <= hour < p["start_hour"] + p["duration_hours"]:
                return p["name"], p["ue_ratio"]
        return phases[0]["name"], phases[0]["ue_ratio"]

    def observe(self, timestamp, users: float | None) -> None:
        """This step's measured network users (KPI ue_reports); None or 0 is skipped."""
        if not users:
            return
        import math
        _, f = self._ratio(pd.Timestamp(timestamp))
        if self._obs:
            f0, u0 = self._obs[-1]
            self.errors.append(abs(math.log(users / u0) - math.log(f / f0)))
            self.errors = self.errors[-self.window:]
        self._obs = (self._obs + [(f, float(users))])[-2:]

    @property
    def error(self) -> float:
        """The largest tracking error of the last `window` steps, as a factor - 1 (0 = exact)."""
        import math
        return round(math.exp(max(self.errors, default=0.0)) - 1.0, 3)

    @property
    def confident(self) -> bool:
        """True while the recent tracking error is within tol; the ops layer trusts only a confident forecast
        with a deep sleep.
        """
        return self.error <= self.tol

    def query(self, timestamp, cells: list[int], horizon: int = 3, step_minutes: int = 15,
              surge_ratio: float = 1.5, surge_ratio_by_cell: dict[int, float] | None = None) -> dict[int, dict]:
        """{cell: {"profile", "now", "p10", "p50", "p90" (ratios for steps 1..horizon),
        "surge_step" (first surge step or None), "local" (on a local schedule now or within the
        horizon), "confident", "error"}}. surge_ratio_by_cell: a sector's own surge ratio (an
        override, policies/energy/overrides/)."""
        ts = pd.Timestamp(timestamp)
        band = self.band + self.error
        out = {}
        for c in cells:
            name, now = self._ratio(ts, c)
            p50 = [self._ratio(ts + pd.Timedelta(minutes=step_minutes * k), c)[1] for k in range(1, horizon + 1)]
            net = [self._ratio(ts + pd.Timedelta(minutes=step_minutes * k))[1] for k in range(0, horizon + 1)]
            ratio = (surge_ratio_by_cell or {}).get(c, surge_ratio)
            surge = next((k for k, r in enumerate(p50, start=1) if r >= now * ratio), None)
            out[c] = {"profile": name, "now": now, "p50": p50,
                      "p10": [round(r * max(0.0, 1 - band), 4) for r in p50],
                      "p90": [round(r * (1 + band), 4) for r in p50],
                      "surge_step": surge, "local": [now] + p50 != net,
                      "confident": self.confident, "error": self.error}
        return out
