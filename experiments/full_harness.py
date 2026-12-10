"""
Proposed system — Full agent harness.

Dual-LLM closed loop (Planner + Validator) with VIAVI AI RSG +
all five additional tools active:
  - historical_kpi
  - traffic_forecast
  - alarm_fault
  - interference
  - energy_pricing

Pass --tools to run a subset for ablation experiments:
    python experiments/full_harness.py --tools historical_kpi traffic_forecast

Pass --discover to let the Planner choose its own data from the catalog
(data/synthetic/catalog.yaml) before the first cycle:
    python experiments/full_harness.py --discover

Run:
    python experiments/full_harness.py --intent "5 Mbps" --iterations 20

Role in the blueprint: the original (non-VTZ) runner for the "Proposed" and
"Ablation" conditions in the README; run_all.py runs it.

NOTE: each iteration reads its KPIs with get_current_kpis(), a fresh
simulation that does not replay the accumulated sleep state, so the Planner
always sees every cell awake. The *_vtzcycle.py variant reads the state via
sim_test_fn([]) instead.
"""
from __future__ import annotations

import argparse
import json
import os

from dotenv import find_dotenv, load_dotenv

import pandas as pd

from agent.harness   import AgentHarness
from agent.context   import ALL_TOOLS
from agent.catalog   import load_catalog
from agent.discovery import add_discovery_args, discover
from agent.policy    import DEFAULT_POLICY, Policy, load_policy
from experiments.common import (
    get_llm, get_validator_llm, get_current_kpis, connect_scenario, make_run_dir,
    save_results, append_result, make_sim_fns, _kpi_to_text, apply_job_arguments,
)


def run(
    scenario,
    operator_intent: str,
    n_iterations: int,
    enabled_tools: frozenset[str] = ALL_TOOLS,
    condition_name: str = "full_harness",
    model: str | None = None,
    validator_model: str | None = None,
    run_dir=None,
    policy: Policy | None = None,
    bindings: dict[str, dict] | None = None,
) -> list[dict]:
    """Run the closed loop for n_iterations 15-minute virtual steps.

    Appends each row to run_dir/iterations.jsonl as it goes (when run_dir is
    given) and returns all rows; main() then rewrites the file with them.
    """
    llm           = get_llm(model)
    validator_llm = get_validator_llm(validator_model)
    sim_test_fn, sim_apply_fn, _ = make_sim_fns(scenario)

    harness = AgentHarness(
        llm=llm,
        sim_test_fn=sim_test_fn,
        sim_apply_fn=sim_apply_fn,
        operator_intent=operator_intent,
        enabled_tools=enabled_tools,
        validator_llm=validator_llm,
        policy=policy,
        bindings=bindings,
    )

    ts = pd.Timestamp.now().normalize()  # start of today; iterations advance virtually
    for i in range(n_iterations):
        virtual_ts  = ts + pd.Timedelta(minutes=15 * i)
        kpis        = get_current_kpis(scenario, timestamp=virtual_ts)
        site_keys   = sorted(kpis["per_site"].keys())
        cell_ids    = list(range(len(site_keys)))
        utilization       = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(site_keys)}
        sleeping_cell_ids = [j for j, k in enumerate(site_keys) if kpis["per_site"][k]["n1_sleeping"]]
        kpi_summary       = _kpi_to_text(kpis)

        result = harness.run_iteration(
            iteration=i + 1,
            timestamp=virtual_ts,
            kpi_summary=kpi_summary,
            cell_ids=cell_ids,
            current_utilization=utilization,
            sleeping_cell_ids=sleeping_cell_ids,
        )
        r_dict = result.to_dict()
        r_dict["condition"] = condition_name
        print(
            f"  [iter {i+1:>3}] proposed={len(result.proposed_actions)}  "
            f"approved={len(result.approved_actions)}  "
            f"rejected={len(result.rejected_actions)}  "
            f"tools={sorted(result.tools_used)}"
        )
        if run_dir is not None:
            append_result(run_dir, r_dict)

    summary = harness.summary()
    for r in summary:
        r["condition"] = condition_name
    return summary


def main():
    """CLI: pick tools (or run discovery), name the condition, run, save."""
    load_dotenv(find_dotenv(), override=True)
    apply_job_arguments()
    parser = argparse.ArgumentParser(description="Full agent harness with all tools")
    parser.add_argument("--intent",     default="5 Mbps")
    parser.add_argument("--iterations", type=int, default=int(os.environ.get("ITER", 96)))
    parser.add_argument("--rsg-host",   default=os.getenv("RSG_HOST", ""))
    parser.add_argument("--model",      default=None,
                        help="Planner model ID. Defaults to LLM_MODEL env var.")
    parser.add_argument("--validator-model", default=None,
                        help="Validator model ID. Defaults to --model when omitted.")
    parser.add_argument(
        "--tools", nargs="*", default=list(ALL_TOOLS),
        choices=list(ALL_TOOLS),
        help="Subset of tools to enable (default: all). Use for ablation runs.",
    )
    add_discovery_args(parser)
    parser.add_argument(
        "--policy", default=None,
        help="Policy file with the harness thresholds (e.g. policies/tuned.yaml). Default: built-in values.",
    )
    args, _ = parser.parse_known_args()
    policy = load_policy(args.policy)

    enabled    = frozenset(args.tools)
    discovery  = None
    if args.discover:
        discovery = discover(get_llm(args.model), args.intent, load_catalog(args.catalog))
        enabled   = discovery.enabled_tools
        print(discovery.summary())
    model_slug = args.model.split("/")[-1] if args.model else os.getenv("LLM_MODEL", "llm").split("/")[-1]
    if discovery is not None:
        label = "discovery_harness"
    else:
        label = "full_harness" if enabled == ALL_TOOLS else "ablation_" + "_".join(sorted(enabled))
    if policy != DEFAULT_POLICY:
        label += f"_{policy.name}"
    condition  = f"{label}__{model_slug}"

    scenario = connect_scenario(args.rsg_host)

    val_id   = args.validator_model or os.getenv("VALIDATOR_MODEL", "")  # same resolution as get_validator_llm
    val_slug = val_id.split("/")[-1] if val_id else model_slug

    run_dir = make_run_dir(label, model_slug)
    print(f"Running: {condition}  planner={model_slug}  validator={val_slug}  tools={sorted(enabled)}  intent='{args.intent}'  iterations={args.iterations}")
    print(f"Saving incrementally to: {run_dir}")
    if discovery is not None:
        with open(run_dir / "discovery.json", "w") as f:
            json.dump(discovery.to_dict(), f, indent=2)
    results = run(scenario, args.intent, args.iterations, enabled, condition, args.model,
                  args.validator_model, run_dir=run_dir, policy=policy,
                  bindings=discovery.bindings if discovery is not None else None)
    save_results(run_dir, results)


if __name__ == "__main__":
    main()
