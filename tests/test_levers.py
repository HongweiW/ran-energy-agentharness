"""
Plan step 5: the capacity levers (RF channel switching, bandwidth adaptation)
and symbol-shutdown accounting: levers.yaml, the capacity_levers rules
(switch multi_lever, off by default), the solver, the menu, the backends'
capacity effect (mock, oCUDU twin and DU PRB caps), the energy by lever.

Role in the harness: the regression tests of plan step 5. They hold that a capacity cut never takes a cell
below what its load needs, that every cut and restore is named by a rule, and that a run without the levers
saves exactly what it saved before.
"""
from __future__ import annotations

import logging
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent.energy_model import PowerModel, episode_energy, lever_energy, step_energy  # noqa: E402
from agent.energy_policy import PolicyError, default_spec, load_spec, params_for  # noqa: E402
from agent.energy_policy.actions import Menu, normalize  # noqa: E402
from agent.energy_policy.levers import lever_states, option_of, options, symbol_saving_w  # noqa: E402
from agent.energy_policy.rules import evaluate_levers  # noqa: E402
from agent.energy_policy.solver import solve  # noqa: E402
from agent.energy_policy.state import build_state  # noqa: E402
from agent.policy import DEFAULT_POLICY, load_policy  # noqa: E402
from agent.replies import read_planner  # noqa: E402
from experiments.common import _compute_kpis, _levers_after  # noqa: E402

ROOT = Path(__file__).parent.parent
SPEC = default_spec()
ON = params_for(replace(DEFAULT_POLICY, multi_lever=True))
OFF = params_for(DEFAULT_POLICY)


def _state(prb: dict[int, float], levers: dict[int, dict] | None = None, sleeping=(), faults=(),
           surge=False, tp=8.0):
    """Four cells; prb is each cell's N1 load as a share of its full carrier (n1.prb, as the harness
    passes it after state.full_carrier_load), levers each reduced cell's states."""
    levers = levers or {}
    kpi = {c: ({"n1_levers": levers[c], "n1_capacity": option_of(SPEC, levers[c]).capacity}
               if c in levers else {}) for c in range(4)}
    tools = frozenset({"alarm_fault", "traffic_forecast"})
    return build_state(SPEC, cell_ids=list(range(4)), utilization=dict(prb), sleeping=list(sleeping),
                       n12_prb={c: 10.0 for c in range(4)}, enabled_tools=tools,
                       tool_data={"alarm_fault": {c: {"active": c in faults} for c in range(4)},
                                  "traffic_forecast": {"surge_imminent": surge}},
                       role_blocked=None, throughput_mbps=tp, intent_mbps=5.0, kpi_cells=kpi)


# ── levers.yaml ──────────────────────────────────────────────────────────────

def test_the_capacity_levers_combine_into_options_that_save_less_than_a_sleep():
    """levers.yaml combines into nine options, each saving less than a light sleep (a carrier on air draws
    more than one asleep), and symbol shutdown saves more the emptier the cell.
    """
    opts = options(SPEC)
    assert opts[0].key == "4T/100MHz" and opts[0].capacity == 1.0 and opts[0].saving_w == 0.0
    assert len(opts) == 9
    two = option_of(SPEC, {"rf_channels": "2T", "bandwidth": "60MHz"})
    assert two.capacity == pytest.approx(0.7 * 0.6) and two.saving_w == 20.0 + 8.0
    light = PowerModel().p_idle_w - PowerModel().p_light_w
    assert max(o.saving_w for o in opts) < light            # a carrier on air draws more than one asleep
    assert lever_states(SPEC)["rf_channels"] == ("4T", "2T", "1T")
    assert symbol_saving_w(SPEC, 0.0) == 12.0 and symbol_saving_w(SPEC, 50.0) == 6.0


