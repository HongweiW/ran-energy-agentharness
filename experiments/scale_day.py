"""
Scale and coordination (plan step 12, roadmap #10 steps 1-2): a day of a network of many clusters on the mock,
one closed loop per cluster, a coordinator over them, and a stand-in load-balancing function next to it.

  clusters      the 21-sector mock network (7 sites x 3 sectors x 2 bands = 42 cells) repeated: --cells 1000 makes
                24 clusters (1008 cells), --cells 5000 makes 120 (5040 cells). Each has its own traffic level
                (0.6-1.4 x the profile, fixed per cluster) and region (north, south, east, west). The radio and
                every tool's data are the 21-sector network's: the clusters are copies, not a real topology.
  loops         one experiments/full_harness_vtzcycle.DayLoop per cluster, with the ops layer and the LLM
                stand-ins, spread over --workers processes; each step every cluster runs its whole loop (tools,
                rules, Planner, Sim 1, Validator, Sim 2) in parallel with the others.
  coordinator   this process. Before each step it gives every cluster its share of the network-wide cap on new
                sleeps (--cap, a share of the capacity cells; agent/coordination.budgets) and the sectors locked
                by another function. It waits for every cluster, then takes the energy loop's locks on the
                sectors put to sleep and releases them on the wake.
  load-balancing a stand-in (agent/coordination.MLB): it re-tunes the cell offsets of a rotating 3 % of the
                sectors, each change held 2 steps. With --locks it takes a lock first and skips a sector the
                energy loop holds; the energy loop refuses sleeps on the sectors it holds (coord.locked). Without,
                both act and the overlaps are counted: a conflict is a sector-step where load-balancing changes
                a sector whose capacity cell the energy loop changed that step or keeps asleep.

    python -m experiments.scale_day --cells 1000 [--workers 32] [--cap 0.02] [--mlb] [--locks] [--logs] [--out DIR]
                                    [--llm local --llm-from 88]

Writes DIR/{steps.jsonl (per step: wall time, slowest cluster, sleeps, budget holds, locks), summary.json,
clusters/<k>/iterations.jsonl with --logs}. The step budget is 15 minutes; the wall time per step is what a
deployment must fit in it (here without LLM calls: the stand-ins decide).

Role in the harness: the scale study of the roadmap's last item. It is the coordinator process of
agent/coordination.py: it drives many copies of the same DayLoop the single-network runs use, so what it
measures (wall time per step against the 15-minute budget, savings kept under a network-wide cap, conflicts
with another automation function) is the harness itself at 1,000 and 5,000 cells. Results go to output/scale/;
the plan's step 12 section reports them.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
import zlib
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

CELLS_PER_CLUSTER = 42
SECTORS_PER_CLUSTER = 21
REGIONS = ("north", "south", "east", "west")
MLB_SHARE, MLB_STEPS = 3, 2          # % of sectors per window, steps per change


def cluster_specs(n: int) -> list[dict]:
    """n clusters, each with a fixed traffic level and region."""
    return [{"k": k, "name": f"c{k:03d}", "scale": round(0.6 + 0.8 * ((k * 0.6180339887) % 1.0), 3),
             "region": REGIONS[k % len(REGIONS)]} for k in range(n)]


def _worker(conn, specs: list[dict], out: str | None, intent: str, steps: int, llm_from: int | None) -> None:
    """One worker process: build the DayLoops of its clusters (each a mock network scaled to the cluster's
    traffic, with a run folder when --logs), say "ready", then for every ("step", i, plan) message set each
    loop's budget and locks from the plan, run the step and send back a compact result per cluster. From step
    llm_from on, the Planner and Validator are the local vLLM instead of the stand-ins.
    """
    os.environ["USE_MOCK_RSG"] = "1"
    import logging
    from dataclasses import asdict
    logging.disable(logging.WARNING)
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import DayLoop
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from mock_rsg.scenario import Scenario
    loops = {}
    for c in specs:
        scn = Scenario(str(PROJECT_ROOT / "ai_rsg_config" / "config.conf"), "mock://")
        for grp in scn.config["UE_Configuration"]["UE_Groups"]:     # this cluster's traffic level
            for d in grp.get("distribution", []):
                d["ues"] = max(1, round(d["ues"] * c["scale"]))
        run_dir = None
        if out:                          # a run folder per cluster, which the replay tools read
            run_dir = Path(out) / "clusters" / c["name"]
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run_config.json").write_text(json.dumps({
                "condition": c["name"], "intent": intent, "iterations": steps, "planner_model": "standin",
                "validator_model": "standin", "launched_by": "scale_day", "planner": "FallbackPlanner",
                "validator": "RuleValidator", "policy": "default", "ops": asdict(OpsConfig()), "backend": "mock",
                "data_dir": "data/synthetic", "traffic_profile": os.environ.get("TRAFFIC_PROFILE", "weekday"),
                "cluster": c}, indent=1))
        loops[c["name"]] = DayLoop(scn, intent, llm=FallbackPlanner(), validator_llm=RuleValidator(),
                                   verbose=False, ops=OpsConfig(), run_dir=run_dir, condition_name=c["name"])
    conn.send(("ready", len(loops)))
    while True:
        msg = conn.recv()
        if msg[0] == "stop":
            conn.send(("done", {}))
            return
        _, i, plan = msg
        if llm_from is not None and i == llm_from:       # the local LLM for Planner and Validator from here on
            from experiments.common import get_local_llm
            for loop in loops.values():
                loop.harness.llm = loop.harness.validator_llm = get_local_llm()
        res = {}
        for name, loop in loops.items():
            loop.harness.ops.step_budget = plan[name]["budget"]
            loop.harness.coord_locks = {int(c): who for c, who in plan[name]["locked"].items()}
            t0 = time.perf_counter()
            r = loop.step(i)
            res[name] = _compact(r, time.perf_counter() - t0)
        conn.send(("step", i, res))


def _compact(r: dict, elapsed: float) -> dict:
    """What the coordinator needs from one cluster's step: its wall time, the sleeps, wakes and lever changes
    applied (by sector name), the sectors asleep after it, budget holds and lock refusals, kWh saved,
    rollbacks and whether the network was under intent.
    """
    pre = (r.get("pre_kpis") or {}).get("per_site") or {}
    post = (r.get("post_kpis") or {}).get("per_site") or pre
    names = sorted(pre)
    hits = (r.get("tool_blocks") or {}).get("rule_hits") or {}
    applied = [(names[a["cell_id"]], a["action"]) for a in r.get("approved_actions") or []
               if a["action"] in ("sleep", "wake") or a.get("reduce") is not None]
    o = r.get("ops") or {}
    return {"elapsed": round(elapsed, 3), "applied": applied,
            "asleep": sorted(n for n, k in post.items() if k.get("n1_sleeping")),
            "held_budget": len(hits.get("coord.budget") or []),
            "locked_refused": sum(1 for x in r.get("rejected_actions") or [] if x.get("rejected_by") == "coord.locked"),
            "saved_kwh": float((o.get("energy") or {}).get("saved_kwh") or 0.0),
            "rollbacks": len(o.get("rollback") or {}), "qos_violated": bool(r.get("qos_violated")),
            "names": names}


def _mlb_wants(cluster: str, sectors: list[str], step: int) -> list[str]:
    """The stand-in load-balancer's sectors this window (deterministic)."""
    w = step // MLB_STEPS
    return [s for s in sectors if zlib.crc32(f"{cluster}/{s}/{w}".encode()) % 100 < MLB_SHARE]


