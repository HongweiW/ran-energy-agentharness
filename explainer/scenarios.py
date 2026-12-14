"""The scenarios the harness explainer runs, the networks it runs them on, and what is new since the baseline.

Role in the harness: the catalogue of explainer/ (the hw-code-explainer kit). Each scenario is one 15-minute
step of experiments/full_harness_vtzcycle.DayLoop, chosen because a decision changes there, with the lead-in
steps that bring the network and the ops layer to that point. step.py runs it and records the trace;
server.py and export.py serve this catalogue to the page. Nothing here changes how the harness decides.

A scenario:
  time      the explained step's virtual time ("HH:MM"), or {variant: time}
  lead      the lead-in: the steps run before it with the stand-in Planner and Validator
            (experiments/tune_policy), {variant: [...]} or a list; a gap in the times is a clock jump,
            recorded as staged (the steps in between are not run)
  config    the run's switches: policy (a policies/*.yaml), widen_gate (the baseline's peak gate),
            bindings (certified datasets), intents, governance, sources, memory, profile (TRAFFIC_PROFILE),
            geo_day (GEO_TWIN_DAY on the geo twin)
  variants  the networks it runs on, when not all (the geo twin's own cases need the twin)
  stage     what step.py changes in memory to produce the case (each one recorded with Trace.staged)
  new       the ids of WHATS_NEW this scenario shows; new_stage {id: stage key} where it shows it
  expect    what check() tests

Every scenario runs the harness as the runner does by default: the ops layer on (OpsConfig()), fail-closed
safety, all five tools, Nemotron on the local vLLM for the explained step (EXPLAINER_STANDIN=1 runs the
stand-ins instead, for a quick check of the explainer itself).
"""
from __future__ import annotations

import json
import os
import socket
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TITLE = "Harness explainer v2"
INTRO = ("Each scenario runs one 15-minute step of the full harness live, after a short lead-in, on the VIAVI mock "
         "or on the live oCUDU network, with Nemotron as the Planner and the Validator. Open a step to see the "
         "messages between the actors (the network, the ops layer, the tools, the policy engine, the Planner, the "
         "harness rules, the twin, the Validator and governance), then any message to see where its data came "
         "from, which rule or model decided, and the code. NEW marks what was added since the baseline harness "
         "of Dec 10; see What's new.")
TRACE_DIR = "output/explainer_v2"

KIND_LABELS = {"data": "DATA", "io": "NETWORK", "code": "CODE RULE", "model": "LLM"}

VARIANTS = [
    {"id": "mock", "label": "VIAVI mock",
     "blurb": "mock_rsg calibrated on nine VIAVI runs, 21 capacity cells, tools on data/synthetic"},
    {"id": "ocudu", "label": "oCUDU live",
     "blurb": "the oCUDU DU and CU-CP (ocudu_rsg), 6 capacity cells; Sim 1 on the twin, tools on data/ocudu"},
    {"id": "geo", "label": "Geo twin",
     "blurb": ("the mock on the geo twin (MOCK_RSG_MODEL=geo): people who move on a map, CQI from their SINR, "
               "handovers; 21 capacity cells, tools on data/geo (history from twin days)")},
]

BASELINE = {
    "label": "the Dec 10 harness (fc6d03a)", "commit": "fc6d03a",
    "text": ("The baseline is the harness the first explainer recorded (docs/HARNESS_MESSAGE_FLOW.html, commit "
             "fc6d03a): five tools, the pre-computed SLEEP/WAKE guidance in code, a Planner LLM asked for a JSON "
             "list, the harness's wake and certified rules, Sim 1, a Validator LLM with veto-only semantics, and "
             "Sim 2. A candidate slept at once, every sleep was the same, nothing checked a sleep after it was "
             "made, and every approved action was applied. Since then the ops layer, the policy folder, the "
             "structured actions, user and lever inputs, per-cell forecasts, the agentic layer, intents, "
             "governance, live sources, memory, coordination and tracing were added."),
}

