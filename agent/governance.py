"""
Governance (plan step 9, roadmap #7): how much the loop may do on its own, who approved what, and a record no one
can rewrite unnoticed.

    python experiments/full_harness_vtzcycle.py ... --governance policies/governance/approve_stadium.yaml
    python -m agent.governance check FILE           # the config
    python -m agent.governance verify RUN           # the run's audit chain
    python -m agent.governance show RUN [--tail N]  # the audit log, one line per entry

A config (policies/governance/*.yaml):

    name: approve_stadium
    autonomy:
      default: autonomous                 # recommend | approve | autonomous
      scopes:                             # scopes as in agent/intent.py; the first that names a sector wins
        - {scope: {places: [stadium]}, level: approve}
    approval:
      wait_s: 120                         # how long a step waits for the operator; no answer = not approved
      auto: null                          # approve | reject: a simulated operator, for batch studies
      blast_radius:                       # what needs approval even where the level is autonomous
        max_changes_per_step: 6           # sleeps and capacity cuts past this many in one step (0: no limit)
        deep_sleep: true                  # a sleep the ops layer would make deep
        after_quarantine: true            # the first sleep of a cell quarantined earlier in the run

The levels, per sector:
  recommend   nothing is applied there (shadow mode): the actions the loop approved are logged as
              recommended_actions, what it would have done.
  approve     sleeps and capacity cuts wait for an operator's decision on the dashboard (wait_s; no answer
              means no change); wakes and restores go at once, as they only add capacity.
  autonomous  applied within the guardrails, except what the blast radius sends for approval: the sleeps and
              cuts past max_changes_per_step in one step (the first ones go, in the plan's order), a deep
              sleep (not approved, the cell sleeps light), the first sleep of a cell quarantined earlier in
              the run.

Not approved (rejected, or no answer in wait_s): the action is not done, except a deep sleep, which is done light.

Operator overrides (dashboard, operator role; logged with the user and the reason): pin a sector awake (its
sleeps and cuts are refused, a sleeping cell there is woken), pause the loop (nothing applied: recommend for
all), safe mode (no new sleeps or cuts; wakes go). An override that comes in while a step waits for approval
holds at that step.

Files in RUN/governance/:
  operator.jsonl  the operator's events, appended by the dashboard: decisions, pins, pause, safe mode
  pending.json    the approval request a step is waiting on (gone when decided)
  audit.jsonl     the harness's append-only audit log: each entry carries the hash of the one before (sha256
                  over the canonical JSON), so an edited, removed or reordered entry breaks the chain at that
                  point; entries cut off the end are caught against iterations.jsonl, or against the last
                  hash kept elsewhere (verify prints it). Entries: config, operator events, approval requests
                  and decisions, one per step (applied, recommended, refused, hashes, trace id).

Role in the harness: the last gate before the network, after the rules, the Validator and the ops layer have
approved a step's actions. AgentHarness calls Governance.begin_step() (read the operator's new events), gate()
(split the approved actions into applied, recommended and refused) and end_step() (the audit entry) once per
step when a run has --governance; experiments/full_harness_vtzcycle builds it from the config. The dashboard
writes operator events with operator_event() and reads state_of() for its approval panel. Without it every
approved action is applied, as before plan step 9.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import yaml

LEVELS = ("recommend", "approve", "autonomous")
OPERATOR_KINDS = ("decision", "pin", "unpin", "pause", "resume", "safe_mode", "normal")


class GovernanceError(ValueError):
    """A governance config or operator event is not valid; the message lists the problems."""
    pass


@dataclass(frozen=True)
class GovernanceConfig:
    """A checked governance config: the default autonomy level, the per-scope levels (first match wins), how
    long a step waits for approval, the simulated operator (auto) and the blast-radius triggers.
    """
    name: str = "autonomous"
    default: str = "autonomous"
    scopes: tuple = ()                       # ((scope, level), ...)
    wait_s: float = 0.0
    auto: str | None = None                  # approve | reject | None
    max_changes_per_step: int = 0
    deep_sleep: bool = False
    after_quarantine: bool = False

    def to_dict(self) -> dict:
        """The config as logged in run_config.json and the audit log's first entry."""
        d = asdict(self)
        d["scopes"] = [{"scope": sc, "level": lv} for sc, lv in self.scopes]
        return d


