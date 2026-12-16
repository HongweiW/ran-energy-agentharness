# v3: one agent chapter, the harness at work on the data

`~/agentWI/AI RAN/Agent Harness WI#2 MWC27 Demo - v3 <date> presenter-voice.mp4` (+ `.vtt`): the original video with **both**
agent chapters (the original 3:55-7:18 and the v2 "what's new" insert) replaced by one chapter (~3.9 min) recorded
on the harness dashboard. The intro and data chapter before it (0:00-3:54.6) and the benchmark slides and close
after it (from 7:18.35) are the original. See `../CHANGELOG.md` for the versions.

Scenes: intro, night (rules beyond load), morning (prediction), twin (impact of a change on the neighbours, 14:00),
loop (pre-check, rollback, the twin and its data), result. Current version: v3.1 (`VERSION` in `tools/assemble_v3.py`).

The chapter is two runs of the same weekday on the geo twin, replayed side by side and stepped together:

| side | run (harness `output/`) | what it is |
|---|---|---|
| left | `run_20261216_v3video_harness_all_data_geo` | full harness + ops layer, the certified catalog's data (maintenance schedule through its role), `policies/all_data.yaml`, rule stand-ins for the Planner / Validator |
| right | `run_20261216_v3video_load_only_geo` | Baseline A: sleep when PRB load is low, wake when high |

Day results (dashboard metrics, `compare.txt`): energy saved 17.0 kWh / 10.3 % vs 15.8 kWh / 9.7 %; sleep orders to
cells with an active alarm 0 vs 13; steps asleep inside a maintenance window 4 vs 28; users stranded (sum over
steps) 18 vs 67; QoS misses with cells asleep 0 vs 23 (both sides miss the target at the peaks, 22 vs 23 steps).

```bash
cd ..      # the harness repository root. 1. the runs (deterministic, ~15 s each)
export MOCK_RSG_MODEL=geo HARNESS_DATA_DIR=data/geo USE_MOCK_RSG=1 TRAFFIC_PROFILE=weekday PYTHONPATH=.
.venv/bin/python MWCvideo/v3/run_compare.py --side harness --run-dir output/run_20261216_v3video_harness_all_data_geo
.venv/bin/python MWCvideo/v3/run_compare.py --side load --run-dir output/run_20261216_v3video_load_only_geo
python3 MWCvideo/v3/tools/compare_runs.py output/run_20261216_v3video_harness_all_data_geo \
  output/run_20261216_v3video_load_only_geo --json MWCvideo/v3/compare.json > MWCvideo/v3/compare.txt

cd MWCvideo; export SCRIPT=v3/script/v3_script.md OUT_ROOT=v3/out TAKE=presenter
~/MWC27/ochestrator/demo_video/.venv-tts-ja/bin/python tools/tts_clone.py      # 2. voice (presenter clone; only changed lines)
(cd .. && .venv/bin/python dashboard/server.py --port 8190 &)   # 3. the dashboard ...
python3 -m http.server 8191 --bind 127.0.0.1 --directory v3/ui &                 #    ... and the split view's page
~/MWC27/ochestrator/.venv/bin/python v3/tools/record_v3.py [--only v3_night]      # 4. picture, real time (~4 min)
python3 v3/tools/assemble_v3.py                                                  # 5. -> the mp4, .vtt, out/presenter/CHAPTER_TIMED.md
```

- Words: `script/v3_script.md` (one YAML block per scene). Numbers spoken come from the runs; keep them in step
  with `compare.txt` if the runs change.
- Picture: `ui/compare.html` (split view; strips from `compare.json`), `tools/record_v3.py` (each scene's moves).
- Version: `VERSION` in `tools/assemble_v3.py` names the file and goes into the mp4's title/comment metadata.
- The Planner / Validator in the runs are the harness's rule stand-ins (no Nemotron endpoint on this machine);
  the narration speaks of the harness and its agents, not of a model's replies.