# What was added since the baseline, oldest first. step: the plan step (or the commit's topic); rules: the
# rule ids it added (policies/energy/rules.yaml); files: where it lives.
WHATS_NEW = [
    {"id": "ops", "step": "ops layer", "commit": "6aaadb7, 2e56af9; on by default in 5da817d",
     "title": "Commercial operations layer: change control, sleep depth, staggered wakes, verification",
     "adds": ("agent/ops.OpsLayer sits around the rules: a candidate sleeps only after qualifying twice "
              "(hysteresis), with a dwell, a rate limit and one change per site per step; each sleep gets a depth "
              "(light or deep) by its expected length in kWh, and a deep cell starts its warm-up ahead of the "
              "ramp; surge wakes are spread by deadline; every sleeping cell is verified on the next measurement "
              "and rolled back on a breach, and Sim 1 is pre-checked per sector; each step's energy is booked."),
     "baseline": "A candidate slept the step it qualified, all sleeps were alike, nothing was checked after a "
                 "sleep, and the surge woke every cell at once.",
     "rules": ["cc.hysteresis", "cc.dwell", "cc.rate_limit", "cc.site_limit", "cc.quarantine", "cc.wake_ramp",
               "cc.short_sleep", "cc.planner_wake_dwell", "depth.choose", "depth.not_worth", "depth.warmup",
               "wake.stagger", "verify.rollback", "verify.precheck"],
     "files": ["agent/ops.py", "agent/energy_model.py", "policies/energy/rules.yaml (stages)"]},
    {"id": "loadshift", "step": "load-shift model", "commit": "bc5c314",
     "title": "Load shift checked for the sleeps together, and on the coverage cell",
     "adds": ("The interference model checks the sleeps the Planner actually proposed as a set, on top of the "
              "cells already asleep, and checks each sector's own coverage (N12) cell too. The model is a rough "
              "prediction (fixed load-shift fractions, from the geo twin when it is the backend); production would "
              "tune it on measured data."),
     "baseline": "Each cell was checked alone against its N1 neighbours.",
     "rules": ["set.load_shift", "gr.load_shift_set"], "files": ["tools/interference.py", "agent/harness.py"]},
    {"id": "failclosed", "step": "step 1", "commit": "5da817d",
     "title": "Fail closed on LLM failures, with a circuit breaker",
     "adds": ("An unusable Planner reply (timeout, error, cut off, unreadable) means no new sleeps that step; an "
              "unusable Validator reply rejects every sleep and cut. Repeated failures open a breaker (degraded "
              "mode). Every reply gets a status."),
     "baseline": "An unreadable reply counted as [] (the fallback then slept every candidate), and an unreadable "
                 "Validator reply approved everything.",
     "rules": ["gr.fail_closed"], "files": ["agent/safety.py", "agent/llm_call.py"]},
    {"id": "policy", "step": "step 2", "commit": "b046808",
     "title": "The energy-saving policy in one folder, with rule ids",
     "adds": ("policies/energy holds the rules (rules.yaml), the parameters, the inputs and the prompts as files; "
              "agent/energy_policy evaluates them. Every decision, block and rejection carries the id of the rule "
              "behind it (rule_hits in the log)."),
     "baseline": "Thresholds in agent/policy.py, the rules written inline in agent/context.py and agent/harness.py, "
                 "the prompts as Python strings; a decision said what happened but not which rule.",
     "rules": [], "files": ["policies/energy/", "agent/energy_policy/", "agent/prompts/"]},
    {"id": "menu", "step": "step 3", "commit": "f0d3c1f",
     "title": "Structured actions, enforced replies and the menu guardrail",
     "adds": ("The Planner and the Validator answer to a JSON Schema the endpoint enforces (response_format); "
              "every action is checked against its cell's menu: a known cell, lever and state, a real change, "
              "one action per cell."),
     "baseline": "Free text, the last JSON list found after </think>; a no-op (sleeping a sleeping cell) went "
                 "through to Sim 1.",
     "rules": ["gr.on_menu"], "files": ["agent/energy_policy/actions.py", "agent/replies.py"]},
    {"id": "users", "step": "step 4", "commit": "1ddc92c",
     "title": "Users, uplink and services as decision inputs",
     "adds": ("The rules read each cell's users, uplink PRB, the N1/N12 pair and the service mix (voice, priority "
              "users, URLLC, weak users); the peak-price widening of the PRB gate became a switch, off by default."),
     "baseline": "Downlink PRB only; peak pricing always widened the gate from 12% to 25%.",
     "rules": ["cs.ues", "cs.ul_prb", "cs.pair_dl", "cs.pair_ul", "cs.pair_ues", "blk.voice", "blk.priority",
               "blk.urllc", "blk.n1_only", "blk.co_coverage", "blk.weak_users", "wake.pair_dl", "wake.pair_ul",
               "wake.pair_ues"],
     "files": ["policies/energy/rules.yaml", "tools/service_mix.py"]},
    {"id": "levers", "step": "step 5", "commit": "cb0affc",
     "title": "Capacity levers: RF channel switching and bandwidth adaptation",
     "adds": ("With $multi_lever, an awake cell with headroom can switch off RF channels or narrow its bandwidth "
              "instead of sleeping; a solver picks the saving per cell, the reduced cells go back to full when "
              "load or a surge needs it; symbol shutdown is booked."),
     "baseline": "Carrier sleep was the only action.",
     "rules": ["cl.awake", "cl.headroom", "cl.fault", "cl.surge", "cl.throughput", "cl.restore_load",
               "cl.restore_surge", "cl.restore_qos"],
     "files": ["agent/energy_policy/levers.py", "policies/multi_lever.yaml"]},
    {"id": "percell", "step": "step 6", "commit": "5111e32",
     "title": "Per-cell forecast and per-sector overrides",
     "adds": ("With $per_cell each cell has its own forecast (a stadium on its own schedule), a local surge and a "
              "slow sector block that cell only, and overrides set a sector's own parameters."),
     "baseline": "One network-wide forecast and one set of thresholds.",
     "rules": ["blk.cell_surge", "blk.slow_sector", "wake.cell_surge"],
     "files": ["tools/traffic_prediction.py", "policies/energy/overrides/"]},
    {"id": "agentic", "step": "step 7", "commit": "e59bc38",
     "title": "Agentic layer: the solver on normal steps, the Planner agent on exceptions",
     "adds": ("With $agentic a normal step needs no LLM: the solver's plan and a code validator. When an exception "
              "rule holds (an alarm on a sleeping cell, a rollback, a forecast miss) the Planner becomes an agent "
              "with tools (cell state, options, simulate, forecast, history, neighbours) and may answer, hold or "
              "escalate; the LLM Validator checks it. Sector floors appear here too."),
     "baseline": "Every step asked the Planner LLM once, with the whole context in one prompt.",
     "rules": ["x.qos", "x.rollback", "x.repeat_rollback", "x.precheck", "x.forecast_miss", "x.alarm_asleep",
               "blk.sector_floor", "wake.sector_floor"],
     "files": ["agent/solver.py", "agent/planner_agent.py", "agent/trace.py", "agent/subagents/"]},
    {"id": "intents", "step": "step 8", "commit": "6af8ab9",
     "title": "Structured intents: scopes, windows, sector floors, the intent report",
     "adds": ("An intent file says what each area must get and when (\"downtown at 5.5 Mbit/s by day\"); its "
              "scoped floors become sector overrides and the ops layer's area floors, and every step is reported "
              "against each intent (met, at risk, missed)."),
     "baseline": "One intent string for the whole network (\"5 Mbps\").",
     "rules": [], "files": ["agent/intent.py", "policies/intents/"]},
    {"id": "governance", "step": "step 9", "commit": "09e4d29",
     "title": "Governance: autonomy levels, approvals, operator overrides, audit chain",
     "adds": ("Between the Validator and the network: each sector's autonomy level (recommend, approve, "
              "autonomous), the blast radius, the operator's pins, pause and safe mode, and a hash-chained audit "
              "log of every step."),
     "baseline": "Every approved action was applied.",
     "rules": ["gov.safe_mode", "gov.pinned", "gov.approval_rejected", "gov.approval_timeout"],
     "files": ["agent/governance.py", "policies/governance/", "dashboard/"]},
    {"id": "sources", "step": "step 10", "commit": "68e03f4",
     "title": "Live data with freshness",
     "adds": ("A tool can read a live source instead of its file (VES alarms from a spool); each source reports "
              "its age, and a stale alarm feed or PM data stops new sleeps and cuts."),
     "baseline": "Every tool read its synthetic file at the step's time; nothing could be stale.",
     "rules": ["guard.alarm_feed", "blk.pm_stale", "cl.alarm_feed", "cl.pm_stale"],
     "files": ["tools/sources.py", "tools/ves.py", "policies/sources/"]},
    {"id": "memory", "step": "step 11", "commit": "89a3a1d",
     "title": "Memory across days",
     "adds": ("A per-sector store of past days: a sector rolled back around this hour on past days is not put to "
              "sleep (or is woken ahead of that hour), a sector whose deep sleeps warmed up late sleeps light, "
              "and an untrusted twin blocks sleeps there."),
     "baseline": "Each run started with no knowledge of the days before.",
     "rules": ["blk.past_rollbacks", "wake.past_rollbacks", "blk.twin_untrusted", "cl.twin_untrusted"],
     "files": ["agent/memory.py"]},
    {"id": "coordination", "step": "step 12", "commit": "6933f52",
     "title": "Coordination: a network-wide budget and other automation functions' locks",
     "adds": ("A coordinator gives each cluster its share of new sleeps per step, and another automation function "
              "(load balancing, mobility robustness) can hold a lock on a sector: no sleep or cut there."),
     "baseline": "One loop for the whole network, alone on it.",
     "rules": ["coord.budget", "coord.locked"], "files": ["agent/coordination.py", "experiments/scale_day.py"]},
    {"id": "observability", "step": "step 13", "commit": "d7009d8",
     "title": "Observability: a trace per step, exported over OTLP",
     "adds": ("Every step runs in a trace: spans for assemble, the planner or agent and its tools, each LLM call, "
              "the Sims and the Validator, logged with the step and exported to an OpenTelemetry collector when "
              "one is set."),
     "baseline": "Elapsed times only.",
     "rules": [], "files": ["agent/trace.py", "agent/otlp.py"]},
    {"id": "geo", "step": "data plan 1-3b", "commit": "b5af8e0, e584ebc, feb7b0f, 5994273",
     "title": "The geo twin: users with places, channels and handovers",
     "adds": ("A third data model for the mock (geo_twin/, MOCK_RSG_MODEL=geo): 3000 people on a map of 7 sites "
              "follow daily schedules, travel and have data sessions; each user's signal comes from TR 38.901 "
              "path loss, shadowing, the antenna and building or car loss; the cell is chosen by signal with "
              "handover hysteresis; SINR is load-coupled, CQI from SINR, a proportional-fair scheduler shares each "
              "cell; a step's report averages three snapshots; handovers and link failures are counted. One "
              "scale is fitted to VIAVI's throughput."),
     "baseline": ("The calibrated mock: every user at the same throughput for a traffic level, a sleeping cell's "
                  "load moved by fixed shares, no CQI, no movement, no handovers."),
     "rules": [], "files": ["geo_twin/", "mock_rsg/scenario.py", "dashboard/static/app.js (map)"]},
    {"id": "geo_days", "step": "data plan 4", "commit": "f825ccb",
     "title": "Days that differ, and the tools' data from the twin",
     "adds": ("GEO_TWIN_DAY picks a date: weekends have their own schedules, each date its own level, a match "
              "fills the stadium every other Saturday. python -m geo_twin.build_data writes data/geo/: the history, "
              "forecast, service mix and load-shift matrix from twin days, so the history the agents read and the "
              "network they act on are one world."),
     "baseline": "One fixed day; the history the tools read was a sine per cell, unrelated to the network.",
     "rules": [], "files": ["geo_twin/people.py", "geo_twin/build_data.py"]},
    {"id": "geo_ocudu", "step": "data plan 5", "commit": "c762129",
     "title": "oCUDU users and their CQI from the twin",
     "adds": ("OCUDU_USERS=geo: the two oCUDU sites stand for two twin sites; each cell's users, and where a "
              "sleeping cell's users go, come from the twin; OCUDU_SEND_CSI=1 adds a CQI and rank per test UE to "
              "the DU command (for a DU patch extension not yet written)."),
     "baseline": "Users per cell from fixed sector weights, a sleeping cell's users moved by fixed neighbour shares.",
     "rules": [], "files": ["ocudu_rsg/geo_users.py", "ocudu_rsg/traffic.py"]},
]
WN = {w["id"]: w for w in WHATS_NEW}

