"""
Context assembler.

Calls each enabled tool and returns a structured dict + a formatted
string block ready to inject into an LLM prompt.

Pass `enabled_tools` as a subset to run ablation experiments — only
those tools will be called and included in the prompt context.

Pass `bindings` (from discovery) for datasets bound to a role reader
(agent/roles.py). A cell_blocker dataset's active cells are left out of the
sleep candidates and listed as required wakes when asleep; the harness then
enforces both in code.

Role in the blueprint: step 1 of every cycle (called from
AgentHarness.run_iteration). It is the only place where the five tools in
tools/ are turned into decision input. Its two outputs go to different
consumers:
  - the text block goes into both the Planner and the Validator prompts;
  - the dict carries the harness rules' inputs (sleep_candidates,
    wake_candidates, role_blocked, required_wake) and the per-tool
    "tool_blocks" breakdown that is logged and later used to attribute each
    decision to a signal in the analysis notebook.
The "Pre-computed Action Guidance" section is what makes the full harness
different from the digital-twin baseline: the reasoning across tools is done
in code, so a small Planner model only has to copy a list. Its rules are the
policy folder's (policies/energy/rules.yaml), evaluated by agent/energy_policy
and rendered by agent/energy_policy/render.py.

NOTE: the prompt lines built here (headings such as "### Pre-computed Action
Guidance", "SLEEP these cells", "WAKE these cells", "DO NOT sleep") are
referred to by name in the Planner and Validator system prompts and in the
eval fixtures. Change them together or not at all.
"""
from __future__ import annotations

import pandas as pd
from typing import Any

from tools.historical_kpi    import query as historical_kpi_query
from tools.traffic_prediction import query as traffic_forecast_query
from tools.alarm_fault        import query as alarm_fault_query
from tools.service_mix        import query as service_mix_query
from tools.interference       import query as interference_query
from tools.energy_pricing     import query as energy_pricing_query
from agent.policy             import DEFAULT_POLICY, Policy
from agent.roles              import blocked_cells
from agent.energy_policy        import Spec, default_spec, params_for
from agent.guard                import field
from agent.energy_policy.render import guidance_lines, lever_lines
from agent.energy_policy.rules  import evaluate, evaluate_exceptions, evaluate_levers
from agent.energy_policy.solver import solve as solve_levers
from agent.energy_policy.state  import build_state

# The tool names accepted by --tools, enabled_tools and the catalog's "tool"
# field (agent/catalog.TOOL_SOURCES). Discovery can only enable names in here.
ALL_TOOLS = frozenset([
    "historical_kpi",
    "traffic_forecast",
    "alarm_fault",
    "interference",
    "energy_pricing",
])


def _hour(timestamp) -> float:
    """The step's local hour (13.25 at 13:15), for the overrides with hours."""
    t = pd.Timestamp(timestamp)
    return t.hour + t.minute / 60


# The exits that come from the forecast: the ops layer's staggered wake schedule has their deadlines. Every
# other planned exit is due at once (agent/ops.OpsLayer.shape, due_now).
FORECAST_EXITS = frozenset({"wake.surge", "wake.cell_surge"})


