# Data layer: a geographic twin that decides where every user is

Written 2026-12-12. The harness now has a good decision loop, but the data under it is too clean to test it: every UE
sees a good channel, nobody moves, a sleeping cell's users move by fixed percentages, and every day is the same day.
This plan replaces those shortcuts with one small system-level model of the network, the **geo twin**, and feeds the
mock, oCUDU and the generated history from it. Each step is small enough to finish, test and commit on its own. Where
this plan and the code disagree, the code wins.

*Since 2026-12-14 the model is its own project, **geoTwin** (`../geoTwin`, package `geotwin`): `layout`, `radio`,
`people` and `network` moved there unchanged in output (its golden test pins this), `world.yaml` became its
scenario `configs/viavi_7site.yaml`, and the constants that were in code (CQI table, losses, scheduler, mobility,
sessions, each kind's daily schedule) became its `defaults.yaml`. `geo_twin/` here keeps the harness side: Twin
and GeoSimulation, `calibrate.py`, `build_data.py`. Paths below are as they were when each step was written.*

## Why the data looks artificial today

| What you see | Where it comes from |
|---|---|
| CQI is always good | VIAVI: `fastfadingEnabled: false`, Shannon link model, every UE one SISO device (`ai_rsg_config/config.conf`). oCUDU: `cqi: 15, ri: 2` for every test UE (`ocudu_rsg/run/du_12c.yml`). Mock: no radio at all; one network-wide throughput per set of sleeping cells, no noise when calibrated. |
| UEs don't move | The VIAVI pedestrian group is `type: Manhattan` with `speed: 0`. Each 15-minute step is a fresh 10 s simulation from the same seed (`SIM_DURATION = 10`), so nothing could build up even with speed on. `make_sim_fns_continuous` exists, but no runner uses it. |
| Users move by percentages | oCUDU: `topology.yaml` `neighbours:` (15 % to each listed neighbour, the rest to N12). Mock: UEs round-robin over awake cells; a sleeping cell's users all go to N12. |
| Load is flat and identical every day | Every UE is always active at 8 Mbit/s (`initial_call_state: Active`, no gap between calls). The day is 7 flat phases, the same every day. The spread between cells is a hand-written list (`_CELL_LOAD_FACTORS`). |

## Goals

1. **Channels that differ per user.** CQI, SINR and rank come from where the user is, indoor or out, and how loaded the
   neighbour cells are.
2. **Users who are somewhere and move.** Load per cell comes from people at places (homes, offices, the stadium, a
   road), not from a factor list; it shifts between cells over the day.
3. **Sleep effects that come from physics.** A sleeping cell's users go where their signal takes them (a neighbour N1,
   their N12, or out of coverage), and the sleep also removes that cell's interference.
4. **Days that differ.** Weekday and weekend, events, noise from day to day, so history and forecasts mean something.
5. **One world for every consumer.** The mock, oCUDU's offered load and the generated history all read the same twin.

Principles kept: the harness keeps reading VIAVI-shaped `UEReports` / `CellReports` (new columns only add); every new
model has an off switch and the old default reproduces the published numbers; assumptions are labelled as such.

## Design

A new package `geo_twin/` next to `mock_rsg/` and `ocudu_rsg/`. Plain numpy, no new dependencies.

```
geo_twin/
  world.yaml     the map and every number the model uses (sites, bands, zones, roads, people, services, thresholds)
  layout.py      world.yaml -> sites, cells (harness names gNB<ss>/<band>/C<c>), zones, roads
  radio.py       per-cell coverage maps on a grid: 3GPP TR 38.901 UMa path loss, correlated shadowing, antenna
                 pattern, building-entry loss per band; SINR -> CQI (TS 38.214 table) -> spectral efficiency, rank
  people.py      the population of a day: who is where at time t, indoor or out, device, what they are doing
  network.py     one evaluation: cell selection with the VIAVI thresholds, load-coupled interference, a
                 proportional-fair scheduler, VIAVI-shaped tables plus Geo.* columns
  calibrate.py   fits the twin's few global knobs to the VIAVI calibration (mock_rsg/viavi_calibration.json)
```

