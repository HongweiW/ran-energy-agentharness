"""Export the explainer as one self-contained HTML file that opens without the server.

Takes the latest finished run of each scenario on each network from output/explainer/,
embeds those traces, the scenario catalogue, the CSS and the JS in a single page, and
writes it (default docs/HARNESS_MESSAGE_FLOW.html). The page is the same explainer in
read-only mode: every step and stage page works; Run live is hidden.

    .venv/bin/python -m explainer.export [--out docs/HARNESS_MESSAGE_FLOW.html]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))
from explainer.scenarios import GROUPS, SCENARIOS  # noqa: E402

STATIC = HERE / "static"
TRACES = PROJECT_ROOT / "output" / "explainer"


def latest_traces() -> dict[str, dict]:
    """The newest finished trace for each (network, scenario), keyed by trace id."""
    picked: dict[tuple[str, str], tuple[str, dict]] = {}
    for f in sorted(TRACES.glob("*.json"), reverse=True):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if d.get("status") != "done":
            continue
        key = (d.get("backend"), (d.get("scenario") or {}).get("id"))
        if key not in picked:
            picked[key] = (f.stem, d)
    return dict(picked.values())


def build(out: Path) -> Path:
    traces = latest_traces()
    if not traces:
        raise SystemExit(f"no finished traces in {TRACES}; run some steps first")
    models = sorted({d.get("model") for d in traces.values() if d.get("model")})
    listing = sorted(
        ({"id": tid, "scenario": d["scenario"]["id"], "backend": d.get("backend"), "status": d.get("status"),
          "verdict": d.get("verdict"), "started": d.get("started"), "staged": len(d.get("staged") or []),
          "model": d.get("model")} for tid, d in traces.items()),
        key=lambda t: t["id"], reverse=True)
    snapshot = {
        "exported": time.strftime("%Y-%m-%d %H:%M"),
        "meta": {"groups": [{"id": g, "title": t, "blurb": b} for g, t, b in GROUPS], "scenarios": SCENARIOS,
                 "llm": {"models": models, "ready": False}, "ocudu": {"ready": False}, "busy": None},
        "traces": listing,
        "trace": traces,
    }
    blob = json.dumps(snapshot, separators=(",", ":")).replace("</", "<\\/")
    html = (STATIC / "index.html").read_text()
    css = (STATIC / "style.css").read_text()
    js = (STATIC / "app.js").read_text().replace("</script", "<\\/script")
    html = html.replace('<link rel="stylesheet" href="style.css">', f"<style>\n{css}\n</style>")
    html = html.replace('<script src="app.js"></script>',
                        f"<script>window.EXPLAINER_SNAPSHOT = {blob};</script>\n<script>\n{js}\n</script>")
    html = html.replace("<title>Harness explainer</title>", "<title>Harness explainer: message flow (snapshot)</title>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    by_net = {}
    for t in listing:
        by_net[t["backend"]] = by_net.get(t["backend"], 0) + 1
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB): {by_net}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=PROJECT_ROOT / "docs" / "HARNESS_MESSAGE_FLOW.html")
    build(ap.parse_args().out)
