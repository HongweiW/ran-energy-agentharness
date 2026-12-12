"""
Structured operator intent (plan step 8, roadmap #5): what the operator wants, per area and hour, in a file the
system checks, compiles into the policy and reports on.

    intents:
      - id: qos-downtown
        scope: {places: [downtown]}        # or sectors: [...], sites: [gNB01], or all
        expectation: {min_user_throughput_mbps: 7}
        window: "07:00-23:00"              # optional; "22:00-06:00" wraps midnight
        priority: 1
      - id: energy-day
        scope: all
        expectation: {energy_saving_kwh_day: 18}
        priority: 2

    python -m agent.intent check FILE [--backend mock|ocudu]   # the conflict check
    python -m agent.intent draft "keep downtown above 7 Mbps by day, save 18 kWh a day" [--llm]
    python -m agent.intent report RUN                           # fulfilment over the day

What each expectation does:
  min_user_throughput_mbps, scope all, no window   the network intent (replaces --intent)
  min_user_throughput_mbps, any other scope/window a floor for those sectors in those hours: an override of
                                                   $sector_floor_mbps (blk.sector_floor, wake.sector_floor), and
                                                   the ops layer's rollback and pre-check use it for those sectors.
                                                   It needs the per-cell policy, which a scoped intent switches on.
  energy_saving_kwh_day                            a target that is reported, not enforced: the controller never
                                                   trades QoS for energy

The check rejects, with the reason: an unknown scope or expectation, duplicate ids, an energy intent that
outranks a QoS intent, an energy target above what the network could save with every capacity cell asleep all
day, a floor outside $sector_floor_mbps's bounds, and two QoS intents of the same priority whose scopes and
hours overlap with different floors (which one wins is the operator's call). Overlaps at different priorities
are reported: the stricter floor applies.

The step report (logged as `intents`) gives each intent met / at_risk / missed / inactive with the value and
the reason; the day report the share of its active steps met (agent/intent.day_report, the dashboard's Intents
tab, the NOC report).

Role in the harness: the operator's side of the decision. experiments/full_harness_vtzcycle loads the file
(--intents), takes its network floor as the run's intent, and hands the IntentSet to AgentHarness. The harness
compiles the scoped floors into sector overrides once the sector names are known (overrides()), gives the ops
layer each hour's floors for its rollback and pre-check (floors_at()), and logs step_report() under `intents`.
The replay reads the same file back; the dashboard's Intents tab, the NOC report and agent/daily_report.py
read day_report(). agent/governance.py reuses the scope language (sectors_of()).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXPECTATIONS = ("min_user_throughput_mbps", "energy_saving_kwh_day")
CELLS = {"mock": 21, "viavi": 21, "ocudu": 6}          # capacity cells per backend
SECTOR_NAME = re.compile(r"^(gNB\d+|S\d+)/C\d+$")
AT_RISK = 1.1                                            # within 10 % above a floor


class IntentError(ValueError):
    """The intent set is not valid; the message lists every problem."""


@dataclass(frozen=True)
class Intent:
    """One checked intent: its id, scope (all or sectors / sites / places), kind (a throughput floor or an
    energy target), target, optional window in hours, and priority (1 is the highest).
    """
    id: str
    scope: Any                                # "all" or {"sectors"|"sites"|"places": [...]}
    kind: str                                 # one of EXPECTATIONS
    target: float
    window: tuple[float, float] | None        # hours; start > end wraps midnight
    priority: int
    doc: str = ""

    def active(self, hour: float) -> bool:
        """Whether the intent applies at this hour of the day (a window may wrap midnight)."""
        if self.window is None:
            return True
        a, b = self.window
        return a <= hour < b if a <= b else (hour >= a or hour < b)

    @property
    def network(self) -> bool:
        """True for an intent over the whole network."""
        return self.scope == "all"


@dataclass
class IntentSet:
    """The intents of one file after the checks, with the source path and the allowed overlaps reported as
    warnings.
    """
    intents: list[Intent]
    source: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def qos(self) -> list[Intent]:
        """The throughput-floor intents."""
        return [i for i in self.intents if i.kind == "min_user_throughput_mbps"]

    @property
    def energy(self) -> list[Intent]:
        """The energy-target intents."""
        return [i for i in self.intents if i.kind == "energy_saving_kwh_day"]

    def network_mbps(self) -> float | None:
        """The network intent: the all-scope floor without a window, if any."""
        v = [i.target for i in self.qos if i.network and i.window is None]
        return max(v) if v else None

    def scoped(self) -> list[Intent]:
        """The QoS intents that become sector floors."""
        return [i for i in self.qos if not (i.network and i.window is None)]

    def to_dict(self) -> dict:
        """The set in its file form, as logged in run_config.json and read back by the replay."""
        return {"source": self.source, "intents": [
            {"id": i.id, "scope": i.scope, "expectation": {i.kind: i.target},
             **({"window": _fmt_window(i.window)} if i.window else {}), "priority": i.priority,
             **({"doc": i.doc} if i.doc else {})} for i in self.intents]}


def _fmt_window(w) -> str:
    """A (start, end) hour pair as "HH:MM-HH:MM"."""
    return "-".join(f"{int(h):02d}:{int(round((h % 1) * 60)):02d}" for h in w)


def _hours(text: str) -> tuple[float, float]:
    """Parse "HH:MM-HH:MM" into a (start, end) hour pair; ValueError when malformed, outside 00:00-24:00 or
    empty.
    """
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(text))
    if not m:
        raise ValueError(f"window {text!r} must be HH:MM-HH:MM")
    a = int(m.group(1)) + int(m.group(2)) / 60
    b = int(m.group(3)) + int(m.group(4)) / 60
    if not (0 <= a <= 24 and 0 <= b <= 24):
        raise ValueError(f"window {text!r}: hours run from 00:00 to 24:00")
    if a == b:
        raise ValueError(f"window {text!r}: start and end are the same time")
    return a, b


def places() -> dict[str, list[str]]:
    """The named places of data/places.yaml, lower-cased, with their sectors ({} without the file)."""
    p = ROOT / "data" / "places.yaml"
    return {str(k).lower(): list(v) for k, v in (yaml.safe_load(p.read_text()) or {}).items()} if p.exists() else {}


def sectors_of(scope, known: list[str] | None) -> list[str]:
    """The sector names a scope stands for. known: the backend's sectors (None: any well-formed name)."""
    if scope == "all":
        return list(known or [])
    out: list[str] = []
    pl = places()
    for name in scope.get("places") or []:
        out += pl.get(str(name).lower(), [])
    for s in scope.get("sectors") or []:
        out.append(str(s))
    for site in scope.get("sites") or []:
        out += [s for s in (known or []) if s.split("/")[0] == str(site)]
        out += [s for v in pl.values() for s in v if s.split("/")[0] == str(site) and known is None]
    out = sorted(set(out))
    return [s for s in out if s in known] if known is not None else out