# Rule ids whose logic the baseline already had (under no id): not marked NEW.
BASELINE_RULES = {"cs.awake", "cs.prb_gate", "blk.fault", "blk.surge", "blk.load_shift", "blk.certified",
                  "guard.throughput", "wake.surge", "wake.certified", "gr.only_candidates", "gr.harness_wakes",
                  "gr.qos_wake", "gr.certified", "gr.validator_veto"}
RULE_NEW = {r: w["id"] for w in WHATS_NEW for r in w["rules"]}


def new_of(rule_id: str | None) -> str | None:
    """The WHATS_NEW id that added a rule id, None for a baseline rule (or an unknown one)."""
    if not rule_id or rule_id in BASELINE_RULES:
        return None
    if rule_id in RULE_NEW:
        return RULE_NEW[rule_id]
    for prefix, wid in (("cc.", "ops"), ("depth.", "ops"), ("verify.", "ops"), ("x.", "agentic"),
                        ("gov.", "governance"), ("coord.", "coordination"), ("cl.", "levers")):
        if rule_id.startswith(prefix):
            return wid
    return None


GROUPS = [
    ("sleep", "Cells put to sleep", "The rules make candidates, the ops layer lets some through, the Planner "
                                    "proposes, Sim 1 and the Validator approve, Sim 2 applies."),
    ("nosleep", "A rule keeps a cell awake", "A cell that would save energy is blocked by a rule: its load, an "
                                             "alarm, a neighbour, a floor, stale data or its own past."),
    ("wake", "Cells woken", "A sleeping cell goes back on air: before a surge, after a QoS drop, for maintenance, "
                            "from deep sleep, or rolled back."),
    ("held", "Held by operations, governance or coordination", "The rules say yes; a layer added since the "
                                                                 "baseline holds the change back."),
    ("twin", "The geo twin: users who move", "On the geo twin a sleep moves people by their signal, and a match "
                                             "fills the stadium's cells without the profile saying so."),
    ("llm", "The models: veto, deviations, the agent", "What happens when the Validator says no, the Planner "
                                                         "deviates, answers nothing, or works as an agent."),
]

