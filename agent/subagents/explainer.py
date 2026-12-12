"""
The explainer (plan step 7): what each step did, in one line a NOC engineer can read, with the rule ids
behind it; and a daily report.

    line = explain_step(row, spec)                       # agent/harness.py, when "explainer" is on
    python -m agent.subagents.explainer RUN_DIR [--llm] [--out report.md]

The step line is code: it reads the log row (agent/harness.IterationResult.to_dict), so it makes no LLM call
and cannot misstate a rule id. The report is code too; --llm asks the Planner's model once for a short
summary paragraph on top, from the report's own figures.

Role in the harness: the "tell people what happened" end of the loop. AgentHarness calls explain_step() on
every step when the explainer sub-agent is on, and the line is logged under subagents.explanation, where the
dashboard shows it; noc_report() is the code-only daily summary that agent/daily_report.py extends for the NOC
and management.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


def _cells(xs) -> str:
    """Cell ids as a short sorted list: the first eight, then "(+N)"."""
    xs = sorted(xs)
    return ", ".join(map(str, xs[:8])) + (f" (+{len(xs) - 8})" if len(xs) > 8 else "")


def _rules(actions: list[dict]) -> str:
    """The rule ids behind a group of actions, as " [id, id]" (empty when none)."""
    ids = sorted({r for a in actions for r in (a.get("rule_ids") or [])})
    return f" [{', '.join(ids)}]" if ids else ""


def explain_step(row: dict, spec=None) -> str:
    """One line for one step's log row."""
    t = str(row.get("timestamp", ""))[11:16]
    app = row.get("approved_actions") or []
    parts = []
    for verb, keep in (("slept", lambda a: a["action"] == "sleep"), ("woke", lambda a: a["action"] == "wake"),
                       ("cut capacity on", lambda a: a["action"] == "set" and a.get("reduce")),
                       ("restored", lambda a: a["action"] == "set" and not a.get("reduce"))):
        acts = [a for a in app if keep(a)]
        if acts:
            parts.append(f"{verb} {_cells({a['cell_id'] for a in acts})}{_rules(acts)}")
    rej = Counter(r.get("rejected_by", "?") for r in row.get("rejected_actions") or [])
    if rej:
        parts.append("refused " + ", ".join(f"{n} by {rid}" for rid, n in sorted(rej.items())))
    ops = row.get("ops") or {}
    if ops.get("rollback"):
        parts.append(f"rolled back {_cells(int(c) for c in ops['rollback'])} [verify.rollback]")
    held = (ops.get("guidance") or {}).get("held") or {}
    if held:
        parts.append(f"held {len(held)} cell(s) by change control")
    tb = row.get("tool_blocks") or {}
    if tb.get("throughput_blocked"):
        parts.append("no new sleeps: throughput guard [guard.throughput]")
    kp = row.get("post_kpis") or row.get("pre_kpis") or {}
    tp = kp.get("avg_throughput_mbps")
    mode = row.get("mode")
    who = ""
    if mode == "agent":
        ag = row.get("agent") or {}
        tools = ", ".join(c["tool"] for c in ag.get("tool_calls") or [])
        who = (f"agent on {', '.join(sorted(row.get('exceptions') or {}))}"
               + (f" (tools: {tools})" if tools else "")
               + (f", ESCALATED: {ag['escalate']}" if ag.get("escalate") else "")
               + (f", held: {ag['hold']}" if ag.get("hold") else ""))
    elif mode == "solver":
        who = "solver"
    head = f"{t}" + (f" {who}:" if who else ":")
    body = "; ".join(parts) if parts else "no change"
    return f"{head} {body}" + (f" — users at {tp:.2f} Mbit/s" if isinstance(tp, (int, float)) else "")


def _spans(times: list[str]) -> str:
    """["08:00", "08:15", "08:30", "18:00"] -> "08:00-08:30, 18:00": consecutive 15-min steps joined."""
    def m(t):
        """Minutes since midnight of an "HH:MM" time."""
        return int(t[:2]) * 60 + int(t[3:5])
    out, start, last = [], None, None
    for t in times:
        if start is not None and m(t) == m(last) + 15:
            last = t
            continue
        if start is not None:
            out.append(start if start == last else f"{start}-{last}")
        start = last = t
    if start is not None:
        out.append(start if start == last else f"{start}-{last}")
    return ", ".join(out)


