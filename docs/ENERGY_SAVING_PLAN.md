# Energy-saving program: more levers, richer decisions, one policy

Written 2026-12-11. It turns [`ENERGY_SAVING_STUDY.md`](ENERGY_SAVING_STUDY.md) into work, and folds in as much of
[`AGENTIC_PRODUCT_ROADMAP.md`](AGENTIC_PRODUCT_ROADMAP.md) as fits on the way. Each step is small enough to finish,
test and A/B on its own. Where this plan and the code disagree, the code wins.

## Goals

1. **More ways to save energy.** Add levers beside carrier sleep, at least RF channel switching, so the Planner chooses
   and combines options per cell instead of only "sleep or not". (Study, finding 1.)
2. **Richer decision input.** Decide on users, uplink, services and coverage, as Huawei's carrier and RF channel
   shutdown do, not on downlink PRB alone. (Finding 2.)
3. **Per-cell decisions.** Forecast, surge and thresholds per cell, not one network-wide schedule. (Finding 3.)
4. **One place for the policy.** Someone who wants to understand or change why the harness does what it does reads
   and edits one folder of YAML, checked by one command, not rules spread across `context.py`, `policy.py`, `ops.py`
   and three prompts.
5. **Agents where they add value.** Decide where more tools or sub-agents help, and measure them like the tools are
   measured today (ablation).

Principles kept from the existing work: safety rules are enforced in code, not by prompt; every new feature has an
off switch so the old conditions still reproduce; numbers that are assumptions are labelled as such in the policy.

## Target decision loop

```
observe ──► cell state ──► policy engine ──► option menu per cell ──► solver ──► recommended plan
 (KPIs,      (per-cell      (policies/energy:   (what each cell may do,   (best feasible
  tools,      inputs,        levers, rules,      with energy, capacity     combination)
  memory)     forecast)      parameters)         effect and reasons)              │
                                                                                   ▼
 log + explain ◄── verify / rollback ◄── apply ◄── validator ◄── Sim 1 ◄── guardrails ◄── Planner agent
 (kWh by lever,    (next measurement)  (oCUDU,    (checks in   (twin with  (choice must   (chooses or combines
  rule ids)                             mock,      code + LLM   every       be on the      options, handles
                                        VIAVI)     on risk,     lever's     menu; joint    exceptions with tools,
                                                   fail closed) capacity    load shift;    explains deviations)
                                                                effect)     change control)
```

What changes against today:
- The guidance block (`agent/context.py`) becomes an **option menu** produced by a policy engine. The menu lists, per
  cell, every lever and state it may take now, its saving in W, its capacity effect, and the rule ids that allow or
  block it.
- A **solver** proposes the best feasible combination. The Planner may follow it or pick other options from the menu,
  and must give a reason when it deviates. On normal steps the Planner's job is small; on exceptions it gets tools.
- **Sim 1 models every lever's capacity effect**, otherwise the Validator cannot judge a muted channel or a narrower
  carrier.
- The Validator becomes deterministic checks plus an LLM review only where risk is flagged, and it fails closed.

## The policy in one place

*Built in step 2 ([`policies/energy/README.md`](../policies/energy/README.md)), except `overrides/` (step 6) and
`levers.py` / `solver.py` (steps 5 and 7).*

```
policies/energy/                 ← read this to know why the harness acts; edit it to change that
  levers.yaml        the lever catalogue: states, power per state, capacity factor, transition time and energy,
                     which backends can apply it (real, emulated, simulated)
  inputs.yaml        the decision inputs (cell state): name, unit, meaning, source per backend, max age
  rules.yaml         per lever: enter, exit (with hysteresis offset), block; network-wide guards; change control
  parameters.yaml    the numbers the rules use, each with bounds and a safety floor; this is what the tuner tunes
  objective.yaml     what the solver maximises (€ or kWh) and the QoS constraints it must keep
  overrides/         per-cell and per-cluster overrides (hand-set or learned), e.g. stadium sectors
agent/energy_policy/
  spec.py            loads and validates the folder; one version hash for the logs
  state.py           CellState: the inputs for one cell at one step
  levers.py          power and capacity model per lever and state
  rules.py           evaluates the rules → option menu with reasons
  solver.py          picks a combination (greedy first, MILP later)
  render.py          renders the menu and the active rules for the Planner and Validator prompts
```

