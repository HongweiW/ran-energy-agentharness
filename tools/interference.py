"""
Tool: Inter-Cell Load-Shift Model (the "interference" tool)

Despite the tool's name (kept because --tools, the catalog and the logs use
it), this models where a sleeping capacity (N1) cell's load goes, not RF
interference. Given a set of cells to sleep, it estimates:

  - each awake N1 neighbour's PRB after it takes its listed share of the
    sleeping cells' load (load_shift_matrix.csv: sleeping_cell,
    absorbing_cell, load_shift_fraction);
  - each sleeping cell's own sector coverage (N12) cell's PRB after it takes
    the rest: 1 - the listed shares, plus the share of any listed neighbour
    that is itself asleep. N1 PRB % becomes N12 PRB % times
    coverage_ratio (N1 carrier capacity / N12 carrier capacity), because
    the coverage carrier is smaller. This part is on only when
    coverage_ratio > 0: agent/policy.for_backend sets it for oCUDU.

A set is unsafe if any absorbing cell, N1 or N12, would exceed the overload
threshold. Load from several sleeping cells onto the same neighbour adds up.
Cells already asleep shift nothing new (their load is already in the
measured PRB) but cannot absorb.

Role in the blueprint: agent/context.py calls query() per awake cell (that
cell alone, on top of the cells already asleep) for the OVERLOAD RISK tags,
and joint_check() to build a SLEEP list that is safe as a whole;
agent/harness.py calls joint_check() again on the Planner's actual sleeps
(the load-shift rule). Data: load_shift_matrix.csv from
generators/generate_interference.py or ocudu_rsg/build_data.py.
neighbor_graph.json is catalogued with it but not read here.
"""
from __future__ import annotations

import json
import pandas as pd
from pathlib import Path
from functools import lru_cache

from tools.data_dir import DATA_DIR   # data/synthetic, or HARNESS_DATA_DIR

_GRAPH_PATH  = DATA_DIR / "neighbor_graph.json"
_MATRIX_PATH = DATA_DIR / "load_shift_matrix.csv"


@lru_cache(maxsize=1)
def _load_graph(path: str) -> dict:
    """Neighbour adjacency {cell_id: [...]}, JSON keys turned back into ints."""
    with open(path) as f:
        return {int(k): v for k, v in json.load(f).items()}


@lru_cache(maxsize=1)
def _load_matrix(path: str) -> pd.DataFrame:
    """Rows (sleeping_cell, absorbing_cell, load_shift_fraction)."""
    return pd.read_csv(path)


@lru_cache(maxsize=2)
def _shares(path: str) -> dict[int, list[tuple[int, float]]]:
    """{sleeping_cell: [(absorbing N1 cell, fraction), ...]} from the matrix."""
    out: dict[int, list[tuple[int, float]]] = {}
    m = _load_matrix(path)
    for s, a, f in zip(m["sleeping_cell"], m["absorbing_cell"], m["load_shift_fraction"]):
        out.setdefault(int(s), []).append((int(a), float(f)))
    return out


def query(
    sleeping_cells: list[int],
    current_utilization: dict[int, float],   # cell_id -> current N1 PRB % (0–100)
    overload_threshold_pct: float = 85.0,
    graph_path: Path  = _GRAPH_PATH,
    matrix_path: Path = _MATRIX_PATH,
    *,
    already_sleeping=(),
    coverage_prb: dict[int, float] | None = None,
    coverage_ratio: float = 0.0,
) -> dict:
    """
    Estimate the load on the absorbing cells if sleeping_cells sleep together.

    already_sleeping: cells asleep before this decision (they shift nothing
    new and cannot absorb). coverage_prb: {cell_id: PRB % of that cell's own
    sector N12 cell}; without it, or with coverage_ratio 0 (the default,
    Policy.coverage_capacity_ratio), the coverage cells are not checked.

    Returns:
      - neighbor_load_pct:   {N1 cell: PRB % after the shift}
      - coverage_load_pct:   {sleeping cell: its own N12 cell's PRB % after the shift}
      - overloaded_cells:    N1 neighbours above overload_threshold_pct
      - overloaded_coverage: sleeping cells whose own N12 cell would be above it
      - safe:                True if neither list has a cell
    """
    asleep = set(already_sleeping)
    new    = [c for c in dict.fromkeys(sleeping_cells) if c not in asleep]
    if coverage_ratio <= 0:
        coverage_prb = None                     # no coverage-cell check
    off    = asleep | set(new)
    shares = _shares(str(matrix_path))

    n1_delta:  dict[int, float] = {}
    cov_delta: dict[int, float] = {}
    for x in new:
        load = current_utilization.get(x, 0.0)
        rows = shares.get(x, [])
        to_cov = 1.0 - sum(f for _, f in rows)
        for n, f in rows:
            if n in off:
                to_cov += f            # a sleeping neighbour's share falls back to the coverage cell
            else:
                n1_delta[n] = n1_delta.get(n, 0.0) + f * load
        cov_delta[x] = max(0.0, to_cov) * load * coverage_ratio

    neighbor_load = {n: round(current_utilization.get(n, 0.0) + d, 2) for n, d in n1_delta.items()}
    coverage_load = ({x: round(coverage_prb[x] + d, 2) for x, d in cov_delta.items() if x in coverage_prb}
                     if coverage_prb is not None else {})
    overloaded = [c for c, v in neighbor_load.items() if v > overload_threshold_pct]
    cov_over   = [c for c, v in coverage_load.items() if v > overload_threshold_pct]

    return {
        "neighbor_load_pct":   neighbor_load,
        "coverage_load_pct":   coverage_load,
        "overloaded_cells":    overloaded,
        "overloaded_coverage": cov_over,
        "safe":                not overloaded and not cov_over,
    }


def why_unsafe(result: dict) -> str:
    """The worst overload in a query() result, as text."""
    worst = [(v, f"cell {c} → {v}%") for c, v in result["neighbor_load_pct"].items()
             if c in result["overloaded_cells"]]
    worst += [(v, f"cell {c}'s coverage (N12) cell → {v}%") for c, v in result["coverage_load_pct"].items()
              if c in result["overloaded_coverage"]]
    return max(worst)[1] if worst else "safe"


def joint_check(
    order: list[int],
    current_utilization: dict[int, float],
    overload_threshold_pct: float = 85.0,
    *,
    already_sleeping=(),
    coverage_prb: dict[int, float] | None = None,
    coverage_ratio: float = 0.0,
    matrix_path: Path = _MATRIX_PATH,
) -> tuple[list[int], dict[int, str]]:
    """Add the cells in `order` one at a time; keep a cell only if the whole
    set kept so far, with it, is still safe. Returns (kept, {dropped: why})."""
    kept: list[int] = []
    dropped: dict[int, str] = {}
    for c in order:
        r = query(kept + [c], current_utilization, overload_threshold_pct, matrix_path=matrix_path,
                  already_sleeping=already_sleeping, coverage_prb=coverage_prb, coverage_ratio=coverage_ratio)
        if r["safe"]:
            kept.append(c)
        else:
            dropped[c] = f"with {kept or 'no other new sleep'}: {why_unsafe(r)}"
    return kept, dropped
