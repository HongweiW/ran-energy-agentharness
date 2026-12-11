"""
Data discovery.

Runs once, before the first decision cycle: the Planner LLM reads the data
catalog and the operator intent, and chooses the datasets the agent should
use. The chosen datasets map onto the harness's enabled_tools, so everything
after this step (context assembly, safety checks, Planner, Validator) runs
unchanged.

A chosen dataset with a certified role (agent/roles.py) is bound to its role
reader instead of a tool: the result's bindings carry it to the harness. This
is how a new dataset is used without writing a new tool.

Safety rule: a certified safety-critical dataset (data/catalog_policy.yaml)
is always enabled. If discovery leaves one out, it is added back and the
miss is recorded in safety_added, so a run never loses a safety check but
the miss still shows up in the results.

Role in the blueprint: the "Discovery" experimental condition. The runners
(experiments/full_harness*.py with --discover, maintenance_scenario.py) call
discover() once and pass result.enabled_tools and result.bindings to
AgentHarness; eval/eval_discovery.py and eval/benchmark.py score it alone.
resolve() is also used without an LLM (oracle selections in tests and the
maintenance scenario).

NOTE: SYSTEM_PROMPT is sent to the LLM verbatim; editing it changes the
discovery eval results.
"""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field

from langchain_openai import ChatOpenAI

from agent.llm_call import call
from agent.catalog import CATALOG_PATH, catalog_prompt
from agent.llm_json import find_json
from agent.context import ALL_TOOLS

SYSTEM_PROMPT = """\
You choose the data a 5G RAN energy-saving agent reads on every decision cycle.
The agent puts capacity-layer (N1) cells to sleep when traffic is low and wakes
them again, while keeping per-user throughput at or above the operator intent.

Read the data catalog. Select every dataset that would change whether a cell can
safely sleep, whether a sleeping cell should wake, or how much a sleep saves in
energy cost. Leave out datasets that are unrelated, out of date, or superseded by
another dataset.

Respond with JSON only, no markdown:
{"selected": [{"dataset": "<name from the catalog>", "reason": "<one short line>"}]}
"""


@dataclass
class DiscoveryResult:
    """What discovery chose and what the harness should run with.

    enabled_tools and bindings are what the runners pass to AgentHarness;
    the rest is for the run log and the discovery eval.
    """
    selected:      list[str]
    reasons:       dict[str, str]
    enabled_tools: frozenset[str]
    bindings:      dict[str, dict] = field(default_factory=dict)  # role-bound datasets (agent/roles.py)
    safety_added:  list[str] = field(default_factory=list)   # safety-critical datasets discovery missed
    unknown:       list[str] = field(default_factory=list)   # names not in the catalog
    raw:           str = ""
    elapsed_s:     float = 0.0

    def to_dict(self) -> dict:
        """JSON-safe form, saved in run metadata and the discovery eval output."""
        d = asdict(self)
        d["enabled_tools"] = sorted(self.enabled_tools)
        d["elapsed_s"] = round(self.elapsed_s, 2)
        return d

    def summary(self) -> str:
        """Human-readable report the runners print before the first cycle."""
        lines = [f"Discovery chose {len(self.selected)} dataset(s) in {self.elapsed_s:.1f}s:"]
        lines += [f"  {name}: {self.reasons.get(name, '')}" for name in self.selected]
        if self.safety_added:
            lines.append(f"  ⚠ missed safety-critical, added back: {self.safety_added}")
        if self.unknown:
            lines.append(f"  ignored names not in the catalog: {self.unknown}")
        lines.append(f"  enabled tools: {sorted(self.enabled_tools)}")
        if self.bindings:
            lines.append("  role-bound datasets: " + ", ".join(
                f"{n} ({b['role']})" for n, b in self.bindings.items()))
        return "\n".join(lines)


def _is_selection(value) -> bool:
    """find_json filter: {"selected": [...]} or a bare list of names/objects."""
    if isinstance(value, dict):
        return isinstance(value.get("selected"), list)
    return isinstance(value, list) and all(
        isinstance(v, str) or (isinstance(v, dict) and "dataset" in v) for v in value)


def _parse_selection(text: str) -> list[dict]:
    """Extract the selection from the LLM response, tolerating reasoning text
    before it and a bare list instead of the wrapping object."""
    data = find_json(text, _is_selection)
    if data is None:
        return []
    items = data.get("selected", []) if isinstance(data, dict) else data
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, str):
            out.append({"dataset": item, "reason": ""})
        elif isinstance(item, dict) and item.get("dataset"):
            out.append({"dataset": str(item["dataset"]), "reason": str(item.get("reason", ""))})
    return out


def resolve(selection: list[dict], catalog: dict[str, dict], enforce_safety: bool = True) -> DiscoveryResult:
    """Map a selection onto enabled_tools and apply the safety rule.

    Names not in the catalog go to `unknown` (scored as hallucinations by the
    eval); duplicates are dropped. With enforce_safety=False the safety rule
    is off, which the discovery eval uses to measure raw recall.
    Tools outside ALL_TOOLS are ignored, so a catalog entry can never enable
    code that the harness does not have.
    """
    selected, reasons, unknown = [], {}, []
    for item in selection:
        name = item["dataset"]
        if name not in catalog:
            unknown.append(name)
        elif name not in selected:
            selected.append(name)
            reasons[name] = item["reason"]

    safety_added = []
    if enforce_safety:
        for name, entry in catalog.items():
            if entry.get("safety_critical") and name not in selected:
                safety_added.append(name)

    tools = {
        catalog[name].get("tool")
        for name in selected + safety_added
    }
    bindings = {name: catalog[name]["binding"] for name in selected + safety_added
                if catalog[name].get("binding")}
    return DiscoveryResult(
        selected=selected,
        reasons=reasons,
        enabled_tools=frozenset(t for t in tools if t in ALL_TOOLS),
        bindings=bindings,
        safety_added=safety_added,
        unknown=unknown,
    )


def discover(
    llm: ChatOpenAI,
    operator_intent: str,
    catalog: dict[str, dict],
    enforce_safety: bool = True,
) -> DiscoveryResult:
    """Ask the LLM to choose datasets from the catalog, then resolve() them.

    One LLM call (agent/llm_call.call: time budget, retries). The raw reply
    and its latency are stored on the result for the log.
    """
    user_message = (
        f"### Operator Intent\n{operator_intent} minimum per-user throughput\n\n"
        f"### Data Catalog\n{catalog_prompt(catalog)}\n\n"
        f"Respond with the JSON selection."
    )
    reply = call(llm, [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user",   "content": user_message},
    ])
    raw, elapsed = reply.raw, reply.elapsed_s     # a failed call selects nothing; certified data is still kept

    result = resolve(_parse_selection(raw), catalog, enforce_safety)
    result.raw = raw
    result.elapsed_s = elapsed
    return result


def add_discovery_args(parser: argparse.ArgumentParser) -> None:
    """Add --discover and --catalog to a runner's CLI (full_harness*.py)."""
    parser.add_argument(
        "--discover", action="store_true",
        help="Let the Planner choose its datasets from the data catalog before the "
             "first cycle (overrides --tools). Certified safety-critical data is always kept.",
    )
    parser.add_argument(
        "--catalog", default=str(CATALOG_PATH),
        help="Catalog file for --discover (default: data/synthetic/catalog.yaml).",
    )