A rule reads like the vendor feature it copies, and names only inputs and parameters that `inputs.yaml` and
`parameters.yaml` declare. It is checked when the policy loads; nothing in it is executed as code:

```yaml
# rules.yaml (sketch)
carrier_sleep:
  enter:                                  # all must hold (Huawei PRB_AND_UE_NUMBER)
    - id: cs.ue
      when: n1.rrc_ues <= $cs_ue_max
    - id: cs.dl
      when: sector.dl_prb_combined <= $cs_dl_prb_max      # capacity + coverage, in coverage-cell PRB
    - id: cs.ul
      when: sector.ul_prb_combined <= $cs_ul_prb_max
  exit:                                   # any wakes the cell; offset = hysteresis
    - id: cs.exit.ue
      when: n12.rrc_ues > $cs_ue_max_cov
    - id: cs.exit.dl
      when: n12.dl_prb > $cs_dl_prb_max + $cs_offset
  block:                                  # never enter while any holds
    - {id: svc.voice,  when: n1.gbr_voice_ues > 0}
    - {id: svc.prio,   when: n1.priority_ues > 0}
    - {id: cap.band,   when: n1.no_coverage_band_share > $cap_share_max}
    - {id: fault,      when: cell.fault_active}
```

How someone changes the policy: edit the YAML → `python -m agent.energy_policy check` (schema, references, bounds) →
`python -m agent.energy_policy replay output/<run>` (what the new policy would have done on a logged day) → the eval
gate. Every log line carries the policy hash, and every decision carries the rule ids behind it, so "why did cell 3
sleep at 01:15?" is answered from the log.

The existing `agent/policy.py` thresholds and `agent/ops.py` settings move into this folder. Their old files stay as
loaders for the old conditions until those are retired.

## Lever catalogue

| Lever | Applies to | States | Capacity effect | Power effect | mock | oCUDU | VIAVI | Step |
|---|---|---|---|---|---|---|---|---|
| Carrier sleep | N1 | awake, light, deep | 0 (users move) | exists (EARTH, assumed deep figures) | sim | **real** (cell deactivate) | real | exists |
| RF channel switching | N1, N12 | 4T, 2T, 1T | × capacity factor per state (assumed, e.g. 0.7 / 0.45) | fewer active TX chains: per-chain power | sim | **emulated**: `cell_limits_set` caps DL PRBs, scheduler reacts for real | none | 5 |
| Bandwidth adaptation | N1, N12 | 100 / 60 / 40 MHz | × PRB ratio | lower baseband and RF power (assumed) | sim | **emulated**: `cell_limits_set` | none | 5 |
| Symbol shutdown (micro sleep) | all | on, off | none (latency only) | saving ∝ idle symbols | accounted | accounted | accounted | 5 |
| Power back-off | N1 | 0, −3 dB | smaller footprint: users move to N12 | PA power | sim | none (`tx_gain` needs a real radio) | none | later |
| Cell DTX/DRX (Rel-18) | N1, N12 | off, pattern | latency, small capacity loss | sleep in DTX windows | sim | none | none | later |

"Emulated" means that on the live stack the capacity effect is real, because the scheduler is capped, while the watts
are modelled, since the DU runs on `ru_dummy`. Every power and capacity figure starts as a labelled assumption in
`levers.yaml`, sized from O-RAN's 4T4R gain analysis and TR 38.864's power-state model, to be replaced by vendor data.

## Decision inputs

