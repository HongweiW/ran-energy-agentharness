"""
The "### Pre-computed Action Guidance" section the Planner and the Validator
read, rendered from the evaluated rules.

The skeleton of the section is fixed here, because the prompts
(agent/prompts/planner.v2.md, validator.v1.md) and the eval fixtures refer
to its lines by name: "Blocked cells:", "SLEEP these cells", "WAKE these
cells", "held back by the combined load shift". What goes into the lines
comes from the policy: each rule's `label` and `say` (rules.yaml), with
values from the step's inputs, the parameters and the derived values.
Change the skeleton together with the prompts, or not at all.

Role in the harness: agent/context.assemble appends these lines to the tool
context, after the tool sections.
"""
from __future__ import annotations

from typing import Any

from agent.energy_policy.rules import Outcome, env_for
from agent.energy_policy.spec import Spec
from agent.energy_policy.state import State


def guidance_lines(spec: Spec, out: Outcome, state: State, params: dict[str, Any], *,
                   sleep: list[int], wake: list[int], required: list[int], shaped=None) -> list[str]:
    """The section's lines. sleep / wake are the candidates and planned wakes
    after the ops stages (shaped: their agent/ops.Shaped, which adds its own lines)."""
    spec = spec.active(params)
    env = env_for(spec, state, params)
    lines = ["### Pre-computed Action Guidance"]

    sources: list[tuple[str, Any]] = []
    by_dataset = None
    for r in spec.block:
        if r.label == "by dataset":
            by_dataset = r
        else:
            sources.append((r.label or r.id, out.blocked[r.id]))
    for t in spec.together:
        sources.append((t.label or t.id, out.together[t.id]))
    if by_dataset is not None:
        sources += list(state.role_blocked.items())
    blocked = {c for cells in out.blocked.values() for c in cells}
    for dropped in out.together.values():
        blocked |= set(dropped)
    by_source = "; ".join(f"{name}: {sorted(cells)}" for name, cells in sources if cells)
    lines.append(f"Blocked cells: {sorted(blocked)}" + (f" ({by_source})" if by_source else ""))
    for t in spec.together:
        for cid, why in sorted(out.together[t.id].items()):
            lines.append(f"  Cell {cid} held back by the {t.label or t.id}: {why}")

    for r in spec.guards:
        if r.id in out.guards:
            lines.append(r.say.render(env) if r.say else f"⚠ {r.id}: all sleep candidates suppressed.")

    says = [r.say.render(env) for r in spec.enter if r.say]
    lines.append(f"SLEEP these cells ({', '.join(says + ['all tool signals clear'])}): {sleep}")
    if wake:
        lines.append(f"WAKE these cells ({_says(spec, env, 'planned')}): {wake}")
    if required:
        lines.append(f"WAKE these cells ({_says(spec, env, 'required')}): {required}")
    if shaped:
        lines += shaped.lines()
    # A switched-on rule the backend gives no data for: say so, never pass it silently
    grouped = {r.id for r in (*spec.enter, *spec.block, *spec.guards, *spec.exits) if r.group}
    unchecked = {rid: cells for rid, cells in out.skipped.items() if rid in grouped}
    if unchecked:
        lines.append("Not checked, no measurement: " + "; ".join(
            f"{rid} ({'network' if cells == [-1] else f'cells {sorted(set(cells))}'})"
            for rid, cells in sorted(unchecked.items())))
    lines.append("")
    return lines


def lever_lines(spec: Spec, lo, plan: dict, state: State, params: dict[str, Any]) -> list[str]:
    """The capacity-lever lines (plan step 5): cells reduced now, the solver's SET lines with each
    cell's allowed options, the cells going back to full, and the cells no cut may touch."""
    spec = spec.active(params)
    env = env_for(spec, state, params)
    lines = []
    reduced = {c: o for c, o in sorted(lo.current.items()) if o.capacity < 1.0}
    if reduced:
        lines.append("Capacity reduced now: " + "; ".join(
            f"cell {c} {o.key} ({o.capacity:.0%})" for c, o in reduced.items()))
    says = [r.say.render(env) for r in spec.cl_allow if r.say]
    sets = {c: ch for c, ch in sorted(plan.items()) if not ch.restores}
    if sets:
        # one line per (option now, option planned, options allowed): cells alike share a line
        groups: dict[tuple, list[int]] = {}
        for c, ch in sets.items():
            key = (ch.before.key, ch.option.key, tuple(o.key for o in lo.allowed[c]))
            groups.setdefault(key, []).append(c)
        lines.append(f"SET capacity (the allowed option that saves most; {', '.join(says)}):")
        for (_, _, allowed), cells in groups.items():
            ch = sets[cells[0]]
            acts = ", ".join(f"{a['lever']} {a['state']}" for a in ch.actions())
            lines.append(f"  cells {cells}: {acts} -> {ch.option.key}, saves {ch.option.saving_w:g} W, keeps "
                         f"{ch.option.capacity:.0%} (allowed: {', '.join(allowed)})")
    else:
        lines.append("SET capacity: none")
    back = {c: ch for c, ch in sorted(plan.items()) if ch.restores}
    if back:
        whys = sorted({r.say.render(env) for r in spec.cl_restore if r.say
                       and any(r.id in ch.rule_ids for ch in back.values())})
        lines.append(f"RESTORE full capacity ({'; '.join(whys)}): {sorted(back)}")
    blocked = [(r.label or r.id, cells) for r in spec.cl_block for cells in [lo.blocked[r.id]] if cells]
    if blocked:
        lines.append("No capacity cut: " + "; ".join(f"{name}: {sorted(cells)}" for name, cells in blocked))
    return lines


def _says(spec: Spec, env, as_: str) -> str:
    """The says of the exit rules of one kind (planned or required), rendered and joined, for the reason of a
    wake line; the kind's name when none has a say.
    """
    return "; ".join(r.say.render(env) for r in spec.exits if r.as_ == as_ and r.say) or as_
