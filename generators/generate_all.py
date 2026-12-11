"""
Run all synthetic data generators in dependency order.

Historical KPI must be generated before traffic forecast, faults and the
maintenance schedule, since those read from it. Interference and pricing are independent.
The data catalog runs last, since it profiles the other files.

Usage:
    python generators/generate_all.py
    python generators/generate_all.py --n-cells 6 --n-days 14 --seed 99

Role in the blueprint: the one-shot setup step (README Quickstart step 4).
Every runtime tool in tools/, the data catalog used by discovery, and the
eval fixtures read files from data/synthetic/, so nothing past this step runs
on a fresh checkout until this has been run.

NOTE: the default --n-cells is 6, but the RSG scenario has 21 N1 cells, and
tests/test_discovery.py expects 21-cell data (a 21-key neighbour graph). With
6-cell data the tools only cover cell ids 0–5 and three tests fail; generate
with --n-cells 21 to match the scenario and the tests.
"""
import argparse
import subprocess
import sys
from pathlib import Path

GENERATORS_DIR = Path(__file__).parent


def run(script: str, extra_args: list[str]) -> None:
    """Run one generator in a subprocess; exit on the first failure."""
    cmd = [sys.executable, str(GENERATORS_DIR / script)] + extra_args
    print(f"\n→ {script}")
    result = subprocess.run(cmd)
    if result.returncode != 0:
        sys.exit(f"Failed: {script}")


def main():
    """Run every generator in order with shared --seed so the data set is reproducible."""
    parser = argparse.ArgumentParser(description="Generate all synthetic datasets")
    parser.add_argument("--n-cells",   type=int,   default=6)
    parser.add_argument("--n-days",    type=int,   default=7)
    parser.add_argument("--seed",      type=int,   default=42)
    parser.add_argument("--fault-prob",type=float, default=0.05)
    args = parser.parse_args()

    common  = ["--n-days",  str(args.n_days),  "--seed", str(args.seed)]
    cell    = ["--n-cells", str(args.n_cells), "--seed", str(args.seed)]

    # Order matters: historical KPI first
    run("generate_historical_kpi.py",   cell + ["--n-days", str(args.n_days)])
    run("generate_traffic_forecast.py", ["--seed", str(args.seed)])
    run("generate_faults.py",           ["--fault-prob", str(args.fault_prob),
                                         "--seed", str(args.seed)])
    run("generate_interference.py",     cell)
    run("generate_energy_pricing.py",   common)
    run("generate_maintenance.py",      ["--seed", str(args.seed)])
    run("generate_service_mix.py",      cell)
    # Last: profiles the files above; its own RNG, so they are unchanged
    run("generate_catalog.py",          ["--seed", str(args.seed)])

    print("\n✓ All synthetic datasets generated in data/synthetic/")


if __name__ == "__main__":
    main()
