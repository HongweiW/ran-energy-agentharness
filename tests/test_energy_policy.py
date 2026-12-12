"""
Tests for the policy folder (policies/energy) and its engine (agent/energy_policy),
and for the prompts as files (agent/prompts).

    python -m pytest tests/test_energy_policy.py

Role in the harness: the regression tests of plan step 2 (the policy in one place). They prove that the folder
is the single source of every default, that a broken or unsafe policy is refused with its reason, that
conditions are never executed as code, and that the prompts send exactly the text they did before.
"""
import json
import os
import shutil
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path

import pandas as pd
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.context import ALL_TOOLS, assemble  # noqa: E402
from agent.energy_model import PowerModel  # noqa: E402
from agent.energy_policy import PolicyError, default_spec, load_spec, params_for  # noqa: E402
from agent.energy_policy.__main__ import check, show  # noqa: E402
from agent.energy_policy.expr import Env, ExprError, Unavailable, compile_expr, compile_say  # noqa: E402
from agent.ops import OpsConfig, OpsLayer  # noqa: E402
from agent.policy import DEFAULT_POLICY, SEARCH_SPACE, Policy  # noqa: E402
from agent.prompts import fields as prompt_fields, ids as prompt_ids, prompt_hash, render  # noqa: E402

SPEC = default_spec()
TS = pd.Timestamp("2024-01-01 03:00")
UTIL = {c: 10.0 + c for c in range(21)}


@pytest.fixture
def folder(tmp_path):
    """A writable copy of policies/energy."""
    d = tmp_path / "energy"
    shutil.copytree(ROOT / "policies" / "energy", d)
    return d


def _edit(folder: Path, name: str, fn) -> None:
    """Load one YAML file of a policy folder, change it with fn, write it back."""
    path = folder / f"{name}.yaml"
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


# ── the folder ───────────────────────────────────────────────────────────────

def test_the_policy_folder_and_policy_files_are_valid():
    """The shipped policy folder and every policy file pass `check`, and `show` renders the parameters."""
    assert check(None) == []
    assert "| `prb_sleep_threshold` | 12.0 |" in show(SPEC)


def test_defaults_come_from_the_folder():
    """Policy, OpsConfig and PowerModel take every default from policies/energy."""
    p = SPEC.defaults()
    assert all(getattr(DEFAULT_POLICY, f.name) == p[f.name] for f in fields(Policy) if f.name != "name")
    ops, pw = OpsConfig(), SPEC.power()
    assert all(getattr(ops, k) == v for k, v in p.items() if hasattr(ops, k))
    assert all(getattr(ops, k) == v for k, v in pw.items())
    assert all(getattr(PowerModel(), k) == v for k, v in pw.items() if hasattr(PowerModel, k))
    assert SEARCH_SPACE == {n: (float(q.bounds[0]), float(q.bounds[1])) for n, q in SPEC.params.items() if q.tune}
    assert ops.change_control and ops.verification and ops.energy_aware and ops.stagger_surge_wakes
    from experiments.reward import OBJECTIVE, QOS_WEIGHT, SWITCH_WEIGHT
    assert (OBJECTIVE, QOS_WEIGHT, SWITCH_WEIGHT) == (SPEC.objective["objective"],
                                                       *SPEC.objective["penalties"].values())


