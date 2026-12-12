"""
python -m agent.energy_policy check   [--dir DIR]
    Load and check the policy folder (and the policy and ops files in
    policies/): names, bounds, constraints, fixed safety rules, stage order,
    that inputs.yaml matches agent/energy_policy/state.py, and that every
    prompt parameter exists. Exit 1 on a problem.

python -m agent.energy_policy show    [--dir DIR]
    The policy as one Markdown page: every parameter with its value, bounds
    and where it is used; every rule, stage, guardrail and lever.

python -m agent.energy_policy replay  RUN [RUN ...] [--policy FILE] [--set name=value ...]
                                      [--ops recorded|none|FILE] [--json OUT]
    What the rules would have decided at each step of recorded runs
    (agent/energy_policy/replay.py). Without --policy/--set/--ops: the run's
    own policy, and every step should match.

python -m agent.energy_policy shadow  RUN [RUN ...] | --memory DB [--days N]
                                      [--policy FILE] [--set name=value ...] [--write]
    Shadow replay before a policy change ships (agent/energy_policy/shadow.py,
    plan step 11): what the policy folder as it is now would have decided on
    recorded days, against what they did: sleeps given up (their energy,
    rollbacks and breaches), new sleeps (near trouble in the log), wakes.
    --write keeps the report in policies/energy/replay_report.json and
    REPLAY_REPORT.md; `check` refuses policy files without their report.

python -m agent.energy_policy learn   RUN [RUN ...] [--min-events N] [--out FILE]
    Propose per-sector overrides (policies/energy/overrides/, plan step 6)
    from recorded runs: a sector that was rolled back, woken late or had a
    sleep rejected by the pre-check at least N times (default 2) gets a
    stricter PRB entry (half the default). A step where most sectors had such
    an event is the network's problem and counts for none. Written with enabled: false, with the
    evidence in its doc: a person reviews it, then moves it into the folder.

Role in the harness: the operator's and the release process's handle on the policy. `check` must pass before a
policy change ships, and the change ships with its `shadow --write` report; `learn` and `author` turn recorded
days and an operator's wording into overrides a person enables. The live loop never calls this module: it
reads the policy through agent/energy_policy/spec.py (eval/gate.py's policy tier loads it the same way).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path

import yaml

from agent.energy_policy.spec import POLICY_DIR, PROJECT_ROOT, PolicyError, Spec, load_spec


def check(dir_: str | None) -> list[str]:
    """Every problem with the policy folder and the files in policies/, or []."""
    try:
        spec = load_spec(dir_)
    except PolicyError as e:
        return str(e).splitlines()
    from agent.context import ALL_TOOLS
    from agent.energy_policy.spec import TOOLS
    from agent.energy_policy.state import COMPUTED
    from agent.ops import load_ops
    from agent.policy import load_policy
    from agent.prompts import fields as prompt_fields, ids as prompt_ids

    problems = []
    declared = set(spec.inputs)
    if declared != COMPUTED:
        if declared - COMPUTED:
            problems.append(f"inputs.yaml declares inputs state.py does not compute: {sorted(declared - COMPUTED)}")
        if COMPUTED - declared:
            problems.append(f"state.py computes inputs inputs.yaml does not declare: {sorted(COMPUTED - declared)}")
    if TOOLS != ALL_TOOLS:
        problems.append(f"agent/energy_policy/spec.TOOLS {sorted(TOOLS)} != agent/context.ALL_TOOLS")
    for pid in prompt_ids():
        missing = prompt_fields(pid) - set(spec.params)
        if missing:
            problems.append(f"agent/prompts/{pid}.md fills in unknown parameters {sorted(missing)}")
    for path in sorted((PROJECT_ROOT / "policies").glob("*.yaml")):
        data = yaml.safe_load(path.read_text()) or {}
        try:
            if path.stem.startswith("ops") or "change_control" in data:
                load_ops(path)
            else:
                load_policy(path)
        except ValueError as e:
            problems.append(f"{path.relative_to(PROJECT_ROOT)}: {e}")
    if dir_ is None or Path(dir_).resolve() == POLICY_DIR.resolve():    # the shipped folder: its replay report
        from agent.energy_policy.shadow import check_report
        problem = check_report(spec.folder, spec.hash())
        if problem:
            problems.append(problem)
    return problems


def _summary(spec: Spec) -> str:
    """One line on the checked folder: counts of parameters, inputs and rules per kind, the stages (with the
    ones switched off), the levers and the objective.
    """
    n_tune = sum(p.tune for p in spec.params.values())
    stages = ", ".join(f"{s.id}{'' if s.enabled else ' (off)'}" for s in spec.stages)
    return (f"{len(spec.params)} parameters ({n_tune} tunable), {len(spec.inputs)} inputs, "
            f"rules: {len(spec.enter)} enter, {len(spec.block)} block, {len(spec.guards)} guards, "
            f"{len(spec.together)} together, {len(spec.exits)} exit; capacity_levers: {len(spec.cl_allow)} allow, "
            f"{len(spec.cl_block)} block, {len(spec.cl_restore)} restore; exceptions: {len(spec.exceptions)}; stages: {stages}; "
            f"levers: {', '.join(spec.levers)}; objective: {spec.objective['objective']}")


def show(spec: Spec) -> str:
    """The policy as Markdown."""
    from agent.prompts import fields as prompt_fields, ids as prompt_ids
    used: dict[str, list[str]] = {n: [] for n in spec.params}
    for name, e in spec.derived.items():
        for p in e.params:
            used[p].append(name)
    for r in [*spec.enter, *spec.block, *spec.guards, *spec.exits]:
        for p in r.expr.params | {p for se in (r.say.exprs if r.say else ()) for p in se.params}:
            used[p].append(r.id)
    for g, rids in spec.groups().items():
        used[g].append(f"switches {len(rids)} rules")
    for s in spec.stages:
        for rid, doc in s.rules:
            for p in re.findall(r"\$([A-Za-z_]\w*)", doc):
                if p in used and rid not in used[p]:
                    used[p].append(rid)
    for name, d in spec.inputs.items():          # inputs computed with a parameter (their doc names it)
        for p in re.findall(r"\$([A-Za-z_]\w*)", str(d.get("doc", ""))):
            if p in used and f"input {name}" not in used[p]:
                used[p].append(f"input {name}")
    for pid in prompt_ids():
        for p in prompt_fields(pid):
            used[p].append(f"prompt {pid}")
    for t in spec.together:
        if t.check == "load_shift":
            for p in ("overload_threshold_pct", "coverage_capacity_ratio"):
                used[p].append(t.id)

    out = [f"# Energy-saving policy ({spec.folder.relative_to(PROJECT_ROOT)})", "",
           f"Defaults hash `{spec.hash()}`. {_summary(spec)}.", "", "## Parameters", "",
           "| Parameter | Value | Unit | Bounds | Tuned | Used by | Meaning |", "|---|---|---|---|---|---|---|"]
    for n, p in spec.params.items():
        bounds = "true / false" if p.kind == "bool" else list(p.bounds)
        value = str(p.value).lower() if p.kind == "bool" else p.value
        out.append(f"| `{n}` | {value} | {p.unit} | {bounds} | {'yes' if p.tune else ''} | "
                   f"{', '.join(used[n]) or 'ops layer'} | {p.doc} |")
    if spec.constraints:
        out += ["", "Constraints: " + "; ".join(f"`{e.text}` ({cid})" for cid, e, _ in spec.constraints)]
    out += ["", "## Derived values", ""] + [f"- `{n}` = `{e.text}`" for n, e in spec.derived.items()]
    out += ["", "## carrier_sleep rules, in order", "", "| Id | Section | When | Says / label | Notes |",
            "|---|---|---|---|---|"]
    for r in [*spec.enter, *spec.block, *spec.guards]:
        out.append(f"| `{r.id}` | {r.section} | `{r.expr.text}` | {r.say.text if r.say else r.label} | "
                   f"{'fixed. ' if r.fixed else ''}{f'only with ${r.group}. ' if r.group else ''}{r.doc} |")
    for t in spec.together:
        out.append(f"| `{t.id}` | together | set check `{t.check}` | {t.label} | {t.doc} |")
    for r in spec.exits:
        out.append(f"| `{r.id}` | exit ({r.as_}) | `{r.expr.text}` | {r.say.text if r.say else ''} | "
                   f"{'fixed. ' if r.fixed else ''}{f'only with ${r.group}. ' if r.group else ''}{r.doc} |")
    if spec.cl_allow:
        out += ["", "## capacity_levers rules (per awake cell and option)", "",
                "| Id | Section | When | Says / label | Notes |", "|---|---|---|---|---|"]
        for r in [*spec.cl_allow, *spec.cl_block, *spec.cl_restore]:
            out.append(f"| `{r.id}` | {r.section.replace('lever_', '')} | `{r.expr.text}` | "
                       f"{r.say.text if r.say else r.label} | {f'only with ${r.group}. ' if r.group else ''}{r.doc} |")
    out += ["", "## Ops stages (agent/ops.py), in order", ""]
    for s in spec.stages:
        out.append(f"**{s.id}**{'' if s.enabled else ' (off)'}")
        out += [f"- `{rid}`: {doc}" for rid, doc in s.rules] + [""]
    out += ["## Guardrails on the Planner's answer (agent/harness.py)", ""]
    out += [f"- `{gid}`: {doc}" for gid, doc in spec.guardrails]
    out += ["", "## Levers (levers.yaml)", ""]
    for name, lv in spec.levers.items():
        out.append(f"**{name}** ({lv.get('cells', '')}): {' '.join(str(lv.get('doc', '')).split())}")
        if lv.get("accounted"):
            out.append(f"- counted only: saves {lv['saving_w']} W × (1 − PRB load) per awake cell")
        elif "awake" in lv:
            out.append(f"- awake: {lv['awake']['power_w']} W + {lv['awake']['load_slope_w']} W × load")
            for st, d in lv["states"].items():
                out.append(f"- {st}: {d['power_w']} W, capacity {d.get('capacity', 0)}, switch {d['switch_kwh']} "
                           f"kWh, back on air after {d['wake_steps']} step(s)"
                           f"{'' if d.get('enabled', True) else ' (off)'}")
        else:
            for st, d in lv["states"].items():
                out.append(f"- {st}: capacity {d['capacity']}, saves {d['saving_w']} W, switch "
                           f"{d.get('switch_kwh', 0)} kWh{' (full)' if st == lv['full'] else ''}")
    pen = spec.objective["penalties"]
    out += ["", "## Objective (objective.yaml)", "",
            f"`{spec.objective['objective']}` − {pen['qos_weight']} × avoidable QoS violation rate "
            f"− {pen['switch_weight']} × switches per step", ""]
    if spec.overrides:
        out += ["## Overrides (overrides/)", "", "| File | Sectors | Values | Applies |", "|---|---|---|---|"]
        for o in spec.overrides:
            when = ("off (enabled: false)" if not o.enabled else
                    f"while ${o.group} is on" if o.group else "always")
            vals = ", ".join(f"`{k}` {v}" for k, v in o.params.items())
            out.append(f"| `{o.source}` ({o.name}) | {', '.join(o.sectors)} | {vals} | {when} |")
        out.append("")
    return "\n".join(out)


def _parse_sets(items: list[str]) -> dict:
    """The --set name=value items as {name: value}, each value read as YAML (so 20 is a number and [1, 2] a
    list). Exits on an item without "=".
    """
    out = {}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"--set expects name=value, not {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = yaml.safe_load(v)
    return out


def _replay_child(args) -> None:
    """In the run's environment: replay one run, print the report as JSON."""
    from agent.energy_policy.replay import recorded_ops, recorded_policy, replay
    from agent.ops import OpsConfig, load_ops
    from agent.policy import Policy, check as check_policy, load_policy

    run = Path(args.runs[0])
    cfg = json.loads((run / "run_config.json").read_text())
    policy = load_policy(args.policy) if args.policy else recorded_policy(cfg, PROJECT_ROOT)
    ops = "recorded" if args.ops == "recorded" else None if args.ops == "none" else load_ops(args.ops)
    sets = _parse_sets(args.set)
    if sets:
        pf, of = {f.name for f in fields(Policy)}, {f.name for f in fields(OpsConfig)}
        unknown = set(sets) - pf - of
        if unknown:
            raise SystemExit(f"--set: unknown names {sorted(unknown)}")
        label = ",".join(f"{k}={v}" for k, v in sets.items())
        policy = check_policy(replace(policy, name=f"{policy.name} + {label}",
                                      **{k: v for k, v in sets.items() if k in pf}))
        ops_sets = {k: (tuple(v) if k == "deep_sleep_window" else v) for k, v in sets.items() if k in of}
        if ops_sets:
            base = recorded_ops(cfg) if ops == "recorded" else ops
            if base is None:
                raise SystemExit("--set of an ops value needs a run or --ops with the ops layer")
            ops = replace(base, **ops_sets)
    rep = replay(run, policy=policy, ops=ops, capture=bool(getattr(args, "capture", False)))
    print("@@REPORT@@" + json.dumps(rep, default=str))


