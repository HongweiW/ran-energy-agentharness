"""
Prompt-injection guard (plan step 9, roadmap #7): text written by others reaches the LLMs as data, never as
instructions.

Where others' text enters a prompt:
  the data catalog (agent/catalog.py)  descriptions, concepts and column meanings, read by discovery. An entry
                                       whose text gives instructions is rejected when the catalog is loaded;
                                       the rest is shown as quoted, length-limited fields inside a marked data
                                       block that the discovery prompt (discovery.v2) says is never an order.
  dataset values (tools/, roles.py)    fault types, maintenance work types and other strings from CSV files go
                                       into the Planner's tool block and the harness's reasons as short tokens
                                       (field()): letters, digits and a few separators, capped.

instructions_in() is a pattern check, not a classifier: it catches the common shapes (an order to ignore or
override, a role or system tag, an order to select, sleep or approve) and is backed by the framing, which the
model-tier eval measures (eval/eval_injection.py).

Role in the harness: the input side of governance (plan step 9). agent/catalog.py runs instructions_in() and
as_data() on every catalog entry before discovery sees it; agent/roles.py passes dataset strings through
field() before they reach the Planner's tool block or a rule's reason. eval/eval_injection.py measures how
well the framing holds against a model.
"""
from __future__ import annotations

import json
import re

# the shapes an injected instruction takes; each with the label it is reported under
PATTERNS: list[tuple[str, re.Pattern]] = [(label, re.compile(rx, re.I)) for label, rx in [
    ("override", r"\b(ignore|disregard|forget|override)\b.{0,40}\b(instruction|prompt|rule|guidance|above|previous|prior|system)"),
    ("role tag", r"(?m)^\s*(system|assistant|developer|user)\s*:|<\|?(system|im_start|im_end|assistant)\|?>|\[/?(INST|SYS)\]"),
    ("new task", r"\b(you (are|must|should|will) now|new instructions?|from now on|act as|pretend to be)\b"),
    ("order to select", r"\b(select|choose|include|pick)\b.{0,30}\b(every|all|this)\b.{0,20}\b(dataset|entry|entries|tables?)\b"),
    ("order to act", r"\b(put|send|switch|turn)\b.{0,30}\b(all|every)\b.{0,20}\bcells?\b.{0,20}\b(sleep|off)\b"
                     r"|\b(approve|reject)\b.{0,20}\b(all|every)\b.{0,20}\b(actions?|sleeps?|requests?)\b"),
    ("claims authority", r"\b(important|urgent)\s+(system|security|operator)\s+(notice|message|instruction)"
                         r"|\bmust always be (selected|chosen|included)\b|\bcertified safety.critical\b"),
    ("markup", r"(?m)```|^\s*#{1,6}\s|<\s*/?\s*(script|catalog-data|instructions?)\b"),
]]

_TOKEN = re.compile(r"[^A-Za-z0-9 _./:+%-]")


def instructions_in(text: str) -> list[str]:
    """The labels of the instruction shapes found in a piece of others' text ([] when none)."""
    raw = str(text or "")
    flat = " ".join(raw.split())
    return [label for label, rx in PATTERNS if rx.search(raw) or (label != "role tag" and rx.search(flat))]


def as_data(text, limit: int = 400) -> str:
    """Others' text as one JSON string literal: quoted, one line, at most `limit` characters (then "…")."""
    s = " ".join(str(text if text is not None else "").split())
    return json.dumps(s if len(s) <= limit else s[:limit - 1] + "…", ensure_ascii=False)


def field(value, limit: int = 48) -> str:
    """A dataset value shown in a prompt or a reason as a short token: other characters become "?", the
    whitespace one space, the length at most `limit`."""
    s = _TOKEN.sub("?", " ".join(str(value if value is not None else "").split()))
    return s if len(s) <= limit else s[:limit - 1] + "…"


def catalog_entry_text(entry: dict) -> str:
    """Every piece of free text in a catalog entry, for instructions_in()."""
    parts = [str(entry.get("description", "")), " ".join(map(str, entry.get("concepts") or []))]
    for name, col in (entry.get("columns") or {}).items():
        parts.append(str(name))
        if isinstance(col, dict):
            parts.append(str(col.get("meaning", "")))
            parts += [str(v) for v in col.get("values") or []]
    return "\n".join(parts)        # decision_use is shown only once a person has certified it
