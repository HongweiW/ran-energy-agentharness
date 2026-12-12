"""
Harness policy: one run's values for the sleep-candidate thresholds.

The defaults, bounds and meaning of every value are in
policies/energy/parameters.yaml (the policy folder, agent/energy_policy);
this dataclass is the per-run view of them. A file passed with --policy
(policies/tuned*.yaml, written by experiments/tune_policy.py) overrides some,
and the run records them, so a result can be tied to its thresholds.

Deliberately NOT tunable: fault blocking, certified datasets, the
digital-twin test, the Validator's veto, and wake actions always being
allowed. They are rules marked fixed in policies/energy/rules.yaml or code
in agent/harness.py. An optimiser rewarded on energy would otherwise learn to
weaken them.

Role in the blueprint: agent/context.py reads every threshold from a Policy;
experiments/tune_policy.py searches SEARCH_SPACE on the mock RSG and writes
policies/tuned*.yaml with save_policy; the runners load one with --policy and
record its values in the run metadata, so a result can be tied to the exact
thresholds that produced it.
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

import yaml

from agent.energy_policy import default_spec

POLICIES_DIR = Path(__file__).parent.parent / "policies"
_SPEC = default_spec()
_P = _SPEC.defaults()


@dataclass(frozen=True)
class Policy:
    """One run's thresholds (policies/energy/parameters.yaml explains each).
    Frozen so a run can't change its own policy mid-way; derive variants with
    dataclasses.replace."""
    name: str = "default"
    prb_sleep_threshold: float = _P["prb_sleep_threshold"]
    prb_sleep_threshold_peak: float = _P["prb_sleep_threshold_peak"]
    throughput_headroom: float = _P["throughput_headroom"]
    surge_ratio: float = _P["surge_ratio"]
    overload_threshold_pct: float = _P["overload_threshold_pct"]
    # not tuned: a property of the network; for_backend() fills it in for oCUDU
    coverage_capacity_ratio: float = _P["coverage_capacity_ratio"]
    # not tuned: the Planner prompt's soft N12 rule (agent/prompts/planner.v2.md)
    planner_skip_n12_prb_pct: float = _P["planner_skip_n12_prb_pct"]
    # the peak-price gate, off since plan step 4
    widen_gate_at_peak: bool = _P["widen_gate_at_peak"]
    # the user- and service-aware rules (rules.yaml group user_aware), off by default
    user_aware: bool = _P["user_aware"]
    ue_sleep_max: float = _P["ue_sleep_max"]
    ul_prb_sleep_threshold: float = _P["ul_prb_sleep_threshold"]
    pair_prb_max: float = _P["pair_prb_max"]
    prb_exit_offset: float = _P["prb_exit_offset"]
    pair_ue_max: float = _P["pair_ue_max"]
    ue_exit_offset: float = _P["ue_exit_offset"]
    voice_ues_max: int = _P["voice_ues_max"]
    n1_only_share_max: float = _P["n1_only_share_max"]
    co_coverage_min: float = _P["co_coverage_min"]
    # the capacity levers (rules.yaml capacity_levers, levers.yaml rf_channels / bandwidth), off by default
    multi_lever: bool = _P["multi_lever"]
    lever_load_max: float = _P["lever_load_max"]
    lever_restore_prb: float = _P["lever_restore_prb"]
    lever_min_gain_w: float = _P["lever_min_gain_w"]
    # the per-cell forecast and policy (rules.yaml group per_cell, the scoped guard, ops per cell), off by default
    per_cell: bool = _P["per_cell"]
    forecast_band: float = _P["forecast_band"]
    forecast_tol: float = _P["forecast_tol"]
    forecast_window: int = _P["forecast_window"]
    sector_floor_mbps: float = _P["sector_floor_mbps"]
    # the agentic layer (plan step 7): the solver decides normal steps, the Planner agent the exceptions
    agentic: bool = _P["agentic"]
    agent_max_tool_calls: int = _P["agent_max_tool_calls"]
    # freshness of the inputs (plan step 10): set per deployment, from the feeds' heartbeat and report periods
    max_alarm_age_s: float = _P["max_alarm_age_s"]
    max_pm_age_s: float = _P["max_pm_age_s"]
    # memory across days (plan step 11, agent/memory.py): read from the store when the run starts
    memory: bool = _P["memory"]                 # the rules of group memory; on when the run has a store
    memory_days: int = _P["memory_days"]
    max_past_rollbacks: int = _P["max_past_rollbacks"]
    memory_window_h: float = _P["memory_window_h"]
    max_past_late_wakes: int = _P["max_past_late_wakes"]
    max_twin_err_prb: float = _P["max_twin_err_prb"]


DEFAULT_POLICY = Policy()

# Tuning bounds: the parameters marked tune in parameters.yaml, with their
# bounds. The safety floors are part of the bounds: the headroom never goes
# below 1.0 (sleeping while already under intent), and neighbours are never
# allowed past 95% load.
SEARCH_SPACE: dict[str, tuple[float, float]] = {
    name: (float(p.bounds[0]), float(p.bounds[1])) for name, p in _SPEC.params.items() if p.tune
}


def tunable_params(policy: Policy) -> dict[str, float]:
    """Only the tuned numbers (no name), for run metadata and the tuner's trial log."""
    return {k: getattr(policy, k) for k in SEARCH_SPACE}


