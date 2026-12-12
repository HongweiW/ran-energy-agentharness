"""
Daily and weekly reports for the NOC and management (plan step 12, roadmap #10 step 5): what a day of the loop
saved, whether the service held, what went wrong and what the agent handed to people, in plain language. Each
incident names its step, time and trace id, the key to the step in the log, the dashboard and the traces.

  savings      modelled at the radio units (experiments/ops_report.score, agent/energy_model.py), and measured
               on the server against baseline days when --baseline is given (agent/mv.py)
  service      steps below intent on the network mean (and how many had a cell asleep), steps where a sleeping
               cell's coverage cell was over 85 % PRB or its users under intent, the structured intents' met share
  incidents    rollbacks, deep wakes that came late, pre-check refusals, spells below intent, safety events
               (the LLM circuit breaker), live sources that failed
  people       escalations and holds by the agent, approvals asked and their outcome, actions only recommended,
               operator overrides in force
  health       (plan step 13, eval/drift.py) per day: failed LLM replies, how often the Planner copied the solver,
               Validator vetoes, rollbacks per 100 sleeps, step time, tokens; and the drift alerts over the days

    python -m agent.daily_report RUN [RUN ...] [--baseline RUN ...] [--write DIR]

One run: that day's report. Several (a week): a table with a row per day and the totals, then each day's report.

Role in the harness: the people-facing end of the loop. It reads only what the runs wrote (iterations.jsonl,
run_config.json, the governance folder) and combines experiments/ops_report.score (modelled savings and
service), agent/intent.day_report (intents), agent/mv.report (measured savings) and eval/drift.py (agent
health) into one page per day or week. Nothing in the loop depends on it.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def _rows(run_dir: Path) -> list[dict]:
    """The run's log rows, in step order."""
    return sorted((json.loads(x) for x in (run_dir / "iterations.jsonl").read_text().splitlines() if x.strip()),
                  key=lambda r: r["iteration"])


def _names(rows: list[dict]) -> dict[int, str]:
    """{cell id: sector name} from the first step that has per-sector KPIs ({} if none)."""
    for r in rows:
        per_site = (r.get("pre_kpis") or {}).get("per_site") or {}
        if per_site:
            return dict(enumerate(sorted(per_site)))
    return {}


def _ref(r: dict) -> dict:
    """The key to one step in every other view: its step number, time of day and trace id."""
    return {"step": r["iteration"], "time": str(r["timestamp"])[11:16],
            "trace": (r.get("trace") or {}).get("trace_id", "")}


