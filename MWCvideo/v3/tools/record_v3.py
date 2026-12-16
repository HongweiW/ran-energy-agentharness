"""Record the v3 agent chapter, one clip per scene, in real time (Firefox headless -> ffmpeg).

    cd MWCvideo      # in the harness repository
    SCRIPT=v3/script/v3_script.md OUT_ROOT=v3/out TAKE=presenter ~/MWC27/ochestrator/.venv/bin/python v3/tools/record_v3.py [--only v3_night]

Needs the harness dashboard on DASH (default :8190) and the two runs (v3/run_compare.py), and the narration first
(tools/tts_clone.py with the same SCRIPT / OUT_ROOT / TAKE): each line starts when the previous one has been spoken.

Scenes with visual `compare` are the split view (v3/ui/compare.html: the dashboard on both runs, stepped together);
`harness` is the dashboard on the harness run alone. The dashboard's own header, run bar and playback bar are hidden:
the recorder moves the day itself, the same step on both sides.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright

V3 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V3.parent / "tools"))
import scriptlib as L  # noqa: E402
from record_update import FPS, GAP, HELPERS, LEAD, TAIL, Capture  # noqa: E402

CLIPS = L.CLIPS
DASH = os.environ.get("DASH", "http://127.0.0.1:8190")
RUN_H = "run_20261216_v3video_harness_all_data_geo"
RUN_L = "run_20261216_v3video_load_only_geo"
COMPARE = f"{os.environ.get('UI', 'http://127.0.0.1:8191')}/compare.html?h={RUN_H}&l={RUN_L}&dash={DASH}"
DATA = json.loads((V3 / "compare.json").read_text())
CHROME_CSS = "header.top, .runbar, .play { display: none !important; } body { padding-top: 0 !important; }"
SET_STEP = """i => { const sl = document.getElementById('pSlider'); if (!sl) return false; sl.value = i;
  sl.dispatchEvent(new Event('input', {bubbles: true})); sl.dispatchEvent(new Event('change', {bubbles: true})); return true; }"""


class Scene:
    """One scene's recording: the page, its capture, the line clock, and the dashboard frames it steps."""

    def __init__(self, page, sc: dict):
        self.page, self.sc = page, sc
        self.cap = Capture(page, CLIPS / f"{sc['id']}.mp4")
        self.starts: list[float] = []
        self.next_t = LEAD
        self.frames: list = []           # the dashboard frames (left, right) or [page.main_frame]
        self.cur = 0
        self.player: asyncio.Task | None = None

    async def wait_until(self, t: float) -> None:
        d = t - self.cap.now()
        if d > 0:
            await asyncio.sleep(d)

    async def line(self, i: int) -> dict:
        await self.wait_until(self.next_t)
        t = self.cap.now()
        self.starts.append(round(t, 3))
        ln = self.sc["lines"][i]
        self.next_t = t + ln["dur"] + GAP
        print(f"  {t:6.2f}s  line {i + 1}: {ln['say'][:60]}", flush=True)
        return ln

    def line_left(self) -> float:
        """Seconds until the current line has been spoken."""
        return max(0.5, self.next_t - GAP - self.cap.now())

    async def step(self, i: int) -> None:
        self.cur = i
        for f in self.frames:
            await f.evaluate(SET_STEP, i)
        if self.page.main_frame not in self.frames:
            await self.page.evaluate("i => window.show(i)", i)

    async def play(self, a: int, b: int, secs: float) -> None:
        """Step from a to b, evenly over secs, in the background (the lines go on meanwhile)."""
        await self.stop_play()

        async def run():
            n = max(1, b - a)
            for k in range(n + 1):
                await self.step(a + k)
                if k < n:
                    await asyncio.sleep(secs / n)
        self.player = asyncio.create_task(run())

    async def stop_play(self) -> None:
        if self.player:
            await self.player
            self.player = None

    async def hl(self, *ids: str) -> None:
        """Outline elements of the split view's own page (labels, strips)."""
        await self.page.evaluate("ids => window.hl(ids)", list(ids))

    async def fhi(self, side: int, text: str, up: int = 1, pad: int = 6) -> bool:
        """Outline an element in a dashboard frame (0 left / 1 right), found by the start of its text."""
        return await self.frames[side].evaluate("([t, u, p]) => window.__d.hi(t, u, p)", [text, up, pad])

    async def fring(self, side: int, label: str, dy: float = -42, r: float = 62) -> bool:
        """Ring a site on the dashboard's map: a circle around its centre, found from its label (the label sits
        under the site, dy above it)."""
        return await self.frames[side].evaluate("""([label, dy, r]) => {
          const t = [...document.querySelectorAll('svg text')].find(e => e.textContent.trim() === label);
          if (!t) return false; const b = t.getBoundingClientRect();
          const cx = b.left + b.width / 2 + scrollX, cy = b.top + dy + scrollY;
          const d = document.createElement('div'); d.className = '__hi';
          Object.assign(d.style, {position: 'absolute', left: (cx - r) + 'px', top: (cy - r) + 'px', width: 2 * r + 'px',
            height: 2 * r + 'px', borderRadius: '50%', border: '5px solid #f4511e', boxShadow: '0 0 0 8px rgba(244,81,30,.18)',
            zIndex: 2147483646, pointerEvents: 'none'});
          document.body.appendChild(d); return true; }""", [label, dy, r])

    async def funhi(self) -> None:
        for f in self.frames:
            await f.evaluate("() => window.__d.unhi()")


