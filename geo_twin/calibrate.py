"""Fit the geo twin to VIAVI: the one global scale that makes its network throughput match VIAVI's.

Role in the twin: policies tuned on the mock are confirmed on VIAVI, so the twin should give the same
network throughput as VIAVI at each traffic level, or the intents ("5 Mbps") mean something else on it.
The twin's spectral efficiency is scaled by one factor (se_scale), fitted so its all-awake mean user
throughput over the weekday steps of each level matches the VIAVI calibration
(mock_rsg/viavi_calibration.json, "tp_by_sleeping_set_mbps"[""]). Everything else (where users are, which
cells they use, what a sleep does) stays the twin's own physics; the fit then reports how far the twin's
sleep response is from VIAVI's logged sleeping sets, as an error, not as a fit.

    python -m geo_twin.calibrate              # writes geo_twin/calibration.json
    python -m geo_twin.calibrate --check      # prints the errors of the current file, writes nothing
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from geotwin import layout, network, people, radio
from geo_twin.twin import CALIBRATION_PATH, load_world
from tools.traffic_profile import WEEKDAY, ratio_at

VIAVI_PATH = Path(__file__).parent.parent / "mock_rsg" / "viavi_calibration.json"
BOUNDS = (0.5, 2.5)


def _steps_of(level: float, every: int = 1) -> list[float]:
    """The weekday's 15-minute steps (hours) whose traffic ratio is this level."""
    hours = [q / 4 for q in range(96) if abs(ratio_at(WEEKDAY, q // 4) - level) < 1e-9]
    return hours[::every]


class _Bench:
    """The twin's users at each calibration step, drawn once, so a candidate scale only re-runs the network."""

    def __init__(self, world: layout.World, levels: list[float], every: int = 1) -> None:
        """Draw the reference day's connected users at every step of every level."""
        self.world = world
        self.maps = radio.maps_for(world)
        self.day = people.day_for(world, "reference")
        n = max(1, int(world.radio.get("report_samples", 1)))
        self.steps = {lv: [[(t + k * 0.25 / n, network.connected_users(world, self.maps, self.day, t + k * 0.25 / n, lv))
                            for k in range(n)] for t in _steps_of(lv, every)] for lv in levels}

    def mean_tp(self, level: float, se_scale: float, sleeping: set[str] = frozenset()) -> float:
        """The twin's mean user throughput over the level's steps, each step's report as the harness sees it
        (network.report over its snapshots)."""
        tps = [network.report(self.world, self.maps, samples, set(sleeping), None, se_scale, self.day.key)
               .ue["DRB.UEThpDl"].mean() for samples in self.steps[level]]
        return float(np.nanmean(tps))


def _golden(f, lo: float, hi: float, tol: float = 0.005) -> float:
    """The minimum of a unimodal f on [lo, hi]."""
    g = (math.sqrt(5) - 1) / 2
    a, b = lo, hi
    c, d = b - g * (b - a), a + g * (b - a)
    fc, fd = f(c), f(d)
    while b - a > tol:
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - g * (b - a)
            fc = f(c)
        else:
            a, c, fc = c, d, fd
            d = a + g * (b - a)
            fd = f(d)
    return (a + b) / 2


def fit(world: layout.World | None = None, viavi_path: Path = VIAVI_PATH, every: int = 1,
        max_sets: int = 6) -> dict:
    """Fit se_scale on the all-awake levels and score the sleeping sets VIAVI logged."""
    world = world or load_world()
    viavi = json.loads(Path(viavi_path).read_text())
    levels = sorted(float(k) for k in viavi["profiles"])
    target = {lv: viavi["profiles"][_key(viavi, lv)]["tp_by_sleeping_set_mbps"][""] for lv in levels}
    bench = _Bench(world, levels, every)

    def loss(s: float) -> float:
        """Squared error of the all-awake throughput over the levels."""
        return sum((bench.mean_tp(lv, s) - target[lv]) ** 2 for lv in levels)

    se = round(_golden(loss, *BOUNDS), 3)
    out = {"se_scale": se, "world_file": Path(world.path).name, "viavi_file": Path(viavi_path).name,
           "levels": {}, "sleeping_sets": {}}
    for lv in levels:
        out["levels"][f"{lv:g}"] = {"viavi_mbps": target[lv], "twin_mbps": round(bench.mean_tp(lv, se), 3)}
    n1 = [c.name for c in world.n1]
    errs, drop_errs = [], []
    for lv in levels:
        logged = viavi["profiles"][_key(viavi, lv)]["tp_by_sleeping_set_mbps"]
        awake = out["levels"][f"{lv:g}"]["twin_mbps"]
        keys = sorted((k for k in logged if k), key=lambda k: len(k.split(",")))
        pick = [keys[i] for i in np.linspace(0, len(keys) - 1, min(max_sets, len(keys))).round().astype(int)] \
            if keys else []
        rows = []
        for k in dict.fromkeys(pick):
            asleep = {n1[int(i)] for i in k.split(",")}
            tw = round(bench.mean_tp(lv, se, asleep), 3)
            drop_v, drop_t = target[lv] - logged[k], awake - tw
            rows.append({"asleep": len(asleep), "viavi_mbps": logged[k], "twin_mbps": tw,
                         "viavi_drop": round(drop_v, 3), "twin_drop": round(drop_t, 3)})
            errs.append(abs(tw - logged[k]))
            drop_errs.append(abs(drop_t - drop_v))
        out["sleeping_sets"][f"{lv:g}"] = rows
    out["error"] = {
        "all_awake_max_abs_mbps": round(max(abs(v["twin_mbps"] - v["viavi_mbps"]) for v in out["levels"].values()), 3),
        "sleeping_sets_mae_mbps": round(float(np.mean(errs)), 3) if errs else None,
        "sleep_drop_mae_mbps": round(float(np.mean(drop_errs)), 3) if drop_errs else None,
        "sleeping_sets_scored": len(errs),
    }
    out["fitted"] = str(pd.Timestamp.now().round("s"))
    return out


def _key(viavi: dict, level: float) -> str:
    """The calibration file's key for a level ("1" for 1.0)."""
    return next(k for k in viavi["profiles"] if abs(float(k) - level) < 1e-9)


def main() -> None:
    """Fit and write geo_twin/calibration.json, or with --check print the current fit's errors."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(CALIBRATION_PATH))
    ap.add_argument("--every", type=int, default=1, help="use every n-th step of each level (faster)")
    ap.add_argument("--check", action="store_true", help="print the fit without writing it")
    args = ap.parse_args()
    res = fit(every=args.every)
    print(json.dumps({k: res[k] for k in ("se_scale", "levels", "error")}, indent=2))
    if not args.check:
        Path(args.out).write_text(json.dumps(res, indent=2) + "\n")
        print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
