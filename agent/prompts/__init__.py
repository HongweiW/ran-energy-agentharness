"""
The LLM system prompts, one file per prompt and version: agent/prompts/<id>.md.

    load("planner.v1")                     # the text, exactly as sent
    render("planner.v2", params)           # {{name}} filled in from the run's parameters
    prompt_hash(text)                      # 12 hex characters, for the logs

Each file starts with an HTML comment saying what the prompt is for; the
comment is not sent. Its "reply: <id>" line names the reply the prompt asks
for (agent/replies.py): the JSON Schema an endpoint is asked to enforce, so
the enforced shape and the asked-for shape cannot drift apart. {{name}} names a parameter of
policies/energy/parameters.yaml and is filled in with the run's value
(formatted :g, so 85.0 is "85"). A new wording is a new file with a new id
(planner.v3.md): a run log names the id, so old results stay explained.

Ids: planner.v2 (default), planner.v3 and validator.v2 (with the capacity
levers, $multi_lever), planner.v1 (--legacy), planner.blueprint (Baseline C),
validator.v1, discovery.v1, catalog_draft.v1.

Role in the harness: agent/planner.py, agent/validator.py, agent/discovery.py and the sub-agents load or
render their system prompt here; AgentHarness hashes the rendered Planner and Validator texts into the
prompt_hash of every log row, and eval/gate.py reports a prompt whose hash changed since its baseline without
a model-tier run (a failure with --strict).
"""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).parent
_FIELD = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}")
_REPLY = re.compile(r"^reply:\s*(\S+)", re.MULTILINE)


@lru_cache(maxsize=None)
def load(prompt_id: str) -> str:
    """The prompt's template text, without its header comment."""
    text = (PROMPTS_DIR / f"{prompt_id}.md").read_text()
    if text.startswith("<!--"):
        text = text[text.index("-->\n") + 4:]
    return text


@lru_cache(maxsize=None)
def reply_of(prompt_id: str) -> str | None:
    """The reply id the prompt's header names, or None."""
    text = (PROMPTS_DIR / f"{prompt_id}.md").read_text()
    head = text[:text.index("-->")] if text.startswith("<!--") else ""
    m = _REPLY.search(head)
    return m.group(1) if m else None


def fields(prompt_id: str) -> set[str]:
    """The parameter names a prompt fills in."""
    return set(_FIELD.findall(load(prompt_id)))


def render(prompt_id: str, params: dict[str, Any] | None = None) -> str:
    """The prompt with its {{parameters}} filled in. params None: the policy's defaults."""
    if params is None:
        from agent.energy_policy import params_for
        params = params_for()
    return _FIELD.sub(lambda m: format(params[m.group(1)], "g"), load(prompt_id))


def prompt_hash(text: str) -> str:
    """12 hex characters of the text's SHA-256: the prompt_hash AgentHarness logs with every step."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def ids() -> list[str]:
    """Every prompt id on disk (the .md files), sorted; `python -m agent.energy_policy check` uses it to find
    parameters a prompt names but the policy lacks.
    """
    return sorted(p.stem for p in PROMPTS_DIR.glob("*.md"))