def test_editing_parameters_yaml_changes_the_runs(folder):
    """The folder is the one place: a value changed there reaches Policy, OpsConfig and the guidance."""
    _edit(folder, "parameters", lambda d: d["parameters"]["prb_sleep_threshold"].update(value=20.0))
    _edit(folder, "parameters", lambda d: d["parameters"]["min_dwell_steps"].update(value=6))
    code = ("from agent.policy import DEFAULT_POLICY; from agent.ops import OpsConfig; "
            "from agent.context import assemble, ALL_TOOLS; import pandas as pd; "
            "ctx, _ = assemble(pd.Timestamp('2024-01-01 03:00'), list(range(21)), {c: 10.0 + c for c in range(21)}, "
            "ALL_TOOLS, sleeping_cell_ids=[], current_throughput_mbps=10.0, intent_mbps=5.0); "
            "print(DEFAULT_POLICY.prb_sleep_threshold, OpsConfig().min_dwell_steps, len(ctx['sleep_candidates']))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                         env={**os.environ, "ENERGY_POLICY_DIR": str(folder)}, check=True).stdout.split()
    base = assemble(TS, list(range(21)), UTIL, ALL_TOOLS, sleeping_cell_ids=[], current_throughput_mbps=10.0,
                    intent_mbps=5.0)[0]["sleep_candidates"]
    assert out[:2] == ["20.0", "6"] and int(out[2]) > len(base)


@pytest.mark.parametrize("edit, message", [
    (("rules", lambda d: d["carrier_sleep"]["block"].pop(0)), "fixed safety rule blk.fault is missing"),
    (("rules", lambda d: d["carrier_sleep"]["block"][0].update(when="cell.fault_active and n1.prb > 50")),
     "blk.fault must stay"),
    (("rules", lambda d: d["stages"].reverse()), "stages must be"),
    (("rules", lambda d: d["carrier_sleep"]["enter"][1].update(when="n1.rrc_ues < 5")), "unknown input n1.rrc_ues"),
    (("rules", lambda d: d["carrier_sleep"]["enter"][1].update(when="n1.prb < $nope")), "unknown parameter $nope"),
    (("rules", lambda d: d["carrier_sleep"]["enter"][1].update(when="__import__('os')")), "not allowed"),
    (("rules", lambda d: d["carrier_sleep"]["block"][1].update(id="blk.fault")), "used twice"),
    (("parameters", lambda d: d["parameters"]["throughput_headroom"].update(value=0.9)), "outside"),
    (("parameters", lambda d: d["parameters"]["prb_sleep_threshold_peak"].update(value=10.0)), "gate.peak_wider"),
    (("levers", lambda d: d["levers"]["carrier_sleep"]["states"]["deep"].update(power_w=90.0)), "deep ≤ light"),
    (("inputs", lambda d: d["inputs"]["net.peak_pricing"].update(source="tool:weather")), "source"),
])
def test_a_broken_policy_is_refused_with_the_reason(folder, edit, message):
    """Each kind of broken policy (a fixed safety rule removed or weakened, stages reordered, unknown names,
    code in a condition, duplicate ids, values out of bounds, a broken constraint, an unknown source) is
    refused with a reason that names it.
    """
    _edit(folder, *edit)
    with pytest.raises(PolicyError, match=message.replace("$", r"\$").replace("(", r"\(")):
        load_spec(folder)


def test_inputs_yaml_matches_the_state_builder(folder):
    """An input the state builder computes but inputs.yaml does not declare is reported by `check`."""
    _edit(folder, "inputs", lambda d: d["inputs"].pop("net.pricing_tier"))     # no rule reads it
    assert any("does not declare" in p for p in check(str(folder)))


# ── the condition language ───────────────────────────────────────────────────

def _env(inputs, params=None, derived=None):
    """An Env over plain dicts; an input not given is unavailable."""
    def inp(n):
        """The input's value, or Unavailable."""
        if n not in inputs:
            raise Unavailable(n)
        return inputs[n]
    return Env(input=inp, param=lambda n: (params or {})[n], derived=lambda n: (derived or {})[n])


def test_conditions_are_parsed_and_walked_never_executed():
    """A condition reads the right names and evaluates; calls, attributes beyond scope.name, comprehensions,
    lambdas, powers and subscripts are refused.
    """
    e = compile_expr("n1.prb < ($hi if net.peak else $lo) and not cell.asleep")
    assert e.inputs == {"n1.prb", "net.peak", "cell.asleep"} and e.params == {"hi", "lo"}
    env = _env({"n1.prb": 20, "net.peak": True, "cell.asleep": False}, {"hi": 25, "lo": 12})
    assert e.eval(env) is True
    for bad in ("open('x')", "n1.prb.real", "[c for c in x]", "lambda: 1", "a ** 2", "x[0]"):
        with pytest.raises(ExprError):
            compile_expr(bad)


def test_unavailable_inputs_and_lazy_evaluation():
    """`and` does not read its right side when the left is false; an unavailable input raises instead of
    reading as 0; says render their fields.
    """
    e = compile_expr("cell.asleep and net.surge")
    assert e.eval(_env({"cell.asleep": False})) is False          # surge never read
    with pytest.raises(Unavailable):
        e.eval(_env({"cell.asleep": True}))
    s = compile_say("N1_PRB < {gate:.0f}%{', peak' if net.peak else ''}")
    assert s.render(_env({"net.peak": True}, derived={"gate": 25.0})) == "N1_PRB < 25%, peak"


# ── the engine in the loop ───────────────────────────────────────────────────

def test_rule_hits_name_the_rules_behind_the_guidance():
    """The log names the rules behind the guidance (the awake and PRB-gate rules per cell, the throughput
    guard emptying the candidates).
    """
    ctx, text = assemble(TS, list(range(21)), UTIL, ALL_TOOLS, sleeping_cell_ids=[3],
                         current_throughput_mbps=10.0, intent_mbps=5.0)
    hits = ctx["tool_blocks"]["rule_hits"]
    assert hits["cs.awake"] == [3] and 15 in hits["cs.prb_gate"]
    assert set(ctx["sleep_candidates"]).isdisjoint(hits["cs.prb_gate"])
    low_tp, _ = assemble(TS, list(range(21)), UTIL, ALL_TOOLS, sleeping_cell_ids=[],
                         current_throughput_mbps=4.0, intent_mbps=5.0)
    assert low_tp["tool_blocks"]["rule_hits"]["guard.throughput"] is True and low_tp["sleep_candidates"] == []


def test_ops_holds_carry_their_stage_rule_ids():
    """The ops layer's holds are logged under their stage rule ids (on the first step every candidate waits
    for hysteresis).
    """
    ops = OpsLayer(OpsConfig(), 5.0)
    ops.begin_step(1, TS, None, [])
    ctx, _ = assemble(TS, list(range(21)), UTIL, ALL_TOOLS, sleeping_cell_ids=[],
                      current_throughput_mbps=10.0, intent_mbps=5.0, ops=ops)
    hits = ctx["tool_blocks"]["rule_hits"]
    assert hits.get("cc.hysteresis") == sorted(ctx["tool_blocks"]["ops_held"])   # first step: all wait


def test_params_for_reads_the_runs_policy_and_ops():
    """A run's own policy and ops values override the folder's defaults in the parameters the rules read."""
    p = params_for(replace(DEFAULT_POLICY, prb_sleep_threshold=15.0), replace(OpsConfig(), min_dwell_steps=8))
    assert p["prb_sleep_threshold"] == 15.0 and p["min_dwell_steps"] == 8 and p["surge_ratio"] == 1.5


# ── prompts as files ─────────────────────────────────────────────────────────

PROMPT_HASHES = {   # the text each id sends with the default parameters; a new wording is a new id
    "catalog_draft.v1": "5e20dc862cad", "discovery.v1": "c284068879de", "planner.blueprint": "1e5c7f1bf0d0",
    "planner.v1": "b612590de444", "planner.v2": "ff0ae83bfe7d", "validator.v1": "cd6efb60abb4",
    "planner.v3": "a527bf716d55", "validator.v2": "dd60483cc549",    # the capacity levers (plan step 5)
    "planner.v4": "6426e96cfabe", "author.v1": "2a5d1d7d798c",              # the agentic layer (plan step 7)
    "intent.v1": "87f025b939ee",                                            # structured intents (plan step 8)
    "discovery.v2": "bf9466279977",                                         # the catalog framed as data (plan step 9)
}


def test_prompt_files_send_the_same_text_as_before():
    """Every prompt id renders to the same text as when it was recorded: a changed wording must get a new id,
    or old results would be explained by the wrong prompt.
    """
    assert {i: prompt_hash(render(i)) for i in prompt_ids()} == PROMPT_HASHES


def test_prompts_take_the_runs_parameters():
    """A prompt fills in the run's parameter values, formatted as the Validator reads them."""
    assert prompt_fields("validator.v1") == {"overload_threshold_pct"}
    assert prompt_fields("planner.v1") == set()
    v = render("validator.v1", {**SPEC.defaults(), "overload_threshold_pct": 89.59})
    assert "above 89.59% PRB" in v and "above 85% PRB" in render("validator.v1")


# ── the harness log and replay ───────────────────────────────────────────────

def test_a_day_replays_step_for_step(tmp_path, monkeypatch):
    """A run replayed with its own policy matches at every step; a changed one does not."""
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from experiments.common import connect_scenario
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from agent.energy_policy.replay import replay

    rows = run(connect_scenario(""), "5 Mbps", 40, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig())
    assert {r["policy_hash"] for r in rows} == {rows[0]["policy_hash"]}
    assert rows[0]["planner_prompt"] == "planner.v2" and rows[0]["validator_prompt"] == "validator.v1"
    assert "rule_hits" in rows[0]["tool_blocks"]
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert same["same_policy"] and not any(same["steps_differing"].values()), same["examples"]
    other = replay(tmp_path, ops=replace(OpsConfig(), sleep_entry_steps=1))
    assert other["steps_differing"]["sleep_candidates"] > 0
