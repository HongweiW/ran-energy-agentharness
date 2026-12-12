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

evaluate_levers() does the same for the capacity_levers section (plan step
5, switch $multi_lever): per awake cell, which reduced options of
levers.yaml the allow rules admit, which block rules hold, and whether a
restore rule sends a reduced cell back to full; agent/energy_policy/solver.py
then picks one option per cell.

Role in the harness: agent/context.assemble builds the state
(agent/energy_policy/state.py), calls evaluate, hands the candidates and
wakes to the ops layer (agent/ops.py), and renders the result with
agent/energy_policy/render.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.energy_policy.expr import Env, Unavailable
from agent.energy_policy.levers import Option, full_option, option_of, options
from agent.energy_policy.spec import Rule, Spec
from agent.energy_policy.state import State
from tools.interference import joint_check as interference_joint_check


@dataclass
class Outcome:
    """The carrier_sleep rules' result for one step: the sleep candidates and, per rule, the cells it held
    out, blocked or woke, the guards that held, the set checks' drops, the planned and required wakes, the
    derived values the says read, and the rules that had no data. agent/context.assemble turns it into the
    SLEEP and WAKE lists and logs rule_hits() and skipped.
    """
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
        """A derived value of rules.yaml, computed once per step (network-wide) and cached; an Unavailable is
        cached too and raised again on every read.
        """
        if name not in cache:
            try:
                cache[name] = spec.derived[name].eval(env_for(spec, state, params, None, cache))
            except Unavailable as e:
                cache[name] = e
        if isinstance(cache[name], Unavailable):
            raise cache[name]
        return cache[name]
    return Env(input=lambda n: state.get(cell, n), param=lambda n: params[n], derived=derived)


def cell_env(spec: Spec, state: State, params: dict[str, Any], cell: int, cache: dict) -> Env:
    """env_for one cell, with its sector's overrides (spec.cell_params): such a cell gets its own
    derived values, computed with its own parameters."""
    own = spec.cell_params(params, state.names.get(cell), state.hour) if spec.overrides else None
    return env_for(spec, state, params, cell, cache) if own is None else env_for(spec, state, own, cell, {})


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
    """Evaluate the carrier_sleep rules for one step, in the file's order: per cell the enter and block rules,
    then the network guards (any that holds empties the candidates), then the together checks on the
    candidates as a set, then the exit rules for the wakes. Returns the Outcome.
    """
    spec = spec.active(params)
    cache: dict = {}
    skipped: dict[str, list[int]] = {}

    def holds(rule: Rule, env: Env, cell: int | None) -> bool | None:
        """Whether the rule holds for a cell (None: an input is unavailable). A rule that lacked a measured or
        dataset input is recorded in skipped, so the log shows rules that could not be checked.
        """
        h, missing = _check(rule, env)
        src = str(spec.inputs.get(missing, {}).get("source", ""))
        if h is None and (src == "kpi" or src.startswith("dataset:")):
            skipped.setdefault(rule.id, []).append(-1 if cell is None else cell)
        return h

    envs = {c: cell_env(spec, state, params, c, cache) for c in state.cell_ids}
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


@dataclass
class LeverOutcome:
    """The capacity_levers rules for one step (plan step 5)."""
    current: dict[int, Option]                 # each cell's option now (full when not reduced)
    allowed: dict[int, list[Option]]           # reduced options the cell may take (empty: none)
    not_met: dict[str, list[int]]              # allow rule -> cells it holds out of every reduced option
    blocked: dict[str, list[int]]              # block rule -> cells
    restore: dict[str, list[int]]              # restore rule -> reduced cells it sends back to full
    full: Option                               # every lever at its full state
    allow_rules: tuple[str, ...] = ()          # the allow rule ids (the rule ids of a reduction)
    skipped: dict[str, list[int]] = field(default_factory=dict)

    def restore_cells(self) -> dict[int, list[str]]:
        """{cell: [restore rules]} for the reduced cells that go back to full now."""
        out: dict[int, list[str]] = {}
        for rid, cells in self.restore.items():
            for c in cells:
                out.setdefault(c, []).append(rid)
        return out

    def rule_hits(self) -> dict[str, list[int]]:
        """{rule id: cells} for every capacity-lever rule that acted this step."""
        return {k: v for group in (self.not_met, self.blocked, self.restore) for k, v in group.items() if v}


def evaluate_levers(spec: Spec, state: State, params: dict[str, Any]) -> LeverOutcome | None:
    """The capacity_levers section, or None when it is switched off ($multi_lever) or empty."""
    spec = spec.active(params)
    if not spec.cl_allow:
        return None
    cache: dict = {}
    skipped: dict[str, list[int]] = {}

    def holds(rule: Rule, env: Env, cell: int) -> bool | None:
        """As evaluate.holds, for the capacity-lever rules of one cell."""
        h, missing = _check(rule, env)
        src = str(spec.inputs.get(missing, {}).get("source", ""))
        if h is None and (src == "kpi" or src.startswith("dataset:")):
            skipped.setdefault(rule.id, []).append(cell)
        return h

    reduced = [o for o in options(spec) if o.capacity < 1.0]
    current = {c: option_of(spec, state.levers.get(c, {})) for c in state.cell_ids}
    allowed: dict[int, list[Option]] = {}
    not_met = {r.id: [] for r in spec.cl_allow}
    blocked = {r.id: [] for r in spec.cl_block}
    restore = {r.id: [] for r in spec.cl_restore}
    for c in state.cell_ids:
        env = cell_env(spec, state, params, c, cache)
        for r in spec.cl_block:
            if holds(r, env, c):
                blocked[r.id].append(c)
        for r in spec.cl_restore:
            if holds(r, env, c):
                restore[r.id].append(c)
        ok_any = {r.id: False for r in spec.cl_allow}
        cell_ok = []
        for o in reduced:
            vals = {"opt.capacity": o.capacity, "opt.saving_w": o.saving_w}
            oenv = Env(input=lambda n, v=vals, e=env: v[n] if n.startswith("opt.") else e.input(n),
                       param=env.param, derived=env.derived)
            fine = True
            for r in spec.cl_allow:
                if holds(r, oenv, c):
                    ok_any[r.id] = True
                else:
                    fine = False
            if fine:
                cell_ok.append(o)
        for rid, ok in ok_any.items():
            if not ok:
                not_met[rid].append(c)
        is_blocked = any(c in cells for cells in blocked.values())
        allowed[c] = [] if is_blocked else cell_ok
    skipped = {k: sorted(set(v)) for k, v in skipped.items()}
    return LeverOutcome(current, allowed, not_met, blocked, restore, full_option(spec),
                        tuple(r.id for r in spec.cl_allow), skipped)


def evaluate_exceptions(spec: Spec, state: State, params: dict[str, Any]) -> dict[str, str]:
    """{exception rule id: its say text} for the exceptions that hold this step (plan step 7); {} while
    their switch ($agentic) is off. A rule whose input is unavailable does not hold."""
    spec = spec.active(params)
    env = env_for(spec, state, params, None, {})
    out = {}
    for r in spec.exceptions:
        if _holds(r, env):
            out[r.id] = r.say.render(env) if r.say else r.id
    return out
