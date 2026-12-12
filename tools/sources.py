"""
Where the tools' data comes from (plan step 10, roadmap #8): one DataSource per tool, every answer timestamped.

    fetch(t, **kw) -> Observation(value, observed_at, source, age_s, ok, error)

  value        what the tool returns, in the shape agent/context.py reads (alarm_fault: {cell: {"active",
               "fault_type", "severity"}}, ...)
  observed_at  when the source last confirmed the data, ISO time: the step's own time for a file read at that
               time, the wall clock of the newest event for a live feed
  age_s        how old that was when fetched; None when the source never answered (counts as infinitely old)
  ok           False when the fetch failed (error says why): the value is then empty, never a guess

Adapters:
  csv   the synthetic files in data/ (tools/*.py), read at the step's time: age 0 by construction. The default
        for every tool, so experiments run as before.
  ves   tools/ves.py: alarms from VES 7.x fault and heartbeat events, as a VES collector forwards them (a
        spool file, one JSON event per line). Age = now - the newest event.

PM (the measurement itself) is not a tool: its age comes with the KPIs, per sector, from a backend whose
reports are timestamped (oCUDU: the DU's 1 s reports; ocudu_rsg/scenario.parse_reports).

The policy decides what a stale source means (policies/energy/rules.yaml): an alarm feed older than
$max_alarm_age_s, or missing, holds every new sleep and capacity cut (guard.alarm_feed, cl.alarm_feed); a sector
whose PM is older than $max_pm_age_s is not put to sleep (blk.pm_stale).

A sources file (--sources FILE; policies/sources/*.yaml):

    sources:
      alarm_fault: {adapter: ves, spool: output/fm/ves.jsonl}

Every tool not named stays csv. A run with a live source logs what each live source returned at each step
(`sources` in iterations.jsonl), and replay reads that back (Recorded) instead of asking the source again.

Role in the harness: the "observe" step's contract with the outside world. experiments/ full_harness_vtzcycle
checks the sources file with load_sources() and builds the live adapters with build(); agent/context.assemble
fetches each live source once per step and logs its Observation under `sources`, so the policy can hold sleeps
on stale data (guard.alarm_feed, blk.pm_stale) and the replay can read the same answers back through Recorded
instead of asking the feed again.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml

LIVE_ADAPTERS = ("ves",)
ADAPTERS = ("csv", *LIVE_ADAPTERS)
TOOLS_WITH_SOURCES = ("alarm_fault",)       # the tools a live adapter exists for so far


@dataclass
class Observation:
    """One answer of a data source: the value in the tool's shape, when the source last confirmed it, which
    source it was, its age in seconds, whether the fetch worked (and why not), and adapter extras.
    """
    value: Any
    observed_at: str | None
    source: str
    age_s: float | None = 0.0
    ok: bool = True
    error: str = ""
    extra: dict = field(default_factory=dict)    # what else the adapter knows (unmapped alarms, bad lines ...)

    @property
    def age(self) -> float:
        """age_s, with "never answered" as infinitely old."""
        return math.inf if self.age_s is None else float(self.age_s)

    def meta(self) -> dict:
        """The observation without its value, as logged: source, observed_at, age_s, ok, and error or extras
        when there are any.
        """
        return {k: v for k, v in asdict(self).items() if k != "value" and (v or k in ("age_s", "ok"))}


class DataSource(Protocol):
    """What agent/context.py needs from a source: a name, whether it is live, and fetch(t, **kw)."""
    name: str
    live: bool

    def fetch(self, t, **kw) -> Observation: ...


class CsvSource:
    """A tool's synthetic file, read at the step's time (the tool's own query function)."""
    live = False

    def __init__(self, name: str, query: Callable[..., Any], path: str = ""):
        """Wrap a tool's query function (and the file it reads, for the log) as a source."""
        self.name, self.query, self.path = name, query, path

    def fetch(self, t, **kw) -> Observation:
        """The tool's file read at the step's time; always fresh (age 0)."""
        return Observation(self.query(timestamp=t, **kw), str(t), f"csv:{self.path or self.name}", 0.0)


class Recorded:
    """What a live source returned at each step of a logged run (replay): {step timestamp: logged entry}."""
    live = True

    def __init__(self, name: str, entry: dict):
        """Hold what the live source returned at one logged step."""
        self.name, self.entry = name, entry

    def fetch(self, t, **kw) -> Observation:
        """The logged answer as an Observation again (alarm cell keys back to ints)."""
        e = self.entry
        value = e.get("value") or {}
        if self.name == "alarm_fault":               # JSON keys are strings; cells are ints
            value = {int(k): v for k, v in value.items()}
        return Observation(value, e.get("observed_at"), e.get("source", "recorded"), e.get("age_s"),
                           e.get("ok", True), e.get("error", ""), e.get("extra") or {})


class SourcesError(ValueError):
    """A sources file is not valid; the message lists the problems."""
    pass


def load_sources(path_or_dict) -> dict:
    """A sources file -> {tool: config}, checked. The adapters are built per run by build()."""
    raw = path_or_dict if isinstance(path_or_dict, dict) else yaml.safe_load(Path(path_or_dict).read_text())
    cfg = (raw or {}).get("sources") or {}
    errors = []
    for tool, c in cfg.items():
        if tool not in TOOLS_WITH_SOURCES:
            errors.append(f"{tool}: no live adapter for this tool yet (one of {list(TOOLS_WITH_SOURCES)})")
            continue
        a = (c or {}).get("adapter")
        if a not in ADAPTERS:
            errors.append(f"{tool}: adapter {a!r}, one of {list(ADAPTERS)}")
        if a == "ves" and not c.get("spool"):
            errors.append(f"{tool}: the ves adapter needs spool: FILE")
    if errors:
        raise SourcesError("\n".join(errors))
    return {k: dict(v) for k, v in cfg.items()}


def build(cfg: dict | None, base: Path | None = None) -> dict[str, DataSource]:
    """{tool: adapter} for the live sources of a config (the csv ones stay with agent/context.py)."""
    out: dict[str, DataSource] = {}
    for tool, c in (cfg or {}).items():
        if c.get("adapter") == "ves":
            from tools.ves import VesAlarms
            spool = Path(c["spool"])
            out[tool] = VesAlarms(spool if spool.is_absolute() or base is None else base / spool)
    return out
