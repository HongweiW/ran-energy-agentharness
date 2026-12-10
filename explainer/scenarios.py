"""The scenario catalog: the decision cases the explainer can run as one live step.

Role in the explainer: each scenario is one 15-minute step of the full
harness at a chosen time of day, with a starting state (cells already asleep)
and, only where the data never produces the case on its own, an input
changed in memory ("staged"). explainer/step.py runs it on the VIAVI mock or
live oCUDU with the real Planner and Validator LLMs, and checks at the end
whether the case the scenario is about really happened (`expect`).

Times are chosen from the data so most cases are natural:
  02:00  Night (0.1x load), off-peak price: low PRB everywhere
  06:45  faults.csv has an active handover_failure on cell 0
  07:30  the forecast sees Night (0.1x) -> Early (1.5x) at 08:00: a surge
  10:00  peak price: the PRB gate widens from 12% to 25%
  14:00  Afternoon (0.5x), peak price
  18:30  Evening_1 (2.0x): throughput near or below the 5 Mbps intent
  01:00  maintenance_windows.csv: cell 1 is in a window 00:15-01:45

A staging spec names what is changed (see step.py `_stage_*`), never a file
in data/: the files stay as they are.
"""
from __future__ import annotations

GROUPS = [
    ("sleep", "Sleep decisions", "Why a cell is put to sleep, and what can still stop it."),
    ("nosleep", "Don't-sleep decisions", "Why a low-traffic cell stays on air."),
    ("wake", "Wake decisions", "Why a sleeping cell is woken."),
    ("deviation", "Planner deviations", "What the code does when the Planner LLM does not follow the guidance."),
]

