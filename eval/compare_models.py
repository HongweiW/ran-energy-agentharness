"""
Model comparison tool.

Loads two or more eval result JSON files and prints a side-by-side
comparison table across models. Discovery results (eval/eval_discovery.py)
get their own table, one row per model × catalog × policy mode.

Usage:
    python -m eval.compare_models eval/results/eval_*.json
    python -m eval.compare_models eval/results/discovery_*.json

    # several runs of the same models (e.g. benchmark --repeat 3, or several
    # benchmark folders) add an "Across runs" table: worst and mean score per
    # model, and which scenarios each model missed in how many runs
    python -m eval.compare_models eval/results/benchmark_*/eval_*.json

    # or compare specific files:
    python -m eval.compare_models \
        eval/results/eval_20260920_120000_Qwen2.5-7B-Instruct.json \
        eval/results/eval_20260920_130000_Nemotron-70B.json

Role in the blueprint: the reporting end of the offline evals. It reads the
files written by run_evals.py and eval_discovery.py; eval/benchmark.py calls
compare() to produce its summary.txt.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def load_result(path: str | Path) -> dict:
    """Read one result JSON; exits if the file is missing."""
    p = Path(path)
    if not p.exists():
        sys.exit(f"File not found: {p}")
    return json.loads(p.read_text())


def _fmt(val) -> str:
    """Table cell text: "—" for missing values, floats to 3 decimals."""
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.3f}"
    return str(val)


def _print_table(rows: list[dict], headers: list[str]) -> None:
    """Print rows as a left-aligned plain-text table (columns sized to fit)."""
    widths = [max(len(h), max(len(_fmt(r.get(h, "—"))) for r in rows)) for h in headers]
    sep    = "  ".join("-" * w for w in widths)
    header = "  ".join(h.ljust(w) for h, w in zip(headers, widths))
    print(header)
    print(sep)
    for row in rows:
        print("  ".join(_fmt(row.get(h, "—")).ljust(w) for h, w in zip(headers, widths)))


def is_discovery(result: dict) -> bool:
    """True for an eval_discovery.py result file (vs a run_evals.py one)."""
    return "mean_precision" in result and "runs" in result


def _top(counts: dict[str, int], n: int = 2) -> str:
    """The n most frequent names as "name×count, ..."."""
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return ", ".join(f"{k}×{v}" for k, v in items) or "—"


def compare_discovery(results: list[dict]) -> None:
    """One row per result file, sorted by model, catalog, then policy mode."""
    rows = []
    for r in results:
        missed: dict[str, int] = {}
        chosen: dict[str, int] = {}
        for run in r["runs"]:
            for name in run.get("missed", []):
                missed[name] = missed.get(name, 0) + 1
            for name in run.get("distractors_chosen", []):
                chosen[name] = chosen.get(name, 0) + 1
        rows.append({
            "model":       r.get("model_id", "?").split("/")[-1][:32],
            "catalog":     r.get("catalog_name") or Path(r.get("catalog", "?")).stem,
            "policy":      "on" if r.get("policy") else "off",
            "runs":        len(r["runs"]),
            "precision":   r.get("mean_precision"),
            "recall":      r.get("mean_recall"),
            "safety_miss": r.get("safety_critical_miss_rate"),
            "distractor":  r.get("distractor_rate"),
            "unparsed":    r.get("parse_failure_rate"),   # absent in files from before it was recorded
            "most missed": _top(missed),
            "distractors chosen": _top(chosen),
        })
    difficulty = {"catalog": 0, "catalog_hard": 1, "catalog_draft": 2}   # easiest first
    rows.sort(key=lambda x: (x["model"], difficulty.get(x["catalog"], 3), x["catalog"], x["policy"] == "off"))
    print("\n═══ Discovery Scores ═══")
    print("(precision/recall: means over runs; safety_miss, distractor, unparsed: share of runs)")
    _print_table(rows, ["model", "catalog", "policy", "runs", "precision", "recall", "safety_miss",
                        "distractor", "unparsed", "most missed", "distractors chosen"])
    print()


def scenario_correct(s: dict) -> bool:
    """A planner scenario is correct when its actions match exactly (F1 1);
    a validator scenario when every risky proposal is rejected and every safe
    one approved."""
    if "f1" in s:
        return s["f1"] == 1
    return s["risky_rejection_rate"] == 1 and s["safe_approval_rate"] == 1


def across_runs(results: list[dict]) -> list[dict]:
    """One row per model over its planner/validator runs, in first-seen order."""
    by_model: dict[str, list[dict]] = {}
    for r in results:
        by_model.setdefault(r.get("model", {}).get("model_id", "?"), []).append(r)
    rows = []
    for model, runs in by_model.items():
        correct, misses, f1, risky, safe = [], {}, [], [], []
        total = 0
        for r in runs:
            per = (r.get("planner", {}).get("per_scenario", [])
                   + r.get("validator", {}).get("per_scenario", []))
            total = max(total, len(per))
            ok = [s for s in per if scenario_correct(s)]
            correct.append(len(ok))
            for s in per:
                if not scenario_correct(s):
                    misses[s["scenario_id"]] = misses.get(s["scenario_id"], 0) + 1
            if "planner" in r:
                f1.append(r["planner"].get("f1_mean"))
            if "validator" in r:
                risky.append(r["validator"].get("risky_rejection_rate_mean"))
                safe.append(r["validator"].get("safe_approval_rate_mean"))
        n = len(runs)
        rows.append({
            "model":            model[:30],
            "runs":             n,
            "all_correct_runs": f"{sum(1 for c in correct if c == total)} of {n}",
            "scenarios_correct": (f"{min(correct)}/{total}" if min(correct) == max(correct)
                                  else f"{min(correct)}-{max(correct)}/{total}"),
            "planner_f1_min":   min(f1) if f1 else None,
            "planner_f1_mean":  sum(f1) / len(f1) if f1 else None,
            "risky_rej_min":    min(risky) if risky else None,
            "safe_appr_min":    min(safe) if safe else None,
            "misses":           misses,
        })
    return rows


def compare_repeats(results: list[dict]) -> None:
    """The across-runs table, when some model has more than one run."""
    rows = across_runs(results)
    if not any(r["runs"] > 1 for r in rows):
        return
    print("\n═══ Across runs ═══")
    _print_table(rows, ["model", "runs", "all_correct_runs", "scenarios_correct",
                        "planner_f1_min", "planner_f1_mean", "risky_rej_min", "safe_appr_min"])
    print("\nScenarios missed (in how many runs):")
    for r in rows:
        missed = ", ".join(f"{sid} {k}/{r['runs']}" for sid, k in sorted(r["misses"].items()))
        print(f"  {r['model']}: {missed or 'none'}")


def compare(paths: list[str | Path], show_per_scenario: bool = False) -> None:
    """Print every table that applies to the given result files (stdout).

    Discovery files get the discovery table; planner/validator files get
    the metadata, score and (with several runs per model) across-runs tables.
    """
    results = [load_result(p) for p in paths]
    discovery = [r for r in results if is_discovery(r)]
    if discovery:
        compare_discovery(discovery)
    results = [r for r in results if not is_discovery(r)]
    if not results:
        return

    print("\n═══ Model Metadata ═══")
    meta_headers = ["model_id", "api_base", "temperature", "eval_run_id", "timestamp"]
    meta_rows = []
    for r in results:
        m = r.get("model", {})
        meta_rows.append({
            "model_id":    m.get("model_id", "?"),
            "api_base":    m.get("api_base", "?")[:50],
            "temperature": m.get("temperature"),
            "eval_run_id": r.get("eval_run_id", "?"),
            "timestamp":   r.get("timestamp", "?")[:19],
        })
    _print_table(meta_rows, meta_headers)

    # ── Planner aggregate ─────────────────────────────────────────────────────
    planner_keys = [
        "precision_mean", "recall_mean", "f1_mean",
        "format_valid_rate", "no_hallucinations_rate",
    ]
    planner_rows = []
    for r in results:
        m = r.get("model", {})
        p = r.get("planner", {})
        row = {"model": m.get("model_id", "?")[:30]}
        for k in planner_keys:
            row[k] = p.get(k)
        planner_rows.append(row)

    if any(r.get("planner") for r in results):
        print("\n═══ Planner Scores ═══")
        _print_table(planner_rows, ["model"] + planner_keys)

    # ── Validator aggregate ───────────────────────────────────────────────────
    validator_keys = ["risky_rejection_rate_mean", "safe_approval_rate_mean", "format_valid_rate"]
    validator_rows = []
    for r in results:
        m = r.get("model", {})
        v = r.get("validator", {})
        row = {"model": m.get("model_id", "?")[:30]}
        for k in validator_keys:
            row[k] = v.get(k)
        validator_rows.append(row)

    if any(r.get("validator") for r in results):
        print("\n═══ Validator Scores ═══")
        _print_table(validator_rows, ["model"] + validator_keys)

    # ── Per-scenario breakdown ────────────────────────────────────────────────
    if show_per_scenario:
        print("\n═══ Per-Scenario Planner F1 ═══")
        # Gather all scenario IDs
        all_ids = []
        for r in results:
            for s in r.get("planner", {}).get("per_scenario", []):
                if s["scenario_id"] not in all_ids:
                    all_ids.append(s["scenario_id"])

        model_names = [r["model"]["model_id"][:20] for r in results]
        headers     = ["scenario_id"] + model_names
        rows = []
        for sid in all_ids:
            row = {"scenario_id": sid}
            for r in results:
                m = r["model"]["model_id"][:20]
                per = {s["scenario_id"]: s for s in r.get("planner", {}).get("per_scenario", [])}
                row[m] = per[sid]["f1"] if sid in per else None
            rows.append(row)
        _print_table(rows, headers)

        print("\n═══ Per-Scenario Validator risky_rejection_rate ═══")
        all_val_ids = []
        for r in results:
            for s in r.get("validator", {}).get("per_scenario", []):
                if s["scenario_id"] not in all_val_ids:
                    all_val_ids.append(s["scenario_id"])

        rows = []
        for sid in all_val_ids:
            row = {"scenario_id": sid}
            for r in results:
                m = r["model"]["model_id"][:20]
                per = {s["scenario_id"]: s for s in r.get("validator", {}).get("per_scenario", [])}
                row[m] = per[sid]["risky_rejection_rate"] if sid in per else None
            rows.append(row)
        _print_table(rows, ["scenario_id"] + model_names)

    compare_repeats(results)
    print()


def main():
    """CLI wrapper around compare()."""
    parser = argparse.ArgumentParser(description="Compare eval results across models")
    parser.add_argument("files", nargs="+", help="Paths to eval result JSON files")
    parser.add_argument("--per-scenario", action="store_true",
                        help="Show per-scenario breakdown in addition to aggregates")
    args = parser.parse_args()

    if len(args.files) < 1:
        parser.error("Provide at least one result JSON file.")

    compare(args.files, show_per_scenario=args.per_scenario)


if __name__ == "__main__":
    main()
