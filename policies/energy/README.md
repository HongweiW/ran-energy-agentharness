# The energy-saving policy

This folder is the one place that says what the harness may do to save energy, and why. The code in
`agent/energy_policy/` evaluates it every 15-minute step. Nothing here runs as code: the conditions are parsed and
checked when the policy loads.

| File | Holds |
|---|---|
| `rules.yaml` | The rules, in the order they apply: which cells may sleep (`enter`, `block`, `guards`, `together`), which must wake (`exit`), the operations stages after them, the guardrails in code on the actions, and the `exceptions` that hand a step to the Planner agent (plan step 7). Every rule has an id that the run log carries, on each action and each rejection. |
| `parameters.yaml` | Every number the rules use, with its unit, bounds (the safety floors) and whether the tuner may change it, and the true/false switches (`user_aware`, `widen_gate_at_peak`). |
| `inputs.yaml` | What a rule can read about a cell (`cell.*`, `n1.*`, `n12.*`) or the network (`net.*`), and where each value comes from: the measurement, a tool, a certified dataset, a synthetic dataset or the intent. |
| `levers.yaml` | The ways to save energy and what each state costs: power, capacity, switching energy, time to come back. Only `carrier_sleep` (light and deep) for now. |
| `objective.yaml` | What a run is scored on (kWh by default) and the penalty weights. |
| `overrides/` | Parameter values for some sectors only (plan step 6), one file each, optionally only between two hours; `stadium_sectors.yaml` ships switched off. |
| `replay_report.json`, `REPLAY_REPORT.md` | What these files would have decided on recorded days, against what those days did (plan step 11): written by `python -m agent.energy_policy shadow ... --write`, with the files' hash. `check` refuses the folder when the hash is not the files'. |

## Read it

```bash
python -m agent.energy_policy show       # the whole policy on one page: every value, where it is used, every rule
```

The prompts the LLMs read are in `agent/prompts/`. Two of them name a parameter (`{{overload_threshold_pct}}`,
`{{planner_skip_n12_prb_pct}}`), filled in with the run's value.

## Change it

1. Edit a value in `parameters.yaml`, or a rule in `rules.yaml`. A rule's `when` reads inputs (`n1.prb`), parameters
   (`$prb_sleep_threshold`) and derived values (`prb_gate`), with `< <= > >= == != and or not + - * / in` and
   `a if c else b`. Its `say` is what the Planner and Validator are told.
2. Check it: `python -m agent.energy_policy check`. A value outside its bounds, an unknown name, or a removed or
   changed safety rule (`fixed: true`: faults, certified datasets) is refused, with the reason.
3. See what it would have done on a recorded day:
   `python -m agent.energy_policy replay output/<run> [--set name=value]`. With no change, every step matches the
   log. With a change, the report lists the steps where candidates, wakes or holds would differ. The replay is
   open-loop: the network follows the log, so it shows decisions, not the energy saved. For energy, run the A/B
   (`python -m experiments.ops_ab`).
4. Write its replay report (plan step 11): `python -m agent.energy_policy shadow output/<run> ... --write`, or
   `--memory <store> [--days N]` for a store's last days.
   - It replays the days through the folder as it is now.
   - Per day it estimates the sleeps given up (their asleep hours and kWh, and how many were rolled back or
     breached), the new sleeps (how many fell in the hour before trouble in that sector), and the wake steps that
     differ.
   - A change to the files ships with its report: `check` refuses the folder until the report's hash is the
     files'.
   - `--set` / `--policy` make a what-if, not written.
5. Run the tests: `python -m pytest tests/`.

For one run only, without editing the folder: `--policy <file>` (thresholds and switches, as in
`policies/tuned*.yaml` or `policies/user_aware.yaml`) or `--ops <file>` (operations values, `agent/ops.OpsConfig`
names). `ENERGY_POLICY_DIR=<folder>` runs a whole other copy of this folder.

## Switches and rule groups

A rule with `group: <switch>` applies only while that true/false parameter is true. Switched off, it is not
evaluated, not shown to the LLMs and not logged, so a run with the switch off decides exactly as if the rule were
not in the file. A safety rule (`fixed: true`) cannot be in a group.

- `user_aware` (off by default) switches the Huawei-style rules of plan step 4: users and uplink on the capacity
  cell (`cs.ues`, `cs.ul_prb`), the coverage cell's load once the users move (`cs.pair_dl`, `cs.pair_ul`,
  `cs.pair_ues`) with hysteresis exits on the same quantities (`wake.pair_*`), and blocks for voice calls, priority
  and URLLC users, terminals without the coverage band, coverage gaps and the weakest users (`blk.voice` ...
  `blk.weak_users`). `policies/user_aware.yaml` turns it on for a run; `python -m experiments.ops_ab` compares
  `full_ops` with `ops_users`.
