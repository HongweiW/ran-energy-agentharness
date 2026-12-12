"""
Each step's trace to an OpenTelemetry collector (plan step 13, roadmap #6 step 1): OTLP over HTTP with JSON, the
protocol every collector and Jaeger accept, with no SDK to install.

On when OTEL_EXPORTER_OTLP_TRACES_ENDPOINT (the full URL) or OTEL_EXPORTER_OTLP_ENDPOINT (the base; /v1/traces is
added) is set, as the OpenTelemetry SDKs read them; OTEL_SERVICE_NAME names the service (ran-energy-agent) and
OTEL_RESOURCE_ATTRIBUTES (k=v,k=v) adds to it. Off, nothing is sent and nothing changes.

A step is one trace: a root span "step N" for the whole step, with the step's outcome as attributes, and under it
the spans agent/trace.py recorded, nested as they ran. The OTLP trace id is the log's 16-hex trace id padded with
zeros to 32, which Jaeger shows without the zeros: the id in iterations.jsonl, the dashboard and the day report
finds the trace in the collector's UI.

Sending is in a background thread with a bounded queue, so a slow or absent collector never holds a step; a send
that fails is counted (stats) and warned about once. flush() waits for the queue at the end of a run.

Role in the harness: the bridge from the step trace to an operator's monitoring stack.
AgentHarness.run_iteration calls export() after every step with the step's outcome as attributes;
experiments/full_harness_vtzcycle.DayLoop.finish() calls flush() so the last steps are sent before the process
ends. With no endpoint set, export() returns at once and the harness behaves as without this module.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import threading
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

SERVICE = "ran-energy-agent"


def endpoint() -> str | None:
    """The traces URL from the environment, or None (export off)."""
    full = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if full:
        return full
    base = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    return base.rstrip("/") + "/v1/traces" if base else None


def _value(v: Any) -> dict:
    """One attribute value in OTLP/JSON form: bool, int (as a string, as OTLP requires), double, or a string;
    anything else is sent as its JSON text.
    """
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": v if isinstance(v, str) else json.dumps(v, default=str)}


def _attrs(d: dict) -> list[dict]:
    """A dict as an OTLP attribute list; None values are left out."""
    return [{"key": k, "value": _value(v)} for k, v in d.items() if v is not None]


def _span_id(trace_id: str, n: int | str) -> str:
    """A span id (16 hex) derived from the trace id and the span's number, so the same log always gives the
    same ids and a parent can be referred to before it is sent.
    """
    return hashlib.sha256(f"{trace_id}/{n}".encode()).hexdigest()[:16]


def resource() -> dict:
    """The resource attributes: service.name (OTEL_SERVICE_NAME or ran-energy-agent) plus the
    OTEL_RESOURCE_ATTRIBUTES pairs.
    """
    attrs = {"service.name": os.getenv("OTEL_SERVICE_NAME", "").strip() or SERVICE}
    for kv in os.getenv("OTEL_RESOURCE_ATTRIBUTES", "").split(","):
        if "=" in kv:
            k, v = kv.split("=", 1)
            attrs[k.strip()] = v.strip()
    return attrs


def to_otlp(trace: dict, step_attrs: dict | None = None, res: dict | None = None) -> dict:
    """The OTLP/JSON request body for one step's trace (agent/trace.Trace.as_dict())."""
    tid = trace["trace_id"].rjust(32, "0")
    t0 = int(trace.get("start_ns") or 0)
    root = _span_id(tid, "root")
    ns = lambda ms: str(t0 + int(round(float(ms) * 1e6)))
    spans = [{"traceId": tid, "spanId": root, "name": f"step {trace.get('step')}", "kind": 1,
              "startTimeUnixNano": str(t0), "endTimeUnixNano": ns(trace.get("ms") or 0),
              "attributes": _attrs({"step": trace.get("step"), **(step_attrs or {})}), "status": {"code": 0}}]
    at = 0.0
    for sp in trace.get("spans") or []:
        start = float(sp["at"]) if "at" in sp else at          # older logs: no start offsets, laid end to end
        at = start + float(sp.get("ms") or 0)
        extra = {k: v for k, v in sp.items() if k not in ("name", "id", "parent", "at", "ms")}
        failed = sp.get("error") or sp.get("status") not in (None, "ok")
        spans.append({"traceId": tid, "spanId": _span_id(tid, sp.get("id", len(spans))),
                      "parentSpanId": _span_id(tid, sp["parent"]) if "parent" in sp else root,
                      "name": sp["name"], "kind": 3 if sp["name"].startswith("llm.") else 1,
                      "startTimeUnixNano": ns(start), "endTimeUnixNano": ns(at),
                      "attributes": _attrs(extra),
                      "status": ({"code": 2, "message": str(sp.get("error") or sp.get("status"))} if failed
                                 else {"code": 0})})
    return {"resourceSpans": [{"resource": {"attributes": _attrs(res or resource())},
                               "scopeSpans": [{"scope": {"name": "agent.trace"}, "spans": spans}]}]}


class Exporter:
    """Sends step traces to url from a background thread."""

    def __init__(self, url: str, timeout_s: float = 5.0, max_queue: int = 1000) -> None:
        """Start the daemon thread that sends queued bodies to url."""
        self.url, self.timeout_s = url, timeout_s
        self.q: queue.Queue = queue.Queue(maxsize=max_queue)
        self.stats = {"sent": 0, "failed": 0, "dropped": 0}
        self._warned = False
        self._thread = threading.Thread(target=self._run, daemon=True, name="otlp-export")
        self._thread.start()

    def submit(self, body: dict) -> None:
        """Queue one request body without blocking; when the queue is full the body is dropped and counted."""
        try:
            self.q.put_nowait(body)
        except queue.Full:
            self.stats["dropped"] += 1

    def _run(self) -> None:
        """The sender loop: POST each queued body; a failure is counted and warned about once, and the loop
        goes on.
        """
        while True:
            body = self.q.get()
            try:
                req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                    r.read()
                self.stats["sent"] += 1
            except Exception as e:                     # the collector is down or refused: count, warn once
                self.stats["failed"] += 1
                if not self._warned:
                    log.warning("OTLP export to %s failed (%s); counting further failures", self.url, e)
                    self._warned = True
            finally:
                self.q.task_done()

    def flush(self, timeout_s: float = 10.0) -> bool:
        """Wait until the queue is sent (or timeout_s passes); True when it is."""
        done = threading.Event()
        threading.Thread(target=lambda: (self.q.join(), done.set()), daemon=True).start()
        return done.wait(timeout_s)


_EXPORTER: Exporter | None = None
_LOCK = threading.Lock()


def exporter() -> Exporter | None:
    """The process's exporter, made on first use; None when export is off."""
    global _EXPORTER
    url = endpoint()
    if not url:
        return None
    with _LOCK:
        if _EXPORTER is None or _EXPORTER.url != url:
            _EXPORTER = Exporter(url)
        return _EXPORTER


def export(trace: dict, step_attrs: dict | None = None) -> None:
    """Send one step's trace if export is on; never raises."""
    ex = exporter()
    if ex is None or not trace.get("trace_id"):
        return
    try:
        ex.submit(to_otlp(trace, step_attrs))
    except Exception as e:                             # a malformed trace must not stop the loop
        log.warning("OTLP export skipped a step: %s", e)


def flush(timeout_s: float = 10.0) -> dict | None:
    """Wait for the queue; the exporter's stats, or None when export is off."""
    if _EXPORTER is None:
        return None
    _EXPORTER.flush(timeout_s)
    return dict(_EXPORTER.stats)