**Map.** 7 sites × 3 sectors on a hexagonal grid; each sector has an N1 capacity cell and an N12 coverage cell, the
same 42 cells and names as the mock. Bands, bandwidth, power, azimuths and handover thresholds follow the VIAVI
config (N1 2.1 GHz and N12 700 MHz, 20 MHz each, 47 dBm, sectors at 0/120/240°, A4 −100 dBm, A2 −110 dBm). Antenna
gain, height and inter-site distance are not in the VIAVI config; the twin uses 3GPP urban-macro values, labelled
assumed. Zones (downtown, offices, homes, the stadium, a park) and a main road are named as in `data/places.yaml`.

**Coverage maps.** For each cell, once per world, on a 10 m grid: path loss (UMa, LOS-probability weighted), shadowing
correlated in space (50 m) and between the sectors and bands of a site, the 3GPP sector antenna pattern. Building-entry
loss for indoor users (TR 38.901 O2I low- and high-loss, frequency dependent: 2.1 GHz loses about 5 dB more than
700 MHz in a concrete building, which is why some indoor users can only use N12). A later option swaps this block for
ray tracing on a real city map; nothing else changes.

**Link.** SINR per user from the serving cell against same-band interferers weighted by their PRB load (iterated to a
fixed point, so sleeping a cell lowers its neighbours' interference). A fast-fading draw per report. SINR -> CQI with
the TS 38.214 CQI table thresholds -> spectral efficiency; rank 2 for two-antenna devices above an SINR threshold.

**People.** A population per day: residents (home, short walks), commuters (home -> office -> home, some via
downtown in the evening), visitors (downtown, the stadium on match days), vehicles on the main road. Each has a
schedule of places, so the density of each zone follows the time of day without a hand-written curve. Most people are
indoor. The network-wide number of active data users follows the active traffic profile (200 × `ue_ratio`, as VIAVI),
so profiles, forecasts and tuned policies keep their meaning; where those users are comes from the people.

**Services.** Connected is not active. Data users (the `UEReports` rows; target 8 Mbit/s as VIAVI's `targetTput`),
voice calls (guaranteed bit rate, few PRBs), light users (messaging, IoT). `RRC.ConnMean` counts all connected users,
`DRB.MeanActiveUeDl` the data users.

**Scheduler.** Per cell, a proportional-fair share: every data user gets an equal share of time, a user who needs less
than its share leaves the rest to the others, and nobody gets more than its target. PRB load is the share used.

**Output.** The tables the harness reads, plus: per UE `Geo.CQI`, `Geo.SINR`, `Geo.RSRP`, `Geo.Rank`, `Geo.X`, `Geo.Y`,
`Geo.Indoor`; per cell `DRB.MeanActiveUeDl`, `Geo.CqiMean`, `Geo.CqiLowShare` (CQI ≤ 6), `Geo.SinrMean`,
`Geo.Uncovered`, and from step 2 `Geo.HoIn`, `Geo.HoOut`, `Geo.Rlf`.

**Selection.** `MOCK_RSG_MODEL=geo` (with `USE_MOCK_RSG=1`). `calibrated` (the default) and `analytic` stay as they
are. The twin reads the step's virtual time through a `set_clock` hook in `experiments/common.py`.

**Keeping the link to VIAVI.** `python -m geo_twin.calibrate` fits the twin's global spectral-efficiency factor so its
all-awake network throughput matches VIAVI at each traffic level (7.66 / 6.89 / 5.74 / 4.37 / 3.56 Mbit/s at
0.1 / 0.5 / 1 / 1.5 / 2×), then scores it against VIAVI's logged runs with cells asleep and writes the errors next to
the fit (`geo_twin/calibration.json`). Policies tuned on it stay comparable with the calibrated mock.

## Steps

Each step ends with: tests green, the default mock unchanged, this tracker updated, a commit.

**Step 0 — Plan.** This file.

**Step 1 — Geo twin core.** `geo_twin/` with the map, coverage maps, link, cell selection, scheduler and people at
their places (they change place between steps, no travel yet); `MOCK_RSG_MODEL=geo`; the clock hook; local schedules
(stadium) as extra people in those sectors; calibration to VIAVI.
Done when: a geo mock day runs through `full_harness_vtzcycle.py` with the stand-ins; CQI varies by user; a sleep
moves users by signal; tests pin determinism, coverage, selection and calibration error.

*Step 1 result (2026-12-12).* What was built:
- `geo_twin/`: `world.yaml` (7 sites, 42 cells, 8 zones, 2 roads, 3000 people, devices, services), `layout.py`,
  `radio.py` (coverage maps on a 10 m grid, 0.4 s per world), `people.py` (six kinds of people with daily schedules),
  `network.py` (selection, load-coupled SINR, CQI, rank, proportional-fair scheduler, uplink; about 6 ms per
  evaluation), `twin.py` (`Twin`, `GeoSimulation`), `calibrate.py`.
- `mock_rsg.Scenario`: `MOCK_RSG_MODEL=calibrated|analytic|geo`, and `set_clock`, which `make_sim_fns` and
  `get_current_kpis` call with the step's virtual time.
- `_compute_kpis`: a sector with no user rows gets `ue_reports: 0` (its `avg_qos` 0.0 is not a QoS shortfall),
  and the KPI text says "(no users)". Both the twin and oCUDU have such sectors; the calibrated mock never does.
- Users without service: a data user that a sleep left without service (its strongest usable cell is asleep) is a
  UEReports row with 0 Mbit/s on that cell; a user with no coverage anyway has no row, as in a live network.

Calibration (`geo_twin/calibration.json`): `se_scale` 1.70, close to the ~1.5× gap between Shannon (VIAVI's link
model) and the CQI table. All-awake throughput against VIAVI: 7.97 / 7.10 / 5.23 / 4.46 / 3.82 against
7.66 / 6.89 / 5.74 / 4.37 / 3.56 Mbit/s (largest error 0.51, at the morning level, when people crowd the offices). The
sleep response was not fitted, yet over 30 sleeping sets VIAVI logged it is off by 0.19 Mbit/s on average (for example
18 of 21 asleep at level 0.5: VIAVI loses 0.76, the twin 0.75; 20 asleep at level 2: 1.02 against 1.04).

How the twin differs from VIAVI, on purpose: its N1 layer carries about two thirds of the users (VIAVI's about a
fifth), so N1 cells are busier by day (median PRB 34 % at level 0.5 against VIAVI's 11 %) and fewer are sleep
candidates outside the night; load is uneven (offices and downtown full by day, homes in the evening, some sectors
nearly empty); and 5 % of phones cannot use 700 MHz, so sleeping every N1 cell at night strands a user or two.

A stand-in day (`full_ops`, 5 Mbit/s): on the calibrated mock every user gets the same throughput (p5 = mean), 11.9
N1 cells asleep on average, 92 switches; on the twin CQI averages 7 at peak and 12 at night, p5 falls to about
0.5 Mbit/s at peak, 6.1 cells asleep on average (no day-time sleep: the cells cold enough are blocked by the load-shift
check, their neighbours being hot), 71 switches. Tests: `tests/test_geo_twin.py` (16), 296 in all.

**Step 2 — Movement, sessions, handovers.** Travel between places (walking, driving, the road), wandering at a place;
session arrivals and durations per service; handovers between steps with the A3 offset and hysteresis, a forced
handover when the serving cell sleeps, radio link failure when no cell is good enough; per-cell HO and RLF counts.
Done when: a vehicle crosses cells over a day; a sleep at peak shows its forced handovers and any RLF.

*Step 2 result (2026-12-12).* What was built:
- `people.py`: travel legs between places (on foot below 600 m, else car or public transport, with the car
  penetration loss), legs in from and out to the road ends for people from outside, drivers crossing the area end to
  end along a road at about 40 km/h, wandering in downtown, the park and the stadium (pauses of 5-25 minutes, walks of
  up to 100 m). Data sessions as an on/off process per person (log-normal sessions with a mean of 10 minutes and a long
  tail, gaps of 10 minutes): about a quarter of the sessions on at one step are still on 15 minutes later. A session's
  mark decides whether it is active at the level, so an active user stays active from step to step.
- `network.py`: hysteresis against the previous step (keep the cell within A3 offset + hysteresis of the best; on N1
  down to A2; a better N1 neighbour takes over), and per cell `Geo.HoOut`, `Geo.HoIn`, `Geo.HoFail` (arrival below
  −3 dB SINR) and `Geo.Rlf` (service at the previous step, none now); a vehicle's channel varies 1.5× more between
  reports.
- `twin.py`: the commands a simulation receives first with the reason "accumulated state" are the previous step's
  state; the twin evaluates that state 15 minutes earlier (at that time's traffic level) for the hysteresis and the
  counters, cached per step. Sim 1 and Sim 2 of a step share it.

Recalibrated: `se_scale` 1.65; all-awake error at most 0.54 Mbit/s, sleep drop error 0.18 Mbit/s on average.

A stand-in day (`full_ops`, 5 Mbit/s, 6.6 s for 96 steps): 407 handovers between steps (19 in the step to 08:45, 17
to 19:15, one or none at night), 7 forced by sleeps, 12 failed, 15 link failures, 17 users stranded by night sleeps.
Tests: 6 more in `tests/test_geo_twin.py` (22), 302 in all.

**Step 3 — Dashboard.** The map from the twin's coordinates, users as dots coloured by CQI, CQI per cell in the cell
view, HO/RLF in the step table; the launcher can pick the geo mock.
Done when: a geo run replays with moving dots and the existing runs still render.

*Step 3 result (2026-12-12).* The step log carries the twin's data users (position, CQI, throughput, served,
indoor) in `extra.geo.ues` (about 1 MB more per day at the peak) and per sector the twin's columns (`n1_cqi`,
`n12_cqi`, `*_ho_out`, `*_ho_in`, `*_rlf`, `*_uncovered`, `*_active_ues`); `run_config.json` records
`radio_model` and `geo_world`. `dashboard/runs.py` adds the map (sites, sector azimuths, zones, roads) to a geo
run's meta. On the overview the map of a geo run is drawn to scale: zones and roads in grey, the sector wedges
pointing where the sectors point with the PRB load colours, the users as dots in three CQI bands (QPSK, 16QAM,
64QAM; hollow red: no service), with a 500 m scale bar and the step's users, mean CQI, handovers and link failures
under it. A cell's page has mean CQI per band, handovers and link failures, and a CQI chart. The launcher has the
backend "Geo twin mock" and a demo preset for it. A cell without users shows a gap in its throughput chart, not 0.
3 more tests in `tests/test_dashboard.py`.

Seen on the map at 19:15 (2× load, all awake): 385 data users of 550 connected, most of them red (mean CQI 7.2),
the cells round downtown and the homes at full load, the stadium and campus cells nearly idle. What it also shows:
a cell's PRB load jumps between 0 and 100 % from one step to the next. The twin reports one instant as the
15-minute counter, and a cell has a handful of data users at a time. Counters averaged over the step come next
(step 3b).

*Step 3b result (2026-12-12).* A step's report now covers its 15 minutes: `network.report` evaluates three
snapshots (0, 5 and 10 minutes in; `radio.report_samples` in world.yaml), each against the one before, and
merges them the way a network's counters over a period are: gauges (PRB load, users, CQI, SINR) averaged, events
(handovers, link failures) summed, each user's throughput averaged over the snapshots it was active in (its last
cell and position). The previous step's state is its last snapshot (5 minutes before). The calibration evaluates
the same reports (`se_scale` 1.675; all-awake error at most 0.51 Mbit/s, sleep drop 0.18 on average).

Stand-in day, one snapshot → three: mean step-to-step change of an awake N1 cell's PRB load (08-21 h) 19.5 → 14.6
points, changes above 50 points 15 % → 6 % of the cell-steps; throughput 6.52 → 6.54 Mbit/s; 407 → 808 handovers
(now counted every 5 minutes); link failures 15 → 49: at the evening peak with all cells awake, 1-6 cell-edge users
out of about 550 a step fall below CQI 1 when the load rises. The day takes 9.6 s instead of 6.6 s. The cells still
move more than VIAVI's (a handful of 8 Mbit/s users each; the calibrated mock is a fixed curve and does not move
at all). 2 more tests (24).