def test_bad_lever_figures_are_refused_at_load(tmp_path):
    """Lever figures that break the model (a cut saving as much as a sleep, a full state below full capacity,
    a capacity of 0) are refused with the reasons.
    """
    folder = tmp_path / "energy"
    shutil.copytree(ROOT / "policies" / "energy", folder)
    path = folder / "levers.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["levers"]["rf_channels"]["states"]["1T"]["saving_w"] = 50.0       # 50 + 12 W > light sleep's 55
    raw["levers"]["bandwidth"]["states"]["100MHz"]["capacity"] = 0.9      # the full state keeps all
    raw["levers"]["bandwidth"]["states"]["40MHz"]["capacity"] = 0.0
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    with pytest.raises(PolicyError) as e:
        load_spec(folder)
    msg = str(e.value)
    assert "not less than light sleep's 55 W" in msg
    assert "the full state keeps capacity 1.0" in msg
    assert "bandwidth.40MHz: capacity must be in (0, 1]" in msg


def test_only_allow_rules_read_the_option(tmp_path):
    """Only the levers' allow rules may read opt.*; a sleep or restore rule that does is refused."""
    folder = tmp_path / "energy"
    shutil.copytree(ROOT / "policies" / "energy", folder)
    path = folder / "rules.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["carrier_sleep"]["enter"][1]["when"] = "n1.prb < opt.capacity"
    raw["capacity_levers"]["restore"][0]["when"] = "opt.saving_w > 0"
    path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    with pytest.raises(PolicyError) as e:
        load_spec(folder)
    assert "cs.prb_gate reads opt.*" in str(e.value)
    assert "only allow rules read the option" in str(e.value)


# ── the rules and the solver ─────────────────────────────────────────────────

def test_the_levers_are_off_by_default():
    """Without $multi_lever no lever rule runs; the shipped multi_lever policy turns them on."""
    assert not OFF["multi_lever"] and ON["multi_lever"]
    assert evaluate_levers(SPEC, _state({c: 20.0 for c in range(4)}), OFF) is None
    assert load_policy("policies/multi_lever.yaml").multi_lever


def test_a_cell_may_take_only_the_options_its_load_fits_in_with_headroom():
    """A cell may only take the options its load fits in with headroom; a busy, faulty or sleeping cell gets
    none, each with its rule.
    """
    out = evaluate_levers(SPEC, _state({0: 20.0, 1: 50.0, 2: 5.0, 3: 0.0}, sleeping=[3], faults=[2]), ON)
    # 20 % of the full carrier: below 60 % at capacity > 1/3 (1T/100MHz at 45 % fits, 2T/40MHz at 28 % not)
    assert [o.key for o in out.allowed[0]] == ["2T/100MHz", "4T/60MHz", "1T/100MHz", "2T/60MHz", "4T/40MHz"]
    assert [o.key for o in out.allowed[1]] == []                 # 50 %: no option leaves 60 % headroom
    assert out.allowed[2] == [] and out.blocked["cl.fault"] == [2]
    assert out.allowed[3] == [] and out.not_met["cl.awake"] == [3]
    assert out.not_met["cl.headroom"] == [1]


def test_the_solver_takes_the_option_that_saves_most_and_restores_under_load():
    """The solver picks the option that saves most, restores a cell under load, keeps a cell between the
    thresholds (hysteresis), ignores a gain below the minimum, and skips a cell on its way to sleep.
    """
    # measured on their 2T carriers (70 %): cell 1 at 85 %, cell 2 at 70 %, cell 3 at 30 %
    st = _state({0: 20.0, 1: 85.0 * 0.7, 2: 70.0 * 0.7, 3: 30.0 * 0.7},
                levers={1: {"rf_channels": "2T"}, 2: {"rf_channels": "2T"}, 3: {"rf_channels": "2T"}})
    out = evaluate_levers(SPEC, st, ON)
    plan = solve(out, ON)
    assert plan[0].option.key == "1T/100MHz" and plan[0].option.saving_w == 30.0
    assert [a["lever"] + "=" + a["state"] for a in plan[0].actions()] == ["rf_channels=1T"]
    assert plan[0].rule_ids == ("cl.awake", "cl.headroom")
    assert plan[1].restores and plan[1].option.key == "4T/100MHz" and plan[1].rule_ids == ("cl.restore_load",)
    assert 2 not in plan               # 70 % at 2T: between 60 and 80 %, it keeps its option (hysteresis)
    # cell 3: 30 % at 2T = 21 % of the full carrier, 1T/100MHz fits at 47 % and saves 10 W more
    assert plan[3].option.key == "1T/100MHz" and plan[3].before.key == "2T/100MHz"
    assert solve(out, {**ON, "lever_min_gain_w": 15.0}).get(3) is None     # 10 W is not enough
    assert 0 not in solve(out, ON, skip={0})                                # on its way to sleep


