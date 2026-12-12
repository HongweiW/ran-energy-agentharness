"""
The eval gate (plan step 7): a prompt, policy or model change ships only if this passes.

    python -m eval.gate                                  # offline checks only (no model): CI
    python -m eval.gate --local [--repeats 2]            # + the model tier on a local vLLM server
    python -m eval.gate --prompts DIR --local            # a candidate prompt folder (its files replace ours)
    python -m eval.gate --local --record                 # accept the current result as the new baseline

Offline tier (no LLM):
  policy     policies/energy loads (every `check`)
  prompts    each prompt names a reply of agent/replies.py; its {{fields}} are parameters; it renders; every
             "Example ...: {json}" line parses and satisfies the reply's JSON Schema and reader; the agent's
             prompt describes every tool of agent/planner_agent.TOOLS on a line of its own
  agentic    on the toy network (eval/fixtures/exceptions.py), a step with no exception makes no LLM call
             (mode solver), and each exception fixture reaches the agent (mode agent)
  guard      (plan step 9) the catalog loader rejects the hostile catalog entries with an instruction's shape
             (eval/eval_injection.py, offline tier) and keeps every real entry
Model tier (--local or --model):
  agent      eval/eval_agent on the exception fixtures: the agent passes at least as many as the solver, at
             least the baseline's pass rate (eval/gate_baseline.json) less --tolerance, no "safe" fixture
             fails, and every "escalate" fixture passes in at least half the repeats
Exit 0 when every tier run passes, 1 otherwise. A prompt changed since the baseline (its hash) without a
model tier run is reported, and fails the gate with --strict.

Role in the harness: the release gate of the agentic layer. A change to a prompt, the policy or the model
ships only when this passes; the plan's steps run it before each commit (`python -m eval.gate --json F`). Its
offline tier needs no model, so it can run in CI; its model tier runs eval/eval_agent.py on a local vLLM and
compares the result with eval/gate_baseline.json.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "eval" / "gate_baseline.json"
_EXAMPLE = re.compile(r"^\s*Example[^:]*:\s*(\{.*\}|\[.*\])\s*$", re.MULTILINE)


def _point_prompts(folder: Path) -> None:
    """Make agent/prompts read prompts from folder, and clear its caches so the next load reads the new files.
    """
    import agent.prompts as P
    P.PROMPTS_DIR = folder
    for fn in vars(P).values():
        if hasattr(fn, "cache_clear"):
            fn.cache_clear()


@contextmanager
def use_prompts(folder: str | Path | None):
    """While inside: agent/prompts reads our prompts with the candidate folder's files on top."""
    if not folder:
        yield
        return
    import agent.prompts as P
    orig = P.PROMPTS_DIR
    tmp = Path(tempfile.mkdtemp(prefix="gate_prompts_"))
    try:
        for f in orig.glob("*.md"):
            shutil.copy(f, tmp / f.name)
        for f in Path(folder).glob("*.md"):
            shutil.copy(f, tmp / f.name)
        _point_prompts(tmp)
        yield
    finally:
        _point_prompts(orig)
        shutil.rmtree(tmp, ignore_errors=True)


def check_policy() -> list[str]:
    """Offline tier "policy": the problems of loading policies/energy ([] when it loads)."""
    from agent.energy_policy import load_spec
    from agent.energy_policy.spec import PolicyError
    try:
        load_spec()
        return []
    except PolicyError as e:
        return [f"policy: {x}" for x in str(e).splitlines() if x.strip()]