# seed: N1 cell ids asleep before the step, per backend (the state the day so far would have left)
# stage: in-memory changes, see step.py; "auto_*" stages apply only when the case is not natural
SCENARIOS: list[dict] = [
    {
        "id": "night_sleep", "group": "sleep", "n": 1,
        "title": "Night: low-PRB cells are put to sleep",
        "time": "02:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": [],
        "story": "At 02:00 the load is 0.1x and the price off-peak. Every awake cell under the 12% PRB "
                 "gate with no fault, surge or interference becomes a sleep candidate; the Planner "
                 "proposes them, the twin predicts the throughput, and the Validator approves.",
        "expect": "at least one sleep is approved and applied",
    },
    {
        "id": "peak_gate", "group": "sleep", "n": 2,
        "title": "Peak price widens the PRB gate (12% to 25%)",
        "time": "10:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": [],
        "story": "At 10:00 energy_pricing.csv is in its peak tier. The guidance raises the PRB sleep "
                 "gate from policy.prb_sleep_threshold (12%) to prb_sleep_threshold_peak (25%), so "
                 "cells between 12% and 25% PRB become candidates that would stay awake off-peak.",
        "expect": "a cell with 12% <= PRB < 25% is a sleep candidate only because of the peak gate",
    },
    {
        "id": "validator_veto", "group": "sleep", "n": 3,
        "title": "Validator vetoes the sleeps after Sim 1 predicts a drop",
        "time": "02:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": ["sim1_drop"],
        "story": "Same night step as scenario 1, but the Sim 1 prediction is lowered below the intent "
                 "(staged). The Validator's THROUGHPUT rule says: reject every sleep when the "
                 "simulated throughput is below the operator threshold.",
        "expect": "the Validator LLM rejects the sleeps",
    },
    {
        "id": "prb_above_gate", "group": "nosleep", "n": 4,
        "title": "Busy cells stay awake: PRB above the gate",
        "time": "09:30", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": [],
        "story": "Morning (1.0x). The hot cells' N1 PRB is above the gate, so the guidance leaves "
                 "them out of the sleep candidates and the Planner may not sleep them.",
        "expect": "an awake cell is excluded by the PRB gate alone and is not put to sleep",
    },
    {
        "id": "throughput_guard", "group": "nosleep", "n": 5,
        "title": "Throughput guard: no new sleeps near the intent",
        "time": "18:30", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": ["auto_intent_guard"],
        "story": "Evening_1 (2.0x). When the measured throughput is below intent x "
                 "policy.throughput_headroom (1.1), the guidance suppresses every sleep candidate, "
                 "whatever the per-cell PRB says. If the network has more headroom than that "
                 "(oCUDU), the intent is raised (staged) so the guard trips.",
        "expect": "the throughput guard is on and no sleep is applied",
    },
    {
        "id": "alarm", "group": "nosleep", "n": 6,
        "title": "Active alarm: a faulty cell may not sleep",
        "time": "06:45", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": [],
        "story": "faults.csv has a handover_failure on cell 0 from 06:45. Cell 0 is the coldest "
                 "cell, so on PRB alone it would sleep; the alarm tool blocks it.",
        "expect": "cell 0 is fault-blocked although its PRB is under the gate, and it is not put to sleep",
    },
    {
        "id": "interference", "group": "nosleep", "n": 7,
        "title": "Interference: a neighbour would overload",
        "time": "14:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": ["neighbour_hot"],
        "story": "Afternoon (0.5x), peak price. One neighbour's N1 PRB is raised (staged) so that the "
                 "load the interference model shifts onto it, if a candidate cell sleeps, takes it "
                 "past policy.overload_threshold_pct (85%). That candidate is blocked as OVERLOAD RISK.",
        "expect": "the chosen cell is interference-blocked and is not put to sleep",
    },
    {
        "id": "surge_wake", "group": "wake", "n": 8,
        "title": "Surge forecast: wake before the morning ramp",
        "time": "07:30", "intent": "5 Mbps",
        "seed": {"mock": [2, 5, 8, 9, 10], "ocudu": [0, 1, 2]},
        "stage": [],
        "story": "Cells slept overnight. At 07:30 the forecast tool sees 0.1x -> 1.5x at 08:00 "
                 "(within 3 steps, ratio >= policy.surge_ratio 1.5x): all new sleeps are blocked and "
                 "every sleeping cell is a wake candidate, before throughput drops.",
        "expect": "a surge is forecast and the sleeping cells are woken",
    },
    {
        "id": "qos_wake", "group": "wake", "n": 9,
        "title": "QoS below intent: reactive wake",
        "time": "18:30", "intent": "5 Mbps",
        "seed": {"mock": [7, 9, 16, 19], "ocudu": [0, 1]},
        "stage": ["auto_intent_qos"],
        "story": "Some cells are still asleep from the afternoon when Evening_1 (2.0x) arrives. The "
                 "throughput is below the intent, so the runner lists the sleeping cells as reactive "
                 "wake candidates (most loaded N12 first). If the network still meets the intent "
                 "(oCUDU), the intent is raised (staged).",
        "expect": "throughput is below the intent and a sleeping cell is woken",
    },
    {
        "id": "maintenance", "group": "wake", "n": 10,
        "title": "Maintenance window: certified must-wake",
        "time": "01:00", "intent": "5 Mbps",
        "seed": {"mock": [1], "ocudu": [1]},
        "stage": [],
        "bindings": ["maintenance_windows"],
        "story": "maintenance_windows.csv has cell 1 in a window 00:15-01:45 and it is asleep. The "
                 "dataset is bound to the cell_blocker role by its certified catalog entry "
                 "(data/catalog_policy.yaml), so the harness code, not an LLM, wakes it and refuses "
                 "any sleep on it.",
        "expect": "cell 1 is woken by the certified-blocker rule",
    },
    {
        "id": "planner_noncandidate", "group": "deviation", "n": 11,
        "title": "Planner sleeps a non-candidate: guidance rule removes it",
        "time": "10:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": ["inject_sleep"],
        "story": "The Planner's parsed answer gets one extra sleep on a busy cell that is not a "
                 "candidate (staged, after the real LLM reply). The harness's guidance rule drops "
                 "it before Sim 1, so neither the twin nor the Validator ever sees it.",
        "expect": "the injected sleep is rejected by the guidance rule",
    },
    {
        "id": "planner_empty", "group": "deviation", "n": 12,
        "title": "Planner returns nothing: fallback uses the candidates",
        "time": "02:00", "intent": "5 Mbps",
        "seed": {"mock": [], "ocudu": []},
        "stage": ["planner_empty"],
        "story": "The Planner's reply is replaced by [] (staged; no Planner call). With candidates "
                 "available, the harness falls back to the tool analysis and proposes them itself; "
                 "Sim 1 and the Validator still check them.",
        "expect": "the harness fallback proposes the candidates",
    },
]

