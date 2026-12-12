"""Read a run folder into the one shape the dashboard draws, for any backend.

Role in the dashboard: output/run_*/iterations.jsonl differs by condition
(Baseline A logs no tool context, older runs no timestamp, only oCUDU runs
carry measured power) and by backend (21 sleepable cells on VIAVI and the
mock, 6 on oCUDU). normalize() turns a run into run metadata plus one flat
record per 15-minute step; dashboard/server.py serves that as JSON and the
front end never reads the raw log.

Power: only the oCUDU backend measures power, and that is the DU server's
CPU, not a radio's. So every backend also gets a modelled RAN power, from the
EARTH macro-cell model (Auer et al., "How much energy is needed to run a
wireless network?", IEEE Wireless Commun. 2011): a cell draws
P0 + slope × load when on and P_SLEEP when asleep. The all-awake reference
is the same network with the sleeping N1 cells on at no extra load (their
users are carried by the N12 cells either way), so the modelled saving of a
step is n_sleeping × (P0 − P_SLEEP). The UI labels these numbers "modelled".
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pandas as pd

from agent.llm_call import FAILED
from tools.traffic_profile import load as load_profile

# EARTH macro cell, one sector (W): P0 = 130 at zero load, Δp·Pmax = 4.7 × 20 at
# full load, sleep mode 75.
P0_W = 130.0
LOAD_SLOPE_W = 94.0
P_SLEEP_W = 75.0
STEP_MIN = 15

_pricing_cache: dict[int, dict] = {}


def _price(minute: int) -> dict:
    """Electricity price and tier at a minute of the day (tools/energy_pricing)."""
    if minute not in _pricing_cache:
        try:
            from tools.energy_pricing import query
            q = query(pd.Timestamp("2026-01-01") + pd.Timedelta(minutes=minute))
            _pricing_cache[minute] = {"price": q["current_price_per_kwh"], "tier": q["current_tier"]}
        except Exception:      # no pricing data: the price band is left out
            _pricing_cache[minute] = {"price": None, "tier": ""}
    return _pricing_cache[minute]


def _kind(condition: str) -> str:
    """rules | openloop | twin | full, from the condition label."""
    c = condition.lower()
    if "rules" in c:
        return "rules"
    if "openloop" in c:
        return "openloop"
    if "digital_twin" in c or c == "twin":
        return "twin"
    return "full"


def _read_rows(run_dir: Path) -> list[dict]:
    """The run's log rows, up to a line still being written (not yet valid JSON); [] before the first step."""
    path = run_dir / "iterations.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:     # a line being written right now
                break
    return rows


def run_summary(run_dir: Path, running: bool | None = None) -> dict:
    """The run list's row: config, step count and whether it is still being written.

    running: True / False when the caller started the run and knows; None for a
    run started elsewhere, which counts as running while its log grew in the
    last 2 minutes and is short of the planned steps."""
    cfg_path = run_dir / "run_config.json"
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    path = run_dir / "iterations.jsonl"
    n = sum(1 for line in path.open() if line.strip()) if path.exists() else 0
    planned = int(cfg.get("iterations") or n or 96)
    recent = path.exists() and time.time() - path.stat().st_mtime < 120
    condition = cfg.get("condition") or run_dir.name
    model = cfg.get("planner_model") or cfg.get("planner") or ""
    return {
        "id": run_dir.name,
        "condition": condition,
        "kind": _kind(condition),
        "backend": cfg.get("backend", "unknown"),   # runs without run_config.json don't say
        "fake": bool(cfg.get("ocudu_fake")),
        "model": model.split("/")[-1] if model else "",
        "intent": cfg.get("intent", "5 Mbps"),
        "profile": cfg.get("traffic_profile", "weekday"),
        "steps": n,
        "planned": planned,
        "running": (bool(recent and n < planned) and not (run_dir / "stopped").exists()
                    if running is None else running),
        "mtime": path.stat().st_mtime if path.exists() else (cfg_path.stat().st_mtime if cfg_path.exists() else 0),
    }


def _cells(state: dict) -> dict:
    """Per sector, what the page draws: N1 and N12 PRB, the users' throughput, asleep or not, and the user and
    uplink figures where the backend reports them.
    """
    extra = ("n1_ues", "n12_ues", "n1_ul_prb", "n12_ul_prb", "p5_qos",     # where the backend reports them (step 4)
             # the geo twin (docs/DATA_LAYER_PLAN.md): CQI, handovers, link failures, users without service
             "n1_cqi", "n12_cqi", "n1_ho_out", "n12_ho_out", "n1_ho_in", "n12_ho_in", "n1_rlf", "n12_rlf",
             "n1_uncovered", "n12_uncovered", "n1_active_ues", "n12_active_ues")
    return {k: {"n1_prb": round(v.get("n1_prb", 0.0), 1), "n12_prb": round(v.get("n12_prb", 0.0), 1),
                "qos": round(v.get("avg_qos", 0.0), 3), "asleep": bool(v.get("n1_sleeping")),
                **({"no_users": True} if v.get("ue_reports") == 0 else {}),      # no user on the N1 cell: no QoS
                **{x: round(v[x], 2) for x in extra if x in v}}
            for k, v in (state.get("per_site") or {}).items()}


