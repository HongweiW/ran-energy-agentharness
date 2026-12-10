# Harness explainer

A local web page that runs one 15-minute step of the full harness live, then lets you walk through
how that step was decided. It shows every message between the actors. For each one it shows where
the data came from (a synthetic file, the traffic schedule, or the oCUDU DU's reports), which rule
decided and where that rule is in the code, and the exact prompt and reply of each LLM.

The demo dashboard (`dashboard/`) plays whole days. The explainer runs only the time points where
a decision is made, one scenario at a time.

```bash
~/agentran/ocudu_demo/scripts/llm.sh up        # Nemotron on vLLM, :8000 (LLM_HF_HOME=~/LLMModelsHW/ai_models)
ocudu_rsg/run/run.sh up                        # only for the oCUDU scenarios
python -m ocudu_rsg.build_data                 # once: data/ocudu, the tools' data for the oCUDU topology
.venv/bin/python explainer/server.py           # http://127.0.0.1:8091
```

## Saved snapshot (no server)

`docs/HARNESS_MESSAGE_FLOW.html` is the same explainer as one self-contained file. It embeds the last
finished run of each scenario on each network, so every step and message page opens from disk, with
no server, LLM or oCUDU. Run live is hidden. Rebuild it after new runs:

```bash
.venv/bin/python -m explainer.export        # → docs/HARNESS_MESSAGE_FLOW.html
```

## Layers

| Page | Shows |
|---|---|
| `#/` scenarios | 12 scenarios in four groups (sleep, don't sleep, wake, Planner deviations). Pick the network (VIAVI mock or oCUDU live) at the top. **Run live** starts the step. The card shows whether its case happened the last time it ran |
| `#/t/<id>` step | a sequence diagram of the step: Runner, Tools, Guidance, Planner, Harness rules, network (and the twin on oCUDU), Validator. Arrows are coloured by what decides there: DATA, NETWORK, CODE RULE or LLM. The diagram fills in live while the step runs |
| `#/t/<id>/<stage>` stage | one message, worked through: a small data-path diagram, the source file and its provenance, the values at each stage, each rule with its condition, the values it read, what it gave, and its `file:line` with the code, and for the LLMs the system prompt, user message, reasoning (streamed) and the parsed answer |

## Scenarios

| # | Case | Time | How it is produced |
|---|---|---|---|
| 1 | night sleep approved | 02:00 | natural |
| 2 | peak price widens the PRB gate 12% → 25% | 10:00 | natural (energy_pricing.csv peak tier) |
| 3 | Validator vetoes after Sim 1 predicts a drop | 02:00 | **staged**: Sim 1 throughput set to 90% of the intent |
| 4 | busy cells stay awake (PRB above the gate) | 09:30 | natural |
| 5 | throughput guard | 18:30 | natural on the mock; on oCUDU the intent is raised (staged) because the network keeps its headroom |
| 6 | active alarm blocks a sleep | 06:45 | natural (faults.csv, cell 0) |
| 7 | interference: a neighbour would overload | 14:00 | **staged**: one neighbour's N1 PRB raised so the shifted load passes 85% |
| 8 | surge forecast: wake before the ramp | 07:30 | natural; cells asleep at the start |
| 9 | QoS below intent: reactive wake | 18:30 | natural on the mock; intent raised on oCUDU (staged) |
| 10 | maintenance window: certified must-wake | 01:00 | natural (maintenance_windows.csv, cell 1; bound through the catalog) |
| 11 | Planner sleeps a non-candidate | 10:00 | **staged**: one sleep added to the Planner's parsed answer |
| 12 | Planner returns nothing: fallback | 02:00 | **staged**: the Planner's reply is `[]` (no call) |

A staged input is changed in memory only. The trace says what was changed, where, and from what to
what, and every page of that step shows it. No file in `data/` is edited.

## How it works

`server.py` starts `step.py` in its own process for each step. The tools fix their data folder when
they are imported, so the mock (`data/synthetic`) and oCUDU (`data/ocudu`) cannot share a process.
`step.py` runs the harness unchanged: `make_sim_fns`, `AgentHarness.run_iteration`, the five tools,
the prompts, and the mock or oCUDU. It wraps functions at runtime to record what they read and
returned: `agent.harness.assemble / plan / validate`, the tool queries, the simulators, the oCUDU
transport, `parse_reports`, the twin, and the LLM. It writes the trace to
`output/explainer/<id>.json` after every change, and the page polls that file.

The LLM wrapper sends the same request that `experiments/common.get_llm`'s ChatOpenAI would
(temperature 0.1, `LLM_MAX_TOKENS` 8192), but streams it and also records the reasoning that vLLM
returns separately. The harness gets only the content, as it does in a real run.

Two things are recomputed by the explainer, because they are inline code in the harness: the
per-cell guidance breakdown (`agent/context.assemble`) and the chain of harness rules between the
Planner and Sim 1 (`AgentHarness.run_iteration`). Each page checks its recomputation against what
the harness actually returned and says **match** or **MISMATCH**. A mismatch means the explainer's
copy of the rules is out of date with the harness.

Code references are resolved from the code on disk each time a step runs: functions with `inspect`,
and rules by a line of text they contain. A reference that can no longer be found shows a warning
rather than a wrong line.

Only one step runs at a time, because there is one oCUDU network and one GPU. A step takes about
10–25 s on the mock and 1–1.5 min on live oCUDU.
