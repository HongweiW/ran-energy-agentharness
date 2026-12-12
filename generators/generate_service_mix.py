"""
Generate the synthetic service mix per N1 cell (plan step 4): what a sleep
would interrupt besides PRB load.

One row per N1 cell per 15-minute step of one reference day (2024-01-01):
  voice_ues      users in a voice call (VoNR, 5QI 1, a GBR flow). Poisson, its
                 rate following the weekday traffic level (tools/traffic_profile)
                 and a weight per cell.
  priority_ues   users with priority access (MPS, emergency services): two
                 incidents, cell 0 at 02:00-03:00 and cell 5 at 13:00-14:00.
  urllc_ues      users on a URLLC slice: a factory on cell 4, 06:00-22:00.
  n1_only_share  share of the cell's users whose terminal has no N12 band
                 (fixed wireless boxes for n78 only): 1-3 %, 12 % on cell 1.
  co_coverage    share of the N1 cell's area its N12 cell also covers:
                 0.95-1.0, 0.82 on cell 2 (an N1 antenna that reaches past
                 the N12 footprint).
Cells 0-5 carry one feature each, so the 6-cell oCUDU copy has them too.

Output: data/synthetic/service_mix.csv. ocudu_rsg/build_data.py cuts it to
the oCUDU topology's cells. Role: the data behind tools/service_mix.py, read
only while the user-aware rules are on ($user_aware, policies/energy).

    python generators/generate_service_mix.py [--n-cells 21] [--seed 42]

Role in the harness: one of the generators generators/generate_all.py runs to build data/synthetic/. Its file
feeds the user- and service-aware rules of plan step 4 (cell.voice_ues, cell.priority_ues, ...), which keep
cells with calls, priority users or a URLLC slice awake.
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from tools.traffic_profile import WEEKDAY  # noqa: E402

OUT_PATH = PROJECT_ROOT / "data" / "synthetic" / "service_mix.csv"
DAY = pd.Timestamp("2024-01-01")
VOICE_PER_LEVEL = 0.25          # voice calls per cell per step at traffic level 1.0
INCIDENTS = [(0, 2, 3, 3), (5, 13, 14, 2)]      # (cell, from hour, to hour, priority users)
URLLC = (4, 6, 22, 2)                           # (cell, from hour, to hour, users)
N1_ONLY = {1: 0.12}
CO_COVERAGE = {2: 0.82}


def level(hour: float) -> float:
    """The weekday traffic level (UE ratio) at this hour."""
    for p in WEEKDAY:
        if p["start_hour"] <= hour < p["start_hour"] + p["duration_hours"]:
            return float(p["ue_ratio"])
    return float(WEEKDAY[-1]["ue_ratio"])


def generate(n_cells: int, seed: int) -> pd.DataFrame:
    """The service mix of one reference day: per 15-minute step and N1 cell, voice users (Poisson, following
    the weekday level and a per-cell weight), priority and URLLC users from the fixed incidents, and the
    N1-only and co-coverage shares.
    """
    rng = np.random.default_rng(seed)
    weight = rng.uniform(0.5, 1.5, n_cells)
    n1_only = rng.uniform(0.01, 0.03, n_cells)
    cover = rng.uniform(0.95, 1.0, n_cells)
    rows = []
    for step in range(96):
        ts = DAY + pd.Timedelta(minutes=15 * step)
        hour = ts.hour + ts.minute / 60
        for c in range(n_cells):
            prio = sum(u for cell, a, b, u in INCIDENTS if cell == c and a <= hour < b)
            urllc = URLLC[3] if c == URLLC[0] and URLLC[1] <= hour < URLLC[2] else 0
            rows.append({
                "timestamp": ts, "cell_id": c,
                "voice_ues": int(rng.poisson(VOICE_PER_LEVEL * level(hour) * weight[c])),
                "priority_ues": prio, "urllc_ues": urllc,
                "n1_only_share": round(N1_ONLY.get(c, n1_only[c]), 3),
                "co_coverage": round(CO_COVERAGE.get(c, cover[c]), 3),
            })
    return pd.DataFrame(rows)


def main() -> None:
    """CLI: generate the table and write it as CSV."""
    p = argparse.ArgumentParser(description="Generate the synthetic service mix per N1 cell")
    p.add_argument("--n-cells", type=int, default=21)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", default=str(OUT_PATH))
    a = p.parse_args()
    df = generate(a.n_cells, a.seed)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(a.out, index=False)
    busy = df[(df.voice_ues > 0)]
    print(f"wrote {a.out}: {len(df)} rows, {a.n_cells} cells; steps with a voice call: {len(busy)}")


if __name__ == "__main__":
    main()