async def dash_ready(frame) -> None:
    """Wait until the dashboard in this frame has loaded its run (its slider has the day), then hide its chrome."""
    for _ in range(120):
        try:
            if await frame.evaluate("() => !!document.getElementById('pSlider') && +document.getElementById('pSlider').max > 0"):
                break
        except Exception:            # still navigating
            pass
        await asyncio.sleep(0.25)
    await frame.add_style_tag(content=CHROME_CSS)


# ---- the scenes ---------------------------------------------------------------------------------------------
async def intro(s: Scene) -> None:
    await s.step(0)
    await s.line(0)
    await s.line(1)
    await s.hl("labL")
    await s.line(2)
    await s.hl("labR")
    await asyncio.sleep(s.line_left())
    await s.hl()


async def night(s: Scene) -> None:
    await s.line(0)                                                   # 00:00: load sleeps 20 at once
    await s.fhi(1, "Capacity cells asleep", 1)
    await s.line(1)                                                   # three alarmed cells: held / slept
    await s.funhi()
    await s.hl("gFault", "bFault")
    ln = await s.line(2)                                              # the night goes on, a few at a time
    await s.hl()
    await s.play(0, 11, ln["dur"] + 0.3)
    await s.stop_play()
    await s.line(3)                                                   # 02:45: maintenance windows
    await s.hl("gMaint")
    await s.frames[0].evaluate("() => window.__d.scrollToEl('Decisions', 30, 1400)")
    await asyncio.sleep(1.5)
    await s.fhi(0, "wake gNB05/C1", 1, 3)
    await asyncio.sleep(1.6)
    await s.fhi(0, "wake gNB04/C1", 1, 3)
    await asyncio.sleep(1.2)
    await s.fhi(0, "wake gNB03/C3", 1, 3)
    await s.line(4)
    await s.funhi()
    await s.frames[0].evaluate("() => window.__d.scrollTo(0, 1200)")
    await s.hl("bMaint")
    await s.line(5)                                                   # services and terminals
    await s.hl("gServ")
    await asyncio.sleep(s.line_left())
    await s.hl()


