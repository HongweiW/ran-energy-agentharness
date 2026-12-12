"""
Memory across days (plan step 11, roadmap #9): what happened to each sector on the days before.

    python experiments/full_harness_vtzcycle.py ... --memory output/memory/mock.sqlite
    python -m agent.memory ingest DB RUN [RUN ...]     # add finished runs (one run = one day; again: replaced)
    python -m agent.memory show   DB [--network N] [--days D]
    python -m agent.memory forget DB RUN

The store is one SQLite file. A run's network is its backend and data folder (mock:data/synthetic,
ocudu-fake:data/ocudu, ocudu:data/ocudu ...): a record reads only the days of its own network, in the
order they were ingested.

Per sector and day it keeps:
  sleeps        sleeps applied
  asleep_steps  steps its capacity cell ended asleep
  rollbacks     the time of day (hours) of each rollback by the ops layer's verification (its sector breached)
  late_wakes    the time of day of each deep sleep whose warm-up did not finish in time
  precheck      sleeps or cuts the pre-check refused on Sim 1
  breach_steps  steps asleep while its coverage cell was over 85 % PRB or its users under intent
  twin_err      mean |Sim 1 - measured| N1 PRB (points) on the steps where Sim 2 applied what Sim 1
                predicted (oCUDU; null where the backend has no twin)
A step where more than half of the sectors had a rollback, late wake or pre-check refusal is the network's
problem (a forecast wrong everywhere, a surge): it counts in the day's network_events, against no sector
(the same filter as `python -m agent.energy_policy learn`). On oCUDU the twin's learned capacity per cell
(twin_capacity.json, written when the run ends) is kept too, and the next run's twin starts from it: at
night the cells are too idle to learn it, and Sim 1 would predict from the topology's value.

A run reads its record once, when it starts (record(): the last $memory_days days of its network), and logs
it in run_config.json (`memory`); replay reads it from there, so a decision never depends on a day ingested
later. The runner ingests the run when it ends. The policy reads the record through the inputs
cell.past_rollbacks, cell.past_late_wakes and cell.past_twin_err (source memory; agent/energy_policy/state.py).

Role in the harness: the agent's long-term memory. experiments/full_harness_vtzcycle reads the record when a
run starts (logged in run_config.json, passed to agent/context.assemble, where state.py turns it into the
cell.past_* inputs of the memory rules and the Planner agent's get_history tool shows it) and ingests the run
when it ends. The shadow replay (`python -m agent.energy_policy shadow --memory DB`) takes its days from here.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COVERAGE_PRB_MAX = 85.0          # as experiments/ops_report.hidden_breaches

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT UNIQUE NOT NULL, network TEXT NOT NULL, day TEXT,
    profile TEXT, steps INTEGER, network_events INTEGER, twin_capacity TEXT, ingested_at TEXT);
CREATE TABLE IF NOT EXISTS sector_day (
    seq INTEGER NOT NULL, sector TEXT NOT NULL, sleeps INTEGER, asleep_steps INTEGER, rollbacks TEXT,
    late_wakes TEXT, precheck INTEGER, breach_steps INTEGER, twin_err REAL, PRIMARY KEY (seq, sector));
"""


def network_of(cfg: dict) -> str:
    """The network a run ran on, from its run_config.json."""
    backend = cfg.get("backend", "viavi") + ("-fake" if cfg.get("ocudu_fake") else "")
    return f"{backend}:{cfg.get('data_dir') or 'data/synthetic'}"