_NIGHT = {"mock": ["00:00"], "ocudu": ["00:00"]}

SCENARIOS = [
    # ── cells put to sleep ──────────────────────────────────────────────────
    {"id": "night_sleep", "group": "sleep", "n": 1, "title": "Night: sleeps approved, deep, a few at a time",
     "time": "00:15", "lead": _NIGHT, "config": {}, "stage": [], "staged": False, "tags": ["00:15"],
     "new": ["ops", "policy", "menu", "observability"],
     "new_stage": {"ops": "shape", "policy": "rules", "menu": "planner", "observability": "log"},
     "expect": "sleeps approved and applied, the rest held by change control",
     "story": ("The first quiet step after midnight. The candidates qualified at 00:00 too, so hysteresis lets "
               "them through; the rate limit and one change per site let only some go this step. The Planner "
               "proposes, Sim 1 and the Validator approve, and the cells sleep deep: the night is long.")},
    {"id": "peak_gate", "group": "sleep", "n": 2, "title": "Peak price widens the PRB gate (baseline behaviour)",
     # the geo twin: at 10:00 its few cells between 12 and 25 % sit next to busy ones (load shift); 13:00 is peak too
     "time": {"mock": "10:00", "ocudu": "10:00", "geo": "13:00"},
     "lead": {"mock": ["09:45"], "ocudu": ["09:45"], "geo": ["12:45"]}, "config": {"widen_gate": True},
     "stage": [], "staged": False, "tags": ["10:00 / geo 13:00", "widen_gate_at_peak"], "new": ["users"],
     "new_stage": {"users": "rules"},
     "expect": "the peak tier widens the gate from 12% to 25%, so cells between the two become candidates",
     "story": ("At 10:00 energy_pricing.csv is in its peak tier. The baseline always widened the PRB gate from 12% "
               "to 25% then; since plan step 4 that is the switch widen_gate_at_peak, off by default. This run "
               "switches it on to show the rule.")},
    {"id": "capacity_levers", "group": "sleep", "n": 16, "title": "Capacity levers: a cut instead of a sleep",
     "time": {"mock": "09:00", "ocudu": "08:00", "geo": "13:00"},
     "lead": {"mock": ["08:45"], "ocudu": ["07:45"], "geo": ["12:45"]},
     "config": {"policy": "policies/multi_lever.yaml"},
     "stage": [], "staged": False, "tags": ["09:00 / 08:00 / geo 13:00", "multi_lever"], "new": ["levers"],
     "new_stage": {"levers": "levers"},
     "expect": "an awake cell with headroom gets an RF-channel or bandwidth cut",
     "story": ("With policies/multi_lever.yaml, a cell that is too busy to sleep but has headroom can switch off RF "
               "channels or narrow its bandwidth. The lever solver picks the cut per cell; the harness adds it to "
               "the plan, Sim 1 and the Validator check it like a sleep.")},
    # ── a rule keeps a cell awake ───────────────────────────────────────────
    {"id": "prb_above_gate", "group": "nosleep", "n": 4, "title": "Busy cells stay awake (PRB above the gate)",
     "time": "09:30", "lead": {"mock": ["09:15"], "ocudu": ["09:15"]}, "config": {}, "stage": [], "staged": False,
     "tags": ["09:30"], "new": ["policy"], "new_stage": {"policy": "rules"},
     "expect": "cells whose N1 PRB is above the gate are not candidates and are not slept",
     "story": "Morning load: most capacity cells are above the 12% PRB gate, so the rules do not offer them."},
    {"id": "throughput_guard", "group": "nosleep", "n": 5, "title": "Throughput guard: no new sleeps near the floor",
     "time": "18:30", "lead": {"mock": ["18:15"], "ocudu": ["18:15"]}, "config": {}, "stage": ["auto_intent_guard"],
     "staged": "if needed", "tags": ["18:30"], "new": ["policy"], "new_stage": {"policy": "rules"},
     "expect": "throughput under intent × headroom: the guard blocks every new sleep",
     "story": ("Evening peak: the measured per-user throughput is within 10% of the 5 Mbit/s intent, so the guard "
               "blocks all new sleeps. Where the network has more headroom (oCUDU), the intent is raised just "
               "above it (staged).")},
    {"id": "alarm", "group": "nosleep", "n": 6, "title": "An active alarm blocks a sleep",
     "time": "06:45", "lead": {"mock": ["06:30"], "ocudu": ["06:30"]}, "config": {}, "stage": [], "staged": False,
     "tags": ["06:45", "cell 0"], "new": ["policy"], "new_stage": {"policy": "rules"},
     "expect": "cell 0 has an active alarm and is not a candidate",
     "story": "faults.csv has an alarm on cell 0 at 06:45: the cell is left out of the candidates (blk.fault)."},
    {"id": "interference", "group": "nosleep", "n": 7, "title": "A neighbour would overload",
     "time": "14:00", "lead": {"mock": ["13:45"], "ocudu": ["13:45"]}, "config": {}, "stage": ["neighbour_hot"],
     "staged": True, "tags": ["14:00"], "new": ["loadshift"], "new_stage": {"loadshift": "tools"},
     "expect": "the candidate whose neighbour is staged hot is blocked by the load-shift rule",
     "story": ("One neighbour's measured N1 PRB is raised (staged) so that the load a candidate would shift onto "
               "it passes the 85% overload threshold.")},
    {"id": "intent_scope", "group": "nosleep", "n": 18, "title": "A scoped intent: downtown keeps its own floor",
     "time": "10:00", "lead": {"mock": ["09:45"], "ocudu": ["09:45"]},
     "config": {"intents": "policies/intents/downtown_day.yaml"}, "stage": ["auto_floor"], "staged": "if needed",
     "tags": ["10:00", "downtown_day.yaml"], "new": ["intents", "agentic"],
     "new_stage": {"intents": "intents", "agentic": "rules"},
     "expect": "a downtown sector near its own floor is blocked by blk.sector_floor",
     "story": ("policies/intents/downtown_day.yaml asks 5.5 Mbit/s for downtown by day, 5 elsewhere. The scoped "
               "floor becomes a sector override, and a downtown sector whose users are near it is not put to sleep "
               "(blk.sector_floor). Where no downtown sector is near 5.5, its floor is raised (staged).")},
    {"id": "stale_data", "group": "nosleep", "n": 20, "title": "Stale alarm feed: no new sleeps",
     "time": "00:15", "lead": _NIGHT, "config": {"sources": "ves"}, "stage": ["stale_feed"], "staged": True,
     "tags": ["00:15", "VES"], "new": ["sources"], "new_stage": {"sources": "tools"},
     "expect": "the alarm feed is older than max_alarm_age_s, so guard.alarm_feed blocks every sleep",
     "story": ("The alarm tool reads VES events from a spool (policies/sources/ves_alarms.yaml). The lead-in sees a "
               "fresh heartbeat; at the explained step the feed's last event is an hour old (staged: its clock "
               "moved on), so alarms could be missing and no cell may sleep.")},
    {"id": "memory", "group": "nosleep", "n": 21, "title": "Memory: rolled back here on past days",
     "time": "12:15", "lead": {"mock": ["12:00"], "ocudu": ["12:00"]},
     "config": {"memory": True, "profile": "stadium_local"}, "stage": ["memory_record"], "staged": "if needed",
     "tags": ["12:15", "stadium_local", "memory"], "new": ["memory", "percell"],
     "new_stage": {"memory": "rules", "percell": "rules"},
     "expect": "the sector rolled back near 13:00 on past days is not slept (blk.past_rollbacks)",
     "story": ("A stadium day (TRAFFIC_PROFILE=stadium_local). The memory store says one stadium sector was rolled "
               "back around 13:00 on two of the last four days; within an hour of that, the rules keep it awake. "
               "The mock reads the store from the step 11 study; on oCUDU the record is staged.")},
    # ── cells woken ─────────────────────────────────────────────────────────
    {"id": "surge_wake", "group": "wake", "n": 8, "title": "Surge forecast: wake before the ramp, staggered",
     "time": "07:30", "lead": {"mock": ["00:00", "00:15", "00:30"], "ocudu": ["00:00", "00:15", "00:30"]},
     "config": {}, "stage": [], "staged": "clock jump", "tags": ["07:30"], "new": ["ops"],
     "new_stage": {"ops": "shape"},
     "expect": "the forecast's surge wakes sleeping cells, spread over steps by their deadlines",
     "story": ("Cells put to sleep after midnight are still asleep (the clock jumps from 00:30 to 07:30). The "
               "forecast sees the morning surge at 07:45: the rules ask to wake them all (wake.surge), and the ops "
               "layer wakes as many as the rate limit allows now and defers the rest by deadline (wake.stagger).")},
    {"id": "qos_wake", "group": "wake", "n": 9, "title": "QoS below intent: reactive wake",
     "time": "18:30", "lead": {"mock": ["00:00", "00:15"], "ocudu": ["00:00", "00:15"]}, "config": {},
     "stage": ["auto_intent_qos"], "staged": "clock jump", "tags": ["18:30"], "new": [],
     "new_stage": {},
     "expect": "the measured throughput is under the intent, so sleeping cells are woken",
     "story": ("Cells put to sleep at 00:15 are left asleep into the evening peak (the clock jumps to 18:30). The "
               "measured throughput is under the intent, so the runner asks to wake them (gr.qos_wake). On oCUDU "
               "the intent is raised above the measured throughput if needed (staged).")},
    {"id": "maintenance", "group": "wake", "n": 10, "title": "Maintenance window: a certified must-stay-on cell",
     "time": "01:00", "lead": {"mock": ["00:45"], "ocudu": ["00:45"]}, "config": {"bindings": ["maintenance_windows"]},
     "stage": [], "staged": False, "tags": ["01:00", "cell 1"], "new": [],
     "new_stage": {},
     "expect": "cell 1 is in a maintenance window: not slept (blk.certified)",
     "story": ("maintenance_windows.csv lists cell 1 from 00:15 to 01:45; bound through the catalog as a cell "
               "blocker, it must stay on air.")},
    {"id": "deep_sleep", "group": "wake", "n": 14, "title": "Deep sleep ends before the morning ramp",
     "time": {"mock": "06:45", "ocudu": "07:00", "geo": "07:00"},
     "lead": {"mock": [f"{h:02d}:{m:02d}" for h in range(0, 7) for m in (0, 15, 30, 45)][:27],
              "ocudu": ["00:00", "00:15", "00:30", "00:45"],
              "geo": [f"{h:02d}:{m:02d}" for h in range(0, 7) for m in (0, 15, 30, 45)][:27]},
     "config": {}, "stage": [], "staged": {"mock": False, "ocudu": "clock jump", "geo": False},
     "tags": ["deep sleep"], "new": ["ops"], "new_stage": {"ops": "verify"},
     "expect": ("deep sleepers come back in time: a warm-up starts ahead of the ramp (mock), or the deep window "
                "ends and they drop to light sleep (oCUDU, the geo twin)"),
     "story": ("Cells put to sleep in the night sleep deep (more saving, a warm-up to come back). On the mock the "
               "whole night runs: at 06:45 the cells due first start their warm-up (depth.warmup) and the rest "
               "wait their turn (wake.stagger). On oCUDU the night is short (the clock jumps to 07:00): the deep "
               "window ends and the deep cells drop to light sleep, on air within a step.")},
    {"id": "verify_rollback", "group": "wake", "n": 15, "title": "Verification: a sleep rolled back",
     "time": "00:30", "lead": {"mock": ["00:00", "00:15"], "ocudu": ["00:00", "00:15"]}, "config": {},
     "stage": ["coverage_hot"], "staged": True, "tags": ["00:30"], "new": ["ops"],
     "new_stage": {"ops": "verify"},
     "expect": "the sleeping cell's sector breaches, so it is rolled back (woken) and quarantined",
     "story": ("A cell went to sleep at 00:15. In the next measurement its sector's coverage cell reads 93% PRB "
               "(staged), above coverage_prb_max: the ops layer rolls the sleep back and quarantines the cell. It "
               "slept deep, so its wake starts the warm-up: on air a step later.")},
    # ── held by operations, governance or coordination ─────────────────────
    {"id": "change_control", "group": "held", "n": 13, "title": "Change control: hysteresis holds the first step",
     "time": "00:00", "lead": {"mock": [], "ocudu": []}, "config": {}, "stage": [], "staged": False,
     "tags": ["00:00"], "new": ["ops"], "new_stage": {"ops": "shape"},
     "expect": "every candidate qualified for the first time: hysteresis holds them all",
     "story": ("The first step of the run. The rules offer the quiet cells, but a cell sleeps only after "
               "qualifying two steps in a row (cc.hysteresis), so nothing changes yet.")},
    {"id": "governance_approval", "group": "held", "n": 19, "title": "Governance: a stadium sleep needs approval",
     "time": "00:15", "lead": _NIGHT, "config": {"governance": "policies/governance/approve_stadium.yaml"},
     "stage": ["operator_reject"], "staged": True, "tags": ["00:15", "approve_stadium", "staged operator"],
     "new": ["governance"], "new_stage": {"governance": "gate"},
     "expect": "the stadium sleep waits for approval, the operator rejects it: refused (gov.approval_rejected)",
     "story": ("policies/governance/approve_stadium.yaml puts the stadium's sectors on approve. The Validator "
               "approves a stadium sleep; governance writes the request and waits. The explainer plays the "
               "operator (staged) and rejects it: the cell stays on air, the rest are applied.")},
    {"id": "coordination", "group": "held", "n": 22, "title": "Coordination: a budget and another function's lock",
     "time": "00:15", "lead": _NIGHT, "config": {}, "stage": ["budget", "lock"], "staged": True,
     "tags": ["00:15"], "new": ["coordination"], "new_stage": {"coordination": "shape"},
     "expect": "the budget holds sleeps past the cluster's share, and a locked sector's sleep is refused",
     "story": ("A coordinator caps new sleeps across the network: this cluster's share is 2 (staged). Load "
               "balancing holds a lock on one of the two sectors chosen (staged): its sleep is refused "
               "(coord.locked), the other is applied.")},
    # ── the models ──────────────────────────────────────────────────────────
    # ── the geo twin ─────────────────────────────────────────────────────────
    {"id": "geo_handover", "group": "twin", "n": 23, "title": "A sleep moves its users by their signal",
     "variants": ["geo"], "time": "22:30", "lead": ["22:00", "22:15"], "config": {}, "stage": [],
     "staged": False, "tags": ["22:30"], "new": ["geo"], "new_stage": {"geo": "observe"},
     "expect": "sleeps applied; the slept cells' users hand over (forced) or are counted as stranded",
     "story": ("The evening winds down. The cells the rules let sleep still have a few users: in Sim 2 they "
               "re-select by signal (an N1 neighbour above -105 dBm, else the sector's 700 MHz cell), counted as "
               "forced handovers on the sleeping cell; a phone without the 700 MHz band and no other N1 is "
               "stranded and shows as a 0 Mbit/s user.")},
    {"id": "geo_match", "group": "twin", "n": 24, "title": "Match Saturday: the stadium fills on its own",
     "variants": ["geo"], "time": "19:15", "lead": ["18:00", "18:15", "18:30", "18:45", "19:00"],
     "config": {"profile": "weekend", "geo_day": "2024-01-13"}, "stage": [], "staged": False,
     "tags": ["Sat 19:15", "match"], "new": ["geo_days"], "new_stage": {"geo_days": "observe"},
     "expect": "the stadium sector (gNB02/C3) at high load and kept awake",
     "story": ("2024-01-13 is a match Saturday in the twin's calendar. The weekend profile knows nothing about it: "
               "450 attendees walk and drive to the stadium from 18:00, a third of them using data, and the "
               "stadium sector's N1 cell, idle all day, runs full. The rules see its load and keep it awake.")},
    {"id": "validator_veto", "group": "llm", "n": 3, "title": "Validator vetoes after Sim 1 predicts a drop",
     "time": "00:15", "lead": _NIGHT, "config": {}, "stage": ["sim1_drop"], "staged": True,
     "tags": ["00:15"], "new": ["menu"], "new_stage": {"menu": "validator"},
     "expect": "Sim 1's throughput is under the intent, so the Validator rejects the sleeps",
     "story": ("Sim 1's predicted throughput is set to 90% of the intent (staged). The Validator's THROUGHPUT rule "
               "rejects the sleeps; veto-only semantics keep everything else.")},
    {"id": "planner_noncandidate", "group": "llm", "n": 11, "title": "Planner sleeps a non-candidate",
     "time": "10:00", "lead": {"mock": ["09:45"], "ocudu": ["09:45"]}, "config": {}, "stage": ["inject_sleep"],
     "staged": True, "tags": ["10:00"], "new": ["menu"], "new_stage": {"menu": "menu"},
     "expect": "the injected sleep is refused in code before Sim 1",
     "story": ("A sleep of a busy cell that is not a candidate is added to the Planner's parsed answer (staged). "
               "The menu refuses it (gr.only_candidates) before Sim 1.")},
    {"id": "planner_empty", "group": "llm", "n": 12, "title": "Planner answers nothing: fallback",
     "time": "00:15", "lead": _NIGHT, "config": {}, "stage": ["planner_empty"], "staged": True,
     "tags": ["00:15"], "new": ["failclosed"], "new_stage": {"failclosed": "planner"},
     "expect": "an empty but valid answer: the harness sleeps the candidates itself",
     "story": ("The Planner's reply is [] (staged, no call). That is a valid answer, not a failure, so the "
               "harness's fallback proposes the candidates the ops layer let through.")},
    {"id": "planner_agent", "group": "llm", "n": 17, "title": "The Planner agent on an exception",
     "time": "21:30", "lead": {"mock": ["00:00", "00:15"], "ocudu": ["00:00", "00:15"]},
     "config": {"policy": "policies/agentic.yaml"}, "stage": [], "staged": "clock jump",
     "tags": ["21:30", "agentic"], "new": ["agentic", "observability"],
     "new_stage": {"agentic": "mode", "observability": "log"},
     "expect": "an alarm on a sleeping cell (x.alarm_asleep) sends the step to the Planner agent",
     "story": ("policies/agentic.yaml: normal steps use the solver, no LLM. Cell 0 went to sleep at 00:15 (the "
               "clock jumps to 21:30); faults.csv raises a hardware alarm on it at 21:30. The exception "
               "x.alarm_asleep holds, so the Planner works as an agent with tools, then the LLM Validator checks.")},
]
BY_ID = {s["id"]: s for s in SCENARIOS}


