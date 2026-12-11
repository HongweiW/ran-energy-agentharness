"""
Generate a synthetic inter-cell interference model.

Produces two artefacts:
  1. neighbor_graph.json  — adjacency list: which cells are neighbors of each cell
  2. load_shift_matrix.csv — if cell A sleeps, what fraction of its load shifts to each neighbor

A sleeping capacity (N1) cell's users mostly stay in their own sector, on its
coverage (N12) cell; only edge users move to a neighbouring N1 cell. So the
neighbours together take --neighbour-share of the load (default 0.3, as in
ocudu_rsg/topology.yaml), split by inverse distance: closer neighbours absorb
more. The rest, 1 - the row sum, goes to the sector's own N12 cell, which has
no row (the tool computes it).

Role in the blueprint: the data behind tools/interference.py, which uses the
load-shift matrix to block sleeps that would overload a neighbour.
Independent of the other generators. A cell with no neighbour within the
radius gets no matrix rows: all its load goes to its own N12 cell.
"""
import argparse
import json
import numpy as np
import pandas as pd
from pathlib import Path

OUT_DIR = Path(__file__).parent.parent / "data" / "synthetic"


def _cell_positions(n_cells: int, rng: np.random.Generator) -> np.ndarray:
    """Place cells on a 10×10 km grid with minimum separation."""
    positions = []
    while len(positions) < n_cells:
        candidate = rng.uniform(0, 10, size=2)
        if all(np.linalg.norm(candidate - p) >= 1.5 for p in positions):
            positions.append(candidate)
    return np.array(positions)


def generate(
    n_cells: int = 6,
    neighbor_radius_km: float = 4.0,
    seed: int = 42,
    neighbour_share: float = 0.3,
) -> tuple[dict, pd.DataFrame]:
    """Return (neighbour graph {str(cell): [cells]}, load-shift matrix)."""
    rng       = np.random.default_rng(seed)
    positions = _cell_positions(n_cells, rng)

    # Build neighbor graph: cells within neighbor_radius_km
    neighbor_graph: dict[str, list[int]] = {}
    for i in range(n_cells):
        neighbors = []
        for j in range(n_cells):
            if i != j:
                dist = float(np.linalg.norm(positions[i] - positions[j]))
                if dist <= neighbor_radius_km:
                    neighbors.append(j)
        neighbor_graph[str(i)] = neighbors

    # Load-shift matrix: fraction of cell i's load absorbed by cell j when i sleeps
    # Inverse-distance weighting; a row sums to neighbour_share (the rest stays
    # in the sector, on its N12 cell)
    rows = []
    for i in range(n_cells):
        neighbors = neighbor_graph[str(i)]
        if not neighbors:
            continue
        dists   = np.array([np.linalg.norm(positions[i] - positions[j]) for j in neighbors])
        weights = 1.0 / dists
        weights = weights / weights.sum() * neighbour_share
        for j, w in zip(neighbors, weights):
            rows.append(
                {
                    "sleeping_cell":     i,
                    "absorbing_cell":    j,
                    "load_shift_fraction": round(float(w), 4),
                    "distance_km":       round(float(np.linalg.norm(positions[i] - positions[j])), 3),
                }
            )

    return neighbor_graph, pd.DataFrame(rows)


def main():
    """CLI: generate and write neighbor_graph.json and load_shift_matrix.csv."""
    parser = argparse.ArgumentParser(description="Generate inter-cell interference model")
    parser.add_argument("--n-cells",         type=int,   default=6)
    parser.add_argument("--neighbor-radius", type=float, default=4.0, help="km")
    parser.add_argument("--seed",            type=int,   default=42)
    parser.add_argument("--neighbour-share", type=float, default=0.3,
                        help="share of a sleeping cell's load its N1 neighbours take; the rest goes to its N12 cell")
    parser.add_argument("--out-dir",         type=Path,  default=OUT_DIR)
    args = parser.parse_args()

    graph, matrix_df = generate(
        n_cells=args.n_cells,
        neighbor_radius_km=args.neighbor_radius,
        seed=args.seed,
        neighbour_share=args.neighbour_share,
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)

    graph_path  = args.out_dir / "neighbor_graph.json"
    matrix_path = args.out_dir / "load_shift_matrix.csv"

    with open(graph_path, "w") as f:
        json.dump(graph, f, indent=2)
    matrix_df.to_csv(matrix_path, index=False)

    print(f"✓ Neighbor graph   → {graph_path}")
    print(f"✓ Load-shift matrix→ {matrix_path}  ({len(matrix_df)} cell-pair entries)")


if __name__ == "__main__":
    main()
