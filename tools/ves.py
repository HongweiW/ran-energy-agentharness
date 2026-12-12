"""
Alarms from VES fault events (plan step 10, roadmap #8): the adapter for the operator's fault management.

VES (the O-RAN / ONAP Virtual Event Streaming format, listener version 7.2.1) carries a fault as a JSON event:
commonEventHeader (domain "fault", sourceName, lastEpochMicrosec ...) and faultFields (alarmCondition,
eventSeverity CRITICAL | MAJOR | MINOR | WARNING | NORMAL, specificProblem, alarmInterfaceA ...). NORMAL clears
the alarm with the same sourceName, alarmCondition and alarmInterfaceA. Heartbeat events (domain "heartbeat")
say the feed is alive when nothing is wrong.

The adapter reads a spool file, one event per line, as a VES collector forwards them (the collector's own
transport, HTTP or Kafka, ends there). Each fetch reads the lines added since the last one.

Cells: alarmInterfaceA, else sourceName, names the cell. "S1/N1/C2" (site/band/sector) and "S1/C2" map to the
sector S1/C2, whose N1 cell is the one the harness may sleep; an alarm on the sector's N12 (coverage) cell holds
it too, as its users would move there. A bare site name ("S1") holds every sector of the site. An alarm that
names nothing the network has is kept in `extra.unmapped`.

Severity: CRITICAL -> critical, MAJOR -> high, MINOR -> medium, WARNING -> low (agent/energy_policy/state.py:
critical and high need a person on a sleeping cell).

Freshness: observed_at is the newest event of any kind; age_s = now - that. No event yet: age None (infinitely
old). No spool file: ok False.

The FM stand-in (tests, the live oCUDU run):
    python -m tools.ves heartbeat --spool F --every 30 [--for 3600]
    python -m tools.ves raise --spool F --cell S1/N1/C2 --condition "RU temperature high" --severity MAJOR
    python -m tools.ves clear --spool F --cell S1/N1/C2 --condition "RU temperature high"
    python -m tools.ves show --spool F

Role in the harness: the first live data source (plan step 10). tools/sources.build() makes a VesAlarms for
alarm_fault when the sources file says adapter: ves; agent/context.assemble fetches it each step in place of
faults.csv. The CLI is the fault-management stand-in used by the tests and the live oCUDU day to raise, clear
and heartbeat alarms.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from tools.sources import Observation

SEVERITY = {"CRITICAL": "critical", "MAJOR": "high", "MINOR": "medium", "WARNING": "low"}
RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
LISTENER = "7.2.1"


def _iso(epoch_s: float) -> str:
    """Epoch seconds as an ISO time in UTC, to the second."""
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat(timespec="seconds")


def event(domain: str, source: str = "fm-standin", *, condition: str = "", severity: str = "MAJOR",
          problem: str = "", interface: str = "", interval_s: int = 60, now: float | None = None,
          seq: int = 0) -> dict:
    """A VES 7.2.1 event: domain "fault" (severity NORMAL clears) or "heartbeat"."""
    us = int((time.time() if now is None else now) * 1e6)
    hdr = {"domain": domain, "eventId": f"{domain}-{uuid.uuid4().hex[:12]}",
           "eventName": f"{domain}_ran_{(condition or 'heartbeat').replace(' ', '_')}",
           "sourceName": source, "reportingEntityName": "fm-standin", "priority": "High",
           "startEpochMicrosec": us, "lastEpochMicrosec": us, "sequence": seq,
           "version": "4.1", "vesEventListenerVersion": LISTENER}
    if domain == "heartbeat":
        return {"event": {"commonEventHeader": hdr,
                          "heartbeatFields": {"heartbeatFieldsVersion": "3.0", "heartbeatInterval": interval_s}}}
    return {"event": {"commonEventHeader": hdr, "faultFields": {
        "faultFieldsVersion": "4.0", "alarmCondition": condition, "eventSeverity": severity,
        "specificProblem": problem or condition, "eventSourceType": "gNB-DU", "vfStatus": "Active",
        **({"alarmInterfaceA": interface} if interface else {})}}}


def append(spool: str | Path, ev: dict) -> None:
    """Append one event to the spool file, as a VES collector would forward it."""
    p = Path(spool)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(ev) + "\n")


def sector_of(name: str) -> str:
    """The sector an alarm target names: "S1/N1/C2" and "S1/C2" are both "S1/C2"; a bare site name is returned
    as it is.
    """
    parts = [x for x in str(name).split("/") if x]
    return f"{parts[0]}/{parts[2]}" if len(parts) == 3 else "/".join(parts)


class VesAlarms:
    """The alarm_fault tool's live adapter: VES events from a spool file."""
    name, live = "alarm_fault", True

    def __init__(self, spool: str | Path, clock=time.time):
        """Start reading the spool from its beginning; clock gives "now" for the age (a test passes its own).
        """
        self.spool, self.clock = Path(spool), clock
        self.offset = 0
        self.alarms: dict[tuple, dict] = {}        # (source, condition, interface) -> the raising event's fields
        self.newest: float | None = None           # epoch s of the newest event of any kind
        self.bad_lines = 0

    def _read(self) -> None:
        """Read the complete lines added since the last fetch: update the newest event time, raise or clear
        (severity NORMAL) alarms, count lines that are not VES events. A shorter file means it was rotated:
        read it again from the start.
        """
        size = self.spool.stat().st_size
        if size < self.offset:                     # the collector rotated the file: read it again
            self.offset, self.alarms = 0, {}
        with self.spool.open() as f:
            f.seek(self.offset)
            chunk = f.read()
        done = chunk.rfind("\n") + 1               # a line still being written waits for the next fetch
        self.offset += len(chunk[:done].encode())
        for line in chunk[:done].splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)["event"]
                hdr = ev["commonEventHeader"]
                t = float(hdr["lastEpochMicrosec"]) / 1e6
            except (ValueError, KeyError, TypeError):
                self.bad_lines += 1
                continue
            self.newest = t if self.newest is None else max(self.newest, t)
            if hdr.get("domain") != "fault":
                continue
            ff = ev.get("faultFields") or {}
            key = (hdr.get("sourceName", ""), ff.get("alarmCondition", ""), ff.get("alarmInterfaceA", ""))
            if str(ff.get("eventSeverity", "")).upper() == "NORMAL":
                self.alarms.pop(key, None)
            else:
                self.alarms[key] = {"severity": SEVERITY.get(str(ff.get("eventSeverity", "")).upper(), "high"),
                                    "fault_type": ff.get("specificProblem") or ff.get("alarmCondition", ""),
                                    "target": ff.get("alarmInterfaceA") or hdr.get("sourceName", ""),
                                    "since": _iso(t)}

    def fetch(self, t=None, names: dict[int, str] | None = None, **kw) -> Observation:
        """The active alarms per cell for the harness (the most severe per cell, a site alarm on all its
        sectors), with the feed's age; ok False when the spool is missing or unreadable.
        """
        src = f"ves:{self.spool}"
        if not self.spool.exists():
            return Observation({}, None, src, None, False, f"no spool file {self.spool}")
        try:
            self._read()
        except OSError as e:
            return Observation({}, None, src, None, False, f"spool unreadable: {e}")
        by_sector = {sector_of(n): c for c, n in (names or {}).items()}
        value: dict[int, dict] = {}
        unmapped = []
        for a in self.alarms.values():
            target = a["target"]
            cells = ([by_sector[sector_of(target)]] if sector_of(target) in by_sector else
                     [c for s, c in by_sector.items() if s.split("/")[0] == target])
            if not cells:
                unmapped.append({k: a[k] for k in ("target", "fault_type", "severity")})
            for c in cells:
                old = value.get(c)
                if old is None or RANK[a["severity"]] > RANK[old["severity"]]:
                    value[c] = {"active": True, "fault_type": a["fault_type"], "severity": a["severity"]}
        age = None if self.newest is None else round(max(0.0, self.clock() - self.newest), 1)
        extra = {k: v for k, v in (("unmapped", unmapped), ("bad_lines", self.bad_lines)) if v}
        return Observation(value, _iso(self.newest) if self.newest is not None else None, src, age, extra=extra)


