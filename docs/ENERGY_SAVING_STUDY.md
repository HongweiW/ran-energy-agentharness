# What the energy-saving decision misses, compared with commercial practice

Written 2026-12-11 on `main` (`bc5c314`), after the ops layer (`agent/ops.py`, `COMMERCIAL_OPS.md`). The ops layer
already covers change control (hysteresis, dwell, per-step caps), sleep depth in watts (light/deep) and per-sector
verification with rollback, so none of that is repeated here. This study asks a narrower question: **beyond those, what
do commercial energy-saving solutions decide on, and with, that this harness does not?** The plan that follows from it
is [`ENERGY_SAVING_PLAN.md`](ENERGY_SAVING_PLAN.md).

## The decision today, in one paragraph

A cell is a sleep candidate when its N1 downlink PRB is below 12 % (25 % at peak price) (`agent/context.py:242-263`).
Candidates are then removed for faults, maintenance, a network-wide surge, the network-mean throughput guard and the
load-shift check onto N1 neighbours and the sector's N12 coverage cell (`tools/interference.py`). The only action is
to switch a whole N1 capacity carrier off or on. The N12 coverage cells are never touched.

## Finding 1 — one energy-saving lever, usable only at night

**Commercial practice.** Vendors run a ladder of features at once, each at a different timescale and load:

