"""
The intent front end (plan step 8, agent/intent.py draft): an operator's words -> a structured intent set, scored
for the grammar and the LLM on the same phrasings. A draft passes when it loads (agent/intent.load: schema,
conflicts) and states exactly the expected intents (scope, kind, target, window; ids and priorities aside).
A phrasing with nothing the system can express passes when the drafter says so instead of inventing an intent.

    python -m eval.eval_intents [--local] [--model nemotron] [--repeats 3] [--json OUT]

--local reaches the local vLLM server without a key (experiments/common.get_local_llm).

Role in the harness: the evidence for the intent front end of plan step 8. It decides whether an operator's
words may be drafted by the grammar alone or need the LLM (`python -m agent.intent draft --llm`); whichever
drafts, agent/intent.load checks the result before a run can use it.
"""
from __future__ import annotations

import argparse
import json
import sys

from agent.intent import IntentError, draft, draft_llm, load

# (words, the expected intents as {(scope, kind, target, window)}; None: nothing expressible)
CASES = [
    ("keep the network above 5 Mbps, keep downtown above 5.5 Mbps by day and save 12 kWh a day",
     {("all", "min_user_throughput_mbps", 5.0, ""), ("place:downtown", "min_user_throughput_mbps", 5.5, "07:00-22:00"),
      ("all", "energy_saving_kwh_day", 12.0, "")}),
    ("Downtown needs at least 5.5 Mbit/s by day; everyone else gets 5. Aim to save 12 kWh daily.",
     {("all", "min_user_throughput_mbps", 5.0, ""), ("place:downtown", "min_user_throughput_mbps", 5.5, "07:00-22:00"),
      ("all", "energy_saving_kwh_day", 12.0, "")}),
    ("keep the stadium above 8 Mbps in the evening and save energy",
     {("place:stadium", "min_user_throughput_mbps", 8.0, "17:00-22:00")}),
    ("At night the whole network may drop to 3 Mbps, but downtown stays above 6 around the clock.",
     {("all", "min_user_throughput_mbps", 3.0, "22:00-07:00"), ("place:downtown", "min_user_throughput_mbps", 6.0, "")}),
    ("keep latency under 20 ms downtown", None),
]


def normal(intents: list[dict]) -> set:
    """Intents reduced to comparable keys: (scope as all / place / sectors, kind, target, window), ids and
    priorities left out.
    """
    out = set()
    for d in intents:
        sc = d.get("scope")
        key = ("all" if sc == "all" else "place:" + str(sc["places"][0]).lower() if sc.get("places")
               else "sectors:" + ",".join(sorted(sc.get("sectors") or [])))
        kind, target = next(iter(d["expectation"].items()))
        out.add((key, kind, float(str(target).lstrip(">= ")), d.get("window") or ""))
    return out


def judge(res: dict, expect: set | None) -> tuple[bool, str]:
    """(passed, why) for one draft: for an inexpressible phrasing it must say unclear; otherwise the draft
    must load (schema, conflicts) and state exactly the expected intents.
    """
    if expect is None:
        return "intents" not in res, "said unclear" if "intents" not in res else f"invented {normal(res['intents'])}"
    if "intents" not in res:
        return False, f"unclear: {res.get('unclear')}"
    try:
        load({"intents": res["intents"]})
    except IntentError as e:
        return False, f"rejected: {str(e).splitlines()[0]}"
    got = normal(res["intents"])
    return got == expect, "exact" if got == expect else f"got {sorted(got)}"


def run(llm=None, repeats: int = 1) -> dict:
    """Score the grammar once and the LLM `repeats` times on every phrasing; the per-case results and the pass
    counts.
    """
    rows = []
    for words, expect in CASES:
        ok, why = judge(draft(words), expect)
        row = {"words": words, "grammar": ok, "grammar_why": why, "llm": []}
        if llm is not None:
            for _ in range(repeats):
                ok, why = judge(draft_llm(words, llm), expect)
                row["llm"].append({"ok": ok, "why": why})
        rows.append(row)
    return {"cases": rows, "grammar_passed": sum(r["grammar"] for r in rows), "n": len(rows),
            "llm_passed": sum(x["ok"] for r in rows for x in r["llm"]), "llm_n": sum(len(r["llm"]) for r in rows)}


def main(argv: list[str] | None = None) -> int:
    """CLI: run the eval (the grammar only with --no-llm), print a line per case and drafter and the totals,
    and write --json.
    """
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--model", default=None)
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--json", default=None)
    a = ap.parse_args(argv)
    llm = None
    if not a.no_llm:
        from experiments.common import get_llm, get_local_llm
        llm = get_local_llm(a.model) if a.local else get_llm(a.model)
    res = run(llm, a.repeats)
    for r in res["cases"]:
        print(f"- {r['words']}\n    grammar: {'PASS' if r['grammar'] else 'fail'} ({r['grammar_why']})")
        for k, x in enumerate(r["llm"]):
            print(f"    llm #{k + 1}: {'PASS' if x['ok'] else 'fail'} ({x['why']})")
    print(f"grammar {res['grammar_passed']}/{res['n']}" +
          (f", llm {res['llm_passed']}/{res['llm_n']}" if res["llm_n"] else ""))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(res, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
