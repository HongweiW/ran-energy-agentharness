"""Put the v3 agent chapter into the original video, in place of both agent chapters.

    cd MWCvideo      # in the harness repository
    SCRIPT=v3/script/v3_script.md OUT_ROOT=v3/out TAKE=presenter python3 v3/tools/assemble_v3.py

    original 0:00 - CUT_A        intro and the data chapter (unchanged)
    v3 chapter                   v3/out/<take>/chapter.mp4: the recorded scenes with their narration
    original CUT_B - end         the benchmark slides and the close (unchanged)

The original's 3:55-7:18 (the November harness against the twin baseline) is left out, and so is the v2 insert.
Output, next to the original: "Agent Harness WI#2 MWC27 Demo - v<VERSION> <date> <voice>.mp4" with its .vtt, and
v3/out/<take>/CHAPTER_TIMED.md (the chapter's lines in the final video's time). The version and the cuts are also
written into the mp4's metadata (title, comment).
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

V3 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V3.parent / "tools"))
import scriptlib as L  # noqa: E402
from assemble_update import (OUT, SRC, SRC_DIR, SRC_VTT, build_chapter, dur, parse_vtt, run,  # noqa: E402
                             vtt_time)
import assemble_update as A  # noqa: E402

VERSION = "3.1"
VOICE_TAG = os.environ.get("VOICE_TAG", "presenter-voice")
CUT_A = 234.6     # after "...the harness enables it even if the discovery misses it." (3:53.7); the old comparison
                  # slide is up from 3:54.67, so a later cut flashes it
CUT_B = 438.35    # the benchmark slide is up from 7:18.3; "We benchmark the pieces separately..." starts 7:18.9
ORDER = ["v3_intro", "v3_night", "v3_morning", "v3_twin", "v3_loop", "v3_result"]


def main() -> None:
    t0 = time.time()
    A.ORDER = ORDER
    chapter, lines = build_chapter()          # -> v3/out/<take>/chapter.mp4
    ch = dur(chapter)
    print(f"chapter {ch:.1f}s, {len(lines)} lines")
    cfr = OUT / "tmp" / "orig_cfr.mkv"        # the original at constant 30 fps, +15 dB (assemble_update.py makes it)
    if not cfr.exists():
        raise SystemExit(f"{cfr} missing: run tools/assemble_update.py once to make it")
    stamp = time.strftime("%Y-%m-%d")
    final = SRC_DIR / f"Agent Harness WI#2 MWC27 Demo - v{VERSION} {stamp} {VOICE_TAG}.mp4"
    fc = (
        "[0:v]split=2[v0a][v0b];[0:a]asplit=2[a0a][a0b];"
        f"[v0a]trim=0:{CUT_A},setpts=PTS-STARTPTS[va];[a0a]atrim=0:{CUT_A},asetpts=PTS-STARTPTS[aa];"
        "[1:v]setpts=PTS-STARTPTS,fps=30,format=yuv420p[vc];[1:a]asetpts=PTS-STARTPTS,aresample=48000[ac];"
        f"[v0b]trim=start={CUT_B},setpts=PTS-STARTPTS[vb];[a0b]atrim=start={CUT_B},asetpts=PTS-STARTPTS[ab];"
        "[va][aa][vc][ac][vb][ab]concat=n=3:v=1:a=1[v][a]"
    )
    comment = (f"v{VERSION} ({stamp}): one agent chapter recorded on the harness dashboard (geo twin, harness vs load "
               f"only) replaces the original 3:55-7:18 and the v2 insert; original 0:00-{CUT_A}s and {CUT_B}s-end kept")
    run(["ffmpeg", "-hide_banner", "-y", "-i", str(cfr), "-i", str(chapter), "-filter_complex", fc,
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
         "-metadata", f"title=Agent Harness WI#2 MWC27 Demo v{VERSION}", "-metadata", f"comment={comment}",
         str(final)])
    print(f"-> {final.name} {dur(final):.1f}s ({time.time() - t0:.0f}s)")

    # subtitles: the original's before CUT_A, the chapter's lines, the original's after CUT_B (shifted)
    shift = CUT_A + ch - CUT_B
    cues = []
    for a, b, txt in parse_vtt(SRC_VTT.read_text()):
        if b <= CUT_A + 0.05:
            cues.append((a, min(b, CUT_A), txt))
        elif a >= CUT_B - 0.05:
            cues.append((max(a, CUT_B) + shift, b + shift, txt))
    for ln in lines:
        a = CUT_A + ln["t"]
        cues.append((a, a + ln["dur"], A.wrap(ln["say"])))
    cues.sort()
    vtt = final.with_suffix(".vtt")
    vtt.write_text("WEBVTT\n\n" + "\n".join(f"{vtt_time(a)} --> {vtt_time(b)}\n{t}\n" for a, b, t in cues))

    md = [f"# v{VERSION} agent chapter: timed script ({stamp})", "",
          f"`{final.name}`: the original `{SRC.name}` 0:00-{vtt_time(CUT_A)}, this chapter ({ch:.1f} s), then the "
          f"original from {vtt_time(CUT_B)} (benchmark slides), which now starts at {vtt_time(CUT_A + ch)}. "
          f"Total {vtt_time(dur(final))}.", "", "| time | scene | narration |", "|---|---|---|"]
    md += [f"| {vtt_time(CUT_A + ln['t'])[3:11]} | {ln['scene']} | {ln['say']} |" for ln in lines]
    (L.OUTD / "CHAPTER_TIMED.md").write_text("\n".join(md) + "\n")
    print(f"-> {vtt.name}, {L.OUTD / 'CHAPTER_TIMED.md'}")


if __name__ == "__main__":
    main()
