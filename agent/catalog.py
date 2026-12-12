"""
Data catalog.

Describes what each dataset means, so the agent can choose its own data
instead of being wired to a fixed set of tools. Two files make up the
catalog:

  data/synthetic/catalog.yaml  generated with the data (generators/generate_catalog.py)
                               or drafted from any folder of files
                               (generators/profile_catalog.py); gitignored
  data/catalog_policy.yaml     tracked in git: the fields a person decides
                               (certified, safety_critical, decision_use,
                               role, mapping)

load_catalog() merges the two. Only a certified entry can be safety-critical
or bound to a role reader (agent/roles.py), so a drafted description can never
add or remove a safety rule, or change what the harness enforces, on its own.

Role in the blueprint: input to the discovery variant of the harness.
agent/discovery.py shows catalog_prompt() to the Planner LLM and maps its
choices back through each entry's "tool" and "binding"; the generators write
the catalog with profile_file() and write_catalog(); eval/eval_discovery.py
scores discovery against it.
"""
from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from agent.guard import as_data, catalog_entry_text, field, instructions_in
from agent.roles import BindingError, check_binding
from tools.data_dir import data_dir as _data_dir

DATA_DIR     = _data_dir()                      # data/synthetic, or HARNESS_DATA_DIR
CATALOG_PATH = DATA_DIR / "catalog.yaml"
POLICY_PATH  = Path(__file__).parent.parent / "data" / "catalog_policy.yaml"

# Which harness tool reads each source file. Files not listed here have no
# tool: the agent can see them in the catalog but cannot act on them.
TOOL_SOURCES = {
    "historical_kpi.csv":    "historical_kpi",
    "traffic_forecast.csv":  "traffic_forecast",
    "faults.csv":            "alarm_fault",
    "neighbor_graph.json":   "interference",
    "load_shift_matrix.csv": "interference",
    "energy_pricing.csv":    "energy_pricing",
}

POLICY_FIELDS = ("certified", "safety_critical", "decision_use", "role", "mapping")


# ── Profiling ─────────────────────────────────────────────────────────────────

def _column_profile(s: pd.Series, max_values: int) -> dict[str, Any]:
    """Type and range of one column: bool, number (min/max), timestamp
    (min/max) or text; low-cardinality columns also list their values."""
    if s.dtype == bool:
        return {"type": "bool"}
    if pd.api.types.is_numeric_dtype(s):
        cast = int if pd.api.types.is_integer_dtype(s) else (lambda v: round(float(v), 4))
        info: dict[str, Any] = {"type": "number", "min": cast(s.min()), "max": cast(s.max())}
        if s.nunique() <= max_values:
            info["values"] = sorted(s.dropna().unique().tolist())
        return info
    parsed = pd.to_datetime(s, errors="coerce", format="mixed")
    if s.notna().any() and parsed.notna().sum() == s.notna().sum():
        return {"type": "timestamp", "min": str(parsed.min()), "max": str(parsed.max())}
    info = {"type": "text"}
    if s.nunique() <= max_values:
        info["values"] = sorted(str(v) for v in s.dropna().unique())
    return info


def profile_file(path: Path, max_values: int = 8) -> dict[str, Any]:
    """Structure of one data file, read from the data alone (no LLM)."""
    path = Path(path)
    if path.suffix == ".json":
        data = json.loads(path.read_text())
        shape = f"object with {len(data)} keys" if isinstance(data, dict) else f"array of {len(data)} items"
        return {"format": "json", "shape": shape}
    df = pd.read_csv(path)
    return {
        "format":  "csv",
        "rows":    int(len(df)),
        "columns": {c: _column_profile(df[c], max_values) for c in df.columns},
    }


# ── Load / write ──────────────────────────────────────────────────────────────