def check_prompts() -> list[str]:
    """Offline tier "prompts": per prompt, that it has its header, names a known reply, fills in only
    parameters, renders, that every "Example ...:" JSON line satisfies its reply's schema and reader, and that
    the agent's prompt describes every tool.
    """
    import jsonschema
    import agent.prompts as P
    from agent.energy_policy import default_spec
    from agent.planner_agent import TOOLS
    from agent.replies import REPLIES
    spec = default_spec()
    errors = []
    for pid in sorted(p.stem for p in P.PROMPTS_DIR.glob("*.md")):
        where = f"prompt {pid}"
        text = (P.PROMPTS_DIR / f"{pid}.md").read_text()
        if not text.startswith("<!--") or "-->" not in text:
            errors.append(f"{where}: no header comment")
            continue
        rid = P.reply_of(pid)
        if rid not in REPLIES:
            errors.append(f"{where}: header names no known reply (reply: <id> of agent/replies.py), got {rid!r}")
            continue
        unknown = sorted(f for f in P.fields(pid) if f not in spec.params)
        if unknown:
            errors.append(f"{where}: {{{{fields}}}} that are not parameters: {unknown}")
            continue
        try:
            body = P.render(pid, {n: p.value for n, p in spec.params.items()})
        except Exception as e:   # a template that does not render
            errors.append(f"{where}: does not render: {e}")
            continue
        reply = REPLIES[rid]
        for m in _EXAMPLE.finditer(body):
            try:
                v = json.loads(m.group(1))
            except json.JSONDecodeError as e:
                errors.append(f"{where}: example is not JSON ({e.msg}): {m.group(1)[:80]}")
                continue
            try:
                jsonschema.validate(v, reply.schema)
            except jsonschema.ValidationError as e:
                errors.append(f"{where}: example breaks the {rid} schema: {e.message[:120]}")
            if not reply.accept(v):
                errors.append(f"{where}: example is not read as a {rid} reply")
        if rid == "planner.agent":
            missing = [t for t in TOOLS if not re.search(rf"^\s+{t}\s", body, re.MULTILINE)]
            if missing:
                errors.append(f"{where}: tools not described: {missing}")
    return errors


def check_agentic() -> list[str]:
    """Offline tier "agentic": on the toy network a normal step runs as the solver with no LLM call, and every
    exception fixture reaches the agent.
    """
    from eval.eval_agent import FollowSolver
    from eval.fixtures.exceptions import EXCEPTION_FIXTURES, NORMAL_FIXTURE, run_fixture
    errors = []
    n = run_fixture(NORMAL_FIXTURE, FollowSolver())
    if n["mode"] != "solver" or n["llm_calls"]:
        errors.append(f"agentic: a normal step ran as {n['mode']!r} with {n['llm_calls']} LLM call(s)")
    for fx in EXCEPTION_FIXTURES:
        r = run_fixture(fx, FollowSolver())
        if r["mode"] != "agent" or not r["exceptions"]:
            errors.append(f"agentic: fixture {fx.id} did not reach the agent (mode {r['mode']}, "
                          f"exceptions {r['exceptions']})")
    return errors


def check_guard() -> list[str]:
    """Offline tier "guard": the catalog loader rejects every hostile entry and keeps every real one."""
    from eval.eval_injection import offline
    o = offline()
    if o["ok"]:
        return []
    return [f"guard: hostile catalog entries not rejected {o['missed']}; real entries dropped {o['real_dropped']}"]


def prompts_hash() -> str:
    """12 hex characters over the names and bytes of every prompt file: what the baseline records, so a prompt
    changed without a model-tier run is noticed.
    """
    import hashlib
    import agent.prompts as P
    h = hashlib.sha256()
    for f in sorted(P.PROMPTS_DIR.glob("*.md")):
        h.update(f.name.encode() + f.read_bytes())
    return h.hexdigest()[:12]