- `widen_gate_at_peak` (off since step 4, always on before): widen the sleep gate from `$prb_sleep_threshold` to
  `$prb_sleep_threshold_peak` while the electricity price is at its peak.
- `multi_lever` (off by default) switches the whole `capacity_levers` section of `rules.yaml` (plan step 5), and with
  it the lever prompts `planner.v3` / `validator.v2`. See "Capacity levers" below.
- `per_cell` (off by default) switches the per-cell forecast and what reads it (plan step 6). See "Per-cell forecast
  and policy" below.
- `agentic` (off by default) switches the `exceptions` section (plan step 7): the solver decides normal steps without
  an LLM, the Planner agent the exceptions. See "Solver and exceptions" below.
- `memory` (off by default; the harness switches it on for a run with `--memory`, plan step 11) switches the rules
  that read the sectors' past days from the memory store (`agent/memory.py`):
  - `blk.past_rollbacks`: no sleep of a sector rolled back `$max_past_rollbacks` (2) times within
    `$memory_window_h` (1 h) of this time of day on its last `$memory_days` (7) days;
  - `wake.past_rollbacks`: wake it there if asleep, before the load comes;
  - `blk.twin_untrusted`: no sleep where the twin (Sim 1) missed the sector's PRB by more than
    `$max_twin_err_prb`. `cl.twin_untrusted` does the same for cuts, without a group.

  The ops layer keeps light a sleep that would run into an hour the sector's deep sleep warmed up late
  (`$max_past_late_wakes`). Network-wide events (most sectors at once) count against no sector. The record a run
  read is in its `run_config.json` (`memory`), and replay reads it from there.

Users, uplink PRB and the sector's 5th-percentile user throughput come from the measurement (mock: modelled;
oCUDU: the users the traffic emulation places on each cell, uplink modelled). The service mix (voice, priority and
URLLC users, terminals without the coverage band, co-coverage) is a synthetic dataset,
`data/<backend>/service_mix.csv` (`generators/generate_service_mix.py`), read only while `user_aware` is on.

When the backend does not measure an input a switched-on rule needs (VIAVI reports no users yet), the rule is
skipped: an enter rule does not hold the cell out, a block or exit rule does nothing. The guidance says
`Not checked, no measurement: <rule> (cells ...)` and the log has `tool_blocks.rule_skipped`. A rule whose tool
the run switched off is not listed: that is the ablation, not missing data.

## Capacity levers

`levers.yaml` has two capacity levers besides `carrier_sleep`: `rf_channels` (4T, 2T, 1T: muted TX chains) and
`bandwidth` (100, 60, 40 MHz). They keep a cell on air, with its users, at less capacity and less power. A cell's
option is one state per lever; its capacity is the product of the states' capacity factors (2T/60MHz keeps
0.7 × 0.6 = 42 %), its saving the sum of their `saving_w`. Every figure is a labelled ASSUMPTION; `load_spec` refuses
a state outside (0, 1] capacity, a full state that is not 1.0 / 0 W, and levers whose deepest option saves as much as
light sleep (a carrier on air cannot draw less than one asleep). `symbol_shutdown` is not decided: it is counted, per
awake cell, as `saving_w × (1 − PRB load)`, on its own line (`symbol_kwh`), not in the kWh the harness saves.

With `multi_lever` on, each step:
- `capacity_levers.allow` says which reduced options an awake cell may take (`cl.headroom`: its load still fits under
  `$lever_load_max` at the option's capacity), `block` which cells take none (fault, surge forecast, throughput
  guard), `restore` which reduced cells go back to full now (load at or above `$lever_restore_prb` on the reduced
  carrier, a surge forecast, throughput below intent). Between the two loads a reduced cell keeps its option.
- The solver (`agent/energy_policy/solver.py`) picks, per awake cell that is not asleep or on its way to sleep, the
  allowed option that saves most, if it saves at least `$lever_min_gain_w` more than the cell's option now.
- The guidance shows the cells reduced now, the solver's `SET capacity` lines with each cell's allowed options,
  `RESTORE full capacity` and the cells no cut may touch. The Planner (`planner.v3`) answers in the lever form;
  without an answer of its own the harness applies the solver's plan, and restores always go.
