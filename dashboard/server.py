"""Demo dashboard: replay or follow harness runs, and launch new ones.

    .venv/bin/python dashboard/server.py              # http://127.0.0.1:8090
    .venv/bin/python dashboard/server.py --host 0.0.0.0 --port 8090   # a booth screen on the LAN

Role in the harness: the visual front end for demos. It serves the static
page in dashboard/static/ and a small JSON API over output/run_*:

    GET  /api/meta              backends, LLM endpoints and traffic profiles available here
    GET  /api/runs              every run folder, newest first
    GET  /api/run?id=&since=    one run normalised by dashboard/runs.py (steps from `since`)
    POST /api/launch            start dashboard/launch_run.py (JSON: backend, condition, llm, ...)
    POST /api/stop?id=          stop a run this server started

Backends: "mock" (the VIAVI stand-in in mock_rsg/), "viavi" (needs RSG_HOST
and the VIAVI ADK), "ocudu" (the live DU, ocudu_rsg/run/run.sh up) and
"ocudu_fake" (oCUDU's offline fake). The launch endpoint starts processes,
so the server listens on localhost unless --host says otherwise.

Standard library only, so it runs in the project's .venv as it is.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

from dashboard.runs import normalize, run_summary  # noqa: E402
from tools.traffic_profile import available as available_profiles  # noqa: E402

OUTPUT_DIR = PROJECT_ROOT / "output"
STATIC_DIR = Path(__file__).resolve().parent / "static"
PROCS: dict[str, subprocess.Popen] = {}

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
VLLM_URL = os.getenv("VLLM_URL", "http://localhost:8000")
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}


def _get_json(url: str, timeout: float = 1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _port_open(url: str) -> bool:
    """True when host:port of a ws:// or http:// URL accepts a TCP connection."""
    u = urlparse(url)
    try:
        socket.create_connection((u.hostname or "127.0.0.1", u.port or 80), timeout=0.5).close()
        return True
    except OSError:
        return False


def meta() -> dict:
    """What can run on this machine right now."""
    ollama = _get_json(f"{OLLAMA_URL}/api/tags") or {}
    vllm = _get_json(f"{VLLM_URL}/v1/models") or {}
    du_ws = os.getenv("OCUDU_DU_WS", "ws://127.0.0.1:18101")
    try:
        import viavi.rsg  # noqa: F401
        adk = True
    except Exception:
        adk = False
    rsg_host = os.getenv("RSG_HOST", "")
    return {
        "backends": [
            {"id": "mock", "label": "VIAVI mock (calibrated stand-in)", "available": True,
             "note": "mock_rsg/: fitted to logged VIAVI runs; seconds per day"},
            {"id": "viavi", "label": "VIAVI AI RSG", "available": adk and bool(rsg_host),
             "note": f"RSG_HOST={rsg_host or '(unset)'}; VIAVI ADK {'installed' if adk else 'not installed'}"},
            {"id": "ocudu", "label": "oCUDU live network", "available": _port_open(du_ws),
             "note": f"DU remote control {du_ws} ({'up' if _port_open(du_ws) else 'down'}: ocudu_rsg/run/run.sh up)"},
            {"id": "ocudu_fake", "label": "oCUDU offline fake", "available": True,
             "note": "ocudu_rsg FakeTransport: the 12-cell topology without a DU"},
        ],
        "llms": (
            [{"id": "standin", "label": "Rule stand-ins (no LLM)", "available": True}]
            + [{"id": f"ollama:{m['name']}", "label": f"Ollama · {m['name']}", "available": True}
               for m in ollama.get("models", [])]
            + [{"id": f"vllm:{m['id']}", "label": f"vLLM · {m['id']}", "available": True}
               for m in vllm.get("data", [])]
        ),
        "conditions": [
            {"id": "rules", "label": "Baseline A · rule-based", "needs_llm": False},
            {"id": "openloop", "label": "Baseline B · open-loop LLM", "needs_llm": True, "no_standin": True},
            {"id": "twin", "label": "Baseline C · digital twin + validator", "needs_llm": True, "no_standin": True},
            {"id": "full_ops", "label": "Full harness · commercial ops layer (default)", "needs_llm": True},
            {"id": "full", "label": "Full harness · demo, no ops layer", "needs_llm": True},
            {"id": "full_tuned", "label": "Full harness · tuned policy, no ops layer", "needs_llm": True},
        ],
        "profiles": [{"id": p["id"], "name": p["name"], "description": p["description"],
                      "phases": p["phases"]} for p in available_profiles()],
    }


def list_runs() -> list[dict]:
    out = []
    for d in OUTPUT_DIR.glob("run_*"):
        if d.is_dir():
            try:
                out.append(run_summary(d, _alive(d.name)))
            except Exception as exc:
                out.append({"id": d.name, "error": repr(exc), "mtime": 0})
    return sorted(out, key=lambda r: r.get("mtime", 0), reverse=True)


def _alive(run_id: str) -> bool | None:
    """Whether a run this server started is still going; None for other runs."""
    p = PROCS.get(run_id)
    return None if p is None else p.poll() is None