| Input | Why (commercial reference) | mock | oCUDU | Step |
|---|---|---|---|---|
| RRC-connected UEs, active UEs per cell | Huawei `UENumThd`; Elisa: user count best predicts coverage-cell KPIs | derived from UE groups | DU metrics `ue_list` | 4 |
| UL PRB per cell; DL and UL PRB of the capacity + coverage pair | Huawei and Elisa entry checks | modelled | DU metrics (needs UL traffic, today fixed at 0.5 Mbit/s) | 4 |
| GBR voice, emergency/priority, URLLC-slice UEs per cell | service-aware shutdown (VoNR 5QI-1, MPS, slices) | synthetic service mix | synthetic service mix | 4 |
| Share of UEs that cannot use the coverage band | users a carrier sleep would strand | synthetic | synthetic | 4 |
| Co-coverage ratio of capacity and coverage cell | Huawei identifies co-coverage from measurement reports | topology | topology | 4 |
| Mean rank / CQI | whether 4T→2T costs capacity | modelled | DU metrics (`ri`, `cqi`) | 5 |
| 5th-percentile user throughput per sector | the users a sleep hurts, not the mean | yes | yes | 4 |
| Per-cell forecast with a quantile band | Huawei, Nokia, O-RAN per-cell prediction | from per-cell history | from per-cell history | 6 |
| Cell scene tag (stadium, campus, residential) | per-scene policy | topology/overrides | topology/overrides | 6 |
| Faults, maintenance, price | exist today | CSV | CSV | exists |

Synthetic inputs are generated like the other datasets (`generators/`), listed in the data catalog and labelled
synthetic in `PROVENANCE.json`. Where a backend cannot provide an input, the policy says so and the rules that need it
are skipped with a logged reason, never silently passed.

## Per-cell forecast and policy

- `tools/traffic_prediction.py` gains a per-cell forecast: a seasonal profile from that cell's history plus a quantile
  band (e.g. p90). The schedule-based forecast stays as the `oracle` option for the old conditions.
- A surge and the throughput guard apply to the cells whose own forecast or sector breaches, and to their neighbours,
  not to the whole network.
