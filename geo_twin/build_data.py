"""Write the harness's data folder from the geo twin: data/geo/ (plan step 4).

Role in the harness: the tools read their files from HARNESS_DATA_DIR (tools/data_dir.py). On the
synthetic data the history the agents learn from (a sine per cell) and the network they act on (VIAVI or
the twin) are two unrelated worlds. This folder takes the history from the twin itself, so the history and
the day the agents face come from one world:

  historical_kpi.csv  dated twin days from --start (weekdays on the weekday profile, weekends on the
                      weekend profile, the match Saturdays with their crowd), per N1 cell and step: the
                      cell's carried throughput (sum over its users), PRB load, a modelled latency, and
                      whether it slept under a night rule (asleep 23:00-06:00 while its all-awake load is
                      under 10 % and its sector's N12 cell under 50 %; the numbers are the network with
                      those sleeps)
  traffic_forecast.csv the rolling-mean forecast of generators/generate_traffic_forecast.py over that history
  service_mix.csv     the reference weekday, all awake: voice users per N1 cell, the share of its users
                      whose phone has no 700 MHz band, and the share of its area the N12 layer also covers;
                      priority and URLLC users are the synthetic incidents (the twin has none)
  load_shift_matrix.csv, neighbor_graph.json
                      where a sleeping N1 cell's users go in the twin (to which other N1 cells, the rest
                      to N12), averaged over 10:00, 13:00 and 19:00 of the reference weekday
  everything else     copied from data/synthetic/

Which is which is written to PROVENANCE.json in the folder.

    python generators/generate_all.py --n-cells 21      # the synthetic base, once
    python -m geo_twin.build_data                        # data/geo/, 7 days from 2024-01-01 (about 2 minutes)
    HARNESS_DATA_DIR=data/geo USE_MOCK_RSG=1 MOCK_RSG_MODEL=geo python experiments/full_harness_vtzcycle.py ...
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from geo_twin import network, people  # noqa: E402
from geo_twin.twin import Twin  # noqa: E402
from tools.traffic_profile import WEEKDAY, load as load_profile, ratio_at  # noqa: E402

SYNTHETIC = PROJECT_ROOT / "data" / "synthetic"
NIGHT = (23.0, 6.0)                 # the history's sleep rule: hours when an idle N1 cell may sleep
SLEEP_PRB, N12_MAX_PRB = 10.0, 50.0
SHIFT_HOURS = ((10.0, 1.0), (13.0, 0.5), (19.0, 2.0))     # (hour, weekday level) for the load-shift matrix
SHIFT_MIN = 0.02                    # a neighbour that takes at least this share is in the neighbour graph


def _phases(daytype: str) -> list[dict]:
    """The traffic profile of a day type: the weekday, or profiles/weekend.yaml on a weekend day."""
    return WEEKDAY if daytype == "weekday" else load_profile("weekend")["phases"]


def _report(tw: Twin, day: people.Day, ts: pd.Timestamp, ratio: float, sleeping: set[str],
            prev: dict | None) -> network.Result:
    """The twin's 15-minute report from ts on this day (the day given, not the twin's own day mode)."""
    samples = [(t, network.connected_users(tw.world, tw.maps, day, t, ratio)) for t in tw.sample_hours(ts)]
    return network.report(tw.world, tw.maps, samples, sleeping, None, tw.se_scale, day.key, prev)


def _night(hour: float) -> bool:
    """Inside the history's sleep window."""
    return hour >= NIGHT[0] or hour < NIGHT[1]


