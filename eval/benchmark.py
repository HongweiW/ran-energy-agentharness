"""
Benchmark several models on every eval.

For each model in a models file, runs:
  planner, validator   eval/run_evals.py: the scenario catalogue, one call each
  discovery            eval/eval_discovery.py in up to five modes:
                         catalog        policy on, policy off
                         catalog_hard   policy on, policy off   (near-miss distractors)
                         catalog_draft  policy off               (LLM-drafted from the data;
                                                                  only if the file exists)

All results go to one folder per benchmark, so a table never mixes runs from
different catalogs or code versions, and end in one comparison table
(eval/compare_models.py), also saved as summary.txt. A step that fails is
recorded in benchmark.json and the rest go on; if a model's first step fails
(its endpoint is down, say), its remaining steps are skipped.

The drafted catalog is written once, by one model, before benchmarking, so
every model is scored on the same text:
    python generators/profile_catalog.py      # → data/synthetic/catalog_draft.yaml

Run:
    cp eval/models.example.yaml eval/models.yaml     # list your models
    python -m eval.benchmark                         # --models defaults to eval/models.yaml
    python -m eval.benchmark --suites discovery --runs 5
    python -m eval.benchmark --suites planner validator --repeat 3

--repeat N runs the planner/validator evals N times per model (discovery has
its own --runs); summary.txt then adds an "Across runs" table: per model, how
many runs got every scenario right, the worst and mean scores, and which
scenarios were missed in how many runs.

As a CML Job: Script eval/benchmark.py; options, if any, go in the job's
Arguments field (e.g. --suites discovery --runs 5).

Output: eval/results/benchmark_<timestamp>/ (result files, summary.txt, benchmark.json)

Role in the blueprint: model selection. It runs the same offline evals as
run_evals.py and eval_discovery.py for every candidate model into one folder,
so the README's model comparison comes from one consistent run.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

# CML's PBJ Workbench runs a job script cell by cell, without __file__; it
# starts in the project root, which is then the import root
_ROOT = Path(__file__).resolve().parent.parent if "__file__" in globals() else Path.cwd()
sys.path.insert(0, str(_ROOT))

import yaml  # noqa: E402
from dotenv import find_dotenv, load_dotenv  # noqa: E402

from agent.catalog import CATALOG_PATH, DATA_DIR  # noqa: E402
from eval.compare_models import compare  # noqa: E402
from eval.eval_discovery import HARD_CATALOG_PATH, evaluate  # noqa: E402

DRAFT_CATALOG_PATH = DATA_DIR / "catalog_draft.yaml"
SUITES = ("planner", "validator", "discovery")


def load_models(path: Path) -> list[dict]:
    """[{"id", "api_base" (or None), "timeout" (or None)}] from the models file."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    models = []
    for m in data.get("models") or []:
        m = {"id": m} if isinstance(m, str) else dict(m)
        if not m.get("id"):
            raise ValueError(f"{path}: every model needs an id")
        models.append({"id": str(m["id"]), "api_base": m.get("api_base") or None,
                       "timeout": float(m["timeout"]) if m.get("timeout") else None})
    if not models:
        raise ValueError(f"{path}: no models listed")
    return models


def discovery_modes(drafted: Path | None) -> list[tuple[Path, bool]]:
    """(catalog, no_policy) pairs, easiest first."""
    modes = [(CATALOG_PATH, False), (CATALOG_PATH, True),
             (HARD_CATALOG_PATH, False), (HARD_CATALOG_PATH, True)]
    if drafted is not None:
        modes.append((drafted, True))
    return modes


