"""
Score runs on what a commercial operator would look at.

Role in the blueprint: the yardstick for the operations layer (agent/ops.py)
and for any older run, since it needs only iterations.jsonl. Next to the
existing reward (experiments/reward.py) it reports:

  energy      kWh and € saved per day against the same network all awake
              (agent/energy_model.py; runs without the ops layer count every
              sleep as light sleep, which is the demo's switch-off)
  QoS         steps below intent on the network mean (as the demo checks),
              and the steps the mean hides: a sector whose capacity cell is
              asleep with its coverage cell above 85 % PRB, or its users below
              intent
  stability   switches, the most cells switched in one step, and ping-pongs
              (a cell switched back in under 4 steps, 1 h; per lever: a capacity
              cut undone, or a restore cut again); lever_changes: the capacity-lever
              actions among the switches (plan step 5)
  operations  rollbacks, pre-check rejections, held sleeps, deep wakes that
              came late, from the ops log
  users       (plan step 4, where the backend reports users) the users on the
              cells put to sleep, the sleeps over protected users (a voice
              call, priority or URLLC users, terminals without the coverage
              band, a coverage gap: the service-mix dataset, judged with the
              default thresholds whatever the run's policy), and the network's
              5th-percentile user throughput

    python -m experiments.ops_report output/run_A output/run_B ... [--intent 5] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent.energy_model import episode_energy
from agent.energy_policy import default_spec
from experiments.reward import episode_metrics, load_iterations
from tools.service_mix import query as service_query

COVERAGE_PRB_MAX = 85.0
PINGPONG_STEPS = 4


def hidden_breaches(state: dict, intent: float) -> tuple[int, int]:
    """(sectors with the capacity cell asleep and the coverage cell > 85 % PRB,
    sectors with the capacity cell asleep and users below intent)."""
    cov = qos = 0
    for s in (state.get("per_site") or {}).values():
        if not s.get("n1_sleeping"):
            continue
        cov += s.get("n12_prb", 0.0) > COVERAGE_PRB_MAX
        qos += 0.0 < s.get("avg_qos", 0.0) < intent
    return cov, qos


def protected(svc: dict | None, users: float | None) -> list[str]:
    """Why a sleep of this cell hurts protected users, by the default thresholds ([] if not)."""
    if not svc:
        return []
    p = default_spec().defaults()
    n = int(round(users)) if users is not None else None
    why = [k for k in ("voice_ues", "priority_ues", "urllc_ues")
           if (min(svc[k], n) if n is not None else svc[k]) > (p["voice_ues_max"] if k == "voice_ues" else 0)]
    if svc["n1_only_share"] > p["n1_only_share_max"]:
        why.append("n1_only")
    if svc["co_coverage"] < p["co_coverage_min"]:
        why.append("co_coverage")
    return why


def user_metrics(rows: list[dict], intent: float, service_path: str | Path | None = None) -> dict:
    """Who the sleeps moved: users on each cell at the step it was put to sleep (pre_kpis), the
    sleeps over protected users (service_path: a service_mix.csv), and the 5th-percentile user
    throughput. Empty for a backend without user counts."""
    users, with_users, sleeps, prot = 0.0, 0, 0, 0
    p5 = []
    for r in rows:
        state = r.get("post_kpis") or r.get("pre_kpis") or {}
        if "p5_throughput_mbps" in state:
            p5.append(state["p5_throughput_mbps"])
        per = [v for _, v in sorted(((r.get("pre_kpis") or {}).get("per_site") or {}).items())]
        svc = service_query(r["timestamp"], service_path) if service_path else {}
        for a in r.get("approved_actions", []):
            if a["action"] != "sleep" or a["cell_id"] >= len(per) or "n1_ues" not in per[a["cell_id"]]:
                continue
            n = per[a["cell_id"]]["n1_ues"]
            sleeps += 1
            users += n
            with_users += n >= 1
            prot += bool(protected(svc.get(a["cell_id"]), n))
    if not sleeps and not p5:
        return {}
    out = {"users_slept": round(users, 1), "users_per_sleep": round(users / sleeps, 2) if sleeps else 0.0,
           "sleeps_with_users": with_users}
    if service_path:
        out["protected_sleeps"] = prot
    if p5:
        out["p5_mbps"] = round(sum(p5) / len(p5), 3)
        out["p5_below_intent"] = sum(v < intent for v in p5)
    return out


def score(rows: list[dict], intent: float, service_path: str | Path | None = None) -> dict:
    """The commercial metrics of one run's iterations."""
    m = episode_metrics(rows, intent)
    e = episode_energy(rows)
    steps_cov = steps_qos = sector_steps_cov = 0
    last: dict[tuple, tuple[int, str]] = {}      # (cell, lever) -> (step, what it did)
    pingpong = max_step = lever_changes = 0
    ops = {"rollbacks": 0, "precheck_rejected": 0, "late_wakes": 0, "deep_wakes": 0, "held_sleeps": 0,
           "wakes_held": 0}
    for i, r in enumerate(rows):
        state = r.get("post_kpis") or r.get("pre_kpis") or {}
        cov, qos = hidden_breaches(state, intent)
        steps_cov += cov > 0
        steps_qos += qos > 0
        sector_steps_cov += cov
        acts = r.get("approved_actions", [])
        max_step = max(max_step, len(acts))
        for a in acts:
            key = (a["cell_id"], a.get("lever") or "carrier_sleep")
            what = ("cut" if a.get("reduce") else "restore") if a["action"] == "set" else a["action"]
            if key in last and last[key][1] != what and i - last[key][0] < PINGPONG_STEPS:
                pingpong += 1
            last[key] = (i, what)
            lever_changes += a["action"] == "set"
        o = r.get("ops") or {}
        ops["rollbacks"] += len(o.get("rollback", {}))
        ops["precheck_rejected"] += len(o.get("precheck_rejected", []))
        ops["late_wakes"] += len(o.get("late_wakes", []))
        ops["deep_wakes"] += len(o.get("deep_wakes_started", []))
        ops["held_sleeps"] += len((o.get("guidance") or {}).get("held", {}))
        ops["wakes_held"] += len(o.get("wakes_held", []))
    days = len(rows) / 96
    return {
        "steps": len(rows),
        "reward": m["reward"],
        "sleep_fraction": m["mean_sleep_fraction"],
        "kwh_per_day": round(e["saved_kwh"] / days, 2),
        "eur_per_day": round(e["saved_eur"] / days, 2),
        "deep_cell_h": e["deep_cell_hours"],
        "light_cell_h": e["light_cell_hours"],
        "qos_viol_mean": round(m["qos_violation_rate"], 3),
        "avoidable_viol": round(m["avoidable_violation_rate"], 3),
        "hidden_cov_steps": steps_cov,
        "hidden_cov_sector_steps": sector_steps_cov,
        "hidden_qos_steps": steps_qos,
        "switches": m["switches"],
        "max_switch_step": max_step,
        "pingpong": pingpong,
        **({"lever_changes": lever_changes,
            "kwh_by_lever": {k: round(v / days, 2) for k, v in e["by_lever"].items()},
            "symbol_kwh_per_day": round(e["symbol_kwh"] / days, 2)} if lever_changes else {}),
        **ops,
        **user_metrics(rows, intent, service_path),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("runs", nargs="+")
    p.add_argument("--intent", type=float, default=None, help="Mbps; default: each run's run_config.json")
    p.add_argument("--json", default=None, help="also write the table here")
    a = p.parse_args()
    out = {}
    for run in a.runs:
        cfg = json.loads((Path(run) / "run_config.json").read_text()) if (Path(run) / "run_config.json").exists() else {}
        intent = a.intent or float(str(cfg.get("intent", "5")).split()[0])
        out[Path(run).name] = score(load_iterations(run), intent)
    keys = list(next(iter(out.values())))
    print("run".ljust(58) + " ".join(k[:10].rjust(10) for k in keys))
    for name, row in out.items():
        print(name[:57].ljust(58) + " ".join(str(row[k])[:10].rjust(10) for k in keys))
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
