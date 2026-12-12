"""Unattended experiment batch on the live oCUDU network (no LLM endpoint needed).

Role in the harness: the first measurements of the closed loop on a real RAN.
LLM steps use the policy tuner's code stand-ins (experiments/tune_policy:
FallbackPlanner answers [] so the harness acts on its own candidates;
RuleValidator applies the Validator's throughput rule), so the runs measure
the harness's rules, the twin and the network, not a model.

Stages (each appends one JSON line to output/ocudu_night/<stamp>/batch.jsonl):
  power  CPU / module power and DU load per number of sleeping N1 cells, at
         0.1x, 1.0x and 2.0x load (the energy side of a sleep, on this server)
  runs   96-step (24 h) episodes: full harness with the default and the
         tuned_calibrated policy, and the rule baseline (A), each scored with
         experiments/reward.py and the twin's Sim-1 error

    OCUDU_DU_WS=ws://127.0.0.1:18101 RAN_BACKEND=ocudu \\
        python -m ocudu_rsg.night_batch [--stages power runs] [--iterations 96]
Start the network first: ocudu_rsg/run/run.sh up.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("RAN_BACKEND", "ocudu")

from experiments.common import OUTPUT_DIR, _compute_kpis, make_run_dir, save_run_config  # noqa: E402
from ocudu_rsg.scenario import BASE_UES, Scenario  # noqa: E402


def log(out: Path, rec: dict) -> None:
    """Append one record (with the time) to the batch's batch.jsonl and print it."""
    rec = {"t": datetime.now().isoformat(timespec="seconds"), **rec}
    with open(out / "batch.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(json.dumps(rec)[:400], flush=True)


def reset_load(scn: Scenario) -> None:
    """Put the config's UE count back to BASE_UES (traffic ratio 1.0).

    make_sim_fns saves the UE count it finds on its first call and scales
    every step from it, and it leaves the last step's count in the config.
    The stages share one Scenario, so without this reset each run would start
    from whatever the previous stage left (the 2026-12-09 batch ran at 2x,
    0.1x and 0.01x the nominal load)."""
    for grp in scn.config["UE_Configuration"]["UE_Groups"]:
        for d in grp.get("distribution", []):
            d["ues"] = BASE_UES


def power_stage(out: Path, scn: Scenario, hold_s: float = 30.0) -> None:
    """Hold each (load, N1 cells off) state and sample power every second."""
    n1 = [c.name for c in scn.topo.n1]
    for ratio in (0.1, 1.0, 2.0):
        for n_off in (0, 2, 4, 6):
            scn.config["UE_Configuration"]["UE_Groups"][0]["distribution"][0]["ues"] = int(BASE_UES * ratio)
            sim = scn.simulation()
            sim.start()
            for name in n1[:n_off]:
                sim.command("turn_off", name)
            sim.run_for("10s")
            k = _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))
            samples = []
            for _ in range(int(hold_s)):
                samples.append(scn.transport.power_w())
                time.sleep(1.0)
            def mean(key):
                """The mean of one meter over the held samples (None without readings)."""
                vals = [s[key] for s in samples if key in s]
                return round(statistics.mean(vals), 2) if vals else None
            def sd(key):
                """The population standard deviation of one meter over the held samples."""
                vals = [s[key] for s in samples if key in s]
                return round(statistics.pstdev(vals), 2) if len(vals) > 1 else None
            log(out, {"stage": "power", "ratio": ratio, "n1_off": n_off,
                      "cpu_w": mean("cpu_w"), "cpu_w_sd": sd("cpu_w"), "grace_w": mean("grace_w"),
                      "module_w": mean("module_w"), "tp_user_mbps": k["avg_throughput_mbps"],
                      "n12_prb": [v["n12_prb"] for _, v in sorted(k["per_site"].items())]})


def run_stage(out: Path, scn: Scenario, iterations: int, intent: str) -> None:
    """Run whole days on the live network with the LLM stand-ins: the default and the tuned policy through the
    full harness, and the rule baseline; log each run's episode metrics, the twin's error and the CPU power.
    An error is logged and the batch goes on.
    """
    from agent.policy import load_policy
    from experiments.full_harness_vtzcycle import run as harness_run
    from experiments.reward import episode_metrics, load_iterations
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    conditions = [
        ("ocudu_full_default", "policies/default.yaml"),
        ("ocudu_full_tuned_calibrated", "policies/tuned_calibrated.yaml"),
        ("ocudu_rules", None),
    ]
    for name, policy_path in conditions:
        t0 = time.time()
        reset_load(scn)
        try:
            run_dir = make_run_dir(name, "standin")
            save_run_config(run_dir, {"condition": name, "intent": intent, "iterations": iterations,
                                      "policy": policy_path, "planner": "FallbackPlanner",
                                      "validator": "RuleValidator", "topology": "ocudu_rsg/topology.yaml"})
            if policy_path:
                harness_run(scn, intent, iterations, condition_name=name, run_dir=run_dir,
                            policy=load_policy(PROJECT_ROOT / policy_path),
                            llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False)
            else:
                from experiments.baseline_rules import run as rules_run
                from experiments.common import save_results
                save_results(run_dir, rules_run(scn, intent, iterations, condition_name=name))
            rows = load_iterations(run_dir)
            for r in rows:            # baseline_rules logs no timestamp: step i is 15 (i - 1) min after midnight
                r.setdefault("timestamp", str(pd.Timestamp("2026-01-01") + pd.Timedelta(minutes=15 * (r["iteration"] - 1))))
            m = episode_metrics(rows, float(intent.split()[0]))
            errs = [r["post_kpis"]["extra"]["twin_error"] for r in rows
                    if (r.get("post_kpis") or {}).get("extra", {}).get("twin_error")]
            cpu = [c for r in rows
                   if (c := ((r.get("post_kpis") or {}).get("extra", {}).get("server_power") or {}).get("cpu_w")) is not None]
            log(out, {"stage": "run", "condition": name, "run_dir": str(run_dir), "minutes": round((time.time() - t0) / 60, 1),
                      **m,
                      "twin_tp_err_mean_abs": round(statistics.mean(abs(e["throughput_mbps"]) for e in errs), 3) if errs else None,
                      "twin_prb_mae_mean": round(statistics.mean(e["n1_prb_mae"] for e in errs), 2) if errs else None,
                      "twin_n": len(errs),
                      "cpu_w_mean": round(statistics.mean(cpu), 2) if cpu else None})
        except Exception as exc:  # keep the batch going; the error is in the log
            log(out, {"stage": "run", "condition": name, "error": repr(exc), "trace": traceback.format_exc()[-1500:]})


def main() -> None:
    """CLI: run the chosen stages (power sweep, days) into a new batch folder."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stages", nargs="+", default=["power", "runs"])
    ap.add_argument("--iterations", type=int, default=96)
    ap.add_argument("--intent", default="5 Mbps")
    a = ap.parse_args()
    out = OUTPUT_DIR / "ocudu_night" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    scn = Scenario()
    log(out, {"stage": "start", "args": vars(a), "locked": sorted(scn.locked)})
    if "power" in a.stages:
        power_stage(out, scn)
        reset_load(scn)
    if "runs" in a.stages:
        run_stage(out, scn, a.iterations, a.intent)
    log(out, {"stage": "done"})


if __name__ == "__main__":
    main()
