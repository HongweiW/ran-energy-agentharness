"""Harness explainer: run decision scenarios live and walk through how each step was made.

    .venv/bin/python explainer/server.py              # http://127.0.0.1:8091

Role in the harness: a teaching tool next to the demo dashboard (dashboard/).
The dashboard plays whole days; the explainer runs one 15-minute step of the
full harness per scenario (explainer/scenarios.py), on the VIAVI mock or live
oCUDU, with the real Planner and Validator LLMs, and shows every stage:
where each number came from, which rule decided and where it is defined, and
what the LLMs were sent and answered. Traces are kept in output/explainer/.

    GET  /api/meta              scenarios, backends, LLM and oCUDU status
    GET  /api/traces            every trace, newest first (header fields only)
    GET  /api/trace?id=         one trace (complete; re-read while it runs)
    POST /api/run               {"scenario", "backend"} → {"id"}; one step at a time
    POST /api/stop?id=          stop a running step

Needs: Nemotron (or another model) on vLLM at VLLM_URL (default
http://localhost:8000, e.g. ~/agentran/ocudu_demo/scripts/llm.sh up); for
oCUDU, the DU and CU-CP (ocudu_rsg/run/run.sh up) and data/ocudu
(python -m ocudu_rsg.build_data). Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
from explainer.scenarios import GROUPS, SCENARIOS  # noqa: E402

STATIC = HERE / "static"
TRACES = PROJECT_ROOT / "output" / "explainer"
VLLM_URL = os.getenv("VLLM_URL", "http://localhost:8000")
DU_PORT = int(os.getenv("OCUDU_DU_PORT", "18101"))
PYTHON = str(PROJECT_ROOT / ".venv" / "bin" / "python") if (PROJECT_ROOT / ".venv" / "bin" / "python").exists() else sys.executable

_lock = threading.Lock()
_running: dict[str, subprocess.Popen] = {}


def _get_json(url: str, timeout: float = 2.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _port_open(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


def meta() -> dict:
    models = [m["id"] for m in (_get_json(f"{VLLM_URL}/v1/models") or {}).get("data", [])]
    return {
        "groups": [{"id": g, "title": t, "blurb": b} for g, t, b in GROUPS],
        "scenarios": SCENARIOS,
        "llm": {"url": VLLM_URL, "models": models, "ready": bool(models)},
        "ocudu": {"du_port": DU_PORT, "ready": _port_open(DU_PORT),
                  "data": (PROJECT_ROOT / "data" / "ocudu").is_dir()},
        "busy": _busy(),
    }


def _busy() -> str | None:
    with _lock:
        for k, p in list(_running.items()):
            if p.poll() is None:
                # the trace says done a moment before the process exits
                try:
                    finished = json.loads((TRACES / f"{k}.json").read_text()).get("status") != "running"
                except (OSError, ValueError):
                    finished = False
                if finished:
                    try:
                        p.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        return k
                else:
                    return k
            _running.pop(k)
    return None


def _env(backend: str, model: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("USE_MOCK_RSG", "RAN_BACKEND", "OCUDU_FAKE", "HARNESS_DATA_DIR", "TRAFFIC_PROFILE")}
    env.update(AUTH_MODE="local", CDSW_API_URL=f"{VLLM_URL}/v1", LLM_MODEL=model,
               LLM_MAX_TOKENS=env.get("LLM_MAX_TOKENS", "8192"), LLM_TIMEOUT=env.get("LLM_TIMEOUT", "300"),
               PYTHONUNBUFFERED="1")
    if backend == "mock":
        env["USE_MOCK_RSG"] = "1"
    else:
        env.update(RAN_BACKEND="ocudu", HARNESS_DATA_DIR="data/ocudu",
                   OCUDU_DU_WS=env.get("OCUDU_DU_WS", f"ws://127.0.0.1:{DU_PORT}"),
                   OCUDU_CUCP_WS=env.get("OCUDU_CUCP_WS", "ws://127.0.0.1:18102"))
    return env


def start(scenario: str, backend: str) -> str:
    if scenario not in {s["id"] for s in SCENARIOS}:
        raise ValueError(f"unknown scenario {scenario!r}")
    if backend not in ("mock", "ocudu"):
        raise ValueError(f"unknown backend {backend!r}")
    m = meta()
    if not m["llm"]["ready"]:
        raise ValueError(f"no LLM on {VLLM_URL} (start it: ~/agentran/ocudu_demo/scripts/llm.sh up)")
    if backend == "ocudu" and not m["ocudu"]["ready"]:
        raise ValueError("oCUDU DU is not reachable (ocudu_rsg/run/run.sh up)")
    if backend == "ocudu" and not m["ocudu"]["data"]:
        raise ValueError("data/ocudu is missing (python -m ocudu_rsg.build_data)")
    if (b := _busy()):
        raise ValueError(f"a step is already running ({b}); one at a time")
    TRACES.mkdir(parents=True, exist_ok=True)
    tid = f"{datetime.now():%Y%m%d_%H%M%S}_{backend}_{scenario}"
    out = TRACES / f"{tid}.json"
    log = open(TRACES / f"{tid}.log", "w")
    p = subprocess.Popen([PYTHON, "-m", "explainer.step", "--scenario", scenario, "--backend", backend,
                          "--out", str(out)], cwd=PROJECT_ROOT, env=_env(backend, m["llm"]["models"][0]),
                         stdout=log, stderr=subprocess.STDOUT)
    with _lock:
        _running[tid] = p
    for _ in range(50):                 # the trace file appears within a second or two
        if out.exists():
            break
        time.sleep(0.1)
    return tid


def traces() -> list[dict]:
    out = []
    for f in sorted(TRACES.glob("*.json"), reverse=True):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        status = d.get("status")
        if status == "running" and f.stem not in _running:
            status = "stopped"
        out.append({"id": f.stem, "scenario": (d.get("scenario") or {}).get("id"), "backend": d.get("backend"),
                    "status": status, "verdict": d.get("verdict"), "started": d.get("started"),
                    "staged": len(d.get("staged") or []), "model": d.get("model")})
    return out


def trace(tid: str) -> dict | None:
    f = TRACES / f"{Path(tid).name}.json"
    if not f.exists():
        return None
    d = json.loads(f.read_text())
    if d.get("status") == "running":
        p = _running.get(tid)
        if p is None or p.poll() is not None:
            d["status"] = "error" if (p and p.returncode) else "stopped"
            if p and p.returncode:
                logf = TRACES / f"{tid}.log"
                d["error"] = d.get("error") or (logf.read_text()[-3000:] if logf.exists() else "process failed")
    return d


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/api/meta":
            return self._json(meta())
        if u.path == "/api/traces":
            return self._json(traces())
        if u.path == "/api/trace":
            d = trace(q.get("id", [""])[0])
            return self._json(d) if d else self._json({"error": "not found"}, 404)
        path = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        f = (STATIC / path).resolve()
        if not str(f).startswith(str(STATIC)) or not f.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = {".html": "text/html", ".js": "text/javascript", ".css": "text/css",
                 ".svg": "image/svg+xml"}.get(f.suffix, "application/octet-stream")
        self._send(200, f.read_bytes(), ctype + "; charset=utf-8")

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        try:
            if u.path == "/api/run":
                return self._json({"id": start(body.get("scenario", ""), body.get("backend", "mock"))})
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
    ap = argparse.ArgumentParser(description="Harness explainer")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8091)
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Harness explainer on http://{a.host}:{a.port}  (LLM {VLLM_URL}, oCUDU DU :{DU_PORT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