def launch(body: dict) -> dict:
    """Start one run; returns {"id"} or raises ValueError with the reason."""
    backend = body.get("backend", "mock")
    condition = body.get("condition", "full")
    llm = body.get("llm", "standin")
    profile = body.get("profile", "weekday")
    iterations = max(1, min(96 * 3, int(body.get("iterations", 96))))
    intent = f"{float(body.get('intent_mbps', 5)):g} Mbps"
    pace = max(0.0, min(30.0, float(body.get("pace_s", 0) or 0)))
    if condition not in ("rules", "openloop", "twin", "full", "full_tuned", "full_ops"):
        raise ValueError(f"unknown condition {condition!r}")
    if condition in ("openloop", "twin") and llm == "standin":
        raise ValueError("Baselines B and C need an LLM; pick an Ollama or vLLM model")

    env = {k: v for k, v in os.environ.items()
           if k not in ("USE_MOCK_RSG", "RAN_BACKEND", "OCUDU_FAKE", "TRAFFIC_PROFILE")}
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    env["TRAFFIC_PROFILE"] = profile
    if backend == "mock":
        env["USE_MOCK_RSG"] = "1"
    elif backend == "viavi":
        if not (body.get("rsg_host") or env.get("RSG_HOST")):
            raise ValueError("VIAVI needs RSG_HOST")
        env["RSG_HOST"] = body.get("rsg_host") or env["RSG_HOST"]
    elif backend in ("ocudu", "ocudu_fake"):
        env["RAN_BACKEND"] = "ocudu"
        env.setdefault("OCUDU_DU_WS", "ws://127.0.0.1:18101")
        if (PROJECT_ROOT / "data" / "ocudu").is_dir():
            env.setdefault("HARNESS_DATA_DIR", "data/ocudu")
        if backend == "ocudu_fake":
            env["OCUDU_FAKE"] = "1"
            for k, v in (("OCUDU_SETTLE_S", "0"), ("OCUDU_WINDOW_S", "0"),
                         ("OCUDU_UNLOCK_S", "0"), ("OCUDU_VERIFY_S", "1")):
                env[k] = v
    else:
        raise ValueError(f"unknown backend {backend!r}")

    args = []
    model_slug = "rules" if condition == "rules" else "standin"
    if condition != "rules":
        if llm == "standin":
            args = ["--llm", "standin"]
        else:
            source, _, model = llm.partition(":")
            if source == "ollama":
                env["CDSW_API_URL"] = f"{OLLAMA_URL}/v1"
            elif source == "vllm":
                env["CDSW_API_URL"] = f"{VLLM_URL}/v1"
            else:
                raise ValueError(f"unknown LLM {llm!r}")
            env.update(AUTH_MODE="local", LLM_MODEL=model, LLM_TIMEOUT=env.get("LLM_TIMEOUT", "300"))
            model_slug = model.replace("/", "_").replace(":", "-")

    run_id = f"run_{datetime.now():%Y%m%d_%H%M%S}_dash_{condition}_{backend}_{model_slug}"
    run_dir = OUTPUT_DIR / run_id
    run_dir.mkdir(parents=True)
    console = open(run_dir / "console.log", "w")
    PROCS[run_id] = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "dashboard" / "launch_run.py"), "--condition", condition,
         "--run-dir", str(run_dir), "--intent", intent, "--iterations", str(iterations),
         "--pace", f"{pace:g}", *args],
        cwd=PROJECT_ROOT, env=env, stdout=console, stderr=subprocess.STDOUT)
    return {"id": run_id}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):     # quiet: the UI polls every second
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode())

    def _run_dir(self, q) -> Path | None:
        run_id = (q.get("id") or [""])[0]
        d = OUTPUT_DIR / run_id
        if not run_id or "/" in run_id or ".." in run_id or not d.is_dir():
            return None
        return d

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/api/meta":
                return self._json(meta())
            if u.path == "/api/runs":
                return self._json(list_runs())
            if u.path == "/api/run":
                d = self._run_dir(q)
                if d is None:
                    return self._json({"error": "no such run"}, 404)
                since = int((q.get("since") or ["0"])[0])
                data = normalize(d, since, _alive(d.name))
                log = d / "console.log"
                if log.exists():
                    data["meta"]["console_tail"] = log.read_text(errors="replace")[-3000:]
                return self._json(data)
            path = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
            f = (STATIC_DIR / path).resolve()
            if STATIC_DIR in f.parents and f.is_file():
                return self._send(200, f.read_bytes(), CONTENT_TYPES.get(f.suffix, "application/octet-stream"))
            return self._json({"error": "not found"}, 404)
        except Exception as exc:
            return self._json({"error": repr(exc)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/launch":
                return self._json(launch(body))
            if u.path == "/api/stop":
                d = self._run_dir(q)
                if d is None or _alive(d.name) is not True:
                    return self._json({"error": "not a run this server is running"}, 404)
                PROCS[d.name].terminate()
                (d / "stopped").write_text(datetime.now().isoformat())   # so a restarted server knows
                return self._json({"stopped": d.name})
            return self._json({"error": "not found"}, 404)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:
            return self._json({"error": repr(exc)}, 500)


def main() -> None:
    ap = argparse.ArgumentParser(description="RAN energy harness demo dashboard")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args()
    OUTPUT_DIR.mkdir(exist_ok=True)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Dashboard on http://{a.host}:{a.port}  (runs from {OUTPUT_DIR})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