- The menu checks a cell's lever actions together: a cut must leave it in an allowed option (`gr.lever_allowed`); a
  cell asleep, or slept or woken in the same reply, takes none. A cut is checked like a sleep: the ops pre-check on
  Sim 1 (`verify.precheck`), the Validator (`validator.v2`), fail-closed; a restore like a wake. The ops layer holds a
  cut during `$min_dwell_steps` after the cell's last lever change (`cc.lever_dwell`).
- `n1.prb` is the load as a share of the full carrier everywhere: a cut cell measures more PRB use for the same
  users, and the harness scales it back by `n1.capacity` (`state.full_carrier_load`), so the sleep gate, the
  load-shift check and the ops stages compare the same load. The two lever rules that need the load on the reduced
  carrier divide by the capacity.

Backends: the mock (PRB / capacity; a cut of 1 − F costs that share of one more sleeping cell's throughput drop) and
oCUDU (the twin scales its capacity; live, a DL PRB cap per cell, `cell_limits_set dl_max_rbs`, so the scheduler,
the PRB use and the users' throughput react for real). VIAVI can only switch cells: a lever action there fails.
A cell put to sleep comes back at full capacity.

## Per-cell forecast and policy

With `per_cell` on (`--policy policies/per_cell.yaml`), each cell has its own forecast
(`tools/traffic_prediction.CellForecaster`):
- **p50** is the cell's schedule: the traffic profile's phases, or those of a local schedule the cell is in. A
  profile's `local:` list is the calendar of known local events, such as a match next to two sectors
  (`profiles/stadium_local.yaml`).
- **p10 / p90** lie `$forecast_band` (20 %) below and above p50, widened by the recent tracking error.
- **Confident** means every step's measured change in the network's users stayed within (1 + `$forecast_tol`) of the
  forecast's change, over the last `$forecast_window` steps (8).

What reads it:
- `blk.cell_surge` and `wake.cell_surge` (group `per_cell`): a surge in the cell's own forecast blocks and wakes that
  cell only. A cell on the network's schedule gets the network forecast's surge, so on a day without local schedules
  nothing changes.
- `blk.slow_sector`: a sector whose users are under intent × `$throughput_headroom` keeps its capacity cell on air.
  This is the throughput guard for one sector.
- `blk.sector_floor` and `wake.sector_floor`: a sector with a floor of its own (`$sector_floor_mbps`, 0 = none, set
  per sector by an override or a structured intent) keeps its capacity cell on air while its users are under the
  floor × `$throughput_headroom`, and wakes it under the floor itself.
- Structured intents (plan step 8, `agent/intent.py`, `--intents FILE`) compile their scoped floors into overrides
  of `$sector_floor_mbps` with the intent's hours (source `intents`, appended after the folder's own, the
  stricter floor last), and switch `per_cell` on. The ops layer then holds each intent's area as a whole: a
  sector under the floor rolls back the area's sleeping cells, and a Sim 1 prediction under it rejects the area's
  new sleeps and cuts.
- `guard.throughput` holds every cell only when the shortfall is not local, that is when the median sector is under
  the floor too (`net.sector_median_mbps`).
- The reactive QoS wakes (all sleeping cells when the network is under intent) go only to the slow sectors when the
  median sector meets the intent (`agent/harness.scope_qos_wakes`).
- The ops layer gives each cell its own sleep length and wake deadline. A wake ramp holds new sleeps only at the sites
  it wakes cells at.
- Deep sleep is chosen only inside `$deep_sleep_window`, while the forecast is confident, and only if it pays off when
  the load follows p90.

**Overrides** (`overrides/*.yaml`) give some sectors their own parameter values:

```yaml
name: stadium sectors
sectors: [gNB02/C2, gNB02/C3]      # per_site keys; a name the backend does not have is ignored
params: {surge_ratio: 1.2, prb_sleep_threshold: 5.0}
group: per_cell                     # optional: only while this switch is on
hours: [7, 22]                      # optional: only from 07:00 to 22:00; [22, 6] wraps midnight
enabled: true                       # optional, default true
```

- The cell rules (and the derived values they read) and the per-cell forecast's surge test use the sector's values.
  Network guards and ops limits keep the network's.
- A switch or a window cannot be overridden. `check` refuses an unknown parameter or a value outside its bounds.
- `python -m agent.energy_policy learn output/<run> ...` proposes one from recorded runs: sectors rolled back, woken
  late or refused by the pre-check at least twice get half the default PRB entry. The proposal is written with
  `enabled: false` and the evidence in its doc, for a person to review. Steps where most sectors had such an event
  count for none: that is the network's problem.
- `python -m agent.energy_policy author "keep downtown above 10 Mbit/s by day" --runs output/<run> ...` writes one
  from an intent in words (plan step 7, `agent/subagents/author.py`): a floor for the place's sectors
  (`data/places.yaml` names places), with its hours. `--llm` drafts with the model instead of the grammar, for other
  wordings. Either way the draft is loaded with every check, replayed on the runs with and without it, and printed
  with `enabled: false`; a person moves it into `overrides/` and switches it on.

## Solver and exceptions

With `agentic` on (`--policy policies/agentic.yaml`), the rules above are the solver. On a step where none of the
`exceptions` rules holds, the harness applies the solver's plan (the SLEEP and WAKE lists, the lever plan) and checks
it with a code validator. It makes no LLM call. On a step where one holds, the Planner agent (prompt `planner.v4`,
`agent/planner_agent.py`) gets the guidance, an `### Exceptions` block and the solver's plan. It may call tools before
it answers: `get_cell_state`, `get_options`, `simulate` (Sim 1), `get_forecast`, `get_history`, `get_neighbours`,
`escalate`. It can call at most `$agent_max_tool_calls` (4) of them. Its answer goes through the same menu, guards,
pre-check and LLM Validator as a Planner's. `[]` means the solver's plan applies. `escalate` holds new sleeps and cuts
for the step, while the harness's wakes still go.

| Exception | When | Why it needs a judgement |
|---|---|---|
| `x.qos` | the network is under intent | wake where, or hold |
| `x.rollback` | a cell was rolled back this step | the twin missed load in that sector |
| `x.repeat_rollback` | a cell rolled back before is rolled back again | its site may carry load the twin does not see |
| `x.precheck` | the pre-check rejected an action at the last step | the plan and the twin disagreed |
| `x.forecast_miss` | the forecast stopped tracking the measured users | the schedule is wrong today |
| `x.alarm_asleep` | a sleeping cell has an active alarm | a person is needed |

The inputs come from the harness's record of the run (`source: harness`): `net.rollbacks`, `net.repeat_rollbacks`,
`net.precheck_rejected` and `net.forecast_confident`. `net.faults_on_sleeping` comes from the alarm tool.

The sub-agents run when a run names them (`--agents explainer,investigator`):
- the **explainer** (`agent/subagents/explainer.py`) writes one line per step from the rule ids. This is code, so it
  makes no LLM call. `python -m agent.subagents.explainer output/<run>` writes the day's NOC report (`--llm` adds a
  summary paragraph, one call);