def pick(v, variant: str):
    """A per-variant value ({variant: value}) for this variant; a plain value as is."""
    if isinstance(v, dict) and v and set(v) <= {"mock", "ocudu", "geo"}:
        return v.get(variant, v.get("mock")) if variant == "geo" else v.get(variant)    # the geo twin: as the mock
    return v


# ── the environment and the external services ───────────────────────────────

LLM_URL = os.getenv("LOCAL_LLM_URL", "http://localhost:8000/v1").rstrip("/")
DU_PORT = int(os.getenv("OCUDU_DU_PORT", "18101"))


def env_for(variant: str) -> dict:
    """The step process's environment: the backend (read at import), the tools' data folder, the LLM limits.
    Keys set to "" switch off what the server's own environment may have set."""
    base = {"USE_MOCK_RSG": "", "RAN_BACKEND": "", "OCUDU_FAKE": os.getenv("EXPLAINER_OCUDU_FAKE", ""),
            "TRAFFIC_PROFILE": "", "MOCK_RSG_MODEL": "", "GEO_TWIN_DAY": "", "LLM_MAX_TOKENS": os.getenv("LLM_MAX_TOKENS", "16384"),
            "LLM_TIMEOUT": os.getenv("LLM_TIMEOUT", "300"), "OTEL_EXPORTER_OTLP_ENDPOINT": ""}
    if variant == "ocudu":       # the DU and CU-CP remote control as ocudu_rsg/run/run.sh publishes them
        return {**base, "RAN_BACKEND": "ocudu", "HARNESS_DATA_DIR": "data/ocudu",
                "OCUDU_DU_WS": os.getenv("OCUDU_DU_WS", f"ws://127.0.0.1:{DU_PORT}"),
                "OCUDU_CUCP_WS": os.getenv("OCUDU_CUCP_WS", f"ws://127.0.0.1:{DU_PORT + 1}")}
    if variant == "geo":         # the twin's own data folder when it was built (python -m geo_twin.build_data)
        data = "data/geo" if (ROOT / "data" / "geo").is_dir() else "data/synthetic"
        return {**base, "USE_MOCK_RSG": "1", "MOCK_RSG_MODEL": "geo", "HARNESS_DATA_DIR": data}
    return {**base, "USE_MOCK_RSG": "1", "HARNESS_DATA_DIR": "data/synthetic"}


