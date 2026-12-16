"""Put the new chapter into the original video.

    python3 tools/assemble_update.py            # -> ../Agent Harness WI#2 MWC27 Demo - updated <date>.mp4 (+ .vtt)

1. Per scene: the narration clips laid at the times the recorder logged (out/clips/<id>.json) under that scene's
   picture (out/clips/<id>.mp4) -> out/chapter.mp4, the narration at TARGET_LUFS.
2. The original, cut at CUT (the end of the full-day comparison, before the benchmark slides): part A, the
   chapter, part B. The original is screen-recorded at a variable frame rate, 1920 x 1076, and quiet (-35 LUFS):
   it is made constant 30 fps, 1920 x 1080, and raised by ORIG_GAIN_DB (one gain, no compression; its peak
   stays below -1 dBFS). Its last frame is held to the end of its audio (the closing line runs past the picture).
3. Subtitles: the original captions (shifted after the cut) and the chapter's lines -> .vtt; and a timed script
   of the chapter (out/CHAPTER_TIMED.md).
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# the original video and the renders live outside the repository (large binaries): VIDEO_DIR, default ~/agentWI/AI RAN
SRC_DIR = Path(__import__("os").environ.get("VIDEO_DIR", str(Path.home() / "agentWI" / "AI RAN")))
SRC = SRC_DIR / "Agent Harness WI#2 MWC27 Demo.mov"
SRC_VTT = SRC_DIR / "Agent Harness WI#2 MWC27 Demo-en-US.vtt"
OUT = ROOT / "out"
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import scriptlib as L  # noqa: E402
CLIPS = L.CLIPS
AUDIO = L.AUDIO
VOICE_TAG = __import__("os").environ.get("VOICE_TAG", "george")
CUT = 438.0
ORIG_GAIN_DB = 15.0
TARGET_LUFS = -20.0
ORDER = ["new_title", "new_loop", "new_trace", "new_ops", "new_levers", "new_gov", "new_memory", "new_networks"]


def run(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(" ".join(cmd[:6]) + "...\n" + p.stderr[-2000:])
    return p.stderr


def dur(path: Path) -> float:
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "csv=p=0", str(path)]).decode().strip())


def lufs(path: Path) -> float:
    err = run(["ffmpeg", "-hide_banner", "-i", str(path), "-vn", "-af", "ebur128", "-f", "null", "-"])
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", err)[-1])


def scene_audio(meta: dict) -> Path:
    """The scene's narration: every line's clip delayed to its start, mixed, padded to the picture's length."""
    out = OUT / "tmp" / f"{meta['id']}_voice.wav"
    out.parent.mkdir(exist_ok=True)
    ins, parts = [], []
    for k, (ln, t) in enumerate(zip(meta["lines"], meta["starts"])):
        ins += ["-i", str(AUDIO / f"{ln['id']}.wav")]
        ms = int(round(t * 1000))
        parts.append(f"[{k}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={ms}|{ms}[a{k}]")
    n = len(meta["lines"])
    mix = "".join(f"[a{k}]" for k in range(n)) + f"amix=inputs={n}:normalize=0,apad,atrim=0:{meta['length']}[out]"
    run(["ffmpeg", "-hide_banner", "-y", *ins, "-filter_complex", ";".join(parts) + ";" + mix,
         "-map", "[out]", "-c:a", "pcm_s16le", str(out)])
    return out