**Step 4 — Days that differ.** A day seed from the date (`GEO_TWIN_DAY=auto|YYYY-MM-DD`; unset = one reference
weekday, for reproducible runs): weekday or weekend schedules, a day-to-day level, events (a match at the stadium),
noise within the day. Generators write `historical_kpi.csv`, `traffic_forecast.csv` and `service_mix.csv` from twin
days (`--source geo`), so the history the agents learn from and the day they face come from one world.
Done when: two dates differ, a weekend differs from a weekday, and the regenerated history is not one repeated day.

*Step 4 result (2026-12-12).* What was built:
- `world.yaml` `calendar:` and `people.day_info`: a day key is "reference" or a date. A date has its day type
  (Saturday and Sunday: people who live here sleep in and go out later, no commute, a quarter of the inbound
  commuters come as visitors, drivers spread over the day), a level of data activity (log-normal, σ 0.08) and its
  events: a home match every other Saturday (ISO weeks with even numbers) or on listed dates, 18:30-21:15, 450
  attendees drawn from the population (visitors and students first; those who live outside come in by road), 35 %
  of them active data users at the stadium on top of the network's level.
- People who leave the area between two stays now drive out and back in (visitors in the day and the evening).
- `GEO_TWIN_DAY`: unset or `reference` = the reference weekday (every run the same; the calibration uses it),
  `auto` = each step's own date, `YYYY-MM-DD` = that date for the run's first day and the following dates after it.
  The step log has `day`, `daytype`, `day_level` and `events` in `extra.geo`; `run_config.json` has `geo_day`.