def test_a_surge_or_low_throughput_blocks_cuts_and_restores_the_reduced_cells():
    """A coming surge or throughput below intent blocks every cut and restores the cells already cut."""
    st = _state({0: 10.0, 1: 10.0, 2: 10.0, 3: 10.0}, levers={1: {"bandwidth": "60MHz"}}, surge=True)
    out = evaluate_levers(SPEC, st, ON)
    assert out.blocked["cl.surge"] == [0, 1, 2, 3] and not any(out.allowed.values())
    plan = solve(out, ON)
    assert list(plan) == [1] and plan[1].rule_ids == ("cl.restore_surge",)
    out = evaluate_levers(SPEC, _state({c: 10.0 for c in range(4)}, levers={2: {"rf_channels": "1T"}}, tp=4.0), ON)
    assert out.restore["cl.restore_qos"] == [2] and out.blocked["cl.throughput"] == [0, 1, 2, 3]


def test_the_rules_read_a_reduced_cells_load_on_its_full_carrier():
    """A cut cell's PRB is converted to a share of its full carrier before the rules compare it; cells without
    levers are left untouched.
    """
    from agent.energy_policy.state import full_carrier_load
    # 20 % measured on a carrier cut to 18 % is 3.6 % of the full carrier: what the sleep gate, the
    # load-shift check and the ops stages compare
    assert full_carrier_load({0: 20.0, 1: 20.0}, {0: {"n1_capacity": 0.18}, 1: {}}) == {0: 3.6, 1: 20.0}
    same = {0: 20.0}
    assert full_carrier_load(same, {0: {"n1_prb": 20.0}}) is same          # no capacity levers: untouched


# ── the menu and the replies ─────────────────────────────────────────────────

def _menu(levers_on: bool, now=None, allowed=None, restore=None):
    """The menu of a four-cell step (cell 3 asleep), with the levers' context or without it."""
    ctx = {"sleep_candidates": [0]}
    if levers_on:
        ctx["levers"] = {"now": now or {}, "allowed": allowed or {}, "restore": restore or {},
                         "allow_rules": ["cl.awake", "cl.headroom"]}
    return Menu.build(SPEC, ctx, range(4), sleeping=[3])


def _set(cell, lever, state):
    """A normalised set action for one lever."""
    return normalize({"cell_id": cell, "lever": lever, "state": state, "reason": "r"})


def test_without_the_switch_a_lever_action_is_not_on_the_menu():
    """With the levers off, a set action is refused by the menu."""
    kept, out = _menu(False).screen([_set(1, "rf_channels", "2T")])
    assert not kept and out[0]["rejected_by"] == "gr.on_menu" and "no lever 'rf_channels'" in out[0]["reason"]


def test_the_menu_checks_a_cells_lever_actions_together():
    """The menu checks a cell's set actions together: allowed options and restores pass with their rules; a
    cut with a sleep, on a sleeping cell, to an option not allowed, or to the state the cell is in is refused.
    """
    menu = _menu(True, now={2: {"rf_channels": "2T"}},
                 allowed={1: ["2T/100MHz", "1T/100MHz"], 2: ["1T/100MHz"]}, restore={2: ["cl.restore_load"]})
    kept, out = menu.screen([
        _set(1, "rf_channels", "1T"),                               # allowed
        _set(2, "rf_channels", "4T"),                               # a restore: always allowed
        _set(0, "rf_channels", "2T"), normalize({"action": "sleep", "cell_id": 0}),   # with its own sleep
        _set(3, "bandwidth", "60MHz"),                              # asleep
    ])
    by = {(a["cell_id"], a["action"]): a for a in kept}
    assert by[(1, "set")]["reduce"] and by[(1, "set")]["rule_ids"] == ["cl.awake", "cl.headroom"]
    assert not by[(2, "set")]["reduce"] and by[(2, "set")]["rule_ids"] == ["cl.restore_load"]
    assert (0, "sleep") in by
    why = {a["cell_id"]: a["reason"] for a in out}
    assert "put to sleep or woken this step" in why[0] and "asleep" in why[3]
    kept, out = menu.screen([_set(1, "rf_channels", "1T"), _set(1, "bandwidth", "40MHz")])
    assert not kept and {a["rejected_by"] for a in out} == {"gr.lever_allowed"}
    assert "1T/40MHz keeps 18%" in out[0]["reason"]
    kept, out = menu.screen([_set(2, "rf_channels", "2T")])
    assert "already at rf_channels 2T" in out[0]["reason"]


