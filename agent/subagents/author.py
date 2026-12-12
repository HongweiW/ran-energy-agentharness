"""
The policy author (plan step 7, offline): an operator's intent in words becomes an override of
policies/energy/overrides/, checked by the policy loader and replayed on recorded runs; a person enables it.

    python -m agent.energy_policy author "keep downtown above 10 Mbit/s by day" --runs RUN... [--llm] [--out F]

Two drafters, scored against each other on the same checks:
  rules  a small grammar: keep <place|site|sector[s]|the network> above <N> Mbit/s [by day | at night |
         from H to H]  ->  sector_floor_mbps = N for those sectors, group per_cell, the hours
  llm    the Planner's model with agent/prompts/author.v1 (reply policy.override): any wording, any
         parameter an override may set; what it could not express it says in "unclear"
Either draft then goes through the same gate: it is written into a copy of the policy folder (enabled) and
loaded (every check of `python -m agent.energy_policy check`), then each run is replayed with and without it
(per_cell on, the run's own policy otherwise), and the change in sleep candidates and wakes is reported. The
proposal is written with enabled: false. Nothing is applied: a person reads the report, moves the file into
policies/energy/overrides/ and sets enabled: true.

Role in the harness: the offline way for an operator's wording to become policy without editing YAML by hand.
Its output never reaches a running loop on its own: a proposal is written with enabled: false and only applies
once a person enables it under policies/energy/overrides/. agent/intent.py reuses places(), resolve() and
draft_rules() to read structured intents written in words.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
PLACES = ROOT / "data" / "places.yaml"
HOURS = {"by day": [7, 22], "during the day": [7, 22], "at night": [22, 7], "overnight": [22, 7]}
_KEEP = re.compile(r"keep\s+(?P<where>.+?)\s+(?:above|over|at least)\s+(?P<n>\d+(?:\.\d+)?)\s*(?:mbit/s|mbps|mb/s)"
                   r"(?P<when>.*)$", re.I)
_FROM = re.compile(r"(?:from|between)\s+(\d{1,2})(?::00)?\s*(?:h\s*)?(?:to|and|-)\s+(\d{1,2})", re.I)


def places() -> dict[str, list[str]]:
    """The named places of data/places.yaml, lower-cased, each with its sector names ({} when the file is
    missing). The author and agent/intent.py resolve "downtown" and the like through it.
    """
    return {str(k).lower(): list(v) for k, v in (yaml.safe_load(PLACES.read_text()) or {}).items()} \
        if PLACES.exists() else {}


def resolve(where: str, sectors: list[str]) -> list[str]:
    """The sectors a place name stands for: a named place (data/places.yaml), a site ("gNB02"), sector
    names, or the whole network."""
    w = where.strip().lower().removeprefix("the ").strip()
    if w in ("network", "whole network", "all", "all sectors", "every sector"):
        return list(sectors)
    pl = places()
    if w in pl:
        return list(pl[w])
    picked = []
    for tok in re.split(r"[,\s]+(?:and\s+)?|\s+and\s+", where):
        tok = tok.strip().removeprefix("site").strip()
        if not tok:
            continue
        exact = [s for s in sectors if s.lower() == tok.lower()]
        site = [s for s in sectors if s.split("/")[0].lower() == tok.lower()]
        picked += exact or site
    return sorted(set(picked))


def draft_rules(intent: str, sectors: list[str]) -> dict:
    """The grammar's draft: {"override": {...}} or {"unclear": why}."""
    m = _KEEP.search(intent.strip().rstrip("."))
    if not m:
        return {"unclear": "not of the form: keep <place> above <N> Mbit/s [by day | at night | from H to H]"}
    where, n, when = m.group("where"), float(m.group("n")), m.group("when").strip().lower()
    chosen = resolve(where, sectors)
    if not chosen:
        return {"unclear": f"unknown place {where!r}: name sectors, a site, or a place of data/places.yaml"}
    hours = None
    for k, v in HOURS.items():
        if k in when:
            hours = v
    f = _FROM.search(when)
    if f:
        hours = [int(f.group(1)), int(f.group(2))]
    if when and hours is None and when not in ("always", "all day"):
        return {"unclear": f"time {when!r} not understood (by day, at night, from H to H)"}
    o = {"name": f"author: {where.strip()} ≥ {n:g} Mbit/s", "sectors": chosen,
         "params": {"sector_floor_mbps": n}, "group": "per_cell", "enabled": False,
         "doc": f"Written by the policy author from: \"{intent.strip()}\"."}
    if hours:
        o["hours"] = hours
    return {"override": o}


