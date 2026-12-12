"""
Replay a recorded run through the policy: what would the rules have decided
at each step?

    python -m agent.energy_policy replay output/<run>                       # the run's own policy
    python -m agent.energy_policy replay output/<run> --set prb_sleep_threshold=20
    python -m agent.energy_policy replay output/<run> --policy policies/tuned_calibrated.yaml

For every logged step it rebuilds the inputs from the log (the per-sector
measurement, the timestamp, the tools the run used), evaluates the rules and
the ops stages, and compares the result with what the run logged: the sleep
candidates, the planned and required wakes, the ops layer's holds and forced
wakes, and the guidance text the LLMs read.

It is an open-loop replay. The network follows the log, not the new policy:
cells the replayed policy would have slept stay as the run left them, and
the ops layer's state (dwell, quarantine, depth, warm-ups) is carried forward
from what the run applied. With the run's own policy every step matches
(the check that a refactor changed nothing); with another policy the
differences show where it would have decided otherwise, not the energy it
would have saved (for that, run it: experiments/ops_ab.py).

Not replayed: certified datasets chosen by discovery (their bindings are not
in the log); steps whose guidance named one are reported as not comparable.
A live source (plan step 10: the VES alarm feed) is not asked again: what it
returned at each step is in the log (`sources`) and is read back from there.
Nor is the memory store (plan step 11): the record the run read when it
started is in run_config.json (`memory`).

Must run with the run's environment (data folder, traffic profile, backend)
set before the tools are imported; __main__ does that by starting this in a
child process (env_for_run).

Role in the harness: the proof that a policy change, or a refactor, does what it claims before it runs on a
network. __main__.py's `replay` prints format_report() for a run; shadow.py turns the per-step capture into
the replay report that `check` and eval/gate.py require; the A/B matrix of experiments/ops_ab.py is the
closed- loop check that comes after it. It rebuilds each step through the same agent/context.assemble the live
loop uses, so it cannot drift from the code.
"""
from __future__ import annotations

import json
from dataclasses import asdict, fields, replace
from pathlib import Path
from typing import Any

import pandas as pd

FIELDS = ("sleep_candidates", "wake_candidates", "required_wake", "ops_forced_wake", "ops_held",
          "ops_wake_deferred", "lever_plan", "lever_reduced",     # these two: plan step 5, $multi_lever
          "cell_surge",                                           # plan step 6, $per_cell
          "exceptions")                                           # plan step 7, $agentic


def env_for_run(cfg: dict) -> dict[str, str]:
    """The environment variables a run was recorded with (experiments/common.save_run_config)."""
    backend = cfg.get("backend", "viavi")
    return {"RAN_BACKEND": "ocudu" if backend == "ocudu" else "",
            "USE_MOCK_RSG": "1" if backend == "mock" else "",
            "HARNESS_DATA_DIR": cfg.get("data_dir") or "",
            "TRAFFIC_PROFILE": cfg.get("traffic_profile") or "",
            "FORECAST_PROFILE": cfg.get("forecast_profile") or ""}


def recorded_policy(cfg: dict, project_root: Path):
    """The Policy a run used, from its run_config.json."""
    from agent.policy import DEFAULT_POLICY, Policy, load_policy
    p = cfg.get("policy", "default")
    if isinstance(p, dict):
        known = {f.name for f in fields(Policy)}
        return replace(DEFAULT_POLICY, **{k: v for k, v in p.items() if k in known})
    if not p or p == "default":
        return DEFAULT_POLICY
    path = Path(p)
    return load_policy(path if path.is_absolute() else project_root / path)


def recorded_ops(cfg: dict):
    """The OpsConfig a run used, from its run_config.json (None when it ran without the ops layer). Unknown
    fields are dropped and the deep-sleep window becomes a tuple again, as OpsConfig expects.
    """
    from agent.ops import OpsConfig
    d = cfg.get("ops")
    if not d:
        return None
    known = {f.name for f in fields(OpsConfig)}
    values = {k: v for k, v in d.items() if k in known}
    if "deep_sleep_window" in values:
        values["deep_sleep_window"] = tuple(values["deep_sleep_window"])
    return replace(OpsConfig(), **values)


def _logged(tb: dict, key: str) -> Any:
    """One logged guidance field in the form the replay compares: cell ids sorted, or (cell, option) pairs for
    the lever plan; other values as logged.
    """
    v = tb.get(key)
    if key in ("lever_plan", "lever_reduced") and isinstance(v, dict):
        return sorted((int(k), o) for k, o in v.items())      # cell and option
    if isinstance(v, dict):
        return sorted(int(k) for k in v)
    return v


