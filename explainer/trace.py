"""The trace of one explained step, and code references into the repository.

A trace is what the page draws. It holds:
  lanes   the actors of the system, left to right in the sequence diagram
  plan    every stage the step can have, in order (so pending ones show while it runs)
  stages  the stages that happened: each a message between two lanes, with a list of
          sections (key/value lists, tables, texts, rules, model messages, code excerpts)
  staged  every input this scenario changed in memory to produce its case
It is written to disk (atomic rename) after every change, so the page can show a
step live while it runs.

Code references are resolved when the trace is written, from the code as it is on
disk: a function by inspect (wrappers are seen through via __wrapped__), a rule by
a line of text it contains. A reference that is no longer found says so instead of
pointing at a wrong line.

Kinds (what decides at a stage; the colour of its arrow):
  data   read from a file, a table, a config or a schedule
  io     measured from, or sent to, an external system (network, service, device)
  code   decided by a code rule
  model  decided by a model (LLM or another learned model)

Role in the harness: the explainer kit's trace format. explainer/step.py writes one trace per explained step
with these builders; server.py serves it and static/app.js draws it. A section, a stage or a cell may carry
`new` (an id of scenarios.WHATS_NEW): the page shows a NEW chip for what was added since the baseline.
"""
from __future__ import annotations

import inspect
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# The repository being explained: the folder that holds explainer/.
PROJECT_ROOT = Path(os.getenv("EXPLAINER_PROJECT_ROOT", Path(__file__).resolve().parent.parent))
KINDS = ("data", "io", "code", "model")


# ── code references ──────────────────────────────────────────────────────────