def test_the_lever_reply_reads_into_actions():
    """A Planner reply naming levers reads into set and sleep actions."""
    acts = read_planner('{"actions": [{"cell_id": 4, "lever": "rf_channels", "state": "2T", "reason": "x"},'
                        ' {"cell_id": 5, "lever": "carrier_sleep", "state": "sleep", "reason": "y"}]}')
    assert [(a["action"], a["lever"], a["state"]) for a in acts] == [("set", "rf_channels", "2T"),
                                                                    ("sleep", "carrier_sleep", "sleep")]


def test_the_code_validator_vetoes_cuts_below_intent():
    """When Sim 1 predicts throughput below intent, the Validator stand-in vetoes the cuts but not restores or
    wakes.
    """
    from agent.validator import ValidatorInput
    from experiments.tune_policy import RuleValidator
    acts = [{"action": "set", "cell_id": 1, "reduces_capacity": True},
            {"action": "set", "cell_id": 2, "reduces_capacity": False}, {"action": "wake", "cell_id": 3}]
    d = RuleValidator().decide(ValidatorInput(actions=acts, sim_summary="", sim_kpis={"avg_throughput_mbps": 4.9},
                                              intent_mbps=5.0))
    assert [r["cell_id"] for r in d["rejected"]] == [1]


# ── energy ───────────────────────────────────────────────────────────────────

def test_lever_energy_counts_reduced_awake_cells_and_symbol_shutdown_apart():
    """Energy counts each lever's saving on awake cut cells, the switching cost and symbol shutdown apart, and
    adds them to the sleep saving.
    """
    per_site = {"a": {"n1_sleeping": False, "n1_prb": 50.0, "n1_levers": {"rf_channels": "2T", "bandwidth": "60MHz"}},
                "b": {"n1_sleeping": False, "n1_prb": 0.0},
                "c": {"n1_sleeping": True, "n1_prb": 0.0, "n1_levers": {"rf_channels": "1T"}}}
    le = lever_energy(per_site, [("rf_channels", "2T"), ("bandwidth", "60MHz")])
    assert le["by_lever"] == {"rf_channels": pytest.approx(20 * 0.25 / 1000), "bandwidth": pytest.approx(8 * 0.25 / 1000)}
    assert le["switch_kwh"] == pytest.approx(0.001)
    assert le["symbol_kwh"] == pytest.approx((6.0 + 12.0) * 0.25 / 1000)
    e = step_energy(PowerModel(), {"light": 1}, 0, {}, 0.1, levers=le)
    sleep = (130 - 75) * 0.25 / 1000
    assert e["saved_kwh"] == pytest.approx(sleep + 28 * 0.25 / 1000 - 0.001, abs=1e-4)
    assert e["by_lever"]["carrier_sleep"] == pytest.approx(sleep, abs=1e-4) and "symbol_kwh" in e


def test_a_run_without_levers_saves_what_it_saved_before():
    """A run without levers reports the same saving as before plan step 5."""
    rows = [{"timestamp": "2026-12-11 02:00:00", "approved_actions": [{"action": "sleep", "cell_id": 0}],
             "post_kpis": {"sleeping_cells": 1, "per_site": {"a": {"n1_sleeping": True, "n1_prb": 0.0}}}}]
    e = episode_energy(rows)
    assert e["saved_kwh"] == pytest.approx((130 - 75) * 0.25 / 1000 - 0.002, abs=1e-3)
    assert e["by_lever"]["rf_channels"] == 0.0