def history(tw: Twin, start: str, days: int, every: int = 1) -> pd.DataFrame:
    """historical_kpi.csv rows for `days` dated days from start, every `every` steps: what
    tools/historical_kpi.py summarises for the Planner and what traffic_forecast.csv is computed from."""
    n1 = [c.name for c in tw.world.n1]
    n12_of = {c.name: f"{c.site}/N12/{c.sector}" for c in tw.world.n1}
    rows, prev = [], None
    for d in range(days):
        date = pd.Timestamp(start) + pd.Timedelta(days=d)
        day = people.day_for(tw.world, date.strftime("%Y-%m-%d"))
        phases = _phases(day.daytype)
        for q in range(0, 96, every):
            ts = date + pd.Timedelta(minutes=15 * q)
            hour = ts.hour + ts.minute / 60
            ratio = ratio_at(phases, ts.hour)
            awake = _report(tw, day, ts, ratio, set(), prev).cell.set_index("Viavi.Cell.Name")
            sleeping = {c for c in n1 if _night(hour) and awake.loc[c, "RRU.PrbTotDl"] < SLEEP_PRB
                        and awake.loc[n12_of[c], "RRU.PrbTotDl"] < N12_MAX_PRB}
            res = _report(tw, day, ts, ratio, sleeping, prev) if sleeping else None
            res = res or _report(tw, day, ts, ratio, set(), prev)
            prev = res.serving
            cell = res.cell.set_index("Viavi.Cell.Name")
            carried = res.ue.groupby("Viavi.Cell.Name")["DRB.UEThpDl"].sum()
            for cid, name in enumerate(n1):
                u = float(cell.loc[name, "RRU.PrbTotDl"]) / 100.0
                rows.append({"timestamp": ts, "cell_id": cid,
                             "throughput_mbps": round(float(carried.get(name, 0.0)), 2),
                             "utilization_pct": round(100 * u, 2),
                             "latency_ms": round(4.0 + 18.0 * u ** 2, 2),     # modelled: queueing grows with load
                             "sleep_state": int(name in sleeping)})
    return pd.DataFrame(rows)


def _co_coverage(tw: Twin) -> dict[str, float]:
    """Per N1 cell: of the pixels it would serve (its best N1 at or above the A4 threshold, outdoor), the
    share where the N12 layer is above its minimum."""
    maps, sel = tw.maps, tw.world.selection
    is_n1 = maps.band_of == "N1"
    rsrp = maps.re_dbm[:, None, None] + maps.gain                          # (cells, y, x)
    n1_idx = np.nonzero(is_n1)[0]
    best = n1_idx[np.argmax(rsrp[is_n1], axis=0)]
    strong = rsrp[is_n1].max(axis=0) >= sel["n1_enter_rsrp_dbm"]
    n12_ok = rsrp[~is_n1].max(axis=0) >= sel["min_rsrp_dbm"]["N12"]
    out = {}
    for c in n1_idx:
        mine = (best == c) & strong
        out[tw.world.cells[c].name] = round(float(n12_ok[mine].mean()), 3) if mine.any() else 1.0
    return out


def service_mix(tw: Twin) -> pd.DataFrame:
    """service_mix.csv: the reference weekday, all awake (see the module docstring)."""
    from generators.generate_service_mix import INCIDENTS, URLLC, DAY
    day = people.day_for(tw.world, "reference")
    n1 = [c.name for c in tw.world.n1]
    cover = _co_coverage(tw)
    no700 = float(sum(d["share"] for d in tw.world.devices if "N12" not in d["bands"]))
    steps, prev = [], None
    for q in range(96):
        ts = DAY + pd.Timedelta(minutes=15 * q)
        res = _report(tw, day, ts, ratio_at(WEEKDAY, ts.hour), set(), prev)
        prev = res.serving
        steps.append((ts, res.cell.set_index("Viavi.Cell.Name")))
    # the share of a cell's users without the 700 MHz band is a property of who lives and works there: its
    # mean over the day, weighted by the users (a step with one user would say 0 or 1)
    w = sum(c["RRC.ConnMean"] for _, c in steps)
    no700_day = sum(c["Geo.No700Share"].fillna(0) * c["RRC.ConnMean"] for _, c in steps) / w.where(w > 0)
    rows = []
    for ts, cell in steps:
        hour = ts.hour + ts.minute / 60
        for cid, name in enumerate(n1):
            share = no700_day.get(name)
            rows.append({
                "timestamp": ts, "cell_id": cid,
                "voice_ues": int(round(float(cell.loc[name, "Geo.VoiceUes"]))),
                "priority_ues": sum(u for c, a, b, u in INCIDENTS if c == cid and a <= hour < b),
                "urllc_ues": URLLC[3] if cid == URLLC[0] and URLLC[1] <= hour < URLLC[2] else 0,
                "n1_only_share": round(float(share), 3) if not pd.isna(share) else round(no700, 3),
                "co_coverage": cover[name],
            })
    return pd.DataFrame(rows)


