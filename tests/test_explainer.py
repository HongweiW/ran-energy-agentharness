"""The harness explainer (explainer/) still agrees with the harness.

Role in the harness: explainer/step.py copies logic that AgentHarness._step writes inline (the chain from the
Planner's answer to Sim 1, veto-only, the coordination locks) and checks the copy against what the code returned.
These tests run a few scenarios with the stand-in Planner and Validator on the mock, one process each as the
explainer server does, so a change to the harness that the explainer's copy no longer follows fails here instead
of showing MISMATCH on the page later.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from explainer import scenarios as S  # noqa: E402

# one scenario per mirrored path: the fallback chain, the menu, the ops verify, the coordination locks, the levers
CASES = ["night_sleep", "planner_noncandidate", "verify_rollback", "coordination", "capacity_levers"]


def _missing(x, out: list) -> list:
    """Every code reference in a trace that was not found."""
    if isinstance(x, dict):
        if "missing" in x:
            out.append(x["missing"])
        for v in x.values():
            _missing(v, out)
    elif isinstance(x, list):
        for v in x:
            _missing(v, out)
    return out


@pytest.mark.parametrize("sid", CASES)
def test_scenario_runs_and_mirrors_match(sid, tmp_path):
    """A scenario step on the mock: finished, its case happened, every mirror matches, every code reference found."""
    out = tmp_path / f"mock_{sid}.json"
    env = {**os.environ, **S.env_for("mock"), "EXPLAINER_STANDIN": "1"}
    p = subprocess.run([sys.executable, "-m", "explainer.step", "--scenario", sid, "--variant", "mock",
                        "--out", str(out)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    d = json.loads(out.read_text())
    assert d["status"] == "done", (d.get("error") or p.stderr)[-2000:]
    assert d["verdict"]["met"], d["verdict"]
    assert all(c["match"] for c in d["checks"]), [c for c in d["checks"] if not c["match"]]
    assert not _missing(d["stages"], [])


def test_catalogue_is_consistent():
    """Every scenario's NEW ids and stage links name a change of WHATS_NEW and a stage of the plan."""
    from explainer.step import PLAN
    keys = {p["key"] for p in PLAN}
    for s in S.SCENARIOS:
        assert set(s["new"]) <= set(S.WN), s["id"]
        assert set(s["new_stage"]) <= set(s["new"]), s["id"]
        assert set(s["new_stage"].values()) <= keys, s["id"]
    for w in S.WHATS_NEW:
        assert all(S.new_of(r) == w["id"] for r in w["rules"]), w["id"]