def _power(cells: dict, ops_energy: dict | None = None, p_deep_w: float = 20.0) -> dict:
    """Modelled RAN power of a step (W): actual and all-awake reference.

    ops_energy: the step's ops record (agent/ops.py) of a run with the
    operations layer: its deep sleeping cells draw p_deep_w instead of the
    light P_SLEEP_W, and cells warming up from deep sleep draw idle power."""
    actual = 0.0
    n_sleep = 0
    for c in cells.values():
        if c["asleep"]:
            actual += P_SLEEP_W
            n_sleep += 1
        else:
            actual += P0_W + LOAD_SLOPE_W * c["n1_prb"] / 100
        actual += P0_W + LOAD_SLOPE_W * c["n12_prb"] / 100
    allon = actual + n_sleep * (P0_W - P_SLEEP_W)
    if ops_energy:
        actual -= ops_energy.get("asleep_deep", 0) * (P_SLEEP_W - p_deep_w)
        actual += ops_energy.get("warming", 0) * (P0_W - P_SLEEP_W)
    return {"ran_w": round(actual, 1), "ran_allon_w": round(allon, 1)}


def _actions(acts: list[dict], keys: list[str]) -> list[dict]:
    """Actions as the page shows them: with the sector name, the reason, and where logged the rule ids, the
    rule that rejected it and who proposed it.
    """
    out = []
    for a in acts or []:
        cid = a.get("cell_id")
        key = keys[cid] if isinstance(cid, int) and 0 <= cid < len(keys) else str(cid)
        out.append({"action": a.get("action"), "cell_id": cid, "cell": key, "reason": a.get("reason", ""),
                    # the rules behind an action and the rule that rejected one (logs from 2026-12-11 on)
                    **{k: a[k] for k in ("rule_ids", "rejected_by", "source") if k in a}})
    return out


def geo_map(cfg: dict) -> dict | None:
    """The geo twin's map for a run on it (run_config radio_model geo): sites, sector azimuths, zones and
    roads in metres, for the dashboard to draw users where they are; None for other runs."""
    if cfg.get("radio_model") != "geo":
        return None
    try:
        from geo_twin.layout import load as load_world
        w = load_world(cfg.get("geo_world") if cfg.get("geo_world") and Path(cfg["geo_world"]).exists() else None)
    except Exception:      # the world file is gone or unreadable: draw the schematic map
        return None
    sites = []
    for c in w.n1:
        site = next((x for x in sites if x["name"] == c.site), None)
        if site is None:
            site = {"name": c.site, "x": c.x, "y": c.y, "sectors": {}}
            sites.append(site)
        site["sectors"][c.sector] = c.azimuth
    return {"sites": sites,
            "zones": [{"name": z.name, "kind": z.kind, "x": z.x, "y": z.y, "r": z.r} for z in w.zones],
            "roads": [{"name": r["name"], "points": r["points"]} for r in w.roads]}