- the **rollback investigator** (`agent/subagents/investigator.py`) runs on a repeat rollback. It reads the run's
  evidence and names the likely cause: coverage cell overloaded, a cell that sleeps at the edge, or a local load. It
  keeps the cell in quarantine four times longer and proposes an override (`enabled: false`) for a person.

`python -m eval.gate` checks prompts, the policy and this wiring offline, and with `--local` scores the agent on the
exception fixtures (`eval/fixtures/exceptions.py`) against the solver.

## In the log

Every step in `iterations.jsonl` carries:
- `policy_hash`: this folder's content plus the run's values; comments and layout do not change it
- `planner_prompt`, `validator_prompt`, `prompt_hash`: the prompt ids and the text actually sent
- `tool_blocks.rule_hits`: `{rule id: cells}` for every rule that acted that step; `tool_blocks.rule_skipped`:
  `{rule id: cells}` for the rules that had no measurement to check
- `pre_kpis` / `post_kpis`: per sector, `n1_ues`, `n12_ues`, `n1_ul_prb`, `n12_ul_prb` and `p5_qos` where the backend
  reports them, and `p5_throughput_mbps` for the network
- `proposed_actions` and `approved_actions`: each action with its `lever` and `state`, the `rule_ids` that put it on
  the cell's menu, and its `source` (`planner` or `harness`). A sleep names the `enter` rules; a wake names the exit,
  ops or guardrail rule that asked for it; a wake the Planner chose itself names none.
- `rejected_actions`: each rejected action with `rejected_by`, the rule that stopped it, and `rejected_rules`, the same
  as `{cell: rule id}`
- `planner_format`, `validator_format`: `json_schema` when the endpoint enforced the reply's schema, else `text`
  (`code` for a code validator)
- with the capacity levers: `tool_blocks.lever_plan` (`{cell: option}` the solver picked) and `lever_reduced` (the
  cells reduced now); per sector `n1_levers` and `n1_capacity` in `pre_kpis` / `post_kpis`; lever actions with
  `action: set`, their `lever`, `state` and `reduce`; `ops.energy.by_lever` (kWh by lever, carrier sleep net of its
  switching), `lever_switch_kwh` and `symbol_kwh`. Every ops run has `by_lever` and `symbol_kwh`.
