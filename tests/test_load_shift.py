"""
Tests for the load-shift model (tools/interference.py) and where the harness
uses it: the per-cell OVERLOAD RISK tags and the combined check in
agent/context.py, and the load-shift rule in agent/harness.py. The matrix is
replaced by a small fixed one; no LLM or RSG needed.

Run from the project root:
    python -m pytest tests/        (or: python tests/test_load_shift.py)

Role in the harness: the regression tests of the joint load-shift check, which keeps sleeps that are safe one
by one from overloading a neighbour or a coverage cell together.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd  # noqa: E402

import agent.harness as harness_mod  # noqa: E402
import tools.interference as itf  # noqa: E402
from agent.context import assemble  # noqa: E402
from agent.harness import AgentHarness  # noqa: E402
from agent.policy import DEFAULT_POLICY, for_backend  # noqa: E402

# Cells 0 and 1 each give 20 % of their load to cell 2 (the rest to their own
# N12 cell); cell 3 gives 10 % to cell 0; cell 4 has no N1 neighbour.
SHARES = {0: [(2, 0.2)], 1: [(2, 0.2)], 3: [(0, 0.1)]}
UTIL   = {0: 10.0, 1: 10.0, 2: 82.0, 3: 10.0, 4: 10.0}
_patch = lambda: mock.patch.object(itf, "_shares", lambda path: SHARES)  # noqa: E731


def test_load_from_several_sleeping_cells_adds_up():
    """Each cell alone keeps cell 2 under 85 %; both together push it over."""
    with _patch():
        assert itf.query([0], UTIL)["neighbor_load_pct"] == {2: 84.0}
        assert itf.query([1], UTIL)["safe"]
        both = itf.query([0, 1], UTIL)
    assert both["neighbor_load_pct"] == {2: 86.0} and both["overloaded_cells"] == [2] and not both["safe"]


def test_joint_check_keeps_cells_while_the_set_stays_safe():
    """Cells are added in the given order; the one that tips a neighbour over is dropped, with why."""
    with _patch():
        kept, dropped = itf.joint_check([0, 1, 4], UTIL)
    assert kept == [0, 4] and list(dropped) == [1]
    assert "cell 2 → 86.0%" in dropped[1] and "[0]" in dropped[1]


def test_the_rest_of_the_load_goes_to_the_own_coverage_cell_scaled():
    """1 - the listed shares lands on the cell's own N12, times the capacity ratio."""
    with _patch():
        r = itf.query([0], UTIL, coverage_prb={0: 50.0}, coverage_ratio=4.0)
        alone = itf.query([4], UTIL, coverage_prb={4: 10.0}, coverage_ratio=4.0)
    assert r["coverage_load_pct"] == {0: 82.0} and r["safe"]          # 50 + 0.8 × 10 × 4
    assert alone["coverage_load_pct"] == {4: 50.0} and alone["neighbor_load_pct"] == {}


def test_a_sleeping_neighbour_cannot_absorb_its_share_goes_to_the_coverage_cell():
    """With cell 2 already asleep, cell 0's whole load goes to its N12, which then overloads."""
    with _patch():
        r = itf.query([0], UTIL, already_sleeping={2}, coverage_prb={0: 50.0}, coverage_ratio=4.0)
    assert r["neighbor_load_pct"] == {} and r["coverage_load_pct"] == {0: 90.0}
    assert r["overloaded_coverage"] == [0] and not r["safe"]
    assert "coverage (N12)" in itf.why_unsafe(r)


def test_a_cell_already_asleep_shifts_nothing_new():
    """A cell already asleep moves no new load, so it is safe."""
    with _patch():
        r = itf.query([3], UTIL, already_sleeping={3}, coverage_prb={3: 10.0})
    assert r["neighbor_load_pct"] == {} and r["coverage_load_pct"] == {} and r["safe"]


def test_guidance_lists_only_a_jointly_safe_set_and_names_each_block_source():
    """The SLEEP list is safe as a whole, and the Blocked line says which source blocked what."""
    with _patch():
        ctx, block = assemble("2026-12-10 03:00", list(range(5)), UTIL, frozenset({"interference"}),
                              sleeping_cell_ids=[])
    assert ctx["sleep_candidates"] == [0, 3, 4]
    assert ctx["tool_blocks"]["interference_blocked"] == []
    assert ctx["tool_blocks"]["interference_joint_blocked"] == [1]
    assert "Blocked cells: [1] (combined load shift: [1])" in block
    assert "Cell 1 held back by the combined load shift" in block
    assert "**Inter-cell load shift" in block


def test_harness_rejects_proposed_sleeps_that_overload_together():
    """The Planner's actual sleeps are checked together, before Sim 1, whatever the guidance said."""
    applied = []
    sim = lambda actions: ("avg_throughput=9.00 Mbps  sleeping=0/42", {})  # noqa: E731

    def apply(actions):
        """Sim 2: record the applied actions."""
        applied.extend(actions)
        return sim(actions)

    plan = [{"action": "sleep", "cell_id": 0}, {"action": "sleep", "cell_id": 1}]
    h = AgentHarness(llm=mock.Mock(model_name="stub", invoke=lambda m: mock.Mock(content=json.dumps(plan))),
                     sim_test_fn=sim, sim_apply_fn=apply, operator_intent="5 Mbps",
                     validator_llm=mock.Mock(model_name="stub",
                                             invoke=lambda m: mock.Mock(content='{"approved": [], "rejected": []}')))
    ctx = {"sleep_candidates": [0, 1], "wake_candidates": [], "interference": {}}
    with _patch(), mock.patch.object(harness_mod, "assemble", return_value=(ctx, "### Pre-computed Action Guidance\n")):
        r = h.run_iteration(1, pd.Timestamp("2026-12-10 03:00"), "kpis", list(range(5)), UTIL,
                            sleeping_cell_ids=[], current_throughput_mbps=9.0)
    assert [(a["action"], a["cell_id"]) for a in applied] == [("sleep", 0)]
    assert len(r.rejected_actions) == 1 and r.rejected_actions[0]["cell_id"] == 1
    assert r.rejected_actions[0]["reason"].startswith("load-shift rule:")


def test_coverage_check_is_on_for_ocudu_only():
    """oCUDU gets its topology's N1/N12 capacity ratio; mock and VIAVI keep the check off;
    a ratio set in the policy file wins."""
    with mock.patch.dict(os.environ, {"RAN_BACKEND": "ocudu"}):
        assert for_backend(None).coverage_capacity_ratio == 4.0
        assert for_backend(replace(DEFAULT_POLICY, coverage_capacity_ratio=2.5)).coverage_capacity_ratio == 2.5
    with mock.patch.dict(os.environ, {"RAN_BACKEND": ""}):
        assert for_backend(None) is DEFAULT_POLICY and DEFAULT_POLICY.coverage_capacity_ratio == 0.0


if __name__ == "__main__":
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"{len(tests)} passed")
