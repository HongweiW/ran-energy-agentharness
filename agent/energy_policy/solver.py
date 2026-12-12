"""
The lever solver (plan step 5): one capacity option per awake cell, from
what the capacity_levers rules allow (rules.evaluate_levers).

    plan = solve(lever_outcome, params, skip={cells asleep or about to sleep})
    plan[3]  -> Change(cell=3, option=Option(2T/100MHz), reason=..., rule_ids=[...])

Per cell, in this order:
  1. a restore rule holds: back to full capacity (rule ids: the restore rules);
  2. the cell is asleep, a sleep candidate, or blocked: no change (a sleep
     candidate saves more asleep, the Planner decides that);
  3. the allowed option that saves most, if it saves at least
     $lever_min_gain_w more than the cell's option now;
  4. else no change. A reduced cell whose own option is no longer allowed
     (its load is between $lever_load_max and $lever_restore_prb) keeps it:
     the hysteresis band.

Greedy per cell is exact here: the options of one cell do not change what
another cell may take (the headroom rule reads the cell's own load). A
network-wide budget would make this a knapsack; there is none yet.

The plan is guidance: the Planner may take it, take part of it, or choose
other allowed options (planner.v3); actions.Menu rejects an option the rules
do not allow. With the Planner stand-in (no answer) the harness applies it.

Role in the harness: the capacity-lever half of the solver. agent/context.assemble calls solve() each step
after the sleep and wake lists are fixed; the plan goes into the Planner's guidance ("Capacity levers"), into
the Planner agent's get_options tool as the solver's pick, and is applied as is on solver steps (no exception
rule holds).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from agent.energy_policy.levers import Option
from agent.energy_policy.rules import LeverOutcome


@dataclass(frozen=True)
class Change:
    """One cell's lever change this step: the option it moves to, the option it has now, the reason shown to
    the Planner and the NOC, and the rule ids that allowed it.
    """
    cell: int
    option: Option
    before: Option
    reason: str
    rule_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def restores(self) -> bool:
        """True when the change gives capacity back (a restore), not takes it away."""
        return self.option.capacity > self.before.capacity

    def actions(self) -> list[dict]:
        """One action per lever whose state changes, in the form of actions.py."""
        before = dict(self.before.states)
        return [{"action": "set", "cell_id": self.cell, "lever": lv, "state": st, "reason": self.reason,
                 "rule_ids": list(self.rule_ids), "source": "harness"}
                for lv, st in self.option.states if before[lv] != st]


def solve(out: LeverOutcome, params: dict[str, Any], skip: Iterable[int] = ()) -> dict[int, Change]:
    """The changes this step, {cell: Change}. skip: cells asleep or among the sleep candidates."""
    skip, gain = set(skip), float(params.get("lever_min_gain_w", 0.0))
    plan: dict[int, Change] = {}
    restores = out.restore_cells()
    for c, now in sorted(out.current.items()):
        if c in restores and now.capacity < 1.0:
            plan[c] = Change(c, out.full, now, "restore: " + ", ".join(restores[c]), tuple(restores[c]))
            continue
        if c in skip or not out.allowed.get(c):
            continue
        best = max(out.allowed[c], key=lambda o: (o.saving_w, o.capacity))
        if best.saving_w - now.saving_w >= gain and best.key != now.key:
            plan[c] = Change(c, best, now,
                             f"capacity {best.key}: saves {best.saving_w:g} W, keeps {best.capacity:.0%}",
                             out.allow_rules)
    return plan
