"""Narration in the original presenter's own voice (approved by them): Qwen3-TTS Base voice clone from
voices/presenter.wav (0:46.1-0:59.9 of the original) + voices/presenter.txt, natural pace, Whisper read-back.

    TAKE=presenter ~/MWC27/ochestrator/demo_video/.venv-tts-ja/bin/python tools/tts_clone.py
Writes out/presenter/audio/<id>.wav and lines.json (same format as tts_update.py).
"""
from __future__ import annotations
import difflib, json, os, sys
from pathlib import Path
import numpy as np, soundfile as sf, torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scriptlib as L  # noqa: E402
sys.path.insert(0, str(Path.home() / "MWC27/ochestrator/demo_video/tools"))
import tts as T  # noqa: E402  (trim, letters, WORDS, sub)

VOICE = "qwen-clone:presenter"
SPEED = 1.0
REF = L.ROOT / "voices" / "presenter"


def main() -> None:
    from qwen_tts import Qwen3TTSModel
    import whisper, torchaudio
    model = Qwen3TTSModel.from_pretrained("Qwen/Qwen3-TTS-12Hz-1.7B-Base", device_map="cuda:0", dtype=torch.bfloat16)
    prompt = model.create_voice_clone_prompt(ref_audio=str(REF) + ".wav", ref_text=Path(str(REF) + ".txt").read_text().strip())
    asr = whisper.load_model("large-v3-turbo")
    L.AUDIO.mkdir(parents=True, exist_ok=True)
    out = []
    for sc in L.scenes():
        rows = []
        for ln in sc["lines"]:
            lid = L.line_id(ln["spoken"], VOICE, SPEED)
            wp, mp = L.AUDIO / f"{lid}.wav", L.AUDIO / f"{lid}.json"
            if not wp.exists():
                words = T.sub(ln["spoken"], T.WORDS)
                best = None
                for attempt in range(3):            # sampled: keep the best read-back of up to 3 takes
                    torch.manual_seed(int(lid, 16) % 2**31 + attempt)
                    wavs, sr = model.generate_voice_clone(text=words, language="English", voice_clone_prompt=prompt)
                    wav = np.asarray(wavs[0], dtype=np.float32)
                    if sr != T.SR:
                        wav = torchaudio.functional.resample(torch.from_numpy(wav), sr, T.SR).numpy()
                    wav = T.trim(wav)
                    w16 = torchaudio.functional.resample(torch.from_numpy(wav), T.SR, 16000).numpy()
                    heard = asr.transcribe(w16, language="en", fp16=True)["text"]
                    score = difflib.SequenceMatcher(None, T.letters(heard), T.letters(words), autojunk=False).ratio()
                    if best is None or score > best[1]:
                        best = (wav, score)
                    if score >= 0.95:
                        break
                wav, score = best
                sf.write(wp, (wav / (np.abs(wav).max() or 1) * 0.89).astype(np.float32), T.SR)
                mp.write_text(json.dumps({"score": round(score, 3)}))
            d = sf.info(wp).duration
            score = json.loads(mp.read_text())["score"]
            rows.append({"id": lid, "say": ln["say"], "do": ln.get("do"), "dur": round(d, 3), "score": score})
            print(f"{sc['id']:13s} {d:5.1f}s {score:.2f}  {ln['say'][:70]}{'  <-- LISTEN' if score < 0.85 else ''}", flush=True)
        out.append({"id": sc["id"], "visual": sc["visual"], "lines": rows})
    (L.AUDIO / "lines.json").write_text(json.dumps({"voice": VOICE, "speed": SPEED, "scenes": out}, indent=1))
    print(f"total speech {sum(r['dur'] for s in out for r in s['lines']):.1f}s")


if __name__ == "__main__":
    main()
