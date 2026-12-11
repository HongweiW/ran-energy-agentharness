"""
Actions: one form for everything the harness does to a cell, and the menu an action must be on.

    {"action": "sleep", "cell_id": 3, "lever": "carrier_sleep", "state": "sleep",
     "reason": "tool analysis", "rule_ids": ["cs.awake", "cs.prb_gate"], "source": "harness"}

  lever, state   a lever of policies/energy/levers.yaml and the state the action puts the cell in. carrier_sleep
                 has "sleep" (the sleep_depth stage picks light or deep; the ops log says which) and "awake".
  action         the shorthand the simulators, the logs and the prompts use: sleep = carrier_sleep/sleep,
                 wake = carrier_sleep/awake. A Planner reply may give either form; both read the same.
  rule_ids       the rules of rules.yaml that put the action on the cell's menu: the enter rules for a sleep,
                 the exit or ops rule that asks for a wake, gr.qos_wake for the runner's QoS wakes. Empty for
                 a wake the Planner chose itself. They come from the engine, never from the model.
  source         planner or harness.

A rejected action keeps these fields; its reason says why it was rejected and rejected_by names the rule.

Menu: what each cell may do this step. Menu.screen() rejects in code any action that is not on it
(gr.on_menu): an unknown cell, lever, state or shorthand; an action that changes nothing (sleeping a
sleeping cell); a second action for the same cell and lever; and a sleep outside the SLEEP list
(gr.only_candidates, when the guidance is in the context). Step 5 adds levers, and with them more
options per cell.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

# (lever, state) for each shorthand, and back
SHORTHAND = {"sleep": ("carrier_sleep", "sleep"), "wake": ("carrier_sleep", "awake")}
ACTION_OF = {v: k for k, v in SHORTHAND.items()}
LEVER_STATES = {"carrier_sleep": ("sleep", "awake")}     # the states an action may ask for, per lever
KEYS = ("action", "cell_id", "lever", "state", "reason", "rule_ids", "source")
QOS_WAKE_RULE = "gr.qos_wake"
NOT_A_CANDIDATE = "guidance rule: not in the harness's sleep candidates"


def make(action: str, cell_id: int, reason: str, rule_ids: Iterable[str] = (), source: str = "harness") -> dict:
    """An action from its shorthand ("sleep" or "wake")."""
    lever, state = SHORTHAND[action]
    return {"action": action, "cell_id": cell_id, "lever": lever, "state": state, "reason": reason,
            "rule_ids": list(rule_ids), "source": source}


def as_cell_id(value: Any) -> int | None:
    """A cell id as an int: 3, 3.0 and "3" are cell 3; anything else is no cell id."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def normalize(item: Any, source: str = "planner") -> dict | None:
    """One action of a reply in the form above, or None when it names no cell.

    {"action": "sleep", "cell_id": 3} and {"cell_id": 3, "lever": "carrier_sleep", "state": "sleep"} read
    the same. When lever or state is given they decide; an unknown shorthand or lever is kept as given
    (action "set" for a lever without a shorthand), so that Menu.screen() can reject it with a reason."""
    if not isinstance(item, dict):
        return None
    cell = as_cell_id(item.get("cell_id"))
    if cell is None:
        return None
    lever, state = item.get("lever"), item.get("state")
    if lever is None and state is None:
        action = str(item.get("action", ""))
        lever, state = SHORTHAND.get(action, (None, None))
    else:
        lever, state = str(lever), str(state)
        action = ACTION_OF.get((lever, state), "set")
    return {"action": action, "cell_id": cell, "lever": lever, "state": state,
            "reason": str(item.get("reason") or ""), "rule_ids": [], "source": source}


def shorthand(actions: Iterable[dict]) -> list[dict]:
    """The actions as the prompts show them: action, cell_id and reason (when there is one) only."""
    return [{"action": a["action"], "cell_id": a["cell_id"], **({"reason": a["reason"]} if "reason" in a else {})}
            for a in actions]