def _rel(path: str | Path) -> str:
    """A path relative to the repository (as is when outside it)."""
    try:
        return str(Path(path).resolve().relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def ref_func(obj: Any, max_lines: int = 80) -> dict:
    """A function's or class's source: {file, start, end, code, name}."""
    try:
        obj = inspect.unwrap(obj)
        lines, start = inspect.getsourcelines(obj)
        file = inspect.getsourcefile(obj)
    except (OSError, TypeError) as exc:
        return {"file": "?", "start": 0, "end": 0, "code": "", "missing": f"source not found: {exc}"}
    code = "".join(lines)
    if len(lines) > max_lines:
        code = "".join(lines[:max_lines]) + f"    ... ({len(lines) - max_lines} more lines)\n"
    return {"file": _rel(file), "start": start, "end": start + len(lines) - 1,
            "code": code, "name": getattr(obj, "__qualname__", "")}


def ref_text(file: str, needle: str, before: int = 0, after: int = 6, nth: int = 1) -> dict:
    """The lines around the nth line of `file` (repo-relative) that contains `needle`."""
    try:
        lines = (PROJECT_ROOT / file).read_text().splitlines()
    except OSError:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": "file not found"}
    hits = [i for i, line in enumerate(lines) if needle in line]
    if len(hits) < nth:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": f"text not found in {file}: {needle!r}"}
    i = hits[nth - 1]
    lo, hi = max(0, i - before), min(len(lines), i + after + 1)
    return {"file": file, "start": lo + 1, "end": hi, "focus": i + 1, "code": "\n".join(lines[lo:hi]) + "\n"}


def ref_block(file: str, start_needle: str, end_needle: str, nth: int = 1) -> dict:
    """The lines of `file` from the one containing start_needle to the next containing end_needle."""
    try:
        lines = (PROJECT_ROOT / file).read_text().splitlines()
    except OSError:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": "file not found"}
    starts = [i for i, line in enumerate(lines) if start_needle in line]
    if len(starts) < nth:
        return {"file": file, "start": 0, "end": 0, "code": "", "missing": f"text not found in {file}: {start_needle!r}"}
    s = starts[nth - 1]
    e = next((j for j in range(s + 1, len(lines)) if end_needle in lines[j]), min(len(lines) - 1, s + 30))
    return {"file": file, "start": s + 1, "end": e + 1, "code": "\n".join(lines[s:e + 1]) + "\n"}


# ── sections (what a stage page shows) ───────────────────────────────────────

def kv(title: str, rows: dict | list, note: str = "") -> dict:
    """Key/value list. rows: {label: value} or [(label, value)]."""
    items = list(rows.items()) if isinstance(rows, dict) else list(rows)
    return {"type": "kv", "title": title, "rows": [[str(k), jsonable(v)] for k, v in items], "note": note}


def table(title: str, columns: list[str], rows: list[list], note: str = "") -> dict:
    """A table. A cell may be {"v": value, "tone": "ok"|"bad"|"warn"|"muted"|"hi"}."""
    return {"type": "table", "title": title, "columns": columns, "rows": [[jsonable(c) for c in r] for r in rows],
            "note": note}


def text(title: str, body: str, note: str = "") -> dict:
    """Preformatted text: a prompt block, a raw reply, a file excerpt."""
    return {"type": "text", "title": title, "body": body, "note": note}


def note(body: str, tone: str = "") -> dict:
    """A paragraph of explanation. tone: "" | "staged" | "warn" | "ok" | "bad"."""
    return {"type": "note", "body": body, "tone": tone}


def code(title: str, ref: dict, why: str = "") -> dict:
    """A code excerpt (from ref_func / ref_text / ref_block) and what it does here."""
    return {"type": "code", "title": title, "ref": ref, "why": why}


def rule(name: str, condition: str, inputs: dict, result: Any, fired: bool, ref: dict | None = None,
         defined: str = "", effect: str = "") -> dict:
    """A rule as it applied in this step: its condition, the values it read, what it decided."""
    return {"type": "rule", "name": name, "condition": condition, "inputs": jsonable(inputs),
            "result": jsonable(result), "fired": bool(fired), "ref": ref, "defined": defined, "effect": effect}


def messages(title: str, msgs: list[dict], note: str = "") -> dict:
    """Model messages: [{role: system|user|assistant, content, reasoning?, streaming?}]."""
    return {"type": "messages", "title": title, "msgs": msgs, "note": note}


def items(title: str, after: list, before: list | None = None, note: str = "") -> dict:
    """A list of things (actions, decisions, records) as chips, optionally with the list before.
    An item is a string or {label, note?, tone?}."""
    return {"type": "items", "title": title, "before": _chips(before) if before is not None else None,
            "after": _chips(after), "note": note}


def chain(title: str, start: list, steps: list[dict], end: list, start_label: str = "input",
          end_label: str = "output") -> dict:
    """A list passed through rules in order. steps: [{name, condition, fired, removed, added, ref}],
    removed/added as items. Shows only what each rule changed, not the list every time."""
    for s in steps:
        s["removed"], s["added"] = _chips(s.get("removed", [])), _chips(s.get("added", []))
    return {"type": "chain", "title": title, "start": _chips(start), "steps": jsonable(steps), "end": _chips(end),
            "start_label": start_label, "end_label": end_label}


def flow(title: str, steps: list[dict]) -> dict:
    """A small data path drawn left to right: [{label, detail, kind}]."""
    return {"type": "flow", "title": title, "steps": steps}


def check(title: str, mine: Any, theirs: Any, what: str = "") -> dict:
    """A mirror check: a value the explainer recomputed against the one the code returned."""
    return {"type": "check", "title": title, "mine": jsonable(mine), "theirs": jsonable(theirs),
            "match": jsonable(mine) == jsonable(theirs), "what": what}


def _chips(lst) -> list:
    """Items as chips: a string becomes {label}."""
    return [x if isinstance(x, dict) else {"label": str(x)} for x in (lst or [])]


def jsonable(v: Any) -> Any:
    """v made JSON-safe: dict keys as strings, sets sorted, numpy scalars as numbers, anything else as str."""
    try:
        json.dumps(v)
        return v
    except TypeError:
        if isinstance(v, dict):
            return {str(k): jsonable(x) for k, x in v.items()}
        if isinstance(v, (list, tuple, set, frozenset)):
            return [jsonable(x) for x in (sorted(v, key=str) if isinstance(v, (set, frozenset)) else v)]
        if hasattr(v, "item"):          # numpy scalars
            return v.item()
        return str(v)


# ── the trace ────────────────────────────────────────────────────────────────

class Trace:
    """One explained step. Every change is written to `path` at once (atomic rename),
    so a reader always sees a complete JSON document.

    header: free fields shown on the page; at least
      scenario  {id, n, title, story, ...} (from scenarios.py)
      variant   which backend or configuration this step ran on
      lanes     [{id, title, sub, kind}]
      plan      [{key, title, kind, frm, to}] every stage the step can have, in order
      meta_line [str] short facts shown under the title (time, model, ...)
    """

    def __init__(self, path: Path, header: dict) -> None:
        """Start a running trace at `path` with the header fields, and write it."""
        self.path = path
        self.data: dict = {**header, "status": "running", "started": time.time(), "stages": [],
                           "staged": [], "checks": [], "error": None}
        self.write()

    def write(self) -> None:
        """Write the trace (to a .tmp file, then an atomic rename). Paths inside the repository are written
        relative to it, so a trace (and a snapshot made from it) does not carry the machine's home folder."""
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(jsonable(self.data), indent=1).replace(str(PROJECT_ROOT) + "/", ""))
        os.replace(tmp, self.path)

    def set(self, **fields) -> None:
        """Set header fields and write."""
        self.data.update(fields)
        self.write()

    def staged(self, what: str, where: str, original: Any, staged: Any) -> None:
        """Record an input this scenario changed in memory to produce its case."""
        self.data["staged"].append({"what": what, "where": where, "original": jsonable(original),
                                    "staged": jsonable(staged)})
        self.write()

    def find(self, key: str) -> dict | None:
        """The stage with this key, or None."""
        return next((s for s in self.data["stages"] if s["key"] == key), None)

    @contextmanager
    def stage(self, key: str, summary: str = "", **over):
        """A stage of the step. Title, kind, the arrow (frm → to lanes) and new (the id of the change
        since the baseline that added it, for the NEW chip) come from the plan entry with this key; pass
        title=, kind=, frm=, to=, new= to override."""
        p = next((x for x in self.data.get("plan", []) if x["key"] == key), {})
        st = {"key": key, "title": over.get("title", p.get("title", key)), "kind": over.get("kind", p.get("kind", "code")),
              "frm": over.get("frm", p.get("frm")), "to": over.get("to", p.get("to")),
              "new": over.get("new", p.get("new")), "status": "running",
              "t0": time.time(), "elapsed_s": None, "summary": summary, "sections": []}
        assert st["kind"] in KINDS, f"kind must be one of {KINDS}"
        self.data["stages"].append(st)
        self.write()
        try:
            yield st
        except Exception as exc:
            st["status"], st["summary"] = "error", f"error: {exc}"
            raise
        else:
            st["status"] = "done"
        finally:
            st["elapsed_s"] = round(time.time() - st["t0"], 2)
            self.write()

    def add(self, st: dict, *sections: dict) -> None:
        """Add sections to a stage (checks are also collected for the banners) and write."""
        st["sections"].extend(sections)
        for s in sections:
            if s.get("type") == "check":
                self.data["checks"].append({"stage": st["key"], "title": s["title"], "match": s["match"]})
        self.write()

    def finish(self, status: str = "done", error: str | None = None, verdict: dict | None = None) -> None:
        """Close the trace: its status, error and verdict."""
        self.data.update(status=status, error=error, verdict=verdict, finished=time.time())
        self.write()
