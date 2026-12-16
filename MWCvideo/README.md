# MWCvideo: the WI#2 MWC27 demo video

The pipeline that renders the harness demo video: narration (presenter voice clone), screen recordings of the
dashboard, and assembly with the original recording. Versions: `CHANGELOG.md`. **Current: v3** (`v3/README.md`).

The original video and every render live outside the repository, in `~/agentWI/AI RAN/` (`VIDEO_DIR` to change it);
`out/`, `v3/out/` (audio, clips, temp files) and the presenter's reference voice `voices/presenter.wav` are not in git.

| folder | what |
|---|---|
| `v3/` | the current agent chapter: two geo-twin runs side by side (`run_compare.py`, `ui/compare.html`, `tools/`) |
| `script/`, `cards/`, `tools/` | v2 (the "what's new" insert), and the shared helpers v3 uses (`scriptlib.py`, `tts_clone.py`, `record_update.py`, `assemble_update.py`) |
| `voices/` | the presenter's reference clip and its transcript, for the voice clone |

---

## v2: inserted chapter, what's new in the agent harness

> **Superseded by v3** (`v3/README.md`, `CHANGELOG.md`): one agent chapter recorded on the dashboard replaces both
> the original agent chapters and this insert. This folder's v2 pipeline is kept as it was.

Adds a ~3.6 min chapter to `$VIDEO_DIR/Agent Harness WI#2 MWC27 Demo.mov` at 7:18.0 (after the full-day comparison,
before the benchmark slides). Output: `$VIDEO_DIR/Agent Harness WI#2 MWC27 Demo - updated <date>.mp4` + `.vtt`.

Edit the words in `script/update_script.md` (one YAML block per scene), then:

```bash
~/MWC27/ochestrator/demo_video/.venv-tts/bin/python tools/tts_update.py      # 1. voice: Kokoro bm_george 1.15x + Whisper check (only changed lines)
(cd .. && .venv/bin/python dashboard/server.py --port 8190 &)   # dashboard for the footage
~/MWC27/ochestrator/.venv/bin/python tools/record_update.py [--only new_gov]  # 2. picture, real time, one clip per scene
python3 tools/assemble_update.py                                              # 3. chapter + original -> mp4, vtt, out/CHAPTER_TIMED.md
```

- Cards: `cards/*.html` (the original deck's look); footage: the harness dashboard (light theme) and the explainer
  snapshot `docs/HARNESS_MESSAGE_FLOW_V2.html`. The governance scene starts its own stand-in run on the geo twin
  (stadium on approval) and clicks Approve on camera; delete `output/run_*_video_governance` in the harness after.
- The original is converted to constant 30 fps (`out/tmp/orig_cfr.mkv`) before cutting: it is variable-rate, and
  trimming it directly misplaced the cut. Its audio is raised +15 dB (it was -35 LUFS) to match the narration (-20).
- Sources for the numbers on the cards: `explainer/scenarios.py` WHATS_NEW, `docs/COMMERCIAL_OPS.md`.

## Presenter-voice take (the default since 2026-12-16)

The chapter in the original presenter's own voice (approved by them): Qwen3-TTS voice clone from
`voices/presenter.wav` (0:46.1–0:59.9 of the original) + `voices/presenter.txt`. Each take has its own folder (`TAKE`):

```bash
TAKE=presenter ~/MWC27/ochestrator/demo_video/.venv-tts-ja/bin/python tools/tts_clone.py
TAKE=presenter ~/MWC27/ochestrator/.venv/bin/python tools/record_update.py
TAKE=presenter VOICE_TAG=presenter-voice python3 tools/assemble_update.py
```
