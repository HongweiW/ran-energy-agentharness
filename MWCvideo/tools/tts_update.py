"""Narration for the inserted chapter with the MWC27 video's TTS (Kokoro-82M bm_george at 1.15x, Whisper read-back).

Run in the MWC27 TTS venv:  ~/MWC27/ochestrator/demo_video/.venv-tts/bin/python tools/tts_update.py [--force]
Writes out/audio/<id>.wav (only lines not made yet) and out/audio/lines.json: per scene and line the clip, its
duration and its read-back score (a score below 0.85 is flagged for a listen).
"""
from __future__ import annotations
import argparse, importlib.util, json, sys
from pathlib import Path
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scriptlib as L  # noqa: E402

MWC_TTS = Path.home() / "MWC27/ochestrator/demo_video/tools/tts.py"


def load_mwc_tts():
    """The MWC27 tts module, imported from its file (it imports its own script.py from its folder)."""
    sys.path.insert(0, str(MWC_TTS.parent))
    spec = importlib.util.spec_from_file_location("mwc_tts", MWC_TTS)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    T = load_mwc_tts()
    voice, speed = T.VOICE, T.SPEED
    L.AUDIO.mkdir(parents=True, exist_ok=True)
    v = None
    out = []
    for sc in L.scenes():
        rows = []
        for ln in sc["lines"]:
            lid = L.line_id(ln["spoken"], voice, speed)
            wav_p = L.AUDIO / f"{lid}.wav"
            meta_p = L.AUDIO / f"{lid}.json"
            if a.force or not wav_p.exists():
                v = v or T.Voice(voice, speed, check=True)
                wav, score = v.say(ln["spoken"])
                sf.write(wav_p, wav, T.SR)
                meta_p.write_text(json.dumps({"score": round(score, 3)}))
            info = sf.info(wav_p)
            score = json.loads(meta_p.read_text())["score"]
            rows.append({"id": lid, "say": ln["say"], "do": ln.get("do"), "dur": round(info.duration, 3),
                         "score": score})
            flag = "  <-- LISTEN" if score < 0.85 else ""
            print(f"{sc['id']:13s} {info.duration:5.1f}s {score:.2f}  {ln['say'][:70]}{flag}")
        out.append({"id": sc["id"], "visual": sc["visual"], "lines": rows})
    (L.AUDIO / "lines.json").write_text(json.dumps({"voice": voice, "speed": speed, "scenes": out}, indent=1))
    tot = sum(r["dur"] for s in out for r in s["lines"])
    print(f"total speech {tot:.1f}s in {sum(len(s['lines']) for s in out)} lines")


if __name__ == "__main__":
    main()