# ── the backends ─────────────────────────────────────────────────────────────

def test_the_sim_wrapper_tracks_levers_and_a_sleep_resets_them():
    """The sim wrapper keeps each cell's lever states; a sleep or a restore to full clears them."""
    now = _levers_after({}, [_set(1, "rf_channels", "2T"), _set(2, "bandwidth", "40MHz")])
    assert now == {1: {"rf_channels": "2T"}, 2: {"bandwidth": "40MHz"}}
    now = _levers_after(now, [normalize({"action": "sleep", "cell_id": 1}), _set(2, "bandwidth", "100MHz")])
    assert now == {}


def test_the_mock_cut_raises_prb_and_costs_some_throughput():
    """On the mock a cut raises the cell's PRB by its capacity, keeps its users, leaves the neighbours alone
    and costs some throughput.
    """
    logging.disable(logging.INFO)
    from mock_rsg.scenario import Scenario
    scn = Scenario("t")
    out = {}
    for cap in (1.0, 0.45):
        sim = scn.simulation()
        sim.start()
        sim.command("set_capacity", cell="gNB01/N1/C1", capacity=cap)
        sim.run_for("10s")
        out[cap] = _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))
    full, cut = out[1.0], out[0.45]
    assert cut["per_site"]["gNB01/C1"]["n1_prb"] == pytest.approx(min(100.0, full["per_site"]["gNB01/C1"]["n1_prb"] / 0.45), abs=0.2)
    assert cut["per_site"]["gNB01/C2"]["n1_prb"] == full["per_site"]["gNB01/C2"]["n1_prb"]
    assert cut["per_site"]["gNB01/C1"]["n1_ues"] == full["per_site"]["gNB01/C1"]["n1_ues"]   # users stay
    assert cut["avg_throughput_mbps"] < full["avg_throughput_mbps"]


def test_ocudu_caps_go_to_the_du_as_prb_limits_and_prb_is_of_the_reduced_carrier():
    """On oCUDU a cut is sent to the DU as a PRB limit, the reported PRB is of the reduced carrier, a restore
    lifts the limit, and a new session reads the caps back from the DU.
    """
    logging.disable(logging.INFO)
    from ocudu_rsg.scenario import Scenario
    from ocudu_rsg.topology import load
    from ocudu_rsg.transport import FakeTransport
    topo = load()
    t = FakeTransport(topo)
    scn = Scenario(transport=t)
    scn.settle_s = scn.window_s = scn.unlock_s = 0.0
    cell = topo.n1[0]
    nof = topo.layers[cell.layer]["nof_prb"]

    def measure(cap):
        """One measurement with the first N1 cell at this cap (None: no cap command)."""
        sim = scn.simulation()
        sim.start()
        if cap is not None:
            sim.command("set_capacity", cell=cell.name, capacity=cap)
        sim.run_for("1s")
        return _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))["per_site"]

    full = measure(None)
    cut = measure(0.45)
    limits = [c for c in t.log if c.get("cmd") == "cell_limits_set"]
    assert limits[-1]["cells"] == [{"cell": cell.du_index, "dl_max_rbs": round(nof * 0.45), "ul_max_rbs": 0,
                                    "max_ue_grants": 0}]
    key = f"{cell.name.split('/')[0]}/{cell.name.split('/')[2]}"
    assert cut[key]["n1_prb"] > full[key]["n1_prb"]                         # the same users on fewer PRBs
    assert scn.caps == {cell.name: 0.45}
    measure(None)                                                           # back to full: the cap is lifted
    assert t.log[-1 if t.log[-1].get("cmd") == "cell_limits_set" else -2]["cmd"] == "cell_limits_set"
    assert [c for c in t.log if c.get("cmd") == "cell_limits_set"][-1]["cells"][0]["dl_max_rbs"] == 0
    assert scn.caps == {}
    assert Scenario(transport=t).caps == {}                                 # read back from the DU


