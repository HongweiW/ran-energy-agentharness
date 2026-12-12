# Running the harness on oCUDU and a local LLM

Status 2026-12-09: the code is in place and tested offline (`tests/test_ocudu_rsg.py`, on a fake oCUDU). It has
**not yet run against a live DU / CU-CP or the local LLM**. Section 3 lists what to check first.

## 1. What connects to what

```
 harness (experiments/*_vtzcycle.py, unchanged)
   │ make_sim_fns: observe / Sim 1 / Sim 2
   ▼
 ocudu_rsg.Scenario  (RAN_BACKEND=ocudu)
   ├── Sim 1 ──────────► TwinScenario: capacity per cell, refitted from every live measurement (no network access)
   └── observe, Sim 2 ─► LiveTransport
          ├─ CU-CP remote control (OCUDU_CUCP_WS, :8002)  cell_lock / cell_unlock / cell_status
          ├─ DU remote control    (OCUDU_DU_WS,   :8001)  test_mode_traffic_set (per-cell load), metrics_subscribe
          └─ Grace power meters (hwmon)                    server power, logged per step

 tools/ ── HARNESS_DATA_DIR=data/ocudu ── ocudu_rsg/build_data.py (topology + measured history)
 LLM ───── AUTH_MODE=local, CDSW_API_URL=http://localhost:8000/v1 (vLLM: Nemotron or Qwen3)
```

It reuses the existing work:

| From | What the harness uses |
|---|---|
| upstream oCUDU (in `~/agentran_demo/ocudu`, commit `ea1f0fe`, 2026-11-27) | `cell_lock` / `cell_unlock` / `cell_status` on the CU-CP: the cell is deactivated over F1AP (gNB-CU Configuration Update, TS 38.473), its UEs released. This is the real sleep action |
| MWC27 `scripts/tmexp/ocudu_test_mode_traffic.patch` (`~/ocudu202608/ocudu_tm`) | `test_mode_traffic_set`: live per-cell load from test UEs, so the 24 h schedule drives a real scheduler without radios or UEs |
| MWC27 `real/configs/du_12c.yml`, `real/telemetry.py` | the 12-cell test-mode DU, the DU metrics fields, the Grace power meters |
| agentran `ocudu_demo/scripts/llm.sh`, MWC27 `scripts/llm.sh` | Nemotron-3-Nano in vLLM on :8000 |

### What is real, emulated or synthetic

| Part | Source |
|---|---|
| Sleep / wake | **real**: CU-CP cell lock / unlock |
| Scheduler, PRB use, per-UE DL rate | **real**: oCUDU DU in test mode (CQI fixed at 15, no radio channel) |
| Server power | **real**: Grace module / CPU meters (the DU's compute, not a radio unit's power amplifier) |
| Users moving off a sleeping cell | **emulated**: `ocudu_rsg/traffic.py` moves their load to N1 neighbours and the sector's N12 cell. Test mode has no mobility |
| Traffic level over the day | the harness's schedule (`_TRAFFIC_PROFILES`), as with VIAVI |
| Sim 1 | **model**: the twin, fitted to oCUDU's measurements; each Sim 2 logs its error (`extra.twin_error`) |
| History (`historical_kpi.csv`) | **measured** once oCUDU runs exist (`build_data --runs`), synthetic before that |
| Users per cell (`RRC.ConnMean`) | the users the traffic emulation places on each cell, those its test UEs stand for (plan step 4) |
| Uplink PRB (`RRU.PrbTotUl`) | **modelled** from those users (`topology.yaml`: `user_ul_rate_mbps`, `ul_capacity_mbps`, `sector_ul_factors`): the test UEs send a fixed 0.5 Mbit/s |
| Service mix (`service_mix.csv`) | synthetic, cut to the topology's cells (`generators/generate_service_mix.py`) |
| Capacity levers (RF channels, bandwidth; plan step 5) | **emulated**: a DL PRB cap per cell (DU `cell_limits_set`, `dl_max_rbs = round(nof_prb × share)`, 0 = none), so the scheduler, the PRB use and the users' throughput react for real; read back at start with `cell_limits_get`. A cut cell's PRB % is of its capped PRBs. The watts are modelled (`levers.yaml`): the DU runs on `ru_dummy` |
| Neighbour / load-shift data | from `topology.yaml`, the same rule the emulation applies |
| Faults | synthetic (`data/ocudu/faults.csv`), or with `--sources` (plan step 10) VES fault and heartbeat events from a spool (`tools/ves.py`). On the lab stack an FM stand-in writes them; a real deployment points the spool at its VES collector |
| PM freshness | **real** (plan step 10): each cell's measurement carries its age, the time since its newest DU report reached the harness (`n1_pm_age_s`, `n12_pm_age_s`). A cell on air that stops reporting is infinitely old, so it is not slept, rather than read as idle at 0 % PRB |
| Maintenance, prices | still synthetic (`data/ocudu/PROVENANCE.json` lists each file) |