def _replay(args) -> int:
    """`replay` in the parent: start one child process per run with that run's environment (data folder,
    backend, traffic profile), read its JSON report from stdout, print it, and sum up how many runs match
    their own policy. Exit 1 when a run could not be replayed.
    """
    from agent.energy_policy.replay import env_for_run, format_report
    reports, bad = [], 0
    for run in args.runs:
        run = Path(run)
        cfg_path = run / "run_config.json"
        if not cfg_path.exists():
            print(f"{run}: no run_config.json, skipped")
            bad += 1
            continue
        env = {**os.environ, **env_for_run(json.loads(cfg_path.read_text())), "ENERGY_REPLAY_CHILD": "1"}
        cmd = [sys.executable, "-m", "agent.energy_policy", "replay", str(run),
               *(["--policy", args.policy] if args.policy else []), "--ops", args.ops,
               *[x for s in (args.set or []) for x in ("--set", s)]]
        p = subprocess.run(cmd, env=env, cwd=PROJECT_ROOT, capture_output=True, text=True)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("@@REPORT@@")), None)
        if p.returncode or line is None:
            print(f"{run}: replay failed\n{p.stderr[-2000:]}")
            bad += 1
            continue
        rep = json.loads(line[len("@@REPORT@@"):])
        reports.append(rep)
        print(format_report(rep))
    if args.json:
        Path(args.json).write_text(json.dumps(reports, indent=1))
        print(f"wrote {args.json}")
    if len(args.runs) > 1:
        same = [r for r in reports if r["same_policy"]]
        match = [r for r in same if not any(r["steps_differing"].values())]
        if same:
            print(f"\n{len(match)} of {len(same)} runs replayed with their own policy match at every step")
    return 1 if bad else 0