def test_a_backend_without_capacity_levers_refuses_set_actions(capsys):
    """VIAVI can only switch cells: a set action on a backend without set_capacity fails loudly."""
    logging.disable(logging.INFO)
    from experiments.common import make_sim_fns
    from mock_rsg.scenario import Scenario
    scn = Scenario("t")
    scn.capacity_levers = False                     # as VIAVI's Scenario
    sim_test, _, _ = make_sim_fns(scn)
    sim_test([normalize({"action": "sleep", "cell_id": 0})])      # switching cells still works
    with pytest.raises(RuntimeError, match="need the mock or oCUDU backend"):
        sim_test([_set(0, "rf_channels", "2T")])


def test_the_mock_wrapper_reports_the_reduced_cells_options():
    """The wrapper reports each cut cell's lever states and capacity, replays them on the next Sim 1, and a
    sleep then a wake brings the cell back at full capacity.
    """
    logging.disable(logging.INFO)
    from experiments.common import make_sim_fns
    from mock_rsg.scenario import Scenario
    sim_test, sim_apply, _ = make_sim_fns(Scenario("t"))
    _, k = sim_apply([_set(2, "rf_channels", "2T"), _set(2, "bandwidth", "60MHz")])
    site = sorted(k["per_site"])[2]
    assert k["per_site"][site]["n1_levers"] == {"rf_channels": "2T", "bandwidth": "60MHz"}
    assert k["per_site"][site]["n1_capacity"] == pytest.approx(0.42)
    _, k = sim_test([])                                                # replayed on the next run
    assert k["per_site"][site]["n1_capacity"] == pytest.approx(0.42)
    _, k = sim_apply([normalize({"action": "sleep", "cell_id": 2})])
    assert "n1_levers" not in k["per_site"][site]
    _, k = sim_apply([normalize({"action": "wake", "cell_id": 2})])
    assert "n1_levers" not in k["per_site"][site]                      # back from sleep at full capacity


def test_a_multi_lever_day_cuts_restores_and_replays_step_for_step(tmp_path, monkeypatch):
    """The stand-in day with the levers on: the lever prompts, cuts from the solver's plan, energy
    by lever, and the replay of its own policy matching at every step (lever plans included)."""
    import json
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from agent.energy_policy.replay import replay
    from agent.ops import OpsConfig
    from experiments.common import connect_scenario
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator

    pol = load_policy("policies/multi_lever.yaml")
    rows = run(connect_scenario(""), "5 Mbps", 48, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig(), policy=pol)
    assert rows[0]["planner_prompt"] == "planner.v3" and rows[0]["validator_prompt"] == "validator.v2"
    sets = [a for r in rows for a in r["approved_actions"] if a["action"] == "set"]
    assert sets and all(a["rule_ids"] for a in sets) and any(a["reduce"] for a in sets)
    assert any(r["tool_blocks"].get("lever_plan") for r in rows)
    assert any("SET capacity" in r["tool_context_text"] for r in rows)
    reduced = [r for r in rows if any(s.get("n1_levers") for s in (r.get("post_kpis") or {}).get("per_site", {}).values())]
    assert reduced
    e = episode_energy(rows)
    assert e["by_lever"]["rf_channels"] > 0 and e["symbol_kwh"] > 0
    (tmp_path / "iterations.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows))
    from agent.policy import DEFAULT_POLICY, policy_record
    assert policy_record(DEFAULT_POLICY) == {"name": "default", **{k: getattr(DEFAULT_POLICY, k) for k in
                                                                   ("prb_sleep_threshold", "prb_sleep_threshold_peak",
                                                                    "throughput_headroom", "surge_ratio",
                                                                    "overload_threshold_pct")}}
    assert policy_record(pol)["multi_lever"] is True              # what the runner records
    (tmp_path / "run_config.json").write_text(json.dumps({"intent": "5 Mbps", "backend": "mock",
                                                          "policy": policy_record(pol),
                                                          "ops": {**OpsConfig().__dict__}}))
    same = replay(tmp_path)
    assert not any(same["steps_differing"].values()), same["examples"]