async def morning(s: Scene) -> None:
    ln = await s.line(0)
    await s.play(18, 26, ln["dur"] + 0.4)                             # 04:30 -> 06:30
    ln = await s.line(1)                                              # deep sleep overnight
    await s.hl("gDeep")
    await s.stop_play()
    await s.play(26, 28, ln["dur"] * 0.6)
    ln = await s.line(2)                                              # 07:00 -> 07:45: the forecast wakes
    await s.stop_play()
    await s.hl("gSurge")
    await s.play(28, 31, ln["dur"] + 0.5)
    await s.stop_play()
    await s.line(3)                                                   # load waits
    await s.hl()
    await s.play(31, 32, 1.5)
    await s.stop_play()
    await s.line(4)                                                   # 08:00 on the right
    await s.fhi(1, "Capacity cells asleep", 1)
    await asyncio.sleep(1.6)
    await s.fhi(1, "Throughput per user", 1)
    await s.hl("bUns")
    await s.line(5)                                                   # the harness, awake
    await s.funhi()
    await s.hl()
    await s.fhi(0, "Capacity cells asleep", 1)
    await asyncio.sleep(s.line_left())
    await s.funhi()


# the 14:00 step (index 56): load only sleeps gNB03/C1 at 11 % load and its neighbours fill up; the harness's
# load-shift check (the twin's map of where a sleeping cell's users go) predicted gNB03/C2 at 106 % and kept it on.
# The numbers are the runs' own: the harness's tool context for that step, the load-only run's PRB before and after.
TWIN_LEFT = ('<span class="chip hold" id="nTwin"><b>Twin, before sleeping gNB03/C1 (11 % load):</b> '
             'gNB03/C2 → 106 %, gNB01/C1 → 100 % · overload risk → kept awake</span>')
TWIN_RIGHT_1 = '<span class="chip bad" id="nSleep"><b>Slept gNB03/C1</b> N1 PRB 11 % &lt; 15 %</span>'
TWIN_RIGHT_2 = (TWIN_RIGHT_1 + '<span class="chip bad" id="nImpact"><b>Neighbours after:</b> '
                'gNB03/C2 52 → 100 %, gNB03/C3 56 → 100 %</span>')


async def twin(s: Scene) -> None:
    await s.line(0)
    await s.play(52, 56, 3.0)
    await s.stop_play()
    await s.line(1)                                                   # load only sleeps the 11 % cell
    await s.page.evaluate("([l, r]) => window.note(l, r)", ["", TWIN_RIGHT_1])
    await s.step(56)
    await s.hl("nSleep")
    await s.fhi(1, "sleep gNB03/C1", 1, 3)
    await s.line(2)                                                   # its neighbours fill up
    await s.funhi()
    await s.page.evaluate("([l, r]) => window.note(l, r)", ["", TWIN_RIGHT_2])
    await s.step(56)
    await s.hl("nImpact")
    await s.fring(1, "gNB03")
    await s.line(3)                                                   # the harness asked the twin
    await s.funhi()
    await s.page.evaluate("([l, r]) => window.note(l, r)", [TWIN_LEFT, TWIN_RIGHT_2])
    await s.step(56)
    await s.hl("nTwin")
    await s.fring(0, "gNB03")
    await asyncio.sleep(s.line_left())
    await s.funhi()


async def loop(s: Scene) -> None:
    await s.step(86)                                                  # 21:30
    await s.line(0)
    await s.fhi(0, "Closed loop this step", 1, 6)
    await s.line(1)                                                   # Sim 1 pre-check rejects
    await s.funhi()
    await s.fhi(0, "Sim 1 twin", 1, 4)
    await asyncio.sleep(2.4)
    await s.funhi()
    await s.fhi(0, "rejected set gNB02/C1", 1, 3)
    await s.line(2)                                                   # 21:00: the rollback
    await s.funhi()
    await s.step(84)
    await asyncio.sleep(1.0)
    await s.fhi(0, "wake gNB02/C1", 1, 3)
    ln = await s.line(3)                                              # the twin: users on the map, evening
    await s.funhi()
    await s.play(68, 76, ln["dur"] + 0.5)                             # 17:00 -> 19:00
    await asyncio.sleep(1.0)
    await s.fhi(0, "Network", 1, 2)
    await s.stop_play()
    await s.line(4)                                                   # what it learns flows back: traffic view
    await s.funhi()
    await s.page.goto(f"{DASH}/?run={RUN_H}#/traffic")
    await dash_ready(s.page.main_frame)
    await s.page.main_frame.evaluate(SET_STEP, 76)
    await asyncio.sleep(1.2)
    await s.page.evaluate("() => window.__d.scrollToEl('Who moved between cells', 90, 1600)")
    await asyncio.sleep(1.8)
    await s.fhi(0, "Who moved between cells", 1, 4)


