"""The 24 h traffic profile: the one list of load phases every part of a run uses.

Role in the harness: experiments/common.py scales the simulator's UE counts
by the active phase's ue_ratio, tools/traffic_prediction.py forecasts surges
from the same list, and the dashboard draws it. Before this module the list
was copied in two places that had to stay identical; both now read
active_profiles().

TRAFFIC_PROFILE selects the list: unset or "weekday" is the built-in
schedule the published results use; another name loads
profiles/<name>.yaml; a path loads that file. A file is

    name: Weekend
    description: ...
    phases:
      - {name: Night, start_hour: 0, duration_hours: 9, ue_ratio: 0.1}
      ...

Phases must cover hours 0-24 without gaps. mock_rsg/calibrate.py fits the
mock on the weekday ratios and reads only runs that used them.

A profile may add local schedules (plan step 6): cells that follow their own
phases, e.g. the sectors around a stadium, while the rest of the network
follows `phases`:

    local:
      - name: Stadium
        cells: [4, 5]                 # the harness's cell ids (N1 index)
        phases: [...]                 # the same form as phases

The simulators scale those cells' load by local_multipliers() (their ratio /
the network's); the network-wide forecast does not see them (one forecast
for the whole network, as before), the per-cell one does
(tools/traffic_prediction.query_cells).
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
PROFILES_DIR = PROJECT_ROOT / "profiles"

DEFAULT_NAME = "weekday"

# The weekday schedule (the VTZ cycle of the blueprint PoC).
WEEKDAY = [
    {"name": "Night",      "start_hour": 0,  "duration_hours": 8,  "ue_ratio": 0.1},
    {"name": "Early",      "start_hour": 8,  "duration_hours": 1,  "ue_ratio": 1.5},
    {"name": "Morning",    "start_hour": 9,  "duration_hours": 4,  "ue_ratio": 1.0},
    {"name": "Afternoon",  "start_hour": 13, "duration_hours": 5,  "ue_ratio": 0.5},
    {"name": "Evening_1",  "start_hour": 18, "duration_hours": 2,  "ue_ratio": 2.0},
    {"name": "Evening_2",  "start_hour": 20, "duration_hours": 2,  "ue_ratio": 1.0},
    {"name": "Late Night", "start_hour": 22, "duration_hours": 2,  "ue_ratio": 0.1},
]


def _check(phases: list[dict], source: str) -> list[dict]:
    """Raise ValueError unless the phases tile hours 0-24 in order."""
    hour = 0
    for p in phases:
        if p["start_hour"] != hour or p["duration_hours"] <= 0 or p["ue_ratio"] <= 0:
            raise ValueError(f"{source}: phase {p.get('name')!r} must start at hour {hour} "
                             "with a positive duration and ue_ratio")
        hour += p["duration_hours"]
    if hour != 24:
        raise ValueError(f"{source}: phases end at hour {hour}, not 24")
    return phases


def load(name_or_path: str | None = None) -> dict:
    """{"name", "description", "phases"} for a profile name or YAML path."""
    key = (name_or_path or "").strip()
    if not key or key == DEFAULT_NAME:
        return {"name": DEFAULT_NAME, "description": "Weekday VTZ cycle (the published schedule)",
                "phases": [dict(p) for p in WEEKDAY], "local": []}
    path = Path(key)
    if not path.suffix:
        path = PROFILES_DIR / f"{key}.yaml"
    elif not path.is_absolute():
        path = PROJECT_ROOT / path
    import yaml
    with open(path) as f:
        doc = yaml.safe_load(f)
    def read(items: list, where: str) -> list[dict]:
        """A list of phases from the YAML as typed dicts, checked to tile the day (_check)."""
        return _check([{"name": str(p["name"]), "start_hour": int(p["start_hour"]),
                        "duration_hours": int(p["duration_hours"]), "ue_ratio": float(p["ue_ratio"])}
                       for p in items], where)
    local = [{"name": str(lo.get("name", f"local {i}")), "cells": [int(c) for c in lo["cells"]],
              "phases": read(lo["phases"], f"{path} local {lo.get('name', i)}")}
             for i, lo in enumerate(doc.get("local") or [])]
    return {"name": doc.get("name", path.stem), "description": doc.get("description", ""),
            "phases": read(doc["phases"], str(path)), "local": local}


def active_name() -> str:
    """The TRAFFIC_PROFILE setting, or "weekday"."""
    return os.getenv("TRAFFIC_PROFILE", "").strip() or DEFAULT_NAME


def active_profiles() -> list[dict]:
    """The phases of the profile TRAFFIC_PROFILE selects (read at call time)."""
    return load(active_name())["phases"]


def ratio_at(phases: list[dict], hour: int) -> float:
    """The ue_ratio of the phase active at this hour."""
    for p in phases:
        if p["start_hour"] <= hour < p["start_hour"] + p["duration_hours"]:
            return p["ue_ratio"]
    return phases[0]["ue_ratio"]


def cell_phases(profile: dict, cell: int) -> list[dict]:
    """The phases a cell follows: its local schedule's, else the network's."""
    for lo in profile.get("local") or []:
        if cell in lo["cells"]:
            return lo["phases"]
    return profile["phases"]


def local_multipliers(hour: int, profile: dict | None = None) -> dict[int, float]:
    """{cell: its load / the network's load} at this hour, for the cells of a local schedule whose
    ratio differs from the network's; {} for a profile without local schedules (the active one when
    profile is None)."""
    profile = profile or load(active_name())
    net = ratio_at(profile["phases"], hour)
    out = {}
    for lo in profile.get("local") or []:
        r = ratio_at(lo["phases"], hour)
        if r != net:
            out.update({c: r / net for c in lo["cells"]})
    return out


def available() -> list[dict]:
    """Every selectable profile: the built-in weekday, then profiles/*.yaml."""
    out = [load(DEFAULT_NAME) | {"id": DEFAULT_NAME}]
    for path in sorted(PROFILES_DIR.glob("*.yaml")):
        if path.stem != DEFAULT_NAME:
            out.append(load(path.stem) | {"id": path.stem})
    return out
