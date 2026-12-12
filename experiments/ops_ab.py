"""
A/B study of the commercial operations layer (agent/ops.py) against the demo.

Runs whole days with the LLM stand-ins (FallbackPlanner / RuleValidator, no
GPU) through dashboard/launch_run.py, one process per case because the
traffic profile is fixed at import, and scores every run with
experiments/ops_report.py.

Cases (each a 96-step day at 5 Mbit/s):
  matrix   backend (mock, oCUDU fake) × profile (weekday, weekend,
           stadium_event) × condition:
             rules        Baseline A, threshold rules
             full         the demo's full harness
             full_ops     + all three ops features
             ops_change   + change control only
             ops_energy   + energy / sleep depth only
             ops_verify   + verification / rollback only
             ops_deep_anytime  full_ops with deep sleep allowed at any hour
             ops_users    full_ops + the user- and service-aware rules
                          (policies/user_aware.yaml, plan step 4)
             multi_lever  full_ops + the capacity levers: RF channels, bandwidth
                          (policies/multi_lever.yaml, plan step 5)
             per_cell     full_ops + the per-cell forecast and policy
                          (policies/per_cell.yaml, plan step 6)
             agentic      full_ops + the solver on normal steps, the agent on
                          exceptions, explainer and investigator (policies/
                          agentic.yaml, plan step 7); with the stand-ins it must
                          decide as full_ops; it adds agent_steps and llm_calls
             gov_recommend  full_ops in shadow mode (policies/governance/
                          recommend.yaml, plan step 9): nothing applied, the
                          recommendations logged (recommended column)
             gov_guarded  full_ops, autonomous within a blast radius: at most 4
                          sleeps or cuts a step; more, deep sleeps and first sleeps
                          after a quarantine need approval, which never comes
             intents      per_cell + structured intents (policies/intents/
                          downtown_day.yaml, plan step 8): the network at 5,
                          downtown at 7 Mbit/s by day, 12 kWh a day; it adds
                          intents_met (each intent's share of active steps met)
           and the profile stadium_local: a match next to two sectors only
           (profiles/stadium_local.yaml, plan step 6).
  stress   forecast_wrong: the network runs stadium_event, the forecast
           expects a weekday (FORECAST_PROFILE): deep sleep meets surges it
           did not plan for; per_cell and per_cell_anytime (per_cell with deep
           sleep at any hour while the forecast is confident) included.
           local_unforeseen: stadium_local while the forecast expects a
           weekday (the match is not in the calendar). demand_noise: on the oCUDU fake, each measurement's
           demand varies ±25 % (1 sigma) around the schedule
           (OCUDU_DEMAND_NOISE=0.25), which the twin cannot see: the pre-check
           passes sleeps the network then cannot carry, three seeds.

    python -m experiments.ops_ab [--jobs 16] [--only matrix|stress] [--backends mock ocudu_fake]
                                 [--policy <yaml>]   # every full case under this policy

Writes output/ops_ab/<stamp>/{runs/, results.json, results.md}.

Role in the harness: the regression matrix every plan step is judged by. Each step re-runs it and compares the
decisions and scores with the step before (identical where the step should change nothing); its results.md
tables are the evidence in docs/COMMERCIAL_OPS.md and docs/ENERGY_SAVING_PLAN.md. It launches the same runner
the dashboard uses (dashboard/launch_run.py), so a case is a real day of the harness, not a model of one.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent.ops import OpsConfig  # noqa: E402
from experiments.ops_report import agentic_counts, event_window, intent_shares, local_event, score  # noqa: E402
from tools.traffic_profile import load as load_profile  # noqa: E402
from experiments.reward import load_iterations  # noqa: E402

BACKEND_ENV = {
    "mock": {"USE_MOCK_RSG": "1"},
    "ocudu_fake": {"RAN_BACKEND": "ocudu", "OCUDU_FAKE": "1", "HARNESS_DATA_DIR": "data/ocudu",
                   "OCUDU_SETTLE_S": "0", "OCUDU_WINDOW_S": "0", "OCUDU_UNLOCK_S": "0"},
    "ocudu_live": {"RAN_BACKEND": "ocudu", "HARNESS_DATA_DIR": "data/ocudu",
                   "OCUDU_DU_WS": "ws://127.0.0.1:18101", "OCUDU_CUCP_WS": "ws://127.0.0.1:18102"},
}
ABLATIONS = {
    "full_ops":   OpsConfig(),
    "ops_change": replace(OpsConfig(), name="change", energy_aware=False, deep_sleep=False, verification=False),
    "ops_energy": replace(OpsConfig(), name="energy", change_control=False, verification=False),
    "ops_verify": replace(OpsConfig(), name="verify", change_control=False, energy_aware=False,
                          deep_sleep=False),
    "ops_nodeep": replace(OpsConfig(), name="nodeep", deep_sleep=False),
    "ops_deep_anytime": replace(OpsConfig(), name="deep_anytime", deep_sleep_window=(0, 24)),
}
# conditions that are full_ops under another policy file
# conditions that are full_ops under another policy file, and optionally an ablation's ops config
POLICY_CONDITIONS = {"ops_users": "policies/user_aware.yaml", "multi_lever": "policies/multi_lever.yaml",
                     "per_cell": "policies/per_cell.yaml", "per_cell_anytime": "policies/per_cell.yaml",
                     "agentic": "policies/agentic.yaml", "intents": "policies/per_cell.yaml"}
POLICY_OPS = {"per_cell_anytime": "ops_deep_anytime"}
AGENTS = {"agentic": "explainer,investigator"}      # the sub-agents a condition switches on (plan step 7)
INTENTS = {"intents": "policies/intents/downtown_day.yaml"}   # structured intents (plan step 8)
GOVERNANCE = {"gov_recommend": "policies/governance/recommend.yaml",   # plan step 9
              "gov_guarded": "policies/governance/guarded.yaml"}
CONDITIONS = ["rules", "full", "full_ops", "ops_deep_anytime", "ops_change", "ops_energy", "ops_verify",
              "ops_users", "multi_lever", "per_cell", "agentic", "intents", "gov_recommend", "gov_guarded"]
PROFILES = ["weekday", "weekend", "stadium_event", "stadium_local"]


def cases(only: str | None, backends: list[str]) -> list[dict]:
    """The cases to run: the matrix (backend x profile x condition) and/or the stress groups (forecast wrong,
    local event not foreseen, demand noise with three seeds), each with its name, group and extra environment.
    """
    out = []
    if only in (None, "matrix"):
        for b in backends:
            for prof in PROFILES:
                for c in CONDITIONS:
                    out.append({"name": f"{b}__{prof}__{c}", "backend": b, "profile": prof, "condition": c,
                                "group": "matrix"})
    if only in (None, "stress"):
        for b in backends:
            for c in ["full", "full_ops", "ops_deep_anytime", "ops_nodeep", "ops_energy", "per_cell",
                      "per_cell_anytime", "agentic"]:
                out.append({"name": f"{b}__forecast_wrong__{c}", "backend": b, "profile": "stadium_event",
                            "condition": c, "group": "forecast_wrong", "env": {"FORECAST_PROFILE": "weekday"}})
            for c in ["full_ops", "per_cell", "agentic"]:
                out.append({"name": f"{b}__local_unforeseen__{c}", "backend": b, "profile": "stadium_local",
                            "condition": c, "group": "local_unforeseen", "env": {"FORECAST_PROFILE": "weekday"}})
        if "ocudu_fake" in backends:
            for seed in (1, 2, 3):
                for c in ["full", "full_ops", "ops_deep_anytime", "ops_verify", "ops_change"]:
                    out.append({"name": f"ocudu_fake__demand_noise_s{seed}__{c}", "backend": "ocudu_fake",
                                "profile": "weekday", "condition": c, "group": "demand_noise",
                                "env": {"OCUDU_DEMAND_NOISE": "0.25", "OCUDU_DEMAND_SEED": str(seed)}})
    return out


def run_case(case: dict, root: Path, intent: str, iterations: int, llm: str, policy: str | None = None) -> dict:
    """Run one case as its own process through dashboard/launch_run.py with the backend's and the case's
    environment and the condition's flags, then score the day (experiments/ops_report.score plus the local
    event, agentic, intent and governance figures where they apply). A failed run returns its exit code and
    log.
    """
    run_dir = root / "runs" / case["name"]
    env = {**os.environ, **BACKEND_ENV[case["backend"]], **case.get("env", {})}
    env["TRAFFIC_PROFILE"] = case["profile"]
    cmd = [sys.executable, str(PROJECT_ROOT / "dashboard" / "launch_run.py"), "--run-dir", str(run_dir),
           "--intent", intent, "--iterations", str(iterations), "--llm", llm]
    cond = case["condition"]
    if cond in POLICY_CONDITIONS:
        cmd += ["--condition", "full_ops", "--policy", POLICY_CONDITIONS[cond]]
        if cond in POLICY_OPS:
            cmd += ["--ops", str(root / "configs" / f"{POLICY_OPS[cond]}.yaml")]
        if cond in AGENTS:
            cmd += ["--agents", AGENTS[cond]]
        if cond in INTENTS:
            cmd += ["--intents", INTENTS[cond]]
    elif cond in ABLATIONS:
        cfg_path = root / "configs" / f"{cond}.yaml"
        cmd += ["--condition", "full_ops", "--ops", str(cfg_path)]
    elif cond in GOVERNANCE:
        cmd += ["--condition", "full_ops", "--governance", GOVERNANCE[cond]]
    else:
        cmd += ["--condition", cond]
        if cond == "rules":
            cmd = [c for c in cmd if c not in ("--llm", llm)]
    if policy and cond != "rules" and "--policy" not in cmd:
        cmd += ["--policy", policy]
    run_dir.mkdir(parents=True, exist_ok=True)
    with open(run_dir / "console.log", "w") as log:
        rc = subprocess.run(cmd, cwd=PROJECT_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    if rc != 0:
        return {**case, "error": f"exit {rc}, see {run_dir / 'console.log'}"}
    rows = load_iterations(run_dir)
    service = PROJECT_ROOT / env.get("HARNESS_DATA_DIR", "data/synthetic") / "service_mix.csv"
    out = {**case, **score(rows, float(intent.split()[0]), service if service.exists() else None)}
    cells, steps = event_window(load_profile(case["profile"]))
    if cells:                       # a profile with a local schedule (plan step 6)
        out.update(local_event(rows, cells, steps, float(intent.split()[0])))
    if any(r.get("mode") for r in rows):     # the agentic layer (plan step 7)
        out.update(agentic_counts(rows))
    if any(r.get("intents") for r in rows):  # structured intents (plan step 8)
        out["intents_met"] = intent_shares(rows)
    if any(r.get("governance") or r.get("recommended_actions") for r in rows):     # plan step 9
        out["recommended"] = sum(len(r.get("recommended_actions") or []) for r in rows)
        out["gov_refused"] = sum(1 for r in rows for x in r.get("rejected_actions") or []
                                 if str(x.get("rejected_by", "")).startswith("gov."))
    return out


COLUMNS = ["kwh_per_day", "eur_per_day", "sleep_fraction", "qos_viol_mean", "avoidable_viol", "hidden_cov_steps",
           "hidden_qos_steps", "switches", "max_switch_step", "pingpong", "rollbacks", "precheck_rejected",
           "late_wakes", "deep_cell_h", "reward", "users_per_sleep", "sleeps_with_users", "protected_sleeps",
           "p5_mbps", "p5_below_intent", "lever_changes", "kwh_by_lever", "symbol_kwh_per_day",
           "event_cells", "event_others", "event_guard_steps", "event_sector_viol", "event_cells_asleep",
           "agent_steps", "llm_calls", "escalations", "investigations", "intents_met", "recommended", "gov_refused"]


def to_markdown(results: list[dict]) -> str:
    """The results as one Markdown table per group, the COLUMNS in order."""
    lines = []
    for group in dict.fromkeys(r["group"] for r in results):
        lines.append(f"\n### {group}\n")
        lines.append("| case | " + " | ".join(COLUMNS) + " |")
        lines.append("|---|" + "---|" * len(COLUMNS))
        for r in results:
            if r["group"] != group:
                continue
            if "error" in r:
                lines.append(f"| {r['name']} | {r['error']} |")
                continue
            lines.append(f"| {r['name']} | " + " | ".join(str(r.get(c, "")) for c in COLUMNS) + " |")
    return "\n".join(lines) + "\n"


def main() -> None:
    """CLI: write the ablation configs, run the selected cases in parallel (--jobs), print a line per case,
    and write results.json and results.md.
    """
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--jobs", type=int, default=16)
    p.add_argument("--only", choices=["matrix", "stress"], default=None)
    p.add_argument("--backends", nargs="+", default=["mock", "ocudu_fake"], choices=list(BACKEND_ENV))
    p.add_argument("--conditions", nargs="+", default=None, help="limit the matrix to these conditions")
    p.add_argument("--profiles", nargs="+", default=None)
    p.add_argument("--intent", default="5 Mbps")
    p.add_argument("--iterations", type=int, default=96)
    p.add_argument("--llm", default="standin", choices=["standin", "env"],
                   help="env: the LLM in .env / LLM_MODEL (e.g. local vLLM) instead of the stand-ins")
    p.add_argument("--out", default=None)
    p.add_argument("--policy", default=None, help="policy YAML for every case but rules (default: the default)")
    a = p.parse_args()

    root = Path(a.out) if a.out else PROJECT_ROOT / "output" / "ops_ab" / datetime.now().strftime("%Y%m%d_%H%M%S")
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for name, cfg in ABLATIONS.items():
        (root / "configs" / f"{name}.yaml").write_text(yaml.safe_dump(asdict(cfg), sort_keys=False))
    todo = cases(a.only, a.backends)
    if a.conditions:
        todo = [c for c in todo if c["condition"] in a.conditions]
    if a.profiles:
        todo = [c for c in todo if c["profile"] in a.profiles or c["group"] != "matrix"]
    print(f"{len(todo)} cases -> {root}", flush=True)
    with ThreadPoolExecutor(a.jobs) as pool:
        results = list(pool.map(lambda c: run_case(c, root, a.intent, a.iterations, a.llm, a.policy), todo))
    for r in results:
        print(r["name"], r.get("error") or {k: r[k] for k in ("kwh_per_day", "hidden_cov_steps", "max_switch_step",
                                                               "pingpong", "qos_viol_mean")}, flush=True)
    (root / "results.json").write_text(json.dumps(results, indent=2))
    (root / "results.md").write_text(to_markdown(results))
    print(f"wrote {root / 'results.md'}")


if __name__ == "__main__":
    main()
