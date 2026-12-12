"""Scale and coordination (plan step 12): the coordinator's budget, the lock table, and a coordinated day."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent.coordination import ENERGY, MLB, MRO, LockTable, budgets

ROOT = Path(__file__).resolve().parent.parent


def test_the_cap_is_split_by_demand_and_regions_behind_go_first():
    assert budgets({"a": 3, "b": 0}, None) == {"a": None, "b": None}
    got = budgets({"a": 5, "b": 1, "c": 0}, 6)
    assert sum(got.values()) == 6 and got["a"] >= got["b"] >= got["c"]
    assert budgets({"a": 0, "b": 0}, 1, {"b": 1}) == {"a": 0, "b": 1}      # b is behind its target
    assert sum(budgets({"a": 0, "b": 0}, 9).values()) == 9                 # what is left goes round them all


def test_a_lock_holds_off_only_a_conflicting_function():
    t = LockTable()
    assert ENERGY.conflicts(MLB) and not ENERGY.conflicts(MRO)             # both move load; MRO only handovers
    assert t.take("c0/S1", MLB, 4, 5, "cio")
    assert t.holder("c0/S1", ENERGY, 5).owner is MLB
    assert not t.take("c0/S1", ENERGY, 5)                                  # energy may not sleep it now
    assert t.take("c0/S1", MRO, 5)                                         # MRO does not conflict
    t.expire(6)
    assert t.holder("c0/S1", ENERGY, 6) is None and t.take("c0/S1", ENERGY, 6, None, "asleep")
    assert set(t.held(MLB, 7)) == {"c0/S1"}                                # held until released
    t.release("c0/S1", ENERGY)
    assert t.held(MLB, 7) == {}


def _loop(tmp_path, monkeypatch):
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import DayLoop
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from mock_rsg.scenario import Scenario
    scn = Scenario(str(ROOT / "ai_rsg_config" / "config.conf"), "mock://")
    return DayLoop(scn, "5 Mbps", llm=FallbackPlanner(), validator_llm=RuleValidator(), verbose=False,
                   ops=OpsConfig(), run_dir=None)


def _sleeps(r):
    return [a["cell_id"] for a in r["approved_actions"] if a["action"] == "sleep"]


def test_the_budget_holds_the_sleeps_past_it_coldest_first(tmp_path, monkeypatch):
    free, capped = _loop(tmp_path, monkeypatch), _loop(tmp_path, monkeypatch)
    capped.harness.ops.step_budget = 1
    a = [free.step(i) for i in range(6)]
    b = [capped.step(i) for i in range(6)]
    assert max(len(_sleeps(r)) for r in a) > 1
    assert all(len(_sleeps(r)) <= 1 for r in b) and sum(map(len, map(_sleeps, b))) > 0
    held = [c for r in b for c in r["coordination"]["held_by_budget"]]
    assert held and all(r["coordination"]["budget"] == 1 for r in b)
    assert any("coord.budget" in (r["tool_blocks"].get("rule_hits") or {}) for r in b)
    assert "coordination" not in a[0]                                       # no coordinator, no record


def test_a_sector_another_function_holds_is_not_put_to_sleep(tmp_path, monkeypatch):
    loop = _loop(tmp_path, monkeypatch)
    loop.harness.coord_locks = {c: "load-balancing (cio)" for c in range(21)}
    rows = [loop.step(i) for i in range(6)]
    assert not any(_sleeps(r) for r in rows)
    refused = [x for r in rows for x in r["rejected_actions"] if x["rejected_by"] == "coord.locked"]
    assert refused and all(x["action"] == "sleep" for x in refused)
    assert rows[-1]["coordination"]["locked"]["0"] == "load-balancing (cio)"


def test_a_coordinated_day_keeps_the_cap_avoids_conflicts_and_replays(tmp_path):
    out = tmp_path / "scale"
    subprocess.run([sys.executable, "-m", "experiments.scale_day", "--cells", "84", "--workers", "2", "--steps",
                    "24", "--cap", "0.05", "--mlb", "--locks", "--logs", "--out", str(out)],
                   cwd=ROOT, check=True, capture_output=True, timeout=300)
    s = json.loads((out / "summary.json").read_text())
    assert (s["clusters"], s["cells"], s["cap"]) == (2, 84, 2)
    assert s["max_new_sleeps_in_a_step"] <= s["cap"] and s["held_budget"] > 0
    assert s["conflicts"] == 0 and s["mlb_changes"] > 0
    steps = [json.loads(x) for x in (out / "steps.jsonl").read_text().splitlines()]
    assert len(steps) == 24 and all(x["wall_s"] < 900 for x in steps)
    from agent.energy_policy.replay import replay
    rep = replay(out / "clusters" / "c000")
    assert rep["compared"] == 24 and not any(rep["steps_differing"].values())
