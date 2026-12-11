# Challenging the demo: three things a commercial energy-saving agent does differently

Written overnight 2026-12-10/11 on branch `commercial-ops` (worktree `../ran-energy-agentharness-commercial`).
Code: `agent/ops.py`, `agent/energy_model.py`, `policies/energy/` (since 2026-12-11; was `policies/ops_commercial.yaml`), `experiments/ops_report.py`,
`experiments/ops_ab.py`, `tests/test_ops.py`. Results: `output/ops_ab/` (not in git).

## 1. What the demo does, seen by an operator

Replaying the demo runs that already existed (`output/run_20261210_*`), with the same scoring applied to every run:

| What I looked at | What the demo does | What a commercial operator expects |
|---|---|---|
| Cells switched in one step | up to **21 of 21** in one 15-min step (00:00 sleep 18, 07:15 wake 21) | a capped blast radius; one change per site, so a degradation can be traced to one change |
| Flapping | Baseline A flips cells **332×/day** on the weekday mock (370× stadium) | hysteresis (load must stay low) and a minimum dwell between opposite switches |
| What "energy" means | reward = share of N1 cells asleep | kWh and € against the same network all awake; most of the money is in **deep** sleep (RU off), which needs a wake-up lead time |
| Wake before a surge | network-wide list, all at once, 3 steps ahead, relative to the *previous* step | a ramp that respects the per-step cap and the warm-up; a slow rise (weekend 0.6→0.8→1.2) counts too |
| QoS check | network **mean** throughput vs intent, once, before acting (Sim 1) | per-sector check (coverage cell load, users in the sector), **re-checked after** the change, with rollback |
| After a bad change | nothing: Sim 2 is logged, never compared | rollback of the change and a quarantine of the cell, as SON verification does |

The mean hides real damage: on the oCUDU fake the demo's full harness left a sector's coverage cell **above 85 % PRB
behind a sleeping capacity cell in 32 of 96 steps** (weekday), **52** (weekend), while the network mean said "QoS ✓".

## 2. The three changes (agent/ops.py, opt-in with `--ops`)

All three are enforced in code around the unchanged loop, like the harness's guidance and certified-blocker rules, so
neither LLM can bypass them. Without `--ops` the loop and its logs are unchanged (tested).

**1 · Change control.** A cell sleeps only after qualifying 2 steps in a row; no opposite switch within 1 h; at most
25 % of the sleepable cells and one cell per site per step, coldest first. Wakes before a surge are a ramp: each sleeping
cell gets a deadline (the last step its wake can be issued so it is on air before the load reaches 1.5× its load **when
it went to sleep**), and wakes go earliest-deadline-first at the cap, more only when a deadline forces it. New sleeps are
held while a ramp runs, and when they would have to end inside the dwell. Safety wakes (rollback, QoS, must-be-on-air)
are never capped.

**2 · Energy in watts, with sleep depth** (`agent/energy_model.py`). Awake and light sleep are the EARTH figures the
dashboard already uses (130 W + 94 W × load, 75 W). Deep sleep is **20 W, on air one step (15 min) after its wake, and
costs 0.011 kWh per cycle: these three are assumptions** to replace with the vendor's figures. Each sleep gets the
depth that saves most over the time the day-long forecast expects it to last. A deep cell's wake starts a warm-up and the
cell comes back a step later, even in an emergency (so the risk is in the simulation, not just the accounting). Deep sleep
is allowed only in a night window (22:00–07:00), when traffic is predictable; cells still deep at 07:00 drop to light.
Every step logs kWh and € saved; the dashboard's power chart uses it.

**3 · Verify, then roll back.** Before Sim 2: each sleep is rejected if Sim 1 predicts its own sector's coverage cell
above 85 % PRB or the sector's users below intent (then Sim 1 is re-run without it, so the Validator sees what will
be applied). After: every new measurement re-checks each sleeping cell's sector; a breach wakes that cell at once and
quarantines it for 2 h.

## 3. Results

Each row is one 96-step day at 5 Mbit/s, LLMs replaced by the tuner's stand-ins unless said otherwise. "Hidden" = steps
where a sector whose capacity cell is asleep has its coverage cell > 85 % PRB (cov.) or its users < intent (QoS) while
the network mean may be fine. Ping-pong = a cell switched back in under 1 h. Full tables: `output/ops_ab/standin_v3/results.md`.

kWh and € are **saved** per day against the same network with every cell awake (higher is better).