def _llm_ok() -> bool:
    """Whether the local vLLM answers /models."""
    try:
        with urllib.request.urlopen(f"{LLM_URL}/models", timeout=3) as r:
            return bool(json.load(r).get("data"))
    except (OSError, ValueError):
        return False


def _du_ok() -> bool:
    """Whether the oCUDU DU's remote-control port accepts a connection."""
    try:
        with socket.create_connection(("127.0.0.1", DU_PORT), timeout=1.5):
            return True
    except OSError:
        return False


def preflight(variant: str, scenario: str | None = None) -> str | None:
    """Why this variant (and scenario) cannot run now, or None."""
    sc = BY_ID.get(scenario or "")
    if sc and sc.get("variants") and variant not in sc["variants"]:
        return f"{sc['title']} runs on {', '.join(sc['variants'])} only"
    if os.getenv("EXPLAINER_STANDIN") != "1" and not _llm_ok():
        return f"Nemotron is not reachable at {LLM_URL} (~/agentran/ocudu_demo/scripts/llm.sh up)"
    if variant == "ocudu":
        if not (ROOT / "data" / "ocudu").is_dir():
            return "data/ocudu is missing (python -m ocudu_rsg.build_data)"
        if not os.getenv("EXPLAINER_OCUDU_FAKE") and not _du_ok():
            return f"the oCUDU DU is not up on port {DU_PORT} (ocudu_rsg/run/run.sh up)"
    return None