def policy_record(policy: Policy) -> dict:
    """The policy as a run_config.json records it: the name, the tuned numbers, and every other field
    that is not the default (multi_lever, user_aware ...), so a replay rebuilds the policy the run used.
    A default policy records only the name and the tuned numbers, as before plan step 5."""
    tuned = tunable_params(policy)
    rest = {f.name: getattr(policy, f.name) for f in fields(Policy)
            if f.name != "name" and f.name not in tuned and getattr(policy, f.name) != getattr(DEFAULT_POLICY, f.name)}
    return {"name": policy.name, **tuned, **rest}


def check(policy: Policy) -> Policy:
    """Raise ValueError if a value is outside its bounds in parameters.yaml (the
    safety floors) or a constraint there fails."""
    values = {f.name: getattr(policy, f.name) for f in fields(Policy) if f.name != "name"}
    _SPEC.check_values(values, f"policy {policy.name!r}")
    return policy


def for_backend(policy: Policy | None) -> Policy:
    """The policy with coverage_capacity_ratio filled in for the RAN backend,
    when it is 0 (off) and RAN_BACKEND=ocudu: there a sleeping N1 cell's users
    move to its own sector's N12 cell (ocudu_rsg/traffic.py), so the ratio is
    the topology's N1 / N12 DL capacity (4.0). Mock and VIAVI keep it off: the
    mock spreads N12 load over the whole network, where a per-sector check
    only blocks sleeps (tests/test_calibration.py). A ratio set in the policy
    file is kept as it is."""
    policy = policy or DEFAULT_POLICY
    if policy.coverage_capacity_ratio > 0 or os.getenv("RAN_BACKEND", "").strip().lower() != "ocudu":
        return policy
    from ocudu_rsg.topology import load
    layers = load().layers
    ratio = float(layers["N1"]["dl_capacity_mbps"]) / float(layers["N12"]["dl_capacity_mbps"])
    return replace(policy, coverage_capacity_ratio=round(ratio, 3))


def load_policy(path: str | Path | None) -> Policy:
    """The policy in a YAML file, or the default when path is None."""
    if path is None:
        return DEFAULT_POLICY
    data = yaml.safe_load(Path(path).read_text()) or {}
    known = {f.name for f in fields(Policy)}
    unknown = set(data) - known - {"meta"}
    if unknown:
        raise ValueError(f"{path}: unknown policy fields {sorted(unknown)}")
    values = {k: v for k, v in data.items() if k in known}
    values.setdefault("name", Path(path).stem)
    return check(replace(DEFAULT_POLICY, **values))


def save_policy(policy: Policy, path: str | Path, meta: dict | None = None) -> None:
    """Write a policy YAML (used by tune_policy.py for policies/tuned*.yaml).

    meta (e.g. trial count, score, calibration source) is stored under a
    "meta" key that load_policy accepts and ignores.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(policy)
    if meta:
        data["meta"] = meta
    path.write_text(yaml.safe_dump(data, sort_keys=False, width=100))
