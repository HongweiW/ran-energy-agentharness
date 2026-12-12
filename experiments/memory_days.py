"""
Memory across days (plan step 11): sequences of days run with and without the memory store.

Each sequence is a few days in a row on one network, every day a 96-step run with the LLM stand-ins
(dashboard/launch_run.py, as experiments/ops_ab.py). Arm `memory` runs them with --memory (a fresh store per
sequence: day 1 reads nothing, day 2 reads day 1, ...); arm `control` runs the same days without it.

Sequences:
  mock_stadium_local      mock, a match next to two sectors (stadium_local) every day; the network forecast
                          does not know it, full_ops: the stadium sector is slept before the match and rolled
                          back at 13:00
  ocudu_stadium_local     the same on the oCUDU fake
  ocudu_noise             the oCUDU fake, weekdays with ±25 % demand noise the twin cannot see (seeds 1-5):
                          rollbacks scattered by the noise
  mock_forecast_wrong     mock, stadium_event while the forecast expects a weekday: most of the network rolled
                          back at once, a network-wide event the memory must not count against any sector
  mock_deep_local         stadium_local with deep sleep at any hour (ops_deep_anytime): the stadium sector's
                          deep sleep warms up too late, so on the next days it sleeps light

    python -m experiments.memory_days [--out DIR] [--jobs 12] [--days 4] [--only NAME ...]

Writes DIR/{runs/<sequence>/<arm>/day<N>/, memory/<sequence>.sqlite, results.json, results.md}.

Role in the harness: the evidence for plan step 11. It shows, on the same days with and without the memory
store, whether the memory rules (blk.past_rollbacks, wake.past_rollbacks, blk.twin_untrusted) and the
light-sleep-by-memory stage cut repeat rollbacks without costing energy elsewhere; the plan's step 11 section
quotes its results.md.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from experiments.ops_ab import ABLATIONS, BACKEND_ENV  # noqa: E402
from experiments.ops_report import event_window, local_event, score  # noqa: E402
from tools.traffic_profile import load as load_profile  # noqa: E402
from experiments.reward import load_iterations  # noqa: E402

MEMORY_RULES = ("blk.past_rollbacks", "wake.past_rollbacks", "blk.twin_untrusted")


def sequences(days: int) -> dict[str, list[dict]]:
    """{name: [day, ...]}, each day {backend, profile, env, ops}."""
    def same(backend, profile, env=None, ops=None):
        """`days` identical days of one backend and profile."""
        return [{"backend": backend, "profile": profile, "env": env or {}, "ops": ops} for _ in range(days)]
    return {
        "mock_stadium_local": same("mock", "stadium_local"),
        "ocudu_stadium_local": same("ocudu_fake", "stadium_local"),
        "ocudu_noise": [{"backend": "ocudu_fake", "profile": "weekday", "ops": None,
                         "env": {"OCUDU_DEMAND_NOISE": "0.25", "OCUDU_DEMAND_SEED": str(seed)}}
                        for seed in range(1, days + 1)],
        "mock_forecast_wrong": same("mock", "stadium_event", {"FORECAST_PROFILE": "weekday"}),
        "mock_deep_local": same("mock", "stadium_local", ops="ops_deep_anytime"),
    }


def run_day(day: dict, run_dir: Path, root: Path, db: Path | None, intent: str) -> dict:
    """Run one 96-step day through dashboard/launch_run.py (full_ops, stand-ins; with --memory when the arm
    has a store), score it, and count what memory did: hits of each memory rule and the sectors they hit,
    sleeps made light by memory, how many days the run read, and the rollback times per sector.
    """
    env = {**os.environ, **BACKEND_ENV[day["backend"]], **day["env"], "TRAFFIC_PROFILE": day["profile"]}
    cmd = [sys.executable, str(PROJECT_ROOT / "dashboard" / "launch_run.py"), "--run-dir", str(run_dir),
           "--intent", intent, "--iterations", "96", "--llm", "standin", "--condition", "full_ops"]
    if day["ops"]:
        cmd += ["--ops", str(root / "configs" / f"{day['ops']}.yaml")]
    if db is not None:
        cmd += ["--memory", str(db)]
    run_dir.mkdir(parents=True, exist_ok=True)
    with open(run_dir / "console.log", "w") as log:
        rc = subprocess.run(cmd, cwd=PROJECT_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    if rc:
        return {"error": f"exit {rc}, see {run_dir / 'console.log'}"}
    rows = load_iterations(run_dir)
    out = score(rows, float(intent.split()[0]), None)
    cells, steps = event_window(load_profile(day["profile"]))
    if cells:                       # a local schedule: the event sectors' own service (experiments/ops_ab.py)
        out.update(local_event(rows, cells, steps, float(intent.split()[0])))
    hits = {r: 0 for r in MEMORY_RULES}
    sectors: dict[str, set] = {r: set() for r in MEMORY_RULES}
    light = 0
    for r in rows:
        names = sorted(((r.get("pre_kpis") or {}).get("per_site") or {}))
        for rid in MEMORY_RULES:
            cells = ((r.get("tool_blocks") or {}).get("rule_hits") or {}).get(rid) or []
            hits[rid] += len(cells)
            sectors[rid] |= {names[c] for c in cells if 0 <= c < len(names)}
        light += len((r.get("ops") or {}).get("memory_light") or [])
    cfg = json.loads((run_dir / "run_config.json").read_text())
    rec = (cfg.get("memory") or {}).get("record")
    rolled = {}
    for r in rows:
        names = sorted(((r.get("pre_kpis") or {}).get("per_site") or {}))
        for c in ((r.get("ops") or {}).get("rollback") or {}):
            rolled.setdefault(names[int(c)], []).append(str(r["timestamp"])[11:16])
    return {**out, "memory_days": rec["days"] if rec else None, "memory_hits": hits,
            "memory_sectors": {k: sorted(v) for k, v in sectors.items() if v}, "memory_light": light,
            "rolled_back": rolled}


def run_arm(name: str, days: list[dict], arm: str, root: Path, intent: str) -> list[dict]:
    """Run one sequence's days in order for one arm, with a fresh store for the memory arm, and print a line
    per day.
    """
    db = root / "memory" / f"{name}.sqlite" if arm == "memory" else None
    if db is not None and db.exists():
        db.unlink()
    out = []
    for i, day in enumerate(days, 1):
        res = run_day(day, root / "runs" / name / arm / f"day{i}", root, db, intent)
        out.append({"sequence": name, "arm": arm, "day": i, "profile": day["profile"],
                    "env": day["env"], **res})
        print(f"{name} {arm} day {i}: " + (res.get("error") or
              f"kWh {res['kwh_per_day']:.2f}, rollbacks {res['rollbacks']}, hidden cov {res['hidden_cov_steps']}, "
              f"qos viol {res['qos_viol_mean']:.3f}, memory {res['memory_hits']}"), flush=True)
    return out


def to_markdown(results: list[dict]) -> str:
    """The results as one table per sequence, a row per day and arm."""
    lines = []
    for seq in dict.fromkeys(r["sequence"] for r in results):
        lines += [f"### {seq}", "",
                  "| Day | Arm | Days read | kWh | QoS viol. | Event sector-steps under intent | Hidden cov. steps | "
                  "Rollbacks | Rolled back | Late wakes | Deep cell-h | Switches | Held (blk.past_rollbacks) | "
                  "Woken (wake.past_rollbacks) | Light by memory |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        rows = sorted((r for r in results if r["sequence"] == seq), key=lambda r: (r["day"], r["arm"]))
        for r in rows:
            if r.get("error"):
                lines.append(f"| {r['day']} | {r['arm']} | error: {r['error']} |")
                continue
            rb = "; ".join(f"{k} {', '.join(v)}" for k, v in sorted(r["rolled_back"].items())) or "-"
            lines.append(f"| {r['day']} | {r['arm']} | {r['memory_days'] if r['memory_days'] is not None else '-'} | "
                         f"{r['kwh_per_day']:.2f} | {r['qos_viol_mean']:.3f} | {r.get('event_sector_viol', '-')} | "
                         f"{r['hidden_cov_steps']} | "
                         f"{r['rollbacks']} | {rb} | {r['late_wakes']} | {r['deep_cell_h']:.1f} | {r['switches']} | "
                         f"{r['memory_hits']['blk.past_rollbacks']} | "
                         f"{r['memory_hits']['wake.past_rollbacks']} | {r['memory_light']} |")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    """CLI: write the ablation configs, run every sequence's two arms in parallel, and write results.json and
    results.md.
    """
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--out", default=None)
    p.add_argument("--jobs", type=int, default=12)
    p.add_argument("--days", type=int, default=4)
    p.add_argument("--only", nargs="+", default=None)
    p.add_argument("--intent", default="5 Mbps")
    a = p.parse_args()
    root = Path(a.out) if a.out else PROJECT_ROOT / "output" / "memory_days" / datetime.now().strftime("%Y%m%d_%H%M%S")
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for name, cfg in ABLATIONS.items():
        (root / "configs" / f"{name}.yaml").write_text(yaml.safe_dump(asdict(cfg), sort_keys=False))
    seqs = {k: v for k, v in sequences(a.days).items() if not a.only or k in a.only}
    todo = [(n, d, arm) for n, d in seqs.items() for arm in ("memory", "control")]
    with ThreadPoolExecutor(a.jobs) as pool:
        results = [r for rs in pool.map(lambda t: run_arm(t[0], t[1], t[2], root, a.intent), todo) for r in rs]
    (root / "results.json").write_text(json.dumps(results, indent=1))
    (root / "results.md").write_text(to_markdown(results))
    print(f"wrote {root / 'results.md'}")


if __name__ == "__main__":
    main()
