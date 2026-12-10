"""
Calibrate the mock RSG against VIAVI runs.

Reads the per-iteration KPIs that VIAVI runs already log, and fits, for each
traffic level (the profile's UE ratio):
  - throughput for each set of sleeping N1 cells VIAVI was run with. VIAVI is
    deterministic, so the mock reproduces any logged state exactly;
  - throughput by number of sleeping N1 cells, for sets never logged: the mean
    of the logged points at each count, with a least-squares line for counts
    never observed. Different sets with the same count differ in throughput,
    so this is an estimate;
  - each N1 cell's PRB utilisation while awake. On VIAVI it does not change
    when neighbours sleep, so one value per cell and traffic level is enough.

The mock (mock_rsg/scenario.py) uses the result when it exists, so the policy
tuner sees VIAVI's throughput levels instead of the analytic radio model.

Runs from an older VIAVI setup or traffic schedule would mix in different
values, so each run is checked against a reference run (the newest, unless
--reference names another): a run is left out when, on the states and cells
both logged, its throughput differs by more than TP_TOLERANCE_MBPS or a cell's
PRB by more than PRB_TOLERANCE_PCT. Left-out runs are listed in the output.

Run (VIAVI runs only; mock runs are skipped):
    python -m mock_rsg.calibrate output/run_*
    python -m mock_rsg.calibrate output/run_2026092* --out /tmp/calibration.json

Output: mock_rsg/viavi_calibration.json (default)

Role in the blueprint: closes the sim-to-real gap for policy tuning. VIAVI
runs (experiments/*_vtzcycle.py) log pre/post KPIs to iterations.jsonl;
this turns them into the lookup tables that mock_rsg/scenario.py serves, so
experiments/tune_policy.py optimises against VIAVI-like throughput.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from experiments.common import _get_profile  # noqa: E402

CALIBRATION_PATH = Path(__file__).with_name("viavi_calibration.json")
TP_TOLERANCE_MBPS = 0.1   # runs of the same setup agree within ~0.04 Mbps
PRB_TOLERANCE_PCT = 6.0   # and within ~4 PRB points; older setups differ by 10–90


def _is_mock_run(iterations: list[dict]) -> bool:
    """True if the run came from the mock: its site keys use the mock's
    "gNB.." cell names. Mock runs must not calibrate the mock."""
    for it in iterations:
        for k in ("pre_kpis", "post_kpis"):
            sites = (it.get(k) or {}).get("per_site") or {}
            if sites:
                return any(s.startswith("gNB") for s in sites)   # mock cell names
    return False


def _sleeping_key(state: dict) -> str:
    """The sleeping N1 cells of a state, as sorted cell indices: "0,2,4".
    Cell index j is the j-th site in sorted order, the same as the mock's."""
    return ",".join(str(j) for j, key in enumerate(sorted(state["per_site"]))
                    if state["per_site"][key].get("n1_sleeping"))


def _states(run_dir: Path):
    """(ue_ratio, kpi state) for every logged pre/post state of one run."""
    path = run_dir / "iterations.jsonl"
    if not path.exists():
        return None
    iterations = [json.loads(line) for line in open(path) if line.strip()]
    if not iterations or _is_mock_run(iterations):
        return None
    # Runs since the oCUDU backend record their backend; only VIAVI runs calibrate the VIAVI mock
    cfg = run_dir / "run_config.json"
    if cfg.exists() and json.load(open(cfg)).get("backend", "viavi") != "viavi":
        return None
    # The fit is keyed on the weekday ratios; a run on another profile would be mislabelled
    if cfg.exists() and json.load(open(cfg)).get("traffic_profile", "weekday") != "weekday":
        return None
    out = []
    for it in iterations:
        # Older logs have no timestamp; iteration n is 15 × (n − 1) minutes after midnight
        ts = pd.Timestamp("2026-01-01") + pd.Timedelta(minutes=15 * (it["iteration"] - 1))
        ratio = _get_profile(ts)["ue_ratio"]
        for k in ("pre_kpis", "post_kpis"):
            state = it.get(k) or {}
            if "avg_throughput_mbps" in state and state.get("per_site"):
                out.append((ratio, state))
    return out


def _fit_line(points: list[tuple[int, float]]) -> tuple[float, float]:
    """Intercept and (non-negative) drop per sleeping cell."""
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    if len(set(xs)) < 2:
        return statistics.mean(ys), 0.0
    mx, my = statistics.mean(xs), statistics.mean(ys)
    slope = sum((x - mx) * (y - my) for x, y in points) / sum((x - mx) ** 2 for x in xs)
    drop = max(0.0, -slope)
    return my + drop * mx, drop


def _run_tables(states: list) -> tuple[dict, dict]:
    """Throughput per (ratio, sleeping set) and median PRB per (ratio, cell) of one run."""
    tp: dict[tuple, list[float]] = defaultdict(list)
    prb: dict[tuple, list[float]] = defaultdict(list)
    for ratio, state in states:
        tp[(ratio, _sleeping_key(state))].append(state["avg_throughput_mbps"])
        for j, key in enumerate(sorted(state["per_site"])):
            if not state["per_site"][key].get("n1_sleeping"):
                prb[(ratio, j)].append(state["per_site"][key]["n1_prb"])
    return ({k: statistics.mean(v) for k, v in tp.items()},
            {k: statistics.median(v) for k, v in prb.items()})


