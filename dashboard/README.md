# Demo dashboard

A local web page for demos: replay a harness run fast, follow one live, and launch new ones, on
any backend (the VIAVI AI RSG, its calibrated mock, the mock on the geo twin, live oCUDU or oCUDU's offline fake).

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # once
.venv/bin/python dashboard/server.py                  # http://127.0.0.1:8090
.venv/bin/python dashboard/server.py --host 0.0.0.0   # a booth screen on the LAN (anyone who reaches it can launch runs)
```

To start a demo, press **＋ New demo run** (top right) and click one of the one-click demos; the
Overview then plays the day live. The chip at the left of the playback bar always says what you
are seeing: **LIVE** (a run being computed now, with *Jump to live* if you scrolled back),
**REPLAY** (a finished run playing back), **PAUSED** or **FINISHED** (press ▶ to replay the day).
Picking a finished run in the run selector replays it from 00:00. Space plays and pauses; ← and →
step through the day; `?run=<run folder>` opens a run directly.

## Views

One cursor, the current 15-minute step, drives every view.

| View | What it shows | Opened from |
|---|---|---|
| **Overview** `#/main` | time of day and traffic phase; throughput vs intent; N1 cells asleep; modelled RAN power and energy saved; the network map (inner wedge N1 capacity cell, outer N12 coverage cell, coloured by PRB load, grey when asleep, ringed when switched this step; on the geo twin the same schematic map by default, and the map to scale with the step's users as dots one click away (*Users on the map*)); the closed loop of this step (Observe → Tools → Planner → Guardrails → Sim 1 → Validator → Apply, with counts); the decision log; four day charts with a shared crosshair | start page |
| **KPIs & power** `#/kpi` | the run's reward, sleep share, QoS misses, switches and energy saved; larger day charts; measured DU CPU power and the digital twin's error (oCUDU runs); for a run with structured intents (`--intents`), a tile per intent and a strip of its status per step (met / at risk / missed, colour and height; hover for the value and why); a cell × time PRB heatmap; the step table | any day chart |
| **Traffic** `#/traffic` | the users rather than the cells: ① active data users by kind of place (homes, downtown, offices, …) over the day against the profile's target, and the change since the step before; ② users per layer (N1, N12, no service) with the number of N1 cells asleep; ③ every sector's N1 and N12 users as small multiples on one scale; ④ the step's handovers: a layer-to-layer flow (forced by a sleep in amber) and the largest cell-to-cell moves with their cause. ① and ④ need a geo twin run; ④ needs one logged from 2026-12-12 on | tab, Overview map |
| **Data explainer** `#/data` | how the data is made: the geo twin's map, people and schedules (three example days), activity and profiles, coverage maps per layer, cell choice and what a sleep does, link and scheduler, the 15-minute reports, calibration to VIAVI, and the other backends. Drawn from the geotwin scenario (`viavi_7site.yaml` in ../geoTwin) and `geo_twin/calibration.json` through `GET /api/datamodel` | tab |
| **Cells** `#/cell/<site>/<sector>` | one sector: N1 and N12 PRB load, the N1 cell's user throughput, asleep periods, offered users (oCUDU), on the geo twin mean CQI per band, handovers and link failures, every decision on the cell with its reason | a cell on the map, a heatmap row |
| **Agent flow** `#/flow` | a sequence diagram of the step's messages between RAN, harness, tools, Planner, digital twin and Validator; click a message to read it (KPI report, tool context, the Planner's raw reply, the Sim 1 prediction, the Validator's verdict, the actions applied); time per step and decisions per step over the day | the closed-loop card, a decision in the log |
| **Control** `#/gov` | for a run with `--governance`: the autonomy levels and what needs approval; recommended actions and approvals so far; the audit chain's state; pause / resume, safe mode, pin a sector awake (operator role, a reason each); the audit log's tail. A pending approval shows as a banner on every view, with Approve and Reject | tab |
| **Runs & launch** `#/runs` | one-click demos; every `output/run_*` folder; a form to start a run with a chosen network, condition, LLM, traffic profile, intent, length and pace | tab, ＋ New demo run |

The sequence diagram adapts to the condition: Baseline A has no LLM, Baseline B no tools, twin or
Validator. The tool context and the Sim 1 / Sim 2 replies are logged since 2026-12-10
(`agent/harness.py`); older runs show the rest and say what is missing.

## Sign-in and roles

    python -m dashboard.auth add ana operator --file tokens.yaml   # prints the token once; the file keeps its sha256
    python -m dashboard.auth add vic viewer --file tokens.yaml
    .venv/bin/python dashboard/server.py --host 0.0.0.0 --auth tokens.yaml

With `--auth`, every `/api/` call needs a token (Sign in, top right; kept in the browser): a `viewer` reads, an
`operator` also launches and stops runs, approves and overrides. Without `--auth`, a server on a loopback address
treats callers as the local operator, as before, and a server on any other address is read-only. Tokens do not
expire and there is no TLS: for anything beyond a lab, put a reverse proxy with TLS and SSO in front.

## Launching runs

`dashboard/launch_run.py` runs one condition on one backend; the server starts it with the
environment the backend needs and writes its console to `<run folder>/console.log`.

| Choice | Options |
|---|---|
| Network | VIAVI mock (always), the mock on the geo twin (always; `MOCK_RSG_MODEL=geo`, `geo_twin/`), VIAVI AI RSG (needs `RSG_HOST` and the VIAVI ADK), oCUDU live (needs the DU, `ocudu_rsg/run/run.sh up`), oCUDU offline fake |
| Condition | Baseline A rules · Baseline B open-loop LLM · Baseline C twin + Validator · full harness (default or tuned policy) |
| LLM | rule stand-ins (no GPU; full harness only), any Ollama model on `:11434`, any vLLM model on `:8000` |
| Demo pace | seconds to wait after each step (`--pace`). Rules and stand-ins compute a whole day in a few seconds, so the form defaults to 1 s per step for them (a day in about 2 min) and to no wait for LLM runs and live oCUDU, which are slow already |
| Traffic profile | `weekday` (the published schedule), or any `profiles/*.yaml` (`weekend`, `stadium_event` ship) |

On the mock a 96-step day takes a few seconds with the stand-ins and about 1-2 minutes with a
small local LLM; on live oCUDU about 25 minutes.

## What is measured and what is modelled

* Throughput, PRB load and sleep state come from the backend: VIAVI's simulator, the mock's fit
  to VIAVI runs, or the oCUDU DU's reports.
* **RAN power is modelled on every backend** (EARTH macro-cell model, per cell: 130 W idle,
  +94 W at full load, 75 W asleep). The all-awake reference is the same network with the
  sleeping cells on, so the saving per step is `cells asleep × 55 W`. The UI labels these
  numbers "modelled".
* **Only oCUDU measures power**, and it is the DU server's CPU (Grace meter), not a radio's; it
  is drawn as its own chart, never on the modelled power's axis.
* The traffic profile scales the UE count; a ratio the mock was not calibrated on is blended
  linearly between the two nearest calibrated levels (`mock_rsg/scenario._calibrated_profile`).