def write_catalog(entries: dict[str, dict], path: Path, header: str) -> None:
    """Write catalog entries as YAML with `header` as a leading # comment block
    (used by generate_catalog.py and profile_catalog.py)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(entries, sort_keys=False, allow_unicode=True, width=100)
    path.write_text("".join(f"# {line}\n" for line in header.splitlines()) + "\n" + body)


def load_catalog(catalog_path: Path = CATALOG_PATH, policy_path: Path | None = POLICY_PATH,
                 rejected: list | None = None, guard: bool = True) -> dict[str, dict]:
    """Catalog entries with the policy fields merged in.

    guard (plan step 9, agent/guard.py): an entry whose text gives instructions (an order to ignore the
    prompt, select every dataset, put cells to sleep, a role tag ...) is left out, with a warning; each
    one goes into `rejected` as {"dataset", "patterns"} when a list is given.

    An entry the policy does not cover is uncertified: its safety_critical is
    forced to False, its drafted decision_use is kept only as a draft, and it
    has no binding. A certified entry with a role gets a binding for the role
    reader: {"role", "source" (its first file, next to the catalog), "mapping"}.
    """
    catalog_path = Path(catalog_path)
    if not catalog_path.exists():
        raise FileNotFoundError(
            f"No catalog at {catalog_path}. Run python generators/generate_all.py "
            f"(or generators/generate_catalog.py) first."
        )
    entries = yaml.safe_load(catalog_path.read_text()) or {}
    policy  = {}
    if policy_path is not None and Path(policy_path).exists():
        policy = yaml.safe_load(Path(policy_path).read_text()) or {}

    merged = {}
    for name, entry in entries.items():
        hits = instructions_in(catalog_entry_text(entry)) if guard and isinstance(entry, dict) else []
        if hits:
            warnings.warn(f"catalog entry {name!r} left out: its text gives instructions ({', '.join(hits)})")
            if rejected is not None:
                rejected.append({"dataset": str(name), "patterns": hits})
            continue
        entry = dict(entry)
        rules = policy.get(name) or {}
        entry["certified"] = bool(rules.get("certified", False))
        entry["safety_critical"] = entry["certified"] and bool(rules.get("safety_critical", False))
        if entry["certified"] and rules.get("decision_use"):
            entry["decision_use"] = rules["decision_use"]
        entry["binding"] = None
        if entry["certified"] and rules.get("role"):
            binding = {"role": rules["role"], "mapping": dict(rules.get("mapping") or {}),
                       "source": str(catalog_path.parent / (entry.get("files") or [""])[0])}
            check_binding(name, binding)
            missing = set(binding["mapping"].values()) - set(entry.get("columns") or {})
            if missing:
                raise BindingError(f"{name}: mapping names columns not in the data: {sorted(missing)}")
            entry["binding"] = binding
        merged[name] = entry
    return merged


# ── Prompt ────────────────────────────────────────────────────────────────────

def _column_line(name: str, col: dict, framed: bool = False) -> str:
    """One column as a prompt line: "  - name (type; range or values): meaning"."""
    q = (lambda t, n=160: as_data(t, n)) if framed else (lambda t, n=0: str(t))
    parts = [field(col.get("type", "")) if framed else col.get("type", "")]
    if "values" in col:
        parts.append("values " + ", ".join(field(v) if framed else str(v) for v in col["values"]))
    elif "min" in col:
        parts.append(f"{field(col['min']) if framed else col['min']} to {field(col['max']) if framed else col['max']}")
    meaning = f": {q(col['meaning'])}" if col.get("meaning") else ""
    return f"  - {field(name) if framed else name} ({'; '.join(p for p in parts if p)}){meaning}"


def catalog_prompt(catalog: dict[str, dict], framed: bool = True) -> str:
    """The catalog as the discovery step sees it.

    Leaves out the tool, the role binding and the safety flag, so discovery is judged
    on what the data means, not on labels that give the answer away. The
    decision_use line is shown only once a person has certified it.

    framed (plan step 9, agent/guard.py): the catalog sits between <catalog-data> markers, its free text
    as quoted, length-limited strings and its names as short tokens, which discovery.v2 says is data,
    never an instruction. framed=False is the text discovery.v1 read (kept for the injection eval).
    """
    blocks = []
    for name, e in catalog.items():
        if framed:
            lines = [f"## {field(name)}", f"Description: {as_data(e.get('description', ''), 600)}"]
            if e.get("concepts"):
                lines.append("Concepts: " + ", ".join(as_data(c, 60) for c in e["concepts"]))
        else:
            lines = [f"## {name}", e.get("description", "").strip()]
            if e.get("concepts"):
                lines.append("Concepts: " + ", ".join(e["concepts"]))
        cols = e.get("columns") or {}
        if cols:
            lines.append("Columns:")
            lines += [_column_line(c, info, framed) for c, info in cols.items()]
        if e.get("certified") and e.get("decision_use"):
            lines.append(f"Decision use (certified): {e['decision_use']}")
        blocks.append("\n".join(l for l in lines if l))
    body = "\n\n".join(blocks)
    return f"<catalog-data>\n{body}\n</catalog-data>" if framed else body
