# Harness explainer (v2)

A local web page that runs one 15-minute step of the full harness live, then lets you walk through how that
step was decided. It shows every message between the actors. For each message it shows where the data came
from, which rule or model decided and where that rule is in the code, and the exact prompt and reply of each
LLM. **NEW** chips mark everything added since the baseline harness of Dec 10 (commit `fc6d03a`). The
**What's new** page lists each change, what the baseline did instead, and the steps that show it.

The first explainer, recorded on the baseline, is kept as `docs/HARNESS_MESSAGE_FLOW.html`. This one is
`docs/HARNESS_MESSAGE_FLOW_V2.html`.

```bash
~/agentran/ocudu_demo/scripts/llm.sh up        # Nemotron on vLLM, :8000
ocudu_rsg/run/run.sh up                        # only for the oCUDU scenarios (not alongside MWC27 or tmexp)
python -m ocudu_rsg.build_data                 # once: data/ocudu, the tools' data for the oCUDU topology
.venv/bin/python explainer/server.py           # http://127.0.0.1:8091
```

`EXPLAINER_STANDIN=1` runs the explained step with the stand-in Planner and Validator instead of Nemotron. Use
it to check the explainer itself in seconds. The **geo twin** variant runs the mock on the geo twin (`MOCK_RSG_MODEL=geo`, tools on `data/geo` when
`python -m geo_twin.build_data` has built it). It needs no other service. `EXPLAINER_OCUDU_FAKE=1` runs the oCUDU variant on the fake
transport.

## Saved snapshot (no server)

```bash
.venv/bin/python -m explainer.export --out docs/HARNESS_MESSAGE_FLOW_V2.html
```

The export embeds the last finished run of each scenario on each network in one file. Every page opens from
disk, without the server, the LLM or oCUDU. Run live is hidden in the snapshot.

## Layers

| Page | Shows |
|---|---|
| `#/` scenarios | 24 scenarios in six groups: cells put to sleep, a rule keeps a cell awake, cells woken, held by operations, governance or coordination, the geo twin, and the models. Pick the network (VIAVI mock, oCUDU live or the geo twin) at the top; the geo twin's own group shows on that network only. **Run live** starts the step. Each card shows the changes it demonstrates and what its last run observed |
| `#/new` what's new | each change since the baseline: what it adds, what the baseline did, its rule ids and files, and links to the steps that show it |
| `#/t/<id>` step | the actors' roles, then a sequence diagram over ten lanes: Runner, Network, Ops layer, Tools & sources, Policy engine, Harness (orchestrator), Planner, Sim 1, Validator, Governance. An arrow is a call from the caller to the actor doing the work; a dashed grey arrow is a result handed back, so each arrow starts where the last one ended. Arrows are coloured by what decides there (DATA, NETWORK, CODE RULE, LLM); a stage added since the baseline says NEW |
| `#/t/<id>/<stage>` stage | one message, worked through: data paths, the values, each rule with its condition, inputs, result and `file:line`, the ops layer's chain of holds, the chain of harness rules from the Planner's answer to Sim 1, and for the LLMs the system prompt, user message, reasoning (streamed) and parsed answer |

## Scenarios

Each scenario runs a short **lead-in** first with the stand-in Planner and Validator. The lead-in brings the
network and the ops layer to the explained step: hysteresis streaks, cells asleep and their depth. A gap in
the lead-in's times is a **clock jump**: the steps between are not run. The trace records the jump as staged.