def day(run_dir: str | Path, baseline: list[str | Path] | None = None, grid_kg_per_kwh: float = 0.25) -> dict:
    """One day's report as a dict (to_markdown renders it)."""
    from experiments.ops_report import score
    run_dir = Path(run_dir)
    cfg = json.loads((run_dir / "run_config.json").read_text()) if (run_dir / "run_config.json").exists() else {}
    rows = _rows(run_dir)
    intent = float(str(cfg.get("intent", "5")).split()[0])
    names = _names(rows)
    name = lambda c: names.get(int(c), f"cell {c}")
    s = score(rows, intent)

    incidents: list[dict] = []
    people: list[dict] = []
    spell: dict | None = None                     # a run of steps below intent
    intents: dict[str, dict] = {}
    asleep_max = 0
    for r in rows:
        ref = _ref(r)
        o = r.get("ops") or {}
        for c, why in (o.get("rollback") or {}).items():
            incidents.append({**ref, "kind": "rollback", "cell": name(c), "what": why})
        for c in o.get("late_wakes") or []:
            incidents.append({**ref, "kind": "late deep wake", "cell": name(c), "what": "deep sleep warmed up late"})
        for x in o.get("precheck_rejected") or []:
            c = x.get("cell_id") if isinstance(x, dict) else x
            incidents.append({**ref, "kind": "pre-check refused", "cell": name(c),
                              "what": (x.get("why") if isinstance(x, dict) else "") or "sleep refused before it went"})
        for ev in r.get("safety_events") or []:
            incidents.append({**ref, "kind": "safety", "cell": "", "what": ev})
        for tool, e in (r.get("sources") or {}).items():
            if not e.get("ok", True):
                incidents.append({**ref, "kind": "source failed", "cell": "", "what": f"{tool}: {e.get('error', '')}"})
        state = r.get("post_kpis") or r.get("pre_kpis") or {}
        asleep = int(state.get("sleeping_cells") or 0)
        asleep_max = max(asleep_max, asleep)
        if r.get("qos_violated"):
            tp = state.get("avg_throughput_mbps")
            if spell is None:
                spell = {**ref, "kind": "below intent", "cell": "", "end": ref["time"], "steps": 0, "min_tp": tp,
                         "asleep_steps": 0}
            spell["steps"] += 1
            spell["end"] = ref["time"]
            spell["asleep_steps"] += asleep > 0
            if tp is not None and (spell["min_tp"] is None or tp < spell["min_tp"]):
                spell["min_tp"] = tp
        elif spell is not None:
            incidents.append(spell)
            spell = None
        # what went to people
        a = r.get("agent") or {}
        for k in ("escalate", "hold"):
            if a.get(k):
                people.append({**ref, "kind": "escalated" if k == "escalate" else "held", "what": str(a[k])})
        g = r.get("governance") or {}
        if g.get("approval"):
            ap = g["approval"]
            people.append({**ref, "kind": "approval", "what": f"{ap.get('actions')} action(s), request "
                                                              f"{ap.get('request')}: {ap.get('outcome')}"})
        if r.get("recommended_actions"):
            people.append({**ref, "kind": "recommended", "what": f"{len(r['recommended_actions'])} action(s) "
                                                                 "recommended, not applied"})
        for iid, st in (r.get("intents") or {}).items():
            d = intents.setdefault(iid, {"met": 0, "at_risk": 0, "missed": 0, "active": 0, "last": None,
                                         "target": st.get("target")})
            status = st.get("status")
            if status in ("met", "at_risk", "missed"):
                d[status] += 1
                d["active"] += 1
            d["last"] = {"status": status, "why": st.get("why")}
    if spell is not None:
        incidents.append(spell)
    for spl in incidents:
        if spl["kind"] == "below intent":
            spl["what"] = (f"{spl['steps']} step(s) to {spl['end']}, lowest {spl['min_tp']} Mbit/s; "
                           + (f"a cell asleep in {spl['asleep_steps']}" if spl["asleep_steps"] else "no cell asleep"))
    rep = {"run": str(run_dir), "date": str(rows[0]["timestamp"])[:10] if rows else "",
           "network": f"{cfg.get('backend', '?')}:{cfg.get('data_dir', '?')}", "profile": cfg.get("traffic_profile"),
           "condition": cfg.get("condition"), "steps": len(rows), "intent_mbps": intent,
           "policy_hash": next((r.get("policy_hash") for r in rows if r.get("policy_hash")), None),
           "savings": {"modelled_kwh": s["kwh_per_day"] * len(rows) / 96, "modelled_eur": s["eur_per_day"] * len(rows) / 96,
                       "deep_cell_h": s["deep_cell_h"], "light_cell_h": s["light_cell_h"]},
           "service": {"below_intent_steps": sum(1 for r in rows if r.get("qos_violated")),
                       "below_intent_with_sleep": sum(1 for r in rows if r.get("qos_violated") and
                                                      int((r.get("post_kpis") or r.get("pre_kpis") or {})
                                                          .get("sleeping_cells") or 0) > 0),
                       "hidden_cov_steps": s["hidden_cov_steps"], "hidden_qos_steps": s["hidden_qos_steps"],
                       "p5_mbps": s.get("p5_mbps")},
           "stability": {"switches": s["switches"], "pingpong": s["pingpong"], "max_switch_step": s["max_switch_step"],
                         "asleep_max": asleep_max},
           "intents": {k: {**v, "met_share": round(v["met"] / v["active"], 3) if v["active"] else None}
                       for k, v in intents.items()},
           "incidents": incidents, "people": people}
    rep["savings"] = {k: round(v, 2) if isinstance(v, float) else v for k, v in rep["savings"].items()}
    rep["savings"]["modelled_kg_co2e"] = round(rep["savings"]["modelled_kwh"] * grid_kg_per_kwh, 2)
    if baseline:
        from agent.mv import report as mv_report
        mv = mv_report(baseline, run_dir, grid_kg_per_kwh)
        rep["measured"] = {m: v["savings"] for m, v in mv["meters"].items()}
        rep["measured_fit_ok"] = {m: v["fit_ok"] for m, v in mv["meters"].items()}
        rep["measured_per_cell"] = {m: v["per_cell"] for m, v in mv["meters"].items() if v.get("per_cell")}
    return rep


