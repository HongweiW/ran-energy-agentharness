"""Start one experiment run for the dashboard, on any backend.

Role in the dashboard: dashboard/server.py starts this script as a child
process when someone presses "Launch" in the UI. The backend, traffic
profile and LLM are chosen by environment variables, which the server sets
before it starts this script, because experiments/common.py and the tools
read them when they are imported:

    USE_MOCK_RSG=1                        mock RSG (VIAVI stand-in, fitted to VIAVI runs)
    RSG_HOST=<host>                       VIAVI AI RSG
    RAN_BACKEND=ocudu [OCUDU_FAKE=1]      live oCUDU (or its offline fake)
    TRAFFIC_PROFILE=<name>                tools/traffic_profile.py
    AUTH_MODE=local CDSW_API_URL=... LLM_MODEL=...   a local OpenAI-compatible LLM

The run writes output/<run-dir>/iterations.jsonl one step at a time, which is
what the dashboard follows. Conditions:

    rules        Baseline A, no LLM
    openloop     Baseline B, one LLM, no tools / twin / validator
    twin         Baseline C, Planner + Sim 1 + Validator, no tools
    full         full harness, default policy
    full_tuned   full harness, policies/tuned_calibrated.yaml
    full_ops     full harness, default policy + the commercial operations layer
                 (policies/ops_commercial.yaml, agent/ops.py)

--llm standin replaces both LLMs with the tuner's rule stand-ins
(FallbackPlanner / RuleValidator): the full harness then runs without a GPU.

--pace N waits N seconds after each logged step. Without it a stand-in run
finishes a whole day in a few seconds, too fast to watch live.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def main() -> None:
    """Start one run as the dashboard (or experiments/ops_ab.py) asks: parse the condition and its files, pace
    the log writes when --pace is set, write run_config.json, connect the backend (resetting the oCUDU load to
    its nominal UE count), and hand over to the condition's runner.
    """
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--condition", required=True,
                   choices=["rules", "openloop", "twin", "full", "full_tuned", "full_ops"])
    p.add_argument("--run-dir", required=True, help="output folder; created if missing")
    p.add_argument("--intent", default="5 Mbps")
    p.add_argument("--iterations", type=int, default=96)
    p.add_argument("--llm", default="env", choices=["env", "standin"],
                   help="standin: rule stand-ins for both LLMs (full / full_tuned only)")
    p.add_argument("--ops", default=None,
                   help="ops config for full_ops (default policies/ops_commercial.yaml)")
    p.add_argument("--policy", default=None,
                   help="policy YAML for the full conditions (e.g. policies/user_aware.yaml); "
                        "full_tuned defaults to policies/tuned_calibrated.yaml")
    p.add_argument("--sources", default=None,
                   help="live data sources (tools/sources.py, plan step 10) for the full conditions")
    p.add_argument("--memory", default=None,
                   help="memory store (agent/memory.py, plan step 11) for the full conditions: read at the "
                        "start, the run added as the newest day at the end")
    p.add_argument("--governance", default=None,
                   help="governance config (agent/governance.py, plan step 9) for the full conditions")
    p.add_argument("--intents", default=None,
                   help="structured intents file (agent/intent.py, plan step 8) for the full conditions")
    p.add_argument("--agents", default="",
                   help="sub-agents to switch on, comma-separated: explainer, investigator (plan step 7)")
    p.add_argument("--pace", type=float, default=0.0,
                   help="seconds to wait after each logged step, so a fast run can be watched live")
    a = p.parse_args()

    import experiments.common as common
    from experiments.common import connect_scenario, save_run_config

    if a.pace > 0:
        # Every runner logs each step through common.append_result and imports
        # it by name after this point, so wrapping it here paces them all.
        import time
        _append = common.append_result

        def paced_append(run_dir, result):
            """common.append_result followed by a pause, so a fast run can be watched step by step."""
            _append(run_dir, result)
            time.sleep(a.pace)
        common.append_result = paced_append

    run_dir = Path(a.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    model = "standin" if a.llm == "standin" else os.getenv("LLM_MODEL", "")
    config = {"condition": a.condition, "intent": a.intent, "iterations": a.iterations,
              "planner_model": model, "validator_model": model, "launched_by": "dashboard", "pace_s": a.pace,
              "ocudu_fake": os.getenv("OCUDU_FAKE", "").lower() in ("1", "true", "yes")}

    scenario = connect_scenario(os.getenv("RSG_HOST", ""))
    if os.getenv("RAN_BACKEND", "").lower() == "ocudu" and hasattr(scenario, "transport"):
        # start the profile scaling from the nominal UE count (see reset_load)
        from ocudu_rsg.night_batch import reset_load
        reset_load(scenario)

    if a.condition == "rules":
        from experiments.baseline_rules import run
        save_run_config(run_dir, {**config, "planner_model": "", "validator_model": ""})
        run(scenario, a.intent, a.iterations, condition_name="baseline_rules", run_dir=run_dir)
    elif a.condition == "openloop":
        from experiments.baseline_openloop_vtzcycle import run
        save_run_config(run_dir, config)
        run(scenario, a.intent, a.iterations, condition_name="baseline_openloop", run_dir=run_dir,
            model_id=model)
    elif a.condition == "twin":
        from experiments.baseline_digital_twin_vtzcycle import run
        save_run_config(run_dir, config)
        run(scenario, a.intent, a.iterations, condition_name="baseline_digital_twin", run_dir=run_dir,
            model_id=model)
    else:
        from agent.ops import config_dict, load_ops
        from agent.policy import load_policy
        from experiments.full_harness_vtzcycle import (load_governance_file, load_intent_file, load_sources_file,
                                                       memory_end, memory_start, parse_agents, run)
        policy_path = a.policy or ("policies/tuned_calibrated.yaml" if a.condition == "full_tuned" else None)
        policy = load_policy(str(PROJECT_ROOT / policy_path) if policy_path else None)
        kwargs = {}
        if a.llm == "standin":
            from experiments.tune_policy import FallbackPlanner, RuleValidator
            kwargs = {"llm": FallbackPlanner(), "validator_llm": RuleValidator()}
            config.update(planner="FallbackPlanner", validator="RuleValidator")
        ops = load_ops(a.ops or PROJECT_ROOT / "policies" / "ops_commercial.yaml") \
            if a.condition == "full_ops" else None
        agents = parse_agents(a.agents)
        intents = load_intent_file(str(PROJECT_ROOT / a.intents) if a.intents else None)
        governance = load_governance_file(str(PROJECT_ROOT / a.governance) if a.governance else None)
        sources = load_sources_file(str(PROJECT_ROOT / a.sources) if a.sources else None)
        if intents is not None and intents.network_mbps() is not None:
            config["intent"] = f"{intents.network_mbps():g} Mbps"
        save_run_config(run_dir, {**config, "policy": policy_path or "default",
                                  **({"ops": config_dict(ops)} if ops else {}),
                                  **({"agents": sorted(agents)} if agents else {}),
                                  **({"intents": intents.to_dict()} if intents is not None else {}),
                                  **({"governance": governance.to_dict()} if governance is not None else {}),
                                  **({"sources": sources} if sources else {})})
        mem_db = str(PROJECT_ROOT / a.memory) if a.memory else None
        memory = memory_start(mem_db, run_dir, policy)
        run(scenario, a.intent, a.iterations, condition_name=a.condition, run_dir=run_dir,
            planner_model_id=model, validator_model_id=model, policy=policy, verbose=False, ops=ops,
            agents=agents, intents=intents, governance=governance, sources=sources, memory=memory, **kwargs)
        memory_end(mem_db, run_dir)
    print(f"✓ Results saved to {run_dir}", flush=True)


if __name__ == "__main__":
    main()
