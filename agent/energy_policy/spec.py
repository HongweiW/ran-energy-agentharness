"""
Load and check the energy-saving policy folder (policies/energy/).

    spec = load_spec()               # policies/energy, or ENERGY_POLICY_DIR
    spec.defaults()                  # {parameter: value}
    spec.hash(effective)             # 12 hex characters, logged with every step

The folder holds five files (each documented in its header):
  parameters.yaml   every number, with bounds; constraints between them
  inputs.yaml       the decision inputs the rules can read
  rules.yaml        derived values, the carrier_sleep rules, the ops stages,
                    the guardrails
  levers.yaml       the energy-saving levers and the power of each state
  objective.yaml    what a run is scored on

load_spec checks all of it and raises PolicyError listing every problem:
unknown names, values outside bounds, a fixed safety rule removed or
changed, stages out of order, duplicate rule ids. Nothing in the folder is
executed: conditions are parsed and walked (agent/energy_policy/expr.py).

Role in the harness: the single source of the policy. agent/policy.Policy,
agent/ops.OpsConfig and agent/energy_model.PowerModel take their defaults
from it; agent/energy_policy/rules.py evaluates its rules every step;
render.py turns them into the guidance the LLMs read.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from agent.energy_policy.expr import Expr, ExprError, Say, compile_expr, compile_say

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
POLICY_DIR = PROJECT_ROOT / "policies" / "energy"
FILES = ("parameters", "inputs", "rules", "levers", "objective")

# The tools an input's source may name (agent/context.ALL_TOOLS; a test keeps them equal)
TOOLS = frozenset({"historical_kpi", "traffic_forecast", "alarm_fault", "interference", "energy_pricing"})
# Synthetic datasets an input can read directly (source dataset:<name>), not through a tool
DATASETS = frozenset({"service_mix"})
SCOPES = frozenset({"cell", "n1", "n12", "net", "opt"})     # opt: the capacity option being checked
INPUT_TYPES = {"bool": bool, "int": int, "float": float, "str": str}
OBJECTIVES = ("kwh", "eur", "energy", "cost")

# Safety rules a policy may not remove or change: (section, condition, exit `as`)
FIXED_RULES = {
    "blk.fault":      ("block", "cell.fault_active", None),
    "blk.certified":  ("block", "cell.must_be_on_air", None),
    "wake.certified": ("exit", "cell.asleep and cell.must_be_on_air", "required"),
}
# The ops stages and their rule ids, in the order agent/ops.py runs them
STAGES = {
    "verification":   ("verify.rollback", "verify.precheck"),
    "change_control": ("cc.quarantine", "cc.dwell", "cc.hysteresis", "cc.wake_ramp", "cc.short_sleep",
                       "cc.rate_limit", "cc.site_limit", "cc.planner_wake_dwell"),
    "stagger_wakes":  ("wake.stagger",),
    "sleep_depth":    ("depth.choose", "depth.not_worth", "depth.warmup"),
}
GUARDRAILS = ("gr.on_menu", "gr.only_candidates", "gr.harness_wakes", "gr.qos_wake", "gr.certified",
              "gr.load_shift_set", "gr.validator_veto", "gr.fail_closed",
              "gov.safe_mode", "gov.pinned", "gov.approval_rejected", "gov.approval_timeout",
              "coord.budget", "coord.locked")
TOGETHER_CHECKS = frozenset({"load_shift"})


class PolicyError(ValueError):
    """The policy folder is not valid; the message lists every problem."""


@dataclass(frozen=True)
class Param:
    """One parameter of parameters.yaml: its default value, [lo, hi] bounds, unit, whether the offline tuner
    may move it (tune) and its doc. Policy files, ops files and overrides are checked against it.
    """
    name: str
    value: Any
    bounds: tuple
    unit: str = ""
    tune: bool = False
    doc: str = ""

    @property
    def kind(self) -> str:
        """bool (a switch), int, float or window (a [start, end) hour pair)."""
        if isinstance(self.value, bool):
            return "bool"
        if isinstance(self.value, list):
            return "window"
        return "int" if isinstance(self.value, int) and not isinstance(self.value, bool) else "float"


@dataclass(frozen=True)
class Rule:
    """One carrier_sleep, capacity-lever or exception rule of rules.yaml, compiled: its id (logged as the
    reason of every decision it makes), its section, the condition, the say rendered for people and models,
    and the switch ($group) it belongs to.
    """
    id: str
    section: str                 # enter | block | guards | exit
    expr: Expr
    say: Say | None = None
    label: str = ""
    doc: str = ""
    fixed: bool = False
    as_: str | None = None       # exit: planned | required
    if_missing: str = "skip"     # enter: skip (the rule does not hold the cell out) | hold
    group: str | None = None     # evaluated only while the boolean parameter of this name is true


@dataclass(frozen=True)
class Together:
    """A check on the sleep candidates as a set (rules.yaml `together`), e.g. load_shift: the neighbours must
    absorb the combined load of every cell put to sleep at once.
    """
    id: str
    check: str
    label: str = ""
    doc: str = ""


@dataclass(frozen=True)
class Stage:
    """One ops stage of rules.yaml (change control, depth, verification ...), with whether it is switched on
    and the ids and docs of the rules it logs; agent/ops.py implements it.
    """
    id: str
    enabled: bool
    rules: tuple                 # ((id, doc), ...)


@dataclass(frozen=True)
class Override:
    """One file of overrides/ (plan step 6): parameter values for some sectors."""
    name: str
    sectors: tuple
    params: dict
    group: str | None
    enabled: bool
    doc: str
    source: str
    hours: tuple | None = None      # (start, end) local hours, end exclusive; start > end wraps midnight

    def applies_at(self, hour: float | None) -> bool:
        """Inside the override's hours (always, when it has none or the hour is unknown)."""
        if self.hours is None or hour is None:
            return True
        a, b = self.hours
        return a <= hour < b if a <= b else (hour >= a or hour < b)


