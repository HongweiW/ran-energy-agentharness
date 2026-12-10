"""Agent package: the closed-loop decision core of the blueprint.

Role in the blueprint: everything between "KPIs + tool data in" and "approved
sleep/wake actions out" lives here (context assembly, Planner, Validator,
harness rules, data catalog, discovery, role readers, policy). The experiment
runners in experiments/ import AgentHarness from here and supply the RSG
simulation functions.
"""
from .harness import AgentHarness, IterationResult
from .context import ALL_TOOLS

__all__ = ["AgentHarness", "IterationResult", "ALL_TOOLS"]
