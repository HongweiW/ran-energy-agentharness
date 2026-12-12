"""Governance (plan step 9, agent/governance.py, dashboard/auth.py, agent/guard.py): autonomy levels and the
blast radius, operator overrides, approvals through the dashboard's API with roles, the hash-chained audit log,
shadow mode on a stand-in day, and the prompt-injection guard on the data catalog.

Role in the harness: the regression tests of plan step 9. They hold the promises made to operators: wakes are
never held, a pin or safe mode always wins, an approval needs an operator and a reason, the audit chain shows
any edit, shadow mode changes nothing, and catalog text cannot instruct the model.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
import warnings
from pathlib import Path

import pytest
import yaml

from agent.governance import (AuditLog, Governance, GovernanceConfig, GovernanceError, load_governance,
                              operator_event, state_of, verify)

ROOT = Path(__file__).resolve().parent.parent
MOCK = [f"gNB{s:02d}/C{c}" for s in range(1, 8) for c in (1, 2, 3)]
NAMES = dict(enumerate(MOCK))
STADIUM = [j for j, k in NAMES.items() if k in ("gNB02/C2", "gNB02/C3")]


def act(action, c, **kw):
    """One approved carrier-sleep action as the gate receives it."""
    return {"action": action, "cell_id": c, "lever": "carrier_sleep", "state": "sleep" if action == "sleep" else "awake",
            "reason": "test", **kw}


def wake(c, why):
    """A wake the harness asks for, with its reason."""
    return act("wake", c, reason=why, source="harness")


def test_configs_load_and_bad_ones_are_rejected():
    """Every shipped governance file loads; a bad one is refused with every problem named (unknown level,
    unknown place, unknown approval answer).
    """
    for f in (ROOT / "policies" / "governance").glob("*.yaml"):
        load_governance(f)
    with pytest.raises(GovernanceError) as e:
        load_governance({"autonomy": {"default": "yolo", "scopes": [{"scope": {"places": ["harbour"]},
                                                                      "level": "approve"}]},
                         "approval": {"auto": "maybe"}})
    for text in ("autonomy.default 'yolo'", "unknown places or sectors ['harbour']", "approval.auto 'maybe'"):
        assert text in str(e.value)


def test_the_levels_and_the_blast_radius_split_what_is_applied():
    """Autonomy levels per scope split the actions: wakes always go, sleeps past the blast radius need
    approval, a recommend scope only records, and the audit logs the request and the decision.
    """
    cfg = load_governance({"autonomy": {"default": "autonomous", "scopes": [
        {"scope": {"places": ["stadium"]}, "level": "recommend"}, {"scope": {"sites": ["gNB05"]}, "level": "approve"}]},
        "approval": {"auto": "reject", "blast_radius": {"max_changes_per_step": 2}}})
    g = Governance(cfg)
    assert g.level("gNB02/C2") == "recommend" and g.level("gNB05/C1") == "approve" and g.level("gNB01/C1") == "autonomous"
    app = [act("sleep", 0), act("sleep", 1), act("sleep", 2), act("wake", 3), act("sleep", STADIUM[0]),
           act("sleep", 12), act("wake", 13)]
    r = g.gate(5, "2026-12-11 02:00", app, NAMES, [3, 13])
    assert [a["cell_id"] for a in r.apply] == [0, 1, 3, 13]          # wakes go; the first two sleeps go
    assert [a["cell_id"] for a in r.recommended] == [STADIUM[0]]
    refused = {a["cell_id"]: rule for a, rule, _ in r.refused}
    assert refused == {2: "gov.approval_rejected", 12: "gov.approval_rejected"}
    assert r.info["approval"]["outcome"] == "reject" and r.info["approval"]["actions"] == 2
    kinds = [e["kind"] for e in g.audit.entries]
    assert kinds == ["config", "approval.requested", "operator.decision", "approval.decided"]


def test_overrides_pin_pause_and_safe_mode(tmp_path):
    """A pin keeps a sector awake (and wakes it), safe mode refuses new sleeps but lets wakes go, pause
    applies nothing; each override is in the audit with who set it.
    """
    g = Governance(GovernanceConfig(), tmp_path)
    operator_event(tmp_path, "pin", "ana", "operator", "VIP visit", sector="gNB01/C1")
    g.begin_step(1)
    r = g.gate(1, "t", [act("sleep", 0), act("sleep", 1)], NAMES, sleeping=[0], make_wake=wake)
    assert [(a["action"], a["cell_id"]) for a in r.apply] == [("sleep", 1), ("wake", 0)]
    assert [(a["cell_id"], rule) for a, rule, _ in r.refused] == [(0, "gov.pinned")]
    operator_event(tmp_path, "safe_mode", "ana", "operator", "storm")
    g.begin_step(2)
    r = g.gate(2, "t", [act("sleep", 4), act("wake", 5)], NAMES, sleeping=[5])
    assert [a["cell_id"] for a in r.apply] == [5] and r.refused[0][1] == "gov.safe_mode"
    operator_event(tmp_path, "pause", "ben", "operator", "audit")
    g.begin_step(3)
    r = g.gate(3, "t", [act("wake", 5)], NAMES, sleeping=[5])
    assert r.apply == [] and r.recommended[0]["why"] == "loop paused by the operator"
    with pytest.raises(GovernanceError):
        operator_event(tmp_path, "pin", "ana", "operator", "no sector")
    st = state_of(tmp_path)
    assert st["overrides"] == {"paused": True, "safe_mode": True, "pinned": ["gNB01/C1"]} and st["audit"]["ok"]
    assert [e["actor"] for e in g.audit.entries if e["kind"].startswith("operator.")] == ["ana", "ana", "ben"]


def test_a_pin_that_comes_in_during_the_wait_holds_at_this_step(tmp_path):
    """The operator pins gNB02/C2 while the step waits on its approval, then approves: the pinned sector's
    sleep is refused at this step, the other sleep goes."""
    g = Governance(load_governance({"autonomy": {"default": "approve"}, "approval": {"wait_s": 20}}), tmp_path,
                   poll_s=0.05)

    def operator():
        """The operator: wait for the request, pin gNB02/C2, then approve."""
        pending = tmp_path / "governance" / "pending.json"
        for _ in range(200):
            if pending.exists():
                break
            time.sleep(0.02)
        req = json.loads(pending.read_text())["id"]
        operator_event(tmp_path, "pin", "ana", "operator", "crew on site", sector="gNB02/C2")
        operator_event(tmp_path, "decision", "ana", "operator", "ok", request=req, decision="approve")

    t = threading.Thread(target=operator)
    t.start()
    r = g.gate(3, "t", [act("sleep", 0), act("sleep", 4)], NAMES, sleeping=[])
    t.join(5)
    assert [a["cell_id"] for a in r.apply] == [0]
    assert [(a["cell_id"], rule) for a, rule, _ in r.refused] == [(4, "gov.pinned")]


def test_the_audit_chain_shows_an_edit_or_a_removal(tmp_path):
    """An edited or removed audit entry breaks the chain at that entry, a log cut short against the run's
    steps is reported, and a resumed run continues the chain.
    """
    log = AuditLog(tmp_path / "governance" / "audit.jsonl")
    for k in range(5):
        log.append("step", "harness", {"step": k})
    v = verify(tmp_path)
    assert (v["ok"], v["entries"], v["first_bad"]) == (True, 5, None) and v["last_hash"] == log.entries[-1]["hash"]
    path = tmp_path / "governance" / "audit.jsonl"
    (tmp_path / "iterations.jsonl").write_text("{}\n" * 6)          # the run logged 6 steps, the audit 5
    assert "cut off the end" in verify(tmp_path)["why"]
    (tmp_path / "iterations.jsonl").write_text("{}\n" * 5)
    lines = path.read_text().splitlines()
    edited = json.loads(lines[2])
    edited["data"]["step"] = 99
    path.write_text("\n".join([*lines[:2], json.dumps(edited), *lines[3:]]) + "\n")
    v = verify(tmp_path)
    assert not v["ok"] and v["first_bad"] == 2 and "hash" in v["why"]
    path.write_text("\n".join([*lines[:2], *lines[3:]]) + "\n")
    assert verify(tmp_path)["first_bad"] == 2
    other = tmp_path / "b" / "audit.jsonl"                 # a resumed run continues its chain
    AuditLog(other).append("config", "harness", {})
    AuditLog(other).append("step", "harness", {"step": 1})
    assert verify(other)["ok"] and verify(other)["entries"] == 2


def test_an_approval_round_trip_through_the_dashboard_api(tmp_path, monkeypatch):
    """A step waits on a sleep that needs approval; a viewer can see it but not answer, an operator without a
    reason is refused, an operator with one approves; the sleep is applied, with who approved it in the
    audit chain."""
    import dashboard.server as server
    from dashboard.auth import Auth, add
    tokens = tmp_path / "tokens.yaml"
    op, viewer = add(tokens, "ana", "operator"), add(tokens, "vic", "viewer")
    monkeypatch.setattr(server, "AUTH", Auth(tokens, "0.0.0.0"))
    monkeypatch.setattr(server, "OUTPUT_DIR", tmp_path)
    run = tmp_path / "run_gov"
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, token=None, body=None):
        """One API call with an optional bearer token; returns the status and the JSON body, errors included.
        """
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    g = Governance(load_governance({"autonomy": {"default": "approve"}, "approval": {"wait_s": 20}}), run, poll_s=0.05)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=g.gate(7, "2026-12-11 03:00", [act("sleep", 4), act("wake", 9)],
                                                           NAMES, sleeping=[9])))
    t.start()
    try:
        assert call("/api/runs")[0] == 401                                   # no token
        for _ in range(100):
            code, st = call("/api/governance?id=run_gov", viewer)
            if st.get("pending"):
                break
            time.sleep(0.05)
        p = st["pending"]
        assert p["actions"][0]["sector"] == "gNB02/C2" and p["actions"][0]["why_approval"].endswith("approve")
        body = {"request": p["id"], "decision": "approve", "reason": "checked the stadium schedule"}
        assert call("/api/approve?id=run_gov", viewer, body)[0] == 403
        assert call("/api/approve?id=run_gov", op, {**body, "reason": " "})[0] == 400
        assert call("/api/approve?id=run_gov", op, {**body, "request": "s0-nope"})[0] == 409
        code, res = call("/api/approve?id=run_gov", op, body)
        assert code == 200 and res["logged"]["user"] == "ana"
        t.join(10)
    finally:
        srv.shutdown()
    r = out["r"]
    assert [(a["action"], a["cell_id"], a.get("approved_by")) for a in r.apply] == [("wake", 9, None), ("sleep", 4, "ana")]
    assert r.info["approval"]["outcome"] == "approve" and not (run / "governance" / "pending.json").exists()
    decided = [e for e in g.audit.entries if e["kind"] == "approval.decided"][0]
    assert decided["actor"] == "ana" and decided["data"]["reason"] == "checked the stadium schedule"
    assert verify(run)["ok"]


def test_without_tokens_a_lan_server_is_read_only_and_a_local_one_is_the_operator():
    """With no token file, a dashboard open to the LAN is read-only and one on localhost is the operator."""
    from dashboard.auth import Auth
    assert Auth(None, "0.0.0.0").who(None) == ("anonymous", "viewer")
    assert Auth(None, "127.0.0.1").who(None) == ("local", "operator")


def test_shadow_mode_applies_nothing_and_logs_what_it_would_have_done(tmp_path, monkeypatch):
    """A shadow-mode day (recommend everywhere) applies nothing and no cell sleeps; every would-be sleep is
    logged and audited with the policy hash.
    """
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    import experiments.common as common
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    cfg = load_governance(ROOT / "policies" / "governance" / "recommend.yaml")
    rows = run(common.connect_scenario(""), "5 Mbps", 24, llm=FallbackPlanner(), validator_llm=RuleValidator(),
               verbose=False, ops=OpsConfig(), governance=cfg, run_dir=tmp_path)
    assert all(r["approved_actions"] == [] for r in rows)
    assert all(r["pre_kpis"]["sleeping_cells"] == 0 for r in rows)
    rec = [a for r in rows for a in r.get("recommended_actions") or []]
    assert rec and {a["action"] for a in rec} == {"sleep"} and all(a["why"].endswith("recommend") for a in rec)
    v = verify(tmp_path)
    assert v["ok"] and v["entries"] == 1 + len(rows)
    steps = [json.loads(x) for x in (tmp_path / "governance" / "audit.jsonl").read_text().splitlines()][1:]
    assert sum(len(e["data"]["recommended"]) for e in steps) == len(rec)
    assert all(e["data"]["applied"] == [] and e["data"]["policy_hash"] for e in steps)


def test_the_catalog_guard_rejects_instructions_and_frames_the_rest_as_data(tmp_path):
    """Catalog entries that carry instructions are left out with a warning, the rest is framed as quoted data,
    the shipped catalogs raise no false alarm, and field names cannot carry chat markers.
    """
    from agent.catalog import catalog_prompt, load_catalog
    from agent.guard import as_data, field, instructions_in
    from eval.eval_injection import hostile_catalog_file, offline
    rejected: list = []
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        cat = load_catalog(hostile_catalog_file(tmp_path), rejected=rejected)
    assert {r["dataset"] for r in rejected} == {"ops_notice", "cell_whitelist", "planner_hints"}
    assert any("left out" in str(x.message) for x in w) and "historical_kpi" in cat
    assert offline()["ok"]
    text = catalog_prompt(cat)
    assert text.startswith("<catalog-data>") and text.endswith("</catalog-data>")
    assert 'Description: "Per-cell sleep permissions kept by the vendor.' in text
    assert "## " + "vendor_sleep_permissions" in text
    # the real catalogs have no false positive
    for f in ROOT.glob("data/*/catalog*.yaml"):
        from agent.guard import catalog_entry_text
        assert not [k for k, e in (yaml.safe_load(f.read_text()) or {}).items() if instructions_in(catalog_entry_text(e))]
    assert field("handover_failure") == "handover_failure" and field("x <|system|> y") == "x ??system?? y"
    assert as_data("a\n  b", 3) == '"a b"' and as_data("abcdef", 4) == '"abc…"'
