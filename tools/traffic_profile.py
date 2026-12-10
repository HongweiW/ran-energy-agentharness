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
                "phases": [dict(p) for p in WEEKDAY]}
    path = Path(key)
    if not path.suffix:
        path = PROFILES_DIR / f"{key}.yaml"
    elif not path.is_absolute():
        path = PROJECT_ROOT / path
    import yaml
    with open(path) as f:
        doc = yaml.safe_load(f)
    phases = [{"name": str(p["name"]), "start_hour": int(p["start_hour"]),
               "duration_hours": int(p["duration_hours"]), "ue_ratio": float(p["ue_ratio"])}
              for p in doc["phases"]]
    return {"name": doc.get("name", path.stem), "description": doc.get("description", ""),
            "phases": _check(phases, str(path))}


def active_name() -> str:
    """The TRAFFIC_PROFILE setting, or "weekday"."""
    return os.getenv("TRAFFIC_PROFILE", "").strip() or DEFAULT_NAME


def active_profiles() -> list[dict]:
    """The phases of the profile TRAFFIC_PROFILE selects (read at call time)."""
    return load(active_name())["phases"]


def available() -> list[dict]:
    """Every selectable profile: the built-in weekday, then profiles/*.yaml."""
    out = [load(DEFAULT_NAME) | {"id": DEFAULT_NAME}]
    for path in sorted(PROFILES_DIR.glob("*.yaml")):
        if path.stem != DEFAULT_NAME:
            out.append(load(path.stem) | {"id": path.stem})
    return out