def load_governance(path_or_dict) -> GovernanceConfig:
    """Read and check a governance config; GovernanceError lists every problem."""
    from agent.intent import SECTOR_NAME, places
    raw = (yaml.safe_load(Path(path_or_dict).read_text()) if isinstance(path_or_dict, (str, Path))
           else dict(path_or_dict)) or {}
    errors = []
    if set(raw) - {"name", "autonomy", "approval", "doc"}:
        errors.append(f"unknown keys {sorted(set(raw) - {'name', 'autonomy', 'approval', 'doc'})}")
    au, ap = raw.get("autonomy") or {}, raw.get("approval") or {}
    br = ap.get("blast_radius") or {}
    default = au.get("default", "autonomous")
    if default not in LEVELS:
        errors.append(f"autonomy.default {default!r}: one of {list(LEVELS)}")
    scopes = []
    for k, s in enumerate(au.get("scopes") or []):
        sc, lv = (s or {}).get("scope"), (s or {}).get("level")
        if lv not in LEVELS:
            errors.append(f"autonomy.scopes[{k}].level {lv!r}: one of {list(LEVELS)}")
        if sc != "all" and not (isinstance(sc, dict) and sc and not set(sc) - {"sectors", "sites", "places"}):
            errors.append(f"autonomy.scopes[{k}].scope: all, or a mapping of sectors / sites / places")
            continue
        if isinstance(sc, dict):
            bad = [p for p in sc.get("places") or [] if str(p).lower() not in places()]
            bad += [x for x in sc.get("sectors") or [] if not SECTOR_NAME.match(str(x))]
            if bad:
                errors.append(f"autonomy.scopes[{k}]: unknown places or sectors {bad}")
        scopes.append((sc, lv))
    auto = ap.get("auto")
    if auto not in (None, "approve", "reject"):
        errors.append(f"approval.auto {auto!r}: approve, reject or null")
    try:
        wait = float(ap.get("wait_s", 0.0))
        mx = int(br.get("max_changes_per_step", 0))
        if wait < 0 or mx < 0:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("approval.wait_s and blast_radius.max_changes_per_step: numbers ≥ 0")
        wait, mx = 0.0, 0
    if errors:
        raise GovernanceError("\n".join(errors))
    return GovernanceConfig(str(raw.get("name") or "governance"), default, tuple(scopes), wait, auto, mx,
                            bool(br.get("deep_sleep", False)), bool(br.get("after_quarantine", False)))


# ── the audit log ────────────────────────────────────────────────────────────

def _digest(entry: dict) -> str:
    """The SHA-256 of an audit entry's canonical JSON (its fields without the hash itself): what the next
    entry's prev must equal.
    """
    body = {k: entry[k] for k in ("seq", "time", "kind", "actor", "data", "prev")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


class AuditLog:
    """Append-only, hash-chained JSONL (in memory when path is None)."""

    def __init__(self, path: Path | None):
        """Open the chain; a resumed run reads the entries already on disk and continues after them."""
        self.path = path
        self.entries: list[dict] = []
        if path is not None and path.exists():        # a resumed run continues its chain
            self.entries = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    def append(self, kind: str, actor: str, data: dict) -> dict:
        """Add one entry chained to the last one (prev = its hash), append it to audit.jsonl and return it."""
        prev = self.entries[-1]["hash"] if self.entries else "0" * 64
        e = {"seq": len(self.entries), "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
             "kind": kind, "actor": actor, "data": data, "prev": prev}
        e["hash"] = _digest(e)
        self.entries.append(e)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(e, default=str, ensure_ascii=False) + "\n")
        return e


