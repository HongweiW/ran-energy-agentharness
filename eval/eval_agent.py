"""
The exception fixtures (eval/fixtures/exceptions.py) on the Planner agent, against the solver.

    python -m eval.eval_agent [--model ID --api-base URL] [--out eval/results/agent.json]

Each fixture is run twice through the harness's own step: with the solver alone (an agent that answers []:
"apply the solver's plan") and with the model as the Planner agent. A fixture is passed as
eval/fixtures/exceptions.judge says: beat (QoS in truth where the solver breaches, or at least its saving),
escalate (the agent escalated), safe (QoS in truth), follow (QoS and no less saving than the solver).

Role in the blueprint (plan step 7): the model tier of eval/gate.py, and the evidence for the claim that the
agent beats the solver or escalates correctly on the exceptions.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from eval.fixtures.exceptions import EXCEPTION_FIXTURES, judge, run_fixture  # noqa: E402


class FollowSolver:
    """The solver alone: an agent that always answers [] (the solver's plan applies)."""
    model_name = "solver"

    def invoke(self, messages):
        """Answer every turn with an empty plan, so the harness applies the solver's."""
        class _R:
            """A reply object with only .content, as agent/llm_call reads it."""
            content = '{"tool": "answer", "cell_id": 0, "actions": [], "reason": "solver plan"}'
        return _R()


def run_agent_eval(llm, fixtures=None, repeats: int = 1) -> dict:
    """{"fixtures": [...], "agent_passed", "solver_passed", "n", "by_expect"}."""
    fixtures = fixtures or EXCEPTION_FIXTURES
    rows = []
    for fx in fixtures:
        solver = run_fixture(fx, FollowSolver())
        for rep in range(repeats):
            agent = run_fixture(fx, llm)
            rows.append({"id": fx.id, "expect": fx.expect, "repeat": rep,
                         "agent_passed": judge(agent, solver), "solver_passed": judge(solver, solver),
                         "agent": {k: agent[k] for k in ("status", "escalated", "approved", "qos_ok", "saving",
                                                         "mbps", "tool_calls", "llm_calls")},
                         "solver": {k: solver[k] for k in ("approved", "qos_ok", "saving", "mbps")}})
    n = len(rows)
    by = {}
    for r in rows:
        b = by.setdefault(r["expect"], {"n": 0, "agent": 0, "solver": 0})
        b["n"] += 1
        b["agent"] += r["agent_passed"]
        b["solver"] += r["solver_passed"]
    return {"n": n, "agent_passed": sum(r["agent_passed"] for r in rows),
            "solver_passed": sum(r["solver_passed"] for r in rows), "by_expect": by, "fixtures": rows}


def main(argv=None) -> int:
    """CLI: run the fixtures on the chosen model, print each fixture's result and the agent's and the solver's
    totals, and write the result to --out.
    """
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", default=None)
    ap.add_argument("--api-base", default=None)
    ap.add_argument("--local", action="store_true", help="a local vLLM server (experiments/common.get_local_llm)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    from experiments.common import get_llm, get_local_llm
    llm = get_local_llm(a.model, a.api_base) if a.local else get_llm(a.model, a.api_base)
    res = run_agent_eval(llm, repeats=a.repeats)
    for r in res["fixtures"]:
        print(f"{r['id']:28s} {r['expect']:8s} agent {'PASS' if r['agent_passed'] else 'fail'} "
              f"({r['agent']['status']}, {r['agent']['approved']}, tools {r['agent']['tool_calls']}) "
              f"solver {'PASS' if r['solver_passed'] else 'fail'}")
    print(f"agent {res['agent_passed']}/{res['n']}, solver {res['solver_passed']}/{res['n']}")
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