- `python -m geo_twin.build_data` writes `data/geo/` (`HARNESS_DATA_DIR=data/geo`; 46 s): a 7-day history of dated
  twin days (weekdays on the weekday profile, the weekend on `profiles/weekend.yaml`, a night sleep rule so the
  history has sleeps), its rolling-mean forecast, the service mix of the reference weekday (voice users per N1
  cell; the share of a cell's users whose phone lacks 700 MHz, 1.7-8.7 % by cell; co-coverage), and the load-shift
  matrix and neighbour graph from where a sleeping N1 cell's users actually go. The rest is copied from
  `data/synthetic/`; `PROVENANCE.json` says which is which.

What the twin's data shows that the synthetic data did not: a sleeping N1 cell hands 34-100 % of its users to
other N1 cells (to 2-6 neighbours) in this 500 m grid, the rest to its N12 cell; the synthetic matrix assumed
3-5 % per neighbour. The N12 layer covers all of every N1 cell's area (co-coverage 1.0: at 700 MHz and 500 m it
does). At 10:00 on a weekday the cells range from 2 % to 100 % PRB load. A Saturday has no morning peak but a
busier afternoon. Recalibrated on the reference day (`se_scale` 1.673; it changed because travel out and back in
changed the draws).

A match Saturday (`GEO_TWIN_DAY=2024-01-13 TRAFFIC_PROFILE=weekend HARNESS_DATA_DIR=data/geo`, stand-in): the
stadium sector's N1 cell is idle until 17:45 and at 100 % with 40-50 active users from 19:00 to 20:45, network
throughput 3.3-3.6 Mbit/s and 45-67 handovers a step while the crowd is in, back to 5.3 at 21:45; nothing in the
traffic profile says there is a match. 4 more tests (28).