BY_ID = {s["id"]: s for s in SCENARIOS}


def check(scenario_id: str, r: dict) -> tuple[bool, str]:
    """Whether the case happened, from the step's result summary r (built in step.py)."""
    tb = r.get("tool_blocks", {})
    approved, rejected = r.get("approved", []), r.get("rejected", [])
    slept = {a["cell_id"] for a in approved if a["action"] == "sleep"}
    woke = {a["cell_id"] for a in approved if a["action"] == "wake"}
    util, sleeping = r.get("utilization", {}), set(r.get("sleeping_before", []))
    gate, gate_peak = r.get("gate_base", 12.0), r.get("gate_peak", 25.0)

    if scenario_id == "night_sleep":
        return bool(slept), f"slept {sorted(slept)}" if slept else "no sleep was applied"
    if scenario_id == "peak_gate":
        widened = [c for c in tb.get("sleep_candidates", []) if gate <= util.get(c, 0) < gate_peak]
        ok = tb.get("pricing_tier") == "peak" and bool(widened)
        return ok, (f"tier={tb.get('pricing_tier')}; candidates only thanks to the peak gate: {widened}; "
                    f"of these slept: {sorted(slept & set(widened))}")
    if scenario_id == "validator_veto":
        v = [x for x in rejected if not str(x.get("reason", "")).startswith(("guidance rule", "certified rule"))]
        return bool(v) and not slept, (f"Validator rejected {[x['cell_id'] for x in v]}" if v
                                       else "the Validator approved the sleeps")
    if scenario_id == "prb_above_gate":
        g = gate_peak if tb.get("pricing_tier") == "peak" else gate
        only_prb = [c for c in r.get("cell_ids", []) if c not in sleeping and util.get(c, 0) >= g
                    and c not in r.get("other_blocked", [])]
        return bool(only_prb) and not (slept & set(only_prb)), f"excluded by PRB >= {g:g}% only: {only_prb}"
    if scenario_id == "throughput_guard":
        return bool(tb.get("throughput_blocked")) and not slept, \
            f"guard={'on' if tb.get('throughput_blocked') else 'off'}, slept {sorted(slept)}"
    if scenario_id == "alarm":
        ok = 0 in tb.get("fault_blocked", []) and 0 not in slept
        return ok, f"fault-blocked {tb.get('fault_blocked')}, cell 0 PRB {util.get(0)}%, slept {sorted(slept)}"
    if scenario_id == "interference":
        x = r.get("staged_cell")
        ok = x in tb.get("interference_blocked", []) and x not in slept
        return ok, f"cell {x}: interference-blocked {tb.get('interference_blocked')}"
    if scenario_id == "surge_wake":
        ok = tb.get("surge_imminent") and bool(woke)
        return bool(ok), f"surge in t+{tb.get('surge_step')}, woke {sorted(woke)}"
    if scenario_id == "qos_wake":
        ok = bool(r.get("reactive_wake")) and bool(woke)
        return ok, f"tp {r.get('throughput')} < intent {r.get('intent_mbps')}: woke {sorted(woke)}"
    if scenario_id == "maintenance":
        ok = 1 in woke and any(str(a.get("reason", "")).startswith("must be on air") for a in approved)
        return ok, f"woke {sorted(woke)}; required_wake={tb.get('required_wake')}"
    if scenario_id == "planner_noncandidate":
        x = r.get("staged_cell")
        ok = any(e["cell_id"] == x and str(e.get("reason", "")).startswith("guidance rule") for e in rejected)
        return ok, f"injected sleep on cell {x}: " + ("removed by the guidance rule" if ok else "not removed")
    if scenario_id == "planner_empty":
        ok = str(r.get("planner_raw", "")).startswith("[fallback]")
        return ok, "fallback proposed the candidates" if ok else "no fallback"
    return False, "unknown scenario"