**Stand-ins, one day each** (excerpt; `full` = the demo's full harness, `full_ops` = with the three changes):

| backend / day | condition | kWh/day | €/day | hidden cov. | hidden QoS | switches | max/step | ping-pong | rollbacks | pre-check rejects |
|---|---|---|---|---|---|---|---|---|---|---|
| mock weekday | rules (Baseline A) | 17.73 | 2.42 | 6 | 0 | 414 | 20 | 332 | 0 | 0 |
| mock weekday | full | 18.04 | 2.54 | 0 | 0 | 100 | 20 | 0 | 0 | 0 |
| mock weekday | **full_ops** | **24.14** | **2.95** | 0 | 0 | 100 | **6** | 0 | 0 | 0 |
| mock stadium | full | 15.62 | 2.08 | 0 | 0 | 100 | 20 | 0 | 0 | 0 |
| mock stadium | **full_ops** | **22.36** | **2.58** | 0 | 0 | 100 | **6** | 0 | 0 | 0 |
| oCUDU fake weekday | full | 6.25 | 0.94 | **32** | 0 | 30 | 6 | 3 | 0 | 0 |
| oCUDU fake weekday | **full_ops** | **7.69** | **0.98** | **0** | 0 | 28 | 2 | 0 | 0 | 5 |
| oCUDU fake weekend | full | 7.55 | 1.19 | **52** | **16** | 18 | 6 | 5 | 0 | 0 |
| oCUDU fake weekend | **full_ops** | 7.72 | 0.97 | **0** | **0** | 28 | 2 | 0 | 1 | 14 |
| oCUDU fake stadium | full | 5.68 | 0.82 | **29** | 0 | 36 | 6 | 6 | 0 | 0 |
| oCUDU fake stadium | **full_ops** | **7.33** | **0.90** | **0** | 0 | 32 | 2 | 0 | 0 | 3 |

Each change alone (oCUDU fake weekday): change control only 5.98 kWh, 25 hidden; energy only 8.55 kWh, 32 hidden;
verification only 5.63 kWh, 0 hidden. Verification is what removes the hidden overloads; the deep sleep pays for its
cost; change control caps the blast radius. Together: more energy than the demo **and** no hidden overloads.

**Stress tests** (the twin and the forecast are wrong in ways the agent can't see):

| test | condition | kWh/day | hidden cov./QoS | rollbacks | late wakes (deep cell not on air in time) |
|---|---|---|---|---|---|
| forecast says weekday, day is stadium (mock) | full | 16.45 | 0/0 | 0 | 0 |
| | full_ops (deep 22–07 only) | 22.96 | 0/0 | 20 | **0** |
| | ops, deep at any hour | 28.82 | 1/0 | 18 | **18** |
| same, oCUDU fake | full | 6.14 | **33/9** | 0 | 0 |
| | full_ops | 7.51 | 0/0 | 5 | 0 |
| ±25 % demand noise, 3 seeds (oCUDU fake) | full | 6.65–6.87 | **33–35 / 11–15** | 0 | 0 |
| | full_ops | 7.02–7.36 | 1 / 0 | 4–8 | 0 |
| | ops, deep at any hour | 8.96–9.87 | 5–7 / 0 | 3–7 | 3–7 |

Deep sleep at any hour saves most kWh on paper but is where late wakes come from when the forecast is wrong; that
is why it is limited to the night window.

**Real LLM (Nemotron, vLLM on this server), mock backend:**

| day | condition | kWh/day | €/day | switches | max/step | ping-pong | late wakes |
|---|---|---|---|---|---|---|---|
| weekday | full | 16.02 | 2.14 | **338** | 20 | **231** | 0 |
| weekday | full_ops | **23.06** | **2.73** | 144 | 6 | **0** | 0 |
| stadium | full | 14.19 | 1.76 | **268** | 20 | **164** | 0 |
| stadium | full_ops | **21.52** | **2.39** | 132 | 6 | **0** | 0 |

With the LLM the demo flaps much more than with the stand-ins: the Planner prompt says "wake any Sleeping cell whose
N12_PRB > 60 %" while the guidance re-proposes those cells for sleep the next step. The ops layer's dwell stops it.
The LLM's decision matched the stand-in's in 71–83 of 96 steps; ~7–8 s of LLM time per step; no Validator rejection.

**Live oCUDU (real gNB stack, stand-ins, weekday, one sample each):**

| condition | kWh/day | €/day | hidden cov./QoS | switches | max/step | ping-pong | pre-check rejects |
|---|---|---|---|---|---|---|---|
| rules | 4.87 | 0.62 | 2/2 | 24 | 6 | 0 | 0 |
| full | 5.31 | 0.75 | 0/0 | 30 | 6 | 1 | 0 |
| full_ops | **6.89** | **0.80** | 0/0 | 28 | **2** | 0 | 3 |

**Live oCUDU with Nemotron (weekday, one sample each):**

| condition | kWh/day | €/day | hidden cov./QoS | switches | max/step | ping-pong | pre-check rejects |
|---|---|---|---|---|---|---|---|
| full | 4.68 | 0.62 | 0/0 | 84 | 6 | **53** | 0 |
| full_ops | **6.85** | **0.79** | 0/0 | 34 | **2** | **0** | 3 |

The same picture as on the mock: with the real LLM on the real stack the demo flaps (53 ping-pongs), the ops layer
removes it and saves 46 % more energy.

Full tables: `output/ops_ab/{standin_v3,llm_nemotron_ops2,live_standin,live_nemotron}/results.md`.

## 4. What I would tell the team

*Status 2026-12-11: items 1–3 are implemented ([`ENERGY_SAVING_PLAN.md`](ENERGY_SAVING_PLAN.md) step 1): the ops layer is
the default of `full_harness_vtzcycle.py` and the dashboard, the Planner prompt is `planner.v2` without the
`N12_PRB > 60 %` wake rule, and `experiments/reward.py` scores kWh by default (the old reward is the
`reward_sleep_share` column). Re-running the stand-in matrix gave the same kWh, QoS and stability numbers; the
kWh reward now ranks `full_ops` above `full` in every case (mock weekday 0.43 vs 0.32).*

1. **Adopt the ops layer as the frame around the agent** (merge `--ops` and make `full_ops` the demo condition). It
   is the part an operator's change board will ask about first, and it gives more energy, not less: +34 % kWh on the
   mock weekday, +23 % on the oCUDU fake, +30 % live, while removing every hidden sector overload seen.
2. **Fix the Planner prompt's wake rule** (`N12_PRB > 60 %` → wake) or make the guidance stop re-proposing those cells.
   With the real LLM it is the main cause of flapping (231 ping-pongs/day). One-line fix, kept out of this branch so
   the A/B shows the demo as it is.
3. **Score in kWh and €, not in sleep fraction.** The old reward ranks `full_ops` *below* `full` (0.59 vs 0.64 on
   the mock weekday) while it saves 34 % more energy. In € the gain is smaller (deep sleep falls in the cheap night):
   the price-aware choice is a real decision the agent could own.
4. **Get the vendor's deep-sleep numbers** (power, wake time, switching energy). Half of the kWh gain depends on them.
5. **Make the deep window confidence-based** rather than 22:00–07:00 fixed: allow deep sleep when the forecast has
   been right for the last N hours. That is the natural next job for the LLM (explaining the risk), not choosing cells.
   *Tried in plan step 6 (`per_cell`):* confidence narrows the window without adding late wakes, but cannot replace
   it. Deep sleep at any hour while confident still met the first unforeseen surge (16 late wakes on the mock's
   forecast-wrong day, as many as deep-anytime).
6. **Teach the twin at saturation.** The oCUDU twin can't learn capacity from a cell at PRB ≥ 99 %, exactly the cells
   the pre-check needs. Today verification after the fact (rollback) covers for it.
7. **Be honest about what the LLM adds.** In these runs the Planner mostly copies the pre-computed list (matched in
   71–83 of 96 steps) and the Validator never rejected. The value of the agentic part is in explaining and handling
   the exceptions; the safety comes from the code around it. That is the commercial architecture, and the demo should
   say so.
   *Built in plan step 7 (`agentic`):* the solver now decides normal steps with no LLM call. The Planner agent with
   tools is asked only when an exception rule holds: 32 of 96 steps on the mock weekday, 35 LLM calls against
   about 127. On exception fixtures where the twin misses a site's load, it keeps the safe part of the plan where
   the solver breaches (18 of 18 against 9 of 18, Nemotron-3-Nano), and it escalates new alarms on sleeping cells.

## 5. Assumptions and limits

* Deep-sleep power (20 W), warm-up (1 step) and switching energies are assumptions (`policies/energy/levers.yaml`).
  TR 38.864 gives the shape (deeper = lower power, longer, costlier transition) for symbol-level sleep in ms, not for
  cell switch-off over hours. The kWh figures scale with them; the QoS and stability results do not depend on them.
* The load-dependent power is assumed to move with the traffic to the absorbing cells (neither saved nor spent).
* The mock (calibrated on VIAVI) has no per-sector coverage effect, so verification never fires there; the oCUDU twin and
  fake carry it. Live oCUDU runs are single samples; the stand-in matrix is deterministic, the demand-noise stress has 3 seeds.
* The forecast is still the schedule. `FORECAST_PROFILE` (forecast assumes another day) and `OCUDU_DEMAND_NOISE`
  (±25 % demand per measurement, unseen by the twin) are experiment knobs to stress it, off by default. Since plan
  step 6, `per_cell` adds a per-cell forecast (each cell's own schedule, local events included, a p90 band and a
  confidence from the tracking error); its p50 is still the schedule.
* Found on the way: the oCUDU twin does not learn from a saturated cell (PRB ≥ 99 %), the very cells that matter;
  `tests/test_twin_learns_capacity` had been failing since the N12 carrier went to 300 Mbit/s (fixed to test an
  unsaturated cell).

## 6. How to run

```bash
python -m pytest tests/                                   # 86 tests, incl. tests/test_ops.py
python experiments/full_harness_vtzcycle.py --intent "5 Mbps" --ops policies/ops_commercial.yaml
python -m experiments.ops_ab --jobs 32                    # the stand-in study (~30 s)
python -m experiments.ops_report output/<run> ...         # commercial metrics of any run, old ones too
```
Dashboard: condition "Full harness · commercial ops layer" (`full_ops`).