def assemble(
    timestamp: pd.Timestamp | str,
    cell_ids: list[int],
    current_utilization: dict[int, float],
    enabled_tools: frozenset[str] = ALL_TOOLS,
    sleeping_cell_ids: list[int] | None = None,
    current_throughput_mbps: float | None = None,
    intent_mbps: float | None = None,
    policy: Policy | None = None,
    bindings: dict[str, dict] | None = None,
    ops=None,
    n12_prb: dict[int, float] | None = None,
    spec: Spec | None = None,
    kpi_cells: dict[int, dict] | None = None,
    forecaster=None,
    names: dict[int, str] | None = None,
    harness: dict | None = None,
    sources: dict | None = None,
    memory: dict | None = None,
) -> tuple[dict[str, Any], str]:
    """
    Build the tool context for one cycle.

    Returns (raw_context_dict, formatted_prompt_block).

    Inputs: timestamp selects the time-of-day row in each synthetic dataset;
    current_utilization is {cell_id: N1_PRB %}; sleeping_cell_ids is the
    true current state (cells already asleep are never sleep candidates);
    current_throughput_mbps and intent_mbps feed the throughput guard.
    The decision summary is only built when at least one tool or binding is
    active, so the digital-twin baseline (no tools) gets no guidance and no
    "sleep_candidates" key; the harness's guidance rule keys off that.

    policy supplies the run's parameter values (agent/policy.py); None uses
    the defaults. spec is the policy folder whose rules decide
    (agent/energy_policy); None uses policies/energy. kpi_cells is the step's
    measurement per cell ({cell_id: per_site entry of the KPIs}), for the
    users / uplink / weakest-user inputs; while $user_aware is on, the service
    mix (tools/service_mix.py) is read too and logged as ctx["service_mix"].
    forecaster (a tools/traffic_prediction.CellForecaster, the harness's) gives
    each cell its own forecast while $per_cell is on and the forecast tool is:
    ctx["cell_forecast"] for the rules, and the ops layer's sleep lengths and
    depths per cell (plan step 6). names ({cell_id: sector name, the per_site
    key}) selects each cell's overrides (policies/energy/overrides/).

    ops (an agent/ops.OpsLayer, optional) shapes the guidance: it holds back
    sleep candidates (hysteresis, dwell, quarantine, rate limit, energy),
    staggers the surge wakes, picks each sleep's depth and adds forced wakes
    (rollbacks, finished deep warm-ups) as ctx["ops_forced_wake"].
    n12_prb ({cell_id: coverage cell PRB %}) orders the staggered wakes and
    lets the load-shift model check each sleeping cell's coverage cell.

    sources ({tool: a tools/sources.DataSource}, plan step 10) replaces a tool's synthetic file with a live
    feed (tools/ves.py for alarm_fault); a tool not named reads its file as before. What each live source
    returned, with its age, goes into ctx["sources"] (logged as `sources`, read back by replay), and its age
    into the freshness inputs (net.alarm_age_s).

    memory (plan step 11) is the record the run read from the memory store when it started
    (agent/memory.Memory.record): the inputs cell.past_* and the sectors the ops layer keeps light.

    raw_context_dict  — structured data for logging / correlation analysis
    formatted_prompt_block — human-readable text injected into the LLM prompt
    """
    policy = policy or DEFAULT_POLICY
    ctx: dict[str, Any] = {"tools_used": list(enabled_tools)}
    lines: list[str]    = ["### Tool Context\n"]
    if not enabled_tools and not bindings:
        lines.append("(no additional tool context — act on current KPIs alone)\n")

    if "historical_kpi" in enabled_tools:
        data = historical_kpi_query(cell_id=None)
        ctx["historical_kpi"] = data
        lines.append("**Historical KPI (last 24 h per cell):**")
        for cid in sorted(data):
            d = data[cid]
            lines.append(
                f"  Cell {cid}: mean={d['mean_throughput_mbps']} Mbps  "
                f"util={d['mean_utilization_pct']}%  "
                f"sleep_rate={d['sleep_rate']:.1%}  "
                f"p10={d['p10_throughput_mbps']} / p90={d['p90_throughput_mbps']} Mbps"
            )
        lines.append("")

    if "traffic_forecast" in enabled_tools:
        data = traffic_forecast_query(timestamp=timestamp, cell_id=None, horizon=3,
                                      surge_ratio=policy.surge_ratio)
        ctx["traffic_forecast"] = data
        cur = data["current"]
        lines.append(
            f"**Traffic forecast — current: {cur['profile']}  {cur['ue_ratio']}×  {cur['ues']} UEs**"
        )
        for s in data["forecast"]:
            surge_tag = "  ⚠ SURGE" if s["surge"] else ""
            lines.append(
                f"  t+{s['step']} (+{s['step'] * 15} min): "
                f"{s['profile']}  {s['ue_ratio']}×  {s['ues']} UEs{surge_tag}"
            )
        if data["surge_imminent"]:
            lines.append(
                f"  ⚠ LOAD SURGE in {data['surge_step']} step(s) — "
                f"sleeping cells risk QoS violation; consider waking them now."
            )
        lines.append("")

    if "alarm_fault" in enabled_tools:
        src = (sources or {}).get("alarm_fault")
        if src is None:                         # the synthetic file, read at the step's time: age 0
            data = alarm_fault_query(timestamp=timestamp)
            ctx["alarm_age_s"] = 0.0
        else:
            obs = src.fetch(timestamp, names=names)
            data = obs.value
            ctx.setdefault("sources", {})["alarm_fault"] = {**obs.meta(), "value": data}
            ctx["alarm_age_s"] = obs.age
        ctx["alarm_fault"] = data
        active = {cid: v for cid, v in data.items() if v["active"]}
        lines.append("**Active faults (DO NOT sleep these cells):**")
        if src is not None and (not obs.ok or obs.age > params_for(policy, spec=spec)["max_alarm_age_s"]):
            lines.append(f"  ⚠ ALARM FEED {'DOWN: ' + obs.error if not obs.ok else 'STALE'}"
                         + (f": last event {obs.age:.0f} s ago" if obs.ok and obs.age_s is not None else
                            ": no event yet" if obs.ok else "")
                         + " — alarms may be missing; no new sleeps or capacity cuts.")
        if active:
            for cid, v in active.items():
                lines.append(f"  Cell {cid}: {field(v['fault_type'])} (severity={field(v['severity'])})")
            faulty_ids = set(active.keys())
            candidates = sorted(cid for cid in cell_ids if cid not in faulty_ids)
            lines.append(f"  Sleep candidates (no active fault): {candidates}")
        else:
            lines.append("  None — all cells are fault-free candidates")
        lines.append("")

    if "interference" in enabled_tools:
        # Each awake cell alone, on top of the cells already asleep. Whether the
        # candidates are safe together is checked in the guidance below.
        ctx["interference"] = {}
        asleep_now = set(sleeping_cell_ids or [])
        lines.append("**Inter-cell load shift (if this cell sleeps alone: PRB % of the N1 neighbours "
                     "and of its own coverage (N12) cell after its load moves):**")
        for cid in cell_ids:
            if cid in asleep_now:
                continue
            result = interference_query(
                sleeping_cells=[cid],
                current_utilization=current_utilization,
                overload_threshold_pct=policy.overload_threshold_pct,
                already_sleeping=asleep_now,
                coverage_prb=n12_prb,
                coverage_ratio=policy.coverage_capacity_ratio,
            )
            ctx["interference"][cid] = result
            impacts = [f"Cell {n}→{v}%" for n, v in result["neighbor_load_pct"].items()]
            impacts += [f"own N12→{v}%" for v in result["coverage_load_pct"].values()]
            if impacts:
                safe_tag = "SAFE" if result["safe"] else "OVERLOAD RISK"
                lines.append(f"  Sleep Cell {cid}: {', '.join(impacts)}  [{safe_tag}]")
        lines.append("")

    if "energy_pricing" in enabled_tools:
        data = energy_pricing_query(timestamp=timestamp, horizon=3)
        ctx["energy_pricing"] = data
        forecast_str = ", ".join(
            f"t+{s['step']}=${s['price_per_kwh']}/kWh ({s['tier']})"
            for s in data["forecast"]
        )
        lines.append(
            f"**Energy pricing:** current=${data['current_price_per_kwh']}/kWh "
            f"(tier={data['current_tier']})"
        )
        lines.append(f"  Forecast: {forecast_str}")
        lines.append("")

    # Role-bound datasets (discovery): cells that must stay on air
    role_blocked: dict[str, list[int]] = {}
    if bindings:
        for name, cells in blocked_cells(timestamp, bindings).items():
            role_blocked[name] = sorted(cells)
            lines.append(f"**{name} (certified; DO NOT sleep these cells, wake them if asleep):**")
            if cells:
                lines += [f"  Cell {cid}: {why}" for cid, why in sorted(cells.items())]
            else:
                lines.append("  None active")
            lines.append("")
        ctx["role_blocked"] = role_blocked

    # Pre-computed decision summary: the rules of policies/energy/rules.yaml
    # (agent/energy_policy), so the Planner can act without multi-step
    # inference across all tool blocks. Only when a tool or certified dataset
    # is active: the digital-twin baseline gets no guidance and no
    # "sleep_candidates" key, which the harness's guidance rule keys off.
    if enabled_tools or bindings:
        spec = spec or default_spec()
        params = params_for(policy, spec=spec)
        if params.get("per_cell") and forecaster is not None and "traffic_forecast" in enabled_tools:
            own = ({c: spec.cell_params(params, (names or {}).get(c), _hour(timestamp)) for c in cell_ids}
                   if spec.overrides else {})
            by_cell = {c: float(p["surge_ratio"]) for c, p in own.items() if p and "surge_ratio" in p}
            ctx["cell_forecast"] = forecaster.query(timestamp, cell_ids, horizon=3, surge_ratio=policy.surge_ratio,
                                                    surge_ratio_by_cell=by_cell)
            local = {c: f for c, f in ctx["cell_forecast"].items() if f["local"]}
            if local:
                lines.append("**Local forecast (cells on their own schedule):**")
                for c, f in sorted(local.items()):
                    path = " → ".join(f"{r}×" for r in f["p50"])
                    surge = f"  ⚠ SURGE in {f['surge_step']} step(s)" if f["surge_step"] else ""
                    lines.append(f"  Cell {c} ({f['profile']}): now {f['now']}× → {path}{surge}")
                lines.append("")
            if ops is not None:
                h = ops.cfg.forecast_horizon_steps
                ops.forecast_cells = {c: (f["now"], f["p50"], f["p90"], f["confident"],
                                          by_cell.get(c, policy.surge_ratio)) for c, f in
                                      forecaster.query(timestamp, cell_ids, horizon=h, surge_ratio=policy.surge_ratio,
                                                       surge_ratio_by_cell=by_cell).items()}
        elif ops is not None:
            ops.forecast_cells = None
        service = None
        if params.get("user_aware"):
            service = service_mix_query(timestamp)
            ctx["service_mix"] = service
        state = build_state(spec, cell_ids=cell_ids, utilization=current_utilization,
                            sleeping=sleeping_cell_ids, n12_prb=n12_prb, enabled_tools=enabled_tools,
                            tool_data=ctx, role_blocked=role_blocked if bindings else None,
                            throughput_mbps=current_throughput_mbps, intent_mbps=intent_mbps,
                            kpi_cells=kpi_cells, service=service, names=names, harness=harness,
                            hour=_hour(timestamp), memory=memory,
                            memory_window_h=float(params["memory_window_h"]))
        out = evaluate(spec, state, params)
        # The exceptions (plan step 7, $agentic): a step where one holds goes to the Planner agent
        exceptions = evaluate_exceptions(spec, state, params)
        if params.get("agentic"):
            ctx["exceptions"] = exceptions
            ctx["policy_state"] = state     # the agent's tools read the cells from it
        sleep_candidates, wake_candidates = out.candidates, out.planned_wake
        ctx["sleep_candidates"] = sleep_candidates

        # Operations layer (agent/ops.py): what may happen this step
        shaped = None
        if ops is not None:
            # memory (plan step 11): a sector whose deep sleeps warmed up late on past days sleeps light
            # when the sleep would run into those hours
            past = (memory or {}).get("sectors") or {}
            ops.late_hours = {c: list(past[names[c]]["late_wakes"]) for c in cell_ids
                              if state.cells[c].get("cell.past_late_wakes", 0) >= params["max_past_late_wakes"]
                              and (names or {}).get(c) in past}
            ops.late_window_h = float(params["memory_window_h"])
            shaped = ops.shape(cell_ids=cell_ids, raw_sleep=sleep_candidates, raw_wake=wake_candidates,
                               surge_step=ctx.get("traffic_forecast", {}).get("surge_step"),
                               utilization=current_utilization, sleeping=state.sleeping,
                               surge_ratio=policy.surge_ratio, n12_prb=n12_prb,
                               due_now={c for rid, cells in out.exits.items() if rid not in FORECAST_EXITS
                                        for c in cells})
            sleep_candidates = shaped.sleep
            wake_candidates = shaped.wake
            ctx["sleep_candidates"] = sleep_candidates
            ctx["ops_forced_wake"] = shaped.forced_wake
        ctx["wake_candidates"] = wake_candidates
        required_wake = out.required_wake
        ctx["required_wake"] = required_wake
        # The rules asking to wake each cell (exits, rollbacks, finished warm-ups, and the wake
        # ramp's own picks ahead of a surge): the rule ids of the harness's wake actions
        # (agent/energy_policy/actions.Menu)
        wake_rules: dict[int, list[str]] = {}
        for rid, cells in out.exits.items():
            for c in cells:
                wake_rules.setdefault(c, []).append(rid)
        for c, rid in (shaped.forced_rule.items() if shaped else ()):
            wake_rules.setdefault(c, []).append(rid)
        for c in (shaped.wake if shaped else ()):
            wake_rules.setdefault(c, ["wake.stagger"])
        ctx["wake_rules"] = wake_rules

        # Capacity levers (plan step 5, $multi_lever): what each awake cell may take, the solver's
        # pick, and the reduced cells going back to full. Cells asleep or among the sleep
        # candidates (before the ops stages too: a cell the ops layer holds for a step or two is on
        # its way to sleep) are left to carrier sleep.
        lever_out = evaluate_levers(spec, state, params)
        lever_plan = {}
        if lever_out is not None:
            lever_plan = solve_levers(lever_out, params,
                                      skip=set(state.sleeping) | set(out.candidates) | set(sleep_candidates))
            ctx["levers"] = {
                "now": {c: dict(o.states) for c, o in lever_out.current.items()},
                "allowed": {c: [o.key for o in opts] for c, opts in lever_out.allowed.items()},
                "restore": lever_out.restore_cells(),
                "allow_rules": list(lever_out.allow_rules),
                "plan": [a for ch in lever_plan.values() for a in ch.actions()],
                "restoring": sorted(c for c, ch in lever_plan.items() if ch.restores),
            }

        # Structured per-rule breakdown, serialized to JSONL so the analysis
        # notebook and the dashboard can show which signal drove each decision.
        # The first keys are the ones logged before the policy folder existed;
        # rule_hits names every rule that acted ({rule id: cells}).
        pricing_data = ctx.get("energy_pricing", {})
        forecast_data = ctx.get("traffic_forecast", {})
        hits = out.rule_hits()
        if shaped:
            hits.update(shaped.rule_hits())
        if lever_out is not None:
            hits.update(lever_out.rule_hits())
        ctx["tool_blocks"] = {
            "fault_blocked":        out.blocked.get("blk.fault", []),
            "forecast_blocked":     out.blocked.get("blk.surge", []),
            **({"cell_surge": {str(c): f["surge_step"] for c, f in sorted(ctx["cell_forecast"].items())
                               if f["surge_step"] is not None},
                "forecast_confident": next(iter(ctx["cell_forecast"].values()), {}).get("confident"),
                "forecast_error": next(iter(ctx["cell_forecast"].values()), {}).get("error")}
               if ctx.get("cell_forecast") else {}),
            "interference_blocked": out.blocked.get("blk.load_shift", []),
            "interference_joint_blocked": sorted(out.together.get("set.load_shift", {})),
            "throughput_blocked":   "guard.throughput" in out.guards,
            "sleep_candidates":     sleep_candidates,
            "wake_candidates":      wake_candidates,
            "surge_imminent":       forecast_data.get("surge_imminent", False),
            "surge_step":           forecast_data.get("surge_step"),
            "pricing_tier":         pricing_data.get("current_tier", ""),
            "pricing_price":        pricing_data.get("current_price_per_kwh", None),
            **({"role_blocked": role_blocked, "required_wake": required_wake} if bindings else {}),
            **({"ops_held": sorted(shaped.held), "ops_forced_wake": sorted(shaped.forced_wake),
                "ops_wake_deferred": shaped.wake_deferred} if shaped else {}),
            "rule_hits":            hits,
            **({"exceptions": sorted(exceptions)} if params.get("agentic") else {}),
            # rules that could not be checked for want of data (the backend does not measure the input)
            **({"rule_skipped": {**out.skipped, **(lever_out.skipped if lever_out else {})}}
               if out.skipped or (lever_out and lever_out.skipped) else {}),
            # the capacity levers: {cell: option key} the solver picked, and the cells reduced now
            **({"lever_plan": {str(c): ch.option.key for c, ch in sorted(lever_plan.items())},
                "lever_reduced": {str(c): o.key for c, o in sorted(lever_out.current.items())
                                  if o.capacity < 1.0}} if lever_out is not None else {}),
        }

        lines += guidance_lines(spec, out, state, params, sleep=sleep_candidates, wake=wake_candidates,
                                required=required_wake, shaped=shaped)
        if params.get("agentic") and exceptions:
            lines[-1:-1] = ["### Exceptions", *(f"  {rid}: {say}" for rid, say in exceptions.items()), ""]
        if lever_out is not None:
            lines[-1:-1] = lever_lines(spec, lever_out, lever_plan, state, params)

    return ctx, "\n".join(lines)