def load(path_or_dict, backend: str | None = None, sectors: list[str] | None = None,
         runs: list[str | Path] | None = None) -> IntentSet:
    """Read, validate and conflict-check an intent file (or its dict); with runs, also check each floor
    against what the network delivered in them (feasibility). Raises IntentError listing every problem."""
    if isinstance(path_or_dict, (str, Path)):
        src = str(path_or_dict)
        raw = yaml.safe_load(Path(path_or_dict).read_text()) or {}
    else:
        src, raw = "<dict>", dict(path_or_dict)
    errors: list[str] = []
    items = raw.get("intents")
    if not isinstance(items, list) or not items:
        raise IntentError(f"{src}: needs a non-empty list `intents`")
    out: list[Intent] = []
    for k, d in enumerate(items):
        where = f"intent {d.get('id', k + 1) if isinstance(d, dict) else k + 1}"
        if not isinstance(d, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        unknown = set(d) - {"id", "scope", "expectation", "window", "priority", "doc"}
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        scope = d.get("scope", "all")
        if scope != "all":
            if not isinstance(scope, dict) or not scope or set(scope) - {"sectors", "sites", "places"}:
                errors.append(f"{where}: scope must be `all` or a mapping of sectors / sites / places to lists")
                continue
            bad_places = [p for p in scope.get("places") or [] if str(p).lower() not in places()]
            if bad_places:
                errors.append(f"{where}: unknown place(s) {bad_places} (data/places.yaml names {sorted(places())})")
            bad = [s for s in scope.get("sectors") or [] if not SECTOR_NAME.match(str(s))
                   or (sectors is not None and s not in sectors)]
            if bad:
                errors.append(f"{where}: unknown sector(s) {bad}")
            if not sectors_of(scope, sectors) and not bad and not bad_places:
                errors.append(f"{where}: the scope names no sector of this network")
        exp = d.get("expectation") or {}
        if not isinstance(exp, dict) or len(exp) != 1 or next(iter(exp)) not in EXPECTATIONS:
            errors.append(f"{where}: expectation must be one of {list(EXPECTATIONS)} with a number")
            continue
        kind, value = next(iter(exp.items()))
        m = re.fullmatch(r"\s*(>=)?\s*([0-9.]+)\s*", str(value))
        if not m:
            errors.append(f"{where}: {kind} must be a number (or \">= number\")")
            continue
        target = float(m.group(2))
        window = None
        if d.get("window"):
            try:
                window = _hours(d["window"])
            except ValueError as e:
                errors.append(f"{where}: {e}")
        if kind == "energy_saving_kwh_day" and window is not None:
            errors.append(f"{where}: an energy target is per day; it takes no window")
        prio = d.get("priority", 1)
        if not isinstance(prio, int) or prio < 1:
            errors.append(f"{where}: priority must be an integer ≥ 1 (1 is the highest)")
            prio = 1
        out.append(Intent(str(d.get("id") or f"intent-{k + 1}"), scope, kind, target, window, prio,
                          " ".join(str(d.get("doc", "")).split())))
    s = IntentSet(out, src)
    errors += conflicts(s, backend, sectors)
    if runs and not errors:
        errors += feasibility(s, runs)
    if errors:
        raise IntentError("\n".join(errors))
    return s


def _overlap(a: Intent, b: Intent, sectors: list[str] | None) -> bool:
    """Whether two intents apply to a common sector at a common quarter-hour of the day."""
    sa, sb = set(sectors_of(a.scope, sectors)), set(sectors_of(b.scope, sectors))
    if not (a.network or b.network or sa & sb):
        return False
    hours = [h / 4 for h in range(96)]
    return any(a.active(h) and b.active(h) for h in hours)


def conflicts(s: IntentSet, backend: str | None, sectors: list[str] | None) -> list[str]:
    """The reasons the set is rejected; overlaps that are allowed go to s.warnings."""
    from agent.energy_policy import default_spec
    spec = default_spec()
    errors = []
    ids = [i.id for i in s.intents]
    for d in sorted({i for i in ids if ids.count(i) > 1}):
        errors.append(f"intent ids must be unique: {d!r} appears {ids.count(d)} times")
    lo, hi = spec.params["sector_floor_mbps"].bounds
    for i in s.qos:
        if not (lo < i.target <= hi):
            errors.append(f"{i.id}: a floor of {i.target:g} Mbit/s is outside ({lo:g}, {hi:g}]")
    for e in s.energy:
        outranked = [q.id for q in s.qos if q.priority >= e.priority]
        if outranked:
            errors.append(f"{e.id}: an energy intent (priority {e.priority}) may not rank with or above QoS intents "
                          f"{outranked}: the controller never trades QoS for energy; give it a larger number")
        n = len(sectors) if sectors else CELLS.get(backend or "", 21)
        w = max_saving_w(spec)
        cap = n * w * 24 / 1000
        if e.target > cap:
            errors.append(f"{e.id}: {e.target:g} kWh/day is more than this network can save: its {n} capacity "
                          f"cells asleep all day save {cap:.1f} kWh ({w:g} W each, levers.yaml)")
    q = s.qos
    for x in range(len(q)):
        for y in range(x + 1, len(q)):
            a, b = q[x], q[y]
            if a.target == b.target or a.network != b.network and (a.window is None and a.network
                                                                   or b.window is None and b.network):
                continue        # the network mean and a sector floor measure different things
            if sectors_of(a.scope, sectors) == sectors_of(b.scope, sectors) and a.window == b.window:
                errors.append(f"{a.id} and {b.id}: two floors for the same sectors and hours "
                              f"({a.target:g} and {b.target:g} Mbit/s): which one is meant?")
            elif _overlap(a, b, sectors):
                s.warnings.append(f"{a.id} and {b.id} overlap: where both are active the stricter floor "
                                  f"({max(a.target, b.target):g} Mbit/s) applies")
    return errors


def max_saving_w(spec) -> float:
    """The most one capacity cell can save: idle power less its deepest sleep's (levers.yaml). The load-
    dependent power moves with the users, so this bounds any day's saving from above."""
    p = spec.power()
    return p["p_idle_w"] - (min(p["p_light_w"], p["p_deep_w"]) if p["deep_sleep"] else p["p_light_w"])


def feasibility(s: IntentSet, runs: list[str | Path]) -> list[str]:
    """Check each floor against recorded runs of the same network, at the steps where every capacity cell
    was on air (what no controller can beat): a floor missed at every such step of its hours is infeasible
    (returned, the set is rejected); one missed at some of them goes to s.warnings with the times."""
    import pandas as pd
    errors = []
    seen: dict[str, list[tuple[str, float]]] = {}       # intent id -> [(hh:mm, value)] at all-awake steps
    for run in runs:
        for line in (Path(run) / "iterations.jsonl").read_text().splitlines():
            r = json.loads(line) if line.strip() else None
            kp = (r or {}).get("pre_kpis") or {}
            per = kp.get("per_site") or {}
            if not per or any(v.get("n1_sleeping") for v in per.values()):
                continue
            t = pd.Timestamp(r["timestamp"])
            for i in s.qos:
                if not i.active(t.hour + t.minute / 60):
                    continue
                if i.network and i.window is None:
                    v = kp.get("avg_throughput_mbps")
                else:
                    secs = sorted(per) if i.scope == "all" else sectors_of(i.scope, sorted(per))
                    vals = [per[k]["avg_qos"] for k in secs if per[k].get("ue_reports")]
                    v = min(vals) if vals else None
                if v is not None:
                    seen.setdefault(i.id, []).append((t.strftime("%H:%M"), float(v)))
    for i in s.qos:
        pts = seen.get(i.id) or []
        short = [(h, v) for h, v in pts if v < i.target]
        if pts and len(short) == len(pts):
            errors.append(f"{i.id}: infeasible: with every capacity cell on air the scope's users got at most "
                          f"{max(v for _, v in pts):.2f} Mbit/s in its hours ({len(pts)} steps of the recorded "
                          f"run(s)), under the floor of {i.target:g}")
        elif short:
            s.warnings.append(f"{i.id}: missed at {len(short)} of {len(pts)} recorded steps with every capacity "
                              f"cell on air ({', '.join(h for h, _ in short[:6])}{' …' if len(short) > 6 else ''}): "
                              f"no controller meets it there")
    return errors


# ── into the policy ──────────────────────────────────────────────────────────

def overrides(s: IntentSet, sectors: list[str] | None = None) -> list:
    """The sector floors as overrides (agent/energy_policy/spec.Override), the lowest floor first: where two
    are active for a sector, the later one, the stricter floor, applies (as in floors_at)."""
    from agent.energy_policy.spec import Override
    out = []
    for i in sorted(s.scoped(), key=lambda i: i.target):
        secs = sectors_of(i.scope, sectors) if i.scope != "all" else (list(sectors) if sectors else
                                                                       sorted({x for v in places().values() for x in v}))
        out.append(Override(f"intent {i.id}", tuple(secs), {"sector_floor_mbps": i.target}, "per_cell", True,
                            i.doc or f"from intent {i.id}", "intents", i.window))
    return out


def floors_at(s: IntentSet, hour: float, sectors: list[str]) -> list[tuple[str, float, frozenset]]:
    """[(intent id, floor, its sectors)] for the floors active at this hour, for the ops layer."""
    return [(i.id, i.target, frozenset(sectors if i.scope == "all" else sectors_of(i.scope, sectors)))
            for i in s.scoped() if i.active(hour)]


# ── the report ───────────────────────────────────────────────────────────────

def step_report(s: IntentSet, timestamp, kpis: dict, saved_kwh_so_far: float, network_mbps: float) -> dict:
    """{intent id: {"status", "value", "target", "why"}} for one step's measurement (post_kpis or pre_kpis)."""
    import pandas as pd
    t = pd.Timestamp(timestamp)
    hour = t.hour + t.minute / 60
    per = (kpis or {}).get("per_site") or {}
    out: dict[str, dict] = {}
    for i in s.qos:
        if not i.active(hour):
            out[i.id] = {"status": "inactive", "target": i.target}
            continue
        if i.network and i.window is None:
            vals = {"network": float((kpis or {}).get("avg_throughput_mbps") or 0.0)}
        else:
            secs = list(per) if i.scope == "all" else sectors_of(i.scope, sorted(per))
            vals = {k: float(per[k]["avg_qos"]) for k in secs
                    if per.get(k, {}).get("ue_reports") and per[k].get("avg_qos") is not None}
        if not vals:
            out[i.id] = {"status": "met", "target": i.target, "value": None, "why": "no users in scope"}
            continue
        worst = min(vals, key=vals.get)
        v = vals[worst]
        scope = list(per) if i.scope == "all" else sectors_of(i.scope, sorted(per))
        asleep = sum(1 for k in scope if per.get(k, {}).get("n1_sleeping"))
        status = "missed" if v < i.target else "at_risk" if v < i.target * AT_RISK else "met"
        why = f"{worst} at {v:.2f} Mbit/s" + ("" if status == "met" else
                                              f", {asleep} capacity cell(s) in scope asleep" if asleep else
                                              ", every capacity cell in scope on air")
        out[i.id] = {"status": status, "target": i.target, "value": round(v, 2), "why": why}
    for e in s.energy:
        frac = (hour + 0.25) / 24
        pace = e.target * frac
        status = ("met" if saved_kwh_so_far >= e.target else "missed" if frac >= 1 else
                  "at_risk" if saved_kwh_so_far < pace else "on_track")
        out[e.id] = {"status": status, "target": e.target, "value": round(saved_kwh_so_far, 2),
                     "why": f"{saved_kwh_so_far:.2f} kWh saved so far, {pace:.2f} at an even pace"}
    return out


def day_report(rows: list[dict]) -> dict:
    """{intent id: {"active_steps", "met", "at_risk", "missed", "met_share", "final"}} from a run's log."""
    out: dict[str, dict] = {}
    for r in rows:
        for iid, v in (r.get("intents") or {}).items():
            d = out.setdefault(iid, {"active_steps": 0, "met": 0, "at_risk": 0, "missed": 0, "on_track": 0})
            if v["status"] == "inactive":
                continue
            d["active_steps"] += 1
            d[v["status"]] = d.get(v["status"], 0) + 1
            d["final"] = v
    for d in out.values():
        n = d["active_steps"]
        d["met_share"] = round((d["met"] + d["at_risk"] + d["on_track"]) / n, 3) if n else None
    return out


# ── the natural-language front end ───────────────────────────────────────────

_CLAUSE = re.compile(r"\s*(?:,|;|\band\b)\s*(?=keep|save)", re.I)
_SAVE = re.compile(r"save\s+(?:(?P<n>\d+(?:\.\d+)?)\s*kwh(?:\s*(?:a|per)\s*day)?|what you can)(?P<when>.*)$", re.I)


def draft(text: str, sectors: list[str] | None = None) -> dict:
    """The grammar's draft: {"intents": [...]} or {"unclear": why}. Clauses: keep <place> above <N> Mbit/s
    [by day | at night | from H to H]; save <N> kWh a day; save what you can [...] (best effort: no intent)."""
    from agent.subagents.author import draft_rules
    out, notes = [], []
    for k, clause in enumerate(c for c in _CLAUSE.split(text.strip().rstrip(".")) if c.strip()):
        clause = clause.strip()
        if clause.lower().startswith("keep"):
            d = draft_rules(clause, sectors or sorted({s for v in places().values() for s in v}))
            if "override" not in d:
                return {"unclear": f"{clause!r}: {d['unclear']}"}
            o = d["override"]
            where = re.match(r"keep\s+(.+?)\s+(?:above|over|at least)", clause, re.I).group(1).strip()
            w = where.lower().removeprefix("the ").strip()
            scope = ("all" if w in ("network", "whole network", "all", "all sectors", "every sector")
                     else {"places": [w]} if w in places() else {"sectors": o["sectors"]})
            out.append({"id": f"qos-{re.sub(r'[^a-z0-9]+', '-', w)}", "scope": scope,
                        "expectation": {"min_user_throughput_mbps": o["params"]["sector_floor_mbps"]},
                        **({"window": _fmt_window(o["hours"])} if o.get("hours") else {}), "priority": 1})
        else:
            m = _SAVE.match(clause)
            if not m:
                return {"unclear": f"{clause!r}: not a keep or save clause"}
            if m.group("n"):
                out.append({"id": "energy-day", "scope": "all",
                            "expectation": {"energy_saving_kwh_day": float(m.group("n"))}, "priority": 2})
            else:
                notes.append(f"{clause!r}: best effort is what the solver does; no intent needed")
    if not out:
        return {"unclear": "no keep or save clause with a number"}
    return {"intents": out, **({"notes": notes} if notes else {})}


def draft_llm(text: str, llm, sectors: list[str] | None = None) -> dict:
    """The LLM's draft (agent/prompts/intent.v1, reply intent.set), in the form of draft()."""
    from agent.llm_call import call
    from agent.llm_json import find_json
    from agent.prompts import render
    pl = places()
    secs = sectors or sorted({x for v in pl.values() for x in v})
    user = (f"Operator: {text}\n\nPlaces: {json.dumps(pl)}\n\nSectors: {', '.join(secs)}")
    out = call(llm, [{"role": "system", "content": render("intent.v1", {})},
                     {"role": "user", "content": user}], reply="intent.set")
    if out.status != "ok":
        return {"unclear": f"LLM {out.status}: {out.error}"}
    v = find_json(out.content, lambda x: isinstance(x, dict) and isinstance(x.get("intents"), list))
    if v is None:
        return {"unclear": "LLM reply unreadable"}
    items = []
    for d in v["intents"]:
        if not isinstance(d, dict) or d.get("kind") not in EXPECTATIONS:
            continue
        place = str(d.get("place") or "").strip().lower()
        scope = ("all" if place in ("all", "network") or (not place and not d.get("sectors"))
                 else {"places": [place]} if place else {"sectors": [str(x) for x in d.get("sectors") or []]})
        items.append({"id": str(d.get("id") or f"intent-{len(items) + 1}"), "scope": scope,
                      "expectation": {d["kind"]: d.get("target")},
                      **({"window": d["window"]} if d.get("window") else {}),
                      "priority": d.get("priority") if isinstance(d.get("priority"), int) else 1})
    if not items:
        return {"unclear": str(v.get("unclear") or "no intent in the reply")}
    return {"intents": items, **({"notes": [f"unclear: {v['unclear']}"]} if v.get("unclear") else {})}


def main(argv: list[str] | None = None) -> int:
    """CLI: check an intent file, draft one from words (grammar or LLM, then checked), or report a run's
    fulfilment per intent.
    """
    ap = argparse.ArgumentParser(prog="python -m agent.intent", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate and conflict-check an intent file")
    c.add_argument("file")
    c.add_argument("--backend", default=None, choices=sorted(CELLS))
    c.add_argument("--runs", nargs="*", default=None,
                   help="recorded runs of the same network: reject floors it never delivered")
    d = sub.add_parser("draft", help="turn words into an intent file to confirm")
    d.add_argument("text")
    d.add_argument("--llm", action="store_true", help="draft with the LLM (intent.v1) instead of the grammar")
    d.add_argument("--out", default=None)
    r = sub.add_parser("report", help="the intents' fulfilment over a recorded run")
    r.add_argument("run")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        try:
            s = load(a.file, a.backend, runs=a.runs)
        except IntentError as e:
            print("REJECTED:\n  " + "\n  ".join(str(e).splitlines()))
            return 1
        print(f"{a.file}: {len(s.intents)} intent(s) valid; network floor "
              f"{s.network_mbps() if s.network_mbps() is not None else '(from --intent)'}; "
              f"{len(s.scoped())} sector floor(s); {len(s.energy)} energy target(s)")
        for w in s.warnings:
            print(f"  note: {w}")
        return 0
    if a.cmd == "draft":
        if a.llm:
            from experiments.common import get_llm
            res = draft_llm(a.text, get_llm())
        else:
            res = draft(a.text)
        if "intents" not in res:
            print(f"not expressible: {res['unclear']}")
            return 1
        text = ("# Drafted by python -m agent.intent draft" + (" --llm" if a.llm else "") +
                f" from: {a.text}\n# Read it, then run with --intents FILE.\n") + \
            yaml.safe_dump({"intents": res["intents"]}, sort_keys=False, allow_unicode=True)
        print(text)
        for n in res.get("notes", []):
            print(f"note: {n}")
        try:
            load(yaml.safe_load(text))
            print("check: valid")
        except IntentError as e:
            print("check: REJECTED\n  " + "\n  ".join(str(e).splitlines()))
            return 1
        if a.out:
            Path(a.out).write_text(text)
        return 0
    rows = [json.loads(x) for x in (Path(a.run) / "iterations.jsonl").read_text().splitlines() if x]
    rep = day_report(rows)
    if not rep:
        print("this run has no intents")
        return 1
    for iid, d in rep.items():
        share = "–" if d["met_share"] is None else f"{100 * d['met_share']:.0f} %"
        print(f"{iid:24s} active {d['active_steps']:3d} steps, met {share}, missed {d['missed']}; "
              f"last: {d.get('final', {}).get('why', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
