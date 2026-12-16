"""Record the picture of the inserted chapter, one clip per scene, in real time (Firefox headless -> ffmpeg).

Run with the MWC27 backend venv (it has Playwright):
    ~/MWC27/ochestrator/.venv/bin/python tools/record_update.py [--only new_gov,new_networks]

Needs the harness dashboard on DASH (default :8190): .venv/bin/python dashboard/server.py --port 8190 in the
harness repo. The governance scene starts its own stand-in run on the geo twin (approve_stadium + downtown_day) in
the harness's output/ folder, as the dashboard's launcher would, and stops it after the scene.

Per scene: out/clips/<id>.mp4 and out/clips/<id>.json (when each narration line starts, in clip seconds). The
scene's actions start with their line (a line's `do`), and the next line starts when the previous one has been
spoken (its duration from out/audio/lines.json) plus GAP.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import sys
from playwright.async_api import Page, async_playwright
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT.parent                     # MWCvideo/ sits in the harness repository
CARDS = ROOT / "cards"
import scriptlib as L  # noqa: E402
CLIPS = L.CLIPS
DASH = os.environ.get("DASH", "http://127.0.0.1:8190")
EXPLAINER = f"file://{HARNESS}/docs/HARNESS_MESSAGE_FLOW_V2.html"
TRACE_AGENT = "20261212_112651_ocudu_planner_agent"
RUN_INTENTS = "run_20261211_233000_full_harness_vtzcycle_per_cell_ops-commercial_intents_standin"
RUN_GEO = "run_20261212_221805_dash_full_ops_mock_geo_standin"
RUN_OCUDU = "run_20261212_021956_full_harness_vtzcycle_full_ops_live-alarm_fault_ocudu_fmtest"
FPS = 30
GAP = 0.55          # silence between two lines
LEAD = 0.7          # picture before the first line
TAIL = 1.0          # picture after the last line

# The page helpers: a drawn pointer (headless has none), an outline to point at something, an eased scroll.
HELPERS = r"""
localStorage.setItem('theme','light'); localStorage.setItem('mapMode','geo');
window.__d = {
  ptr() { let p = document.getElementById('__ptr'); if (!p) { p = document.createElement('div'); p.id = '__ptr';
      p.innerHTML = '<svg width="34" height="34" viewBox="0 0 24 24"><path d="M3 2l7 19 2.6-7.4L20 11z" fill="#111" stroke="#fff" stroke-width="1.6"/></svg>';
      Object.assign(p.style, {position:'fixed', left:'1500px', top:'900px', zIndex: 2147483647, pointerEvents:'none',
        transition:'left .9s cubic-bezier(.3,.1,.2,1), top .9s cubic-bezier(.3,.1,.2,1)'});
      document.body.appendChild(p); } return p; },
  find(text, sel) { let best = null, area = 1e12;
    for (const e of document.querySelectorAll(sel || 'body *')) {
      const t = (e.textContent || '').trim().replace(/^[^A-Za-z0-9#]+/, ''); if (!t.startsWith(text)) continue;
      const r = e.getBoundingClientRect(); if (!r.width || !r.height) continue;
      if (r.width * r.height < area) { area = r.width * r.height; best = e; } }
    return best; },
  el(q) { return q.startsWith('css:') ? document.querySelector(q.slice(4)) : this.find(q); },
  point(q, dx, dy) { const e = this.el(q); if (!e) return false; const r = e.getBoundingClientRect(); const p = this.ptr();
    p.style.left = (r.left + (dx ?? r.width / 2)) + 'px'; p.style.top = (r.top + (dy ?? r.height / 2)) + 'px'; return true; },
  hide() { const p = document.getElementById('__ptr'); if (p) p.remove(); },
  hi(q, up, pad) { const e = this.el(q); if (!e) return false; let t = e; for (let i = 0; i < (up || 0); i++) t = t.parentElement;
    const r = t.getBoundingClientRect(); pad = pad ?? 8; const b = document.createElement('div'); b.className = '__hi';
    Object.assign(b.style, {position:'absolute', left: (r.left + scrollX - pad) + 'px', top: (r.top + scrollY - pad) + 'px',
      width: (r.width + 2 * pad) + 'px', height: (r.height + 2 * pad) + 'px', border: '5px solid #f4511e', borderRadius: '12px',
      boxShadow: '0 0 0 6px rgba(244,81,30,.18)', zIndex: 2147483646, pointerEvents: 'none', opacity: 0, transition: 'opacity .4s'});
    document.body.appendChild(b); requestAnimationFrame(() => b.style.opacity = 1); return true; },
  unhi() { document.querySelectorAll('.__hi').forEach(b => b.remove()); },
  scrollTo(y, ms) { const y0 = scrollY, t0 = performance.now(); ms = ms || 1800;
    return new Promise(res => { const f = now => { const k = Math.min(1, (now - t0) / ms); const e = k < .5 ? 2*k*k : 1 - Math.pow(-2*k + 2, 2) / 2;
      scrollTo(0, y0 + (y - y0) * e); if (k < 1) requestAnimationFrame(f); else res(); }; requestAnimationFrame(f); }); },
  scrollToEl(q, top, ms) { const e = this.el(q); if (!e) return Promise.resolve(false);
    return this.scrollTo(e.getBoundingClientRect().top + scrollY - (top ?? 120), ms); },
};
"""


class Capture:
    """Screenshots at a constant rate into ffmpeg; a late screenshot repeats the last frame (as in the MWC27 recorder)."""

    def __init__(self, page: Page, path: Path):
        self.page, self.path = page, path
        self.stop = False
        self.frames = 0
        self.t0 = 0.0
        self.started = asyncio.Event()

    async def run(self) -> None:
        proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "image2pipe", "-c:v", "mjpeg",
             "-framerate", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "medium", "-crf", "16",
             "-pix_fmt", "yuv420p", "-r", str(FPS), str(self.path)], stdin=subprocess.PIPE)
        last = await self.page.screenshot(type="jpeg", quality=92)
        self.t0 = time.monotonic()
        self.started.set()
        while not self.stop:
            due = int((time.monotonic() - self.t0) * FPS) + 1
            while self.frames < due:
                proc.stdin.write(last)
                self.frames += 1
            try:
                last = await self.page.screenshot(type="jpeg", quality=92)
            except Exception:          # a navigation in progress: keep the last frame
                await asyncio.sleep(0.02)
            wait = self.frames / FPS - (time.monotonic() - self.t0)
            if wait > 0:
                await asyncio.sleep(wait)
        proc.stdin.close()
        proc.wait()

    def now(self) -> float:
        return time.monotonic() - self.t0


class Scene:
    """One scene's recording: the page, its capture, the line clock and the log of line starts."""

    def __init__(self, page: Page, sc: dict):
        self.page, self.sc = page, sc
        self.cap = Capture(page, CLIPS / f"{sc['id']}.mp4")
        self.starts: list[float] = []
        self.next_t = LEAD               # the earliest time the next line may start (clip seconds)
        self.extra: dict = {}

    async def js(self, code: str, *args):
        return await self.page.evaluate(code, list(args) if args else None)

    async def wait_until(self, t: float) -> None:
        d = t - self.cap.now()
        if d > 0:
            await asyncio.sleep(d)

    async def goto(self, url: str, settle: float = 1.5) -> None:
        await self.page.goto(url)
        await self.page.wait_for_load_state("load")
        await asyncio.sleep(settle)

    async def line(self, i: int) -> None:
        """Start line i now (or when the previous line has ended): log it, then block until it has been spoken."""
        await self.wait_until(self.next_t)
        t = self.cap.now()
        self.starts.append(round(t, 3))
        ln = self.sc["lines"][i]
        self.next_t = t + ln["dur"] + GAP
        print(f"  {t:6.2f}s  line {i + 1}: {ln['say'][:60]}")


# ---- the scenes ---------------------------------------------------------------------------------------------
async def card_scene(s: Scene, name: str) -> None:
    """A card: each line's `reveal n` fades in its elements as the line starts."""
    for i, ln in enumerate(s.sc["lines"]):
        await s.line(i)
        do = ln.get("do") or ""
        if do.startswith("reveal"):
            await s.js(f"window.reveal({int(do.split()[1])})")


async def trace_scene(s: Scene) -> None:
    """The Planner agent's step on oCUDU in the explainer: what happened, the diagram, then the agent's own page."""
    await s.line(0)
    await s.js("() => window.__d.hi('The case happened', 1, 4)")
    await asyncio.sleep(3.2)
    await s.js("() => window.__d.unhi()")
    await s.js("() => window.__d.scrollToEl('Exceptions decide the mode', 330, 2200)")
    await asyncio.sleep(2.4)
    await s.js("() => window.__d.hi('Exceptions decide the mode', 0, 6)")
    await asyncio.sleep(1.0)
    await s.js("() => window.__d.hi('Planner agent (tools)', 0, 6)")
    await asyncio.sleep(1.0)
    await s.js("() => window.__d.hi('Veto-only and fail-closed', 0, 6)")
    await s.line(1)
    await s.js("() => window.__d.unhi()")
    await s.page.goto(f"{EXPLAINER}#/t/{TRACE_AGENT}/planner")
    await asyncio.sleep(1.2)
    await s.js("() => window.__d.scrollToEl('user message', 120, 1200)")
    await asyncio.sleep(1.3)
    await s.js("() => window.__d.hi('user message', 1, 4)")
    await asyncio.sleep(2.2)
    await s.js("() => window.__d.unhi()")
    await s.js("() => window.__d.scrollToEl('reply', 200, 1600)")
    await asyncio.sleep(1.8)
    await s.js("() => window.__d.hi('reply', 1, 4)")


def start_gov_run() -> tuple[subprocess.Popen, str]:
    """A stand-in day on the geo twin with the stadium on approval and the downtown intent, paced so the dashboard
    follows it live; its folder is output/run_<date>_video_governance (left in place, like any dashboard run)."""
    rid = f"run_{time.strftime('%Y%m%d_%H%M%S')}_video_governance"
    env = dict(os.environ, PYTHONPATH=str(HARNESS), PYTHONUNBUFFERED="1", TRAFFIC_PROFILE="weekday",
               USE_MOCK_RSG="1", MOCK_RSG_MODEL="geo", HARNESS_DATA_DIR="data/geo")
    log = open(ROOT / "out" / "governance_run.log", "w")
    p = subprocess.Popen([str(HARNESS / ".venv/bin/python"), "dashboard/launch_run.py", "--condition", "full_ops",
                          "--run-dir", f"output/{rid}", "--llm", "standin",
                          "--governance", "policies/governance/approve_stadium.yaml",
                          "--intents", "policies/intents/downtown_day.yaml", "--pace", "2"],
                         cwd=HARNESS, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    return p, rid


async def gov_scene(s: Scene) -> None:
    """Intents on the KPI page, then the live run: the stadium approval, the operator approves, the Control page."""
    rid = s.extra["gov_run"]
    await s.line(0)
    await s.js("() => window.__d.scrollToEl('Intents over the day', 140, 1800)")
    await asyncio.sleep(2.0)
    await s.js("() => window.__d.hi('Intents over the day', 1, 6)")
    await s.line(1)
    await s.page.goto(f"{DASH}/?run={rid}#/main")
    await asyncio.sleep(1.5)
    # line 3 waits for the approval banner (it is normally up already: the run asks at its second step)
    for _ in range(120):
        if await s.js("() => !!window.__d.find('Approval needed')"):
            break
        await asyncio.sleep(0.5)
    await s.line(2)
    await s.js("() => window.__d.hi('Approval needed', 1, 4)")
    await s.js("() => window.__d.point('Approval needed', 300, 20)")
    await s.line(3)
    await s.js("() => window.__d.unhi()")
    box = s.page.get_by_placeholder("reason (required, logged)").first
    await s.js("() => window.__d.point('css:#govBanner input', 120, 18)")
    await asyncio.sleep(1.0)
    await box.click()
    await box.press_sequentially("Quiet night, no event at the stadium", delay=45)
    await asyncio.sleep(0.4)
    await s.js("() => window.__d.point('✓ Approve')")
    await asyncio.sleep(1.1)
    await s.page.get_by_role("button", name="✓ Approve").first.click()
    await asyncio.sleep(1.2)
    await s.line(4)
    await s.page.goto(f"{DASH}/?run={rid}#/gov")
    await asyncio.sleep(1.4)
    await s.js("() => window.__d.hi('Operator overrides', 1, 4)")
    await asyncio.sleep(2.6)
    await s.js("() => window.__d.hi('Audit chain', 1, 4)")
    await asyncio.sleep(1.0)
    await s.js("() => window.__d.hi('Audit log', 1, 4)")


async def networks_scene(s: Scene) -> None:
    """The Data explainer's pipeline, the live oCUDU day with its measured DU power, the twin's city, the users on
    the map while cells go to sleep in the evening, then the bridge card."""
    await s.line(0)
    await s.js("() => window.__d.hi('How the data is made', 1, 4)")
    await s.line(1)
    await s.page.goto(f"{DASH}/?run={RUN_OCUDU}#/main")
    await asyncio.sleep(1.8)
    await s.js("() => window.__d.scrollToEl('DU server CPU power', 300, 1500)")
    await asyncio.sleep(1.7)
    await s.js("() => window.__d.hi('DU server CPU power', 1, 4)")
    await s.line(2)
    await s.page.goto(f"{DASH}/?run={RUN_GEO}#/data")
    await asyncio.sleep(2.0)
    await s.js("() => window.__d.scrollToEl('The world', 90, 1800)")
    await s.line(3)
    await s.page.goto(f"{DASH}/?run={RUN_GEO}#/main")
    await asyncio.sleep(1.2)
    # 21:30 (step 86) and play at 1 step/s: the evening winds down and the capacity cells go to sleep
    await s.page.select_option("#pSpeed", "1")
    await s.js("""() => { const sl = document.getElementById('pSlider'); sl.value = 86;
                 sl.dispatchEvent(new Event('input', {bubbles: true})); sl.dispatchEvent(new Event('change', {bubbles: true})); }""")
    await asyncio.sleep(0.6)
    await s.page.click("#pPlay")
    await asyncio.sleep(1.0)
    await s.js("() => window.__d.hi('Network', 1, 2)")
    await s.line(4)
    await s.page.goto(f"file://{CARDS}/bridge.html")


async def record_scene(browser, sc: dict, extra: dict) -> None:
    vis = sc["visual"]
    # footage is laid out smaller and scaled up (still 1920 x 1080 pixels) so its text reads in the video
    w, h, dsf = (1920, 1080, 1) if vis.startswith("card:") else (1280, 720, 1.5) if vis.startswith("explainer:") \
        else (1600, 900, 1.2)
    page = await browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=dsf)
    await page.add_init_script(HELPERS)
    s = Scene(page, sc)
    s.extra = extra
    vis = sc["visual"]
    # the first view, loaded before the capture starts
    if vis.startswith("card:"):
        await s.goto(f"file://{CARDS}/{vis[5:]}.html", 0.6)
    elif vis.startswith("explainer:"):
        await s.goto(f"{EXPLAINER}#/t/{TRACE_AGENT}", 2.0)
    elif vis == "dash:governance_live":
        await s.goto(f"{DASH}/?run={RUN_INTENTS}#/kpi", 3.0)
    elif vis == "dash:geo_twin":
        await s.goto(f"{DASH}/?run={RUN_GEO}#/data", 4.0)
    task = asyncio.create_task(s.cap.run())
    await s.cap.started.wait()
    try:
        if vis.startswith("card:"):
            await card_scene(s, vis[5:])
        elif vis.startswith("explainer:"):
            await trace_scene(s)
        elif vis == "dash:governance_live":
            await gov_scene(s)
        elif vis == "dash:geo_twin":
            await networks_scene(s)
        await s.wait_until(s.next_t - GAP + TAIL)
    finally:
        s.cap.stop = True
        await task
        await page.close()
    (CLIPS / f"{sc['id']}.json").write_text(json.dumps(
        {"id": sc["id"], "starts": s.starts, "length": round(s.cap.frames / FPS, 3),
         "lines": [{"id": ln["id"], "say": ln["say"], "dur": ln["dur"]} for ln in sc["lines"]]}, indent=1))
    print(f"  -> {sc['id']}.mp4 {s.cap.frames / FPS:.1f}s")


async def main_async(only: set[str]) -> None:
    lines = json.loads((L.AUDIO / "lines.json").read_text())
    CLIPS.mkdir(parents=True, exist_ok=True)
    extra: dict = {}
    gov_proc = None
    async with async_playwright() as pw:
        browser = await pw.firefox.launch()
        try:
            for sc in lines["scenes"]:
                if only and sc["id"] not in only:
                    continue
                print(f"scene {sc['id']} ({sc['visual']})")
                if sc["visual"] == "dash:governance_live":
                    gov_proc, extra["gov_run"] = start_gov_run()
                    await asyncio.sleep(8)          # the run reaches its approval at the second step
                await record_scene(browser, sc, extra)
                if gov_proc:
                    os.killpg(gov_proc.pid, signal.SIGTERM)
                    gov_proc = None
        finally:
            if gov_proc:
                os.killpg(gov_proc.pid, signal.SIGTERM)
            await browser.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated scene ids")
    a = ap.parse_args()
    asyncio.run(main_async({x for x in a.only.split(",") if x}))


if __name__ == "__main__":
    main()