def summarize(run_dir: str | Path) -> dict:
    """One finished run as a day of the store: {network, day, profile, steps, network_events,
    twin_capacity, sectors: {sector: {...}}}."""
    run_dir = Path(run_dir)
    cfg = json.loads((run_dir / "run_config.json").read_text())
    intent = float(str(cfg.get("intent", "5")).split()[0])
    rows = sorted((json.loads(line) for line in (run_dir / "iterations.jsonl").read_text().splitlines()
                   if line.strip()), key=lambda r: r["iteration"])
    sectors: dict[str, dict] = {}
    err: dict[str, list[float]] = {}
    network_events = 0

    def sec(name: str) -> dict:
        """The day's counters of one sector, made on first use."""
        return sectors.setdefault(name, {"sleeps": 0, "asleep_steps": 0, "rollbacks": [], "late_wakes": [],
                                         "precheck": 0, "breach_steps": 0, "twin_err": None})
    for r in rows:
        pre = r.get("pre_kpis") or {}
        names = sorted(pre.get("per_site") or {})
        if not names:
            continue
        for n in names:
            sec(n)
        ts = str(r.get("timestamp", ""))
        tod = int(ts[11:13]) + int(ts[14:16]) / 60 if len(ts) >= 16 else 0.0
        o = r.get("ops") or {}
        found = [("rollback", int(c)) for c in o.get("rollback") or {}]
        found += [("late", int(c)) for c in o.get("late_wakes") or []]
        found += [("precheck", int(a["cell_id"] if isinstance(a, dict) else a))      # logged as cell ids
                  for a in o.get("precheck_rejected") or []]
        if len({c for _, c in found}) > len(names) / 2:
            network_events += 1
            found = []
        for kind, c in found:
            if c < len(names):
                s = sec(names[c])
                if kind == "rollback":
                    s["rollbacks"].append(round(tod, 2))
                elif kind == "late":
                    s["late_wakes"].append(round(tod, 2))
                else:
                    s["precheck"] += 1
        for a in r.get("approved_actions") or []:
            if a.get("action") == "sleep" and 0 <= int(a.get("cell_id", -1)) < len(names):
                sec(names[int(a["cell_id"])])["sleeps"] += 1
        post = r.get("post_kpis") or pre
        for n, k in (post.get("per_site") or {}).items():
            if k.get("n1_sleeping") and n in sectors:
                sectors[n]["asleep_steps"] += 1
                sectors[n]["breach_steps"] += (k.get("n12_prb", 0.0) > COVERAGE_PRB_MAX
                                               or 0.0 < k.get("avg_qos", 0.0) < intent)
        for n, e in (((post.get("extra") or {}).get("twin_error") or {}).get("per_sector") or {}).items():
            err.setdefault(n, []).append(float(e))
    for n, es in err.items():
        if n in sectors:
            sectors[n]["twin_err"] = round(sum(es) / len(es), 2)
    twin = run_dir / "twin_capacity.json"
    return {"network": network_of(cfg), "day": (str(rows[0].get("timestamp", ""))[:10] if rows else ""),
            "profile": cfg.get("traffic_profile", ""), "steps": len(rows), "network_events": network_events,
            "twin_capacity": json.loads(twin.read_text()) if twin.exists() else None, "sectors": sectors}


class Memory:
    """The SQLite store: one row per ingested run (a day of one network) and one per sector and day."""
    def __init__(self, path: str | Path) -> None:
        """Open (or create) the store at path and make sure its tables exist."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        """Close the database connection."""
        self.db.close()

    def ingest(self, run_dir: str | Path) -> dict:
        """Add a finished run as the network's newest day (a run ingested before is replaced)."""
        day = summarize(run_dir)
        key = str(Path(run_dir).resolve())
        with self.db:
            self._forget(key)
            cur = self.db.execute(
                "INSERT INTO runs (run, network, day, profile, steps, network_events, twin_capacity, ingested_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (key, day["network"], day["day"], day["profile"], day["steps"], day["network_events"],
                 json.dumps(day["twin_capacity"]) if day["twin_capacity"] else None,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")))
            seq = cur.lastrowid
            self.db.executemany(
                "INSERT INTO sector_day VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(seq, n, s["sleeps"], s["asleep_steps"], json.dumps(s["rollbacks"]), json.dumps(s["late_wakes"]),
                  s["precheck"], s["breach_steps"], s["twin_err"]) for n, s in sorted(day["sectors"].items())])
        return day

    def _forget(self, key: str) -> bool:
        """Delete one run and its sector rows (inside the caller's transaction); True when it was there."""
        row = self.db.execute("SELECT seq FROM runs WHERE run = ?", (key,)).fetchone()
        if row:
            self.db.execute("DELETE FROM sector_day WHERE seq = ?", (row[0],))
            self.db.execute("DELETE FROM runs WHERE seq = ?", (row[0],))
        return bool(row)

    def forget(self, run_dir: str | Path) -> bool:
        """Remove a run from the store, e.g. a day recorded with a bug; True when it was there."""
        with self.db:
            return self._forget(str(Path(run_dir).resolve()))

    def networks(self) -> list[str]:
        """The networks with at least one day in the store."""
        return [r[0] for r in self.db.execute("SELECT DISTINCT network FROM runs ORDER BY network")]

    def record(self, network: str, days: int) -> dict:
        """What a run on this network reads when it starts: its last `days` days, per sector."""
        runs = self.db.execute("SELECT seq, run, day, profile, network_events, twin_capacity FROM runs "
                               "WHERE network = ? ORDER BY seq DESC LIMIT ?", (network, int(days))).fetchall()
        sectors: dict[str, dict[str, Any]] = {}
        errs: dict[str, list[float]] = {}
        for seq, *_ in runs:
            for n, sleeps, asleep, rb, late, pc, breach, terr in self.db.execute(
                    "SELECT sector, sleeps, asleep_steps, rollbacks, late_wakes, precheck, breach_steps, twin_err "
                    "FROM sector_day WHERE seq = ? ORDER BY sector", (seq,)):
                s = sectors.setdefault(n, {"days": 0, "sleeps": 0, "asleep_steps": 0, "rollbacks": [],
                                           "late_wakes": [], "precheck": 0, "breach_steps": 0, "twin_err": None})
                s["days"] += 1
                s["sleeps"] += sleeps
                s["asleep_steps"] += asleep
                s["rollbacks"] += json.loads(rb or "[]")
                s["late_wakes"] += json.loads(late or "[]")
                s["precheck"] += pc
                s["breach_steps"] += breach
                if terr is not None:
                    errs.setdefault(n, []).append(terr)
        for n, es in errs.items():
            sectors[n]["twin_err"] = round(sum(es) / len(es), 2)
        for s in sectors.values():
            s["rollbacks"].sort()
            s["late_wakes"].sort()
        twin = next((json.loads(t) for *_, t in runs if t), None)    # the newest day's
        return {"network": network, "days": len(runs), "max_days": int(days),
                "runs": [Path(r[1]).name for r in reversed(runs)],
                "network_events": sum(r[4] or 0 for r in runs),
                "sectors": dict(sorted(sectors.items())),
                **({"twin_capacity": twin} if twin else {})}