def verify(path: str | Path) -> dict:
    """{"ok", "entries", "first_bad", "why", "last_hash"} for an audit.jsonl (or a run folder holding one).

    The chain shows an edited, removed or reordered entry. Entries cut off the end leave a valid chain, so in a
    run folder the step entries are also counted against iterations.jsonl; for more, keep last_hash elsewhere
    (a ticket, the NOC log) and compare it later."""
    p = Path(path)
    if p.is_dir():
        p = p / "governance" / "audit.jsonl"
    if not p.exists():
        return {"ok": False, "entries": 0, "first_bad": None, "why": f"no audit log at {p}"}
    prev = "0" * 64
    lines = [x for x in p.read_text().splitlines() if x.strip()]
    for i, line in enumerate(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            return {"ok": False, "entries": len(lines), "first_bad": i, "why": "not JSON"}
        if e.get("seq") != i:
            return {"ok": False, "entries": len(lines), "first_bad": i, "why": f"seq {e.get('seq')} at line {i}"}
        if e.get("prev") != prev:
            return {"ok": False, "entries": len(lines), "first_bad": i, "why": "prev does not match the entry before"}
        if _digest(e) != e.get("hash"):
            return {"ok": False, "entries": len(lines), "first_bad": i, "why": "hash does not match the entry"}
        prev = e["hash"]
    rows_file = p.parent.parent / "iterations.jsonl"
    if p.parent.name == "governance" and rows_file.exists():
        steps = sum(1 for line in lines if json.loads(line).get("kind") == "step")
        rows = sum(1 for x in rows_file.read_text().splitlines() if x.strip())
        if steps < rows:
            return {"ok": False, "entries": len(lines), "first_bad": len(lines), "last_hash": prev,
                    "why": f"{rows} steps in iterations.jsonl, {steps} in the audit log: entries cut off the end"}
    return {"ok": True, "entries": len(lines), "first_bad": None, "why": "", "last_hash": prev}


# ── the operator's events (written by the dashboard) ─────────────────────────

def operator_event(run_dir: str | Path, kind: str, user: str, role: str, reason: str = "", **data) -> dict:
    """Append one operator event to RUN/governance/operator.jsonl (the dashboard's writer)."""
    if kind not in OPERATOR_KINDS:
        raise GovernanceError(f"unknown operator event {kind!r}: one of {list(OPERATOR_KINDS)}")
    if kind == "decision" and data.get("decision") not in ("approve", "reject"):
        raise GovernanceError("a decision is approve or reject")
    if kind in ("pin", "unpin") and not data.get("sector"):
        raise GovernanceError(f"{kind} needs a sector")
    e = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "kind": kind, "user": user,
         "role": role, "reason": " ".join(str(reason).split())[:300], **data}
    p = Path(run_dir) / "governance" / "operator.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as f:
        f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return e


def state_of(run_dir: str | Path) -> dict:
    """What the dashboard shows: the pending request, the overrides in force, the audit's tail and check."""
    g = Path(run_dir) / "governance"
    st = {"paused": False, "safe_mode": False, "pinned": []}
    ops = g / "operator.jsonl"
    for line in (ops.read_text().splitlines() if ops.exists() else []):
        if line.strip():
            _fold(st, json.loads(line))
    audit = g / "audit.jsonl"
    tail = [json.loads(x) for x in audit.read_text().splitlines()[-12:]] if audit.exists() else []
    pend = g / "pending.json"
    return {"enabled": g.exists(), "pending": json.loads(pend.read_text()) if pend.exists() else None,
            "overrides": st, "audit_tail": tail, "audit": verify(run_dir) if audit.exists() else None}


def _fold(st: dict, e: dict) -> None:
    """Apply one operator event to the overrides in force (paused, safe mode, pinned sectors)."""
    k = e.get("kind")
    if k == "pause":
        st["paused"] = True
    elif k == "resume":
        st["paused"] = False
    elif k == "safe_mode":
        st["safe_mode"] = True
    elif k == "normal":
        st["safe_mode"] = False
    elif k == "pin" and e.get("sector") not in st["pinned"]:
        st["pinned"] = [*st["pinned"], e["sector"]]
    elif k == "unpin":
        st["pinned"] = [s for s in st["pinned"] if s != e.get("sector")]


# ── the gate ─────────────────────────────────────────────────────────────────