async def result(s: Scene) -> None:
    await s.step(80)
    await s.line(0)
    await s.play(80, 95, 2.2)
    await s.stop_play()
    await s.line(1)
    await s.hl("totR")
    await s.line(2)
    await s.hl("totL")
    await s.line(3)
    await s.hl()
    await s.fhi(0, "Energy saved so far", 1)
    await s.fhi(1, "Energy saved so far", 1)
    await s.line(4)
    await s.funhi()


SCENES = {"v3_intro": intro, "v3_night": night, "v3_morning": morning, "v3_twin": twin, "v3_loop": loop,
          "v3_result": result}
FIRST_STEP = {"v3_intro": 0, "v3_night": 0, "v3_morning": 18, "v3_twin": 52, "v3_loop": 86, "v3_result": 80}


async def record_scene(browser, sc: dict) -> None:
    split = sc["visual"] == "compare"
    if split:
        page = await browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
    else:   # the dashboard alone, laid out at 1600 x 900 and scaled up
        page = await browser.new_page(viewport={"width": 1600, "height": 900}, device_scale_factor=1.2)
    await page.add_init_script(HELPERS)
    s = Scene(page, sc)
    if split:
        await page.goto(COMPARE)
        await page.wait_for_load_state("load")
        await page.evaluate("d => window.setData(d)", DATA)
        for _ in range(80):
            s.frames = [f for f in page.frames if f != page.main_frame and (RUN_H in f.url or RUN_L in f.url)]
            if len(s.frames) == 2:
                break
            await asyncio.sleep(0.25)
        s.frames.sort(key=lambda f: 0 if RUN_H in f.url else 1)
        for f in s.frames:
            await dash_ready(f)
    else:
        await page.goto(f"{DASH}/?run={RUN_H}#/main")
        await page.wait_for_load_state("load")
        s.frames = [page.main_frame]
        await dash_ready(page.main_frame)
    await s.step(FIRST_STEP[sc["id"]])
    await asyncio.sleep(2.5)
    task = asyncio.create_task(s.cap.run())
    await s.cap.started.wait()
    try:
        await SCENES[sc["id"]](s)
        await s.stop_play()
        await s.wait_until(s.next_t - GAP + TAIL)
    finally:
        s.cap.stop = True
        await task
        await page.close()
    (CLIPS / f"{sc['id']}.json").write_text(json.dumps(
        {"id": sc["id"], "starts": s.starts, "length": round(s.cap.frames / FPS, 3),
         "lines": [{"id": ln["id"], "say": ln["say"], "dur": ln["dur"]} for ln in sc["lines"]]}, indent=1))
    print(f"  -> {sc['id']}.mp4 {s.cap.frames / FPS:.1f}s", flush=True)


async def main_async(only: set[str]) -> None:
    lines = json.loads((L.AUDIO / "lines.json").read_text())
    CLIPS.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        browser = await pw.firefox.launch()
        try:
            for sc in lines["scenes"]:
                if only and sc["id"] not in only:
                    continue
                print(f"scene {sc['id']} ({sc['visual']})", flush=True)
                await record_scene(browser, sc)
        finally:
            await browser.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated scene ids")
    a = ap.parse_args()
    asyncio.run(main_async({x for x in a.only.split(",") if x}))


if __name__ == "__main__":
    main()