def near(times: list[float], hour: float, window_h: float) -> int:
    """How many of the times of day (hours) lie within window_h of hour, across midnight."""
    def dist(t: float) -> float:
        """Hours between t and hour on a 24-hour clock."""
        d = abs(hour - t) % 24
        return min(d, 24 - d)
    return sum(1 for t in times if dist(t) <= window_h + 1e-9)


def format_record(rec: dict) -> str:
    """A record as the `show` command prints it: one header line, then one line per sector with its days,
    sleeps, asleep hours, late wakes, pre-check refusals, breaches, twin error and rollback times.
    """
    lines = [f"{rec['network']}: {rec['days']} day(s) of at most {rec['max_days']}"
             + (f", {rec['network_events']} network-wide event step(s) not counted against a sector"
                if rec.get("network_events") else "")]
    if rec.get("runs"):
        lines.append("  runs: " + ", ".join(rec["runs"]))
    lines.append(f"  {'sector':<14}{'days':>5}{'sleeps':>8}{'asleep h':>10}{'late':>6}{'precheck':>10}"
                 f"{'breach':>8}{'twin err':>10}  rollbacks at")
    for n, s in rec["sectors"].items():
        rb = ", ".join(f"{int(t):02d}:{round(t % 1 * 60):02d}" for t in s["rollbacks"]) or "-"
        te = "-" if s["twin_err"] is None else f"{s['twin_err']:.1f}"
        lines.append(f"  {n:<14}{s['days']:>5}{s['sleeps']:>8}{s['asleep_steps'] / 4:>10.1f}{len(s['late_wakes']):>6}"
                     f"{s['precheck']:>10}{s['breach_steps']:>8}{te:>10}  {rb}")
    if rec.get("twin_capacity"):
        lines.append("  twin capacity (Mbit/s at 100 % PRB): "
                     + ", ".join(f"{k} {v:g}" for k, v in sorted(rec["twin_capacity"].items())))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI: ingest runs, show what a run of each network would read, or forget a run."""
    ap = argparse.ArgumentParser(prog="python -m agent.memory", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("ingest", help="add finished runs as days")
    i.add_argument("db")
    i.add_argument("runs", nargs="+")
    s = sub.add_parser("show", help="what a run would read")
    s.add_argument("db")
    s.add_argument("--network", default=None, help="default: every network in the store")
    s.add_argument("--days", type=int, default=None, help="default: $memory_days")
    f = sub.add_parser("forget", help="remove a run")
    f.add_argument("db")
    f.add_argument("run")
    args = ap.parse_args(argv)
    mem = Memory(args.db)
    try:
        if args.cmd == "ingest":
            for run in args.runs:
                day = mem.ingest(run)
                rb = sum(len(s["rollbacks"]) for s in day["sectors"].values())
                print(f"{Path(run).name}: {day['network']}, {day['steps']} steps, {len(day['sectors'])} sectors, "
                      f"{rb} rollback(s), {day['network_events']} network-wide event step(s)")
        elif args.cmd == "show":
            if args.days is None:
                from agent.policy import DEFAULT_POLICY
                args.days = int(DEFAULT_POLICY.memory_days)
            for net in ([args.network] if args.network else mem.networks()):
                print(format_record(mem.record(net, args.days)))
        else:
            print("removed" if mem.forget(args.run) else "not in the store")
    finally:
        mem.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
