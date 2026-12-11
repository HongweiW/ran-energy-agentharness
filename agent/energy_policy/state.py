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
from typing import Any

from agent.energy_policy.expr import Unavailable
from agent.energy_policy.spec import Spec

# The inputs this module computes (inputs.yaml must declare exactly these)
COMPUTED = frozenset({
    "cell.asleep", "n1.prb", "n12.prb", "cell.fault_active", "cell.load_shift_safe", "cell.must_be_on_air",
    "net.surge_imminent", "net.surge_step", "net.pricing_tier", "net.peak_pricing",
    "net.throughput_mbps", "net.intent_mbps",
})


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

    def get(self, cell: int | None, name: str) -> Any:
        src = self.net if name.startswith("net.") else self.cells.get(cell, {})
        if name not in src:
            raise Unavailable(name)
        return src[name]


def build_state(spec: Spec, *, cell_ids: list[int], utilization: dict[int, float], sleeping: list[int] | None,
                n12_prb: dict[int, float] | None, enabled_tools, tool_data: dict[str, Any],
                role_blocked: dict[str, list[int]] | None, throughput_mbps: float | None,
                intent_mbps: float | None) -> State:
    """The step's inputs. tool_data holds the answers of the enabled tools under
    their names (alarm_fault, interference, traffic_forecast, energy_pricing),
    as agent/context.assemble stores them in its context dict. role_blocked is
    None when the run has no certified datasets, else {dataset: active cells}."""
    asleep = set(sleeping or [])
    on = set(enabled_tools or ())
    missing = {n: d["missing"] for n, d in spec.inputs.items() if "missing" in d}

    def put(d: dict, name: str, value: Any, available: bool) -> None:
        if available:
            d[name] = value
        elif name in missing:
            d[name] = missing[name]

    faults = tool_data.get("alarm_fault") or {}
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
    return State(list(cell_ids), cells, net, dict(utilization), asleep, n12_prb,
                 {k: list(v) for k, v in (role_blocked or {}).items()}, "interference" in on)
