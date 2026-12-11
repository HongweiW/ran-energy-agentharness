"""
Episode reward.

One number per run, computed from the per-iteration results the harness
already logs (pre_kpis / post_kpis / approved_actions), so it works on a
results list in memory or on any output/run_*/iterations.jsonl.

    reward = saving − qos_weight × avoidable_violation_rate − switch_weight × switches_per_iteration

  saving, by objective:
    kwh (default)          energy saved against the same network all awake
                           (agent/energy_model.py: the ops layer's logged kWh,
                           or every sleeping cell in light sleep for runs
                           without it), divided by the most any run could save
                           (every sleepable cell in deep sleep all day), so it
                           is a share in [0, 1] like the old objectives
    eur                    the same in money, divided by that maximum at the
                           day's peak price
    energy                 mean share of sleepable N1 cells asleep (the reward
                           before 2026-12-11; it treats light and deep sleep
                           and every hour alike)
    cost                   the same weighted by the electricity price
  avoidable_violation_rate share of iterations below intent while a cell was
                           asleep; violations with every cell awake are a
                           capacity limit the policy cannot fix, so they are
                           reported but not penalised
  switches_per_iteration   sleep + wake actions applied, per iteration

Every objective's numbers are returned whichever one is chosen, so the old
reward stays a column (reward_sleep_share) next to the kWh and € saved.

Role in the blueprint: the single score that compares conditions and drives
policy tuning. experiments/tune_policy.py maximises it on the mock RSG and
experiments/maintenance_scenario.py reports it. The weights make one
avoidable violation per iteration cost 5× a fully asleep network's gain, so
the tuner can't buy energy with QoS.
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from agent.energy_model import STEP_HOURS, PowerModel, step_energy
from agent.energy_policy import default_spec
from agent.energy_policy.spec import OBJECTIVES
from tools.energy_pricing import query as energy_pricing_query

# The defaults are policies/energy/objective.yaml's
_OBJ = default_spec().objective
OBJECTIVE     = _OBJ["objective"]                       # kwh
QOS_WEIGHT    = float(_OBJ["penalties"]["qos_weight"])  # per unit avoidable_violation_rate (saving ≤ 1.0)
SWITCH_WEIGHT = float(_OBJ["penalties"]["switch_weight"])   # per switch, to discourage sleep/wake flapping


def step_saving(it: dict, price: float, model: PowerModel | None = None) -> tuple[float, float]:
    """(kWh, €) one logged step saved against the same network all awake.

    The ops layer's own record when the row has one; otherwise the demo's
    switch-off scored as light sleep, one light switching cost per applied
    sleep (agent/energy_model.episode_energy does the same per run)."""
    e = (it.get("ops") or {}).get("energy")
    if e:
        return e["saved_kwh"], e.get("saved_eur", e["saved_kwh"] * price)
    state = it.get("post_kpis") or it.get("pre_kpis") or {}
    n_sleeps = sum(1 for a in it.get("approved_actions", []) if a.get("action") == "sleep")
    e = step_energy(model or PowerModel(), {"light": state.get("sleeping_cells", 0)}, 0, {"light": n_sleeps}, price)
    return e["saved_kwh"], e["saved_eur"]


def load_iterations(run_dir: str | Path) -> list[dict]:
    """The rows of run_dir/iterations.jsonl."""
    with open(Path(run_dir) / "iterations.jsonl") as f:
        return [json.loads(line) for line in f if line.strip()]


def episode_metrics(
    iterations: list[dict],
    intent_mbps: float,
    objective: str = OBJECTIVE,
    qos_weight: float = QOS_WEIGHT,
    switch_weight: float = SWITCH_WEIGHT,
) -> dict:
    """Score one episode; returns the reward and its parts (all per iteration).

    Each row needs "timestamp" (for the price lookup) and post_kpis or
    pre_kpis. The "cost" objective weights each step's sleep fraction by
    price / the day's peak price, so sleeping at peak counts most; "kwh" and
    "eur" are explained in the module doc.
    Raises ValueError on an unknown objective or an empty episode.
    """
    if objective not in OBJECTIVES:
        raise ValueError(f"objective must be one of {OBJECTIVES}")
    n = len(iterations)
    if n == 0:
        raise ValueError("no iterations to score")

    saving = cost = violations = avoidable = switches = 0.0
    kwh = eur = kwh_max = 0.0
    model = PowerModel()
    peak_price = max(energy_pricing_query(pd.Timestamp("2024-01-01") + pd.Timedelta(hours=h))["current_price_per_kwh"]
                     for h in range(24))
    for it in iterations:
        state = it.get("post_kpis") or it.get("pre_kpis") or {}
        sleepable = len(state.get("per_site", {})) or 21
        frac = state.get("sleeping_cells", 0) / sleepable
        price = energy_pricing_query(it["timestamp"])["current_price_per_kwh"]
        saving += frac
        cost += frac * price / peak_price
        k, e = step_saving(it, price, model)
        kwh += k
        eur += e
        kwh_max += sleepable * (model.p_idle_w - model.p_deep_w) * STEP_HOURS / 1000.0
        tp = state.get("avg_throughput_mbps", 0.0)
        if tp < intent_mbps:
            violations += 1
            if state.get("sleeping_cells", 0) > 0:
                avoidable += 1
        switches += len(it.get("approved_actions", []))

    penalty = qos_weight * avoidable / n + switch_weight * switches / n
    gains = {"energy": saving / n, "cost": cost / n,
             "kwh": kwh / kwh_max if kwh_max else 0.0,
             "eur": eur / (kwh_max * peak_price) if kwh_max else 0.0}
    return {
        "reward":                   round(gains[objective] - penalty, 4),
        "objective":                objective,
        "saved_kwh":                round(kwh, 3),
        "saved_eur":                round(eur, 3),
        "reward_sleep_share":       round(gains["energy"] - penalty, 4),   # the reward before 2026-12-11
        "mean_sleep_fraction":      round(saving / n, 4),
        "cost_weighted_saving":     round(cost / n, 4),
        "qos_violation_rate":       round(violations / n, 4),
        "avoidable_violation_rate": round(avoidable / n, 4),
        "switches":                 int(switches),
        "iterations":               n,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Score a finished run")
    parser.add_argument("run_dir")
    parser.add_argument("--intent", type=float, required=True, help="Intent in Mbps, e.g. 5")
    parser.add_argument("--objective", choices=list(OBJECTIVES), default=OBJECTIVE)
    args = parser.parse_args()
    print(json.dumps(episode_metrics(load_iterations(args.run_dir), args.intent, args.objective), indent=2))
