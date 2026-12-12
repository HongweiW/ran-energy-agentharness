"""
Conditions and says: the small expression language of policies/energy/rules.yaml.

    n1.prb < prb_gate
    net.throughput_mbps < net.intent_mbps * $throughput_headroom
    $prb_sleep_threshold_peak if net.peak_pricing else $prb_sleep_threshold

Three kinds of name:
  scope.name   an input (inputs.yaml): cell.*, n1.*, n12.*, net.*
  $name        a parameter (parameters.yaml)
  name         a derived value (rules.yaml `derived`)
Operators: < <= > >= == !=, and or not, + - * /, in / not in, a if c else b;
constants: numbers, 'strings', true/false (or True/False), lists.

The text is parsed with Python's ast module and walked here, node by node,
against a whitelist: nothing is passed to eval(), and a name or operator
outside the list is refused when the policy loads. Evaluation is lazy, as in
Python: `a and b` does not read b when a is false. Reading an input that is
unavailable (its tool is off) raises Unavailable; the rule then does not
fire (agent/energy_policy/rules.py).

A say is text with {expr} or {expr:format} fields (Python format specs),
rendered with the same names: "N1_PRB < {prb_gate:.0f}%".

Role in the harness: the reason the policy can live in YAML without becoming code. spec.py compiles every
condition and say of rules.yaml here when the policy loads, so a bad rule is refused before a run starts;
rules.py evaluates them each step against the step's State (state.py), and the rendered says become the
reasons the Planner, the Validator and the NOC read.
"""
from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass
from typing import Any, Callable

_PARAM = re.compile(r"\$([A-Za-z_]\w*)")
_P = "__param__"
_CONST = {"true": True, "false": False, "True": True, "False": False, "None": None, "null": None}

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
        ast.Eq: operator.eq, ast.NotEq: operator.ne,
        ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
_UNARY = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}


class Unavailable(Exception):
    """An input the expression needs has no value at this step (its source is off)."""


class ExprError(ValueError):
    """The text is not a valid condition."""


@dataclass(frozen=True)
class Expr:
    """One parsed condition, with every name it can read."""
    text: str
    tree: ast.AST
    inputs: frozenset[str]
    params: frozenset[str]
    derived: frozenset[str]

    def eval(self, env: "Env") -> Any:
        """The condition's value with the names resolved through env (may raise Unavailable)."""
        return _eval(self.tree, env)


@dataclass
class Env:
    """What names resolve to. input(name) raises Unavailable when the input has no value."""
    input: Callable[[str], Any]
    param: Callable[[str], Any]
    derived: Callable[[str], Any]


def compile_expr(text: str) -> Expr:
    """Parse and whitelist one condition. Raises ExprError."""
    if not isinstance(text, str) or not text.strip():
        raise ExprError(f"empty condition: {text!r}")
    src = _PARAM.sub(lambda m: _P + m.group(1), text.strip())
    try:
        tree = ast.parse(src, mode="eval").body
    except SyntaxError as e:
        raise ExprError(f"cannot read {text!r}: {e.msg}") from None
    inputs, params, derived = set(), set(), set()
    _check(tree, text, inputs, params, derived)
    return Expr(text, tree, frozenset(inputs), frozenset(params), frozenset(derived))