| Lever | Timescale | Works at | Examples |
|---|---|---|---|
| Symbol shutdown / micro sleep | µs–ms | any load | Ericsson Micro Sleep Tx (−15 % radio power across stc's LTE bands); Huawei, ZTE symbol shutdown |
| RF channel switching (MIMO muting, 4T→2T, 64T→32T) | s–min | low to moderate load | Ericsson MIMO Sleep Mode; Huawei RF channel intelligent shutdown; O-RAN near-RT RF channel switching |
| Power / bandwidth adaptation | s–min | low to moderate load | Huawei PowerStar 2.0 "power control" dimension; 3GPP Rel-18 PDSCH power adaptation |
| Carrier / cell switch-off | min–h | low load | every vendor; O-RAN non-RT cell on/off |
| Deep sleep / dormancy | h | night | Ericsson Massive MIMO deep sleep (up to −70 % of the radio's energy in low traffic); Huawei deep dormancy |

3GPP Rel-18 network energy saving standardised cell DTX/DRX, SSB-less SCells, spatial adaptation (antenna ports,
transceiver chains) and PDSCH power adaptation (TR 38.864 and the Rel-18 work item). O-RAN WG1 defines carrier/cell
switch off, RF channel switch on/off, advanced sleep modes and O-Cloud energy saving.

**Why it matters.** Ericsson's 2026 field data from two North American operators: radios are ~92 % of radio + baseband
energy, and **50–70 % of radio-unit energy is fixed**, spent whatever the load. Carrier switch-off reaches that fixed
energy only below the PRB gate, i.e. at night.

**Evidence in our runs** (`output/ops_ab/*/runs/*__full_ops`):

| Run | N1 asleep | N1 awake at 12–50 % PRB (no saving) | N12 cells with any saving |
|---|---|---|---|
| mock weekday | 59 % of cell-time | 18 % | none (always on) |
| oCUDU fake weekday | 69 % | 20 % | none |
| oCUDU live weekday | 57 % | 30 % | none |

**Size.** O-RAN's gain analysis for the same O-RU as our N1 cells (4T4R, 100 MHz, 3.5 GHz): carrier switch-off saves
~150–180 W per O-RU, RF channel switching ~80 W, and channel switching works at moderate load. On the live oCUDU
weekday that is ~43 cell-hours × ~80 W ≈ **3.4 kWh/day**, against 6.9 kWh/day saved today, before the N12 cells.
These are O-RAN's reference power profiles, not our vendor's.

## Finding 2 — the decision sees load, not users or services

**Commercial practice.**
- **Huawei RF channel intelligent shutdown** enters when the number of RRC_CONNECTED UEs is at or below a threshold
  (`UENumThd`) *and* uplink and downlink PRB usage are at or below their thresholds (judging policy
  `PRB_AND_UE_NUMBER`). It exits when the UE count goes above the threshold, or UL or DL PRB goes above the threshold
  plus an offset (the offset is the hysteresis).
- **Huawei intelligent carrier shutdown** works on a capacity/basic (coverage) cell pair: when the capacity cell meets
  the conditions, its UEs are handed over to the basic cell (within 30 s), then the carrier is switched off.
  Co-coverage between cells is identified from site engineering data and UE measurement reports.
- **Huawei's reference logic** (arXiv 2401.00443) and **Elisa's live LTE feature** (arXiv 2209.14684) use the same
  three entry checks: the capacity cell's connected-UE count, plus the combined DL PRB and the combined UL PRB of the
  capacity and coverage cells. The coverage cell's UEs or load wake the capacity cell. In Elisa's data **the capacity
  cell's user count was the KPI most strongly linked to the coverage cell's performance** (canonical correlation 0.969).
- **Service awareness**: VoNR runs on a 5QI-1 GBR flow that a switch-off must protect; O-RAN derives sleep-mode
  configuration from "user service types"; ZTE PowerPilot and Ericsson (2026, imperative #4) describe service-aware
  energy saving. 3GPP Rel-18 added conditional handover that knows whether a cell is in energy-saving mode, so UEs move
  before the cell goes.

**Today.** Only N1 downlink PRB. Uplink is not measured (oCUDU traffic fixes it at 0.5 Mbit/s,
`ocudu_rsg/traffic.py:64`). There is no UE count, service type, slice or UE capability (can these UEs camp on the
coverage band?). The Planner prompt says an awake cell at 0 Mbit/s "is ideal for sleeping" (`agent/planner.py:49`).
Peak pricing widens the gate to 25 %, trading QoS for money with no check on who is in the cell.

**Evidence.** Every sleep in the `full_ops` runs switched off a cell that was serving active users: 17/17 on live
oCUDU, 17/17 on the oCUDU fake, 60/60 on the mock. N1 PRB at the moment of sleep reached 22.6 %.

## Finding 3 — one forecast and one threshold for the whole network

**Commercial practice.**
- **Huawei** forecasts radio resource use per cell and sets the start and wake-up time of each energy-saving cell.
- **Nokia's** Energy Savings Management predicts low-traffic periods per cell; at stc it saved 6 % on top of the
  built-in RAN features, with no KPI loss.
- **ZTE PowerPilot** uses "one site, one policy" and a cell-specific strategy.
- **O-RAN** non-RT RIC collects traffic per cell and predicts per-cell traffic and mobility to set each cell's switch
  times.

**Today.** The forecast is the shared traffic schedule and ignores `cell_id` (`tools/traffic_prediction.py:52`). A surge
blocks every sleep and wakes every sleeping cell (`agent/context.py:223`, `:283`). The throughput guard uses the
network mean, and every cell has the same 12 % threshold, although the sector weights differ fivefold (0.4–2.0,
`ocudu_rsg/topology.yaml`).

**Evidence.** On the mock stadium-event day, "an evening event near the sites" (`profiles/stadium_event.yaml`), the
network-wide surge blocked 73 low-load cell-steps and forced 38 wakes, and the network-mean guard blocked all sleeps
for 37 of 96 steps (~9 h). A real event touches a handful of cells.

## Finding 4 (smaller) — energy is modelled per cell, not per piece of hardware

What a sleep saves depends on what is powered down. A carrier on a multi-band radio saves only its share. Deep sleep
needs every carrier on that radio off. Rectifiers and cooling are about half of a site's power (NGMN). The harness
treats each cell as an independent 130 W EARTH box (`agent/energy_model.py:45`). Commercial practice measures energy
rather than modelling it (3GPP TS 28.552 energy measurements; TS 28.554 energy-efficiency KPI in bit/J). Ranked
fourth because our test networks have one radio per carrier, so it cannot show up in results yet.

## What oCUDU can do for these

The DU in `~/ocudu202612/ocudu_es` has a runtime `cell_limits_set` remote command: per-cell caps on downlink and
uplink PRBs per slot (`dl_max_rbs`, `ul_max_rbs`) and UE grants per slot. That gives the live stack a real capacity
effect for the new levers: a muted RF channel or a narrower bandwidth is a lower PRB cap, so the scheduler, the cell's
PRB use and the users' throughput react for real. The energy is still modelled, since the DU runs on `ru_dummy` with no
power amplifier. `tx_gain` exists but only as a local command for a real radio, so power back-off stays simulated.
The DU metrics carry a per-UE list per cell, so UE counts are available.

## Sources

- [Towards Energy Efficient RAN: From Industry Standards to Trending Practice (arXiv 2402.11993)](https://arxiv.org/pdf/2402.11993): 3GPP Rel-18 NES, O-RAN WG1 use cases and gain figures
- [Ericsson Technology Review 2026: Breaking the energy curve in RAN](https://www.ericsson.com/49cbbd/assets/local/reports-papers/ericsson-technology-review/docs/2026/breaking-the-energy-curve-in-ran.pdf)
- [Ericsson and stc: Micro Sleep Tx](https://www.ericsson.com/en/press-releases/5/2023/ericsson-stc-delivers-a-more-sustainable-network-with-power-saving-micro-sleep-tx-feature)
- [Ericsson: Improving energy performance in 5G networks and beyond](https://www.ericsson.com/en/reports-and-papers/ericsson-technology-review/articles/improving-energy-performance-in-5g-networks-and-beyond)
- [López-Pérez et al., carrier shutdown and RU energy modelling (arXiv 2401.00443)](https://arxiv.org/html/2401.00443v2)
- [Ahmed et al., Elisa commercial LTE carrier shutdown (arXiv 2209.14684)](https://arxiv.org/abs/2209.14684)
- [Huawei Energy Conservation and Emission Reduction, 5G RAN3.1 (third-party copy)](https://www.scribd.com/document/523158494/Energy-Conservation-and-Emission-Reduction-5G-RAN3-1-01)
- [Huawei LTE and NR intelligent carrier shutdown (third-party copy)](https://kupdf.net/download/lte-and-nr-intelligent-carrier_641908b5e2b6f5f06c9e1b69_pdf)
- [Huawei: automatic energy saving without loss of user experience (co-coverage, per-cell forecast)](https://www.mobileworldlive.com/huawei-updates/protecting-the-green-globe-starting-from-automatic-energy-saving-without-loss-of-user-experience)
- [Huawei iPowerStar (GSMA Foundry)](https://www.gsma.com/get-involved/gsma-foundry/?p=10630)
- [Huawei 5G antenna white paper (channel shutdown and broadcast weights)](https://carrier.huawei.com/~/media/cnbgv2/download/products/antenna/new-5g-new-antenna-5g-antenna-white-paper-v1.pdf)
- [Nokia: stc AI-powered Energy Savings Management](https://nokia.com/customer-success/stc-uses-nokia-son-to-improve-ran-energy-efficiency-with-ai-powered-energy-savings-management)
- [ZTE PowerPilot](https://zte.com.cn/global/about/magazine/zte-technologies/2022/1-en/Special-Topic/3.html)
- [3GPP TS 28.554 energy-efficiency KPI](https://itecspec.com/spec/3gpp-28-554-6-7-energy-efficiency-ee-kpi)
- [O-RAN network energy saving use cases (Fyuz webinar slides)](https://opennetworking.org/wp-content/uploads/2023/10/Fyuz-Webinar-Slides.pdf)

Vendor figures are vendor-reported; the Huawei feature parameters come from third-party copies of Huawei documents and
differ between releases.