def replay(run_dir: str | Path, policy=None, ops: Any = "recorded", spec=None, verbose_steps: int = 5,
           capture: bool = False) -> dict:
    """Replay one run. policy: a Policy (None: the run's own); ops: an OpsConfig,
    None for no ops layer, or "recorded" for the run's own. Returns the report dict;
    with capture, also each compared step's sleeps and wakes, logged and replayed
    (per_step, for agent/energy_policy/shadow.py)."""
    from agent.context import assemble
    from agent.energy_policy import default_spec
    from agent.energy_policy.state import alarmed_asleep, full_carrier_load
    from agent.ops import OpsLayer
    from agent.policy import for_backend
    from tools.energy_pricing import query as price_query

    run_dir = Path(run_dir)
    project_root = Path(__file__).resolve().parent.parent.parent
    cfg = json.loads((run_dir / "run_config.json").read_text())
    rows = sorted((json.loads(line) for line in (run_dir / "iterations.jsonl").open()),
                  key=lambda r: r["iteration"])
    own_policy, own_ops = recorded_policy(cfg, project_root), recorded_ops(cfg)
    intents = None                       # structured intents (plan step 8): per_cell on, overrides, area floors
    if cfg.get("intents"):
        from dataclasses import replace as _replace
        from agent.intent import floors_at, load as load_intents, overrides as intent_overrides
        intents = load_intents(cfg["intents"])
        if intents.scoped():
            own_policy = _replace(own_policy, per_cell=True)
            policy = _replace(policy, per_cell=True) if policy is not None else None
    if cfg.get("memory"):                # a memory store (plan step 11) switches its rules on, as the harness
        from dataclasses import replace as _replace
        own_policy = _replace(own_policy, memory=True)
        policy = _replace(policy, memory=True) if policy is not None else None
    policy = for_backend(policy or own_policy)
    ops_cfg = own_ops if ops == "recorded" else ops
    spec = spec or default_spec()
    intent = float(str(cfg.get("intent", "5")).split()[0])
    layer = OpsLayer(ops_cfg, intent) if ops_cfg else None
    forecaster = None                    # the per-cell forecast ($per_cell, plan step 6), as the harness keeps it
    if policy.per_cell or policy.agentic:
        from tools.traffic_prediction import CellForecaster
        forecaster = CellForecaster(band=policy.forecast_band, tol=policy.forecast_tol, window=policy.forecast_window)

    diffs: dict[str, int] = {k: 0 for k in (*FIELDS, "guidance_text")}
    totals = {k: [0, 0] for k in ("sleep_candidates", "wake_candidates", "ops_held")}   # logged, replayed
    examples: list[dict] = []
    per_step: list[dict] = []
    compared = skipped = 0
    rolled_before: set[int] = set()      # the harness's record for the exceptions ($agentic), from the log
    precheck_last = 0
    alarms_asleep: set[int] = set()
    memory = (cfg.get("memory") or {}).get("record")     # what the run read from the memory store (step 11)
    for r in rows:
        pre = r.get("pre_kpis") or {}
        per_site = pre.get("per_site") or {}
        if not per_site:
            skipped += 1
            continue
        keys = sorted(per_site)
        cell_ids = list(range(len(keys)))
        kpi_cells = {j: per_site[k] for j, k in enumerate(keys)}
        util = full_carrier_load({j: per_site[k]["n1_prb"] for j, k in enumerate(keys)}, kpi_cells)
        sleeping = [j for j, k in enumerate(keys) if per_site[k]["n1_sleeping"]]
        n12 = {j: per_site[k]["n12_prb"] for j, k in enumerate(keys)}
        ts = pd.Timestamp(r["timestamp"])
        if intents is not None:
            if not any(o.source == "intents" for o in spec.overrides):
                from dataclasses import replace as _replace
                spec = _replace(spec, overrides=[*spec.overrides, *intent_overrides(intents, keys)])
            if layer:
                layer.floor_groups = floors_at(intents, ts.hour + ts.minute / 60, keys)
        if layer:
            layer.begin_step(r["iteration"], ts, pre, sleeping)
            layer.step_budget = (r.get("coordination") or {}).get("budget")   # the coordinator's (plan step 12)
        if forecaster:
            forecaster.observe(ts, pre.get("ue_reports"))
        record = None
        if policy.agentic:
            rolled = {int(c) for c in (r.get("ops") or {}).get("rollback") or {}}
            record = {"rollbacks": len(rolled), "repeat_rollbacks": len(rolled & rolled_before),
                      "precheck_rejected": precheck_last,
                      "forecast_confident": forecaster.confident if forecaster else None,
                      "alarms_asleep": set(alarms_asleep)}
            rolled_before |= rolled
        precheck_last = sum(1 for x in r.get("rejected_actions") or [] if x.get("rejected_by") == "verify.precheck")
        from tools.sources import Recorded      # live sources (plan step 10): what they returned, as logged
        recorded = {tool: Recorded(tool, e) for tool, e in (r.get("sources") or {}).items()}
        ctx, text = assemble(timestamp=ts, cell_ids=cell_ids, current_utilization=util,
                             enabled_tools=frozenset(r.get("tools_used") or []), sleeping_cell_ids=sleeping,
                             current_throughput_mbps=pre.get("avg_throughput_mbps"), intent_mbps=intent,
                             policy=policy, bindings=None, ops=layer, n12_prb=n12, spec=spec,
                             kpi_cells=kpi_cells, forecaster=forecaster, names=dict(enumerate(keys)),
                             harness=record, sources=recorded, memory=memory)
        alarms_asleep = alarmed_asleep(ctx.get("alarm_fault") or {}, sleeping)
        tb_log, tb_new = r.get("tool_blocks") or {}, ctx.get("tool_blocks") or {}
        if tb_log.get("role_blocked"):
            skipped += 1                 # certified datasets: not in the log, not replayed
        else:
            compared += 1
            step_diff = {}
            for k in FIELDS:
                a, b = _logged(tb_log, k), _logged(tb_new, k)
                if a is None and k not in tb_new:
                    continue
                if a != b:
                    diffs[k] += 1
                    step_diff[k] = {"logged": a, "replayed": b}
            if r.get("tool_context_text") is not None and r["tool_context_text"] != text:
                diffs["guidance_text"] += 1
                step_diff.setdefault("guidance_text", True)
            for k in totals:
                totals[k][0] += len(_logged(tb_log, k) or [])
                totals[k][1] += len(_logged(tb_new, k) or [])
            if capture:
                per_step.append({"iteration": r["iteration"], **{
                    f"{side}_{k}": sorted(_logged(tb, k) or []) for side, tb in (("logged", tb_log),
                                                                                 ("replayed", tb_new))
                    for k in ("sleep_candidates", "wake_candidates", "required_wake")}})
            if step_diff and len(examples) < verbose_steps:
                examples.append({"iteration": r["iteration"], "timestamp": r["timestamp"], **step_diff})
        if layer:
            # carry the ops state forward as the run applied it (wake gating, pre-check, end of step)
            o = r.get("ops") or {}
            for c in o.get("deep_wakes_started") or []:
                layer.warming[c] = layer.step + layer.model.deep_wake_lead_steps
            for rej in r.get("rejected_actions") or []:
                if "verification pre-check" in rej.get("reason", ""):
                    layer.quarantine[rej["cell_id"]] = (layer.step + layer.cfg.min_dwell_steps, "pre-check (replayed)")
            layer.end_step(r.get("approved_actions") or [], r.get("post_kpis") or pre,
                           price_query(ts)["current_price_per_kwh"])

    return {
        "run": str(run_dir), "steps": len(rows), "compared": compared, "not_comparable": skipped,
        "policy": {"name": policy.name, **{k: v for k, v in asdict(policy).items() if k != "name"}},
        "same_policy": policy == for_backend(own_policy) and ops_cfg == own_ops,
        "ops": ops_cfg.name if ops_cfg else None,
        "policy_hash": spec.hash({"policy": asdict(policy), "ops": asdict(ops_cfg) if ops_cfg else None}),
        "steps_differing": diffs,
        "cell_steps": {k: {"logged": v[0], "replayed": v[1]} for k, v in totals.items()},
        "examples": examples,
        **({"per_step": per_step} if capture else {}),
    }