KIND_ORDER = ("below intent", "rollback", "late deep wake", "pre-check refused", "safety", "source failed")


def to_markdown(rep: dict) -> str:
    """One day's report as Markdown: summary, savings (modelled and, if given, measured), service, intents,
    incidents grouped by step and kind, and what went to people.
    """
    sv, se, st = rep["savings"], rep["service"], rep["stability"]
    inc, ppl = rep["incidents"], rep["people"]
    rollbacks = sum(1 for x in inc if x["kind"] == "rollback")
    esc = sum(1 for x in ppl if x["kind"] in ("escalated", "held", "approval"))
    L = [f"# Energy saving: day report {rep['date']}", "",
         f"Network `{rep['network']}`, profile {rep['profile']}, {rep['condition']}, {rep['steps']} steps of 15 min, "
         f"intent {rep['intent_mbps']:g} Mbit/s, policy {rep['policy_hash']}. Run `{Path(rep['run']).name}`.", "",
         "## Summary", ""]
    meas = (rep.get("measured") or {}).get("module_w")
    meas_txt = ""
    if meas:
        meas_txt = (f" Measured on the server against the baseline: {meas['avoided_kwh']:+.3f} ± {meas['ci90_kwh']:.3f} "
                    f"kWh ({meas['avoided_pct']:+.2f} %)" + ("" if meas["significant"] else ", not significant") + ".")
        pc = (rep.get("measured_per_cell") or {}).get("module_w")
        if pc:
            meas_txt += (f" Within the day the sleeps took {-pc['w_per_asleep_cell']:.2f} ± {pc['ci90_w']:.2f} W per "
                         f"sleeping cell off the server: {pc['avoided_kwh']:+.3f} ± {pc['ci90_kwh']:.3f} kWh"
                         + ("" if pc["significant"] else ", not significant") + ".")
    L.append(f"Saved {sv['modelled_kwh']:.2f} kWh (€{sv['modelled_eur']:.2f}, {sv['modelled_kg_co2e']:.2f} kg CO2e), "
             f"modelled at the radio units.{meas_txt} At most {st['asleep_max']} cells were asleep at once; "
             f"{st['switches']} switches, {st['pingpong']} ping-pongs.")
    L.append("")
    L.append(f"Users were below intent in {se['below_intent_steps']} step(s)"
             + (f", {se['below_intent_with_sleep']} of them with a cell asleep" if se["below_intent_steps"] else "")
             + f". {rollbacks} rollback(s), {len(inc) - rollbacks} other incident(s); "
             + f"{esc} item(s) went to people.")
    L.append("")
    if rep["intents"]:
        L += ["## Intents", "", "| Intent | Met share (active steps) | At risk | Missed | End of day |", "|---|---|---|---|---|"]
        for k, v in rep["intents"].items():
            share = f"{100 * v['met_share']:.0f} % of {v['active']}" if v["met_share"] is not None else "never active"
            last = v["last"] or {}
            L.append(f"| {k} | {share} | {v['at_risk']} | {v['missed']} | {last.get('status')}"
                     f"{': ' + last['why'] if last.get('why') else ''} |")
        L.append("")
    L += ["## Incidents", ""]
    if inc:
        L += ["| Time | Step | What | Cells | Detail | Trace |", "|---|---|---|---|---|---|"]
        groups: dict[tuple, list[dict]] = {}          # one row per step and kind
        for x in inc:
            groups.setdefault((x["step"], x["kind"]), []).append(x)
        for (step, kind), xs in sorted(groups.items(), key=lambda kv: (
                kv[0][0], KIND_ORDER.index(kv[0][1]) if kv[0][1] in KIND_ORDER else 9)):
            cells = [x["cell"] for x in xs if x["cell"]]
            what = xs[0]["what"] if len(xs) == 1 else f"{len(xs)} of them; the first: {xs[0]['what']}"
            L.append(f"| {xs[0]['time']} | {step} | {kind} | {', '.join(cells)} | {what} | {xs[0]['trace']} |")
    else:
        L.append("None.")
    L += ["", "## Handed to people", ""]
    if ppl:
        L += ["| Time | Step | What | Detail | Trace |", "|---|---|---|---|---|"]
        rec = [x for x in ppl if x["kind"] == "recommended"]
        for x in [x for x in ppl if x["kind"] != "recommended"]:
            L.append(f"| {x['time']} | {x['step']} | {x['kind']} | {x['what']} | {x['trace']} |")
        if rec:
            L.append(f"| {rec[0]['time']}–{rec[-1]['time']} | {rec[0]['step']}–{rec[-1]['step']} | recommended | "
                     f"{len(rec)} step(s) with actions recommended and not applied (recommend mode) | |")
    else:
        L.append("Nothing: the loop ran on its own.")
    L += ["", "## Service detail", "",
          f"- Hidden by the network mean: {se['hidden_cov_steps']} step(s) with a sleeping cell's coverage cell over "
          f"85 % PRB, {se['hidden_qos_steps']} with a sector's users under intent while a cell there slept.",
          f"- Sleep: {sv['light_cell_h']} cell-hours light, {sv['deep_cell_h']} deep.", ""]
    return "\n".join(L)