**Step 5 — Other backends.** oCUDU: users per cell from the twin instead of `neighbours:` percentages (a topology
switch), and the traffic command carries a CQI and rank per test UE for a DU patch extension (the test-mode adapter
already fakes CSI from the config's single `cqi`); the patch side is written up, not built here. VIAVI: a mobile
scenario config (speed on, fast fading on, on/off calls, a device mix, a seed per group) and a runner switch for the
continuous simulation, so movement carries across steps. Both need runs on the real stacks before they replace
anything.

*Step 5 result (2026-12-12), oCUDU half.* `OCUDU_USERS=geo` (`ocudu_rsg/geo_users.py`): the two oCUDU sites stand
for two adjacent twin sites (`topology.yaml` `geo_sites`: S1 = gNB01, S2 = gNB04). Each step the twin is evaluated at
the step's time (the scenario now takes `set_clock`) with the sleeping oCUDU cells asleep, and each oCUDU cell serves
its twin cell's active users × `users_per_sector` × 21 / 200. Sim 1 (the oCUDU capacity twin) uses the same users.
`sector_weights` and `neighbours:` are then unused: users move with the twin's people. A sleeping cell's users go
where their signal takes them, and the share that goes to a twin site outside the two leaves the lab network.
`OCUDU_SEND_CSI=1` adds `cqi` and `ri` lists per test-UE slot to `test_mode_traffic_set` (evenly spaced quantiles
of the twin cell's users, best first; 0 for an inactive slot). The DU does not read them yet: the patch extension
that applies them in test mode is still to be written on the MWC27 side, so leave the flag off on the live DU. The
step log always carries `extra.geo_csi`. Default (`OCUDU_USERS` unset) is unchanged.

On the offline fake (40 steps from midnight, stand-in): all six N1 cells empty and asleep at night. At 07:30
S1/N1/C1 fills first. From 08:15 the offices sector (S2/N1/C2 = gNB04/C2) carries 75-140 users and the residential
side 1-20. Test-UE CQIs run from 15 for the strong users down to 6 at the cell edge, instead of the config's
single 15. 2 more tests in `tests/test_ocudu_rsg.py`.

*VIAVI half: not done.* This machine has no VIAVI ADK. The repo has no record of the RSG scenario's mobility,
fading or call-model fields: the harness only touches `UE_Groups[].distribution[].ues` and
`serviceConfig[].targetTput_Mbps`. Writing a mobile scenario config without them would be guessing field names. Next,
on the RSG host: dump `Scenario(...).config` to a file, find the UE speed, fast-fading, on/off traffic and device-type
fields, and set them from the twin's numbers (vehicle share about 1-2 % of users, 8-11 m/s; sessions with a mean of
10 minutes on and 10 off; 20 % single-receive-antenna phones, 5 % without the low band). Then give
`full_harness_vtzcycle.py` a switch to `make_sim_fns_continuous`, which no runner calls yet, so that movement carries
across steps.

*Explainer (2026-12-12).* The harness explainer (`explainer/`, `docs/HARNESS_MESSAGE_FLOW_V2.html`) has the geo twin as a
third network. Every scenario runs on it, with tools on `data/geo`, and two scenarios of its own: a sleep's users handing over
by signal, and the match Saturday. Its Network message shows the twin's data path: day, snapshots, handover state,
users by CQI, and per cell load, users, CQI, handovers and link failures. A recomputation of the same report says
match. On Nemotron, 23 of 24 scenarios show their case naturally. Three use twin-specific times (peak gate and
capacity levers at 13:00, deep sleep at 07:00), because the twin's cells are loaded differently from the calibrated
mock's. The miss is the Planner agent on an alarm: on the twin the downtown cell is rolled back before 21:30, so
the step goes to the agent on a rollback and a forecast miss instead.

**Later.** Milan data for the zone curves (`ran-traffic-profiles`, waiting on the manual download); ray-traced coverage
maps of a real city; UL power control.

## Tracker

| Step | Scope | Effort | Status | Commit |
|---|---|---|---|---|
| 0 | plan | S | done 2026-12-12 | |
| 1 | geo twin core: map, coverage, link, selection, scheduler, people at places, calibration | L | done 2026-12-12 | b5af8e0 |
| 2 | movement, sessions, handovers, RLF | M | done 2026-12-12 | e584ebc |
| 3 | dashboard: users and CQI | M | done 2026-12-12 | feb7b0f |
| 3b | counters averaged over the 15-minute step | S | done 2026-12-12 | 5994273 |
| 4 | days that differ; history from the twin | M | done 2026-12-12 | f825ccb |
| 5 | oCUDU users and per-UE CQI from the twin; VIAVI mobile config | M | oCUDU done 2026-12-12; VIAVI needs the RSG host | c762129 |

Effort: S ≈ a day, M ≈ a few days, L ≈ one to two weeks.

## Risks and open questions

- **Calibration vs physics.** One global factor cannot match every VIAVI level exactly; the residuals are written next
  to the fit. The twin's sleep response comes from its own physics, so it may differ from VIAVI's logged sleep sets;
  that difference is reported, not hidden.
- **Assumed numbers.** Antenna gain, inter-site distance, building mix, the population and its schedules are
  assumptions until a site list and real traffic replace them. All are in `world.yaml`.
- **Speed.** The policy tuner runs hundreds of days; the twin has to stay within milliseconds per evaluation. Coverage
  maps are computed once per world and cached.
- **Determinism.** Runs must reproduce: everything random is seeded from the world seed, the day and the time.
