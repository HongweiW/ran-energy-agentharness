"""
Data source: the service mix per N1 cell (plan step 4)

What a sleep would interrupt besides PRB load: users in a voice call, users
with priority access, URLLC-slice users, terminals without the coverage band,
and how much of the cell's area the coverage cell also covers.

Role in the harness: agent/context.assemble reads it while the user-aware
rules are on ($user_aware in policies/energy/parameters.yaml) and hands it to
agent/energy_policy/state.py as the cell.voice_ues ... cell.co_coverage
inputs. It is not one of the Planner's tools: the guidance shows its effect
through the rules (blocked: voice call ...). Data:
data/<backend>/service_mix.csv, synthetic (generators/generate_service_mix.py).
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import pandas as pd

from tools.data_dir import DATA_DIR

_DEFAULT_PATH = DATA_DIR / "service_mix.csv"
COLUMNS = ("voice_ues", "priority_ues", "urllc_ues", "n1_only_share", "co_coverage")


@lru_cache(maxsize=4)
def _load(path: str) -> pd.DataFrame | None:
    """The service-mix CSV with a time-of-day column in minutes (cached); None when the file is missing, so
    the tool answers nothing rather than failing.
    """
    p = Path(path)
    if not p.exists():
        return None
    df = pd.read_csv(p, parse_dates=["timestamp"])
    df["tod"] = df["timestamp"].dt.hour * 60 + df["timestamp"].dt.minute
    return df


def query(timestamp: pd.Timestamp | str, data_path: Path | str = _DEFAULT_PATH) -> dict[int, dict]:
    """{cell_id: {voice_ues, priority_ues, urllc_ues, n1_only_share, co_coverage}} at the
    time of day of timestamp (the latest 15-minute row at or before it). {} without the file:
    the inputs are then unavailable and the rules that read them are skipped."""
    df = _load(str(data_path))
    if df is None:
        return {}
    ts = pd.Timestamp(timestamp)
    tod = ts.hour * 60 + ts.minute
    at = df[df["tod"] <= tod]
    at = at[at["tod"] == at["tod"].max()] if len(at) else df[df["tod"] == df["tod"].min()]
    return {int(r.cell_id): {c: (int(getattr(r, c)) if c.endswith("_ues") else float(getattr(r, c)))
                             for c in COLUMNS}
            for r in at.itertuples()}