The topology (`ocudu_rsg/topology.yaml`) has 2 sites × 3 sectors × (N1 + N12) = 12 cells, the size MWC27's DU already runs.
Six N1 cells can sleep, against 21 in the VIAVI scenario. Cell counts in the harness come from the KPIs, so nothing else
changes.

## 2. Bring-up

1. **One oCUDU build with both features.** `cell_lock` is upstream since November 2026; the test-mode traffic patch is
   against the August base (`6065c77c9f`). `git apply --check` of the patch on `ea1f0fe` fails in 4 files
   (`du_high_remote_commands.{h,cpp}`, `o_du_high_unit_factory.cpp`, `du_high_config_cli11_schema.cpp`), all of them
   command registration, so this is a mechanical rebase. Do it in a new clone (e.g. `~/ocudu202612/ocudu_es`), not in
   `~/agentran_demo/ocudu`, which carries the uncommitted PRB-blocklist patch. Build `odu` and `ocucp`
   (`taskset -c 65-71 make -j7 odu ocucp`, as in MWC27).
2. **DU config.** Start from MWC27 `real/configs/du_12c.yml` (`python -m real.loadctl du-config`). Keep
   `test_mode.test_ue.nof_ues: 32` and add `start_idle: true`, keep `metrics.enable_json` with a 1000 ms period and
   `remote_control` on :8001. The PCIs must match `topology.yaml` (N1 = PCI 1-6, N12 = PCI 7-12). For a realistic
   offload limit give the N12 cells a narrow carrier (`cell_cfg_low_band_coverage_layer.yml`: 10 MHz) and set
   `layers.N12` in `topology.yaml` to match. With 100 MHz everywhere nothing saturates and every sleep looks free.
3. **CU-CP config.** MWC27's `cu_cp.yml` has no remote control. Add `remote_control: {enabled: true, bind_addr:
   127.0.0.1, port: 8002}`.
4. **Start them** like `scripts/tmexp/run.sh up` (DU in its own netns, MWC27 real mode down: one driver of the DU
   zone at a time). If you keep tmexp's port 18001, set `OCUDU_DU_WS=ws://127.0.0.1:18001`.
5. **Smoke test, before any agent:**
   ```bash
   RAN_BACKEND=ocudu python - <<'EOF'
   from ocudu_rsg.scenario import Scenario
   s = Scenario()                      # reads cell_status of the 6 N1 cells: proves the CGIs are right
   sim = s.simulation(); sim.start(); sim.command("turn_off", "S1/N1/C1"); sim.run_for("10s")
   print(sim.query("CellReports", 0, 10)); print(sim.extra_kpis())
   sim = s.simulation(); sim.start(); sim.run_for("10s")   # wakes it again
   print(sim.query("CellReports", 0, 10))
   EOF
   ```
6. **Data:** `python -m ocudu_rsg.build_data` (needs `data/synthetic/` first), and after a few runs
   `python -m ocudu_rsg.build_data --runs output/run_*` to replace the history with measured data.
7. **Run:** `RAN_BACKEND=ocudu HARNESS_DATA_DIR=data/ocudu python experiments/full_harness_vtzcycle.py --intent "5 Mbps"`.
   One step takes about unlock 5 s + settle 5 s + window 5 s, so 96 steps take about 25 min (`OCUDU_*_S` to tune).
   `run_config.json` records `"backend": "ocudu"`; `mock_rsg/calibrate.py` now skips such runs.