@dataclass
class Spec:
    """The policy folder, loaded and checked."""
    folder: Path
    raw: dict                                    # file -> parsed YAML (what the hash covers)
    params: dict[str, Param]
    constraints: list[tuple[str, Expr, str]]
    inputs: dict[str, dict]
    derived: dict[str, Expr]
    enter: list[Rule]
    block: list[Rule]
    guards: list[Rule]
    together: list[Together]
    exits: list[Rule]
    stages: list[Stage]
    guardrails: list[tuple[str, str]]
    levers: dict
    objective: dict
    _ids: dict = field(default_factory=dict)     # rule id -> (kind, doc)
    # capacity_levers (plan step 5): allow per (cell, option), block per cell, restore per cell
    cl_allow: list = field(default_factory=list)
    cl_block: list = field(default_factory=list)
    cl_restore: list = field(default_factory=list)
    # overrides/ (plan step 6): per-sector parameter values, in file order
    overrides: list = field(default_factory=list)
    # exceptions (plan step 7): the triggers that hand a step to the Planner agent
    exceptions: list = field(default_factory=list)

    # ── values ──────────────────────────────────────────────────────────────
    def defaults(self) -> dict[str, Any]:
        """{parameter: default value}; windows as tuples."""
        return {n: tuple(p.value) if p.kind == "window" else p.value for n, p in self.params.items()}

    def active(self, values: dict[str, Any]) -> "Spec":
        """The rules that apply with these parameter values: a rule with a group
        applies only while its switch ($group) is true. evaluate, the guidance
        and the menu all read this view, so a switched-off rule is never seen."""
        if not any(r.group for r in self.all_rules()):
            return self

        def on(rules: list[Rule]) -> list[Rule]:
            """The rules whose group switch is on (or that have none)."""
            return [r for r in rules if r.group is None or values.get(r.group, self.params[r.group].value)]
        return replace(self, enter=on(self.enter), block=on(self.block), guards=on(self.guards),
                       exits=on(self.exits), cl_allow=on(self.cl_allow), cl_block=on(self.cl_block),
                       cl_restore=on(self.cl_restore), exceptions=on(self.exceptions))

    def cell_params(self, values: dict[str, Any], sector: str | None,
                    hour: float | None = None) -> dict[str, Any] | None:
        """The parameter values for one sector (its per_site key, e.g. gNB02/C2): `values` with every
        enabled override naming it applied in file order, an override with a group only while its
        switch is on, one with hours only inside them (hour: the step's local hour); None when none
        applies (the network's values hold)."""
        out = None
        for o in self.overrides:
            if (sector in o.sectors and o.enabled and o.applies_at(hour)
                    and (o.group is None or values.get(o.group, self.params[o.group].value))):
                out = {**(out or values), **o.params}
        return out

    def all_rules(self) -> tuple:
        """Every condition rule: carrier_sleep's, then capacity_levers'."""
        return (*self.enter, *self.block, *self.guards, *self.exits, *self.cl_allow, *self.cl_block,
                *self.cl_restore, *self.exceptions)

    def groups(self) -> dict[str, list[str]]:
        """{switch parameter: [rule ids it switches]}."""
        out: dict[str, list[str]] = {}
        for r in self.all_rules():
            if r.group:
                out.setdefault(r.group, []).append(r.id)
        return out

    def stage_enabled(self, stage_id: str) -> bool:
        """Whether the ops stage with this id is switched on in the policy."""
        return next(s.enabled for s in self.stages if s.id == stage_id)

    def rule_doc(self, rule_id: str) -> str:
        """The doc of a rule id, for the explanations and the show page ("" when unknown)."""
        return self._ids.get(rule_id, ("", ""))[1]

    def rule_ids(self) -> dict[str, str]:
        """{rule id: kind} for every id in the policy."""
        return {k: v[0] for k, v in self._ids.items()}

    def power(self) -> dict[str, Any]:
        """carrier_sleep's power figures under the agent/ops.OpsConfig names."""
        cs = self.levers["carrier_sleep"]
        light, deep = cs["states"]["light"], cs["states"]["deep"]
        return {"p_idle_w": float(cs["awake"]["power_w"]), "load_slope_w": float(cs["awake"]["load_slope_w"]),
                "p_light_w": float(light["power_w"]), "p_deep_w": float(deep["power_w"]),
                "light_switch_kwh": float(light["switch_kwh"]), "deep_switch_kwh": float(deep["switch_kwh"]),
                "deep_wake_lead_steps": int(deep["wake_steps"]), "deep_sleep": bool(deep.get("enabled", True))}

    def check_values(self, values: dict[str, Any], where: str = "policy") -> None:
        """Raise PolicyError if a value is outside its bounds or a constraint fails."""
        errors = []
        for name, v in values.items():
            p = self.params.get(name)
            if p is not None:
                errors += _bound_errors(p, v, where)
        if not errors:
            env = _param_env({**self.defaults(), **values})
            for cid, expr, doc in self.constraints:
                if not expr.eval(env):
                    errors.append(f"{where}: constraint {cid} fails ({expr.text}): {doc}")
        if errors:
            raise PolicyError("\n".join(errors))

    def hash(self, effective: dict | None = None) -> str:
        """A short hash of the policy files' content plus the run's effective values
        (comments and layout do not change it)."""
        blob = json.dumps({"files": self.raw, "effective": effective or {}}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _param_env(values: dict):
    """An Env for the constraints of parameters.yaml: they may read parameters only."""
    from agent.energy_policy.expr import Env

    def no_input(name):
        """Refuse an input or derived name in a constraint."""
        raise ExprError(f"a constraint can read only parameters, not {name}")
    return Env(input=no_input, param=lambda n: values[n], derived=no_input)


def _bound_errors(p: Param, v: Any, where: str) -> list[str]:
    """The problems with one parameter value: wrong type for its kind, outside its bounds, or a window that is
    not two hours within its bounds. [] when it is fine.
    """
    if p.kind == "bool":
        return [] if isinstance(v, bool) else [f"{where}: {p.name}={v!r} must be true or false"]
    lo, hi = p.bounds
    if p.kind == "window":
        ok = (isinstance(v, (list, tuple)) and len(v) == 2
              and all(isinstance(x, (int, float)) and not isinstance(x, bool) and lo <= x <= hi for x in v))
        return [] if ok else [f"{where}: {p.name}={v!r} must be two hours in [{lo}, {hi}]"]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return [f"{where}: {p.name}={v!r} is not a number"]
    if p.kind == "int" and not float(v).is_integer():
        return [f"{where}: {p.name}={v!r} must be a whole number"]
    if not lo <= v <= hi:
        return [f"{where}: {p.name}={v} is outside [{lo}, {hi}]"]
    return []


def _capacity_lever_errors(levers: dict) -> list[str]:
    """The capacity levers (plan step 5) and symbol_shutdown: each state keeps a share (0, 1] of the
    capacity and saves 0 <= W < the awake idle power; the full state keeps all and saves nothing; all
    levers at their deepest state together save less than light sleep (a carrier on air draws more than
    one asleep)."""
    errors = []
    try:
        idle = float(levers["carrier_sleep"]["awake"]["power_w"])
        light = idle - float(levers["carrier_sleep"]["states"]["light"]["power_w"])
    except (KeyError, TypeError, ValueError):
        return []                                    # reported with carrier_sleep
    deepest = 0.0
    for name, lv in levers.items():
        if name == "carrier_sleep":
            continue
        where = f"levers.yaml: {name}"
        try:
            if lv.get("accounted"):
                if not 0 <= float(lv["saving_w"]) < idle:
                    errors.append(f"{where}: saving_w must be in [0, {idle:g})")
                continue
            states, full = lv["states"], lv["full"]
            if full not in states:
                errors.append(f"{where}: full state {full!r} is not one of its states")
                continue
            if float(states[full]["capacity"]) != 1.0 or float(states[full]["saving_w"]) != 0.0:
                errors.append(f"{where}: the full state keeps capacity 1.0 and saves 0 W")
            for sname, st in states.items():
                cap, save = float(st["capacity"]), float(st["saving_w"])
                if not (0 < cap <= 1) or not (0 <= save < idle) or float(st.get("switch_kwh", 0)) < 0:
                    errors.append(f"{where}.{sname}: capacity must be in (0, 1], saving_w in [0, {idle:g}), "
                                  f"switch_kwh >= 0")
            deepest += max(float(st["saving_w"]) for st in states.values())
            if set(lv.get("apply") or {}) - {"viavi", "mock", "ocudu"}:
                errors.append(f"{where}: apply names viavi, mock and ocudu only")
        except (KeyError, TypeError, ValueError) as e:
            errors.append(f"{where}: needs full, and states with capacity and saving_w ({e})")
    if deepest >= light:
        errors.append(f"levers.yaml: all capacity levers at their deepest save {deepest:g} W, not less than "
                      f"light sleep's {light:g} W")
    return errors


# ── loading ─────────────────────────────────────────────────────────────────
def _read(folder: Path, name: str, errors: list[str]) -> dict:
    """One policy file (name.yaml) as parsed YAML, or {} with the problem added to errors when it is missing,
    not YAML or not version 1.
    """
    path = folder / f"{name}.yaml"
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        errors.append(f"{path}: missing")
        return {}
    except yaml.YAMLError as e:
        errors.append(f"{path}: not valid YAML: {e}")
        return {}
    if data.get("version") != 1:
        errors.append(f"{path}: version must be 1")
    return data


def _same(a: str, b: str) -> bool:
    """Two conditions are the same expression (whitespace and parentheses aside)."""
    try:
        return ast.dump(compile_expr(a).tree) == ast.dump(compile_expr(b).tree)
    except ExprError:
        return False


def load_spec(folder: str | Path | None = None) -> Spec:
    """Load and check a policy folder. None: ENERGY_POLICY_DIR, else policies/energy."""
    folder = Path(folder or os.getenv("ENERGY_POLICY_DIR", "").strip() or POLICY_DIR)
    if not folder.is_absolute():
        folder = PROJECT_ROOT / folder
    errors: list[str] = []
    raw = {name: _read(folder, name, errors) for name in FILES}
    if errors:
        raise PolicyError("\n".join(errors))
    ids: dict[str, tuple[str, str]] = {}

    def claim(rule_id: str, kind: str, doc: str, where: str) -> None:
        """Register a rule id with its kind and doc; a missing or duplicate id is an error."""
        if not isinstance(rule_id, str) or not rule_id:
            errors.append(f"{where}: a rule needs an id")
        elif rule_id in ids:
            errors.append(f"{where}: rule id {rule_id!r} is used twice")
        else:
            ids[rule_id] = (kind, doc)

    # parameters
    params: dict[str, Param] = {}
    for name, d in (raw["parameters"].get("parameters") or {}).items():
        where = f"parameters.yaml: {name}"
        if isinstance(d, dict) and isinstance(d.get("value"), bool):     # a switch: no bounds, never tuned
            unknown = set(d) - {"value", "doc"}
            if unknown:
                errors.append(f"{where}: a true/false switch takes only value and doc, not {sorted(unknown)}")
            params[name] = Param(name, d["value"], (False, True), "", False, " ".join(str(d.get("doc", "")).split()))
            continue
        if not isinstance(d, dict) or "value" not in d or "bounds" not in d:
            errors.append(f"{where}: needs value and bounds")
            continue
        unknown = set(d) - {"value", "bounds", "unit", "tune", "doc"}
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        b = d["bounds"]
        if not (isinstance(b, list) and len(b) == 2 and all(isinstance(x, (int, float)) for x in b) and b[0] <= b[1]):
            errors.append(f"{where}: bounds must be [low, high]")
            continue
        p = Param(name, d["value"], (b[0], b[1]), str(d.get("unit", "")), bool(d.get("tune", False)),
                  " ".join(str(d.get("doc", "")).split()))
        errors += _bound_errors(p, p.value, "parameters.yaml")
        params[name] = p
    constraints = []
    for c in raw["parameters"].get("constraints") or []:
        try:
            e = compile_expr(c.get("when", ""))
        except ExprError as ex:
            errors.append(f"parameters.yaml: constraint {c.get('id')}: {ex}")
            continue
        if e.inputs or e.derived or e.params - set(params):
            errors.append(f"parameters.yaml: constraint {c.get('id')} reads more than declared parameters")
        claim(c.get("id"), "constraint", c.get("doc", ""), "parameters.yaml")
        constraints.append((c.get("id"), e, " ".join(str(c.get("doc", "")).split())))

    # inputs
    inputs: dict[str, dict] = {}
    for name, d in (raw["inputs"].get("inputs") or {}).items():
        where = f"inputs.yaml: {name}"
        scope = name.split(".")[0] if name.count(".") == 1 else None
        if scope not in SCOPES:
            errors.append(f"{where}: name must be <scope>.<name> with scope in {sorted(SCOPES)}")
        src = str((d or {}).get("source", ""))
        if not (src in ("kpi", "kpi_age", "intent", "catalog", "harness", "memory") or (src.startswith("tool:") and src[5:] in TOOLS)
                or (src.startswith("dataset:") and src[8:] in DATASETS) or src == "lever"):
            errors.append(f"{where}: source {src!r} must be kpi, kpi_age, intent, catalog, harness, memory, tool:<tool>, "
                          f"dataset:<dataset> or lever (opt.* only)")
        elif (src == "lever") != (scope == "opt"):
            errors.append(f"{where}: opt.* inputs, and only they, have source lever")
        if (d or {}).get("type") not in INPUT_TYPES:
            errors.append(f"{where}: type must be one of {sorted(INPUT_TYPES)}")
        inputs[name] = dict(d or {})

    rules_raw = raw["rules"]

    def refs_ok(e: Expr, where: str, derived_names: set, net_only: bool = False) -> None:
        """Add an error for every input, parameter or derived name the expression reads that the policy does
        not define (and, with net_only, for any input other than net.*).
        """
        for i in sorted(e.inputs - set(inputs)):
            errors.append(f"{where}: unknown input {i}")
        if net_only:
            for i in sorted(e.inputs):
                if not i.startswith("net."):
                    errors.append(f"{where}: can read only net.* inputs, not {i}")
        for p in sorted(e.params - set(params)):
            errors.append(f"{where}: unknown parameter ${p}")
        for n in sorted(e.derived - derived_names):
            errors.append(f"{where}: unknown name {n}")

    # derived (network-wide: net.* inputs, parameters, earlier derived)
    derived: dict[str, Expr] = {}
    for name, text in (rules_raw.get("derived") or {}).items():
        try:
            e = compile_expr(str(text))
        except ExprError as ex:
            errors.append(f"rules.yaml: derived {name}: {ex}")
            continue
        refs_ok(e, f"rules.yaml: derived {name}", set(derived), net_only=True)
        derived[name] = e

    cs = rules_raw.get("carrier_sleep") or {}
    sections: dict[str, list[Rule]] = {"enter": [], "block": [], "guards": [], "exit": []}
    for sec in sections:
        for d in cs.get(sec) or []:
            where = f"rules.yaml: carrier_sleep.{sec} {d.get('id')}"
            unknown = set(d) - {"id", "when", "say", "label", "doc", "fixed", "as", "if_missing", "group"}
            if unknown:
                errors.append(f"{where}: unknown keys {sorted(unknown)}")
            claim(d.get("id"), sec, d.get("doc", ""), where)
            try:
                e = compile_expr(str(d.get("when", "")))
                say = compile_say(" ".join(str(d["say"]).split())) if d.get("say") else None
            except ExprError as ex:
                errors.append(f"{where}: {ex}")
                continue
            refs_ok(e, where, set(derived))
            for se in (say.exprs if say else ()):
                refs_ok(se, f"{where} say", set(derived), net_only=True)
            as_ = d.get("as")
            if sec == "exit" and as_ not in ("planned", "required"):
                errors.append(f"{where}: as must be planned or required")
            if_missing = d.get("if_missing", "skip")
            if if_missing not in ("skip", "hold") or (sec != "enter" and "if_missing" in d):
                errors.append(f"{where}: if_missing (enter rules only) must be skip or hold")
            group = d.get("group")
            if group is not None and (group not in params or params[group].kind != "bool"):
                errors.append(f"{where}: group {group!r} must name a true/false parameter in parameters.yaml")
            if group is not None and d.get("fixed"):
                errors.append(f"{where}: a fixed safety rule cannot be in a group (it could be switched off)")
            sections[sec].append(Rule(d["id"], sec, e, say, str(d.get("label", "")),
                                      " ".join(str(d.get("doc", "")).split()), bool(d.get("fixed", False)),
                                      as_, if_missing, group))
    for rid, (sec, cond, as_) in FIXED_RULES.items():
        sec_key = "exit" if sec == "exit" else sec
        r = next((r for r in sections[sec_key] if r.id == rid), None)
        if r is None:
            errors.append(f"rules.yaml: the fixed safety rule {rid} is missing")
        elif not _same(r.expr.text, cond) or r.as_ != as_ or not r.fixed:
            errors.append(f"rules.yaml: the fixed safety rule {rid} must stay `{cond}`"
                          + (f" as {as_}" if as_ else "") + " and marked fixed")
    # capacity levers (plan step 5)
    cl_raw = rules_raw.get("capacity_levers") or {}
    cl: dict[str, list[Rule]] = {"allow": [], "block": [], "restore": []}
    cl_group = cl_raw.get("group")
    if cl_group is not None and (cl_group not in params or params[cl_group].kind != "bool"):
        errors.append(f"rules.yaml: capacity_levers group {cl_group!r} must name a true/false parameter")
    if set(cl_raw) - {"group", "allow", "block", "restore"}:
        errors.append(f"rules.yaml: capacity_levers has unknown keys {sorted(set(cl_raw) - set(cl) - {'group'})}")
    for sec in cl:
        for d in cl_raw.get(sec) or []:
            where = f"rules.yaml: capacity_levers.{sec} {d.get('id')}"
            unknown = set(d) - {"id", "when", "say", "label", "doc"}
            if unknown:
                errors.append(f"{where}: unknown keys {sorted(unknown)}")
            claim(d.get("id"), f"lever_{sec}", d.get("doc", ""), where)
            try:
                e = compile_expr(str(d.get("when", "")))
                say = compile_say(" ".join(str(d["say"]).split())) if d.get("say") else None
            except ExprError as ex:
                errors.append(f"{where}: {ex}")
                continue
            refs_ok(e, where, set(derived))
            if sec != "allow" and any(i.startswith("opt.") for i in e.inputs):
                errors.append(f"{where}: only allow rules read the option (opt.*)")
            for se in (say.exprs if say else ()):
                refs_ok(se, f"{where} say", set(derived), net_only=True)
            cl[sec].append(Rule(d["id"], f"lever_{sec}", e, say, str(d.get("label", "")),
                                " ".join(str(d.get("doc", "")).split()), group=cl_group))
    for sec_rules in sections.values():
        for r in sec_rules:
            if any(i.startswith("opt.") for i in r.expr.inputs):
                errors.append(f"rules.yaml: {r.id} reads opt.*, which only capacity_levers.allow rules can")

    # exceptions (plan step 7): network-wide triggers that hand a step to the Planner agent
    ex_raw = rules_raw.get("exceptions") or {}
    exceptions: list[Rule] = []
    ex_group = ex_raw.get("group")
    if ex_group is not None and (ex_group not in params or params[ex_group].kind != "bool"):
        errors.append(f"rules.yaml: exceptions group {ex_group!r} must name a true/false parameter")
    if set(ex_raw) - {"group", "rules"}:
        errors.append(f"rules.yaml: exceptions has unknown keys {sorted(set(ex_raw) - {'group', 'rules'})}")
    for d in ex_raw.get("rules") or []:
        where = f"rules.yaml: exceptions {d.get('id')}"
        unknown = set(d) - {"id", "when", "say", "doc"}
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        claim(d.get("id"), "exception", d.get("doc", ""), where)
        try:
            e = compile_expr(str(d.get("when", "")))
            say = compile_say(" ".join(str(d["say"]).split())) if d.get("say") else None
        except ExprError as ex:
            errors.append(f"{where}: {ex}")
            continue
        refs_ok(e, where, set(derived), net_only=True)
        for se in (say.exprs if say else ()):
            refs_ok(se, f"{where} say", set(derived), net_only=True)
        exceptions.append(Rule(d["id"], "exception", e, say, "", " ".join(str(d.get("doc", "")).split()),
                               group=ex_group))

    together = []
    for d in cs.get("together") or []:
        claim(d.get("id"), "together", d.get("doc", ""), "rules.yaml: together")
        if d.get("check") not in TOGETHER_CHECKS:
            errors.append(f"rules.yaml: together {d.get('id')}: check must be one of {sorted(TOGETHER_CHECKS)}")
        together.append(Together(d.get("id"), d.get("check"), str(d.get("label", "")), str(d.get("doc", ""))))
    unknown = set(cs) - {"enter", "block", "guards", "together", "exit"}
    if unknown:
        errors.append(f"rules.yaml: carrier_sleep has unknown sections {sorted(unknown)}")

    stages = []
    for d in rules_raw.get("stages") or []:
        rs = tuple((r.get("id"), " ".join(str(r.get("doc", "")).split())) for r in d.get("rules") or [])
        for rid, doc in rs:
            claim(rid, f"stage {d.get('id')}", doc, f"rules.yaml: stage {d.get('id')}")
        stages.append(Stage(d.get("id"), bool(d.get("enabled", True)), rs))
    if [s.id for s in stages] != list(STAGES):
        errors.append(f"rules.yaml: stages must be {list(STAGES)} in this order (agent/ops.py runs them so)")
    for s in stages:
        if s.id in STAGES and tuple(r[0] for r in s.rules) != STAGES[s.id]:
            errors.append(f"rules.yaml: stage {s.id} must list the rules {list(STAGES[s.id])} (agent/ops.py)")
    guardrails = [(d.get("id"), " ".join(str(d.get("doc", "")).split())) for d in rules_raw.get("guardrails") or []]
    for gid, doc in guardrails:
        claim(gid, "guardrail", doc, "rules.yaml: guardrails")
    if tuple(g[0] for g in guardrails) != GUARDRAILS:
        errors.append(f"rules.yaml: guardrails must be {list(GUARDRAILS)} (agent/harness.py)")

    # levers
    levers = raw["levers"].get("levers") or {}
    try:
        cs_lever = levers["carrier_sleep"]
        idle, slope = float(cs_lever["awake"]["power_w"]), float(cs_lever["awake"]["load_slope_w"])
        light, deep = cs_lever["states"]["light"], cs_lever["states"]["deep"]
        if not 0 <= float(deep["power_w"]) <= float(light["power_w"]) <= idle or slope < 0:
            errors.append("levers.yaml: carrier_sleep power must be 0 ≤ deep ≤ light ≤ awake, slope ≥ 0")
        if int(light.get("wake_steps", 0)) != 0 or int(deep["wake_steps"]) < 0:
            errors.append("levers.yaml: light sleep wakes within the step (wake_steps 0); deep wake_steps ≥ 0")
        if float(light["switch_kwh"]) < 0 or float(deep["switch_kwh"]) < 0:
            errors.append("levers.yaml: switch_kwh must be ≥ 0")
    except (KeyError, TypeError, ValueError) as e:
        errors.append(f"levers.yaml: carrier_sleep needs awake.power_w/load_slope_w and states light/deep "
                      f"with power_w, switch_kwh, wake_steps ({e})")
    errors += _capacity_lever_errors(levers)

    # objective
    obj = raw["objective"]
    if obj.get("objective") not in OBJECTIVES:
        errors.append(f"objective.yaml: objective must be one of {OBJECTIVES}")
    pen = obj.get("penalties") or {}
    if set(pen) != {"qos_weight", "switch_weight"} or any(
            not isinstance(v, (int, float)) or v < 0 for v in pen.values()):
        errors.append("objective.yaml: penalties must be qos_weight and switch_weight, both ≥ 0")

    overrides = _overrides(folder, params, errors)
    raw["overrides"] = {o.source: {"sectors": list(o.sectors), "params": o.params, "group": o.group,
                                   "enabled": o.enabled} for o in overrides}

    if errors:
        raise PolicyError("\n".join(errors))
    spec = Spec(folder, raw, params, constraints, inputs, derived, sections["enter"], sections["block"],
                sections["guards"], together, sections["exit"], stages, guardrails, levers, obj, ids,
                cl_allow=cl["allow"], cl_block=cl["block"], cl_restore=cl["restore"], overrides=overrides,
                exceptions=exceptions)
    spec.check_values(spec.defaults(), "parameters.yaml")
    for o in overrides:
        spec.check_values({**spec.defaults(), **o.params}, f"overrides/{o.source}")
    return spec


# Parameters an override may set: numbers the cell rules or the per-cell forecast read. A switch
# (bool) or a window cannot differ per sector: the rules a switch turns on are the network's.
def _overrides(folder: Path, params: dict, errors: list[str]) -> list[Override]:
    """overrides/*.yaml, in name order. Each file:
        name: stadium sectors
        doc: why
        sectors: [gNB02/C2, gNB02/C3]     # per_site keys; one the backend does not have is ignored
        params: {prb_sleep_threshold: 5.0, surge_ratio: 1.2}
        group: per_cell                    # optional: only while this switch is on
        hours: [7, 22]                     # optional: only from 07:00 to 22:00 ([22, 6] wraps midnight)
        enabled: true                      # optional, default true
    """
    out = []
    for path in sorted((folder / "overrides").glob("*.yaml")):
        where = f"overrides/{path.name}"
        try:
            d = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as e:
            errors.append(f"{where}: not valid YAML: {e}")
            continue
        unknown = set(d) - {"name", "doc", "sectors", "params", "group", "enabled", "hours"}
        if unknown:
            errors.append(f"{where}: unknown keys {sorted(unknown)}")
        sectors = d.get("sectors") or []
        if not isinstance(sectors, list) or not sectors or not all(isinstance(x, str) for x in sectors):
            errors.append(f"{where}: sectors must be a list of sector names (per_site keys, e.g. gNB02/C2)")
        vals = d.get("params") or {}
        if not isinstance(vals, dict) or not vals:
            errors.append(f"{where}: params must map parameter names to values")
            vals = {}
        for n, v in vals.items():
            if n not in params:
                errors.append(f"{where}: unknown parameter {n}")
            elif params[n].kind in ("bool", "window"):
                errors.append(f"{where}: {n} is a {params[n].kind}: it cannot differ per sector")
            else:
                errors += _bound_errors(params[n], v, where)
        group = d.get("group")
        if group is not None and (group not in params or params[group].kind != "bool"):
            errors.append(f"{where}: group {group!r} must name a true/false parameter in parameters.yaml")
        if not isinstance(d.get("enabled", True), bool):
            errors.append(f"{where}: enabled must be true or false")
        hours = d.get("hours")
        if hours is not None and not (isinstance(hours, list) and len(hours) == 2
                                      and all(isinstance(h, (int, float)) and 0 <= h <= 24 for h in hours)
                                      and hours[0] != hours[1]):
            errors.append(f"{where}: hours must be [start, end], two different hours from 0 to 24")
            hours = None
        out.append(Override(str(d.get("name") or path.stem), tuple(sectors if isinstance(sectors, list) else ()),
                            dict(vals), group, bool(d.get("enabled", True)), " ".join(str(d.get("doc", "")).split()),
                            path.name, tuple(hours) if hours else None))
    return out


@lru_cache(maxsize=1)
def default_spec() -> Spec:
    """The policy every run uses unless told otherwise (loaded once)."""
    return load_spec()
