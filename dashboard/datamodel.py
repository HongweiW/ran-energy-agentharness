"""What the dashboard's "How the data is made" page draws: the geo twin's world, its people over a day, its
coverage, its link tables and its calibration to VIAVI.

Role in the dashboard: GET /api/datamodel (dashboard/server.py) returns explain(), computed once per
process (about two seconds: the coverage maps and three days of people). Everything comes from the files
the twin itself reads (the geotwin scenario, viavi_7site by default; geo_twin/calibration.json; profiles/), so the page shows the
numbers the simulation uses, not a copy that could drift.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
COARSE_M = 40                      # the coverage figure's pixel (the twin's own grid is 10 m)


def _example_days(world, people, n: int = 3) -> list[tuple[str, str]]:
    """(label, day key): the reference weekday, a Saturday without a match and one with."""
    out = [("Weekday (reference)", "reference")]
    plain = match = None
    d = pd.Timestamp("2026-12-05")
    for _ in range(28):
        if d.weekday() == 5:
            _, _, events = people.day_info(world, d.strftime("%Y-%m-%d"))
            if events and match is None:
                match = d
            if not events and plain is None:
                plain = d
        d += pd.Timedelta(days=1)
    if plain is not None:
        out.append((f"Saturday {plain:%d %b}", plain.strftime("%Y-%m-%d")))
    if match is not None:
        out.append((f"Match Saturday {match:%d %b}", match.strftime("%Y-%m-%d")))
    return out[:n]


def _days(world, people) -> list[dict]:
    """People present at each kind of place, every 15 minutes, for the example days; and the day's level."""
    out = []
    for label, key in _example_days(world, people):
        day = people.day_for(world, key)
        counts = []
        for i in range(96):
            st = day.at(i / 4.0)
            counts.append(np.bincount(st.place[st.present], minlength=len(people.PLACES)).tolist())
        out.append({"label": label, "key": key, "daytype": day.daytype, "level": day.level,
                    "events": [e["name"] for e in day.events], "present": counts})
    return out


def _coverage(world, maps) -> dict:
    """Best received power (RSRP, dBm, outdoors) per layer on a coarse grid, and which N1 sector is best."""
    step = max(1, COARSE_M // world.grid["step_m"])
    out = {"x0": float(maps.xs[0]), "y0": float(maps.ys[0]), "step_m": float(maps.xs[step] - maps.xs[0])}
    for band in ("N1", "N12"):
        idx = [i for i, c in enumerate(world.cells) if c.band == band]
        rsrp = (maps.gain[idx] + maps.re_dbm[idx][:, None, None])[:, ::step, ::step].max(axis=0)
        out[band] = np.round(rsrp).astype(int).tolist()       # rows are y (south first), columns x
    out["best_n1_sector"] = maps.best_n1_sector[::step, ::step].astype(int).tolist()
    return out


def _o2i(radio, world) -> list[dict]:
    """Building-entry loss (dB) at the wall, per band and building type: why indoor users fall to N12."""
    return [{"band": b, "freq_ghz": spec["freq_ghz"],
             "low": round(float(radio.o2i_loss(spec["freq_ghz"], np.array([False]), np.array([0.0]))[0]), 1),
             "high": round(float(radio.o2i_loss(spec["freq_ghz"], np.array([True]), np.array([0.0]))[0]), 1)}
            for b, spec in world.bands.items()]


def _calibration() -> dict | None:
    """geo_twin/calibration.json: throughput against VIAVI's per traffic level, and over VIAVI's sleeping sets."""
    p = PROJECT_ROOT / "geo_twin" / "calibration.json"
    if not p.exists():
        return None
    cal = json.loads(p.read_text())
    sets = [dict(s, level=lvl) for lvl, rows in (cal.get("sleeping_sets") or {}).items() for s in rows]
    err = [abs(s["twin_drop"] - s["viavi_drop"]) for s in sets if "twin_drop" in s and "viavi_drop" in s]
    return {"se_scale": cal.get("se_scale"), "levels": cal.get("levels"), "sleeping_sets": sets,
            "sleep_mae": round(float(np.mean(err)), 3) if err else None}


@lru_cache(maxsize=1)
def explain() -> dict:
    """Everything the page draws, as JSON-ready values (cached: the world does not change while serving)."""
    from geo_twin.twin import load_world
    from geotwin import people, radio
    from tools.traffic_profile import available as available_profiles

    world = load_world()
    maps = radio.maps_for(world)
    sites = []
    for c in world.n1:
        site = next((x for x in sites if x["name"] == c.site), None)
        if site is None:
            site = {"name": c.site, "x": c.x, "y": c.y, "sectors": {}}
            sites.append(site)
        site["sectors"][c.sector] = {"azimuth": c.azimuth, "cell_id": c.sector_idx}
    return {
        "places": list(world.places),
        "sites": sites,
        "zones": [{"name": z.name, "kind": z.kind, "x": z.x, "y": z.y, "r": z.r, "indoor": z.indoor}
                  for z in world.zones],
        "roads": [{"name": r["name"], "points": r["points"]} for r in world.roads],
        "bands": world.bands,
        "antenna": world.antenna,
        "radio": world.radio,
        "selection": world.selection,
        "population": world.population,
        "devices": world.devices,
        "services": world.services,
        "calendar": world.calendar,
        "days": _days(world, people),
        "coverage": _coverage(world, maps),
        "cqi": {"sinr_db": list(world.radio["cqi_table"]["sinr_db"]), "se": list(world.radio["cqi_table"]["se"])},
        "o2i": _o2i(radio, world),
        "calibration": _calibration(),
        "profiles": [{"id": p["id"], "name": p["name"], "description": p["description"], "phases": p["phases"]}
                     for p in available_profiles()],
    }