def main():
    """Run the selected suites for every model, then write benchmark.json
    and the comparison table (summary.txt).

    Steps per model are closures run in order; a failure is recorded and
    the benchmark moves on (see the module docstring).
    """
    load_dotenv(find_dotenv(), override=True)
    from experiments.common import apply_job_arguments
    apply_job_arguments()   # a CML Job's Arguments field
    parser = argparse.ArgumentParser(description="Run every eval on several models")
    parser.add_argument("--models", type=Path, default=Path("eval/models.yaml"),
                        help="YAML file listing the models (default: eval/models.yaml)")
    parser.add_argument("--suites", nargs="+", choices=SUITES, default=list(SUITES))
    parser.add_argument("--runs",   type=int, default=10, help="Discovery runs per mode")
    parser.add_argument("--repeat", type=int, default=1,
                        help="Planner/validator runs per model (default 1)")
    parser.add_argument("--intent", default="5 Mbps")
    parser.add_argument("--timeout", type=float, default=300,
                        help="Seconds per request, unless a model sets its own timeout (default 300; "
                             "the harness itself uses 120)")
    parser.add_argument("--drafted", type=Path, default=DRAFT_CATALOG_PATH,
                        help="LLM-drafted catalog for the hardest discovery mode (skipped if missing)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Results folder (default: eval/results/benchmark_<timestamp>)")
    args, unknown = parser.parse_known_args()   # the Workbench kernel can add its own arguments
    if unknown:
        print(f"Ignoring arguments: {unknown}")

    if args.repeat < 1:
        sys.exit("--repeat must be at least 1")
    if not args.models.exists():
        sys.exit(f"No models file at {args.models}. Copy eval/models.example.yaml to it and list your models.")
    models = load_models(args.models)
    if "discovery" in args.suites:
        missing = [p for p in (CATALOG_PATH, HARD_CATALOG_PATH) if not p.exists()]
        if missing:
            sys.exit(f"Missing {[str(p) for p in missing]}. Run python generators/generate_maintenance.py "
                     f"&& python generators/generate_catalog.py")
    drafted = args.drafted if args.drafted.exists() else None
    if "discovery" in args.suites and drafted is None:
        print(f"Note: no drafted catalog at {args.drafted}; skipping that mode "
              f"(python generators/profile_catalog.py writes it)")

    now = datetime.now(timezone.utc)
    out = args.output or Path("eval/results") / f"benchmark_{now.strftime('%Y%m%d_%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)
    for m in models:
        m["timeout"] = m["timeout"] or args.timeout
    manifest = {"started": now.isoformat(), "models": models, "suites": args.suites,
                "discovery_runs": args.runs, "planner_validator_runs": args.repeat,
                "intent": args.intent,
                "drafted_catalog": str(drafted) if drafted else None, "failures": []}

    from experiments.common import get_llm
    from eval.run_evals import run_evals

    for i, m in enumerate(models, 1):
        print(f"\n{'═' * 70}\n[{i}/{len(models)}] {m['id']}  ({m['api_base'] or 'CDSW_API_URL'}, "
              f"timeout {m['timeout']:g} s)\n{'═' * 70}")
        llm = get_llm(m["id"], m["api_base"], m["timeout"])
        steps = []
        if "planner" in args.suites or "validator" in args.suites:
            for run in range(1, args.repeat + 1):
                name = "planner/validator" + (f" run {run}/{args.repeat}" if args.repeat > 1 else "")
                steps.append((name, lambda: run_evals(
                    output_dir=out, operator_intent=args.intent, llm=llm, verbose=False,
                    planner_only="validator" not in args.suites,
                    validator_only="planner" not in args.suites)))
        if "discovery" in args.suites:
            for catalog, no_policy in discovery_modes(drafted):
                name = f"discovery {catalog.stem} policy={'off' if no_policy else 'on'}"
                # default args bind this loop's catalog/mode (late binding would reuse the last)
                steps.append((name, lambda c=catalog, n=no_policy: evaluate(
                    llm, c, n, args.runs, args.intent, out, verbose=False)))
        for k, (name, step) in enumerate(steps):
            print(f"\n── {name} ──")
            try:
                step()
            except Exception as e:   # keep going: one bad endpoint should not end the benchmark
                print(f"  ✗ failed: {e}")
                manifest["failures"].append({"model": m["id"], "step": name, "error": repr(e),
                                             "traceback": traceback.format_exc()})
                if k == 0:
                    skipped = [n for n, _ in steps[1:]]
                    print(f"  skipping this model's other {len(skipped)} step(s)")
                    manifest["failures"].append({"model": m["id"], "step": "skipped", "error":
                                                 "first step failed", "skipped": skipped})
                    break

    manifest["finished"] = datetime.now(timezone.utc).isoformat()
    (out / "benchmark.json").write_text(json.dumps(manifest, indent=2))

    table = io.StringIO()
    results = sorted(p for p in out.glob("*.json") if p.name != "benchmark.json")
    with contextlib.redirect_stdout(table):
        compare(results)
    (out / "summary.txt").write_text(table.getvalue())
    print(table.getvalue())
    failed = sorted({f["model"] for f in manifest["failures"]})
    if failed:
        print(f"✗ Failures for {failed}; see {out / 'benchmark.json'}")
    print(f"Saved → {out}/ (summary.txt, benchmark.json, {len(results)} result files)")


if __name__ == "__main__":
    main()
