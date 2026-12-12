"""
Capacity levers (plan step 5): rf_channels and bandwidth from
policies/energy/levers.yaml, the options they combine into, and their power.

    opts = options(spec)                       # every combination, full first
    o = option_of(spec, {"rf_channels": "2T"}) # the others at full
    o.capacity, o.saving_w                     # 0.7, 40.0

An option is one state per capacity lever. Its capacity is the product of the
states' capacity factors (the share of the full carrier's DL capacity it
keeps), its saving the sum of their idle-power savings: an ASSUMPTION that
the levers act on separate parts of the radio (TX chains, bandwidth).
carrier_sleep is not a capacity lever: it switches the carrier off.
symbol_shutdown is only counted (symbol_saving_w).

Role in the harness: the rules' capacity_levers section evaluates each cell's
options (agent/energy_policy/rules.py), the solver picks one
(agent/energy_policy/solver.py), the menu checks the Planner's choice
(actions.Menu), the backends apply its capacity, and the ops layer counts its
kWh (agent/ops.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Any

from agent.energy_policy.spec import Spec


@dataclass(frozen=True)
class LeverState:
    """One state of a capacity lever (e.g. rf_channels 2T): the share of capacity it keeps, the watts it saves
    against full, the energy one switch to it costs, and its doc.
    """
    name: str
    capacity: float
    saving_w: float
    switch_kwh: float
    doc: str = ""


@dataclass(frozen=True)
class CapacityLever:
    """A capacity lever of levers.yaml (rf_channels, bandwidth): its full state, its states, and how each
    state is applied on the network (apply).
    """
    name: str
    full: str
    states: dict[str, LeverState]
    apply: dict[str, str]
    doc: str = ""


@dataclass(frozen=True)
class Option:
    """One state per capacity lever."""
    states: tuple[tuple[str, str], ...]      # ((lever, state), ...) in levers.yaml order
    capacity: float
    saving_w: float

    def state(self, lever: str) -> str:
        """This option's state of one lever."""
        return dict(self.states)[lever]

    @property
    def key(self) -> str:
        """"2T/60MHz": the states, in levers.yaml order."""
        return "/".join(s for _, s in self.states)

    def as_dict(self) -> dict[str, Any]:
        """The option as logged and shown to the Planner agent: each lever's state, the capacity kept and the
        watts saved.
        """
        return {**dict(self.states), "capacity": self.capacity, "saving_w": self.saving_w}


def capacity_levers(spec: Spec) -> dict[str, CapacityLever]:
    """The levers with states other than carrier_sleep, in file order."""
    out = {}
    for name, lv in spec.levers.items():
        if name == "carrier_sleep" or lv.get("accounted"):
            continue
        states = {s: LeverState(s, float(d["capacity"]), float(d["saving_w"]), float(d.get("switch_kwh", 0.0)),
                                " ".join(str(d.get("doc", "")).split()))
                  for s, d in lv["states"].items()}
        out[name] = CapacityLever(name, str(lv["full"]), states, dict(lv.get("apply") or {}),
                                  " ".join(str(lv.get("doc", "")).split()))
    return out


def option_of(spec: Spec, states: dict[str, str]) -> Option:
    """The option with these states; a lever not named is at its full state."""
    lv = capacity_levers(spec)
    chosen = tuple((n, states.get(n, l.full)) for n, l in lv.items())
    cap, save = 1.0, 0.0
    for n, s in chosen:
        st = lv[n].states[s]
        cap *= st.capacity
        save += st.saving_w
    return Option(chosen, round(cap, 4), round(save, 2))


def options(spec: Spec) -> list[Option]:
    """Every combination of the capacity levers' states, the full option first."""
    lv = capacity_levers(spec)
    combos = product(*[list(l.states) for l in lv.values()])
    out = [option_of(spec, dict(zip(lv, c))) for c in combos]
    return sorted(out, key=lambda o: (o.capacity < 1.0, -o.capacity, o.key))


def full_option(spec: Spec) -> Option:
    """Every capacity lever at its full state: what a restore returns a cell to."""
    return option_of(spec, {})


def lever_states(spec: Spec) -> dict[str, tuple[str, ...]]:
    """The states an action may ask for, per lever: carrier_sleep's sleep / awake, then the capacity levers'."""
    return {"carrier_sleep": ("sleep", "awake"), **{n: tuple(l.states) for n, l in capacity_levers(spec).items()}}


def switch_kwh(spec: Spec, lever: str, state: str) -> float:
    """The energy one change to this state costs."""
    return capacity_levers(spec)[lever].states[state].switch_kwh


def symbol_saving_w(spec: Spec, prb_pct: float) -> float:
    """What symbol shutdown saves in an awake N1 cell at this PRB load (0 without the lever)."""
    lv = spec.levers.get("symbol_shutdown")
    if not lv:
        return 0.0
    return float(lv["saving_w"]) * max(0.0, 1.0 - min(100.0, prb_pct) / 100.0)
