"""
One trace per decision step (plan step 7): a trace id shared by everything the step does (the tools, the
solver, the LLM calls, Sim 1 and Sim 2, the sub-agents), and a span per part with its duration and a few
attributes.

    with step_trace(iteration) as tr:          # agent/harness.py, once per step
        with span("sim1", actions=3):
            ...
    row["trace"] = tr.as_dict()                # {"trace_id", "spans": [{"name", "ms", ...}]}

span() outside a step trace does nothing, so the parts can be called alone (tests, the replay, the explainer
web app). The trace id goes into the log row; an LLM call's span carries the prompt id, the reply format and
the status, so a slow or failed call is found by its trace id.

Each span has an id (1, 2, ... in the order they start), the id of the span it ran inside (parent, absent at the
top), and its start (at, ms after the step began); the trace has its wall-clock start (start_ns). With these
agent/otlp.py sends the step to an OpenTelemetry collector as a tree, and the dashboard draws it.

Role in the harness: the backbone of observability (plan steps 7 and 13). AgentHarness.run_iteration opens
step_trace() once per step; agent/llm_call.py and agent/planner_agent.py open spans inside it. The finished
trace goes into the step's log row (read by the dashboard's waterfall, eval/drift.py and the daily report) and
to agent/otlp.export() for a collector.
"""
from __future__ import annotations

import contextvars
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

_CURRENT: contextvars.ContextVar["Trace | None"] = contextvars.ContextVar("agent_trace", default=None)
_OPEN: contextvars.ContextVar[tuple] = contextvars.ContextVar("agent_open_spans", default=())


@dataclass
class Trace:
    """The spans of one decision step, under one trace id (16 hex characters, also logged in the step's row).
    _t0 is the perf-counter origin for each span's "at"; _n numbers the spans in the order they open.
    """
    trace_id: str
    step: int
    spans: list[dict] = field(default_factory=list)
    _t0: float = field(default_factory=time.perf_counter)
    start_ns: int = field(default_factory=time.time_ns)
    _n: int = 0

    def as_dict(self) -> dict:
        """The trace as the log row stores it: trace id, step, wall-clock start, total ms and the spans."""
        return {"trace_id": self.trace_id, "step": self.step, "start_ns": self.start_ns,
                "ms": round((time.perf_counter() - self._t0) * 1000, 1), "spans": list(self.spans)}

    def count(self, prefix: str) -> int:
        """Spans whose name starts with prefix (e.g. "llm." for the LLM calls)."""
        return sum(1 for s in self.spans if s["name"].startswith(prefix))


def current() -> Trace | None:
    """The step trace open in this context, or None outside a step (tests, replay, explainer)."""
    return _CURRENT.get()


@contextmanager
def step_trace(step: int, trace_id: str | None = None) -> Iterator[Trace]:
    """The trace of one step; spans opened inside it are recorded on it."""
    tr = Trace(trace_id or uuid.uuid4().hex[:16], step)
    token = _CURRENT.set(tr)
    try:
        yield tr
    finally:
        _CURRENT.reset(token)


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[dict]:
    """A timed part of the current step. The yielded dict takes more attributes while the span runs
    (e.g. the status of an LLM call). Nothing is recorded outside a step trace."""
    tr = _CURRENT.get()
    rec: dict = {"name": name, **attrs}
    t0 = time.perf_counter()
    token = None
    if tr is not None:
        tr._n += 1
        rec["id"] = tr._n
        open_ = _OPEN.get()
        if open_:
            rec["parent"] = open_[-1]
        rec["at"] = round((t0 - tr._t0) * 1000, 1)
        token = _OPEN.set((*open_, tr._n))
    try:
        yield rec
    except Exception as e:
        rec["error"] = type(e).__name__
        raise
    finally:
        if token is not None:
            _OPEN.reset(token)
        if tr is not None:
            rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            tr.spans.append(rec)
