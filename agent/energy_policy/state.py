"""
The decision inputs at one step: what policies/energy/inputs.yaml declares,
computed from the step's measurement, the tools' answers and the certified
datasets.

    state = build_state(spec, cell_ids=..., utilization=..., sleeping=..., ...)
    state.get(cell, "n1.prb")      # raises Unavailable when the input has no value

Each input in inputs.yaml has a computation here (COMPUTED), and `check`
refuses a mismatch either way. An input whose source is off (its tool is
disabled, no certified dataset, no measurement) takes the declared
`missing` value, or is unavailable: a rule reading it then does not fire.

Role in the harness: agent/context.assemble calls the tools, then builds the
state here and hands it to agent/energy_policy/rules.evaluate.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from agent.energy_policy.expr import Unavailable
from agent.energy_policy.spec import Spec

# The inputs this module computes (inputs.yaml must declare exactly these)
COMPUTED = frozenset({
    "cell.asleep", "n1.prb", "n12.prb", "cell.fault_active", "cell.load_shift_safe", "cell.must_be_on_air",
    "net.surge_imminent", "net.surge_step", "net.pricing_tier", "net.peak_pricing",
    "net.throughput_mbps", "net.intent_mbps",
    # users, uplink and the weakest users (plan step 4): from the measurement when the backend reports them
    "n1.ues", "n12.ues", "n1.ul_prb", "n12.ul_prb", "cell.p5_mbps",
    # the sector's services and terminals: the synthetic service-mix dataset (tools/service_mix.py)
    "cell.voice_ues", "cell.priority_ues", "cell.urllc_ues", "cell.n1_only_share", "cell.co_coverage",
    # capacity levers (plan step 5): the cell's capacity now, from the measurement; the option being
    # checked, filled in per option by rules.evaluate_levers
    "n1.capacity", "opt.capacity", "opt.saving_w",
    # per-cell forecast and policy (plan step 6): the cell's own forecast, the sector's users' throughput
    "cell.surge_imminent", "cell.surge_step", "cell.throughput_mbps", "net.sector_median_mbps",
    # the exceptions (plan step 7): the harness's record of the run so far, and alarms on sleeping cells
    "net.rollbacks", "net.repeat_rollbacks", "net.precheck_rejected", "net.forecast_confident",
    "net.faults_on_sleeping", "net.new_faults_on_sleeping",
    # freshness (plan step 10): how old the alarm feed and each sector's measurement are
    "net.alarm_age_s", "cell.pm_age_s",
    # memory across days (plan step 11): the sector's past days, from the store (agent/memory.py)
    "cell.past_rollbacks", "cell.past_late_wakes", "cell.past_twin_err",
})
MAJOR_ALARMS = frozenset({"high", "critical"})     # severities that need a person on a sleeping cell


def alarmed_asleep(faults: dict, asleep) -> set[int]:
    """Sleeping cells with an active major alarm (net.new_faults_on_sleeping, the exception x.alarm_asleep)."""
    return {c for c in asleep if (faults.get(c) or {}).get("active")
            and str((faults.get(c) or {}).get("severity", "")).lower() in MAJOR_ALARMS}


# the harness's record (agent/harness.py) -> input
HARNESS_INPUTS = {"rollbacks": "net.rollbacks", "repeat_rollbacks": "net.repeat_rollbacks",
                  "precheck_rejected": "net.precheck_rejected", "forecast_confident": "net.forecast_confident"}

# per_site KPI key (experiments/common._compute_kpis) -> input
KPI_INPUTS = {"n1_ues": "n1.ues", "n12_ues": "n12.ues", "n1_ul_prb": "n1.ul_prb", "n12_ul_prb": "n12.ul_prb",
              "p5_qos": "cell.p5_mbps", "n1_capacity": "n1.capacity"}
# service-mix column -> input; the user counts are capped at the N1 cell's measured users
SERVICE_COUNTS = {"voice_ues": "cell.voice_ues", "priority_ues": "cell.priority_ues", "urllc_ues": "cell.urllc_ues"}
SERVICE_SHARES = {"n1_only_share": "cell.n1_only_share", "co_coverage": "cell.co_coverage"}


@dataclass
class State:
    """The inputs of one step. cells: {cell_id: {input: value}}; net: {input: value}.
    A name absent from the dicts is unavailable."""
    cell_ids: list[int]
    cells: dict[int, dict[str, Any]]
    net: dict[str, Any]
    # the raw maps the set checks need (tools/interference.joint_check)
    utilization: dict[int, float] = field(default_factory=dict)
    sleeping: set[int] = field(default_factory=set)
    n12_prb: dict[int, float] | None = None
    role_blocked: dict[str, list[int]] = field(default_factory=dict)
    load_shift_on: bool = False
    # each cell's capacity-lever states now ({cell: {lever: state}}; a lever not named is at full)
    levers: dict[int, dict[str, str]] = field(default_factory=dict)
    # each cell's sector name (per_site key), for the overrides (plan step 6); {} when unknown
    names: dict[int, str] = field(default_factory=dict)
    hour: float | None = None       # the step's local hour, for overrides with hours

    def get(self, cell: int | None, name: str) -> Any:
        """The value of an input for a cell (net.* inputs are network-wide), or raise Unavailable when the
        step has no value for it, so rules that read it do not fire.
        """
        src = self.net if name.startswith("net.") else self.cells.get(cell, {})
        if name not in src:
            raise Unavailable(name)
        return src[name]


def full_carrier_load(utilization: dict[int, float], kpi_cells: dict[int, dict] | None) -> dict[int, float]:
    """The measured N1 PRB % per cell as a share of the full carrier: a cell whose capacity a lever cut
    (per_site n1_capacity < 1) carries measured × n1_capacity. Unchanged without capacity levers."""
    if not kpi_cells or not any((k or {}).get("n1_capacity") for k in kpi_cells.values()):
        return utilization
    return {c: round(u * float((kpi_cells.get(c) or {}).get("n1_capacity") or 1.0), 2) for c, u in utilization.items()}


def pm_age(k: dict) -> float:
    """The age of a sector's measurement (plan step 10): the older of its coverage cell's and, while awake, its
    capacity cell's newest report. A cell that should report and did not counts as infinitely old (null in
    the log), never as an idle cell: a silent cell reads 0 % PRB and would look like the best one to sleep."""
    ages = [k.get("n12_pm_age_s", 0.0)] + ([] if k.get("n1_sleeping") else [k.get("n1_pm_age_s", 0.0)])
    return max(math.inf if a is None else float(a) for a in ages)


def build_state(spec: Spec, *, cell_ids: list[int], utilization: dict[int, float], sleeping: list[int] | None,
                n12_prb: dict[int, float] | None, enabled_tools, tool_data: dict[str, Any],
                role_blocked: dict[str, list[int]] | None, throughput_mbps: float | None,
                intent_mbps: float | None, kpi_cells: dict[int, dict] | None = None,
                names: dict[int, str] | None = None, harness: dict | None = None, hour: float | None = None,
                service: dict[int, dict] | None = None, memory: dict | None = None,
                memory_window_h: float = 1.0) -> State:
    """The step's inputs. tool_data holds the answers of the enabled tools under
    their names (alarm_fault, interference, traffic_forecast, energy_pricing),
    as agent/context.assemble stores them in its context dict. role_blocked is
    None when the run has no certified datasets, else {dataset: active cells}.
    kpi_cells is the measurement per cell ({cell: per_site entry}): an input
    its backend does not report (no n1_ues key ...) is unavailable. service
    is the service-mix row per cell, None when the run does not read it. memory is the
    record the run read from the memory store when it started (agent/memory.Memory.record,
    plan step 11), None without a store; the rollbacks count within memory_window_h of hour."""
    from agent.memory import near      # here: `python -m agent.memory` imports the package first
    asleep = set(sleeping or [])
    on = set(enabled_tools or ())
    missing = {n: d["missing"] for n, d in spec.inputs.items() if "missing" in d}

    def put(d: dict, name: str, value: Any, available: bool) -> None:
        """Store an input's value when its source gave one; otherwise store the input's declared `missing`
        value, if inputs.yaml gives one, and leave it unavailable if not.
        """
        if available:
            d[name] = value
        elif name in missing:
            d[name] = missing[name]

    faults = tool_data.get("alarm_fault") or {}
    cell_fc = (tool_data.get("cell_forecast") or {}) if "traffic_forecast" in on else {}
    shift = tool_data.get("interference") or {}
    must = {c for cells in (role_blocked or {}).values() for c in cells}
    cells: dict[int, dict[str, Any]] = {}
    for c in cell_ids:
        d: dict[str, Any] = {"cell.asleep": c in asleep}
        put(d, "n1.prb", utilization.get(c), c in utilization)
        put(d, "n12.prb", (n12_prb or {}).get(c), n12_prb is not None and c in n12_prb)
        put(d, "cell.fault_active", bool((faults.get(c) or {}).get("active")), "alarm_fault" in on)
        put(d, "cell.load_shift_safe", (shift.get(c) or {}).get("safe", True),
            "interference" in on and c in shift)
        put(d, "cell.must_be_on_air", c in must, role_blocked is not None)
        k = (kpi_cells or {}).get(c) or {}
        for key, name in KPI_INPUTS.items():
            put(d, name, k.get(key), k.get(key) is not None)
        put(d, "cell.throughput_mbps", k.get("avg_qos"), bool(k.get("ue_reports")))
        put(d, "cell.pm_age_s", pm_age(k), "n12_pm_age_s" in k or "n1_pm_age_s" in k)
        name = (names or {}).get(c)
        past = ((memory or {}).get("sectors") or {}).get(name) or {} if name else {}
        known = memory is not None and name is not None
        put(d, "cell.past_rollbacks", near(past.get("rollbacks") or [], hour or 0.0, memory_window_h),
            known and hour is not None)
        put(d, "cell.past_late_wakes", len(past.get("late_wakes") or []), known)
        put(d, "cell.past_twin_err", past.get("twin_err"), known and past.get("twin_err") is not None)
        cf = cell_fc.get(c)
        put(d, "cell.surge_imminent", bool(cf and cf.get("surge_step") is not None), cf is not None)
        put(d, "cell.surge_step", (cf or {}).get("surge_step"), cf is not None)
        row = (service or {}).get(c)
        for key, name in SERVICE_COUNTS.items():
            v = None if row is None else int(row[key])
            if v is not None and "n1.ues" in d:
                v = min(v, int(round(d["n1.ues"])))
            put(d, name, v, v is not None)
        for key, name in SERVICE_SHARES.items():
            put(d, name, None if row is None else float(row[key]), row is not None)
        cells[c] = d

    net: dict[str, Any] = {}
    fc = tool_data.get("traffic_forecast") or {}
    put(net, "net.surge_imminent", bool(fc.get("surge_imminent", False)), "traffic_forecast" in on)
    put(net, "net.surge_step", fc.get("surge_step"), "traffic_forecast" in on)
    pr = tool_data.get("energy_pricing") or {}
    put(net, "net.pricing_tier", pr.get("current_tier", ""), "energy_pricing" in on)
    put(net, "net.peak_pricing", pr.get("current_tier", "") == "peak", "energy_pricing" in on)
    put(net, "net.throughput_mbps", throughput_mbps, throughput_mbps is not None)
    put(net, "net.intent_mbps", intent_mbps, intent_mbps is not None)
    sectors = sorted(float(k["avg_qos"]) for k in (kpi_cells or {}).values() if k and k.get("ue_reports"))
    median = (sectors[len(sectors) // 2] if len(sectors) % 2 else
              (sectors[len(sectors) // 2 - 1] + sectors[len(sectors) // 2]) / 2) if sectors else throughput_mbps
    put(net, "net.sector_median_mbps", median, median is not None)
    for key, name in HARNESS_INPUTS.items():
        put(net, name, (harness or {}).get(key), (harness or {}).get(key) is not None)
    put(net, "net.alarm_age_s", tool_data.get("alarm_age_s", 0.0), "alarm_fault" in on)
    put(net, "net.faults_on_sleeping", sum(1 for c in asleep if (faults.get(c) or {}).get("active")),
        "alarm_fault" in on)
    before = (harness or {}).get("alarms_asleep")
    put(net, "net.new_faults_on_sleeping", len(alarmed_asleep(faults, asleep) - set(before or ())),
        "alarm_fault" in on and before is not None)
    levers = {c: dict(k["n1_levers"]) for c, k in (kpi_cells or {}).items() if k and k.get("n1_levers")}
    return State(list(cell_ids), cells, net, dict(utilization), asleep, n12_prb,
                 {k: list(v) for k, v in (role_blocked or {}).items()}, "interference" in on, levers,
                 dict(names or {}), hour)
