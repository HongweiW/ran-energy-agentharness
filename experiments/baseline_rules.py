"""
Baseline A — Rule-based (no LLM).

Deterministic policy: sleep any cell whose current utilization is below
`sleep_threshold_pct`. Wake any sleeping cell whose utilization rises
above `wake_threshold_pct`. No tool context. No simulation test.

Run:
    python experiments/baseline_rules.py --intent "5 Mbps" --iterations 20

Role in the blueprint: "Baseline A", the no-LLM reference. It uses the same
make_sim_fns simulator wrapper and virtual clock as the VTZ runners, so its
throughput and sleep counts are directly comparable. The actual rule is
N1_PRB < sleep_threshold_pct (default 15%) to sleep and the co-sited N12 PRB
> n12_wake_threshold_pct (60%) to wake (see rule_policy). run_all.sh and
run_vtzcycle_job.py use this same script for the VTZ-cycle comparison.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import pandas as pd

from experiments.common import make_run_dir, save_results, apply_job_arguments


def rule_policy(
    cell_kpis: dict[int, dict],
    sleep_threshold_pct: float = 15.0,
    n12_wake_threshold_pct: float = 60.0,
) -> list[dict]:
    """
    Sleep: awake N1 cell with N1_PRB < sleep_threshold_pct.
    Wake:  sleeping N1 cell whose N12 neighbor PRB > n12_wake_threshold_pct.

    N1_PRB of a sleeping cell is always 0% so it can never trigger a wake.
    The correct signal is N12 load — when displaced UEs overload the fallback
    layer, the sleeping N1 cell should be restored.
    """
    actions = []
    for cid, k in cell_kpis.items():
        n1_prb  = k.get("utilization_pct", 0)
        n12_prb = k.get("n12_prb", 0)
        sleeping = k.get("sleep_state", 0)
        if not sleeping and n1_prb < sleep_threshold_pct:
            actions.append({"action": "sleep", "cell_id": cid,
                            "reason": f"N1_PRB={n1_prb:.1f}% < {sleep_threshold_pct:.0f}%"})
        elif sleeping and n12_prb > n12_wake_threshold_pct:
            actions.append({"action": "wake", "cell_id": cid,
                            "reason": f"N12_PRB={n12_prb:.1f}% > {n12_wake_threshold_pct:.0f}%"})
    return actions


def run(
    scenario,
    operator_intent: str,
    n_iterations: int,
    sleep_threshold_pct:    float = 15.0,
    n12_wake_threshold_pct: float = 60.0,
    condition_name: str     = "baseline_rules",
    run_dir=None,
) -> list[dict]:
    """Observe the previous window, apply the rules into the current one;
    return the log rows (saved by main()). With run_dir, each row is also
    appended to run_dir/iterations.jsonl as it is made (the dashboard
    follows a live run that way). Wall-clock time per step is tiny,
    so total_elapsed_s mostly measures the two simulations."""
    from experiments.common import make_sim_fns, _kpi_to_text_viavi
    sim_test_fn, sim_apply_fn, set_virtual_ts = make_sim_fns(scenario)

    intent_mbps = float(operator_intent.split()[0])
    ts = pd.Timestamp.now().normalize()

    results = []
    for i in range(n_iterations):
        t0         = time.time()
        virtual_ts = ts + pd.Timedelta(minutes=15 * i)

        # Reactive system: observe the just-completed window, not the new one.
        # This models a real controller that measures current PRBs/load before
        # the next traffic period starts — creating a 1-iteration lag at surge
        # transitions.  The full_harness eliminates this lag via the forecast tool.
        obs_ts = virtual_ts - pd.Timedelta(minutes=15) if i > 0 else virtual_ts
        set_virtual_ts(obs_ts)
        _, kpis = sim_test_fn([])

        sk = sorted(kpis["per_site"].keys())
        cell_kpis = {
            j: {
                "utilization_pct": kpis["per_site"][k]["n1_prb"],
                "n12_prb":         kpis["per_site"][k]["n12_prb"],
                "sleep_state":     1 if kpis["per_site"][k]["n1_sleeping"] else 0,
            }
            for j, k in enumerate(sk)
        }
        actions = rule_policy(cell_kpis, sleep_threshold_pct, n12_wake_threshold_pct)

        # Apply actions into the new traffic window.
        # Always call sim_apply_fn (even with []) so post_kpis reflects the
        # current virtual_ts traffic load — not the observation window's load.
        # With [] it reads state without changing sleep configuration.
        set_virtual_ts(virtual_ts)
        sim_summary, post_kpis = sim_apply_fn(actions)

        post_tp  = post_kpis.get("avg_throughput_mbps") or kpis.get("avg_throughput_mbps", 0)
        sleeping = post_kpis.get("sleeping_cells", kpis.get("sleeping_cells", 0))
        total    = post_kpis.get("total_cells",    kpis.get("total_cells",    42))
        violated = post_tp < intent_mbps

        results.append({
            "iteration":         i + 1,
            "timestamp":         str(virtual_ts),
            "condition":         condition_name,
            "tools_used":        [],
            "proposed_actions":  actions,
            "approved_actions":  actions,
            "rejected_actions":  [],
            "n_proposed":        len(actions),
            "n_approved":        len(actions),
            "n_rejected":        0,
            "sim2_summary":      sim_summary,
            "pre_kpis":          kpis,     # the observed window the rules read
            "post_kpis":         post_kpis,
            "qos_violated":      violated,
            "total_elapsed_s":   round(time.time() - t0, 3),
        })
        if run_dir is not None:
            from experiments.common import append_result
            append_result(run_dir, results[-1])
        qos_tag = "✗ QoS VIOLATION" if violated else "✓"
        print(
            f"  [iter {i+1:>3}] actions={len(actions)}  "
            f"tp={post_tp:.2f} Mbps  sleeping={sleeping}/{total}  {qos_tag}"
        )

    return results


def main():
    """CLI: run and save to output/run_*_baseline_rules_rules."""
    apply_job_arguments()
    parser = argparse.ArgumentParser(description="Baseline A: rule-based policy")
    parser.add_argument("--intent",       default="5 Mbps")
    parser.add_argument("--iterations",   type=int,   default=20)
    parser.add_argument("--sleep-thresh",    type=float, default=15.0)
    parser.add_argument("--n12-wake-thresh", type=float, default=60.0)
    parser.add_argument("--rsg-host",        default=os.getenv("RSG_HOST", ""))
    args, _ = parser.parse_known_args()

    from experiments.common import connect_scenario
    scenario = connect_scenario(args.rsg_host)

    print(f"Running: baseline_rules  intent='{args.intent}'  iterations={args.iterations}")
    results  = run(scenario, args.intent, args.iterations,
                   args.sleep_thresh, args.n12_wake_thresh)
    run_dir  = make_run_dir("baseline_rules", "rules")
    save_results(run_dir, results)


if __name__ == "__main__":
    main()