**Local LLM.** `.env`: `AUTH_MODE=local`, `CDSW_API_URL=http://localhost:8000/v1`, `LLM_MODEL=nemotron` (or the
served name of whatever runs there; now that is `qwen3-32b`, served for another project). Start Nemotron with
`~/agentran/ocudu_demo/scripts/llm.sh up` once the GPU is free. Before a network run, score the model offline:
`python -m eval.run_evals` and `python -m eval.eval_discovery`. These need only the endpoint.

## 3. Check these first (open risks)

- **`cell_lock` with test-mode UEs.** Locking releases the cell's UEs at the CU-CP. Test UEs live inside the DU's MAC,
  so check that they come back after `cell_unlock` (and that `start_idle` keeps the Msg4 problem away). If they don't,
  re-send the traffic plan after the unlock (the backend already does) or restart the cell's test UEs.
- **Does a locked cell stop costing compute?** The DU should stop the cell's PHY/MAC, but with the dummy RU the
  slot processing may continue. Compare the Grace power and the DU's busy cores with 0 and 6 N1 cells locked at the
  same load. This decides whether "server power" can be the energy metric.
- **Metrics of a locked cell.** The parser reads a missing cell as 0 PRB. Check the DU really drops it from the
  report and does not send stale numbers.
- **The NCI.** `topology.yaml` assumes oCUDU's default `gnb_id` 411/22 bits and `sector_id` = cell index. Step 5
  fails fast if not.
- **The VTZ check prints "variation NOT detected"** when no cell saturates: per-user throughput is then the offered
  8 Mbit/s at any hour. That is the point of the narrow N12 carrier in step 2.

## 4. Making the study more realistic

Ranked by what they change in the conclusions:

1. **Measure energy in watts, not in "cells asleep".** The reward counts the fraction of N1 cells asleep, which treats
   every cell and every hour alike. Use a base-station power model per state, like 3GPP TR 38.864 (Rel-18 network
   energy saving): relative power for active, micro, light and deep sleep, with the transition time and energy of
   each. Add the measured compute power from the server. Then a short sleep that costs a transition saves nothing,
   and the price tool weighs watts.
2. **Make the switch itself cost QoS.** `cell_lock` releases UEs, and a real network would first hand them over. The
   O-RAN energy-saving use case does bar → hand over → deactivate. oCUDU has `cell_bar` and CU-CP handover commands. Use
   a minimum dwell time, count the users disrupted, and add wake-up latency. This is where an LLM agent can earn its
   place over a threshold rule.
