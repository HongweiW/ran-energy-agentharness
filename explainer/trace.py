"""The trace of one explained step, and code references into the repository.

Role in the explainer: explainer/step.py records what each function of one
harness step read, computed and returned into a Trace; the Trace is written
to output/explainer/<id>.json after every change, so the page can show a step
live while it runs. A trace is a list of stages (Observe, each tool, the
guidance, the Planner, ...), each a list of sections the page renders in
order: key/value lists, tables, texts, LLM messages, rules and code excerpts.

Code references are resolved when the trace is written (file, first and last
line, the lines themselves), from the code as it is on disk: a function by
inspect, a rule by a line of text it contains. A reference that is no longer
found says so in the trace instead of pointing at a wrong line.
"""
from __future__ import annotations

import inspect
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ── code references ──────────────────────────────────────────────────────────

def _rel(path: str | Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def ref_func(obj: Any, max_lines: int = 80) -> dict:
    """A function's or class's source: {file, start, end, code}."""
    try:
        obj = inspect.unwrap(obj)
        lines, start = inspect.getsourcelines(obj)
        file = inspect.getsourcefile(obj)
    except (OSError, TypeError) as exc:
        return {"file": "?", "start": 0, "end": 0, "code": "", "missing": f"source not found: {exc}"}
    code = "".join(lines)
    truncated = len(lines) > max_lines
    if truncated:
        code = "".join(lines[:max_lines]) + f"    ... ({len(lines) - max_lines} more lines)\n"
    return {"file": _rel(file), "start": start, "end": start + len(lines) - 1,
            "code": code, "name": getattr(obj, "__qualname__", ""), "truncated": truncated}


def ref_text(file: str, needle: str, before: int = 0, after: int = 6, nth: int = 1) -> dict:
    """The lines around the nth line of `file` (repo-relative) that contains `needle`."""
    path = PROJECT_ROOT / file
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": "file not found"}
    hits = [i for i, l in enumerate(lines) if needle in l]
    if len(hits) < nth:
        return {"file": file, "start": 0, "end": 0, "code": "",
                "missing": f"text not found in {file}: {needle!r}"}
    i = hits[nth - 1]
    lo, hi = max(0, i - before), min(len(lines), i + after + 1)
    return {"file": file, "start": lo + 1, "end": hi, "focus": i + 1,
            "code": "\n".join(lines[lo:hi]) + "\n"}


def ref_block(file: str, start_needle: str, end_needle: str, nth: int = 1) -> dict:
    """The lines of `file` from the one containing start_needle to the next containing end_needle."""
    path = PROJECT_ROOT / file
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": "file not found"}
    starts = [i for i, l in enumerate(lines) if start_needle in l]
    if len(starts) < nth:
        return {"file": file, "start": 0, "end": 0, "code": "",
                "missing": f"text not found in {file}: {start_needle!r}"}
    s = starts[nth - 1]
    e = next((j for j in range(s + 1, len(lines)) if end_needle in lines[j]), min(len(lines) - 1, s + 30))
    return {"file": file, "start": s + 1, "end": e + 1, "code": "\n".join(lines[s:e + 1]) + "\n"}


# ── sections (what a stage page shows) ───────────────────────────────────────

def kv(title: str, rows: dict | list, note: str = "") -> dict:
    """Key/value list. rows: {label: value} or [(label, value)]."""
    items = list(rows.items()) if isinstance(rows, dict) else list(rows)
    return {"type": "kv", "title": title, "rows": [[str(k), _jsonable(v)] for k, v in items], "note": note}


def table(title: str, columns: list[str], rows: list[list], note: str = "", tones: list[str] | None = None) -> dict:
    """A table. A cell may be {"v": value, "tone": "ok"|"bad"|"warn"|"muted"|"hi"}."""
    return {"type": "table", "title": title, "columns": columns,
            "rows": [[_jsonable(c) for c in r] for r in rows], "note": note, "tones": tones or []}


def text(title: str, body: str, note: str = "", lang: str = "") -> dict:
    """Preformatted text, e.g. a prompt block or a raw reply."""
    return {"type": "text", "title": title, "body": body, "note": note, "lang": lang}


def note(body: str, tone: str = "") -> dict:
    """A paragraph of explanation. tone: "" | "staged" | "warn" | "ok" | "bad"."""
    return {"type": "note", "body": body, "tone": tone}


def code(title: str, ref: dict, why: str = "") -> dict:
    """A code excerpt (from ref_func / ref_text / ref_block) with what it does here."""
    return {"type": "code", "title": title, "ref": ref, "why": why}


def rule(name: str, condition: str, inputs: dict, result: Any, fired: bool, ref: dict | None = None,
         defined: str = "", effect: str = "") -> dict:
    """A rule as it applied in this step: its condition, the values it read, what it decided."""
    return {"type": "rule", "name": name, "condition": condition, "inputs": _jsonable(inputs),
            "result": _jsonable(result), "fired": bool(fired), "ref": ref, "defined": defined,
            "effect": effect}


def messages(title: str, msgs: list[dict], note: str = "") -> dict:
    """LLM chat messages: [{role, content, reasoning?}]."""
    return {"type": "messages", "title": title, "msgs": msgs, "note": note}


def actions(title: str, before: list[dict] | None, after: list[dict], note: str = "") -> dict:
    """An action list, optionally with the list it was before this step changed it."""
    return {"type": "actions", "title": title, "before": before, "after": after, "note": note}


def flow(title: str, steps: list[dict]) -> dict:
    """A small pipeline: [{label, detail, kind}] drawn left to right (kind: data|code|llm|net)."""
    return {"type": "flow", "title": title, "steps": steps}


def _jsonable(v: Any) -> Any:
    try:
        json.dumps(v)
        return v
    except TypeError:
        if isinstance(v, dict):
            return {str(k): _jsonable(x) for k, x in v.items()}
        if isinstance(v, (list, tuple, set, frozenset)):
            return [_jsonable(x) for x in (sorted(v) if isinstance(v, (set, frozenset)) else v)]
        if hasattr(v, "item"):
            return v.item()
        return str(v)


# ── the trace ────────────────────────────────────────────────────────────────

class Trace:
    """One explained step. Every change is written to `path` at once (atomic
    rename), so a reader always sees a complete JSON document."""

    def __init__(self, path: Path, header: dict) -> None:
        self.path = path
        self.data: dict = {**header, "status": "running", "started": time.time(), "stages": [],
                           "staged": [], "error": None}
        self._last_write = 0.0
        self.write()

    def write(self, throttle: float = 0.0) -> None:
        now = time.time()
        if throttle and now - self._last_write < throttle:
            return
        self._last_write = now
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(_jsonable(self.data), indent=1))
        os.replace(tmp, self.path)

    def set(self, **fields) -> None:
        self.data.update(fields)
        self.write()

    def staged(self, what: str, where: str, original: Any, staged: Any) -> None:
        """Record an input this scenario changed in memory to produce its case."""
        self.data["staged"].append({"what": what, "where": where,
                                    "original": _jsonable(original), "staged": _jsonable(staged)})
        self.write()

    def find(self, key: str) -> dict | None:
        return next((s for s in self.data["stages"] if s["key"] == key), None)

    @contextmanager
    def stage(self, key: str, title: str, kind: str, lane: str, summary: str = ""):
        """A stage of the step. kind: data|code|llm|net (what decides here);
        lane: the actor drawn in the sequence diagram."""
        st = {"key": key, "title": title, "kind": kind, "lane": lane, "status": "running",
              "t0": time.time(), "elapsed_s": None, "summary": summary, "sections": [],
              "inputs": "", "outputs": ""}
        self.data["stages"].append(st)
        self.write()
        try:
            yield st
        except Exception as exc:
            st["status"] = "error"
            st["summary"] = f"error: {exc}"
            raise
        else:
            st["status"] = "done"
        finally:
            st["elapsed_s"] = round(time.time() - st["t0"], 2)
            self.write()

    def add(self, st: dict, *sections: dict) -> None:
        st["sections"].extend(sections)
        self.write(throttle=0.0)

    def finish(self, status: str = "done", error: str | None = None) -> None:
        self.data.update(status=status, error=error, finished=time.time())
        self.write()
