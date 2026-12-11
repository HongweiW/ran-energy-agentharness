"""
Evaluate the carrier_sleep rules of policies/energy/rules.yaml for one step.

    out = evaluate(spec, state, params)
    out.candidates        the sleep candidates, before the ops stages
    out.planned_wake      wakes the change-control stage may spread out
    out.required_wake     wakes that go now
    out.rule_hits()       {rule id: cells}, logged as tool_blocks.rule_hits

The order is the file's: enter and block rules per cell, then the network
guards, then the candidates as a set (together), then the exit rules. A
rule that reads an unavailable input (its tool is off, or the backend does
not measure it) does not fire: a block or exit rule then does nothing, and
an enter rule does not hold the cell out unless it says `if_missing: hold`.
Such a rule is listed in out.skipped, which is logged, when the input is one
the measurement or a dataset should give (source kpi or dataset:<d>); a
rule whose tool or catalog the run switched off is not listed. A rule in a group
whose switch is off ($user_aware ...) is not evaluated at all
(Spec.active).

Role in the harness: agent/context.assemble builds the state
(agent/energy_policy/state.py), calls evaluate, hands the candidates and
wakes to the ops layer (agent/ops.py), and renders the result with
agent/energy_policy/render.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.energy_policy.expr import Env, Unavailable
from agent.energy_policy.spec import Rule, Spec
from agent.energy_policy.state import State
from tools.interference import joint_check as interference_joint_check


@dataclass
class Outcome:
    candidates: list[int]
    not_met: dict[str, list[int]]          # enter rule -> cells it held out
    blocked: dict[str, list[int]]          # block rule -> cells it blocked (any state)
    guards: list[str]                      # network guards that held
    together: dict[str, dict[int, str]]    # set check -> {cell: why it was dropped}
    exits: dict[str, list[int]]            # exit rule -> sleeping cells it wakes
    planned_wake: list[int]
    required_wake: list[int]
    values: dict[str, Any] = field(default_factory=dict)   # derived values, for the says
    skipped: dict[str, list[int]] = field(default_factory=dict)   # rule -> cells it could not check (no data)

    def rule_hits(self) -> dict[str, Any]:
        """{rule id: cells} for every rule that acted this step; a guard maps to true."""
        hits: dict[str, Any] = {}
        for group in (self.not_met, self.blocked, self.exits):
            hits.update({k: v for k, v in group.items() if v})
        hits.update({g: True for g in self.guards})
        hits.update({k: sorted(v) for k, v in self.together.items() if v})
        return hits


def env_for(spec: Spec, state: State, params: dict[str, Any], cell: int | None = None,
            cache: dict | None = None) -> Env:
    """Name resolution for one cell (cell=None: network-wide names only)."""
    cache = {} if cache is None else cache

    def derived(name: str) -> Any:
        if name not in cache:
            try:
                cache[name] = spec.derived[name].eval(env_for(spec, state, params, None, cache))
            except Unavailable as e:
                cache[name] = e
        if isinstance(cache[name], Unavailable):
            raise cache[name]
        return cache[name]
    return Env(input=lambda n: state.get(cell, n), param=lambda n: params[n], derived=derived)


def _holds(rule: Rule, env: Env) -> bool | None:
    """True / False, or None when the rule reads an unavailable input."""
    return _check(rule, env)[0]


def _check(rule: Rule, env: Env) -> tuple[bool | None, str]:
    """(_holds, the unavailable input's name or "")."""
    try:
        return bool(rule.expr.eval(env)), ""
    except Unavailable as e:
        return None, str(e.args[0]) if e.args else ""


def evaluate(spec: Spec, state: State, params: dict[str, Any]) -> Outcome:
    spec = spec.active(params)
    cache: dict = {}
    skipped: dict[str, list[int]] = {}

    def holds(rule: Rule, env: Env, cell: int | None) -> bool | None:
        h, missing = _check(rule, env)
        src = str(spec.inputs.get(missing, {}).get("source", ""))
        if h is None and (src == "kpi" or src.startswith("dataset:")):
            skipped.setdefault(rule.id, []).append(-1 if cell is None else cell)
        return h

    envs = {c: env_for(spec, state, params, c, cache) for c in state.cell_ids}
    net_env = env_for(spec, state, params, None, cache)

    not_met = {r.id: [] for r in spec.enter}
    blocked = {r.id: [] for r in spec.block}
    eligible = []
    for c in state.cell_ids:
        ok = True
        for r in spec.enter:
            h = holds(r, envs[c], c)
            if h is False or (h is None and r.if_missing == "hold"):
                not_met[r.id].append(c)
                ok = False
        for r in spec.block:
            if holds(r, envs[c], c):
                blocked[r.id].append(c)
                ok = False
        if ok:
            eligible.append(c)

    guards = [r.id for r in spec.guards if holds(r, net_env, None)]
    candidates = [] if guards else sorted(eligible)

    together: dict[str, dict[int, str]] = {}
    for t in spec.together:
        dropped: dict[int, str] = {}
        if t.check == "load_shift" and state.load_shift_on and len(candidates) > 1:
            kept, dropped = interference_joint_check(
                sorted(candidates, key=lambda c: (state.utilization.get(c, 0.0), c)),
                state.utilization, params["overload_threshold_pct"],
                already_sleeping=state.sleeping, coverage_prb=state.n12_prb,
                coverage_ratio=params["coverage_capacity_ratio"])
            candidates = sorted(kept)
        together[t.id] = dropped

    exits = {r.id: sorted(c for c in state.cell_ids if holds(r, envs[c], c)) for r in spec.exits}
    planned = sorted({c for r in spec.exits if r.as_ == "planned" for c in exits[r.id]})
    required = sorted({c for r in spec.exits if r.as_ == "required" for c in exits[r.id]})
    values = {}
    for name in spec.derived:
        try:
            values[name] = net_env.derived(name)
        except Unavailable:
            pass
    return Outcome(candidates, not_met, blocked, guards, together, exits, planned, required, values, skipped)