def main(argv: list[str] | None = None) -> int:
    """CLI of the FM stand-in: raise or clear an alarm, write heartbeats, or show what the adapter reads."""
    ap = argparse.ArgumentParser(prog="python -m tools.ves", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("raise", "clear"):
        s = sub.add_parser(name)
        s.add_argument("--spool", required=True)
        s.add_argument("--cell", required=True, help="alarmInterfaceA: S1/N1/C2, S1/C2 or a site S1")
        s.add_argument("--condition", required=True)
        s.add_argument("--source", default="du-1")
        if name == "raise":
            s.add_argument("--severity", default="MAJOR", choices=list(SEVERITY))
    hb = sub.add_parser("heartbeat")
    hb.add_argument("--spool", required=True)
    hb.add_argument("--every", type=float, default=0, help="seconds between heartbeats (0: one)")
    hb.add_argument("--for", dest="duration", type=float, default=0, help="stop after this many seconds")
    sh = sub.add_parser("show")
    sh.add_argument("--spool", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "raise":
        append(a.spool, event("fault", a.source, condition=a.condition, severity=a.severity, interface=a.cell))
    elif a.cmd == "clear":
        append(a.spool, event("fault", a.source, condition=a.condition, severity="NORMAL", interface=a.cell))
    elif a.cmd == "heartbeat":
        start, seq = time.time(), 0
        while True:
            append(a.spool, event("heartbeat", interval_s=int(a.every or 60), seq=seq))
            seq += 1
            if not a.every or (a.duration and time.time() - start + a.every > a.duration):
                break
            time.sleep(a.every)
    else:
        v = VesAlarms(a.spool)
        o = v.fetch()
        print(json.dumps({"age_s": o.age_s, "observed_at": o.observed_at, "ok": o.ok, "error": o.error,
                          "alarms": [dict(zip(("source", "condition", "interface"), k), **x)
                                     for k, x in v.alarms.items()]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