def noc_report(rows: list[dict], intent_mbps: float | None = None, title: str = "") -> str:
    """The day's report, in Markdown."""
    n = len(rows)
    modes = Counter(r.get("mode") or "llm" for r in rows)
    llm_calls = sum(sum(1 for s in (r.get("trace") or {}).get("spans", []) if s["name"].startswith("llm."))
                    for r in rows)
    saved = sum(((r.get("ops") or {}).get("energy") or {}).get("saved_kwh", 0.0) for r in rows)
    tps = [((r.get("post_kpis") or r.get("pre_kpis") or {}).get("avg_throughput_mbps")) for r in rows]
    under = [r for r, tp in zip(rows, tps) if intent_mbps is not None and tp is not None and tp < intent_mbps]
    exc = Counter(x for r in rows for x in (r.get("exceptions") or {}))
    esc = [(str(r["timestamp"])[11:16], (r.get("agent") or {}).get("escalate")) for r in rows
           if (r.get("agent") or {}).get("escalate")]
    rolls = [(str(r["timestamp"])[11:16], sorted(int(c) for c in (r.get("ops") or {}).get("rollback", {})))
             for r in rows if (r.get("ops") or {}).get("rollback")]
    inv = [(str(r["timestamp"])[11:16], r["investigation"]) for r in rows if r.get("investigation")]
    lines = [f"# NOC report{(' — ' + title) if title else ''}", "",
             f"- Steps: {n}; decided by the solver {modes.get('solver', 0)}, by the agent {modes.get('agent', 0)}"
             + (f", by the Planner LLM {modes['llm']}" if modes.get("llm") else ""),
             f"- LLM calls: {llm_calls}" if any(r.get("trace") for r in rows) else "- LLM calls: not traced",
             f"- Energy saved: {saved:.2f} kWh",
             (f"- Steps under the intent ({intent_mbps:g} Mbit/s): {len(under)}" if intent_mbps is not None else ""),
             ""]
    if any(r.get("intents") for r in rows):         # structured intents (plan step 8, agent/intent.py)
        from agent.intent import day_report
        lines += ["## Intents", ""]
        for iid, d in day_report(rows).items():
            f = d.get("final") or {}
            if "kWh" in str(f.get("why", "")):
                lines.append(f"- {iid}: {f.get('value')} of {f.get('target'):g} kWh, {f.get('status')}")
            else:
                misses = [str(r["timestamp"])[11:16] for r in rows
                          if (r.get("intents") or {}).get(iid, {}).get("status") == "missed"]
                share = "–" if d["met_share"] is None else f"{100 * d['met_share']:.0f} %"
                lines.append(f"- {iid}: met at {share} of {d['active_steps']} active steps"
                             + (f"; missed at {len(misses)} ({_spans(misses)})" if misses else ""))
        lines.append("")
    if exc:
        lines += ["## Exceptions", "", *(f"- {rid}: {k} step(s)" for rid, k in sorted(exc.items())), ""]
    if esc:
        lines += ["## Escalations", "", *(f"- {t}: {why}" for t, why in esc), ""]
    if rolls:
        lines += ["## Rollbacks", "", *(f"- {t}: cells {_cells(cs)}" for t, cs in rolls), ""]
    if inv:
        lines += ["## Investigations", ""]
        for t, f in inv:
            for c in f.get("cells", []):
                lines.append(f"- {t} cell {c['cell_id']} ({c.get('sector', '')}): {c['cause']}; "
                             f"{c['action']}" + (f"; proposed override: {c['override']['params']}"
                                                  if c.get("override") else ""))
        lines.append("")
    lines += ["## Steps", "", *(f"- {r.get('explanation') or explain_step(r)}" for r in rows
                                 if (r.get("approved_actions") or r.get("exceptions") or (r.get("ops") or {}).get("rollback"))),
              ""]
    return "\n".join(x for x in lines if x is not None)


def summarise(report: str, llm) -> str:
    """One paragraph on top of the report, from the report's own text (one LLM call)."""
    from agent.llm_call import call
    out = call(llm, [{"role": "system", "content": "You write a 3-sentence summary of a RAN energy-saving day "
                                                   "for a network operations engineer. Use only the figures in "
                                                   "the report; name rule ids as given. No speculation."},
                     {"role": "user", "content": report[:12000]}])
    return out.content.strip() if out.status == "ok" else f"(summary unavailable: {out.status})"


def main(argv: list[str] | None = None) -> int:
    """CLI: build the NOC daily report of one run folder (intent from --intent or its run_config.json),
    optionally with the LLM summary paragraph, print it and write it to --out.
    """
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("run", help="a run folder with iterations.jsonl")
    ap.add_argument("--intent", type=float, default=None, help="the intent in Mbit/s (default: the run config's)")
    ap.add_argument("--llm", action="store_true", help="add an LLM summary paragraph (one call)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    run = Path(a.run)
    rows = [json.loads(x) for x in (run / "iterations.jsonl").read_text().splitlines() if x]
    intent = a.intent
    if intent is None and (run / "run_config.json").exists():
        cfg: Any = json.loads((run / "run_config.json").read_text())
        try:
            intent = float(str(cfg.get("intent", "")).split()[0])
        except (ValueError, IndexError):
            intent = None
    text = noc_report(rows, intent, run.name)
    if a.llm:
        from experiments.common import get_llm
        text = text.replace("\n\n", f"\n\n{summarise(text, get_llm())}\n\n", 1)
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
