# Cloudera Blueprint: Multi-Tool Agent Harness for 5G RAN Energy Optimization

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Reproducible](https://img.shields.io/badge/Reproducible-Yes-success.svg)](#quickstart)

## Table of Contents

- [Overview](#overview)
- [Demo](#demo)
- [Use Case](#use-case)
- [Key Features](#key-features)
- [Quickstart](#quickstart)
- [Architecture / Software Components](#architecture--software-components)
- [Target Audience](#target-audience)
- [Repository Structure](#repository-structure)
- [Prerequisites](#prerequisites)
- [Hardware Requirements](#hardware-requirements)
- [Documentation](#documentation)

## Overview

This blueprint extends the [Intent-Based RAN Energy Efficiency Blueprint](https://github.com/athpra/intent-based-ran-energy-optimization) by adding a multi-tool agent harness to the dual-LLM closed loop. Beyond using a VIAVI AI RSG digital twin, the Planner Agent is augmented with five additional runtime tools — historical KPI store, traffic forecast, alarm/fault feed, inter-cell interference model, and energy pricing — injected as structured context on every decision cycle. The result is a research framework for measuring how each tool contributes to energy savings and QoS preservation in 5G RAN automation, running entirely on Cloudera AI.

## Demo

The `analysis/results.ipynb` notebook runs in demo mode with synthetic data — no VIAVI RSG connection required. Open a CML session, run all cells, and seven publication-ready figures are produced comparing all experimental conditions.

To run a live experiment against VIAVI AI RSG, use the experiment runners as CML Jobs (see [Quickstart](#quickstart)).

For a live demo, `dashboard/` is a local web page that replays or follows a run on any backend (VIAVI, its calibrated mock, or oCUDU) and launches new ones: the network map, the closed loop of each step, the messages between the agents, and the KPIs and modelled power over the day. See [`dashboard/README.md`](dashboard/README.md).

## Use Case

Mobile operators need to reduce 5G RAN energy consumption during low-traffic periods without violating per-user QoS guarantees. Cell sleeping is the primary lever, but applying it incorrectly causes throughput degradation. This blueprint evaluates how much additional context — historical patterns, traffic forecasts, fault status, interference risk, and energy pricing — improves an AI agent's sleep/wake decisions compared to a digital-twin-only baseline.

## Key Features

- **Tool-augmented agent harness**: five runtime tools inject structured context into every Planner decision cycle, going beyond digital twin simulation alone
- **Dual-LLM closed loop**: a Planner LLM proposes sleep/wake actions; a Validator LLM approves each action against QoS constraints before it is applied
- **Simulation-backed safety**: every candidate action is tested in the VIAVI AI RSG digital twin before being committed to the network state
- **Ablation-ready**: a single `--tools` flag enables or disables any subset of tools, making per-tool contribution analysis a one-line command
- **Private AI by design**: all LLM inference runs on Cloudera AI Inference Service; no network telemetry leaves your environment
- **Reproducible without hardware**: synthetic data generators and demo mode let the full analysis run without a VIAVI RSG connection

## Quickstart

### On Cloudera Machine Learning

1. **Create a new CML project** from Git:
   ```
   https://github.com/athpra/ran-energy-agentharness
   ```

2. **Set project environment variables** (Project Settings → Environment Variables) before the build runs:

   | Variable | Value |
   |---|---|
   | `RSG_HOST` | `3.211.96.252` |
   | `CDSW_API_URL` | Your Cloudera AI Inference endpoint URL |
   | `CDSW_API_KEY` | Your CML API key |
   | `LLM_MODEL` | Model name as registered in the endpoint |
   | `AUTH_MODE` | `jwt` (CML workbench) or `api_key` (external) |
   | `LLM_STRUCTURED` | optional: `auto` (default) asks the endpoint to enforce each reply's JSON Schema where it can; `off` asks for plain text |

3. **Build the project** — `cdsw-build.sh` installs `requirements.txt` and the VIAVI ADK automatically.

4. **Generate synthetic data** in a session:
   ```bash
   python generators/generate_all.py
   ```

5. **Run the analysis notebook** (demo mode — no RSG needed):
   ```
   analysis/results.ipynb
   ```

6. **Run experiments against VIAVI AI RSG** as CML Jobs:
   ```bash
   python experiments/baseline_rules.py --rsg-host $RSG_HOST --iterations 20
   python experiments/baseline_openloop.py --rsg-host $RSG_HOST --iterations 20
   python experiments/baseline_digital_twin.py --rsg-host $RSG_HOST --iterations 20
   python experiments/full_harness.py --rsg-host $RSG_HOST --iterations 20

   # Ablation — add one tool at a time
   python experiments/full_harness.py --rsg-host $RSG_HOST --tools historical_kpi
   python experiments/full_harness.py --rsg-host $RSG_HOST --tools historical_kpi traffic_forecast

   # Discovery — the Planner chooses its own data from the catalog
   python experiments/full_harness.py --rsg-host $RSG_HOST --discover
   python -m eval.eval_discovery --runs 10    # score discovery alone, no RSG needed

   # Benchmark several models on every eval (Planner, Validator, discovery in five
   # modes) into one folder and one table. List the models first; to include the
   # LLM-drafted catalog, draft it once with one model.
   cp eval/models.example.yaml eval/models.yaml
   python generators/profile_catalog.py
   python -m eval.benchmark --models eval/models.yaml

   # A new kind of data with no new code: tonight's maintenance schedule is read
   # by the cell_blocker role reader through its certified catalog entry.
   # Fixed vs discovery harness on the mock (no RSG; --discover oracle needs no LLM)
   python experiments/maintenance_scenario.py
   python experiments/full_harness_vtzcycle.py --rsg-host $RSG_HOST --intent "5 Mbps" --discover --policy policies/tuned_calibrated.yaml

   # The geo twin (docs/DATA_LAYER_PLAN.md): users at places with their own channel (CQI from SINR),
   # a sleep moves users by signal and removes interference; fitted to the simulator's throughput per level
   USE_MOCK_RSG=1 MOCK_RSG_MODEL=geo python experiments/full_harness_vtzcycle.py --intent "5 Mbps"
   pip install -e ../geoTwin                     # once: geoTwin is a separate private repo (see Prerequisites), cloned next to this one
   python -m geo_twin.calibrate                  # refit after editing the scenario (geotwin configs/esh_7site.yaml)
   python -m geo_twin.build_data                 # data/geo/: history, service mix, load shift from twin days
   HARNESS_DATA_DIR=data/geo GEO_TWIN_DAY=2024-01-13 TRAFFIC_PROFILE=weekend USE_MOCK_RSG=1 MOCK_RSG_MODEL=geo \
     python experiments/full_harness_vtzcycle.py --intent "5 Mbps"     # a match Saturday

   # Policy tuning — calibrate the mock RSG from VIAVI runs, search the harness
   # thresholds on it, then confirm on VIAVI
   python -m mock_rsg.calibrate output/run_*     # writes mock_rsg/viavi_calibration.json; leaves out runs from older VIAVI setups
   python experiments/tune_policy.py --trials 40
   python experiments/full_harness_vtzcycle.py --rsg-host $RSG_HOST --intent "5 Mbps" --policy policies/tuned.yaml

   # User- and service-aware rules (users, uplink, the coverage cell's load,
   # voice / priority / URLLC users, terminals, co-coverage; off by default):
   # policies/energy/README.md "Switches and rule groups"
   python experiments/full_harness_vtzcycle.py --intent "5 Mbps" --policy policies/user_aware.yaml
   python -m experiments.ops_ab --conditions full_ops ops_users      # the A/B on mock and the oCUDU fake

   # Capacity levers: RF channel switching (4T/2T/1T) and bandwidth adaptation
   # (100/60/40 MHz) next to carrier sleep, kWh by lever, symbol shutdown counted
   # apart (off by default; mock and oCUDU only): policies/energy/README.md "Capacity levers"
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" --policy policies/multi_lever.yaml
   python -m experiments.ops_ab --conditions full_ops multi_lever

   # Per-cell forecast and policy: a surge or a slow sector holds and wakes its
   # own cells, not the network; deep sleep needs a confident forecast; per-sector
   # overrides in policies/energy/overrides/ (off by default): policies/energy/README.md
   # "Per-cell forecast and policy". stadium_local: a match next to two sectors only
   TRAFFIC_PROFILE=stadium_local USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py \
       --intent "5 Mbps" --policy policies/per_cell.yaml
   python -m experiments.ops_ab --conditions full_ops per_cell --profiles stadium_local
   python -m agent.energy_policy learn output/<run>        # propose overrides for troubled sectors

   # The agentic layer: the solver decides normal steps with no LLM call; a step
   # where an exception rule holds (QoS shortfall, rollback, new alarm on a
   # sleeping cell, forecast miss) goes to the Planner agent with tools; sub-agents
   # explain every step and investigate repeat rollbacks (off by default):
   # policies/energy/README.md "Solver and exceptions"
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" \
       --policy policies/agentic.yaml --agents explainer,investigator
   python -m agent.subagents.explainer output/<run>        # the day's NOC report
   python -m agent.energy_policy author "keep downtown above 10 Mbit/s by day" --runs output/<run>
   python -m eval.gate                 # prompts, policy and wiring, offline; --local adds the agent eval

   # Structured intents: floors per area and hour, an energy target; checked for
   # conflicts and feasibility, enforced per area, reported every step and on the
   # dashboard (KPIs & power): agent/intent.py
   python -m agent.intent draft "keep downtown above 5.5 Mbps by day and save 12 kWh a day" --out my_intents.yaml
   python -m agent.intent check policies/intents/downtown_day.yaml --backend mock --runs output/<run>
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" \
       --policy policies/per_cell.yaml --intents policies/intents/downtown_day.yaml
   python -m agent.intent report output/<run>
   # Governance: autonomy levels per area, approvals, operator overrides, a hash-chained
   # audit log (agent/governance.py); the dashboard's Control view answers approvals
   python -m agent.governance check policies/governance/approve_stadium.yaml
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" \
       --governance policies/governance/recommend.yaml          # shadow mode: nothing applied
   python -m agent.governance verify output/<run>
   python -m dashboard.auth add ana operator --file tokens.yaml  # prints a token once
   python dashboard/server.py --host 0.0.0.0 --auth tokens.yaml  # viewer / operator roles
   # Live data with freshness (tools/sources.py): alarms from VES fault and heartbeat events
   # instead of the synthetic file; a stale or missing feed holds every new sleep
   python -m tools.ves heartbeat --spool output/fm/ves.jsonl --every 60 &    # an FM stand-in
   python -m tools.ves raise --spool output/fm/ves.jsonl --cell gNB02/N1/C2 --condition "RU temperature high"
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" \
       --sources policies/sources/ves_alarms.yaml
   # Memory across days (agent/memory.py): each run reads its network's last days and is
   # added as the newest; a sector rolled back twice around an hour is held and woken there
   USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py --intent "5 Mbps" \
       --memory output/memory/mock.sqlite
   python -m agent.memory show output/memory/mock.sqlite
   python -m experiments.memory_days                      # day sequences with and without memory
   # A policy change ships with its replay report: recorded days through the policy folder,
   # open loop (sleeps given up, new sleeps near trouble); `check` refuses the folder without it
   python -m agent.energy_policy shadow output/<run> ... --write
   # Scale and coordination (agent/coordination.py): one loop per cluster of 21 sectors, a
   # coordinator with a network-wide cap on new sleeps, a stand-in load balancer and locks
   python -m experiments.scale_day --cells 1000 --cap 0.05 --mlb --locks
   # Measured savings (agent/mv.py): a treatment day against baseline days in recommend mode,
   # on the server's power meters (oCUDU); and the day / week report for the NOC
   python -m agent.mv --baseline output/<baseline day> ... --treatment output/<day>
   python -m agent.daily_report output/<day> ... [--baseline output/<baseline day> ...]
   # Traces to an OpenTelemetry collector (agent/otlp.py), the step's trace in the dashboard
   # with a link to the viewer, and drift alerts over days (eval/drift.py)
   OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 USE_MOCK_RSG=1 python experiments/full_harness_vtzcycle.py ...
   TRACE_UI_URL='http://127.0.0.1:16686/trace/{trace_id}' python dashboard/server.py
   python -m eval.drift output/<run> ...
   ```

### Local

```bash
git clone https://github.com/athpra/ran-energy-agentharness.git
cd ran-energy-agentharness
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install http://3.211.96.252:8000/adk   # VIAVI ADK
cp .env.example .env                        # fill in LLM endpoint credentials
python generators/generate_all.py
jupyter notebook analysis/results.ipynb
```

## Architecture / Software Components

The system is a fixed-pipeline tool-augmented agent harness. On each decision cycle:

1. All enabled tools are called in parallel and their outputs are assembled into a structured context block
2. The Planner LLM receives current KPIs + tool context and proposes sleep/wake actions
3. Each proposed action is tested in the VIAVI AI RSG digital twin (Sim 1 — no state change)
4. The Validator LLM reviews simulation results against QoS constraints and approves or rejects each action
5. Approved actions are applied to the accumulated network state and replayed into a second simulation (Sim 2)
6. Results are logged for analysis

**Experimental conditions:**

| Condition | Description |
|---|---|
| Baseline A — rule-based | Deterministic threshold policy, no LLM |
| Baseline B — open-loop LLM | Single LLM, no tools, no simulation test, no validator |
| Baseline C — digital twin only | Dual-LLM + VIAVI RSG (current blueprint architecture) |
| Proposed — full harness | Dual-LLM + VIAVI RSG + all five tools. Since 2026-12-11 `full_harness_vtzcycle.py` runs it with the commercial ops layer (`agent/ops.py`, settings in `policies/energy/`) and fails closed on LLM failures (`agent/safety.py`); `--legacy` reproduces the earlier runs ([`docs/ENERGY_SAVING_PLAN.md`](docs/ENERGY_SAVING_PLAN.md) step 1) |
| Ablation | Digital twin + one tool added at a time |
| Discovery | Full harness, but the Planner chooses its datasets from the data catalog before the first cycle |
| Tuned | Full harness with thresholds from `policies/tuned.yaml`, found by `experiments/tune_policy.py` |

**Software components:**

- [Cloudera AI Inference Service](https://www.cloudera.com/products/machine-learning.html) — LLM hosting (Planner + Validator)
- [VIAVI TeraVM AI RAN Scenario Generator (AI RSG)](https://www.viavisolutions.com) — 5G RAN digital twin
- [LangChain](https://github.com/langchain-ai/langchain) (`langchain-openai`) — LLM client via OpenAI-compatible API; model inference runs on Cloudera AI Inference Service, not OpenAI
- Python 3.10+, pandas, numpy, matplotlib, seaborn

## Target Audience

- Network automation engineers evaluating AI-driven RAN energy optimization
- ML engineers building tool-augmented agentic systems on Cloudera AI
- Telecom researchers studying closed-loop RAN control with LLMs
- Solution architects comparing agentic AI patterns against rule-based and open-loop baselines

## Repository Structure

| Path | Description |
|---|---|
| `generators/` | Synthetic dataset generators — run once to produce `data/synthetic/` |
| `tools/` | Runtime tool API modules (historical KPI, forecast, faults, interference, pricing) |
| `policies/` | `energy/`: the energy-saving policy in one place: rules, parameters, inputs, levers, objective ([`policies/energy/README.md`](policies/energy/README.md); `python -m agent.energy_policy check / show / replay / shadow`). Also tuned threshold files (`tuned*.yaml`) and run-level override files |
| `mock_rsg/` | Mock VIAVI RSG for tuning and tests; `viavi_calibration.json` fits it to logged VIAVI runs (`python -m mock_rsg.calibrate`) |
| `geo_twin/` | The geo twin, the mock's third radio model (`MOCK_RSG_MODEL=geo`). The model is the separate **geotwin** package, in its own private repository (contact the owner for access; see [Prerequisites](#prerequisites)), cloned as `../geoTwin` and installed with `pip install -e ../geoTwin`: a scenario YAML (`esh_7site`, the Energy Saving Harness network) with people at homes, offices, campus, downtown and roads, coverage per cell (TR 38.901), CQI from SINR, a proportional-fair scheduler. This folder is the harness side: `GeoSimulation` (the simulator's SDK surface), the fit to the simulator's throughput per level (`python -m geo_twin.calibrate`) and `data/geo/` (`python -m geo_twin.build_data`). `GEO_TWIN_WORLD` picks another scenario. See [`docs/DATA_LAYER_PLAN.md`](docs/DATA_LAYER_PLAN.md) |
| `data/catalog_policy.yaml` | Reviewed catalog fields (certified, safety-critical, decision use, role and column mapping), merged into the generated catalog |
| `agent/` | Agent harness: context assembler, planner, validator, orchestration; the policy engine (`energy_policy/`, with the action form and menu in `actions.py`), the LLM prompts as files (`prompts/`) and the reply schemas they ask for (`replies.py`); data catalog, discovery and role readers (`roles.py`) |
| `experiments/` | Experiment runners — one script per experimental condition |
| `dashboard/` | Demo web page: replay, follow or launch runs on any backend (`python dashboard/server.py`) |
| `profiles/` | Selectable 24 h traffic profiles (`TRAFFIC_PROFILE=<name>`; weekday is built in, `tools/traffic_profile.py`) |
| `analysis/` | Results analysis notebook producing publication-ready figures |
| `data/synthetic/` | Generated datasets (gitignored — regenerate with `generators/generate_all.py`) |
| `paper/` | LaTeX source for the research paper |
| `cdsw-build.sh` | CML project build script — installs dependencies and VIAVI ADK |
| `.env.example` | Environment variable template |
| `METADATA.yaml` | Cloudera blueprint catalog metadata |

## Prerequisites

- Access to **Cloudera Machine Learning** (CML) with AI Inference Service enabled
- Access to a **VIAVI TeraVM AI RSG** instance with ADK license TVM6238
  - Contact [IB_ES_blueprint@viavisolutions.com](mailto:IB_ES_blueprint@viavisolutions.com) to request access
  - Verify connectivity: `curl http://<rsg-host>:8000/status`
- A deployed **LLM endpoint** on Cloudera AI Inference Service (tested with `Qwen/Qwen2.5-7B-Instruct` and `nvidia/nemotron-3-super-120b-a12b`)
- Python 3.10 or newer (local setup only)
- Optional, for the geo twin only (`MOCK_RSG_MODEL=geo`, `OCUDU_USERS=geo`, `data/geo/`): the **geoTwin** model, kept in a separate private repository
  - Contact the repository owner ([HongweiW](https://github.com/HongweiW)) to request access, then clone it next to this repo as `../geoTwin` and run `pip install -e ../geoTwin`
  - Everything else in the harness runs without it

## Hardware Requirements

| Deployment | Minimum |
|---|---|
| Demo / analysis notebook (no RSG) | 2 vCPU, 8 GB RAM CML session |
| Full experiment run with VIAVI RSG | 4 vCPU, 16 GB RAM CML session |
| LLM inference (Cloudera AI Inference) | GPU node sized for the chosen model |

## Documentation

- [Intent-Based RAN Energy Efficiency Blueprint](https://github.com/athpra/intent-based-ran-energy-optimization) — baseline PoC this work extends
- [Fransiscus et al. (2025) — arXiv:2507.14230](https://arxiv.org/abs/2507.14230) — original blueprint paper
- [Cloudera AI Inference Service documentation](https://docs.cloudera.com)

## Contributors

1. [Athul Prasad](https://www.linkedin.com/in/athul-prasad/) — Applied AI, Cloudera

## Disclaimer

*This blueprint is intended for research and proof-of-concept use only. It is not designed for production deployment. Use in production environments is at the user's own risk.*