def _check(node: ast.AST, text: str, inputs: set, params: set, derived: set) -> None:
    """Walk a parsed condition and refuse any node outside the whitelist (ExprError), collecting the inputs,
    parameters and derived names it reads into the three sets.
    """
    def bad(what: str):
        """Refuse the condition, naming what is not allowed."""
        raise ExprError(f"{text!r}: {what} is not allowed")

    if isinstance(node, ast.BoolOp):
        for v in node.values:
            _check(v, text, inputs, params, derived)
    elif isinstance(node, ast.UnaryOp):
        if type(node.op) not in _UNARY:
            bad(type(node.op).__name__)
        _check(node.operand, text, inputs, params, derived)
    elif isinstance(node, ast.BinOp):
        if type(node.op) not in _BIN:
            bad(f"operator {type(node.op).__name__}")
        _check(node.left, text, inputs, params, derived)
        _check(node.right, text, inputs, params, derived)
    elif isinstance(node, ast.Compare):
        for op in node.ops:
            if type(op) not in _CMP:
                bad(f"comparison {type(op).__name__}")
        for v in [node.left, *node.comparators]:
            _check(v, text, inputs, params, derived)
    elif isinstance(node, ast.IfExp):
        for v in (node.test, node.body, node.orelse):
            _check(v, text, inputs, params, derived)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for v in node.elts:
            _check(v, text, inputs, params, derived)
    elif isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float, str, bool, type(None))):
            bad(f"constant {node.value!r}")
    elif isinstance(node, ast.Attribute):
        if not isinstance(node.value, ast.Name) or node.value.id.startswith(_P):
            bad("a dotted name other than scope.name")
        inputs.add(f"{node.value.id}.{node.attr}")
    elif isinstance(node, ast.Name):
        if node.id.startswith(_P):
            params.add(node.id[len(_P):])
        elif node.id not in _CONST:
            derived.add(node.id)
    else:
        bad(type(node).__name__)


def _eval(node: ast.AST, env: Env) -> Any:
    """Evaluate a whitelisted node against env, with Python's semantics: and/or short-circuit and return the
    deciding operand, chained comparisons stop at the first false one.
    """
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            out: Any = True
            for v in node.values:
                out = _eval(v, env)
                if not out:
                    return out
            return out
        out = False
        for v in node.values:
            out = _eval(v, env)
            if out:
                return out
        return out
    if isinstance(node, ast.UnaryOp):
        return _UNARY[type(node.op)](_eval(node.operand, env))
    if isinstance(node, ast.BinOp):
        return _BIN[type(node.op)](_eval(node.left, env), _eval(node.right, env))
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op, right_node in zip(node.ops, node.comparators):
            right = _eval(right_node, env)
            if not _CMP[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body, env) if _eval(node.test, env) else _eval(node.orelse, env)
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval(v, env) for v in node.elts]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Attribute):
        return env.input(f"{node.value.id}.{node.attr}")
    if isinstance(node, ast.Name):
        if node.id.startswith(_P):
            return env.param(node.id[len(_P):])
        if node.id in _CONST:
            return _CONST[node.id]
        return env.derived(node.id)
    raise ExprError(f"cannot evaluate {type(node).__name__}")   # _check refuses these first


# ── says: text with {expr} / {expr:format} fields ─────────────────────────────
_FIELD = re.compile(r"\{([^{}]+)\}")
_SPEC = re.compile(r"^[<>^=]?[+\- ]?#?0?\d*(?:\.\d+)?[a-zA-Z%]?$")


@dataclass(frozen=True)
class Say:
    """A say with its fields parsed: a list of literal text and (Expr, format spec) parts."""
    text: str
    parts: tuple
    exprs: tuple

    def render(self, env: Env) -> str:
        """The say's text with each field evaluated and formatted (may raise Unavailable)."""
        out = []
        for p in self.parts:
            if isinstance(p, str):
                out.append(p)
            else:
                expr, spec = p
                out.append(format(expr.eval(env), spec))
        return "".join(out)


def compile_say(text: str) -> Say:
    """Parse a say's {expr[:format]} fields. Raises ExprError."""
    parts: list = []
    exprs: list[Expr] = []
    pos = 0
    for m in _FIELD.finditer(text):
        parts.append(text[pos:m.start()])
        body, spec = m.group(1), ""
        if ":" in body:
            head, tail = body.rsplit(":", 1)
            if _SPEC.match(tail.strip()):
                body, spec = head, tail.strip()
        expr = compile_expr(body)
        exprs.append(expr)
        parts.append((expr, spec))
        pos = m.end()
    parts.append(text[pos:])
    return Say(text, tuple(p for p in parts if p != ""), tuple(exprs))
