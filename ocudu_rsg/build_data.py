"""Write the harness's data folder for the oCUDU network: data/ocudu/.

Role in the harness: the tools read their files from HARNESS_DATA_DIR
(tools/data_dir.py). For the oCUDU topology this script writes that folder,
real where oCUDU provides the data and synthetic where it cannot yet:

  real      historical_kpi.csv  from logged oCUDU runs (--runs): each
                                step's measured N1 PRB and per-user
                                throughput, and whether the cell was locked
            neighbor_graph.json, load_shift_matrix.csv
                                from ocudu_rsg/topology.yaml: the same
                                reselection the DU traffic emulates, so the
                                interference tool predicts what will happen
  synthetic faults.csv, maintenance_windows.csv, energy_pricing.csv and the
            catalog's distractors: copied from data/synthetic/, cut to the
            topology's cell ids
Which is which is written to PROVENANCE.json in the folder.

    python generators/generate_all.py --n-cells 21      # the synthetic base, once
    python -m ocudu_rsg.build_data                       # topology files only
    python -m ocudu_rsg.build_data --runs output/run_*   # + history from oCUDU runs
    HARNESS_DATA_DIR=data/ocudu RAN_BACKEND=ocudu python experiments/full_harness_vtzcycle.py ...
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ocudu_rsg import topology as topo_mod  # noqa: E402

SYNTHETIC = PROJECT_ROOT / "data" / "synthetic"
CELL_FILES = ("faults.csv", "fault_feed_lab.csv", "maintenance_windows.csv", "capacity_plan.csv",
              "change_history.csv", "site_inventory.csv", "historical_kpi.csv", "service_mix.csv")


def history_from_runs(run_dirs: list[Path]) -> pd.DataFrame:
    """historical_kpi.csv rows from the pre-action KPIs of oCUDU runs.

    Only runs whose run_config.json says backend "ocudu" are used (the
    runner records RAN_BACKEND there). cell_id is the per_site order, as
    everywhere in the harness.
    """
    rows = []
    for d in run_dirs:
        cfg_path, it_path = d / "run_config.json", d / "iterations.jsonl"
        if not (cfg_path.exists() and it_path.exists()):
            continue
        if json.loads(cfg_path.read_text()).get("backend") != "ocudu":
            continue
        for line in it_path.read_text().splitlines():
            r = json.loads(line)
            k = r.get("pre_kpis") or {}
            sites = sorted((k.get("per_site") or {}).keys())
            for cid, s in enumerate(sites):
                v = k["per_site"][s]
                rows.append({"timestamp": r.get("timestamp"), "cell_id": cid,
                             "throughput_mbps": round(float(v.get("avg_qos", 0.0)), 2),
                             "utilization_pct": round(float(v.get("n1_prb", 0.0)), 2),
                             "latency_ms": float("nan"),          # the DU reports no per-cell latency
                             "sleep_state": int(bool(v.get("n1_sleeping")))})
    return pd.DataFrame(rows, columns=["timestamp", "cell_id", "throughput_mbps", "utilization_pct",
                                       "latency_ms", "sleep_state"])


def build(out: Path, run_dirs: list[Path], topology_path: str | None = None) -> dict:
    """Write the tools' data folder for the oCUDU topology (data/ocudu): each synthetic dataset cut or mapped
    to the topology's cells, calibrated from oCUDU runs where given. Returns where each file came from (the
    provenance printed by main).
    """
    topo = topo_mod.load(topology_path)
    n = len(topo.n1)
    if not (SYNTHETIC / "catalog.yaml").exists():
        sys.exit("data/synthetic/ is missing: run python generators/generate_all.py --n-cells 21 first")
    out.mkdir(parents=True, exist_ok=True)
    prov: dict[str, str] = {}

    # 1. the synthetic base, cut to the topology's N1 cell ids
    for f in SYNTHETIC.iterdir():
        if f.is_file():
            shutil.copy2(f, out / f.name)
            prov[f.name] = "synthetic (data/synthetic)"
    for name in CELL_FILES:
        p = out / name
        if p.exists():
            df = pd.read_csv(p)
            if "cell_id" in df.columns:
                df[df["cell_id"] < n].to_csv(p, index=False)
                prov[name] = f"synthetic, cut to cell_id < {n}"

    # 2. the neighbour model the DU traffic emulation applies (N1 -> N1 shares;
    #    the remainder goes to the sector's own N12 cell, outside the cell_id space)
    graph = {str(s): sorted(topo.neighbours.get(s, {})) for s in range(n)}
    (out / "neighbor_graph.json").write_text(json.dumps(graph, indent=2))
    pd.DataFrame([{"sleeping_cell": s, "absorbing_cell": k, "load_shift_fraction": f, "distance_km": 0.5}
                  for s in range(n) for k, f in topo.neighbours.get(s, {}).items()]
                 ).to_csv(out / "load_shift_matrix.csv", index=False)
    prov["neighbor_graph.json"] = prov["load_shift_matrix.csv"] = "ocudu topology (ocudu_rsg/topology.yaml)"

    # 3. history measured on oCUDU, if any runs were given
    hist = history_from_runs(run_dirs)
    if len(hist):
        hist.to_csv(out / "historical_kpi.csv", index=False)
        prov["historical_kpi.csv"] = f"measured on oCUDU ({len(hist)} rows from {len(run_dirs)} run folders)"

    (out / "PROVENANCE.json").write_text(json.dumps(prov, indent=2, sort_keys=True))
    return prov


def main() -> None:
    """CLI: build the data folder and print each file's provenance and the HARNESS_DATA_DIR to use."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(PROJECT_ROOT / "data" / "ocudu"))
    ap.add_argument("--runs", nargs="*", default=[], help="run folders of oCUDU runs (output/run_*)")
    ap.add_argument("--topology", default=None, help="topology YAML (default ocudu_rsg/topology.yaml)")
    a = ap.parse_args()
    prov = build(Path(a.out), [Path(r) for r in a.runs], a.topology)
    for k, v in sorted(prov.items()):
        print(f"  {k:28s} {v}")
    out = Path(a.out).resolve()
    shown = out.relative_to(PROJECT_ROOT) if out.is_relative_to(PROJECT_ROOT) else out
    print(f"Wrote {shown}. Use it with HARNESS_DATA_DIR={shown}")


if __name__ == "__main__":
    main()
