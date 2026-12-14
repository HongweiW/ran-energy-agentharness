"""Export the explainer as one self-contained HTML file that opens without the server.

Takes the latest finished trace of each scenario on each variant, embeds them with
the catalogue, the CSS and the JS in one page (read-only: Run live is hidden).

    python -m explainer.export --out docs/HARNESS_MESSAGE_FLOW_V2.html

Role in the harness: the explainer's read-only copy for the docs. docs/HARNESS_MESSAGE_FLOW_V2.html is this
file's output: the 22 scenarios recorded live on the mock and on oCUDU, with the catalogue and the What's new
page (server.catalogue), so the steps open from disk without the server, the LLM or the network.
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
from explainer import scenarios as S  # noqa: E402
from explainer.layout import relayout  # noqa: E402
from explainer.server import TRACES, catalogue, summary  # noqa: E402

STATIC = HERE / "static"


def latest() -> dict[str, dict]:
    """{trace id: trace} for the newest finished trace of each (variant, scenario) in the trace folder."""
    picked: dict[tuple, tuple] = {}
    for f in sorted(TRACES.glob("*.json"), reverse=True):
        try:
            d = relayout(json.loads(f.read_text()))
        except (OSError, ValueError):
            continue
        key = (d.get("variant"), (d.get("scenario") or {}).get("id"))
        if d.get("status") == "done" and key not in picked:
            d["id"] = f.stem
            picked[key] = (f.stem, d)
    return dict(picked.values())


def build(out: Path) -> Path:
    """Write the snapshot: index.html with the CSS, the JS and the traces inlined (window.EXPLAINER_SNAPSHOT)."""
    traces = latest()
    if not traces:
        raise SystemExit(f"no finished traces in {TRACES}; run some steps first")
    m = {**catalogue(), "status": [], "busy": None}
    snap = {"exported": time.strftime("%Y-%m-%d %H:%M"), "meta": m,
            "traces": sorted((summary(t, d) for t, d in traces.items()), key=lambda x: x["id"], reverse=True),
            "trace": traces}
    # repository paths relative (traces older than Trace.write's rule may hold absolute ones)
    blob = json.dumps(snap, separators=(",", ":")).replace(str(PROJECT_ROOT) + "/", "").replace("</", "<\\/")
    html = (STATIC / "index.html").read_text()
    html = html.replace('<link rel="stylesheet" href="style.css">', f"<style>\n{(STATIC / 'style.css').read_text()}\n</style>")
    js = (STATIC / "app.js").read_text().replace("</script", "<\\/script")
    html = html.replace('<script src="app.js"></script>',
                        f"<script>window.EXPLAINER_SNAPSHOT = {blob};</script>\n<script>\n{js}\n</script>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB, {len(traces)} steps)")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=PROJECT_ROOT / "docs" / "HARNESS_MESSAGE_FLOW_V2.html")
    build(ap.parse_args().out)
