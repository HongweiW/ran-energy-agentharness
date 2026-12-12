"""Observability (plan step 13): nested spans, OTLP export, the dashboard's trace, metrics and drift alerts.

Role in the harness: the regression tests of plan step 13: nested spans, the OTLP body and its round trip
through a collector, token counts, the dashboard's trace link, and the drift metrics and alerts.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent import otlp
from agent.llm_call import _tokens
from agent.trace import span, step_trace
from eval.drift import alerts, run_metrics

ROOT = Path(__file__).resolve().parent.parent


def test_spans_nest_with_ids_parents_and_start_offsets():
    """Spans get ids in start order, a parent when nested and a start offset, so a collector and the dashboard
    can draw the tree.
    """
    with step_trace(1) as tr:
        with span("planner"):
            with span("llm.planner.actions", model="m"):
                pass
        with span("sim1"):
            pass
    by = {s["name"]: s for s in tr.as_dict()["spans"]}
    assert (by["planner"]["id"], by["llm.planner.actions"]["parent"], by["sim1"]["id"]) == (1, 1, 3)
    assert "parent" not in by["planner"] and "parent" not in by["sim1"]
    assert by["sim1"]["at"] >= by["planner"]["at"] and tr.as_dict()["start_ns"] > 0


def test_a_step_trace_becomes_an_otlp_tree_under_the_logs_trace_id():
    """The OTLP body keeps the log's trace id, nests the spans under a root "step N" span, marks a failed LLM
    call as an error, and lays an older log's spans end to end.
    """
    trace = {"trace_id": "649793e6a7b9418d", "step": 3, "start_ns": 10**18, "ms": 20.0, "spans": [
        {"name": "llm.planner.actions", "id": 2, "parent": 1, "at": 1.0, "ms": 5.0, "status": "timeout", "attempts": 2},
        {"name": "planner", "id": 1, "at": 0.5, "ms": 6.0}]}
    body = otlp.to_otlp(trace, {"run": "r1", "approved": 3}, {"service.name": "t"})
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    root, llm, planner = spans
    assert root["traceId"] == "0" * 16 + "649793e6a7b9418d" and root["name"] == "step 3"
    assert planner["parentSpanId"] == root["spanId"] and llm["parentSpanId"] == planner["spanId"]
    assert llm["status"]["code"] == 2 and llm["kind"] == 3 and planner["status"]["code"] == 0
    assert int(llm["startTimeUnixNano"]) == 10**18 + 1_000_000 and int(llm["endTimeUnixNano"]) == 10**18 + 6_000_000
    assert {"key": "approved", "value": {"intValue": "3"}} in root["attributes"]
    old = otlp.to_otlp({"trace_id": "ab", "step": 1, "spans": [{"name": "a", "ms": 2.0}, {"name": "b", "ms": 3.0}]})
    a, b = old["resourceSpans"][0]["scopeSpans"][0]["spans"][1:]
    assert a["endTimeUnixNano"] == b["startTimeUnixNano"]                     # an older log: end to end


def test_token_counts_come_from_either_usage_field():
    """Token counts are read from either LangChain usage field, and are absent when the endpoint reports none.
    """
    assert _tokens(SimpleNamespace(usage_metadata={"input_tokens": 10, "output_tokens": 4})) == (10, 4)
    assert _tokens(SimpleNamespace(usage_metadata=None,
                                   response_metadata={"token_usage": {"prompt_tokens": 7, "completion_tokens": 2}})) == (7, 2)
    assert _tokens(SimpleNamespace()) == (None, None)


class _Collector(BaseHTTPRequestHandler):
    """A stand-in OTLP collector that keeps every body posted to it."""
    got: list = []

    def do_POST(self):
        """Keep the path and the JSON body, answer 200."""
        _Collector.got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        """Log nothing."""
        pass


def test_a_run_sends_each_step_to_the_collector_and_the_dashboard_shows_the_trace(tmp_path, monkeypatch):
    """A real run with an endpoint set sends one trace per step under the log's trace id with the run as an
    attribute, and the dashboard offers the trace-viewer link.
    """
    srv = HTTPServer(("127.0.0.1", 0), _Collector)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Collector.got = []
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    monkeypatch.setenv("TRACE_UI_URL", "http://viewer/trace/{trace_id}")
    from agent.ops import OpsConfig
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    from mock_rsg.scenario import Scenario
    d = tmp_path / "run_x"
    d.mkdir()
    run(Scenario(str(ROOT / "ai_rsg_config" / "config.conf"), "mock://"), "5 Mbps", 3, llm=FallbackPlanner(),
        validator_llm=RuleValidator(), verbose=False, ops=OpsConfig(), run_dir=d)
    srv.shutdown()
    rows = [json.loads(x) for x in (d / "iterations.jsonl").read_text().splitlines()]
    assert [p for p, _ in _Collector.got] == ["/v1/traces"] * 3
    sent = [b["resourceSpans"][0]["scopeSpans"][0]["spans"][0] for _, b in _Collector.got]
    assert [s["traceId"][16:] for s in sent] == [r["trace"]["trace_id"] for r in rows]
    assert {"key": "run", "value": {"stringValue": "run_x"}} in sent[0]["attributes"]
    from dashboard.runs import normalize
    n = normalize(d)
    assert n["meta"]["trace_ui"] == "http://viewer/trace/{trace_id}"
    assert n["steps"][1]["trace"]["trace_id"] == rows[1]["trace"]["trace_id"]


def test_export_is_off_without_an_endpoint_and_a_dead_collector_never_holds_a_step(monkeypatch):
    """Without an endpoint nothing is exported; with a collector that does not answer, export() returns at
    once and the failure is counted.
    """
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    assert otlp.endpoint() is None and otlp.exporter() is None
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:9/v1/traces")    # nothing listens
    otlp.export({"trace_id": "ab", "step": 1, "spans": []})
    ex = otlp.exporter()
    assert ex.flush(10) and ex.stats["failed"] >= 1


def _m(run, **kw):
    """One run's metrics for the alert tests: a healthy default with fields replaced by keyword."""
    base = {"run": run, "network": "mock:x", "planner": "nemotron", "validator": "nemotron", "standin": False,
            "profile": "weekday", "llm_steps": 40, "fallback_rate": 0.0, "degraded_steps": 0, "copy_rate": 0.5,
            "candidate_steps": 30, "proposed_sleeps": 30, "vetoes": 2, "rollbacks": 1, "rollbacks_per_100": 2.0,
            "kwh": 10.0, "step_p95_s": 20.0, "tokens_per_step": 3000}
    return {**base, **kw}