def load_shift(tw: Twin) -> tuple[pd.DataFrame, dict]:
    """(load_shift_matrix rows, neighbour graph): for each N1 cell asleep alone, the share of its users that
    each other N1 cell takes, averaged over SHIFT_HOURS of the reference weekday. tools/interference.py
    reads the matrix to predict a sleep's load on the neighbours."""
    day = people.day_for(tw.world, "reference")
    n1 = [c.name for c in tw.world.n1]
    cid = {name: i for i, name in enumerate(n1)}
    site_xy = {c.name: (c.x, c.y) for c in tw.world.n1}
    share = {s: {} for s in n1}
    for hour, level in SHIFT_HOURS:
        users = network.connected_users(tw.world, tw.maps, day, hour, level)
        base = network.evaluate(tw.world, tw.maps, users, hour, set(), None, tw.se_scale, day.key)
        for s in n1:
            s_idx = tw.world.cells.index(next(c for c in tw.world.cells if c.name == s))
            on_s = [p for p, c in base.serving.items() if c == s_idx]
            if not on_s:
                continue
            after = network.evaluate(tw.world, tw.maps, users, hour, {s}, None, tw.se_scale, day.key,
                                     prev=base.serving).serving
            for p in on_s:
                c = after.get(p)
                name = tw.world.cells[c].name if c is not None else None
                if name in cid and name != s:
                    share[s][name] = share[s].get(name, 0.0) + 1.0 / len(on_s) / len(SHIFT_HOURS)
    rows, graph = [], {}
    for s in n1:
        graph[str(cid[s])] = sorted(cid[k] for k, f in share[s].items() if f >= SHIFT_MIN)
        for k, f in sorted(share[s].items(), key=lambda kv: -kv[1]):
            if f >= 0.005:
                d = np.hypot(site_xy[s][0] - site_xy[k][0], site_xy[s][1] - site_xy[k][1]) / 1000.0
                rows.append({"sleeping_cell": cid[s], "absorbing_cell": cid[k], "load_shift_fraction": round(f, 4),
                             "distance_km": round(float(d), 3)})
    return pd.DataFrame(rows, columns=["sleeping_cell", "absorbing_cell", "load_shift_fraction", "distance_km"]), graph


def build(out: Path, start: str = "2024-01-01", days: int = 7, every: int = 1, tw: Twin | None = None) -> dict:
    """Write the folder (see the module docstring); returns where each file came from. main() prints it, and
    PROVENANCE.json keeps it next to the files so a reader of data/geo/ knows what is twin and what synthetic."""
    if not (SYNTHETIC / "catalog.yaml").exists():
        sys.exit("data/synthetic/ is missing: run python generators/generate_all.py --n-cells 21 first")
    tw = tw or Twin(day="reference")
    out.mkdir(parents=True, exist_ok=True)
    prov: dict[str, str] = {}
    for f in SYNTHETIC.iterdir():
        if f.is_file():
            shutil.copy2(f, out / f.name)
            prov[f.name] = "synthetic (data/synthetic)"
    world = Path(tw.world.path).name
    hist = history(tw, start, days, every)
    hist.to_csv(out / "historical_kpi.csv", index=False)
    prov["historical_kpi.csv"] = (f"geo twin ({world}): {days} days from {start}, every {every} step(s), night "
                                  f"sleep rule; latency modelled")
    from generators.generate_traffic_forecast import generate as forecast
    forecast(historical_path=out / "historical_kpi.csv").to_csv(out / "traffic_forecast.csv", index=False)
    prov["traffic_forecast.csv"] = "rolling-mean forecast over the geo twin's history"
    service_mix(tw).to_csv(out / "service_mix.csv", index=False)
    prov["service_mix.csv"] = (f"geo twin ({world}) reference weekday: voice, n1_only_share, co_coverage; "
                               f"priority and URLLC synthetic")
    matrix, graph = load_shift(tw)
    matrix.to_csv(out / "load_shift_matrix.csv", index=False)
    (out / "neighbor_graph.json").write_text(json.dumps(graph, indent=2))
    prov["load_shift_matrix.csv"] = prov["neighbor_graph.json"] = (
        f"geo twin ({world}): where a sleeping N1 cell's users go, reference weekday")
    (out / "PROVENANCE.json").write_text(json.dumps(prov, indent=2, sort_keys=True))
    return prov


def main() -> None:
    """CLI: build the folder and print each file's provenance and the HARNESS_DATA_DIR to use."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(PROJECT_ROOT / "data" / "geo"))
    ap.add_argument("--start", default="2024-01-01", help="the history's first date")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--every", type=int, default=1, help="every n-th 15-minute step (1: all 96)")
    a = ap.parse_args()
    prov = build(Path(a.out), a.start, a.days, a.every)
    for k, v in sorted(prov.items()):
        print(f"  {k:28s} {v}")
    out = Path(a.out).resolve()
    shown = out.relative_to(PROJECT_ROOT) if out.is_relative_to(PROJECT_ROOT) else out
    print(f"Wrote {shown}. Use it with HARNESS_DATA_DIR={shown}")


if __name__ == "__main__":
    main()
