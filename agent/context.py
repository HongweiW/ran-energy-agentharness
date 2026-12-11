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
here in code, so a small Planner model only has to copy a list.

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
from tools.interference       import query as interference_query
from tools.interference       import joint_check as interference_joint_check
from tools.energy_pricing     import query as energy_pricing_query
from agent.policy             import DEFAULT_POLICY, Policy
from agent.roles              import blocked_cells

# The tool names accepted by --tools, enabled_tools and the catalog's "tool"
# field (agent/catalog.TOOL_SOURCES). Discovery can only enable names in here.
ALL_TOOLS = frozenset([
    "historical_kpi",
    "traffic_forecast",
    "alarm_fault",
    "interference",
    "energy_pricing",
])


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

    policy supplies the numeric thresholds (agent/policy.py); None uses the
    defaults.

    ops (an agent/ops.OpsLayer, optional) shapes the guidance: it holds back
    sleep candidates (hysteresis, dwell, quarantine, rate limit, energy),
    staggers the surge wakes, picks each sleep's depth and adds forced wakes
    (rollbacks, finished deep warm-ups) as ctx["ops_forced_wake"].
    n12_prb ({cell_id: coverage cell PRB %}) orders the staggered wakes and
    lets the load-shift model check each sleeping cell's coverage cell.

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
        data = alarm_fault_query(timestamp=timestamp)
        ctx["alarm_fault"] = data
        active = {cid: v for cid, v in data.items() if v["active"]}
        lines.append("**Active faults (DO NOT sleep these cells):**")
        if active:
            for cid, v in active.items():
                lines.append(f"  Cell {cid}: {v['fault_type']} (severity={v['severity']})")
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
    must_be_awake = {cid for cells in role_blocked.values() for cid in cells}

    # Pre-computed decision summary — collapses all signal reasoning so the
    # Planner can act without multi-step inference across all tool blocks.
    if enabled_tools or bindings:
        blocked: set[int] = set(must_be_awake)

        # Fault-blocked cells
        fault_data = ctx.get("alarm_fault", {})
        fault_blocked = {cid for cid, v in fault_data.items() if v.get("active")}
        blocked |= fault_blocked

        # Forecast-blocked: block all new sleeps when a traffic surge is imminent.
        # A surge is ue_ratio ≥ policy.surge_ratio × current (default 1.5×:
        # Afternoon→Evening_1, Night→Early).
        forecast_data    = ctx.get("traffic_forecast", {})
        surge_imminent   = forecast_data.get("surge_imminent", False)
        surge_step       = forecast_data.get("surge_step")
        forecast_blocked = set(cell_ids) if surge_imminent else set()
        blocked         |= forecast_blocked

        # Interference-blocked cells (OVERLOAD RISK)
        interference_blocked = {
            cid for cid, result in ctx.get("interference", {}).items()
            if not result.get("safe", True)
        }
        blocked |= interference_blocked

        # Only cells whose current N1_PRB is genuinely low are sleep candidates.
        # Tool signals (fault, forecast, interference) can only further restrict
        # this set — not expand it. Without a PRB gate, cold cells appear as
        # candidates even during peak traffic, causing the Planner to propose
        # sleeps that degrade QoS.
        # Widen the PRB gate during peak pricing so candidates exist for Step 2.5.
        # During peak (expensive electricity), cells up to 25% PRB are worth sleeping.
        # Shoulder and off_peak keep the conservative 12% gate.
        pricing_tier = (ctx.get("energy_pricing") or {}).get("current_tier", "")
        _PRB_SLEEP_THRESHOLD = (
            policy.prb_sleep_threshold_peak if pricing_tier == "peak" else policy.prb_sleep_threshold
        )
        _sleeping_set = set(sleeping_cell_ids or [])

        # Throughput guard: if aggregate network throughput is already near or
        # below intent, block all new sleeps regardless of per-cell PRB.
        # During overloaded periods, low-PRB cells are an artefact of UEs shedding
        # to neighbors — sleeping them makes congestion worse, causing the
        # planner/validator oscillation seen during Evening Peak.
        _THROUGHPUT_HEADROOM = policy.throughput_headroom  # default 1.1: 10% above intent
        throughput_blocked = (
            current_throughput_mbps is not None
            and intent_mbps is not None
            and current_throughput_mbps < intent_mbps * _THROUGHPUT_HEADROOM
        )

        sleep_candidates = [] if throughput_blocked else sorted(
            cid for cid in cell_ids
            if cid not in blocked
            and cid not in _sleeping_set
            and current_utilization.get(cid, 100.0) < _PRB_SLEEP_THRESHOLD
        )

        # Combined load shift: each candidate passed the check alone, but load
        # from several sleeping cells onto one neighbour adds up. Keep them
        # lowest PRB first while the whole set (plus the cells already asleep)
        # stays safe; the harness checks the Planner's actual sleeps the same way.
        joint_blocked: dict[int, str] = {}
        if "interference" in ctx and len(sleep_candidates) > 1:
            kept, joint_blocked = interference_joint_check(
                sorted(sleep_candidates, key=lambda c: (current_utilization.get(c, 0.0), c)),
                current_utilization, policy.overload_threshold_pct,
                already_sleeping=_sleeping_set, coverage_prb=n12_prb,
                coverage_ratio=policy.coverage_capacity_ratio)
            sleep_candidates = sorted(kept)
        ctx["sleep_candidates"] = sleep_candidates

        # Proactive wake candidates: sleeping cells that should wake before a surge.
        wake_candidates: list[int] = []
        if surge_imminent and sleeping_cell_ids:
            wake_candidates = sorted(sleeping_cell_ids)

        # Operations layer (agent/ops.py): what may happen this step
        shaped = None
        if ops is not None:
            shaped = ops.shape(cell_ids=cell_ids, raw_sleep=sleep_candidates, raw_wake=wake_candidates,
                               surge_step=surge_step, utilization=current_utilization,
                               sleeping=_sleeping_set, surge_ratio=policy.surge_ratio, n12_prb=n12_prb)
            sleep_candidates = shaped.sleep
            wake_candidates = shaped.wake
            ctx["sleep_candidates"] = sleep_candidates
            ctx["ops_forced_wake"] = shaped.forced_wake
        ctx["wake_candidates"] = wake_candidates

        # Required wakes: sleeping cells a certified blocker says must be on air
        required_wake = sorted(must_be_awake & _sleeping_set)
        ctx["required_wake"] = required_wake

        # Structured per-tool blocking breakdown — serialized to JSONL so the
        # analysis notebook can show which signal drove each decision.
        pricing_data = ctx.get("energy_pricing", {})
        ctx["tool_blocks"] = {
            "fault_blocked":        sorted(fault_blocked),
            "forecast_blocked":     sorted(forecast_blocked),
            "interference_blocked": sorted(interference_blocked),
            "interference_joint_blocked": sorted(joint_blocked),
            "throughput_blocked":   throughput_blocked,
            "sleep_candidates":     sleep_candidates,
            "wake_candidates":      wake_candidates,
            "surge_imminent":       surge_imminent,
            "surge_step":           surge_step,
            "pricing_tier":         pricing_data.get("current_tier", ""),
            "pricing_price":        pricing_data.get("current_price_per_kwh", None),
            **({"role_blocked": role_blocked, "required_wake": required_wake} if bindings else {}),
            **({"ops_held": sorted(shaped.held), "ops_forced_wake": sorted(shaped.forced_wake),
                "ops_wake_deferred": shaped.wake_deferred} if shaped else {}),
        }

        lines.append("### Pre-computed Action Guidance")
        sources = [("fault", fault_blocked), ("surge forecast", forecast_blocked),
                   ("load shift", interference_blocked), ("combined load shift", joint_blocked),
                   *role_blocked.items()]
        by_source = "; ".join(f"{name}: {sorted(cells)}" for name, cells in sources if cells)
        lines.append(f"Blocked cells: {sorted(blocked | set(joint_blocked))}"
                     + (f" ({by_source})" if by_source else ""))
        for cid, why in sorted(joint_blocked.items()):
            lines.append(f"  Cell {cid} held back by the combined load shift: {why}")
        if throughput_blocked:
            lines.append(
                f"⚠ THROUGHPUT GUARD: current tp={current_throughput_mbps:.2f} Mbps "
                f"< intent×{_THROUGHPUT_HEADROOM:g} ({intent_mbps * _THROUGHPUT_HEADROOM:.2f} Mbps) — "
                f"all sleep candidates suppressed; focus on waking cells or holding state."
            )
        lines.append(f"SLEEP these cells (Awake, N1_PRB < {_PRB_SLEEP_THRESHOLD:.0f}%{', peak pricing' if pricing_tier == 'peak' else ''}, all tool signals clear): {sleep_candidates}")
        if wake_candidates:
            lines.append(
                f"WAKE these cells (Sleeping, surge in t+{surge_step}): {wake_candidates}"
            )
        if required_wake:
            lines.append(f"WAKE these cells (Sleeping, must be on air): {required_wake}")
        if shaped:
            lines += shaped.lines()
        lines.append("")

    return ctx, "\n".join(lines)
