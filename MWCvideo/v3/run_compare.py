"""The two runs of the v3 agent chapter: the same day on the geo twin, decided two ways.

    cd ~/agentWI/ran-energy-agentharness
    MOCK_RSG_MODEL=geo HARNESS_DATA_DIR=data/geo USE_MOCK_RSG=1 TRAFFIC_PROFILE=stadium_local PYTHONPATH=. \
      .venv/bin/python MWCvideo/v3/run_compare.py --side harness --run-dir output/run_<..> [--pace 1]

  harness  the full harness with the operations layer and the certified catalog's data: every dataset a tool or a
           certified role reader uses (the maintenance schedule through its role, the fault feed safety-critical),
           policy v3/policies/all_data.yaml; --llm env uses LLM_MODEL (AUTH_MODE=local CDSW_API_URL=...),
           --llm standin the tuner's rule stand-ins
  load     Baseline A: sleep a capacity cell when its PRB load is low, wake it when it is high; no data, no model

As dashboard/launch_run.py (which has no --discover), plus the catalog's bindings.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2]      # the harness repository (MWCvideo/v3/run_compare.py)
sys.path.insert(0, str(HARNESS))
POLICY = Path(__file__).resolve().parent / "policies" / "all_data.yaml"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--side", required=True, choices=["harness", "load"])
    p.add_argument("--run-dir", required=True)
    p.add_argument("--intent", default="5 Mbps")
    p.add_argument("--iterations", type=int, default=96)
    p.add_argument("--llm", default="standin", choices=["env", "standin"])
    p.add_argument("--pace", type=float, default=0.0)
    a = p.parse_args()

    import experiments.common as common
    from experiments.common import connect_scenario, save_run_config
    if a.pace > 0:
        _append = common.append_result

        def paced(run_dir, result):
            _append(run_dir, result)
            time.sleep(a.pace)
        common.append_result = paced

    run_dir = Path(a.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    scenario = connect_scenario("")
    base = {"intent": a.intent, "iterations": a.iterations, "launched_by": "video_v3", "pace_s": a.pace,
            "traffic_profile": os.getenv("TRAFFIC_PROFILE", "weekday")}
    if a.side == "load":
        from experiments.baseline_rules import run
        save_run_config(run_dir, {**base, "condition": "rules", "planner_model": "", "validator_model": ""})
        run(scenario, a.intent, a.iterations, condition_name="baseline_rules", run_dir=run_dir)
        return

    from agent.catalog import load_catalog
    from agent.discovery import resolve
    from agent.ops import config_dict, load_ops
    from agent.policy import load_policy
    from experiments.full_harness_vtzcycle import run
    catalog = load_catalog()
    chosen = [n for n, e in catalog.items() if e.get("tool") or e.get("binding")]
    disc = resolve([{"dataset": n, "reason": "certified catalog"} for n in chosen], catalog)
    print(disc.summary(), flush=True)
    policy = load_policy(str(POLICY))
    ops = load_ops(HARNESS / "policies" / "ops_commercial.yaml")
    model = "standin" if a.llm == "standin" else os.getenv("LLM_MODEL", "")
    kwargs = {}
    if a.llm == "standin":
        from experiments.tune_policy import FallbackPlanner, RuleValidator
        kwargs = {"llm": FallbackPlanner(), "validator_llm": RuleValidator()}
    save_run_config(run_dir, {**base, "condition": "full_ops", "planner_model": model, "validator_model": model,
                              "policy": str(POLICY.name), "ops": config_dict(ops),
                              "discovery": disc.to_dict(), "tools": sorted(disc.enabled_tools)})
    run(scenario, a.intent, a.iterations, disc.enabled_tools, "full_ops", run_dir=run_dir,
        planner_model_id=model, validator_model_id=model, policy=policy, ops=ops,
        bindings=disc.bindings, **kwargs)


if __name__ == "__main__":
    main()