def test_drift_alerts_flag_a_silent_validator_a_copying_planner_and_a_worse_latest_day():
    """Healthy days raise no alert; a Validator that never vetoes, a Planner that always copies the solver and
    a worse latest day each raise theirs; stand-ins are not judged.
    """
    days = [_m(f"d{i}") for i in range(5)]
    assert alerts(days) == []
    silent = [_m(f"d{i}", vetoes=0, copy_rate=1.0) for i in range(5)]
    assert {a["check"] for a in alerts(silent)} == {"validator_silent", "planner_copies"}
    worse = days[:-1] + [_m("d4", rollbacks=6, rollbacks_per_100=12.0, kwh=3.0, step_p95_s=600.0,
                            tokens_per_step=9000, fallback_rate=0.9, degraded_steps=3)]
    found = {a["check"] for a in alerts(worse)}
    assert {"rollbacks_up", "savings_down", "slow_steps", "tokens_up", "fallbacks"} <= found
    standin = [_m(f"d{i}", planner="stand-in", validator="stand-in", standin=True, copy_rate=1.0, llm_steps=0,
                  vetoes=0) for i in range(5)]
    assert alerts(standin) == []                                              # stand-ins are not judged


def test_run_metrics_counts_llm_steps_copies_and_vetoes_from_the_log(tmp_path):
    """The metrics count only real LLM steps, the copies of the solver's list, vetoes, failed replies and
    tokens, and name the Planner from its spans.
    """
    rows = []
    for i in range(4):
        spans = [{"name": "llm.planner.actions", "model": "nemotron", "tokens_in": 100, "tokens_out": 20},
                 {"name": "llm.validator.decision", "model": "nemotron"}] if i < 3 else \
                [{"name": "llm.planner.actions", "model": "fallback-planner"}]
        rows.append({"iteration": i + 1, "timestamp": "2026-12-12 00:00:00", "trace": {"spans": spans},
                     "planner_status": "cut_off" if i == 2 else "ok", "validator_status": "ok",
                     "tool_blocks": {"sleep_candidates": [1, 2]},
                     "proposed_actions": [{"action": "sleep", "cell_id": 1}, {"action": "sleep", "cell_id": 2}]
                     if i != 1 else [{"action": "sleep", "cell_id": 1}],
                     "rejected_actions": [{"rejected_by": "gr.validator_veto"}] if i == 0 else [],
                     "approved_actions": [], "total_elapsed_s": 2.0})
    (tmp_path / "iterations.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    m = run_metrics(tmp_path)
    assert (m["llm_steps"], m["candidate_steps"], m["copy_rate"]) == (3, 3, pytest.approx(2 / 3, abs=1e-3))
    assert (m["proposed_sleeps"], m["vetoes"], m["fallback_rate"]) == (5, 1, pytest.approx(1 / 3, abs=1e-3))
    assert m["planner"] == "nemotron" and m["tokens_per_step"] == 120
