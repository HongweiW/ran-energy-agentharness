"""
The code side of the agentic layer (plan step 7): with $agentic on, a normal step (no exception rule holds)
is decided without an LLM. The solver is the policy engine itself (agent/context.assemble: the SLEEP and
WAKE lists after the ops stages, the capacity-lever plan); the harness applies it as it applies a Planner's
empty answer. Its Validator is CodeValidator: the Validator prompt's primary check, in code.

    harness.validate(..., llm=CodeValidator())     # agent/validator.validate calls decide() with the data

Role in the harness: the "decide" step on a normal day. AgentHarness (agent/harness.py) uses CodeValidator in
place of the Validator LLM when $agentic is on and no exception rule holds, so most steps cost no LLM call;
experiments/tune_policy.RuleValidator reuses it as the stand-in Validator of the offline policy search.
"""
from __future__ import annotations


class CodeValidator:
    """Rejects every sleep, and every capacity cut, when the Sim 1 throughput is below the intent (to the
    two decimals the Validator's prompt shows). Wakes and restores always pass."""
    model_name = "code-validator"

    def decide(self, inp) -> dict:
        """The Validator's answer for one step: every sleep and capacity cut rejected when Sim 1 throughput
        (rounded as the prompt shows it) is below the intent, else nothing rejected.

        `inp` is agent/validator's ValidatorInput (actions, sim_kpis, intent_mbps). The return has the LLM
        Validator's shape ({"approved", "rejected"}), so the harness's veto-only merge reads it unchanged.
        """
        tp = float(f"{inp.sim_kpis['avg_throughput_mbps']:.2f}")
        rejected = [
            {"action": a["action"], "cell_id": a["cell_id"], "reason": "Sim 1 throughput below intent"}
            for a in inp.actions if a["action"] == "sleep" or a.get("reduces_capacity")
        ] if tp < inp.intent_mbps else []
        return {"approved": [], "rejected": rejected}