| # | Case | Time | How it is produced |
|---|---|---|---|
| 1 | night: sleeps approved, deep, a few at a time | 00:15 | natural (lead-in 00:00) |
| 2 | peak price widens the PRB gate (the baseline's behaviour) | 10:00 | natural, with `widen_gate_at_peak` switched on |
| 3 | Validator vetoes after Sim 1 predicts a drop | 00:15 | **staged**: Sim 1 throughput set to 90% of the intent |
| 4 | busy cells stay awake (PRB above the gate) | 09:30 | natural |
| 5 | throughput guard | 18:30 | natural on the mock; on oCUDU the intent is raised if the network has more headroom (staged) |
| 6 | an active alarm blocks a sleep | 06:45 | natural (faults.csv, cell 0) |
| 7 | a neighbour would overload | 14:00 | **staged**: one neighbour's N1 PRB raised |
| 8 | surge forecast: wake before the ramp, staggered | 07:30 | clock jump from 00:30 (cells asleep since the night) |
| 9 | QoS below intent: reactive wake | 18:30 | clock jump from 00:15; on oCUDU the intent is raised if needed (staged) |
| 10 | maintenance window: a certified must-stay-on cell | 01:00 | natural (maintenance_windows.csv, cell 1) |
| 11 | Planner sleeps a non-candidate | 10:00 | **staged**: one sleep added to the Planner's parsed answer |
| 12 | Planner answers nothing: fallback | 00:15 | **staged**: the reply is `[]` (no call) |
| 13 | change control: hysteresis holds the first step | 00:00 | natural |
| 14 | deep sleep ends before the morning ramp | 06:45 / 07:00 | the whole night on the mock (natural); a clock jump on oCUDU |
| 15 | verification: a sleep rolled back | 00:30 | **staged**: the sleeping cell's coverage cell reads 93% PRB |
| 16 | capacity levers: a cut instead of a sleep | 09:00 | natural, with `policies/multi_lever.yaml` |
| 17 | the Planner agent on an exception | 21:30 | clock jump from 00:15, `policies/agentic.yaml`; the alarm on cell 0 is natural |
| 18 | a scoped intent: downtown keeps its own floor | 10:00 | `policies/intents/downtown_day.yaml`; the floor is raised where no downtown sector is near it (staged) |
| 19 | governance: a stadium sleep needs approval | 00:15 | `policies/governance/approve_stadium.yaml`; **staged**: the explainer plays the operator and rejects |
| 20 | stale alarm feed: no new sleeps | 00:15 | VES source; **staged**: the feed's last event is an hour old |
| 21 | memory: rolled back here on past days | 12:15 | `stadium_local`; the step 11 study's store on the mock, a staged record on oCUDU |
| 22 | coordination: a budget and another function's lock | 00:15 | **staged**: a budget of one sleep and a load-balancing lock |
| 23 | a sleep moves its users by their signal (geo twin only) | 22:30 | natural (lead-in 22:00, 22:15) |
| 24 | match Saturday: the stadium fills on its own (geo twin only) | Sat 19:15 | natural: `GEO_TWIN_DAY=2024-01-13`, `weekend` profile, lead-in from 18:00 |

On the geo twin, every scenario's time and lead-in are the mock's. The Network message shows where the twin's
report came from: the day and its people, the snapshots, the state handed over from the previous step, the
users by CQI, and per N1 cell the load, active users, mean CQI, handovers and link failures. The same report is
recomputed outside the harness and checked (**match** means Sim 1 and Sim 2 of a step see the same people).

A staged input is changed in memory only. The trace says what was changed, where, and from what to what, and
every page of that step shows it. No file in `data/` or `policies/` is edited.

## How it works

`server.py` starts `step.py` in its own process for each step, because the backend and the tools' data folder
are read when the modules are imported. `step.py` builds `experiments/full_harness_vtzcycle.DayLoop` with the
ops layer on (as the runner does by default) and the scenario's switches. It runs the lead-in, then swaps in
recording LLM clients and runs one `DayLoop.step`. Hooks wrap the harness's functions from outside while that
step runs:

- the measurement and the simulators
- the ops layer (`begin_step`, `shape`, `gate_wakes`, `gate_levers`, `precheck`, `end_step`)
- governance (`begin_step`, `gate`)
- the intents (`floors_at`)
- the context builder and the policy engine (`assemble`, `evaluate`, `evaluate_exceptions`, `build_state`, `evaluate_levers`, `solve_levers`)
- the Planner (`plan`, `run_agent` and the agent's tools)
- the menu (`Menu.screen`, `screen_levers`, `why_not`)
- the combined load-shift check
- the Validator (`validate`, `CodeValidator.decide`)
- the oCUDU transport, `parse_reports` and the twin
- the geo twin's reports (`GeoSimulation.query`)

The trace is written to `output/explainer_v2/<id>.json` after every change, and the page polls that file.

The LLM recorder sends what `experiments/common.get_local_llm`'s client sends to the local vLLM: key `EMPTY`,
temperature 0.1, `LLM_MAX_TOKENS` (16384 here) and the reply's JSON Schema when the harness binds one. It
streams the reply and also records the reasoning that vLLM returns separately. The harness gets only what
ChatOpenAI would give it.

Logic written inline in `AgentHarness._step` is recomputed by the explainer and checked against what the
harness returned:

- the chain from the Planner's answer to Sim 1's input
- veto-only and fail-closed, then the coordination locks
- the mode, when the agentic layer is on

The ops layer's rollbacks are recomputed from the measurement as well. Each check says **match** or
**MISMATCH**. A mismatch means the explainer's copy is out of date with the harness.

Code references are resolved from the code on disk each time a step runs. A reference that is no longer found
shows a warning rather than a wrong line. Only one step runs at a time.

Files: `scenarios.py` (the catalogue, What's new, the checks), `layout.py` (the lanes, the arrows and the roles; the server and the export apply it to every trace, so old traces get the current drawing), `step.py` (the recorder), `trace.py`,
`hooks.py`, `server.py`, `export.py` and `static/`. All but `scenarios.py` and `step.py` are the
hw-code-explainer kit, extended with the NEW chips and the What's new page.
