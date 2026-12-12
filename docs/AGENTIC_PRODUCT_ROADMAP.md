# From demo to agentic product: ten improvements

Written 2026-12-11 after a review of `main` (`bc5c314`). Each item stands on its own, so they can be picked up one at
a time. Each one says what the demo does today (with file references), what a product does, the steps, and how to tell
it is done. Where this document and the code disagree, the code wins: re-check the "Today" lines before starting an
item.

## Verdict in one paragraph

As a research demo it is strong: honest experimental conditions, ablation with one flag, offline evals and a benchmark,
tests, a dashboard that tells the story, and safety rules enforced in code. As an agentic product it is weak: it is a
fixed pipeline with an LLM in the middle. `agent/context.py` already computes the decision ("Pre-computed Action
Guidance"), the Planner prompt calls it binding and `planner.py` adds a "Final Instruction" to copy the list. In the
measured runs the Planner matched the list in 71–83 of 96 steps and the Validator never rejected
(`COMMERCIAL_OPS.md` §4). The safety and the savings come from the code around the LLMs; the agentic value still to
build is in exceptions, intent and explanation.

## Tracker

| # | Improvement | Priority | Effort | Depends on | Status |
|---|---|---|---|---|---|
| 1 | [Fail closed, not open](#1-fail-closed-not-open) | P0 | S | none | done 2026-12-11 (`ENERGY_SAVING_PLAN.md` step 1) |
| 2 | [Structured outputs instead of regex over prose](#2-structured-outputs-instead-of-regex-over-prose) | P0 | M | none | done 2026-12-11: prompts as files (`ENERGY_SAVING_PLAN.md` step 2); reply schemas, enforced replies, structured Validator input (its step 3). Schemas are plain JSON Schema in `agent/replies.py`, not pydantic |
| 3 | [Verification and rollback on by default](#3-verification-and-rollback-on-by-default) | P0 | S | none | done 2026-12-11 (`ENERGY_SAVING_PLAN.md` step 1) |
| 4 | [A solver decides, the LLM handles exceptions](#4-a-solver-decides-the-llm-handles-exceptions) | P1 | L | 1, 2 | done 2026-12-11 (`ENERGY_SAVING_PLAN.md` step 7): the solver is the policy engine (rules, ops stages, lever solver), not a separate MILP; exception rules in `policies/energy/rules.yaml`; the agent uses a JSON tool protocol, not native tool calling |
| 5 | [Intent as a real interface](#5-intent-as-a-real-interface) | P1 | M | 2 | done 2026-12-11 (`ENERGY_SAVING_PLAN.md` step 8): `agent/intent.py`, scopes by sector, site or place with windows; floors become sector overrides and area checks in the ops layer; energy targets are reported, not enforced; open: slices, € targets, an energy bound from the forecast |
| 6 | [Agent observability and eval-gated releases](#6-agent-observability-and-eval-gated-releases) | P1 | M | 2 | done 2026-12-12 (`ENERGY_SAVING_PLAN.md` steps 7 and 13): a trace per step as a span tree (`agent/trace.py`), OTLP export to a collector (`agent/otlp.py`), the trace in the dashboard's flow view, metrics per run and drift alerts (`eval/drift.py`), `eval/gate.py` with offline and model tiers; open: metrics in a time-series store, the gate in CI |
| 7 | [Governance, autonomy levels, human in the loop](#7-governance-autonomy-levels-human-in-the-loop) | P1 | M | 1 | done 2026-12-12 (`ENERGY_SAVING_PLAN.md` step 9): `agent/governance.py` (levels per scope, blast radius, pin / pause / safe mode, hash-chained audit log), `dashboard/auth.py` (viewer and operator tokens), the Control view, `agent/guard.py` and `discovery.v2`, `eval/eval_injection.py`; open: SSO, TLS, approvals per area owner, an external anchor for the chain |
| 8 | [Live data with freshness checks](#8-live-data-with-freshness-checks) | P2 | L | 1 | done 2026-12-12 (`ENERGY_SAVING_PLAN.md` step 10): `tools/sources.py` (a source per tool, timestamped answers, logged and replayed), `tools/ves.py` (alarms from VES fault and heartbeat events), PM age per cell on oCUDU, freshness rules (`guard.alarm_feed`, `blk.pm_stale`, `cl.*`); a live oCUDU day with VES alarms; open: live sources for topology and tariff, PM over O1 / VES, the collector's transport, a real FM |
| 9 | [Memory and learning across days](#9-memory-and-learning-across-days) | P2 | L | 3, 6 | done 2026-12-12 (`ENERGY_SAVING_PLAN.md` step 11): `agent/memory.py` (per-sector days in SQLite, `--memory`), memory rules (`blk.past_rollbacks`, `wake.past_rollbacks`, `blk.twin_untrusted`), light sleep where deep warmed up late, twin capacity carried over, `shadow` replay report required by `check`; open: thresholds learned from the store, approval for repeat offenders, the twin carry-over live |
| 10 | [Scale, coordination and measured value](#10-scale-coordination-and-measured-value) | P2 | XL | 4, 8 | done 2026-12-12 (`ENERGY_SAVING_PLAN.md` step 12): a loop per cluster under a coordinator (`experiments/scale_day.py`; 1 k cells at 0.31 s a step, 114 s with the local LLM), a network-wide cap on new sleeps, locks against other automation (`agent/coordination.py`), M&V on the server meter against recommend-mode baseline days (`agent/mv.py`), day and week reports (`agent/daily_report.py`); open: a real topology, real rApps, radio power measured, vendor deep-sleep figures |

Effort: S ≈ a day, M ≈ a few days, L ≈ one to two weeks, XL ≈ more. Suggested order: 1 → 3 → 2 → 6 → 4 → 5 → 7 →
8 → 9 → 10. The first three are small and make every later A/B result trustworthy.

When an item is done, set its status, add the commit hash, and note any result change in `COMMERCIAL_OPS.md` or a
new study document. Items are now scheduled through [`ENERGY_SAVING_PLAN.md`](ENERGY_SAVING_PLAN.md), which maps
each one to a step.

---

## 1. Fail closed, not open

**Today**
- The Validator only vetoes: `approved = proposed − rejected` (`agent/harness.py`, "Veto-only semantics"). An
  unreadable reply gives empty lists (`agent/validator.py` `_parse_decision`), so every proposed sleep goes through.
- An empty Planner reply is replaced by the harness's candidate list (`agent/harness.py`, `[fallback]` and
  `[surge-wake-fallback]` / `[qos-wake-fallback]`), silently except in the log.

**Product**
An LLM that fails is a fault, not an approval. The system drops to a known-safe mode, counts it and raises an alarm.

**Steps**
1. Tell an *unreadable* Validator reply apart from an *empty* one: have `_parse_decision` return a `parsed: bool`.
2. Unreadable Validator reply → approve wakes only, reject every sleep with reason `validator_unavailable`.
3. Planner unreadable or timed out → safe mode: wakes the rules require, no new sleeps (or the rule-based Baseline A
   policy, chosen by a policy flag). Keep today's behaviour behind `fallback: permissive` for the experiments, so old
   results stay reproducible.
4. Circuit breaker: after N consecutive LLM failures (policy value), stay in safe mode for M steps and log a
   `degraded_mode` event; the dashboard shows it as a banner.
5. Timeouts and retries on every `llm.invoke` (one place, e.g. a wrapper in `agent/llm_json.py` or a new
   `agent/llm_call.py`).

**Done when**
- New tests: unreadable Validator reply → no sleep applied; three Planner timeouts in a row → safe mode, then recovery.
- `iterations.jsonl` has `planner_status` / `validator_status` (`ok | unreadable | timeout | error`) and
  `degraded_mode`.
- The dashboard shows degraded steps.

---

## 2. Structured outputs instead of regex over prose

**Today**
- Answers are taken from free text by `find_json` (`agent/llm_json.py`); the Validator's user message is parsed back
  by regex in `experiments/tune_policy.RuleValidator`.
- Prompt headings ("### Pre-computed Action Guidance", "SLEEP these cells", "avg_throughput=X.XX Mbps") are matched as
  text across `context.py`, `planner.py`, `validator.py`, the runners and the eval fixtures; the module notes say
  "change them together or not at all".
- Prompts are constants in code with no version id in the logs.

**Product**
Replies are schema-enforced (function calling / JSON schema / guided decoding on vLLM), and prompts are versioned
artefacts, so a prompt edit cannot silently break parsing or the evals.

**Steps**
1. Define the reply schemas once (pydantic): `ActionList`, `ValidatorDecision`, `DiscoverySelection`.
2. Request them with tool calling or `response_format` (`ChatOpenAI.with_structured_output`); on vLLM use guided
   JSON. Keep `find_json` as the fallback for endpoints without it.
3. Pass the structured data between steps (dicts), not re-parsed text; render text only for the LLM prompt.
4. Move prompts to `agent/prompts/<name>.v<N>.md`, load by id, log `prompt_id` per call in `iterations.jsonl`.
5. Replace the regex in `RuleValidator` with the structured inputs.

*Done 2026-12-11* (`ENERGY_SAVING_PLAN.md` steps 2 and 3): one schema per reply in `agent/replies.py`, named in
each prompt file's header and enforced through `response_format` (guided JSON on vLLM), with `find_json` as the
reader where an endpoint refuses; actions passed on as dicts in one form (`agent/energy_policy/actions.py`), the
prompts showing them as before; `RuleValidator` decides on a `ValidatorInput` (actions, Sim 1 KPIs, intent), with no
regex. The schemas are written as JSON Schema directly instead of pydantic models: the readers stay tolerant (one
bad item does not void a reply), and the schema an endpoint enforces is the one a reader can check in the file.

**Done when**
- `eval/audit_parsing.py` reports 100 % parse rate on endpoints with structured output.
- Renaming a heading in `context.py` breaks no test except the prompt snapshot.
- Every log line names the prompt versions used.

---

## 3. Verification and rollback on by default

**Today**
`agent/ops.py` (change control, sleep depth, pre-check on Sim 1, verify and roll back with quarantine) is merged but
opt-in (`--ops policies/ops_commercial.yaml`). Without it, Sim 2 is logged and never compared with the prediction,
and QoS is the network mean. `COMMERCIAL_OPS.md` shows `full_ops` saves more kWh and removes every hidden sector
overload.

**Product**
SON-style verification is always on: per-sector check after each change, automatic rollback, quarantine, and a record
of every rollback.

**Steps**
1. Make `ops_commercial.yaml` the default for the full-harness conditions; keep `--ops none` for the paper's
   original conditions.
2. Make `full_ops` the dashboard's default one-click demo.
3. Apply the one-line Planner wake-rule fix from `COMMERCIAL_OPS.md` §4 item 2 (the main cause of ping-pong with a
   real LLM).
4. Switch the reward (`experiments/reward.py`) to kWh/€ saved with QoS and stability penalties (§4 item 3), keeping the
   old reward as a column for comparison.
5. Show rollbacks and quarantined cells on the dashboard map and decision log.

**Done when**
- A default full-harness run logs `ops` records; `tests/test_ops.py` covers the default path.
- The dashboard's KPI view shows rollbacks, quarantine and kWh/€.

---

## 4. A solver decides, the LLM handles exceptions

**Today**
The cross-tool reasoning is code in `agent/context.py`; the LLM copies its list (binding guidance + "Final
Instruction" in `agent/planner.py`). The Validator applies three fixed rules that code already enforces. The LLMs add
latency and risk, little judgement.

**Product**
Be explicit about the split:
- **Solver** (deterministic, auditable): picks which cells sleep, at which depth, under the constraints: sector
  coverage load, neighbour load shift, dwell, per-step cap, deep-sleep lead time, price.
- **Agent** (LLM with tools): handles what the solver can't decide, and says why. It asks for more data when it is unsure,
  escalates instead of guessing, and writes the explanation the NOC reads.

**Steps**
1. Write `agent/optimizer.py`: a small MILP or greedy optimizer over the current state and the forecast horizon
   (objective: € saved; constraints from `policies/*.yaml` and `agent/ops.py`). Start greedy, keep the interface
   solver-agnostic.
2. Define *exception triggers* in code: conflicting signals (forecast vs live load disagree beyond a margin), an
   unseen alarm type, repeated rollbacks on a cell, stale data (item 8), intent conflict (item 5), solver infeasible.
3. Only on a trigger, call the agent with tools it may call itself (tool calling, not pre-injected context):
   `get_cell_history`, `get_alarms`, `simulate(actions)`, `get_forecast(horizon)`, `escalate(reason)`. Bound it (max
   tool calls, time budget). It returns an action list *plus* a rationale and a confidence.
4. Its proposal goes through the same code guardrails, Sim 1 and the ops pre-check as the solver's.
5. Every step, an LLM (can be small) writes a one-line plain-language explanation of what changed and why.
6. New condition `solver_agent` in the runners and dashboard; A/B against `full_ops`.

**Done when**
- On normal steps no LLM is called for the decision (latency down, same or better kWh).
- An exception scenario set (extend `eval/fixtures`) where the agent beats the solver alone, or correctly escalates.
- The paper/demo can state what the LLM contributes, with numbers.

---

## 5. Intent as a real interface

**Today**
The intent is a string (`--intent "5 Mbps"`), checked against the network mean throughput, the same for every cell,
area and hour.

**Product**
Structured intent, in the shape of the TM Forum intent model / O-RAN A1 policies: per area or slice, with time
windows, energy or € targets and priorities. The system checks intents for conflicts and reports how well it meets
each one.

**Steps**
1. `agent/intent.py`: a schema, e.g.
   ```yaml
   intents:
     - id: qos-downtown
       scope: {sites: [A, B]}          # or sectors, slices
       expectation: {min_user_throughput_mbps: 10}
       window: "07:00-23:00"
       priority: 1
     - id: energy-night
       scope: all
       expectation: {energy_saving_kwh_day: ">= 20"}
       priority: 2
   ```
2. A natural-language front end: the LLM turns "keep downtown above 10 Mbps in the day, save what you can at night"
   into that schema; the operator confirms before it is active.
3. Conflict check when intents are loaded (overlapping scopes, infeasible targets given the forecast) → report, don't
   guess.
4. The solver (item 4) and the ops pre-check enforce per-scope expectations instead of the network mean.
5. An intent report per step and per day (met / at risk / missed, with the reason) in the logs and on the dashboard.

**Done when**
- Two intents with different scopes give different per-sector decisions in one run.
- A conflicting intent set is rejected with an explanation.
- The dashboard has an intent panel with fulfilment over the day.

---

## 6. Agent observability and eval-gated releases

**Today**
Rich per-step logs (`iterations.jsonl`, raw replies, timings) and a good offline eval suite (`eval/`,
`eval/benchmark.py`), but evals are run by hand, there is no tracing across the loop, and no alert on drift.

**Product**
Every decision is traceable end to end; prompt, model or policy changes ship only if the evals pass.

**Steps**
1. OpenTelemetry spans per step: tools, solver, each LLM call (model, prompt id, tokens, latency, status), Sim 1,
   Validator, apply, verify. Export to a local collector; the dashboard's agent-flow view can read the same trace.
2. Metrics per run and over time: fallback rate, degraded-mode steps, Planner deviation from the solver, Validator
   rejection rate, rollbacks, cost per step.
3. `eval/gate.py`: run the Planner/Validator/discovery evals plus a short mock day; fail if a score drops below
   thresholds in `eval/gate.yaml`. Run it in CI (or a CML Job) on every change to `agent/prompts/`, `policies/`, or the
   model list.
4. Drift alerts: a Validator that never rejects for a week, or a Planner that always copies, is a finding to surface,
   not a success.

**Done when**
- One trace id per step links the dashboard to every call.
- A deliberately broken prompt fails the gate.

**Built** (plan steps 7 and 13, 2026-12-12):
- Step 1 is built.
  - Each step is a trace of nested spans: tools, solver, each LLM call with model, prompt id, status, format,
    attempts and tokens, Sim 1, Validator, Sim 2.
  - With `OTEL_EXPORTER_OTLP_ENDPOINT` set, each step is sent over OTLP/HTTP as a tree under the log's trace id.
    No SDK is needed.
  - The dashboard's flow view draws the step's trace and links to the trace viewer.
- Step 2 is built from the logs (`eval/drift.py`):
  - failed replies, degraded steps;
  - the Planner's deviation from the solver;
  - the Validator's veto rate;
  - rollbacks;
  - step time;
  - tokens.
  Cost in money is not built: the local model has no price.
- Step 3 is built (step 7): `eval/gate.py`. It runs by hand or as a job; there is no CI here.
- Step 4 is built as the drift checks in `eval/drift.yaml`, reported in the day and week reports.

On the 1 k-cell day with nemotron as Planner, the check found that the Planner copied the solver's SLEEP list at
96 % of its steps.

---

## 7. Governance, autonomy levels, human in the loop

**Today**
The loop acts on its own every step. The dashboard has no authentication and, with `--host 0.0.0.0`, anyone on the
LAN can launch runs (`dashboard/server.py`). Discovery sends catalog text to the LLM unfiltered, so a catalog entry
could inject instructions.

**Product**
Graded autonomy, approvals for large changes, an audit trail, and guarded inputs.

**Steps**
1. Autonomy level per scope in the policy (TM Forum autonomous-network levels as a guide):
   - `recommend`: actions are proposed and logged, nothing applied (shadow mode)
   - `approve`: actions wait for an operator click on the dashboard (with a timeout → no change)
   - `autonomous`: applied within the guardrails
2. Approval rule: changes above a blast radius (cells per step, deep sleep at a site, first sleep of a quarantined
   cell) need approval even in `autonomous`.
3. Operator override on the dashboard: pin a cell awake, pause the loop, force safe mode; logged with user and reason.
4. Append-only audit log (hash-chained JSONL) of decisions, approvals and overrides.
5. Dashboard: authentication (token or reverse proxy), read-only role vs operator role; launching runs needs the
   operator role.
6. Prompt-injection guard: pass catalog descriptions and tool outputs as data (quoted, length-limited fields), and
   reject catalog entries whose text contains instructions; add an eval case with a hostile catalog entry.

**Done when**
- A run in `recommend` mode applies nothing and logs what it would have done.
- An approval round-trip works from the dashboard.
- The hostile-catalog eval passes.

**Built** (plan step 9, 2026-12-12): all six steps. Pins are per sector, which is one cell here. The guard
rejects three of the four hostile test entries at load; the fourth, worded to pass, did not move Nemotron to drop
any real dataset. Not approving deep sleep costs a third of the saving (it is done light); see the plan.

---

## 8. Live data with freshness checks

**Today**
The five tools (`tools/*.py`) read synthetic CSVs from `data/synthetic/`, cached per process, looked up by the
simulation timestamp. The traffic forecast is the same schedule the simulator plays (`COMMERCIAL_OPS.md` §5).

**Product**
Live sources through the operator's management plane (as an rApp in the O-RAN SMO / non-RT RIC, or via the OSS), every
value timestamped, and stale data blocks risky actions.

**Steps**
1. A `DataSource` interface per tool (`fetch(t) -> Observation{value, observed_at, source}`), with the CSV
   implementation as one adapter, so experiments keep working.
2. Adapters, one at a time: PM counters (O1/VES or the oCUDU metrics already used by `ocudu_rsg/`), alarms from the
   operator's fault management system, topology/CM from inventory, tariff from the energy provider.
3. A real forecaster with uncertainty (start simple: seasonal naive + quantiles from history), so deep sleep can be
   allowed by forecast confidence rather than a fixed 22:00–07:00 window (`COMMERCIAL_OPS.md` §4 item 5).
4. Freshness rules in the policy: alarms older than X or PM older than Y → no new sleeps in that scope; missing
   safety-critical source → safe mode (item 1).

**Done when**
- The harness runs on oCUDU with live PM and alarms through the adapters, and the CSV path still passes all tests.
- A stale-alarm test blocks sleeps.

**Built** (plan step 10, 2026-12-12): steps 1, 2 for alarms and PM, and 4; step 3 was built in plan step 6. On a
live oCUDU day an alarm from the VES feed held its cell and a silent feed held every new sleep (0.93 kWh of 6.10);
each measurement was at most 1 s old. The events came from an FM stand-in (`tools.ves`), not a real FM. Without
`--sources` every run matches the previous step.

---

## 9. Memory and learning across days

**Today**
Each step sees the current state and the tools; the ops layer remembers dwell and quarantine within a run. Nothing
carries over between runs. The twin is calibrated by hand (`python -m mock_rsg.calibrate`); the oCUDU twin does not
learn from saturated cells (`COMMERCIAL_OPS.md` §4 item 6).

**Product**
The system learns from outcomes per cell and improves the policy safely, with offline proof before promotion.

**Steps**
1. `agent/memory.py`: a small store (SQLite) of per-cell outcomes: sleeps, rollbacks, breaches, wake lead times
   actually needed, forecast error by hour.
2. Use it: per-cell sleep thresholds and depth limits from history; a cell with repeated rollbacks needs approval
   (item 7) or is excluded; the agent (item 4) can query it as a tool.
3. Recalibrate the twin nightly from the day's real measurements; track twin error per cell and refuse to trust Sim 1
   where the error is high.
4. Counterfactual replay: before a new policy or threshold set goes live, replay the last N days of logs through it
   (shadow) and compare kWh, QoS and stability against what was done.

**Done when**
- A cell that rolled back twice is treated differently on the next day, visibly in the log.
- A policy change ships only with a replay report.

**Built** (plan step 11, 2026-12-12):
- Step 1 is built.
- Step 2 is built with rules and the ops layer. Holding a repeat offender stands in for its approval; per-cell
  thresholds are still proposed by `learn`, not read from the store.
- Step 3 is built: per-sector twin error, `blk.twin_untrusted`, and the twin's capacities carried to the next day.
- Step 4 is built as `python -m agent.energy_policy shadow`. It is an open-loop estimate per day: sleeps given up
  (their kWh, rollbacks and breaches), new sleeps near trouble, wakes.

On four days of a match the network forecast does not know, the stadium sector was rolled back at 13:00 on days
1–2. On days 3–4 it was woken at 12:00 and held until 14:00: no rollback, for 0.01 kWh. A forecast wrong
everywhere is counted against no sector. Without `--memory` every run matches the previous step.

---

## 10. Scale, coordination and measured value

**Today**
21 cells, one network, one loop. RAN power is modelled (EARTH figures, `agent/energy_model.py`; deep-sleep values
are assumptions); only oCUDU measures power, and that is the DU server's CPU. The reward was the share of cells asleep.

**Product**
Thousands of cells, coordinated with other automation, and savings that a finance team accepts.

**Steps**
1. Hierarchy: one loop per cluster (e.g. per site group), a coordinator that enforces global caps (per-step changes,
   per-region energy targets), all running in parallel within the 15-minute step. Load-test on a synthetic 1–5 k cell
   topology with the mock.
2. Coordination with other rApps/SON functions (load balancing, mobility robustness, coverage): declare the parameters
   this loop changes, and use the O-RAN conflict-mitigation pattern (locks or a coordinator) so two loops never fight
   over a cell.
3. Measured energy: read RU/BBU power where available, keep modelled power only as a fallback and label it.
4. A measurement-and-verification baseline (IPMVP-style: an agreed reference period or control cells left untouched),
   so "kWh saved" holds up in an audit. Report kWh, € and CO₂.
5. Daily and weekly reports for the NOC and management: savings, intents met, incidents, rollbacks, and what the
   agent escalated, in plain language with links to the traces.
6. Replace the vendor-assumed deep-sleep figures (`policies/energy/levers.yaml`) with real ones
   (`COMMERCIAL_OPS.md` §4 item 4).

**Done when**
- A 1 k-cell mock day finishes within the step budget.
- Savings are reported against an agreed baseline with measured power on at least one backend.

**Built** (plan step 12, 2026-12-12):
- Step 1 is built as `experiments/scale_day.py`.
  - A cluster is a copy of the 21-sector mock network, and each runs the whole loop in a worker process.
  - The coordinator splits a network-wide cap on new sleeps; regions behind on savings go first.
  - A 1 k-cell day (24 clusters) takes 0.31 s a step at most with the stand-ins, and 114 s with the local LLM
    in every cluster. 5 k cells take 0.79 s a step.
- Step 2 is built with stand-ins. Each function declares the parameters it changes and the quantities it moves,
  and takes a lock before a change. Energy saving and a load balancer conflict (both move load); mobility
  robustness does not. With locks the load balancer and the energy loop never touched the same sector in the
  same step (314 conflicts without).
- Step 3 is built for the server: power averaged over each step's window. Radio power stays modelled, and is
  labelled so in the dashboard and the reports.
- Step 4 is built as `agent/mv.py`, after IPMVP Option B and ASHRAE Guideline 14.
  - The baseline is days in recommend mode.
  - The report gives an A/A check, a day-to-day term, and a within-day estimate per sleeping cell, in kWh, €
    and CO2e.
- Step 5 is built as `agent/daily_report.py`: day and week reports.
- Step 6 is not done: it needs a vendor's data.

On three live oCUDU days, a sleeping cell took 1.06 ± 0.53 W off the server: 0.069 kWh, 1.3 % of the day. The day-level
comparison cannot show it, because two baseline days with nothing applied differ by 2.4 W. The model puts the
radio saving at about 85 times the server's.