def _disagreement(run: tuple[dict, dict], ref: tuple[dict, dict]) -> str | None:
    """Why a run disagrees with the reference run, or None if it agrees."""
    (tp, prb), (ref_tp, ref_prb) = run, ref
    dtp = max((abs(v - ref_tp[k]) for k, v in tp.items() if k in ref_tp), default=0.0)
    dprb = max((abs(v - ref_prb[k]) for k, v in prb.items() if k in ref_prb), default=0.0)
    if dtp > TP_TOLERANCE_MBPS:
        return f"throughput differs by {dtp:.3f} Mbps on the same state"
    if dprb > PRB_TOLERANCE_PCT:
        return f"a cell's PRB differs by {dprb:.1f} points"
    return None


def calibrate(run_dirs: list[Path], reference: Path | None = None) -> dict:
    """Build the calibration dict from run folders (see the module docstring).

    Steps: read each VIAVI run's states; compare every run with the reference
    and exclude disagreeing ones; pool the rest per traffic level into
    per-set throughput, per-count throughput, a fitted line and per-cell PRB.
    Returns {"source_runs", "reference_run", "excluded_runs", "n1_cells",
    "profiles": {ratio: {...}}}; the profile keys are read by
    scenario.calibrated_throughput and MockSimulation._cell_reports.
    """
    runs = {Path(d).name: s for d in sorted(run_dirs, key=lambda d: Path(d).name)
            if (s := _states(Path(d)))}
    if not runs:
        raise ValueError("no VIAVI runs found")
    ref_name = Path(reference).name if reference else list(runs)[-1]   # newest by timestamp
    if ref_name not in runs:
        raise ValueError(f"reference run {ref_name} has no VIAVI KPIs")
    tables = {name: _run_tables(s) for name, s in runs.items()}
    excluded = {name: why for name in runs
                if (why := _disagreement(tables[name], tables[ref_name]))}

    tp_points: dict[float, list[tuple[int, float]]] = defaultdict(list)
    tp_sets: dict[float, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    prb: dict[float, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    used = [name for name in runs if name not in excluded]
    for name in used:
        for ratio, state in runs[name]:
            tp_points[ratio].append((state["sleeping_cells"], state["avg_throughput_mbps"]))
            tp_sets[ratio][_sleeping_key(state)].append(state["avg_throughput_mbps"])
            for j, key in enumerate(sorted(state["per_site"])):
                site = state["per_site"][key]
                if not site.get("n1_sleeping"):
                    prb[ratio][j].append(site["n1_prb"])
    n_cells = 1 + max(j for cells in prb.values() for j in cells)
    profiles = {}
    for ratio in sorted(tp_points):
        pts = tp_points[ratio]
        tp0, drop = _fit_line(pts)
        resid = [abs(y - (tp0 - drop * x)) for x, y in pts]
        by_n: dict[int, list[float]] = defaultdict(list)
        for x, y in pts:
            by_n[x].append(y)
        sets = tp_sets[ratio]
        profiles[f"{ratio:g}"] = {
            "tp_by_sleeping_set_mbps": {k: round(statistics.mean(v), 3) for k, v in sorted(sets.items())},
            "max_set_spread_mbps":   round(max(max(v) - min(v) for v in sets.values()), 3),
            "tp_by_sleeping_mbps":   {str(n): round(statistics.mean(v), 3) for n, v in sorted(by_n.items())},
            "tp_all_awake_mbps":     round(tp0, 3),
            "tp_drop_per_sleeping":  round(drop, 4),
            "max_abs_error_mbps":    round(max(resid), 3),
            "n_points":              len(pts),
            "max_sleeping_observed": max(x for x, _ in pts),
            "n1_prb": [round(statistics.median(prb[ratio][j]), 1) if prb[ratio].get(j) else None
                       for j in range(n_cells)],
        }
    return {"source_runs": used, "reference_run": ref_name, "excluded_runs": excluded,
            "n1_cells": n_cells, "profiles": profiles}


def main():
    """CLI: calibrate from the given run folders, write the JSON, print a fit report."""
    parser = argparse.ArgumentParser(description="Calibrate the mock RSG against VIAVI runs")
    parser.add_argument("run_dirs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, default=CALIBRATION_PATH)
    parser.add_argument("--reference", type=Path, default=None,
                        help="Run whose VIAVI setup the others must match (default: the newest)")
    args = parser.parse_args()

    cal = calibrate(args.run_dirs, args.reference)
    args.out.write_text(json.dumps(cal, indent=2) + "\n")
    print(f"✓ Calibration from {len(cal['source_runs'])} VIAVI runs → {args.out}")
    print(f"  reference run {cal['reference_run']}")
    for name, why in cal["excluded_runs"].items():
        print(f"  left out {name}: {why}")
    for ratio, p in cal["profiles"].items():
        obs = p["tp_by_sleeping_mbps"]
        print(f"  load {ratio:>4}×  {p['n_points']:>3} points, {len(p['tp_by_sleeping_set_mbps']):>3} sleeping sets "
              f"(spread within a set {p['max_set_spread_mbps']:.3f} Mbps)  tp with 0 asleep "
              f"{obs.get('0', p['tp_all_awake_mbps']):.2f} Mbps, sleeping counts seen {list(obs)}")


if __name__ == "__main__":
    main()