def main() -> None:
    """Run the scaled day: start the workers, then per step expire locks, let the load-balancing stand-in pick
    its sectors, give each cluster its budget and locks, run all clusters in parallel, take and release the
    energy loop's locks, count conflicts, and log steps.jsonl; at the end write summary.json.
    """
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--cells", type=int, default=1000)
    p.add_argument("--workers", type=int, default=32)
    p.add_argument("--steps", type=int, default=96)
    p.add_argument("--cap", type=float, default=None, help="network-wide new sleeps per step, as a share of the "
                                                            "capacity cells (e.g. 0.02); default no cap")
    p.add_argument("--mlb", action="store_true", help="run the stand-in load-balancing function")
    p.add_argument("--locks", action="store_true", help="with --mlb: both take locks before a change")
    p.add_argument("--logs", action="store_true", help="write every cluster's iterations.jsonl")
    p.add_argument("--intent", default="5 Mbps")
    p.add_argument("--llm", choices=("standin", "local"), default="standin",
                   help="local: the no-key local vLLM (experiments/common.get_local_llm) for every cluster's Planner "
                        "and Validator, from --llm-from on (stand-ins before)")
    p.add_argument("--llm-from", type=int, default=0)
    p.add_argument("--out", default=None)
    a = p.parse_args()

    from agent.coordination import ENERGY, MLB, LockTable, budgets
    n = max(1, round(a.cells / CELLS_PER_CLUSTER))
    specs = cluster_specs(n)
    root = Path(a.out) if a.out else PROJECT_ROOT / "output" / "scale" / datetime.now().strftime("%Y%m%d_%H%M%S")
    root.mkdir(parents=True, exist_ok=True)
    cap = None if a.cap is None else max(1, round(a.cap * n * SECTORS_PER_CLUSTER))
    workers = min(a.workers, n)
    groups = [specs[w::workers] for w in range(workers)]
    ctx = mp.get_context("fork")
    pipes, procs = [], []
    t_setup = time.perf_counter()
    for g in groups:
        parent, child = ctx.Pipe()
        pr = ctx.Process(target=_worker, args=(child, g, str(root) if a.logs else None, a.intent, a.steps,
                                                    a.llm_from if a.llm == "local" else None), daemon=True)
        pr.start()
        pipes.append(parent)
        procs.append(pr)
    for c in pipes:
        assert c.recv()[0] == "ready"
    setup_s = time.perf_counter() - t_setup
    print(f"{n} clusters ({n * CELLS_PER_CLUSTER} cells) on {workers} workers, cap {cap}, mlb {a.mlb}, "
          f"locks {a.locks}; set up in {setup_s:.1f} s -> {root}", flush=True)

    table = LockTable()
    demand = {c["name"]: 0 for c in specs}
    sectors = {c["name"]: None for c in specs}
    region_of = {c["name"]: c["region"] for c in specs}
    saved_by_region = {r: 0.0 for r in REGIONS}
    totals = {"sleeps": 0, "wakes": 0, "held_budget": 0, "locked_refused": 0, "mlb_changes": 0, "mlb_deferred": 0,
              "conflicts": 0, "wakes_on_mlb_locks": 0, "rollbacks": 0, "qos_violated_cluster_steps": 0,
              "saved_kwh": 0.0}
    max_new = 0
    walls = []
    steps_log = (root / "steps.jsonl").open("w")
    asleep: dict[str, set[str]] = {c["name"]: set() for c in specs}
    for i in range(a.steps):
        table.expire(i)
        # the load-balancer's changes this step (it sees the network as the last step left it)
        mlb_active: dict[str, set[str]] = {c: set() for c in demand}
        if a.mlb:
            for c in demand:
                for s in _mlb_wants(c, sectors[c] or [], i):
                    key = f"{c}/{s}"
                    if a.locks:
                        if (key, MLB.name) in table.locks or table.take(key, MLB, i, i + MLB_STEPS - 1, "cio"):
                            mlb_active[c].add(s)
                        else:
                            totals["mlb_deferred"] += 1
                    else:
                        mlb_active[c].add(s)
            totals["mlb_changes"] += sum(len(v) for v in mlb_active.values())
        # the plan per cluster: budget and locks
        behind = {}
        if saved_by_region and i:
            mean = sum(saved_by_region.values()) / len(saved_by_region)
            behind = {c: int(saved_by_region[region_of[c]] < mean) for c in demand}
        share = budgets(demand, cap, behind)
        plan = {}
        held = table.held(ENERGY, i) if a.mlb and a.locks else {}
        for c in demand:
            locked = {}
            if held and sectors[c]:
                locked = {j: f"{held[f'{c}/{s}'].owner.name} ({held[f'{c}/{s}'].reason})"
                          for j, s in enumerate(sectors[c]) if f"{c}/{s}" in held}
            plan[c] = {"budget": share[c], "locked": locked}
        t0 = time.perf_counter()
        for w, conn in enumerate(pipes):
            conn.send(("step", i, {c["name"]: plan[c["name"]] for c in groups[w]}))
        res = {}
        for conn in pipes:
            _, _, r = conn.recv()
            res.update(r)
        wall = time.perf_counter() - t0
        walls.append(wall)
        new = 0
        for c, r in res.items():
            sectors[c] = r["names"]
            sl = [s for s, act in r["applied"] if act == "sleep"]
            wk = [s for s, act in r["applied"] if act == "wake"]
            new += len(sl)
            demand[c] = len(sl) + r["held_budget"]
            totals["sleeps"] += len(sl)
            totals["wakes"] += len(wk)
            totals["held_budget"] += r["held_budget"]
            totals["locked_refused"] += r["locked_refused"]
            totals["rollbacks"] += r["rollbacks"]
            totals["qos_violated_cluster_steps"] += r["qos_violated"]
            totals["saved_kwh"] += r["saved_kwh"]
            saved_by_region[region_of[c]] += r["saved_kwh"]
            changed = set(sl) | set(wk)
            for s in mlb_active[c]:
                if s in changed or s in set(r["asleep"]) or s in asleep[c]:
                    if a.locks and s in wk:
                        totals["wakes_on_mlb_locks"] += 1      # a wake goes through a lock: it adds capacity
                    else:
                        totals["conflicts"] += 1
            for s in sl:
                table.take(f"{c}/{s}", ENERGY, i, None, "asleep")
            for s in wk:
                table.release(f"{c}/{s}", ENERGY)
            asleep[c] = set(r["asleep"])
        max_new = max(max_new, new)
        slowest = max(res.items(), key=lambda kv: kv[1]["elapsed"])
        steps_log.write(json.dumps({"step": i, "wall_s": round(wall, 3), "slowest": slowest[0],
                                    "slowest_s": slowest[1]["elapsed"], "new_sleeps": new, "cap": cap,
                                    "asleep": sum(len(v) for v in asleep.values()),
                                    "held_budget": sum(r["held_budget"] for r in res.values()),
                                    "locked_refused": sum(r["locked_refused"] for r in res.values()),
                                    "locks": len(table.locks)}) + "\n")
        if i % 8 == 0 or i == a.steps - 1:
            print(f"step {i:3d}: {wall:6.2f} s, new sleeps {new}, asleep {sum(len(v) for v in asleep.values())}, "
                  f"held by the cap {sum(r['held_budget'] for r in res.values())}", flush=True)
    steps_log.close()
    for conn in pipes:
        conn.send(("stop",))
        conn.recv()
    for pr in procs:
        pr.join(timeout=10)
    walls_sorted = sorted(walls)
    summary = {"clusters": n, "cells": n * CELLS_PER_CLUSTER, "capacity_cells": n * SECTORS_PER_CLUSTER,
               "workers": workers, "steps": a.steps, "cap": cap, "mlb": a.mlb, "locks": a.locks,
               "llm": a.llm, **({"llm_from": a.llm_from} if a.llm == "local" else {}),
               **({"llm_step_s": {"max": round(max(walls[a.llm_from:]), 1),
                                  "mean": round(sum(walls[a.llm_from:]) / len(walls[a.llm_from:]), 1)}}
                  if a.llm == "local" and walls[a.llm_from:] else {}),
               "setup_s": round(setup_s, 1), "day_s": round(sum(walls), 1),
               "step_s": {"max": round(walls_sorted[-1], 2), "p95": round(walls_sorted[int(0.95 * (len(walls) - 1))], 2),
                          "mean": round(sum(walls) / len(walls), 2)},
               "step_budget_s": 900, "max_new_sleeps_in_a_step": max_new,
               **{k: round(v, 2) if isinstance(v, float) else v for k, v in totals.items()},
               "kwh_per_cluster_day": round(totals["saved_kwh"] / n * 96 / a.steps, 2),
               "saved_kwh_by_region": {k: round(v, 1) for k, v in saved_by_region.items()}}
    (root / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    os.environ.setdefault("TRAFFIC_PROFILE", "weekday")
    os.environ["USE_MOCK_RSG"] = "1"
    main()