def status() -> list[dict]:
    """The header's pills: the LLM and the oCUDU DU."""
    return [{"label": "Nemotron (vLLM)", "ok": _llm_ok()},
            {"label": f"oCUDU DU :{DU_PORT}", "ok": _du_ok()}]


# ── did the case happen ──────────────────────────────────────────────────────

def _cells(r: dict, key: str) -> list[int]:
    """The cells of a rule in the step's rule hits (a guard, which maps to true, has none)."""
    v = (r.get("hits") or {}).get(key)
    return sorted(int(c) for c in v) if isinstance(v, (list, tuple)) else []


def check(scenario_id: str, r: dict) -> tuple[bool, str]:
    """Whether the scenario's case happened, and what was observed. r: what step.py recorded."""
    sleeps = [a["cell_id"] for a in r.get("approved", []) if a["action"] == "sleep"]
    wakes = [a["cell_id"] for a in r.get("approved", []) if a["action"] == "wake"]
    rej = {}
    for a in r.get("rejected", []):
        rej.setdefault(a.get("rejected_by"), []).append(a["cell_id"])
    nm = lambda cs: ", ".join(r.get("names", {}).get(str(c), str(c)) for c in cs) or "none"   # noqa: E731
    sid, ops = scenario_id, r.get("ops") or {}
    if sid == "night_sleep":
        held = sorted({c for k in ("cc.rate_limit", "cc.site_limit") for c in _cells(r, k)})
        return bool(sleeps), f"slept {nm(sleeps)}; held by change control: {nm(held)}"
    if sid == "peak_gate":
        wide = [c for c in r.get("candidates_raw", []) if r["util"].get(str(c), 0) >= r.get("gate_base", 12)]
        return (r.get("tier") == "peak" and bool(wide),
                f"tier {r.get('tier')}, gate {r.get('gate')}%: candidates at or above {r.get('gate_base'):g}% PRB: {nm(wide)}")
    if sid == "capacity_levers":
        cuts = [f"{a['cell_id']}:{a.get('lever')}={a.get('state')}" for a in r.get("approved", [])
                if a["action"] == "set" and a.get("reduce")]
        return bool(cuts), f"cuts applied: {', '.join(cuts) or 'none'}"
    if sid == "prb_above_gate":
        above = _cells(r, "cs.prb_gate") or sorted(int(c) for c in r.get("not_met", {}).get("cs.prb_gate", []))
        bad = [c for c in above if c in sleeps]
        return bool(above) and not bad, f"{len(above)} cells above the gate ({nm(above)}), none slept" if not bad \
            else f"slept above the gate: {nm(bad)}"
    if sid == "throughput_guard":
        on = "guard.throughput" in (r.get("hits") or {})
        return bool(on) and not sleeps, f"guard {'on' if on else 'off'} (tp {r.get('tp')} vs {r.get('intent')} x " \
                                        f"{r.get('headroom')}), sleeps applied: {nm(sleeps)}"
    if sid == "alarm":
        return 0 in _cells(r, "blk.fault") and 0 not in sleeps, f"blk.fault: {nm(_cells(r, 'blk.fault'))}; " \
                                                                  f"slept: {nm(sleeps)}"
    if sid == "interference":
        x = r.get("staged_cell")
        hit = sorted(set(_cells(r, "blk.load_shift")) | set(_cells(r, "set.load_shift"))
                     | set(rej.get("gr.load_shift_set", [])))
        return x is not None and x in hit and x not in sleeps, f"staged candidate {nm([x]) if x is not None else '-'}; " \
                                                               f"load-shift blocked: {nm(hit)}"
    if sid == "intent_scope":
        f = _cells(r, "blk.sector_floor")
        return bool(f) and not set(f) & set(sleeps), f"blk.sector_floor: {nm(f)}"
    if sid == "stale_data":
        on = "guard.alarm_feed" in (r.get("hits") or {})
        return on and not sleeps, f"alarm feed age {r.get('feed_age')} s; guard.alarm_feed {'on' if on else 'off'}; " \
                                  f"sleeps applied: {nm(sleeps)}"
    if sid == "memory":
        m = sorted(set(_cells(r, "blk.past_rollbacks")) | set(_cells(r, "wake.past_rollbacks")))
        return bool(m) and not set(m) & set(sleeps), f"memory rules on {nm(m)}"
    if sid == "surge_wake":
        return bool(_cells(r, "wake.surge")) and bool(wakes), \
            f"wake.surge on {nm(_cells(r, 'wake.surge'))}; woken now: {nm(wakes)}; deferred: " \
            f"{nm(_cells(r, 'wake.stagger'))}"
    if sid == "qos_wake":
        q = [a["cell_id"] for a in r.get("approved", []) if a["action"] == "wake"
             and "gr.qos_wake" in (a.get("rule_ids") or [])]
        return bool(q), f"throughput {r.get('tp')} < {r.get('intent')}: QoS wakes {nm(q)}"
    if sid == "maintenance":
        b = sorted(set(_cells(r, "blk.certified")) | set(r.get("role_blocked", [])))
        return 1 in b and 1 not in sleeps, f"certified blocker on {nm(b)}; slept: {nm(sleeps)}"
    if sid == "deep_sleep":
        st, dl = ops.get("deep_wakes_started") or [], ops.get("deep_to_light") or []
        if st:
            return True, f"warm-up started for {nm(st)}; deferred: {nm(_cells(r, 'wake.stagger'))}"
        return bool(dl), f"deep window over: {nm(dl)} back to light sleep" if dl else "no deep cell came back"
    if sid == "verify_rollback":
        rb = sorted(int(c) for c in (ops.get("rollback") or {}))
        warm = [int(c) for c in ops.get("deep_wakes_started") or []]
        return bool(rb) and set(rb) <= set(wakes) | set(warm), \
            f"rolled back: {nm(rb)}; woken: {nm(wakes)}" + (f"; deep warm-up started: {nm(warm)}" if warm else "")
    if sid == "change_control":
        h = _cells(r, "cc.hysteresis")
        return bool(h) and not sleeps, f"held by hysteresis: {nm(h)}; slept: {nm(sleeps)}"
    if sid == "governance_approval":
        g = rej.get("gov.approval_rejected", []) + rej.get("gov.approval_timeout", [])
        return bool(g), f"refused by governance: {nm(g)}; applied sleeps: {nm(sleeps)}"
    if sid == "coordination":
        b, lk = _cells(r, "coord.budget"), rej.get("coord.locked", [])
        return bool(b) and bool(lk), f"held by the budget: {nm(b)}; refused by the lock: {nm(lk)}; slept: {nm(sleeps)}"
    if sid == "geo_handover":
        g = r.get("geo_post") or {}
        ho = r.get("ho_out_slept") or {}
        moved = g.get("forced_handovers", 0) + g.get("stranded", 0)
        return bool(sleeps) and sum(ho.values()) == g.get("forced_handovers", -1), \
            f"slept {nm(sleeps)}; forced handovers {g.get('forced_handovers')} (off the slept cells: {ho}), " \
            f"stranded {g.get('stranded')}, all handovers {g.get('handovers')}; {moved} users moved or lost"
    if sid == "geo_match":
        g = r.get("geo_post") or {}
        u = r.get("util", {}).get("5")
        return "match" in (g.get("events") or []) and u is not None and u >= 60 and 5 not in sleeps, \
            f"day {g.get('day')} events {g.get('events')}; gNB02/C3 N1 PRB {u}%, active users " \
            f"{r.get('stadium_users')}; slept: {nm(sleeps)}"
    if sid == "validator_veto":
        v = rej.get("gr.validator_veto", [])
        return bool(v) and not sleeps, f"vetoed {nm(v)}; sleeps applied: {nm(sleeps)}"
    if sid == "planner_noncandidate":
        x = r.get("staged_cell")
        by = next((k for k, cs in rej.items() if x in cs), None)
        return by in ("gr.only_candidates", "gr.on_menu"), f"injected sleep of {nm([x]) if x is not None else '-'}: " \
                                                             f"{'refused by ' + by if by else 'not refused'}"
    if sid == "planner_empty":
        fb = str(r.get("planner_raw", "")).startswith("[fallback]")
        return fb and bool(sleeps), f"{'fallback' if fb else 'no fallback'}: slept {nm(sleeps)}"
    if sid == "planner_agent":
        ex = r.get("exceptions") or []
        return r.get("mode") == "agent" and "x.alarm_asleep" in ex, \
            f"mode {r.get('mode')}, exceptions {ex}, agent {r.get('agent_status')} after {r.get('agent_turns')} turn(s)"
    return False, "no check for this scenario"