def format_report(rep: dict) -> str:
    """The replay of one run as the CLI prints it: what was compared, whether every step matches, the
    cell-steps per field logged against replayed, and the first differing steps as examples.
    """
    lines = [f"{rep['run']}: {rep['compared']} of {rep['steps']} steps compared"
             + (f" ({rep['not_comparable']} not comparable: certified datasets or no measurement)"
                if rep["not_comparable"] else ""),
             f"  policy {rep['policy']['name']}{' (the run’s own)' if rep['same_policy'] else ''}, "
             f"ops {rep['ops'] or 'off'}, hash {rep['policy_hash']}"]
    d = rep["steps_differing"]
    if not any(d.values()):
        lines.append("  every step matches: same candidates, wakes, holds and guidance text")
    else:
        lines.append("  steps differing: " + ", ".join(f"{k} {v}" for k, v in d.items() if v))
    lines.append("  cell-steps logged → replayed: " + ", ".join(
        f"{k} {v['logged']} → {v['replayed']}" for k, v in rep["cell_steps"].items()))
    for e in rep["examples"]:
        parts = [f"{k}: {v['logged']} → {v['replayed']}" for k, v in e.items()
                 if isinstance(v, dict)]
        if e.get("guidance_text"):
            parts.append("guidance text differs")
        lines.append(f"    step {e['iteration']} ({e['timestamp']}): " + "; ".join(parts))
    return "\n".join(lines)
