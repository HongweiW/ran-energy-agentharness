"""
Full agent harness — VTZ-cycle variant.

Each iteration runs with a virtual timestamp advanced by 15 minutes, covering a
full 24-hour traffic cycle across 96 iterations.  The traffic profile (UE count)
for every simulation is selected from the virtual clock — Night / Morning /
Evening etc. — so KPIs vary meaningfully across iterations rather than staying
fixed at whatever the wall-clock hour happens to be.

Dual-LLM closed loop (Planner + Validator) with VIAVI AI RSG +
all five additional tools active.

Pass --discover to let the Planner choose its own data from the catalog
(data/synthetic/catalog.yaml) before the first cycle, and --policy to run with
tuned thresholds (experiments/tune_policy.py).

Defaults since 2026-12-11 (ENERGY_SAVING_PLAN.md step 1): the commercial ops
layer is on (--ops policies/ops_commercial.yaml; --ops none turns it off), LLM
failures fail closed (--fallback safe; agent/safety.py) and the Planner uses
prompt planner.v2. --legacy reproduces the runs made before: no ops layer,
--fallback permissive, prompt planner.v1. Chosen datasets with a certified
role (e.g. maintenance_windows, a cell_blocker) are read by their role reader
(agent/roles.py) instead of a tool.

Run:
    python experiments/full_harness_vtzcycle.py --intent "3 Mbps" --iterations 96

A run that stops early (e.g. an RSG outage) continues in its own folder with
the same arguments plus --resume output/<run folder>.

Role in the blueprint: the main runner for the proposed system and its
variants (ablation via --tools, Discovery via --discover, Tuned via
--policy). Its run() is also the episode function for the offline studies:
experiments/tune_policy.py and experiments/maintenance_scenario.py call it on
the mock RSG with code stand-ins for the two LLMs.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

import pandas as pd

from agent.harness import AgentHarness
from agent.context import ALL_TOOLS
from agent.catalog import load_catalog
from agent.discovery import add_discovery_args, discover, resolve
from agent.policy import DEFAULT_POLICY, Policy, load_policy, policy_record, tunable_params
from agent.ops import config_dict, load_ops
from agent.planner import LEGACY_SYSTEM_PROMPT, prompt_id
from agent.safety import PERMISSIVE, SafetyConfig
from experiments.common import (
    Resume,
    add_resume_arg,
    apply_job_arguments,
    load_resume,
    connect_scenario,
    get_llm,
    get_validator_llm,
    make_run_dir,
    make_sim_fns,
    save_run_config,
    append_result,
    _kpi_to_text_viavi,
)


DEFAULT_OPS = str(Path(__file__).resolve().parent.parent / "policies" / "ops_commercial.yaml")


def run(
    scenario,
    operator_intent: str,
    n_iterations: int,
    enabled_tools: frozenset[str] = ALL_TOOLS,
    condition_name: str = "full_harness_vtzcycle",
    model: str | None = None,
    validator_model: str | None = None,
    run_dir=None,
    planner_model_id: str = "",
    validator_model_id: str = "",
    policy: Policy | None = None,
    llm=None,
    validator_llm=None,
    verbose: bool = True,
    bindings: dict[str, dict] | None = None,
    resume: Resume | None = None,
    ops=None,
    safety: SafetyConfig | None = None,
    planner_prompt: str | None = None,
    agents: frozenset[str] | set[str] = frozenset(),
    intents=None,
    governance=None,
    sources=None,
    memory=None,
) -> list[dict]:
    """Run n_iterations 15-minute steps of the closed loop; return the log rows.

    Each step: set the virtual clock, read the current state (sim_test_fn([])
    replays the accumulated sleep state), compute reactive wake candidates,
    run one harness iteration, and append the row (with qos_violated) to
    run_dir/iterations.jsonl when run_dir is given. Returns harness.summary(),
    which lacks the extra fields added to the appended rows.

    ops / safety / planner_prompt: None means no ops layer, fail closed and
    the current Planner prompt (the CLI's --legacy passes the old ones).
    agents: the sub-agents switched on (agent/subagents: explainer, investigator).
    intents: the operator's structured intents (agent/intent.IntentSet, plan step 8); their network
    floor, if they set one, replaces operator_intent, and they are checked again against the
    network's sectors at the first step.
    governance: an agent/governance.GovernanceConfig (plan step 9); its approvals, operator events and
    audit log live in run_dir/governance/ (in memory without a run_dir).
    sources: a checked sources config (tools/sources.load_sources, plan step 10): live feeds in place of a
    tool's synthetic file; every tool it does not name reads its file as before.
    memory: the record read from the memory store when the run started (memory_start, plan step 11); on
    oCUDU the twin starts from the capacities it kept. The twin's capacities at the end go to
    run_dir/twin_capacity.json, for the store.
    """
    loop = DayLoop(scenario, operator_intent, enabled_tools, condition_name, model, validator_model, run_dir,
                   planner_model_id, validator_model_id, policy, llm, validator_llm, verbose, bindings, resume, ops,
                   safety, planner_prompt, agents, intents, governance, sources, memory)
    for i in range(loop.first, n_iterations):
        loop.step(i)
    return loop.finish()


class DayLoop:
    """One network's closed loop, one 15-minute step at a time: run() above, and one loop per cluster in
    experiments/scale_day.py (plan step 12). The arguments are run()'s."""

    def __init__(self, scenario, operator_intent: str, enabled_tools: frozenset[str] = ALL_TOOLS,
                 condition_name: str = "full_harness_vtzcycle", model: str | None = None,
                 validator_model: str | None = None, run_dir=None, planner_model_id: str = "",
                 validator_model_id: str = "", policy: Policy | None = None, llm=None, validator_llm=None,
                 verbose: bool = True, bindings: dict[str, dict] | None = None, resume: Resume | None = None,
                 ops=None, safety: SafetyConfig | None = None, planner_prompt: str | None = None,
                 agents: frozenset[str] | set[str] = frozenset(), intents=None, governance=None, sources=None,
                 memory=None) -> None:
        """Build the loop for one network: the simulator functions over the scenario (replaying a resumed
        run's actions), the AgentHarness with the run's policy, ops, safety, agents, intents, governance, live
        sources and memory record, the oCUDU twin's calibration from memory, the day's virtual midnight, and
        the trace attributes every exported step carries. An intent file's network floor replaces
        operator_intent.
        """
        if intents is not None and intents.network_mbps() is not None:
            operator_intent = f"{intents.network_mbps():g} Mbps"
        # llm / validator_llm let the policy tuner pass stand-ins instead of endpoints
        llm           = llm or get_llm(model)
        validator_llm = validator_llm or get_validator_llm(validator_model)
        self.sim_test_fn, sim_apply_fn, self.set_virtual_ts = make_sim_fns(
            scenario, replay_actions=resume.applied if resume else None)

        self.harness = AgentHarness(
            llm=llm,
            sim_test_fn=self.sim_test_fn,
            sim_apply_fn=sim_apply_fn,
            operator_intent=operator_intent,
            enabled_tools=enabled_tools,
            validator_llm=validator_llm,
            policy=policy,
            bindings=bindings,
            ops=ops,
            safety=safety,
            planner_system_prompt=planner_prompt,
            agents=agents,
            intents=intents,
            governance=_governance(governance, run_dir),
            sources=_sources(sources),
            memory=memory,
        )
        self.twin = getattr(scenario, "twin", None) if getattr(scenario, "live", False) else None
        if self.twin is not None and (memory or {}).get("twin_capacity"):    # yesterday's calibration (step 11)
            self.twin.capacity.update({k: float(v) for k, v in memory["twin_capacity"].items()
                                       if k in self.twin.capacity})
        # midnight today (or the resumed run's); iterations advance virtually
        self.ts = resume.base_ts if resume else pd.Timestamp.now().normalize()
        self.first = resume.done if resume else 0
        self.operator_intent, self.intents, self.run_dir, self.verbose = operator_intent, intents, run_dir, verbose
        self.condition_name, self.planner_model_id, self.validator_model_id = \
            condition_name, planner_model_id, validator_model_id
        self.harness.trace_attrs = {"run": Path(run_dir).name if run_dir else None, "condition": condition_name}

    def step(self, i: int) -> dict:
        """Step i (0-based): measure, run one harness iteration, log it. Returns the log row."""
        harness = self.harness
        virtual_ts = self.ts + pd.Timedelta(minutes=15 * i)

        # Set virtual timestamp so all sim calls use the right traffic profile
        self.set_virtual_ts(virtual_ts)

        # Get current network state including accumulated sleep history.
        # sim_test_fn([]) replays cell_sleep_state so the Planner sees which
        # cells are sleeping and can propose wake actions when load increases.
        _, kpis = self.sim_test_fn([])

        site_keys      = sorted(kpis["per_site"].keys())
        cell_ids       = list(range(len(site_keys)))
        utilization    = {j: kpis["per_site"][k]["n1_prb"] for j, k in enumerate(site_keys)}
        kpi_summary    = _kpi_to_text_viavi(kpis)
        sleeping_ids   = [j for j, k in enumerate(site_keys) if kpis["per_site"][k]["n1_sleeping"]]
        if self.intents is not None and i == self.first:
            from agent.intent import load as load_intents
            load_intents(self.intents.to_dict(), sectors=site_keys)    # IntentError: a scope this network lacks

        # Reactive wake candidates: sleeping cells when QoS is already below intent.
        # The forecast tool also adds proactive wake guidance when a surge is imminent.
        intent_mbps = float(self.operator_intent.split()[0])
        wake_cands = sorted(
            sleeping_ids,
            key=lambda j: kpis["per_site"][site_keys[j]]["n12_prb"],
            reverse=True,
        ) if kpis.get("avg_throughput_mbps", 0) < intent_mbps else []

        result = harness.run_iteration(
            iteration=i + 1,
            timestamp=virtual_ts,
            kpi_summary=kpi_summary,
            cell_ids=cell_ids,
            current_utilization=utilization,
            static_wake_candidates=wake_cands or None,
            sleeping_cell_ids=sleeping_ids,
            current_throughput_mbps=kpis.get("avg_throughput_mbps"),
            pre_kpis=kpis,
        )
        r_dict = result.to_dict()
        r_dict["condition"]        = self.condition_name
        r_dict["planner_model"]    = self.planner_model_id
        r_dict["validator_model"]  = self.validator_model_id
        r_dict["kpi_summary"]      = kpi_summary

        post_tp  = (r_dict["post_kpis"].get("avg_throughput_mbps")
                    or kpis.get("avg_throughput_mbps", 0))
        sleeping = (r_dict["post_kpis"].get("sleeping_cells",
                    kpis.get("sleeping_cells", 0)))
        total    = r_dict["post_kpis"].get("total_cells", kpis.get("total_cells", 42))
        violated = post_tp < intent_mbps
        r_dict["qos_violated"] = violated

        qos_tag = "✗ QoS VIOLATION" if violated else "✓"
        if self.verbose:
            print(
                f"  [iter {i+1:>3}] proposed={len(result.proposed_actions)}  "
                f"approved={len(result.approved_actions)}  "
                f"rejected={len(result.rejected_actions)}  "
                f"tp={post_tp:.2f} Mbps  sleeping={sleeping}/{total}  {qos_tag}"
            )

        if self.run_dir is not None:
            append_result(self.run_dir, r_dict)
        return r_dict

    def finish(self) -> list[dict]:
        """The end of the run: the twin's capacities to run_dir (oCUDU), and harness.summary()."""
        if self.twin is not None and self.run_dir is not None:
            (Path(self.run_dir) / "twin_capacity.json").write_text(
                json.dumps(self.twin.capacity, indent=1, sort_keys=True))
        from agent import otlp
        stats = otlp.flush()                 # the exported traces (plan step 13), when export is on
        if stats and self.verbose:
            print(f"  traces to {otlp.endpoint()}: {stats}")
        summary = self.harness.summary()
        for r in summary:
            r["condition"] = self.condition_name
        return summary


def memory_start(db: str | None, run_dir: Path, policy: Policy, resume=None) -> dict | None:
    """--memory DB (plan step 11): the record of the network's last $memory_days days, read once and kept in
    run_config.json (`memory`). A resumed run keeps the record it started with."""
    if not db:
        return None
    if resume is not None:
        return (resume.config.get("memory") or {}).get("record")
    from agent.memory import Memory, network_of
    cfg_path = Path(run_dir) / "run_config.json"
    cfg = json.loads(cfg_path.read_text())
    mem = Memory(db)
    try:
        record = mem.record(network_of(cfg), int(policy.memory_days))
    finally:
        mem.close()
    cfg["memory"] = {"db": str(db), "record": record}
    cfg_path.write_text(json.dumps(cfg, indent=2))
    print(f"  memory: {record['days']} past day(s) of {record['network']} from {db}")
    return record


def memory_end(db: str | None, run_dir: Path) -> None:
    """The finished run becomes the network's newest day in the store."""
    if not db:
        return
    from agent.memory import Memory
    mem = Memory(db)
    try:
        day = mem.ingest(run_dir)
    finally:
        mem.close()
    rb = sum(len(s["rollbacks"]) for s in day["sectors"].values())
    print(f"  memory: the run is now the newest day of {day['network']} in {db} ({rb} rollback(s))")


SUBAGENTS = frozenset({"explainer", "investigator"})


def _sources(cfg):
    """The live data-source adapters for a checked sources config (None without one)."""
    if not cfg:
        return None
    from tools.sources import build
    return build(cfg, Path(__file__).resolve().parent.parent)


def load_sources_file(path: str | None):
    """--sources FILE -> the checked config (None without one); a bad file stops the run."""
    if not path:
        return None
    from tools.sources import SourcesError, load_sources
    try:
        return load_sources(path)
    except SourcesError as e:
        raise SystemExit(f"--sources {path}: rejected\n  " + "\n  ".join(str(e).splitlines()))


def _governance(cfg, run_dir):
    """The run's Governance from a checked config, writing under run_dir (None without one)."""
    if cfg is None:
        return None
    from agent.governance import Governance
    return Governance(cfg, run_dir)


def load_governance_file(path: str | None):
    """--governance FILE -> the checked GovernanceConfig (None without one); a bad config stops the run."""
    if not path:
        return None
    from agent.governance import GovernanceError, load_governance
    try:
        return load_governance(path)
    except GovernanceError as e:
        raise SystemExit(f"--governance {path}: rejected\n  " + "\n  ".join(str(e).splitlines()))


def load_intent_file(path: str | None):
    """--intents FILE -> the checked IntentSet (None without one); a rejected set stops the run."""
    if not path:
        return None
    from agent.intent import CELLS, IntentError, load
    backend = os.getenv("RAN_BACKEND", "mock").lower()
    try:
        s = load(path, backend if backend in CELLS else None)
    except IntentError as e:
        raise SystemExit(f"--intents {path}: rejected\n  " + "\n  ".join(str(e).splitlines()))
    for w in s.warnings:
        print(f"  intents: {w}")
    return s


def parse_agents(text: str) -> frozenset[str]:
    """--agents explainer,investigator -> the set; an unknown name stops the run."""
    names = frozenset(n.strip() for n in (text or "").split(",") if n.strip())
    if names - SUBAGENTS:
        raise SystemExit(f"--agents: unknown {sorted(names - SUBAGENTS)}; known: {sorted(SUBAGENTS)}")
    return names


def main():
    """CLI: resolve tools/discovery/policy, name the condition, record
    run_config.json and run. The condition label encodes the variant
    (full / ablation_<tools> / discovery, plus _<policy>) and is what the
    analysis notebook groups by."""
    load_dotenv(find_dotenv(), override=True)
    apply_job_arguments()
    parser = argparse.ArgumentParser(
        description="Full agent harness — VTZ-cycle variant"
    )
    parser.add_argument("--intent",     default="3 Mbps")
    parser.add_argument("--iterations", type=int, default=int(os.environ.get("ITER", 96)))
    parser.add_argument("--rsg-host",   default=os.getenv("RSG_HOST", ""))
    parser.add_argument("--model",      default=None,
                        help="Planner model ID (e.g. nvidia/nemotron-3-super-120b-a12b). "
                             "Defaults to LLM_MODEL env var.")
    parser.add_argument("--validator-model", default=None,
                        help="Validator model ID. Defaults to --model when omitted (same model for both).")
    parser.add_argument(
        "--tools", nargs="*", default=list(ALL_TOOLS), choices=list(ALL_TOOLS),
        help="Subset of tools to enable (default: all).  Use for ablation runs.",
    )
    add_discovery_args(parser)
    parser.add_argument(
        "--policy", default=None,
        help="Policy file with the harness thresholds (e.g. policies/tuned.yaml). Default: built-in values.",
    )
    parser.add_argument(
        "--ops", default=DEFAULT_OPS,
        help="Operations layer config: change control, sleep depth and energy in kWh, verification "
             "and rollback (agent/ops.py). Default: policies/ops_commercial.yaml; 'none' turns it off.",
    )
    parser.add_argument(
        "--fallback", choices=["safe", "permissive"], default=None,
        help="What an LLM failure does (agent/safety.py): safe (default) fails closed, permissive "
             "keeps the old fail-open behaviour.",
    )
    parser.add_argument(
        "--legacy", action="store_true",
        help="Reproduce the runs made before 2026-12-11: no ops layer, --fallback permissive, "
             "Planner prompt planner.v1.",
    )
    parser.add_argument(
        "--sources", default=None,
        help="live data in place of a tool's synthetic file (tools/sources.py, e.g. "
             "policies/sources/ves_alarms.yaml: alarms from a VES spool).",
    )
    parser.add_argument(
        "--memory", default=None,
        help="a memory store (agent/memory.py, e.g. output/memory/mock.sqlite): the run reads its network's "
             "last $memory_days days when it starts and is added as the newest day when it ends.",
    )
    parser.add_argument(
        "--governance", default=None,
        help="autonomy levels, approvals and the audit log (agent/governance.py, e.g. "
             "policies/governance/recommend.yaml for shadow mode).",
    )
    parser.add_argument(
        "--intents", default=None,
        help="structured intents (agent/intent.py, e.g. policies/intents/downtown_day.yaml): per-area floors "
             "and an energy target; checked before the run (python -m agent.intent check FILE).",
    )
    parser.add_argument(
        "--agents", default="",
        help="Sub-agents to switch on, comma-separated (agent/subagents): explainer, investigator.",
    )
    add_resume_arg(parser)
    args, _ = parser.parse_known_args()
    policy = load_policy(args.policy)
    ops_path = None if args.legacy or str(args.ops).lower() == "none" else args.ops
    ops = load_ops(ops_path)
    fallback = args.fallback or ("permissive" if args.legacy else "safe")
    safety = PERMISSIVE if fallback == "permissive" else SafetyConfig()
    planner_prompt = LEGACY_SYSTEM_PROMPT if args.legacy else None
    intents = load_intent_file(args.intents)
    governance = load_governance_file(args.governance)
    sources = load_sources_file(args.sources)

    enabled    = frozenset(args.tools)
    discovery  = None
    resume     = load_resume(args.resume, {"intent": args.intent, "iterations": args.iterations,
                                           "policy": policy_record(policy)}) \
        if args.resume else None
    if args.discover:
        saved = (resume.config.get("discovery") if resume else None)
        if saved:   # keep the datasets the run chose, without asking the LLM again
            discovery = resolve([{"dataset": n, "reason": saved.get("reasons", {}).get(n, "")}
                                 for n in saved["selected"]], load_catalog(args.catalog))
        else:
            discovery = discover(get_llm(args.model), args.intent, load_catalog(args.catalog))
        enabled   = discovery.enabled_tools
        print(discovery.summary())
    model_slug = args.model.split("/")[-1] if args.model else os.getenv("LLM_MODEL", "llm").split("/")[-1]
    if discovery is not None:
        label = "discovery_harness_vtzcycle"
    else:
        label = (
            "full_harness_vtzcycle"
            if enabled == ALL_TOOLS
            else "ablation_vtzcycle_" + "_".join(sorted(enabled))
        )
    if policy != DEFAULT_POLICY:
        label += f"_{policy.name}"
    if ops is not None:
        label += f"_ops-{ops.name}"
    if intents is not None:
        label += "_intents"
    if governance is not None:
        label += f"_gov-{governance.name}"
    if sources:
        label += "_live-" + "-".join(sorted(sources))
    if args.memory:
        label += "_memory"
    condition  = f"{label}__{model_slug}"

    planner_id   = args.model or os.getenv("LLM_MODEL", "")
    validator_id = args.validator_model or os.getenv("VALIDATOR_MODEL", "") or planner_id

    if resume and resume.config.get("condition") != condition:
        raise SystemExit(f"--resume: the run is {resume.config.get('condition')!r}, "
                         f"these arguments make {condition!r}")

    scenario = connect_scenario(args.rsg_host)
    run_dir  = resume.run_dir if resume else make_run_dir(label, model_slug)

    val_slug = validator_id.split("/")[-1] if validator_id else model_slug  # same resolution as get_validator_llm

    if not resume:   # a resumed run keeps its own run_config.json
        save_run_config(run_dir, {
            "condition":       condition,
            "planner_model":   planner_id,
            "validator_model": validator_id,
            "intent":          (f"{intents.network_mbps():g} Mbps" if intents is not None
                                and intents.network_mbps() is not None else args.intent),
            "iterations":      args.iterations,
            "tools":           sorted(enabled),
            "policy":          policy_record(policy),
            **({"ops": config_dict(ops)} if ops is not None else {}),
            **({"discovery": discovery.to_dict()} if discovery is not None else {}),
            "fallback":        fallback,
            "planner_prompt":  prompt_id(planner_prompt),
            **({"intents": intents.to_dict()} if intents is not None else {}),
            **({"governance": governance.to_dict()} if governance is not None else {}),
            **({"sources": sources} if sources else {}),
        })

    print(f"Running: {condition}")
    print(f"  planner={model_slug}  validator={val_slug}  tools={sorted(enabled)}  intent='{args.intent}'  iterations={args.iterations}")
    print(f"  Saving incrementally to: {run_dir}")

    memory = memory_start(args.memory, run_dir, policy, resume)
    run(scenario, args.intent, args.iterations, enabled, condition, args.model,
        args.validator_model, run_dir=run_dir,
        planner_model_id=planner_id, validator_model_id=validator_id, policy=policy,
        bindings=discovery.bindings if discovery is not None else None, resume=resume, ops=ops,
        safety=safety, planner_prompt=planner_prompt, agents=parse_agents(args.agents),
        intents=intents, governance=governance, sources=sources, memory=memory)
    memory_end(args.memory, run_dir)


if __name__ == "__main__":
    main()