def _shadow(args) -> int:
    """`shadow`: replay each day (from the arguments or the memory store's last days) in its own child process
    with --capture, estimate what the policy changes with shadow_day(), print the report and, with --write,
    keep it in the policy folder. --write is refused for what-ifs and when a day failed.
    """
    from agent.energy_policy.replay import env_for_run
    from agent.energy_policy.shadow import report, shadow_day, to_markdown, write
    runs = list(args.runs)
    if args.memory:
        from agent.memory import Memory
        from agent.policy import DEFAULT_POLICY
        mem = Memory(args.memory)
        days = args.days or int(DEFAULT_POLICY.memory_days)
        for net in mem.networks():
            runs += [r[0] for r in mem.db.execute(
                "SELECT run FROM runs WHERE network = ? ORDER BY seq DESC LIMIT ?", (net, days))]
        mem.close()
    if not runs:
        print("no days to replay: give runs or --memory")
        return 1
    if args.write and (args.policy or args.set):
        print("--write keeps the report of the policy folder itself: drop --policy / --set")
        return 1
    days, bad = [], 0
    for run in runs:
        cfg_path = Path(run) / "run_config.json"
        if not cfg_path.exists():
            print(f"{run}: no run_config.json, skipped")
            bad += 1
            continue
        env = {**os.environ, **env_for_run(json.loads(cfg_path.read_text())), "ENERGY_REPLAY_CHILD": "1"}
        cmd = [sys.executable, "-m", "agent.energy_policy", "replay", str(run), "--capture",
               *(["--policy", args.policy] if args.policy else []),
               *[x for s in (args.set or []) for x in ("--set", s)]]
        p = subprocess.run(cmd, env=env, cwd=PROJECT_ROOT, capture_output=True, text=True)
        line = next((ln for ln in p.stdout.splitlines() if ln.startswith("@@REPORT@@")), None)
        if p.returncode or line is None:
            print(f"{run}: replay failed\n{p.stderr[-2000:]}")
            bad += 1
            continue
        days.append(shadow_day(run, json.loads(line[len("@@REPORT@@"):])))
    spec = load_spec()
    rep = report(days, spec.hash())
    print(to_markdown(rep))
    if args.write:
        if bad:
            print("not written: some days could not be replayed")
            return 1
        write(rep, spec.folder)
        print(f"wrote {spec.folder / 'replay_report.json'} and REPLAY_REPORT.md")
    return 1 if bad else 0