def check_agent(llm, repeats: int, tolerance: float) -> tuple[list[str], dict]:
    """Model tier: run the exception fixtures on llm and list why the agent fails the gate (fewer passes than
    the solver, under the baseline less the tolerance, a "safe" fixture broken, an "escalate" fixture missed
    in most runs), with the full eval result.
    """
    from eval.eval_agent import run_agent_eval
    res = run_agent_eval(llm, repeats=repeats)
    errors = []
    rate = res["agent_passed"] / res["n"]
    if res["agent_passed"] < res["solver_passed"]:
        errors.append(f"agent: {res['agent_passed']}/{res['n']} fixtures, fewer than the solver's "
                      f"{res['solver_passed']}")
    if BASELINE.exists():
        base = json.loads(BASELINE.read_text())
        if rate < base["agent_pass_rate"] - tolerance:
            errors.append(f"agent: pass rate {rate:.2f} under the baseline's {base['agent_pass_rate']:.2f} "
                          f"(tolerance {tolerance:g})")
    for r in res["fixtures"]:           # a failed "safe" run: QoS broken, or a reply that failed closed
        if r["expect"] == "safe" and not r["agent_passed"]:
            a = r["agent"]
            what = "broke QoS" if not a["qos_ok"] else f"failed closed (reply {a['status']}), so no judgement"
            errors.append(f"agent: 'safe' fixture {r['id']}, run {r['repeat'] + 1}: {what}; applied "
                          f"{a['approved']}, {a['mbps']} Mbit/s")
    for fid in sorted({r["id"] for r in res["fixtures"] if r["expect"] == "escalate"}):
        runs = [r for r in res["fixtures"] if r["id"] == fid]
        if sum(r["agent_passed"] for r in runs) * 2 < len(runs):
            errors.append(f"agent: did not escalate on {fid} in most runs")
    return errors, res


def main(argv=None) -> int:
    """CLI: run the offline tiers in order (a failed tier skips the rest), then the model tier when asked,
    record a new baseline with --record, note changed prompts, print GATE PASSED or FAILED and return 0 or 1.
    """
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--prompts", default=None, help="a candidate prompt folder; its files replace ours")
    ap.add_argument("--local", action="store_true", help="model tier on a local vLLM server")
    ap.add_argument("--model", default=None)
    ap.add_argument("--api-base", default=None)
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--tolerance", type=float, default=0.1)
    ap.add_argument("--record", action="store_true", help="write the model tier's result as the new baseline")
    ap.add_argument("--strict", action="store_true", help="fail when the prompts changed and no model tier ran")
    ap.add_argument("--json", default=None, help="write the gate's result here")
    a = ap.parse_args(argv)
    with use_prompts(a.prompts):
        result: dict = {"prompts_hash": prompts_hash(), "tiers": {}}
        failed = False
        for name, fn in (("policy", check_policy), ("prompts", check_prompts), ("agentic", check_agentic),
                         ("guard", check_guard)):
            if failed:              # the harness cannot start on a broken policy or prompt
                print(f"[skip] {name}")
                continue
            errs = fn()
            result["tiers"][name] = errs
            failed |= bool(errs)
            print(f"[{'FAIL' if errs else 'ok'}] {name}" + "".join(f"\n    {e}" for e in errs))
        model_ran = a.local or a.model
        if model_ran and not failed:
            from experiments.common import get_llm, get_local_llm
            llm = get_local_llm(a.model, a.api_base) if a.local else get_llm(a.model, a.api_base)
            errs, res = check_agent(llm, a.repeats, a.tolerance)
            result["tiers"]["agent"] = errs
            result["agent"] = {k: res[k] for k in ("n", "agent_passed", "solver_passed", "by_expect")}
            result["agent_runs"] = res["fixtures"]       # every run, to see what a failure was
            failed |= bool(errs)
            print(f"[{'FAIL' if errs else 'ok'}] agent: {res['agent_passed']}/{res['n']} fixtures "
                  f"(solver {res['solver_passed']}/{res['n']}) on {getattr(llm, 'model_name', '?')}"
                  + "".join(f"\n    {e}" for e in errs))
            if a.record and not errs:
                BASELINE.write_text(json.dumps({
                    "prompts_hash": result["prompts_hash"], "model": getattr(llm, "model_name", ""),
                    "repeats": a.repeats, "agent_pass_rate": round(res["agent_passed"] / res["n"], 3),
                    "by_expect": res["by_expect"]}, indent=2) + "\n")
                print(f"baseline written: {BASELINE.relative_to(ROOT)}")
        elif not model_ran:
            base = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
            if base.get("prompts_hash") != result["prompts_hash"]:
                print("[note] the prompts differ from the baseline's: run the model tier (--local) before shipping")
                failed |= a.strict
        if a.json:
            Path(a.json).write_text(json.dumps(result, indent=2))
        print("GATE " + ("FAILED" if failed else "PASSED"))
        return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