def rejected(action: dict, rule_id: str, reason: str) -> dict:
    """A rejected action: the action, the rejection's reason and the rule that rejected it."""
    return {**action, "reason": reason, "rejected_by": rule_id}


@dataclass
class Menu:
    """What each cell may do this step, and the rules behind each option.

    sleeping None: the cells' state is unknown, so no action counts as a no-op.
    sleep_list None: no guidance in the context (the digital-twin baseline), so any awake cell may sleep."""
    cells: frozenset[int]
    sleeping: frozenset[int] | None
    sleep_list: frozenset[int] | None
    enter_rules: tuple[str, ...] = ()
    wake_rules: dict[int, list[str]] = field(default_factory=dict)

    @classmethod
    def build(cls, spec, ctx: dict, cell_ids: Iterable[int], sleeping: Iterable[int] | None,
              qos_wake: Iterable[int] = ()) -> "Menu":
        """The menu from the tool context of agent/context.assemble: its SLEEP list (after the ops
        stages) and the rules asking for each wake (ctx["wake_rules"]); the runner's QoS wakes add
        gr.qos_wake."""
        guided = "sleep_candidates" in ctx
        wake_rules = {c: list(r) for c, r in (ctx.get("wake_rules") or {}).items()}
        for c in qos_wake:
            wake_rules.setdefault(c, []).append(QOS_WAKE_RULE)
        return cls(cells=frozenset(cell_ids),
                   sleeping=None if sleeping is None else frozenset(sleeping),
                   sleep_list=frozenset(ctx.get("sleep_candidates") or []) if guided else None,
                   enter_rules=tuple(r.id for r in spec.enter) if guided else (),
                   wake_rules=wake_rules)

    def rule_ids(self, action: dict) -> list[str]:
        """The rules that put the action on the menu."""
        if action["action"] == "sleep":
            return list(self.enter_rules)
        if action["action"] == "wake":
            return list(self.wake_rules.get(action["cell_id"], []))
        return []

    def why_not(self, action: dict) -> tuple[str, str] | None:
        """(rule id, reason) when the action is not on the menu, else None (duplicates aside)."""
        lever, state, c = action["lever"], action["state"], action["cell_id"]
        if lever is None:
            return "gr.on_menu", f"not on the menu: unknown action {action['action']!r}"
        if lever not in LEVER_STATES:
            return "gr.on_menu", f"not on the menu: no lever {lever!r}"
        if state not in LEVER_STATES[lever]:
            return "gr.on_menu", f"not on the menu: {lever} has no state {state!r}"
        if c not in self.cells:
            return "gr.on_menu", f"not on the menu: no cell {c}"
        if self.sleeping is not None:
            if action["action"] == "sleep" and c in self.sleeping:
                return "gr.on_menu", f"not on the menu: cell {c} is already asleep"
            if action["action"] == "wake" and c not in self.sleeping:
                return "gr.on_menu", f"not on the menu: cell {c} is already awake"
        if action["action"] == "sleep" and self.sleep_list is not None and c not in self.sleep_list:
            return "gr.only_candidates", NOT_A_CANDIDATE
        return None

    def screen(self, actions: Iterable[dict]) -> tuple[list[dict], list[dict]]:
        """(kept, rejected): the actions on the menu, with their rule ids, and the others, rejected.
        A second action for the same cell and lever is rejected; the first one counts."""
        kept, out, seen = [], [], set()
        for a in actions:
            why = self.why_not(a)
            if why is None and (a["cell_id"], a["lever"]) in seen:
                why = ("gr.on_menu", f"not on the menu: a second {a['lever']} action for cell {a['cell_id']}")
            if why:
                out.append(rejected(a, *why))
            else:
                seen.add((a["cell_id"], a["lever"]))
                kept.append({**a, "rule_ids": self.rule_ids(a)})
        return kept, out
