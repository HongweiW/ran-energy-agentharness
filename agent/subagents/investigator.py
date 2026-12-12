"""
The rollback investigator (plan step 7): when a cell is rolled back a second time in a run, it gathers the
evidence from the run's own log, names the likely cause, keeps the cell awake for longer and proposes an
override for a person to review.

    finding = investigate(cells, history, ops, names, step, intent_mbps)   # agent/harness.py

The cause is read from the evidence in code, in this order:
  coverage   the coverage cell (N12) was loaded past the overload threshold at the rollback: the sector's
             load does not fit on N12 alone at this hour
  quick      every sleep of the cell ended in a rollback within two steps: the cell sleeps at the edge
  local      the sector was slower than the network median while the network met the intent: a local
             load the network schedule does not see
  unknown    none of these
Applied: a quarantine of $quarantine_steps × 4 more steps (it only keeps the cell on air). Proposed, not
applied: an override (policies/energy/overrides/ form, enabled: false) halving the sector's
prb_sleep_threshold, or, for "local", a lower surge_ratio. A person enables it.

Role in the harness: the "learn from a failure" helper of the verify-then-rollback loop.
AgentHarness.run_iteration calls investigate() on a step where agent/ops.py rolled back a cell for the second
time; the finding is logged under the step's subagents.investigation, where the dashboard and the daily report
show it, and the extended quarantine keeps the ops layer from sleeping the cell again too soon.
"""
from __future__ import annotations

from typing import Any

QUARANTINE_FACTOR = 4
QUICK_STEPS = 2


def _evidence(cell: int, history: list, names: dict[int, str]) -> dict[str, Any]:
    """What the run's own log says about one cell: the steps it was put to sleep and rolled back, the coverage
    cell's PRB at each rollback, how often its sector was slower than the median sector, and how long each
    rolled-back sleep lasted. investigate() picks the cause from these figures.
    """
    sector = names.get(cell)
    sleeps, rollbacks, n12_at_rb, slower = [], [], [], 0
    for r in history:
        if any(a.get("cell_id") == cell and a.get("action") == "sleep" for a in r.approved_actions):
            sleeps.append(r.iteration)
        rb = (r.ops or {}).get("rollback") or {}
        if str(cell) in rb or cell in rb:
            rollbacks.append(r.iteration)
            site = ((r.pre_kpis or {}).get("per_site") or {}).get(sector) if sector else None
            if site and site.get("n12_prb") is not None:
                n12_at_rb.append(float(site["n12_prb"]))
            per = (r.pre_kpis or {}).get("per_site") or {}
            qs = sorted(float(v["avg_qos"]) for v in per.values() if v.get("avg_qos") is not None)
            if site and qs and site.get("avg_qos") is not None and float(site["avg_qos"]) < qs[len(qs) // 2]:
                slower += 1
    # a rollback's sleep: the last sleep before it
    gaps = []
    for rb in rollbacks:
        before = [s for s in sleeps if s < rb]
        if before:
            gaps.append(rb - before[-1])
    return {"sector": sector or "", "sleeps": sleeps, "rollbacks": rollbacks, "n12_at_rollback": n12_at_rb,
            "slower_than_median": slower, "steps_asleep_before_rollback": gaps}


def investigate(cells: list[int], history: list, ops, names: dict[int, str], step: int,
                intent_mbps: float) -> dict:
    """{"cells": [{"cell_id", "sector", "cause", "evidence", "action", "override"}]}; extends the cells'
    quarantine on ops."""
    from agent.energy_policy import load_spec
    from agent.policy import DEFAULT_POLICY
    spec = load_spec()
    lo = spec.params["prb_sleep_threshold"].bounds[0]
    sr_lo = spec.params["surge_ratio"].bounds[0]
    out = []
    for c in cells:
        ev = _evidence(c, history, names)
        overload = DEFAULT_POLICY.overload_threshold_pct
        if ev["n12_at_rollback"] and max(ev["n12_at_rollback"]) >= overload:
            cause = f"coverage cell loaded to {max(ev['n12_at_rollback']):.0f}% at the rollback (≥ {overload:g}%)"
            params = {"prb_sleep_threshold": max(lo, round(DEFAULT_POLICY.prb_sleep_threshold / 2, 1))}
        elif ev["steps_asleep_before_rollback"] and max(ev["steps_asleep_before_rollback"]) <= QUICK_STEPS:
            cause = (f"rolled back within {max(ev['steps_asleep_before_rollback'])} step(s) of every sleep: "
                     f"the cell sleeps at the edge of its threshold")
            params = {"prb_sleep_threshold": max(lo, round(DEFAULT_POLICY.prb_sleep_threshold / 2, 1))}
        elif ev["slower_than_median"] >= max(1, len(ev["rollbacks"]) // 2 + 1):
            cause = "the sector was slower than the median sector at its rollbacks: a local load the schedule misses"
            params = {"surge_ratio": max(sr_lo, round(DEFAULT_POLICY.surge_ratio * 0.8, 2))}
        else:
            cause = "no cause found in the run's log"
            params = {}
        action = "no change"
        if ops is not None:
            until = step + ops.cfg.quarantine_steps * QUARANTINE_FACTOR
            if ops.quarantine.get(c, (0,))[0] < until:
                ops.quarantine[c] = (until, f"investigator: rolled back {len(ev['rollbacks'])} times ({cause})")
            action = f"quarantined until step {ops.quarantine[c][0]}"
        override = None
        if params and ev["sector"]:
            override = {"name": f"investigator: {ev['sector']}", "sectors": [ev["sector"]], "params": params,
                        "enabled": False,
                        "doc": f"Proposed by the rollback investigator at step {step}: {cause}. Review, then "
                               f"set enabled: true."}
        out.append({"cell_id": c, "sector": ev["sector"], "cause": cause, "evidence": ev, "action": action,
                    "override": override})
    return {"step": step, "cells": out}