3. **Report the cell-edge user, not the mean user.** The intent is met on the mean per-user throughput. Use the 5th
   percentile (and the DU's per-UE buffer as a delay proxy). The mean hides exactly the users a sleeping cell hurts.
4. **Use real traffic, not a 7-step schedule.** The schedule has 7 levels, the same every day, and the forecast tool
   knows it exactly, so "surge prediction" is perfect by construction. Drive the DU from a public city-scale trace
   (e.g. the Telecom Italia Milan data), add noise to the forecast, and use the patch's Poisson / FTP-3 arrival
   profiles so PRB use varies within a step.
5. **Connect the other projects' real data.**
   * Faults: the CU-CP's `cell_status` (operational state) and the agentran incident classifier
     (`ocudu_demo/telemetry/catalogue.yaml`) instead of `faults.csv`.
   * Interference: the PHY-tap per-PRB interference (IoT) counter.
   * Then the safety rules act on real events: don't sleep a cell next to an active interference incident, or into
     one.
6. **Keep checking the twin.** Every Sim 2 now logs the twin's error. The VIAVI work showed that a twin which ranks
   policies wrongly makes tuning harmful. Tune on the twin only while that error stays small.
7. **Make the LLM part dependable.**
   * Use vLLM's reasoning parser (Nemotron) or guided JSON (`response_format`) so replies always parse.
   * Compare Nemotron and Qwen3 with `eval.benchmark --repeat 3`.
   * Record each step's LLM latency next to the 15-minute step: an rApp has minutes, an xApp has milliseconds.
8. **Statistics.** Run several days and seeds per condition and report confidence intervals; one 96-step run per
   policy is a single sample.
9. **Speak O-RAN.** Expose the same actions as E2SM-RC / O1 cell on-off and the KPIs as E2SM-KPM, so the Planner
   becomes a non-RT rApp. AgentRAN's roadmap already lists "port to OCUDU".

## 5. Status 2026-12-09/10 night (pick up here)

**Built:** `~/ocudu202612/ocudu_es`, branch `energy_saving`. It is upstream `ea1f0fe` plus 2 local commits:
1. `093ad4cc83`: MWC27's test-mode traffic and cell-limits work, rebased and ported to upstream's API changes.
2. `9a2ce5f0cc`: DU remote commands `cell_deactivate` / `cell_activate`, and test UEs re-created after a cell
   restart.

Both commits are exported to `ocudu_rsg/run/ocudu_es_on_ea1f0fe.patch`. `ocudu_rsg/run/run.sh up|down|status|logs`
starts the network: DU remote control on :18101, CU-CP on :18102 (unused, see finding 1). Its DU config
`ocudu_rsg/run/du_12c.yml` has 6 N1 cells at 100 MHz and 6 N12 cells at 40 MHz.

**Findings:**
1. **A test-mode DU never connects to the CU-CP.** Its F1-C ends at a built-in mock CU
   (`f1c_du_test_mode_adapter`), so the CU-CP's `cell_lock` cannot reach it. Cells are switched by the DU commands
   instead. They feed the DU's F1AP the same gNB-CU Configuration Update a CU-CP sends, so the DU's own
   stop_cell / start_cell runs. `OCUDU_LOCK_VIA=du` is the default; `cucp` is for a DU with real F1.
2. **Test UEs were lost after a reactivation.** Fixed: the controller re-creates a cell's UEs when its slot stream
   resumes, and all 32 are back within 2 s.
3. **`module_w` includes the GPU.** It moves with the other project's vLLM. Use `cpu_w`.
4. **With 100 MHz on every cell nothing congests,** so every sleep looks free. With 40 MHz N12 cells the network
   behaves like a real layered network:

   | Load | N1 cells asleep | Per-user throughput (Mbit/s) | Worst sector (Mbit/s) | N12 PRB use |
   |---|---|---|---|---|
   | 0.1× (night) | all 6 | 8.66 | 8.65 | 4–19 % |
   | 2.0× (evening peak) | none | 8.21 | 8.09 | 23–95 % |
   | 2.0× (evening peak) | all 6 | 4.06 | 2.50 | 68–99 % |

**Overnight batch:** `python -m ocudu_rsg.night_batch`, results in `output/ocudu_night/<stamp>/batch.jsonl`, log in
`output/ocudu_night_batch.log`. It runs:
* a power sweep (CPU power for 0 / 2 / 4 / 6 N1 cells asleep, at 0.1×, 1.0× and 2.0× load);
* three 96-step episodes on the live network: the full harness with the default policy, the full harness with
  `tuned_calibrated`, and the rule baseline.

The LLM steps use the tuner's stand-ins (`FallbackPlanner` / `RuleValidator`), so no GPU is used.

**Next:**
* Run the same episodes with the local LLM once the GPU is free (`AUTH_MODE=local`).
* Rebuild `data/ocudu` from the runs: `python -m ocudu_rsg.build_data --runs output/run_*_ocudu_*`.
* Compare the twin's Sim-1 error over the night.
* Use the arrival profiles (Poisson) for traffic noise.

**Result of the 2026-12-09 batch (`output/ocudu_night/20261209_231347`): the power sweep is valid, the three runs are not.**
The runs shared one `Scenario`, and `make_sim_fns` scales every step from the UE count it finds on its first call,
so each run started from the count the previous stage left behind: the default run at 2x the nominal load, the
tuned run at 0.1x and the rule run at 0.01x. That is why the rules "slept everything all day". Fixed on 2026-12-10
(`reset_load()` in `night_batch.py`, before each run); rerun with `python -m ocudu_rsg.night_batch --stages runs`.
