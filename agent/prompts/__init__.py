"""
The LLM system prompts, one file per prompt and version: agent/prompts/<id>.md.

    load("planner.v1")                     # the text, exactly as sent
    render("planner.v2", params)           # {{name}} filled in from the run's parameters
    prompt_hash(text)                      # 12 hex characters, for the logs

Each file starts with an HTML comment saying what the prompt is for; the
comment is not sent. {{name}} names a parameter of
policies/energy/parameters.yaml and is filled in with the run's value
(formatted :g, so 85.0 is "85"). A new wording is a new file with a new id
(planner.v3.md): a run log names the id, so old results stay explained.

Ids: planner.v2 (default), planner.v1 (--legacy), planner.blueprint
(Baseline C), validator.v1, discovery.v1, catalog_draft.v1.
"""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).parent
_FIELD = re.compile(r"\{\{\s*([A-Za-z_]\w*)\s*\}\}")


@lru_cache(maxsize=None)
def load(prompt_id: str) -> str:
    """The prompt's template text, without its header comment."""
    text = (PROMPTS_DIR / f"{prompt_id}.md").read_text()
    if text.startswith("<!--"):
        text = text[text.index("-->\n") + 4:]
    return text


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
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def ids() -> list[str]:
    return sorted(p.stem for p in PROMPTS_DIR.glob("*.md"))
