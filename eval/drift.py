"""
Metrics per run and over time, and drift alerts (plan step 13, roadmap #6 steps 2 and 4).

Per run, from iterations.jsonl alone:
  llm_steps        steps where an LLM Planner was asked (an llm.planner span with a model that is not a stand-in)
  fallback_rate    LLM steps whose Planner or Validator reply failed (timeout, error, cut off, unreadable); those
                   steps failed closed
  degraded_steps   steps with the circuit breaker open
  copy_rate        LLM steps with SLEEP candidates where the Planner proposed exactly them: the solver's plan
                   (1 - copy_rate is the Planner's deviation from it)
  veto_rate        sleeps an LLM Validator vetoed (gr.validator_veto) per sleep proposed, at the steps it was asked
  rollbacks        and per 100 sleeps applied
  step_p95_s       the 95th-percentile step time; planner_mean_s, validator_mean_s
  tokens_per_step  prompt + completion tokens per LLM step, where the endpoint reports them
  kwh              saved, from the ops layer's records

Drift alerts (thresholds in eval/drift.yaml), per network and Planner model over the last `window` runs: a
Validator that never rejects, a Planner that always (or never) copies the solver, failing replies, the breaker
open on several days, and the latest day against the earlier ones: more rollbacks, less saved, slower steps, more
tokens. A stand-in Planner is not judged on copying.

    python -m eval.drift RUN [RUN ...] [--config eval/drift.yaml] [--json FILE]

Role in the harness: the "watch the agent over time" end of observability. It reads only the logs the loop
writes (iterations.jsonl with each step's trace, run_config.json), so it works on any run, old or new.
agent/daily_report.py puts its table and alerts in every day and week report as "Agent health"; on its own it
is the check an operator runs over the last week of runs.
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

import yaml

from agent.llm_call import FAILED

CONFIG = Path(__file__).with_name("drift.yaml")
STANDIN_MODELS = ("fallback-planner", "rule-validator", "standin")
STEP_S = 900.0


def _pct(xs: list[float], q: float) -> float | None:
    """The q-quantile of xs by the nearest rank (None for no values)."""
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def run_metrics(run_dir: str | Path) -> dict:
    """One run's metrics, from its log alone: which Planner and Validator models really answered (from the LLM
    spans, stand-ins left out), LLM steps and failed replies, breaker steps, how often the Planner proposed
    exactly the solver's SLEEP list, Validator vetoes per proposed sleep, rollbacks per 100 sleeps, step
    times, tokens per LLM step and the kWh saved, plus the run's network, profile and date for grouping.
    """
    run_dir = Path(run_dir)
    cfg = json.loads((run_dir / "run_config.json").read_text()) if (run_dir / "run_config.json").exists() else {}
    rows = sorted((json.loads(x) for x in (run_dir / "iterations.jsonl").read_text().splitlines() if x.strip()),
                  key=lambda r: r["iteration"])
    models: set[str] = set()              # the LLMs that planned and validated (stand-ins left out)
    vmodels: set[str] = set()
    llm_steps = failed = copies = cand_steps = degraded = 0
    proposed_sleeps = vetoes = sleeps = rollbacks = 0
    tokens = 0
    tokens_steps = 0
    totals, planners, validators = [], [], []
    kwh = 0.0
    for r in rows:
        spans = (r.get("trace") or {}).get("spans") or []
        real = lambda prefix: {str(s.get("model") or "") for s in spans if s["name"].startswith(prefix)
                               and not str(s.get("model") or "").startswith(STANDIN_MODELS)}
        step_models, step_vmodels = real("llm.planner"), real("llm.validator")
        models |= step_models
        vmodels |= step_vmodels
        asked = bool(step_models)
        if asked:
            llm_steps += 1
            if r.get("planner_status") in FAILED or r.get("validator_status") in FAILED:
                failed += 1
            cands = set((r.get("tool_blocks") or {}).get("sleep_candidates") or [])
            if cands:
                cand_steps += 1
                prop = {a["cell_id"] for a in r.get("proposed_actions") or [] if a.get("action") == "sleep"}
                copies += prop == cands
            t = [s for s in spans if s["name"].startswith("llm.") and s.get("tokens_in") is not None]
            if t:
                tokens += sum(int(s["tokens_in"]) + int(s.get("tokens_out") or 0) for s in t)
                tokens_steps += 1
        degraded += bool(r.get("degraded_mode"))
        if step_vmodels:                       # an LLM Validator was asked at this step
            proposed_sleeps += sum(1 for a in r.get("proposed_actions") or [] if a.get("action") == "sleep")
            vetoes += sum(1 for a in r.get("rejected_actions") or [] if a.get("rejected_by") == "gr.validator_veto")
        sleeps += sum(1 for a in r.get("approved_actions") or [] if a.get("action") == "sleep")
        o = r.get("ops") or {}
        rollbacks += len(o.get("rollback") or {})
        kwh += float((o.get("energy") or {}).get("saved_kwh") or 0.0)
        if r.get("total_elapsed_s") is not None:
            totals.append(float(r["total_elapsed_s"]))
        if r.get("planner_elapsed_s"):
            planners.append(float(r["planner_elapsed_s"]))
        if r.get("validator_elapsed_s"):
            validators.append(float(r["validator_elapsed_s"]))
    planner = ",".join(sorted(m for m in models if m)) or f"stand-in ({cfg.get('planner') or 'none'})"
    standin = not models
    return {"run": run_dir.name, "path": str(run_dir), "date": str(rows[0]["timestamp"])[:10] if rows else "",
            "network": f"{cfg.get('backend', '?')}:{cfg.get('data_dir', '?')}", "profile": cfg.get("traffic_profile"),
            "planner": planner, "validator": ",".join(sorted(m for m in vmodels if m)) or "stand-in",
            "standin": standin, "steps": len(rows), "llm_steps": llm_steps,
            "fallback_rate": round(failed / llm_steps, 3) if llm_steps else None,
            "degraded_steps": degraded,
            "copy_rate": round(copies / cand_steps, 3) if cand_steps else None, "candidate_steps": cand_steps,
            "proposed_sleeps": proposed_sleeps, "vetoes": vetoes,
            "veto_rate": round(vetoes / proposed_sleeps, 3) if proposed_sleeps else None,
            "sleeps": sleeps, "rollbacks": rollbacks,
            "rollbacks_per_100": round(100 * rollbacks / sleeps, 2) if sleeps else 0.0,
            "step_p95_s": round(_pct(totals, 0.95), 2) if totals else None,
            "planner_mean_s": round(statistics.mean(planners), 2) if planners else None,
            "validator_mean_s": round(statistics.mean(validators), 2) if validators else None,
            "tokens_per_step": round(tokens / tokens_steps) if tokens_steps else None,
            "kwh": round(kwh, 2)}


def alerts(metrics: list[dict], cfg: dict | None = None) -> list[dict]:
    """Drift alerts over the runs, per network and Planner, in the given order (oldest first)."""
    cfg = cfg or yaml.safe_load(CONFIG.read_text())
    c, window = cfg["checks"], int(cfg.get("window", 7))
    groups: dict[tuple, list[dict]] = {}
    for m in metrics:
        groups.setdefault((m["network"], m["planner"]), []).append(m)
    out: list[dict] = []

    def alert(check: str, group: tuple, what: str, runs: list[dict]) -> None:
        """Record one alert: which check fired, for which network and Planner, what it saw, and the runs it is
        based on.
        """
        out.append({"check": check, "network": group[0], "planner": group[1], "what": what,
                    "runs": [m["run"] for m in runs]})

    for g, ms in groups.items():
        w = ms[-window:]
        last, before = w[-1], w[:-1]
        llm = [m for m in w if m["llm_steps"]]
        val = [m for m in w if m["validator"] != "stand-in"]
        prop = sum(m["proposed_sleeps"] for m in val)
        if val and prop >= c["validator_silent"]["min_proposals"] and not sum(m["vetoes"] for m in val):
            alert("validator_silent", g, f"the Validator rejected none of {prop} sleep proposals over {len(val)} "
                                         f"day(s)", val)
        judged = [m for m in llm if not m["standin"] and m["candidate_steps"]]
        cs = sum(m["candidate_steps"] for m in judged)
        if cs >= c["planner_copies"]["min_steps"]:
            rate = sum(m["copy_rate"] * m["candidate_steps"] for m in judged) / cs
            if rate >= c["planner_copies"]["max_copy_rate"]:
                alert("planner_copies", g, f"the Planner proposed exactly the solver's SLEEP list at {100 * rate:.0f} % "
                                           f"of {cs} steps", judged)
            elif rate <= c["planner_never_copies"]["min_copy_rate"]:
                alert("planner_never_copies", g, f"the Planner matched the solver's SLEEP list at only "
                                                 f"{100 * rate:.0f} % of {cs} steps", judged)
        ls = sum(m["llm_steps"] for m in llm)
        if ls >= c["fallbacks"]["min_steps"]:
            rate = sum((m["fallback_rate"] or 0) * m["llm_steps"] for m in llm) / ls
            if rate > c["fallbacks"]["max_rate"]:
                alert("fallbacks", g, f"LLM replies failed at {100 * rate:.0f} % of {ls} steps (those steps failed "
                                      f"closed)", llm)
        deg = [m for m in w if m["degraded_steps"]]
        if len(deg) >= c["degraded"]["min_days"]:
            alert("degraded", g, f"the circuit breaker opened on {len(deg)} of {len(w)} days", deg)
        if before:
            mean_rb = statistics.mean(m["rollbacks_per_100"] for m in before)
            if (last["rollbacks"] >= c["rollbacks_up"]["min_rollbacks"]
                    and last["rollbacks_per_100"] > c["rollbacks_up"]["factor"] * max(mean_rb, 0.5)):
                alert("rollbacks_up", g, f"{last['rollbacks']} rollbacks ({last['rollbacks_per_100']} per 100 sleeps) "
                                         f"on the latest day, against {mean_rb:.1f} before", [last])
            same = [m for m in before if m["profile"] == last["profile"]]
            if len(same) >= c["savings_down"]["min_days"]:
                med = statistics.median(m["kwh"] for m in same)
                if med > 0 and last["kwh"] < c["savings_down"]["factor"] * med:
                    alert("savings_down", g, f"{last['kwh']} kWh saved on the latest day, against a median of "
                                             f"{med:.2f} on {len(same)} earlier {last['profile']} days", [last])
            tok = [m["tokens_per_step"] for m in before if m["tokens_per_step"]]
            if last["tokens_per_step"] and len(tok) >= c["tokens_up"]["min_days"]:
                med = statistics.median(tok)
                if last["tokens_per_step"] > c["tokens_up"]["factor"] * med:
                    alert("tokens_up", g, f"{last['tokens_per_step']} tokens per LLM step on the latest day, against "
                                          f"a median of {med:.0f}", [last])
        if last["step_p95_s"] is not None and last["step_p95_s"] > c["slow_steps"]["max_share_of_step"] * STEP_S:
            alert("slow_steps", g, f"95 % of steps took up to {last['step_p95_s']} s on the latest day (the step is "
                                   f"{STEP_S:g} s)", [last])
    return out


COLUMNS = [("date", "Day"), ("run", "Run"), ("planner", "Planner"), ("llm_steps", "LLM steps"),
           ("fallback_rate", "Failed replies"), ("copy_rate", "Copied the solver"), ("veto_rate", "Vetoed"),
           ("rollbacks_per_100", "Rollbacks /100 sleeps"), ("step_p95_s", "Step p95 s"),
           ("tokens_per_step", "Tokens /step"), ("kwh", "kWh")]


def _cell(k: str, v) -> str:
    """One metric as a table cell: rates in %, the run name as code, missing as a dash."""
    if v is None:
        return "–"
    if k in ("fallback_rate", "copy_rate", "veto_rate"):
        return f"{100 * v:.0f} %"
    return f"`{v}`" if k == "run" else str(v)


def to_markdown(metrics: list[dict], found: list[dict]) -> str:
    """The "Agent health" section: a row of metrics per run, then the drift alerts."""
    L = ["## Agent health", "", "| " + " | ".join(t for _, t in COLUMNS) + " |", "|" + "---|" * len(COLUMNS)]
    L += ["| " + " | ".join(_cell(k, m.get(k)) for k, _ in COLUMNS) + " |" for m in metrics]
    L += ["", "Drift alerts:" if found else "No drift alerts.", ""]
    L += [f"- **{a['check']}** ({a['network']}, {a['planner']}): {a['what']}" for a in found]
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> None:
    """CLI: compute the metrics of each run (oldest first), the alerts under --config, print them and, with
    --json, keep them.
    """
    p = argparse.ArgumentParser(description="Metrics per run and drift alerts.")
    p.add_argument("runs", nargs="+")
    p.add_argument("--config", default=str(CONFIG))
    p.add_argument("--json", default=None)
    a = p.parse_args(argv)
    ms = [run_metrics(r) for r in a.runs]
    found = alerts(ms, yaml.safe_load(Path(a.config).read_text()))
    if a.json:
        Path(a.json).write_text(json.dumps({"runs": ms, "alerts": found}, indent=1))
    print(to_markdown(ms, found))


if __name__ == "__main__":
    main()