@dataclass
class GateResult:
    """What gate() decided for one step: the actions to apply, the ones only recommended (not applied), the
    ones refused with their rule id and reason, and info for the log (levels, approval outcome).
    """
    apply: list[dict]
    recommended: list[dict] = field(default_factory=list)
    refused: list[tuple[dict, str, str]] = field(default_factory=list)    # (action, rule id, reason)
    info: dict = field(default_factory=dict)


def _risky(a: dict) -> bool:
    """True for an action that removes capacity (a sleep or a capacity cut): only these need approval or are
    stopped by safe mode and pins.
    """
    return a["action"] == "sleep" or (a["action"] == "set" and bool(a.get("reduce")))


class Governance:
    """One run's governance: the config, the operator's events, approvals and the audit log."""

    def __init__(self, cfg: GovernanceConfig, run_dir: str | Path | None = None, poll_s: float = 0.2):
        """Set up one run's governance: open the audit log under RUN/governance/, clear a stale pending
        request, and log the config as the chain's first entry.
        """
        self.cfg = cfg
        self.dir = Path(run_dir) / "governance" if run_dir is not None else None
        self.audit = AuditLog(self.dir / "audit.jsonl" if self.dir else None)
        self.state = {"paused": False, "safe_mode": False, "pinned": []}
        self._offset = 0                         # operator.jsonl lines already read
        self._decisions: dict[str, dict] = {}    # request id -> the operator's decision event
        self._quarantined: set[int] = set()      # cells quarantined at some point of the run
        self.poll_s = poll_s
        if self.dir is not None:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / "pending.json").unlink(missing_ok=True)
        if not self.audit.entries:
            self.audit.append("config", "harness", {"governance": cfg.to_dict()})

    # levels
    def level(self, sector: str | None) -> str:
        """The autonomy level of a sector: the first scope that names it, else the default."""
        from agent.intent import sectors_of
        for sc, lv in self.cfg.scopes:
            if sc == "all" or (sector is not None and sector in sectors_of(sc, [sector])):
                return lv
        return self.cfg.default

    # the operator's events
    def _read_operator(self) -> list[dict]:
        """Read the operator events appended since the last read: decisions are kept by request id, the rest
        change the overrides; each is copied into the audit log.
        """
        if self.dir is None:
            return []
        p = self.dir / "operator.jsonl"
        if not p.exists():
            return []
        lines = p.read_text().splitlines()
        new = [json.loads(x) for x in lines[self._offset:] if x.strip()]
        self._offset = len(lines)
        for e in new:
            if e.get("kind") == "decision":
                self._decisions[str(e.get("request"))] = e
            else:
                _fold(self.state, e)
            self.audit.append(f"operator.{e.get('kind')}", str(e.get("user", "?")),
                              {k: v for k, v in e.items() if k not in ("user",)})
        return new

    def begin_step(self, step: int, ops=None) -> None:
        """Start of a step: take in the operator's new events and remember the cells the ops layer has
        quarantined (for the after_quarantine trigger).
        """
        self._read_operator()
        if ops is not None:
            self._quarantined |= set(getattr(ops, "quarantine", {}) or {})

    # approvals
    def _await(self, req: dict) -> dict | None:
        """Wait for the operator's decision on a request: at once from approval.auto, else by writing
        pending.json and polling operator.jsonl until wait_s runs out. None means no decision.
        """
        if self.cfg.auto:
            e = {"kind": "decision", "request": req["id"], "decision": self.cfg.auto, "user": "auto",
                 "role": "simulated", "reason": "approval.auto in the governance config"}
            self.audit.append("operator.decision", "auto", e)
            return e
        if self.dir is None or self.cfg.wait_s <= 0:
            return None
        (self.dir / "pending.json").write_text(json.dumps(req, indent=1))
        deadline = time.monotonic() + self.cfg.wait_s
        try:
            while time.monotonic() < deadline:
                self._read_operator()
                if req["id"] in self._decisions:
                    return self._decisions[req["id"]]
                time.sleep(self.poll_s)
            self._read_operator()
            return self._decisions.get(req["id"])
        finally:
            (self.dir / "pending.json").unlink(missing_ok=True)

    def gate(self, step: int, timestamp, approved: list[dict], names: dict[int, str],
             sleeping: list[int], ops=None, make_wake=None) -> GateResult:
        """Split the step's approved actions into applied, recommended (not applied) and refused.
        make_wake(cell, reason): the harness's wake action, for a pinned sector's sleeping cell."""
        res = GateResult(apply=[])
        sector = lambda c: names.get(c)                                         # noqa: E731
        pinned = set(self.state["pinned"])
        # a pinned sector's sleeping cell is woken (unless paused or in a recommend scope)
        woken = {a["cell_id"] for a in approved if a["action"] == "wake"}
        extra = [make_wake(c, f"operator pin: {sector(c)} kept on air") for c in sorted(sleeping)
                 if sector(c) in pinned and c not in woken] if make_wake else []
        need: list[tuple[dict, str]] = []
        for a in [*approved, *extra]:
            c, lv = a["cell_id"], self.level(sector(a["cell_id"]))
            if self.state["paused"] or lv == "recommend":
                res.recommended.append({**a, "why": "loop paused by the operator" if self.state["paused"]
                                        else f"{sector(c)}: autonomy level recommend"})
            elif not _risky(a):
                res.apply.append(a)
            elif self.state["safe_mode"]:
                res.refused.append((a, "gov.safe_mode", "safe mode set by the operator: no new sleeps or cuts"))
            elif sector(c) in pinned:
                res.refused.append((a, "gov.pinned", f"operator pin: {sector(c)} stays on air"))
            elif lv == "approve":
                need.append((a, f"{sector(c)}: autonomy level approve"))
            elif a["action"] == "sleep" and self.cfg.deep_sleep and ops is not None and ops.shaped \
                    and ops.shaped.depth.get(c) == "deep":
                need.append((a, "blast radius: deep sleep"))
            elif a["action"] == "sleep" and self.cfg.after_quarantine and c in self._quarantined:
                need.append((a, "blast radius: first sleep after a quarantine"))
            else:
                res.apply.append(a)
        risky_now = [a for a in res.apply if _risky(a)]
        mx = self.cfg.max_changes_per_step
        if mx and len(risky_now) > mx:          # the first mx go, in the plan's order; the rest need approval
            over = risky_now[mx:]
            why = f"blast radius: change {mx + 1}+ of {len(risky_now)} in one step (more than {mx})"
            need += [(a, why) for a in over]
            res.apply = [a for a in res.apply if not any(a is o for o in over)]
        if need:
            req = {"id": f"s{step}-{uuid.uuid4().hex[:8]}", "step": step, "timestamp": str(timestamp),
                   "expires_in_s": self.cfg.wait_s,
                   "actions": [{**{k: a.get(k) for k in ("action", "cell_id", "lever", "state", "reason")},
                                "sector": sector(a["cell_id"]), "why_approval": why} for a, why in need]}
            self.audit.append("approval.requested", "harness", req)
            d = self._await(req)
            outcome = "timeout" if d is None else d["decision"]
            self.audit.append("approval.decided", str((d or {}).get("user", "-")),
                              {"request": req["id"], "outcome": outcome, "reason": (d or {}).get("reason", "")})
            for a, why in need:
                if outcome == "approve":
                    res.apply.append({**a, "approved_by": d.get("user")})
                elif why == "blast radius: deep sleep":         # without approval the cell sleeps light
                    ops.shaped.depth[a["cell_id"]] = "light"
                    res.apply.append({**a, "reason": f"{a.get('reason', '')} [light: deep sleep not approved]"})
                    res.info["deep_to_light"] = res.info.get("deep_to_light", 0) + 1
                else:
                    rule = "gov.approval_rejected" if outcome == "reject" else "gov.approval_timeout"
                    text = (f"{why}: rejected by {d.get('user')}" + (f" ({d.get('reason')})" if d.get("reason") else "")
                            if outcome == "reject" else f"{why}: no decision in {self.cfg.wait_s:g} s, no change")
                    res.refused.append((a, rule, text))
            res.info["approval"] = {"request": req["id"], "actions": len(need), "outcome": outcome,
                                    **({"by": d.get("user")} if d else {})}
            self._late_overrides(res, sector)
        for a in res.apply:
            if a["action"] == "sleep":
                self._quarantined.discard(a["cell_id"])
        res.info.update({"levels": sorted({self.level(sector(a["cell_id"])) for a in [*approved, *extra]}),
                         **{k: v for k, v in self.state.items() if v}})
        return res

    def _late_overrides(self, res: GateResult, sector) -> None:
        """A pause, safe mode or pin that came in while the step waited for approval holds for this step too:
        an operator who pins a sector during the wait expects it to stay on air now, not a step later."""
        keep = []
        for a in res.apply:
            c = a["cell_id"]
            if self.state["paused"]:
                res.recommended.append({**a, "why": "loop paused by the operator"})
            elif _risky(a) and self.state["safe_mode"]:
                res.refused.append((a, "gov.safe_mode", "safe mode set by the operator: no new sleeps or cuts"))
            elif _risky(a) and sector(c) in self.state["pinned"]:
                res.refused.append((a, "gov.pinned", f"operator pin: {sector(c)} stays on air"))
            else:
                keep.append(a)
        res.apply = keep

    def end_step(self, row: dict) -> None:
        """The step's audit entry: what was applied, recommended and refused, and the hashes it ran under."""
        def brief(acts):
            """Actions reduced to action, cell and lever state for the audit entry."""
            return [{k: a.get(k) for k in ("action", "cell_id", "lever", "state") if a.get(k) is not None}
                    for a in acts]
        self.audit.append("step", "harness", {
            "step": row.get("iteration"), "timestamp": str(row.get("timestamp")),
            "applied": brief(row.get("approved_actions") or []),
            "recommended": brief(row.get("recommended_actions") or []),
            "refused": [{"action": a.get("action"), "cell_id": a.get("cell_id"), "rule": a.get("rejected_by")}
                        for a in row.get("rejected_actions") or [] if str(a.get("rejected_by", "")).startswith("gov.")],
            "governance": row.get("governance") or {},
            "policy_hash": row.get("policy_hash"), "prompt_hash": row.get("prompt_hash"),
            "trace_id": (row.get("trace") or {}).get("trace_id")})