def normalize(run_dir: Path, since: int = 0, running: bool | None = None) -> dict:
    """{"meta": ..., "steps": [...]} for steps from index `since` on.

    meta carries the profile phases, the cell keys (index = the cell_id the
    agents use), the power model and the episode metrics so far."""
    summary = run_summary(run_dir, running)
    cfg_path = run_dir / "run_config.json"
    cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
    try:
        profile = load_profile(summary["profile"])
    except Exception:
        profile = load_profile(None)
    intent = float(str(summary["intent"]).split()[0])
    rows = _read_rows(run_dir)

    keys: list[str] = []
    for r in rows:
        st = r.get("post_kpis") or r.get("pre_kpis") or {}
        if st.get("per_site"):
            keys = sorted(st["per_site"])
            break

    steps = []
    for idx, r in enumerate(rows):
        it = int(r.get("iteration", idx + 1))
        if r.get("timestamp"):
            ts = pd.Timestamp(r["timestamp"])
            minute = ts.hour * 60 + ts.minute
        else:                      # older Baseline A logs: step n is 15 (n - 1) min after midnight
            minute = (STEP_MIN * (it - 1)) % 1440
        phase = next((p for p in profile["phases"]
                      if p["start_hour"] * 60 <= minute < (p["start_hour"] + p["duration_hours"]) * 60),
                     profile["phases"][0])
        pre = r.get("pre_kpis") or {}
        post = r.get("post_kpis") or {}
        state = post or pre
        cells = _cells(state)
        extra = state.get("extra") or {}
        tp = float(state.get("avg_throughput_mbps") or 0.0)
        price = _price(minute)
        tb = r.get("tool_blocks") or {}
        steps.append({
            "i": it,
            "minute": minute,
            "phase": phase["name"],
            "ue_ratio": phase["ue_ratio"],
            "price": tb.get("pricing_price") or price["price"],
            "tier": r.get("pricing_tier") or price["tier"],
            "tp": round(tp, 3),
            "tp_pre": round(float(pre.get("avg_throughput_mbps") or tp), 3),
            "qos_ok": tp >= intent,
            "asleep": sum(1 for c in cells.values() if c["asleep"]),
            "sleepable": len(cells) or 21,
            "cells": cells,
            "pre_cells": _cells(pre) if pre else None,
            **_power(cells, (r.get("ops") or {}).get("energy"), (cfg.get("ops") or {}).get("p_deep_w", 20.0)),
            "ops": r.get("ops"),
            "cpu_w": (extra.get("server_power") or {}).get("cpu_w"),
            "offered_users": extra.get("offered_users"),
            "twin_error": extra.get("twin_error"),
            "geo": extra.get("geo"),                           # the geo twin: summary and the users on the map
            "proposed": _actions(r.get("proposed_actions"), keys),
            "approved": _actions(r.get("approved_actions"), keys),
            "rejected": _actions(r.get("rejected_actions"), keys),
            "tools_used": r.get("tools_used") or [],
            "tool_blocks": tb,
            "kpi_summary": r.get("kpi_summary", ""),
            "tool_context_text": r.get("tool_context_text"),
            "planner_raw": r.get("planner_raw"),
            "validator_raw": r.get("validator_raw"),
            "sim1_summary": r.get("sim1_summary"),
            "sim2_summary": r.get("sim2_summary"),
            "planner_status": r.get("planner_status"),        # agent/llm_call.py; None in older logs
            "validator_status": r.get("validator_status"),
            "degraded": bool(r.get("degraded_mode")),          # circuit breaker open (agent/safety.py)
            "safety_events": r.get("safety_events") or [],
            "t_planner": r.get("planner_elapsed_s"),
            "t_validator": r.get("validator_elapsed_s"),
            "t_total": r.get("total_elapsed_s"),
            "intents": r.get("intents"),                       # agent/intent.py step report (plan step 8)
            "recommended": _actions(r.get("recommended_actions"), keys),   # not applied: recommend / paused (step 9)
            "governance": r.get("governance"),
            "trace": r.get("trace"),                           # agent/trace.py: id, start, spans (plan step 13)
        })

    metrics = None
    if steps:
        n = len(steps)
        saved_wh = sum((s["ran_allon_w"] - s["ran_w"]) * STEP_MIN / 60 for s in steps)
        allon_wh = sum(s["ran_allon_w"] * STEP_MIN / 60 for s in steps)
        viol = sum(1 for s in steps if not s["qos_ok"])
        avoidable = sum(1 for s in steps if not s["qos_ok"] and s["asleep"] > 0)
        switches = sum(len(s["approved"]) for s in steps)
        sleep_frac = sum(s["asleep"] / s["sleepable"] for s in steps) / n
        llm_failed = sum(1 for s in steps
                         if s["planner_status"] in FAILED or s["validator_status"] in FAILED)
        metrics = {
            "steps": n,
            "mean_sleep_fraction": round(sleep_frac, 4),
            "qos_violation_rate": round(viol / n, 4),
            "avoidable_violation_rate": round(avoidable / n, 4),
            "switches": switches,
            # experiments/reward.py's energy objective, recomputed so live runs score too
            "reward": round(sleep_frac - 5.0 * avoidable / n - 0.01 * switches / n, 4),
            "energy_saved_kwh": round(saved_wh / 1000, 2),
            "energy_saved_pct": round(100 * saved_wh / allon_wh, 1) if allon_wh else 0.0,
            "llm_failed_steps": llm_failed,                    # answered by failing closed
            # the ops layer's own records (agent/ops.py), when the run has them
            "ops_logged": any(s["ops"] for s in steps),
            "rollbacks": sum(len((s["ops"] or {}).get("rollback") or {}) for s in steps),
            "precheck_rejected": sum(len((s["ops"] or {}).get("precheck_rejected") or []) for s in steps),
            "quarantined_now": ((steps[-1]["ops"] or {}).get("quarantined") or []),
            "ops_saved_kwh": round(sum(((s["ops"] or {}).get("energy") or {}).get("saved_kwh", 0.0) for s in steps), 2),
            "ops_saved_eur": round(sum(((s["ops"] or {}).get("energy") or {}).get("saved_eur", 0.0) for s in steps), 2),
            "degraded_steps": sum(1 for s in steps if s["degraded"]),
            "llm_status_logged": any(s["planner_status"] is not None for s in steps),
        }

    return {
        "meta": {**summary,
                 "intent_mbps": intent,
                 "config": cfg,
                 "profile_name": profile["name"],
                 "profile_description": profile.get("description", ""),
                 "phases": profile["phases"],
                 "cell_keys": keys,
                 "geo": geo_map(cfg),
                 "intents": (cfg.get("intents") or {}).get("intents"),   # the run's structured intents
                 # a trace viewer's URL with {trace_id} (e.g. Jaeger's http://127.0.0.1:16686/trace/{trace_id})
                 "trace_ui": os.getenv("TRACE_UI_URL", "").strip() or None,
                 "power_model": {"p0_w": P0_W, "load_slope_w": LOAD_SLOPE_W, "p_sleep_w": P_SLEEP_W,
                                 "source": "EARTH macro cell (Auer et al. 2011), per sector"},
                 "metrics": metrics},
        "steps": steps[since:],
    }
