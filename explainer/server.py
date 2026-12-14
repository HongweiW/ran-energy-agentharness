"""Code explainer server: runs one scenario step at a time and serves the page.

    GET  /api/meta          title, kinds, groups, scenarios, variants, status pills, busy step
    GET  /api/traces        every trace, newest first (header fields only)
    GET  /api/trace?id=     one trace (complete; re-read while it runs)
    POST /api/run           {"scenario", "variant"} -> {"id"}; one step at a time
    POST /api/stop?id=      stop a running step

Each step runs in its own process (`python -m explainer.step`), so modules that read
their configuration at import time start clean for every variant. Standard library only.

    python explainer/server.py [--port 8091]

Role in the harness: the explainer's web server (the hw-code-explainer kit). The page (static/) asks it for
the catalogue (scenarios.py), starts a step (explainer/step.py in its own process, with the variant's
environment from scenarios.env_for) and polls the step's trace while it runs. It never touches the network or
the LLM itself; preflight and the status pills only check that they are reachable.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
from explainer import scenarios as S  # noqa: E402
from explainer.layout import relayout  # noqa: E402

STATIC = HERE / "static"
TRACES = PROJECT_ROOT / getattr(S, "TRACE_DIR", "output/explainer")
PYTHON = os.getenv("EXPLAINER_PYTHON") or sys.executable

_lock = threading.Lock()
_running: dict[str, subprocess.Popen] = {}


def catalogue() -> dict:
    """What the page needs from scenarios.py, the same for the server and a snapshot: title, kinds, groups,
    scenarios, variants, and the changes since the baseline (the What's new page and the NEW chips)."""
    return {"title": S.TITLE, "intro": S.INTRO, "kinds": S.KIND_LABELS,
            "groups": [{"id": g, "title": t, "blurb": b} for g, t, b in S.GROUPS],
            "scenarios": S.SCENARIOS, "variants": S.VARIANTS,
            "whats_new": getattr(S, "WHATS_NEW", []), "baseline": getattr(S, "BASELINE", None)}


def meta() -> dict:
    """/api/meta: the catalogue, the status pills and the step running now."""
    return {**catalogue(), "status": S.status(), "busy": _busy()}


def _busy() -> str | None:
    """The id of the step still running, or None: one step at a time (one network, one GPU)."""
    with _lock:
        for k, p in list(_running.items()):
            if p.poll() is None:
                try:      # the trace says done a moment before the process exits
                    finished = json.loads((TRACES / f"{k}.json").read_text()).get("status") != "running"
                except (OSError, ValueError):
                    finished = False
                if not finished:
                    return k
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    return k
            _running.pop(k)
    return None


def start(scenario: str, variant: str) -> str:
    """Start explainer.step for a scenario on a variant in its own process; returns the trace id."""
    if scenario not in {s["id"] for s in S.SCENARIOS}:
        raise ValueError(f"unknown scenario {scenario!r}")
    if variant not in {v["id"] for v in S.VARIANTS}:
        raise ValueError(f"unknown variant {variant!r}")
    if (err := S.preflight(variant, scenario)):
        raise ValueError(err)
    if (b := _busy()):
        raise ValueError(f"a step is already running ({b}); one at a time")
    TRACES.mkdir(parents=True, exist_ok=True)
    tid = f"{datetime.now():%Y%m%d_%H%M%S}_{variant}_{scenario}"
    out = TRACES / f"{tid}.json"
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **S.env_for(variant)}
    p = subprocess.Popen([PYTHON, "-m", "explainer.step", "--scenario", scenario, "--variant", variant,
                          "--out", str(out)], cwd=PROJECT_ROOT, env=env,
                         stdout=open(TRACES / f"{tid}.log", "w"), stderr=subprocess.STDOUT)
    with _lock:
        _running[tid] = p
    for _ in range(50):                 # the trace file appears within a second or two
        if out.exists():
            break
        time.sleep(0.1)
    return tid


def summary(tid: str, d: dict, status: str | None = None) -> dict:
    """A trace's header fields for the lists: scenario, variant, status, verdict, staged and mismatch counts."""
    return {"id": tid, "scenario": (d.get("scenario") or {}).get("id"), "variant": d.get("variant"),
            "status": status or d.get("status"), "verdict": d.get("verdict"), "started": d.get("started"),
            "staged": len(d.get("staged") or []),
            "mismatches": sum(1 for c in d.get("checks") or [] if not c["match"])}


def traces() -> list[dict]:
    """Every trace in the folder, newest first, as summaries; a running one whose process is gone is stopped."""
    out = []
    for f in sorted(TRACES.glob("*.json"), reverse=True):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        status = d.get("status")
        if status == "running" and f.stem not in _running:
            status = "stopped"
        out.append(summary(f.stem, d, status))
    return out


def trace(tid: str) -> dict | None:
    """One complete trace; a running one whose process died gets its log's tail as the error."""
    f = TRACES / f"{Path(tid).name}.json"
    if not f.exists():
        return None
    d = relayout(json.loads(f.read_text()))     # drawn with the current arrows, whenever it was recorded
    d["id"] = tid
    if d.get("status") == "running":
        p = _running.get(tid)
        if p is None or p.poll() is not None:
            d["status"] = "error" if (p and p.returncode) else "stopped"
            log = TRACES / f"{tid}.log"
            if p and p.returncode and log.exists():
                d["error"] = d.get("error") or log.read_text()[-3000:]
    return d


class Handler(BaseHTTPRequestHandler):
    """The API and the static page."""

    def log_message(self, *a):
        """Quiet: no access log."""
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        """Send a body, never cached (the page polls the trace)."""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        """Send a JSON answer."""
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        """/api/meta, /api/traces, /api/trace?id=, else a file of static/."""
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/meta":
            return self._json(meta())
        if u.path == "/api/traces":
            return self._json(traces())
        if u.path == "/api/trace":
            d = trace(q.get("id", [""])[0])
            return self._json(d) if d else self._json({"error": "not found"}, 404)
        f = (STATIC / ("index.html" if u.path in ("/", "") else u.path.lstrip("/"))).resolve()
        if not str(f).startswith(str(STATIC)) or not f.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}.get(f.suffix, "application/octet-stream")
        self._send(200, f.read_bytes(), ctype + "; charset=utf-8")

    def do_POST(self):
        """/api/run {scenario, variant} and /api/stop?id=."""
        u = urlparse(self.path)
        q = parse_qs(u.query)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        try:
            if u.path == "/api/run":
                return self._json({"id": start(body.get("scenario", ""), body.get("variant", ""))})
            if u.path == "/api/stop":
                tid = q.get("id", [""])[0]
                p = _running.get(tid)
                if p and p.poll() is None:
                    p.terminate()
                return self._json({"stopped": tid})
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        self._json({"error": "not found"}, 404)


def main() -> None:
    """Serve on --host:--port (127.0.0.1:8091)."""
    ap = argparse.ArgumentParser(description="Code explainer")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8091)
    a = ap.parse_args()
    print(f"{S.TITLE} on http://{a.host}:{a.port}", flush=True)
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