- Overrides per cell or cluster (thresholds, allowed levers, deep-sleep permission) live in `policies/energy/overrides/`.
  First hand-set (the stadium sectors), then learned from history (roadmap #9).
- Deep sleep is allowed by forecast confidence per cell rather than a fixed 22:00–07:00 window (`COMMERCIAL_OPS.md` §4
  item 5).

## Where more tools and sub-agents would help

Measured in `COMMERCIAL_OPS.md`: the Planner copies the pre-computed list in 71–83 of 96 steps and the Validator never
rejects. More choice (levers) and more input make the decision harder, so this is the moment to give the LLMs real
work. But only where judgement or language is needed; numbers are better computed.

| Candidate | Kind | What it adds | Verdict |
|---|---|---|---|
| Planner with tool calling | LLM agent | chooses among levers on the menu, handles conflicts (forecast vs live load, repeated rollbacks, unseen alarm), asks for data before deciding | **build** (step 7); solver handles normal steps |
| Validator | code + LLM | deterministic per-lever checks; an LLM review only on flagged risk | **split** (steps 1 and 7) |
| Per-cell forecaster | model | quantile forecasts per cell | **tool, not an agent** (step 6) |
| Explainer | small LLM | one plain-language line per step and a daily NOC report with rule ids | **build** (step 7), cheap |
| Rollback investigator | LLM agent with log tools | after a rollback or repeated breach: likely cause, proposed quarantine or override | **build** (step 7) |
| Policy author | LLM agent, offline | turns "keep downtown above 10 Mbit/s by day" into a policy diff, runs `check` and `replay`, a person approves | **build** (step 7); also the front end of roadmap #5 (intent) |
| Event scout | LLM over calendars and notes | turns a stadium event into a scoped surge for the affected cells | later (needs a data source) |
| Twin calibration | numeric job | keeps Sim 1 honest | **job, not an agent** (roadmap #9) |
| Discovery | LLM | dataset selection from the catalog | keep as is |

Tools the Planner can call in step 7: `get_cell_state(cell)`, `get_options(cell)`, `simulate(plan)`,
`get_forecast(cell, horizon)`, `get_history(cell, days)`, `get_neighbours(cell)`, `escalate(reason)`. Each agent gets
an on/off flag (`--agents explainer,investigator,...`) and is scored like the tools: on the eval fixtures (extended
with exception cases) and in a day-long A/B, for decision quality, kWh, QoS, latency and cost. An agent that does not
beat its code-only baseline is not kept.

## How the roadmap fits

| Roadmap item | Where in this plan |
|---|---|
| 1 Fail closed | step 1 |
| 2 Structured outputs, prompts as files | step 2 (prompts as files, rendered from the policy) and step 3 (schema-enforced replies with the new action schema) |
| 3 Verification on by default | step 1 |
| 4 Solver decides, LLM handles exceptions | steps 2–5 build the solver; step 7 the exception agent |
| 5 Intent as an interface | step 8; the policy author agent (step 7) is its natural-language front end |
| 6 Observability and eval gate | step 2 (policy hash, rule ids in logs), step 7 (tracing, gate) |
| 7 Governance and autonomy levels | step 8 |
| 8 Live data with freshness | step 4 (input max age in `inputs.yaml`), step 6 (real forecaster); adapters in step 8 |
| 9 Memory across days | step 6 (learned per-cell overrides, lite); full in step 8 |
| 10 Scale and measured value | step 8 |

## Steps

Each step ends with: tests green, old conditions unchanged (or the change named), docs updated (`docs/README.md`, this
tracker), and an A/B where the step changes decisions.

**Step 0 — Study and plan.** `ENERGY_SAVING_STUDY.md`, this file.

**Step 1 — A loop we can trust (roadmap #1, #3).**
- Unreadable or failed Validator reply → wakes only, every sleep rejected (`validator_unavailable`); Planner failure →
  safe mode (required wakes, no new sleeps); circuit breaker after N failures; one LLM-call wrapper with timeout and
  retries; `planner_status` / `validator_status` / `degraded_mode` in the logs. Today's behaviour stays available as
  `fallback: permissive` for the old conditions.
- Ops layer on by default for the full-harness runners (`--ops none` for the paper's conditions); the Planner's
  `N12_PRB > 60 %` wake rule fixed (the main cause of ping-pong with a real LLM); reward in kWh/€ with QoS and
  stability penalties, the old reward kept as a column.
- Done when: unreadable-Validator and Planner-timeout tests pass; a default full-harness run logs `ops` records.

*Step 1 result (2026-12-11).* What was built:
- `agent/llm_call.py`: every LLM call (Planner, Validator, discovery, catalog drafting) gets a time budget,
  retries and a status.
- `agent/safety.py`: fail-closed rules and the circuit breaker.
- New fields per step: `planner_status`, `validator_status`, `degraded_mode`, `safety_events`, `planner_prompt`,
  `fallback_mode`.
- `full_harness_vtzcycle.py`: `--ops` on by default (`none` turns it off), `--fallback`, and `--legacy`. Baseline C
  stays fail-open, as the blueprint was.
- Dashboard: `full_ops` is the default and the one-click demos use it; new KPI tiles for LLM failures, rollbacks and
  quarantine, and ops kWh/€; degraded and fail-closed steps show in the flow view.
- `experiments/reward.py`: `kwh` (default), `eur`, `energy`, `cost`, with `reward_sleep_share` kept as a column.

Tests: `tests/test_safety.py` and a kWh reward test, 104 tests in all. Regression: the stand-in matrix re-run
(`output/ops_ab/regress_step1`) matches `loadshift_v1` in every metric except the reward. The tuner keeps
`--objective energy` as its default so tuned policies stay comparable; `kwh` and `eur` can be chosen.

Real-LLM check (mock, weekday, 5 Mbit/s, Nemotron-3-Nano on vLLM, 96 steps each):

| Run | kWh saved | Switches | Ping-pong | Planner's own wakes | Most switches in a step | QoS violations |
|---|---|---|---|---|---|---|
| `--legacy` (v1 prompt, no ops, fail-open) | 15.8 | 352 | 245 | 126 | 20 | 12.5 %, none avoidable |
| v2 prompt, `--ops none` | 17.7 | 144 | 20 | 0 | 20 | 12.5 %, none avoidable |
| default (v2 prompt + ops + fail-closed) | 24.1 | 100 | 0 | 0 | 6 | 12.5 %, none avoidable |

The prompt fix alone removes the Planner's own wakes and 92 % of the ping-pong; the ops layer then adds deep sleep
and change control. One unreadable Planner reply in the v2 run was handled by failing closed. Two of these runs
started in the same second and shared a folder; `experiments/common.make_run_dir` now gives each run its own.

**Step 2 — The policy in one place, no behaviour change.**
- `policies/energy/` and `agent/energy_policy/` as above, holding today's rules: the PRB gate, faults, surge,
  throughput guard, load shift, change control, depth.
- `context.py`'s guidance is produced by the engine; the prompts move to `agent/prompts/*.md`, rendered from the policy,
  with prompt id and policy hash in every log line.
- `check` and `replay` commands.
- Done when: replaying recorded runs through the engine gives the same sleep candidates and wakes, step for step; the
  existing tests pass unchanged.

*Step 2 result (2026-12-11).* What was built:
- `policies/energy/` (parameters, inputs, rules, levers, objective, with a README) holds today's rules: the PRB
  gate and its peak-price widening, the fault, surge, load-shift and certified blocks, the throughput guard, the
  combined load-shift check, the surge and certified wakes, the four ops stages, and the guardrails. Every rule
  has an id.
- `agent/energy_policy/`: `spec.py` (load, check, hash), `expr.py` (the condition language, parsed with `ast` and
  walked, never executed), `state.py` (the inputs), `rules.py` (evaluation), `render.py` (the guidance text),
  `replay.py`, and `python -m agent.energy_policy check | show | replay`. `levers.py` and `solver.py` come with
  steps 5 and 7, when there is more than one lever to choose between.
- `agent/context.py` now gets its guidance from the engine. `Policy`, `OpsConfig` and `PowerModel` take their
  defaults from the folder, and `SEARCH_SPACE` is the parameters marked `tune`. `default.yaml` and
  `ops_commercial.yaml` are reduced to their names, so the folder's values apply.
- Prompts as files in `agent/prompts/`, by id (`planner.v2`, `planner.v1`, `planner.blueprint`, `validator.v1`,
  `discovery.v1`, `catalog_draft.v1`). Two policy numbers that were written into the prompts are now parameters:
  the Validator's overload threshold (`{{overload_threshold_pct}}`) and the Planner's soft N12 rule (60 %, new
  parameter `planner_skip_n12_prb_pct`).
- Every log row has `policy_hash`, `validator_prompt` and `prompt_hash`. Each row also has `tool_blocks.rule_hits`
  (`{rule id: cells}`) and `rejected_rules` (rejected cell → guardrail or stage rule). The rule ids move into the
  actions themselves in step 3, which changes the action schema on purpose.

Checks:
- 1,152 golden states (both datasets, every tool subset, three policies, certified datasets) give the same
  candidates, wakes, blocks and guidance text, byte for byte.
- All six prompts send the same text as before.
- `replay` of 55 recorded runs (the 42-run stand-in matrix, `loadshift_v1`, and the real-Nemotron day with ops)
  matches at every step.
- Re-running the stand-in matrix gives the same `results.json`, and the same value in every logged field apart from
  the new ones.
- The 104 existing tests pass unchanged, plus 23 new ones (`tests/test_energy_policy.py`).

One behaviour change, for tuned policies only: the Validator prompt now states the policy's overload threshold
(89.59 % for `tuned_calibrated`) instead of a fixed 85 %. The load-shift tags it reads were already computed with
the policy's value. Default runs are unchanged.

**Step 3 — Structured actions (roadmap #2).**
- Action schema `{cell_id, lever, state, reason, rule_ids}`; `sleep` / `wake` stay as shorthands so old runs replay.
- Schema-enforced replies (`with_structured_output`, guided JSON on vLLM), `find_json` as fallback.
- Code guardrail: an action must be on the cell's option menu.
- Done when: 100 % parse rate on structured endpoints; an off-menu action is rejected in code.

*Step 3 result (2026-12-11).* What was built:
- **The action form** (`agent/energy_policy/actions.py`): `{action, cell_id, lever, state, reason, rule_ids, source}`.
  `sleep` and `wake` are shorthands for `carrier_sleep`/`sleep` and `carrier_sleep`/`awake`. Simulators, logs,
  old runs and prompts keep using them. A Planner reply may use either form.
  - `rule_ids` come from the engine, never from the model. A sleep names its `enter` rules. A wake names the exit,
    ops or guardrail rule that asked for it (`wake.surge`, `wake.certified`, `verify.rollback`, `depth.warmup`,
    `wake.stagger` for the ramp's own picks, `gr.qos_wake`).
  - `source` is `planner` or `harness`. A rejected action keeps its fields and names the rule that stopped it
    (`rejected_by`).
- **The menu** (`Menu`): what each cell may do this step.
  - Off the menu, rejected in code (`gr.on_menu`): an unknown cell, lever, state or shorthand; an action that
    changes nothing (sleeping a sleeping cell); a second action for the same cell and lever. A sleep outside the
    SLEEP list stays `gr.only_candidates`.
  - The harness used to drop no-ops silently. It now logs them as rejections.
  - Two code rules now have ids in `rules.yaml`: `gr.on_menu` and `gr.qos_wake` (the runner's wakes when
    throughput is below intent).
- **Reply schemas** (`agent/replies.py`): one per reply (`planner.actions`, `planner.levers` for step 5,
  `validator.decision`, `discovery.selection`, `catalog.draft`).
  - They are written as plain JSON Schema, valid for OpenAI strict mode where possible.
  - Each prompt file names its reply in its header (`reply: planner.actions`), so the enforced shape is the one the
    prompt asks for.
- **Enforced replies** (`agent/llm_call.call(..., reply=id)`): the client is bound to `response_format`
  `json_schema`, which vLLM turns into guided decoding.
  - If an endpoint refuses (HTTP 400/422), the call is repeated as plain text at once. The endpoint is then not
    asked again, provided plain text worked.
  - `LLM_STRUCTURED=off` asks for text; the mode is recorded in `run_config.json`.
  - Each log row names `planner_format` and `validator_format` (`json_schema`, `text`, or `code`).
  - A reply that hits the token limit before its answer gets its own status, `cut_off`. It is a failure like
    `unreadable`, so the harness fails closed the same way, but its fix is a larger `LLM_MAX_TOKENS`, not a schema:
    a reasoning model can spend the whole budget thinking. With a schema the OpenAI client raises on such a reply;
    plain, it ends with `finish_reason: length`. Both read as `cut_off`. The audit leaves cut-offs out of the read
    rate and counts them beside it.
- **The prompts show the shorthand only.** The Validator sees `action`, `cell_id` and `reason`, as before. It can veto
  only what was proposed: a rejection of a cell nobody proposed changes nothing, and a cell id given as a string
  still counts.
- **`RuleValidator` decides on data.** It gets a `ValidatorInput` (actions, Sim 1 KPIs, intent) through `decide()`
  instead of parsing the prompt with regex. It rounds the throughput to the 2 decimals the prompt shows, so its
  decisions are unchanged.
- **Readers of the logs:**
  - `eval/audit_parsing.py` gains `format` and `read_rate`.
  - The eval scoring reads both Planner forms.
  - The dashboard shows each action's rule ids and counts Validator vetoes by `rejected_by`. Before, it counted
    load-shift and pre-check rejections as vetoes.
  - The explainer's rule chain uses the real `Menu` instead of a copy of it, and its recorder asks for the schema
    as runs do.

Checks:
- The 1,152 golden states give the same candidates, wakes, blocks and guidance text as step 2. The only new thing
  is one context key (`wake_rules`).
- `replay` of the 55 recorded runs matches at every step.
- The stand-in matrix re-run gives the same results for all 42 runs. Every logged field of their 4,032 steps is
  the same, apart from the new ones.
- 127 existing tests pass, plus 16 new ones (`tests/test_structured.py`). Two existing tests changed on purpose: the
  pinned rejection now has the new fields, and the `RuleValidator` test goes through `decide()`.
- Renaming the guidance heading in `render.py` breaks one test only: the check that the prompts quote headings
  the guidance still writes.
- The explainer's `validator_veto` scenario on Nemotron passes, with both replies schema-enforced.

Real-LLM check: mock, weekday, 5 Mbit/s, Nemotron-3-Nano on vLLM 0.12, 96 steps each, ops on. Days #1, #2 and both
text days ran four at a time and were logged before `cut_off` existed; #3 and #4 ran with it.

| Run | kWh saved | Switches | Ping-pong | QoS viol. | Complete replies read | Cut off | Off the menu |
|---|---|---|---|---|---|---|---|
| step 1 default (text) | 24.1 | 100 | 0 | 12.5 % | 123 / 123 | 0 | (dropped silently then) |
| enforced #1 | 24.1 | 100 | 0 | 12.5 % | 122 / 122 | 1 † | 3 |
| enforced #2 | 23.6 | 116 | 0 | 12.5 % | 127 / 127 | 0 | 1 |
| enforced #3 | 23.9 | 112 | 0 | 12.5 % | 126 / 126 | 0 | 1 |
| enforced #4 | 23.0 | 140 | 0 | 12.5 % | 130 / 130 | 1 | 0 |
| text #1 (`LLM_STRUCTURED=off`) | 24.1 | 116 | 0 | 12.5 % | 127 / 127 | 0 | 0 |
| text #2 (`LLM_STRUCTURED=off`) | 24.1 | 100 | 0 | 12.5 % | 121 / 121 | 2 † | 0 |

† Logged as `unreadable`: empty replies, all three after 33.2 s. That is the token limit (4,096 tokens, all spent
reasoning). Day #4 logs the same failure as `cut_off`.

- Every complete reply was read, with and without enforcement. On this endpoint the tolerant reader was already
  enough, so enforcement buys a guarantee on endpoints and models that write prose, not a measured gain here.
- The eval fixtures (14 Planner and 4 Validator scenarios) score 1.000 in both modes: F1, format, risky rejected,
  safe approved.
- Energy, switches and QoS stay within the run-to-run spread of the LLM: the two text days alone differ by 16
  switches. Day #4 acted on the Planner's own answer more often (35 steps against 27–31).
- **Open: one artefact.** Five times in the enforced days, and never in the text days, the Planner proposed
  "sleep cell 0" when there was nothing to sleep. The reasons read "sleep candidates empty" or "throughput guard
  prevents sleeping". The model meant "no action", and the schema may have pushed it into writing one.
  - Every one was rejected in code (3 `gr.on_menu`, 2 `gr.only_candidates`), so nothing reached the network.
  - 30 replays of those prompts with the schema gave `[]` or real wakes, never this.
  - Five in about 500 calls against none in about 370 is not enough to blame enforcement.
  - The audit counts these rejections, so they can be watched.
- Fix for cut-offs: a larger `LLM_MAX_TOKENS` for reasoning models (the default is 4,096). They were 3 of about 880
  calls.

**Step 4 — Richer cell state and Huawei-style rules (finding 2).**
- `CellState` with UE counts, UL PRB, the capacity + coverage pair, service mix, coverage-band capability, co-coverage,
  5th-percentile throughput.
- Backends supply them: mock (modelled), oCUDU (DU `ue_list`, UL traffic), synthetic service-mix generator.
- Rules: entry on UEs + combined DL + combined UL; exit with a hysteresis offset; blocks for voice, priority, URLLC,
  capability; the price-widened gate becomes an explicit, off-by-default parameter.
- Done when: A/B `full_ops` vs `full_ops + inputs` on mock and oCUDU, reporting kWh, sleeps over users, hidden QoS and
  5th-percentile throughput.

**Step 5 — More levers (finding 1).**
- RF channel switching (N1 and N12) and bandwidth adaptation in `levers.yaml`.
- Power model per TX chain and bandwidth; symbol-shutdown accounting.
- Capacity effects in both twins (mock, oCUDU) and on live oCUDU via `cell_limits_set`.
- The solver picks combinations; the Planner chooses from the menu; the Validator checks per lever; kWh is logged per
  lever.
- Done when: A/B `full_ops` vs `multi_lever` reports kWh by lever, hidden QoS, switches and rollbacks; live oCUDU shows
  the PRB and throughput effect of a capped cell.

**Step 6 — Per-cell forecast and policy (finding 3).**
- Per-cell quantile forecaster; scoped surge and guard; overrides folder; confidence-based deep window.
- Done when: on the stadium day, only the affected sectors' cells are woken or held; the forecast-wrong stress test
  shows no more late wakes than today.

**Step 7 — The agentic layer (roadmap #4, #6).**
- Solver decides normal steps; the Planner with tools is called on exception triggers.
- Sub-agents: explainer, rollback investigator, policy author.
- Tracing per step (one trace id across tools, solver, LLM calls, Sims) and the eval gate (`eval/gate.py`).
- Done when: no LLM call on normal steps; on the exception fixtures the agent beats the solver or escalates
  correctly; a broken prompt fails the gate.

**Step 8 and later — product items (roadmap #5, #7, #8 adapters, #9, #10),** one at a time, in the roadmap's order.

## Tracker

| Step | Scope | Effort | Status | Commit |
|---|---|---|---|---|
| 0 | study and plan | S | done | |
| 1 | fail closed, ops by default, wake-rule fix, kWh reward | M | done 2026-12-11 | 5da817d |
| 2 | policy in one place (no behaviour change), prompts as files | M | done 2026-12-11 | b046808 |
| 3 | structured actions with lever and state, enforced replies, menu guardrail | M | done 2026-12-11 | |
| 4 | richer cell state, Huawei-style rules | L | todo | |
| 5 | RF channel switching, bandwidth adaptation, symbol shutdown | L | todo | |
| 6 | per-cell forecast and policy | M | todo | |
| 7 | solver + exception agent, sub-agents, tracing, eval gate | L | todo | |
| 8+ | intent, governance, live data, memory, scale | XL | todo | |

Effort: S ≈ a day, M ≈ a few days, L ≈ one to two weeks.

## Risks and open questions

- **Assumed figures.** Per-chain power, capacity factors and bandwidth power are assumptions until vendor data arrives.
  The kWh results scale with them; the QoS and stability results do not. Every A/B reports which assumptions it used.
- **Mock granularity.** The VIAVI-calibrated mock models the network as a whole, not per sector. Lever effects there
  are approximate (a muted cell counts as part of an awake cell); oCUDU's twin and live stack are per cell.
- **Prompt size.** A menu for every cell and lever grows the prompt. Render only the cells with a choice, and let the
  Planner fetch the rest with tools (step 7).
- **Combinatorics.** Levers × states × cells is too large for an LLM to search. The solver searches; the LLM judges.
- **VIAVI.** It can only switch cells, so new levers run on the mock and oCUDU; VIAVI stays the reference for carrier
  sleep.