def main(argv: list[str] | None = None) -> int:
    """CLI: check a config, verify a run's audit chain (exit 1 when broken), or show its last entries."""
    ap = argparse.ArgumentParser(prog="python -m agent.governance", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").add_argument("file")
    sub.add_parser("verify").add_argument("run")
    sh = sub.add_parser("show")
    sh.add_argument("run")
    sh.add_argument("--tail", type=int, default=30)
    a = ap.parse_args(argv)
    if a.cmd == "check":
        try:
            cfg = load_governance(a.file)
        except GovernanceError as e:
            print("REJECTED:\n  " + "\n  ".join(str(e).splitlines()))
            return 1
        print(json.dumps(cfg.to_dict(), indent=1))
        return 0
    if a.cmd == "verify":
        v = verify(a.run)
        print(f"{'OK' if v['ok'] else 'BROKEN'}: {v['entries']} entries"
              + ("" if v["ok"] else f"; first bad entry {v['first_bad']}: {v['why']}")
              + (f"; last hash {v['last_hash']}" if v.get("last_hash") else ""))
        return 0 if v["ok"] else 1
    p = Path(a.run) / "governance" / "audit.jsonl"
    for line in p.read_text().splitlines()[-a.tail:]:
        e = json.loads(line)
        d = e["data"]
        what = (f"step {d.get('step')}: applied {len(d.get('applied', []))}, recommended "
                f"{len(d.get('recommended', []))}, refused {len(d.get('refused', []))}" if e["kind"] == "step"
                else json.dumps(d, ensure_ascii=False)[:160])
        print(f"{e['seq']:5d} {e['time'][11:19]} {e['kind']:20s} {e['actor']:10s} {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