def build_chapter() -> tuple[Path, list[dict]]:
    """The chapter's picture and narration, and its lines with their times in the chapter."""
    metas = [json.loads((CLIPS / f"{i}.json").read_text()) for i in ORDER]
    lst = OUT / "tmp" / "chapter.txt"
    (OUT / "tmp").mkdir(exist_ok=True)
    lst.write_text("".join(f"file '{CLIPS / (m['id'] + '.mp4')}'\n" for m in metas))
    alst = OUT / "tmp" / "chapter_audio.txt"
    alst.write_text("".join(f"file '{scene_audio(m)}'\n" for m in metas))
    voice = OUT / "tmp" / "chapter_voice.wav"
    run(["ffmpeg", "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(alst), "-c", "copy", str(voice)])
    gain = TARGET_LUFS - lufs(voice)
    chapter = L.OUTD / "chapter.mp4"
    run(["ffmpeg", "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(voice),
         "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-af", f"volume={gain:.2f}dB,alimiter=limit=0.89",
         "-c:a", "aac", "-b:a", "192k", "-shortest", str(chapter)])
    lines, off = [], 0.0
    for m in metas:
        clip_len = dur(CLIPS / f"{m['id']}.mp4")
        for ln, t in zip(m["lines"], m["starts"]):
            lines.append({"scene": m["id"], "t": off + t, "dur": ln["dur"], "say": ln["say"]})
        off += clip_len
    return chapter, lines


def vtt_time(t: float) -> str:
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def parse_vtt(text: str) -> list[tuple[float, float, str]]:
    def sec(x: str) -> float:
        h, m, s = x.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    cues = []
    for block in re.split(r"\n\s*\n", text):
        m = re.search(r"(\d+:\d+:[\d.]+) --> (\d+:\d+:[\d.]+)\n(.*)", block, re.S)
        if m:
            cues.append((sec(m.group(1)), sec(m.group(2)), m.group(3).strip()))
    return cues


def wrap(text: str, width: int = 62) -> str:
    """At most two subtitle rows, split at the space nearest the middle when the line is long."""
    if len(text) <= width:
        return text
    mid = len(text) // 2
    cut = min((i for i, c in enumerate(text) if c == " "), key=lambda i: abs(i - mid))
    return text[:cut] + "\n" + text[cut + 1:]


def main() -> None:
    t0 = time.time()
    chapter, lines = build_chapter()
    ch_len = dur(chapter)
    print(f"chapter {ch_len:.1f}s, {len(lines)} lines")

    # the original as constant 30 fps first: trimming its variable-rate stream directly misplaces the cut
    cfr = OUT / "tmp" / "orig_cfr.mkv"
    if not cfr.exists():
        run(["ffmpeg", "-hide_banner", "-y", "-i", str(SRC), "-vf",
             "fps=30,scale=1920:1080,setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=15",
             "-af", f"aresample=48000,volume={ORIG_GAIN_DB}dB", "-t", f"{dur(SRC) - 0.06:.2f}",
             "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-c:a", "pcm_s16le", str(cfr)])
    stamp = time.strftime("%Y-%m-%d")
    final = SRC_DIR / f"Agent Harness WI#2 MWC27 Demo - updated {stamp} {VOICE_TAG}.mp4"
    fc = (
        "[0:v]split=2[v0a][v0b];[0:a]asplit=2[a0a][a0b];"
        f"[v0a]trim=0:{CUT},setpts=PTS-STARTPTS[va];[a0a]atrim=0:{CUT},asetpts=PTS-STARTPTS[aa];"
        "[1:v]setpts=PTS-STARTPTS,fps=30,format=yuv420p[vc];[1:a]asetpts=PTS-STARTPTS,aresample=48000[ac];"
        f"[v0b]trim=start={CUT},setpts=PTS-STARTPTS[vb];[a0b]atrim=start={CUT},asetpts=PTS-STARTPTS[ab];"
        "[va][aa][vc][ac][vb][ab]concat=n=3:v=1:a=1[v][a]"
    )
    run(["ffmpeg", "-hide_banner", "-y", "-i", str(cfr), "-i", str(chapter), "-filter_complex", fc,
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "medium", "-crf", "18",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final)])
    print(f"-> {final.name} {dur(final):.1f}s ({time.time() - t0:.0f}s)")

    # subtitles: the original's (shifted after the cut) and the chapter's lines
    cues = []
    for a, b, txt in parse_vtt(SRC_VTT.read_text()):
        if a >= CUT:
            a, b = a + ch_len, b + ch_len
        cues.append((a, b, txt))
    for ln in lines:
        a = CUT + ln["t"]
        cues.append((a, a + ln["dur"], wrap(ln["say"])))
    cues.sort()
    vtt = final.with_suffix(".vtt")
    vtt.write_text("WEBVTT\n\n" + "\n".join(f"{vtt_time(a)} --> {vtt_time(b)}\n{t}\n" for a, b, t in cues))

    # the chapter's timed script, in the final video's time
    md = [f"# Inserted chapter: timed script ({stamp})", "",
          f"Inserted at {vtt_time(CUT)} into `{SRC.name}`; chapter length {ch_len:.1f} s; the original resumes at "
          f"{vtt_time(CUT + ch_len)}.", "", "| time | scene | narration |", "|---|---|---|"]
    md += [f"| {vtt_time(CUT + ln['t'])[3:11]} | {ln['scene']} | {ln['say']} |" for ln in lines]
    (L.OUTD / "CHAPTER_TIMED.md").write_text("\n".join(md) + "\n")
    print(f"-> {vtt.name}, out/CHAPTER_TIMED.md")


if __name__ == "__main__":
    main()