def draft_llm(intent: str, sectors: list[str], llm) -> dict:
    """The LLM's draft, in the same form as draft_rules."""
    import json
    from agent.energy_policy import default_spec
    from agent.llm_call import call
    from agent.llm_json import find_json
    from agent.prompts import render
    spec = default_spec()
    params = [f"  {n} ({p.unit or '-'}, bounds {list(p.bounds) if p.bounds else '-'}): {p.doc[:220]}"
              for n, p in spec.params.items() if p.kind not in ("bool", "window") and p.bounds]
    user = (f"Intent: {intent}\n\nSectors: {', '.join(sectors)}\n\nPlaces: "
            + json.dumps(places()) + "\n\nParameters an override may set:\n" + "\n".join(params))
    out = call(llm, [{"role": "system", "content": render("author.v1", {})},
                     {"role": "user", "content": user}], reply="policy.override")
    if out.status != "ok":
        return {"unclear": f"LLM {out.status}: {out.error}"}
    v = find_json(out.content, lambda x: isinstance(x, dict) and "sectors" in x)
    if v is None:
        return {"unclear": "LLM reply unreadable"}
    if v.get("unclear") and not v.get("params"):
        return {"unclear": str(v["unclear"])}
    o = {"name": str(v.get("name") or "author"), "sectors": [s for s in v.get("sectors") or [] if isinstance(s, str)],
         "params": {str(p["name"]): p["value"] for p in v.get("params") or [] if isinstance(p, dict) and "name" in p},
         "enabled": False, "doc": f"Written by the policy author (LLM) from: \"{intent.strip()}\". "
                                  + str(v.get("doc") or "")}
    if "sector_floor_mbps" in o["params"] or any(n in ("surge_ratio",) for n in o["params"]):
        o["group"] = "per_cell"
    if isinstance(v.get("hours"), list) and len(v["hours"]) == 2:
        o["hours"] = [int(h) for h in v["hours"]]
    return {"override": o, **({"unclear": v["unclear"]} if v.get("unclear") else {})}


def gate(override: dict, runs: list[str]) -> dict:
    """Load the policy with the override enabled (the loader's checks), then replay each run with and
    without it. {"errors": [...], "replay": [{"run", "sleep_candidates": (before, after), "wake...": ...}]}"""
    from agent.energy_policy import load_spec
    from agent.energy_policy.replay import recorded_policy, replay
    from agent.energy_policy.spec import POLICY_DIR, PolicyError
    import json
    tmp = Path(tempfile.mkdtemp(prefix="author_"))
    try:
        folder = tmp / "energy"
        shutil.copytree(POLICY_DIR, folder)
        (folder / "overrides").mkdir(exist_ok=True)
        (folder / "overrides" / "zz_author.yaml").write_text(
            yaml.safe_dump({**override, "enabled": True}, sort_keys=False, allow_unicode=True))
        try:
            spec = load_spec(folder)
        except PolicyError as e:
            return {"errors": [x for x in str(e).splitlines() if x.strip()]}
        base = load_spec(POLICY_DIR)
        out = []
        for run in runs:
            cfg = json.loads((Path(run) / "run_config.json").read_text())
            pol = replace(recorded_policy(cfg, ROOT), per_cell=True)
            a = replay(run, policy=pol, spec=base)
            b = replay(run, policy=pol, spec=spec)
            out.append({"run": Path(run).name,
                        **{k: (a["cell_steps"][k]["replayed"], b["cell_steps"][k]["replayed"])
                           for k in ("sleep_candidates", "wake_candidates")}})
        return {"errors": [], "replay": out}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def author(intent: str, runs: list[str], llm=None, sectors: list[str] | None = None) -> dict:
    """The proposal: {"drafter", "override" | "unclear", "errors", "replay"}."""
    import json
    if sectors is None:
        sectors = []
        for run in runs:
            row = json.loads((Path(run) / "iterations.jsonl").open().readline())
            sectors += sorted((row.get("pre_kpis") or {}).get("per_site") or {})
        sectors = sorted(set(sectors)) or sorted({s for v in places().values() for s in v})
    d = draft_llm(intent, sectors, llm) if llm is not None else draft_rules(intent, sectors)
    res: dict[str, Any] = {"drafter": "llm" if llm is not None else "rules", **d}
    if "override" in d:
        res.update(gate(d["override"], runs))
    return res