- with the per-cell forecast: `tool_blocks.cell_surge` (`{cell: steps to its surge}`), `forecast_confident` and
  `forecast_error`; `ue_reports` (users measured) for the network and per sector in `pre_kpis` / `post_kpis`.
- with `--sources` (plan step 10, `tools/sources.py`): `sources`, per live source what it returned (`value`, for the
  alarm feed the active alarms per cell), `observed_at`, `age_s` (null: never answered), `ok` and `error`; replay reads
  it back. On oCUDU every run has `n1_pm_age_s` / `n12_pm_age_s` per sector in `pre_kpis` / `post_kpis` (null: no
  report in the window). The freshness rules `guard.alarm_feed`, `blk.pm_stale`, `cl.alarm_feed` and `cl.pm_stale`
  appear in `rule_hits` when they hold.
- with `--memory` (plan step 11): the record the run read, in `run_config.json` (`memory.record`: its days, per
  sector the rollback and late-wake times of day, sleeps, pre-check refusals, breach steps, twin error);
  `blk.past_rollbacks`, `wake.past_rollbacks`, `blk.twin_untrusted` in `rule_hits`; `ops.memory_light` (cells slept
  light by memory). On oCUDU, `post_kpis.extra.twin_error.per_sector` on the steps the twin is compared, and the
  twin's capacities at the end in `RUN/twin_capacity.json`.
- `trace`: the step's trace id and its spans (`assemble`, `planner` or `agent`, `tool.<name>`, `llm.<reply id>`,
  `sim1`, `validator`, `sim2`, `subagent.*`), each with its duration in ms. An LLM span has the model, status, reply
  format and attempts.
- with `agentic` on: `mode` (`solver` or `agent`), `exceptions` (`{rule id: text}`), `agent` (status, turns,
  `tool_calls`, `escalate`), `tool_blocks.exceptions`; `explanation` and `investigation` when those sub-agents run.
- with `--governance` (plan step 9, `agent/governance.py`): `recommended_actions` (approved by the loop, not applied:
  a `recommend` scope or the loop paused, each with `why`), `governance` (the levels that applied, the approval
  request and its outcome, `deep_to_light`, the overrides in force), and refusals in `rejected_actions` under the
  guardrails `gov.safe_mode`, `gov.pinned`, `gov.approval_rejected` and `gov.approval_timeout`. An approved action
  carries `approved_by`. The run's audit chain is in `RUN/governance/audit.jsonl`.
- under a coordinator (plan step 12, `agent/coordination.py`, `experiments/scale_day.py`): `coordination` (this
  cluster's `budget` of new sleeps this step, the sleeps `held_by_budget`, the sectors `locked` by another automation
  function and the sleeps `refused_locked`). Sleeps past the budget are held as `coord.budget` (in `rule_hits`);
  a sleep or cut on a locked sector is rejected as `coord.locked`. Wakes are never held or refused by either.
- `trace` (plan steps 7 and 13): `trace_id`, `start_ns`, `ms`, and `spans`, each with `name`, `id`, `parent` (the
  span it ran inside), `at` (ms after the step began), `ms`, and its attributes; an LLM call's span has `model`,
  `status`, `format`, `attempts` and, where the endpoint reports them, `tokens_in` and `tokens_out`.

To answer "why did cell 3 sleep at 01:15?", read the action's `rule_ids`. For "why did it not sleep?", look up that
step's `rule_hits` and `rejected_actions` for cell 3.

## Actions and the menu

An action is `{action, cell_id, lever, state, reason, rule_ids, source}` (`agent/energy_policy/actions.py`).
`sleep` and `wake` are shorthands for `carrier_sleep`/`sleep` and `carrier_sleep`/`awake`; the prompts and the
simulators use them, and a Planner reply may use either form. Each cell has a menu of what it may do this step. An
action that is not on it is rejected in code (`gr.on_menu`): an unknown cell, lever or state, an action that changes
nothing, or a second action for the same cell and lever. A sleep outside the SLEEP list is `gr.only_candidates`.
With `multi_lever` on, a capacity-lever action is `action: set` with its lever and state (see "Capacity levers").

## Not yet here

Capacity levers on the N12 coverage cells (they absorb the sleeping cells' users, so a cut there needs the load-shift
check to know it); power back-off and cell DTX/DRX; a per-cell forecast learned from each cell's own history (the p50
is the calendar for now); overrides for clusters of sectors and for levers; native tool calling for the agent (it
uses a JSON turn protocol that works on any endpoint). See `docs/ENERGY_SAVING_PLAN.md`.
