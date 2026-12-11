"""
Baseline C — Digital twin only, VTZ-cycle variant.

Dual-LLM closed loop (Planner + Validator) with VIAVI AI RSG but NO
additional tool context (no historical KPI, forecasts, faults, etc.).
Uses the blueprint's original PRB-12% system prompt.

The virtual timestamp advances 15 minutes per iteration so traffic profiles
(UE counts) cycle through Night / Morning / Evening across 96 iterations,
giving the Validator varying network conditions to reason about.

Run:
    python experiments/baseline_digital_twin_vtzcycle.py --intent "3 Mbps" --iterations 96

Role in the blueprint: "Baseline C" for the reported VTZ-cycle comparison
(run_all.sh step 3, run_vtzcycle_job.py). Compare with
full_harness_vtzcycle.py: same loop, no tools, blueprint prompt. Supports
--resume like the other VTZ runners.
"""
from __future__ import annotations

import argparse
import os

import pandas as pd
from dotenv import find_dotenv, load_dotenv

from agent.harness  import AgentHarness
from agent.safety import PERMISSIVE
from agent.planner  import BLUEPRINT_SYSTEM_PROMPT
from experiments.common import (
    Resume,
    add_resume_arg,
    load_resume,
    apply_job_arguments,
    connect_scenario,
    get_llm,
    make_run_dir,
    make_sim_fns,
    save_run_config,
    append_result,
    _kpi_to_text_viavi,
)


def run(
    scenario,
    operator_intent: str,
    n_iterations: int,
    condition_name: str = "baseline_digital_twin_vtzcycle",
    run_dir=None,
    model_id: str = "",
    resume: Resume | None = None,
) -> list[dict]:
    """Run the tool-less closed loop over the virtual day; append each row
    to run_dir/iterations.jsonl and return the rows.

    Static candidates from the blueprint PRB rules are passed as fallbacks
    for when the Planner returns no actions.
    """
    llm = get_llm()
    sim_test_fn, sim_apply_fn, set_virtual_ts = make_sim_fns(
        scenario, replay_actions=resume.applied if resume else None)

    harness = AgentHarness(
        llm=llm,
        sim_test_fn=sim_test_fn,
        sim_apply_fn=sim_apply_fn,
        operator_intent=operator_intent,
        enabled_tools=frozenset(),              # no additional tools — digital twin only
        planner_system_prompt=BLUEPRINT_SYSTEM_PROMPT,
        safety=PERMISSIVE,                      # the blueprint as it was: fails open (agent/safety.py)
    )

    ts = resume.base_ts if resume else pd.Timestamp.now().normalize()  # virtual midnight

    for i in range(resume.done if resume else 0, n_iterations):
        virtual_ts = ts + pd.Timedelta(minutes=15 * i)

        # Set virtual timestamp so all sim calls use the right traffic profile
        set_virtual_ts(virtual_ts)

        # Get current network state including accumulated sleep history
        _, kpis = sim_test_fn([])

        site_keys    = sorted(kpis["per_site"].keys())
        cell_ids     = list(range(len(site_keys)))
        utilization  = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(site_keys)}
        kpi_summary  = _kpi_to_text_viavi(kpis)
        sleeping_ids = [j for j, k in enumerate(site_keys) if kpis["per_site"][k]["n1_sleeping"]]

        # Blueprint PRB rule: N1_PRB < 12 % → sleep candidate (mirrors blueprint SQL).
        sleep_cands = sorted(
            (j for j, k in enumerate(site_keys)
             if not kpis["per_site"][k]["n1_sleeping"]
             and kpis["per_site"][k]["n1_prb"] < 12.0),
            key=lambda j: kpis["per_site"][site_keys[j]]["n1_prb"],
        )

        # Reactive wake candidates: no forecast tool, so only wake after QoS violation.
        intent_mbps = float(operator_intent.split()[0])
        wake_cands = sorted(
            sleeping_ids,
            key=lambda j: kpis["per_site"][site_keys[j]]["n12_prb"],
            reverse=True,
        ) if kpis.get("avg_throughput_mbps", 0) < intent_mbps else []

        result = harness.run_iteration(
            iteration=i + 1,
            timestamp=virtual_ts,
            kpi_summary=kpi_summary,
            cell_ids=cell_ids,
            current_utilization=utilization,
            static_sleep_candidates=sleep_cands or None,
            static_wake_candidates=wake_cands or None,
            sleeping_cell_ids=sleeping_ids or None,
            pre_kpis=kpis,
        )
        r_dict = result.to_dict()
        r_dict["condition"]       = condition_name
        r_dict["planner_model"]   = model_id
        r_dict["validator_model"] = model_id  # single model; validator falls back to planner
        r_dict["kpi_summary"]     = kpi_summary

        post_tp  = (r_dict["post_kpis"].get("avg_throughput_mbps")
                    or kpis.get("avg_throughput_mbps", 0))
        sleeping = (r_dict["post_kpis"].get("sleeping_cells",
                    kpis.get("sleeping_cells", 0)))
        total    = r_dict["post_kpis"].get("total_cells", kpis.get("total_cells", 42))
        violated = post_tp < intent_mbps
        r_dict["qos_violated"] = violated

        qos_tag = "✗ QoS VIOLATION" if violated else "✓"
        print(
            f"  [iter {i+1:>3}] proposed={len(result.proposed_actions)}  "
            f"approved={len(result.approved_actions)}  "
            f"rejected={len(result.rejected_actions)}  "
            f"tp={post_tp:.2f} Mbps  sleeping={sleeping}/{total}  {qos_tag}"
        )

        if run_dir is not None:
            append_result(run_dir, r_dict)

    summary = harness.summary()
    for r in summary:
        r["condition"] = condition_name
    return summary


def main():
    """CLI: record run_config.json (or resume) and run."""
    # Load .env first, so LLM_MODEL below is the model get_llm() will use and
    # run_config.json records it
    load_dotenv(find_dotenv(), override=True)
    apply_job_arguments()
    parser = argparse.ArgumentParser(
        description="Baseline C: digital twin only — VTZ-cycle variant"
    )
    parser.add_argument("--intent",     default="3 Mbps")
    parser.add_argument("--iterations", type=int, default=int(os.environ.get("ITER", 96)))
    parser.add_argument("--rsg-host",   default=os.getenv("RSG_HOST", ""))
    add_resume_arg(parser)
    args, _ = parser.parse_known_args()

    model_id = os.getenv("LLM_MODEL", "")
    model_slug = model_id.split("/")[-1] if model_id else "llm"

    resume = load_resume(args.resume, {"condition": "baseline_digital_twin_vtzcycle", "intent": args.intent,
                           "iterations": args.iterations}) if args.resume else None

    scenario = connect_scenario(args.rsg_host)
    run_dir  = resume.run_dir if resume else make_run_dir("baseline_digital_twin_vtzcycle", model_slug)

    if not resume:   # a resumed run keeps its own run_config.json
        save_run_config(run_dir, {
            "condition":       "baseline_digital_twin_vtzcycle",
            "planner_model":   model_id,
            "validator_model": model_id,
            "intent":          args.intent,
            "iterations":      args.iterations,
            "tools":           [],
        })

    print(
        f"Running: baseline_digital_twin_vtzcycle  "
        f"intent='{args.intent}'  iterations={args.iterations}"
    )
    print(f"  Saving incrementally to: {run_dir}")

    run(scenario, args.intent, args.iterations, run_dir=run_dir, model_id=model_id, resume=resume)


if __name__ == "__main__":
    main()
