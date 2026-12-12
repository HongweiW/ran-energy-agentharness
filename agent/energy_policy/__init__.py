"""
The energy-saving policy: policies/energy/ (what the harness may do, and why)
and the engine that applies it every step.

    spec.py     load and check the folder; defaults; the policy hash
    expr.py     the condition language of rules.yaml (parsed, never executed)
    state.py    the decision inputs of one step (inputs.yaml)
    rules.py    evaluate the rules: candidates, blocks, guards, wakes, rule ids
    render.py   the guidance section the Planner and Validator read
    replay.py   what a policy would have done on a recorded run
    __main__    python -m agent.energy_policy check | show | replay

Kept free of tool imports (only rules.py imports tools/), so agent/policy.py,
agent/ops.py and agent/energy_model.py can take their defaults from here.

Role in the harness: the single source of truth for what the agent may do (plan step 2). AgentHarness,
agent/context.assemble, the solver, the replay and the eval gate all read the policy through this package, and
every log row carries the policy hash from spec.py, so a decision can be traced to the exact rule set that
made it.
"""
from __future__ import annotations

from typing import Any

from agent.energy_policy.spec import POLICY_DIR, PolicyError, Spec, default_spec, load_spec

__all__ = ["POLICY_DIR", "PolicyError", "Spec", "default_spec", "load_spec", "params_for"]


def params_for(policy=None, ops=None, spec: Spec | None = None) -> dict[str, Any]:
    """The parameter values one run uses: the folder's defaults, overridden by
    the run's Policy (agent/policy.py) and OpsConfig (agent/ops.py) fields of
    the same name."""
    spec = spec or default_spec()
    values = spec.defaults()
    for src in (policy, ops):
        if src is not None:
            for k in values:
                if hasattr(src, k):
                    values[k] = getattr(src, k)
    return values