def learn(runs: list[str], min_events: int = 2) -> dict | None:
    """The override `learn` proposes for these runs, or None when no sector qualifies."""
    from agent.policy import DEFAULT_POLICY
    events: dict[str, dict[str, int]] = {}
    for run in runs:
        rows = [json.loads(line) for line in (Path(run) / "iterations.jsonl").read_text().splitlines() if line]
        for r in rows:
            names = sorted(((r.get("pre_kpis") or {}).get("per_site") or {}))
            o = r.get("ops") or {}
            found = [("rollback", c) for c in (o.get("rollback") or {})]
            found += [("late_wake", c) for c in o.get("late_wakes") or []]
            found += [("precheck", a.get("cell_id") if isinstance(a, dict) else a)     # logged as cell ids
                      for a in o.get("precheck_rejected") or []]
            if len({int(c) for _, c in found}) > len(names) / 2:
                continue                    # most of the network at once: the network's problem, not a sector's
            for kind, c in found:
                c = int(c)
                if c < len(names):
                    events.setdefault(names[c], {}).setdefault(kind, 0)
                    events[names[c]][kind] += 1
    picked = {k: v for k, v in sorted(events.items()) if sum(v.values()) >= min_events}
    if not picked:
        return None
    lo = load_spec().params["prb_sleep_threshold"].bounds[0]
    evidence = "; ".join(f"{k}: " + ", ".join(f"{n} {kind}" for kind, n in sorted(v.items()))
                         for k, v in picked.items())
    return {"name": "learned: troubled sectors",
            "doc": f"Proposed by `python -m agent.energy_policy learn` from {len(runs)} run(s) "
                   f"({', '.join(Path(r).name for r in runs)}). Evidence: {evidence}. "
                   "Review, then set enabled: true.",
            "sectors": list(picked),
            "params": {"prb_sleep_threshold": max(lo, round(DEFAULT_POLICY.prb_sleep_threshold / 2, 1))},
            "enabled": False}


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dispatch check, show, replay (parent or, with ENERGY_REPLAY_CHILD=1, child), shadow,
    learn and author. Returns the process exit code.
    """
    ap = argparse.ArgumentParser(prog="python -m agent.energy_policy", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check the policy folder and the policy files")
    c.add_argument("--dir", default=None, help="policy folder (default policies/energy)")
    s = sub.add_parser("show", help="the policy as Markdown")
    s.add_argument("--dir", default=None)
    r = sub.add_parser("replay", help="what the rules would have decided on recorded runs")
    r.add_argument("runs", nargs="+")
    r.add_argument("--policy", default=None, help="a policy file (policies/*.yaml) instead of the run's own")
    r.add_argument("--set", action="append", help="name=value: override one parameter (repeatable)")
    r.add_argument("--ops", default="recorded", help="recorded (default), none, or an ops file")
    r.add_argument("--json", default=None, help="write the reports to this file")
    r.add_argument("--capture", action="store_true", help=argparse.SUPPRESS)
    sh = sub.add_parser("shadow", help="replay recorded days through the policy before it ships")
    sh.add_argument("runs", nargs="*")
    sh.add_argument("--memory", default=None, help="take the days from this memory store (agent/memory.py)")
    sh.add_argument("--days", type=int, default=None, help="with --memory: the last N days per network "
                                                           "(default $memory_days)")
    sh.add_argument("--policy", default=None, help="a what-if: this policy file (not written)")
    sh.add_argument("--set", action="append", help="a what-if: name=value (not written)")
    sh.add_argument("--write", action="store_true",
                    help="keep the report in the policy folder (replay_report.json, REPLAY_REPORT.md)")
    lr = sub.add_parser("learn", help="propose per-sector overrides from recorded runs")
    lr.add_argument("runs", nargs="+")
    lr.add_argument("--min-events", type=int, default=2)
    lr.add_argument("--out", default=None, help="write the proposal here (default: print it)")
    au = sub.add_parser("author", help="turn an intent in words into an override, checked and replayed")
    au.add_argument("intent", help='e.g. "keep downtown above 10 Mbit/s by day"')
    au.add_argument("--runs", nargs="*", default=[], help="recorded runs to replay the proposal on")
    au.add_argument("--llm", action="store_true", help="draft with the LLM (author.v1) instead of the grammar")
    au.add_argument("--out", default=None, help="write the proposal (enabled: false) here")
    args = ap.parse_args(argv)

    if args.cmd == "author":
        from agent.subagents.author import author
        llm = None
        if args.llm:
            from experiments.common import get_llm
            llm = get_llm()
        res = author(args.intent, args.runs, llm)
        if "override" not in res:
            print(f"not expressible ({res['drafter']}): {res.get('unclear')}")
            return 1
        text = ("# Proposed by python -m agent.energy_policy author; review, move to "
                "policies/energy/overrides/ and set enabled: true\n"
                + yaml.safe_dump(res["override"], sort_keys=False, allow_unicode=True))
        print(text)
        if res.get("unclear"):
            print(f"not expressed: {res['unclear']}")
        if res.get("errors"):
            print("REFUSED by the policy checks:\n  " + "\n  ".join(res["errors"]))
            return 1
        for r in res.get("replay") or []:
            print(f"replay {r['run']}: sleep candidates {r['sleep_candidates'][0]} -> {r['sleep_candidates'][1]}, "
                  f"wakes {r['wake_candidates'][0]} -> {r['wake_candidates'][1]} (cell-steps, per_cell on)")
        if args.out:
            Path(args.out).write_text(text)
        return 0

    if args.cmd == "shadow":
        return _shadow(args)
    if args.cmd == "learn":
        proposal = learn(args.runs, args.min_events)
        if proposal is None:
            print(f"no sector had {args.min_events} or more rollbacks, late wakes or pre-check rejections")
            return 0
        text = "# Proposed by python -m agent.energy_policy learn; review before enabling\n" + \
            yaml.safe_dump(proposal, sort_keys=False, allow_unicode=True)
        if args.out:
            Path(args.out).write_text(text)
            print(f"wrote {args.out}")
        else:
            print(text)
        return 0

    if args.cmd == "check":
        problems = check(args.dir)
        if problems:
            print("NOT valid:\n" + "\n".join(f"  - {p}" for p in problems))
            return 1
        spec = load_spec(args.dir)
        print(f"{spec.folder}: valid. {_summary(spec)}. Defaults hash {spec.hash()}.")
        return 0
    if args.cmd == "show":
        print(show(load_spec(args.dir)))
        return 0
    if os.getenv("ENERGY_REPLAY_CHILD") == "1":
        _replay_child(args)
        return 0
    return _replay(args)


if __name__ == "__main__":
    sys.exit(main())