def week(reports: list[dict]) -> str:
    """Several days: a row per day and the totals."""
    L = ["# Energy saving: week report", "",
         "| Day | Run | kWh modelled | € | Measured kWh | Below intent (with sleep) | Rollbacks | To people | Intents met |",
         "|---|---|---|---|---|---|---|---|---|"]
    tot = {"kwh": 0.0, "eur": 0.0, "below": 0, "rb": 0, "ppl": 0}
    for rep in reports:
        sv, se = rep["savings"], rep["service"]
        rb = sum(1 for x in rep["incidents"] if x["kind"] == "rollback")
        ppl = sum(1 for x in rep["people"] if x["kind"] in ("escalated", "held", "approval"))
        meas = (rep.get("measured") or {}).get("module_w")
        met = [v["met_share"] for v in rep["intents"].values() if v["met_share"] is not None]
        L.append(f"| {rep['date']} | `{Path(rep['run']).name}` | {sv['modelled_kwh']:.2f} | {sv['modelled_eur']:.2f} | "
                 + (f"{meas['avoided_kwh']:+.3f} ± {meas['ci90_kwh']:.3f}" if meas else "–")
                 + f" | {se['below_intent_steps']} ({se['below_intent_with_sleep']}) | {rb} | {ppl} | "
                 + (f"{100 * min(met):.0f}–{100 * max(met):.0f} %" if met else "–") + " |")
        tot["kwh"] += sv["modelled_kwh"]
        tot["eur"] += sv["modelled_eur"]
        tot["below"] += se["below_intent_steps"]
        tot["rb"] += rb
        tot["ppl"] += ppl
    L.append(f"| **total** | {len(reports)} days | {tot['kwh']:.2f} | {tot['eur']:.2f} | | {tot['below']} | {tot['rb']} | "
             f"{tot['ppl']} | |")
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> None:
    """CLI: build the report of each run, the week table when there are several, and the agent-health section
    from eval/drift.py; print it and, with --write, keep REPORT.md and report.json.
    """
    p = argparse.ArgumentParser(description="Day and week reports for the NOC and management.")
    p.add_argument("runs", nargs="+")
    p.add_argument("--baseline", nargs="+", default=None, help="baseline days for measured savings (agent/mv.py)")
    p.add_argument("--grid-kg-per-kwh", type=float, default=0.25)
    p.add_argument("--write", default=None, help="folder for report.json and REPORT.md")
    a = p.parse_args(argv)
    reps = [day(r, a.baseline, a.grid_kg_per_kwh) for r in a.runs]
    from eval.drift import alerts, run_metrics, to_markdown as health
    ms = [run_metrics(r) for r in a.runs]
    found = alerts(ms)
    md = "\n".join(([week(reps)] if len(reps) > 1 else []) + [health(ms, found)] + [to_markdown(r) for r in reps])
    if a.write:
        out = Path(a.write)
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps({"days": reps, "health": {"runs": ms, "alerts": found}}
                                                    if len(reps) > 1 else {**reps[0], "health": {"runs": ms,
                                                                                                  "alerts": found}},
                                                    indent=1))
        (out / "REPORT.md").write_text(md)
    print(md)


if __name__ == "__main__":
    main()
