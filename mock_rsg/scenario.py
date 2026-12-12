"""
Drop-in replacement for viavi.rsg.Scenario.

Implements the exact call surface that experiments/common.py uses — no HTTP,
no VIAVI SDK dependency.  Activate by setting USE_MOCK_RSG=1 in the job
environment (connect_scenario in common.py checks this flag).

Two radio models:
  - VIAVI-calibrated (default when mock_rsg/viavi_calibration.json exists,
    written by mock_rsg/calibrate.py): per traffic level, the throughput VIAVI
    logged for the same set of sleeping N1 cells, or, for a set never logged,
    for the same number of sleeping cells; and each cell's logged PRB.
    Deterministic, like VIAVI.
  - Analytic (MOCK_RSG_CALIBRATION=none, or no calibration file): the formula
    below, with load jitter between simulations. Anchored to a few VIAVI points:
        Night   (0.1× → 20 UEs,  21 N1 cells awake): tp ≈ 7.7 Mbps/UE
        Morning (1.0× → 200 UEs, 21 N1 cells awake): tp ≈ 5.8 Mbps/UE
        Evening (2.0× → 400 UEs, 17 cells awake):    tp ≈ 4.1 Mbps/UE
MOCK_RSG_CALIBRATION=<path> uses another calibration file.

A third model, the geo twin (MOCK_RSG_MODEL=geo; geo_twin/, docs/DATA_LAYER_PLAN.md): a map with
people at places, coverage per cell, CQI from SINR, a proportional-fair scheduler. Scenario then hands
out geo_twin.twin.GeoSimulation instead of MockSimulation; the step's virtual time reaches it through
set_clock. MOCK_RSG_MODEL unset or "calibrated" keeps the two models above ("analytic" is the
second, as MOCK_RSG_CALIBRATION=none).

Role in the blueprint: the digital twin for everything that cannot afford a
VIAVI run. Tuned policies (policies/tuned*.yaml) are searched on this model
and only then confirmed on VIAVI, so the calibrated model's fidelity
directly decides whether a tuned policy transfers.

Layout: network layout → analytic radio model → VIAVI calibration lookup →
MockSimulation (one Sim 1 or Sim 2) → Scenario (factory, as in the SDK).

NOTE: the log.info lines copy the wording of the VIAVI SDK's own messages,
so job logs read the same on mock and real runs.
"""
from __future__ import annotations

import json
import logging
import os
import random
from pathlib import Path

import pandas as pd
import yaml

log = logging.getLogger(__name__)

# ── Network layout ────────────────────────────────────────────────────────────
# 7 macro sites × 3 sectors × 2 bands (N1 + N12) = 42 cells, matching the
# real scenario ("Scenario with 2 layers, static + indoor UE v5").
N_SITES   = 7
N_SECTORS = 3
BANDS     = ("N1", "N12")

_ALL_CELL_NAMES: list[str] = [
    f"gNB{s:02d}/{b}/C{c}"
    for s in range(1, N_SITES + 1)
    for b in BANDS
    for c in range(1, N_SECTORS + 1)
]
_N1_NAMES  = [n for n in _ALL_CELL_NAMES if "/N1/"  in n]   # 21 sleepable cells
_N12_NAMES = [n for n in _ALL_CELL_NAMES if "/N12/" in n]   # 21 always-on cells

# ── Radio model ───────────────────────────────────────────────────────────────
_TARGET_MBPS     = 8.0
_BETA            = 0.040   # load/interference factor
_PRB_SAT_UES     = 24.0    # UEs per awake N1 cell → 100% PRB
_N12_PRB_SAT_UES = 10.0
_N12_EFFICIENCY  = 0.20    # N12 provides 20% of N1 per-cell capacity for displaced UEs

# Per-cell load factors: heterogeneous traffic demand across 21 N1 cells.
# At Night  (base PRB≈4%):  cells with factor<3.0 qualify for sleep (<12% PRB) → 16 candidates
# At Morning(base PRB≈40%): only cells with factor<0.30 qualify              →  5 candidates
# At Evening(base PRB≈80%): only cells with factor<0.15 qualify              →  2 candidates
_CELL_LOAD_FACTORS = [
    # 5 very cold cells — always sleepable
    0.10, 0.15, 0.20, 0.25, 0.28,
    # 7 normal cells — sleepable at Night, not Morning
    0.50, 0.65, 0.80, 0.95, 1.10, 1.25, 1.40,
    # 4 moderately loaded cells
    1.60, 1.90, 2.20, 2.60,
    # 5 hot cells — never qualify for sleep (PRB always ≥ 12% at Night)
    3.10, 3.60, 4.20, 5.00, 6.00,
]
assert len(_CELL_LOAD_FACTORS) == len(_N1_NAMES)

# Per-UE throughput noise (±σ fraction of mean)
# Users and uplink per N1 cell (plan step 4), modelled. The PRB model's users
# (_PRB_SAT_UES per 100 % PRB) plus light users who hold an RRC connection with
# little traffic (messaging, IoT), given here at 200 UEs and scaled with the
# traffic level; uplink PRB = downlink PRB x the cell's UL ratio + 0.4 % per
# light user. Cells 3, 7 and 12 are uplink-heavy (cameras, uploads).
_BASE_UES = 200
_LIGHT_USERS = [6, 0, 4, 1, 8, 0, 2, 5, 1, 3, 2, 4, 3, 2, 5, 3, 4, 2, 6, 3, 5]
_UL_RATIO = [0.35, 0.35, 0.35, 2.5, 0.35, 0.35, 0.35, 1.6, 0.35, 0.35, 0.35, 0.35,
             1.2, 0.35, 0.35, 0.35, 0.35, 0.35, 0.35, 0.35, 0.35]
_LIGHT_UL_PRB = 0.4
assert len(_LIGHT_USERS) == len(_UL_RATIO) == len(_CELL_LOAD_FACTORS)

_TP_NOISE_FRAC = 0.06

# Simulation-level load jitter: models stochastic UE arrival variation within
# a 10-second window.  Applied once per MockSimulation instance so Sim-1 and
# Sim-2 see different effective loads — making near-threshold proposals
# genuinely uncertain rather than always returning the same value.
_LOAD_JITTER_FRAC = 0.12


def _tp_per_ue(n_ues: int, n_awake_n1: int, cut: float = 0.0) -> float:
    """Network-average per-UE DL throughput. cut: awake N1 capacity the
    capacity levers took, in cells (its users stay, nothing moves to N12).

    Sleeping N1 cells displace their UEs to N12 at reduced efficiency, so
    excessive sleeping degrades throughput — giving the Validator real signal
    to reject unsafe proposals at high load.
    """
    n1_total  = len(_N1_NAMES)
    n12_equiv = (n1_total - n_awake_n1) * _N12_EFFICIENCY
    effective = max(0.5, n_awake_n1 - cut + n12_equiv)
    if n_ues == 0:
        return _TARGET_MBPS
    return _TARGET_MBPS * effective / (effective + _BETA * n_ues)


def _n1_prb(n_ues: int, n_awake_n1: int) -> float:
    """Network-average N1 PRB % per awake cell (100% at _PRB_SAT_UES UEs/cell),
    before the per-cell load factor. This is what the PRB sleep gate sees."""
    if n_awake_n1 == 0 or n_ues == 0:
        return 0.0
    return round(min(100.0, (n_ues / n_awake_n1) / _PRB_SAT_UES * 100.0), 1)


def _n12_prb(n_ues: int, n_awake_n1: int) -> float:
    """N12 PRB %, the same for every N12 cell. It rises as N1 cells sleep;
    it is the N12_PRB > 60% value that triggers wakes in the Planner prompt."""
    n1_total  = len(_N1_NAMES)   # 21
    n12_total = len(_N12_NAMES)  # 21
    if n12_total == 0 or n_ues == 0:
        return 0.0
    sleeping_n1 = n1_total - n_awake_n1
    # UEs displaced from sleeping N1 cells all fall back to N12
    displaced = n_ues * sleeping_n1 / n1_total if n1_total > 0 else n_ues
    # Normal secondary N12 usage from awake N1 cells (~40% offload)
    normal    = n_ues * n_awake_n1 / n1_total * 0.4 if n1_total > 0 else 0.0
    return round(min(100.0, (displaced + normal) / n12_total / _N12_PRB_SAT_UES * 100.0), 1)


# ── VIAVI calibration ─────────────────────────────────────────────────────────

_CALIBRATION_PATH = Path(__file__).with_name("viavi_calibration.json")


def load_calibration() -> dict | None:
    """The calibration dict from calibrate.py, or None for the analytic model.

    MOCK_RSG_CALIBRATION: unset → mock_rsg/viavi_calibration.json if present;
    none/off/0/false → analytic; a path → that file (must exist).
    """
    env = os.getenv("MOCK_RSG_CALIBRATION", "").strip()
    if env.lower() in ("none", "off", "0", "false"):
        return None
    path = Path(env) if env else _CALIBRATION_PATH
    if not path.exists():
        if env:
            raise FileNotFoundError(f"MOCK_RSG_CALIBRATION={env}: no such file")
        return None
    return json.loads(path.read_text())


def _calibrated_profile(cal: dict, ratio: float) -> dict:
    """The calibrated traffic level for this UE ratio.

    The weekday profile only uses ratios VIAVI ran, so the nearest level is
    an exact match. Another profile (tools/traffic_profile.py) can ask for a
    ratio between two levels, or past the highest: that gives a blend of the
    two nearest levels, linear in the ratio (extrapolated past the highest
    level, clamped at the lowest), with weights in "blend"."""
    levels = sorted(cal["profiles"], key=float)
    key = min(levels, key=lambda k: abs(float(k) - ratio))
    if abs(float(key) - ratio) <= 0.05 or ratio <= float(levels[0]):
        return cal["profiles"][key]
    hi = next((k for k in levels if float(k) > ratio), levels[-1])
    lo = levels[levels.index(hi) - 1]
    w = (ratio - float(lo)) / (float(hi) - float(lo))     # > 1 past the highest level
    p_lo, p_hi = cal["profiles"][lo], cal["profiles"][hi]
    prb = [None if a is None or b is None else round(min(100.0, max(0.0, a + w * (b - a))), 1)
           for a, b in zip(p_lo["n1_prb"], p_hi["n1_prb"])]
    return {"blend": [(1.0 - w, p_lo), (w, p_hi)], "n1_prb": prb}


def calibrated_throughput(profile: dict, n_sleeping: int, sleeping_key: str | None = None) -> float:
    """Calibrated throughput for one traffic level: the logged value when VIAVI
    ran this exact set of sleeping cells ("0,2,4"), otherwise interpolated between
    the observed sleeping counts and extended with the fitted line outside them.
    A blended level (see _calibrated_profile) mixes its two levels' values."""
    if "blend" in profile:
        return sum(w * calibrated_throughput(p, n_sleeping, sleeping_key) for w, p in profile["blend"])
    logged = profile.get("tp_by_sleeping_set_mbps", {})
    if sleeping_key is not None and sleeping_key in logged:
        return logged[sleeping_key]
    obs = sorted((int(n), tp) for n, tp in profile["tp_by_sleeping_mbps"].items())
    drop = profile["tp_drop_per_sleeping"]
    if n_sleeping <= obs[0][0]:
        return obs[0][1] + drop * (obs[0][0] - n_sleeping)
    if n_sleeping >= obs[-1][0]:
        return obs[-1][1] - drop * (n_sleeping - obs[-1][0])
    for (n0, t0), (n1, t1) in zip(obs, obs[1:]):
        if n0 <= n_sleeping <= n1:
            return t0 + (t1 - t0) * (n_sleeping - n0) / (n1 - n0)
    raise AssertionError


# ── MockSimulation ─────────────────────────────────────────────────────────────

class MockSimulation:
    """Single simulation session — one-shot: start → commands → run_for → query → finish."""

    def __init__(self, sim_id: str, n_ues: int, calibrated: dict | None = None,
                 multipliers: dict[int, float] | None = None, calibration: dict | None = None) -> None:
        """calibrated is one traffic level of the calibration file (or None).
        The RNG is seeded with sim_id, so a rerun of the same sequence of
        simulations gives the same numbers."""
        self._id       = sim_id
        self._cal      = calibrated             # calibrated traffic level, or None
        self._sleeping: set[str] = set()   # N1 cell names currently off
        self._caps: dict[str, float] = {}  # capacity levers: N1 cell name -> share of the carrier (< 1)
        # local schedules (plan step 6): N1 index -> its load / the network's (tools/traffic_profile.py)
        self._mult: dict[int, float] = dict(multipliers or {})
        self._calibration = calibration         # all levels, for the local schedules' levels
        self._t        = 0                  # simulated seconds elapsed
        self._pause_no = 0
        self._rng      = random.Random(sim_id)
        # Stochastic load: models UE arrival variance within the simulation window.
        # Each sim instance gets a different effective UE count so Sim-1 / Sim-2
        # diverge slightly, giving the Validator genuine uncertainty on proposals
        # that sit near the QoS threshold.
        jitter = 1.0 if calibrated else self._rng.gauss(1.0, _LOAD_JITTER_FRAC)
        self._n_ues = max(1, int(n_ues * jitter))

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        """No-op apart from the SDK-style log lines."""
        log.info("Started simulation '%s'", self._id)
        log.info(
            "Simulation %s reached status \"PAUSED ADK Simulation ready\" after 0 seconds",
            self._id,
        )

    def finish(self) -> None:
        """No-op apart from the SDK-style log line."""
        log.info("Simulation %s finished.", self._id)

    # ── Control ───────────────────────────────────────────────────────────────

    def command(self, cmd: str, cell: str, reason: str = "", capacity: float | None = None) -> None:
        """Apply "turn_off" / "turn_on" to a cell name, or "set_capacity" (a capacity lever, plan
        step 5: the share of the carrier the cell keeps); other commands are ignored."""
        if cmd == "turn_off":
            self._sleeping.add(cell)
        elif cmd == "turn_on":
            self._sleeping.discard(cell)
        elif cmd == "set_capacity":
            if capacity is None or capacity >= 1.0:
                self._caps.pop(cell, None)
            else:
                self._caps[cell] = float(capacity)

    def _n1_base_prb(self, i: int, base_prb: float) -> float:
        """Cell i's N1 PRB % without local schedules: logged (calibrated) or modelled."""
        if self._cal and self._cal["n1_prb"][i] is not None:
            return self._cal["n1_prb"][i]
        return base_prb * _CELL_LOAD_FACTORS[i]

    def _offered_prb(self, i: int, base_prb: float) -> float:
        """Cell i's N1 PRB % before the 100 % cap: its load times its local multiplier, on its
        carrier (a capacity lever's cut raises it)."""
        return self._n1_base_prb(i, base_prb) * self._mult.get(i, 1.0) / self._caps.get(_N1_NAMES[i], 1.0)

    def _cut(self) -> float:
        """The capacity the levers took from awake N1 cells, in cells (sum of 1 - share)."""
        return sum(1.0 - f for c, f in self._caps.items() if c not in self._sleeping and "/N1/" in c)

    def run_for(self, duration: str) -> None:
        """Advance the simulated clock by "<n>s". Only the clock moves: the
        reports are computed on query."""
        secs = int(duration.rstrip("s"))
        self._t += secs
        self._pause_no += 1
        log.info("Running for %d seconds", secs)
        log.info(
            "Simulation %s reached status \"PAUSED ADK Scheduled Pause #%d\" after 0 seconds",
            self._id, self._pause_no,
        )

    # ── Query ─────────────────────────────────────────────────────────────────

    def query(self, table: str, start: int = 0, stop: int = 10) -> pd.DataFrame:
        """Return a VIAVI-shaped report table for the current cell state.

        Supports "UEReports" (per-UE DRB.UEThpDl) and "CellReports" (per-cell
        RRU.PrbTotDl and Viavi.isEnergySaving), the two tables
        experiments/common.py turns into KPIs. start/stop are accepted for
        SDK compatibility and ignored. Unknown tables give an empty frame.
        """
        # Reset RNG seed per query so results are deterministic per sim+time
        self._rng.seed(f"{self._id}:{self._t}:{table}")
        n_awake_n1 = len(_N1_NAMES) - sum(1 for c in self._sleeping if "/N1/" in c)

        if table == "UEReports":
            return self._ue_reports(n_awake_n1)
        if table == "CellReports":
            return self._cell_reports(n_awake_n1)
        return pd.DataFrame()

    def _ue_reports(self, n_awake_n1: int) -> pd.DataFrame:
        """One row per UE, spread round-robin over awake N1 cells. The mean
        of DRB.UEThpDl is the network throughput compared with the intent."""
        n_ues = self._n_ues
        if n_ues == 0:
            return pd.DataFrame(columns=["DRB.UEThpDl", "Viavi.Cell.Name"])

        # Capacity levers: a cut of (1 - share) of a cell costs that share of one more sleeping
        # cell's throughput drop at this sleeping count (calibrated), or of an awake cell's
        # capacity (analytic). An approximation: the cut cell keeps its users, a sleeping one's
        # move to N12; VIAVI has no capacity levers to calibrate it against.
        cut = self._cut()
        n_sleep = len(_N1_NAMES) - n_awake_n1
        if self._cal:
            key = ",".join(str(i) for i, c in enumerate(_N1_NAMES) if c in self._sleeping)
            tp_mean = calibrated_throughput(self._cal, n_sleep, key)
            if cut:
                step = calibrated_throughput(self._cal, n_sleep) - calibrated_throughput(self._cal, n_sleep + 1)
                tp_mean -= cut * max(0.0, step)
            tp_mean = max(0.1, tp_mean)
        else:
            tp_mean = _tp_per_ue(n_ues, n_awake_n1, cut)
        noise_frac = 0.0 if self._cal else _TP_NOISE_FRAC
        awake_n1 = [c for c in _N1_NAMES if c not in self._sleeping] or _N1_NAMES[:1]
        if self._mult:
            return self._ue_reports_local(n_ues, n_awake_n1, tp_mean, noise_frac, awake_n1)

        rows = []
        for i in range(n_ues):
            cell = awake_n1[i % len(awake_n1)]
            noise = self._rng.gauss(0, tp_mean * noise_frac) if noise_frac else 0.0
            rows.append({
                "DRB.UEThpDl":    max(0.1, tp_mean + noise),
                "Viavi.Cell.Name": cell,
            })
        return pd.DataFrame(rows)

    def _level_tp(self, ratio: float, n_sleeping: int) -> float:
        """Per-UE throughput of a network at this traffic ratio with this many N1 cells asleep:
        calibrated (VIAVI) where there is a calibration, else the analytic model."""
        if self._calibration:
            return calibrated_throughput(_calibrated_profile(self._calibration, ratio), n_sleeping)
        return _tp_per_ue(int(round(_BASE_UES * ratio)), len(_N1_NAMES) - n_sleeping)

    def _ue_reports_local(self, n_ues: int, n_awake_n1: int, tp_mean: float, noise_frac: float,
                          awake_n1: list[str]) -> pd.DataFrame:
        """UE rows with local schedules (plan step 6).

        A cell with a multiplier m keeps its own users, m × its share of the
        network's: on the cell if it is awake, else on its sector's N12 cell.
        They get the throughput the calibration gives a whole network at the
        sector's own traffic level (network ratio × m), with every N1 cell
        awake, or every N1 cell asleep when its own is (the sector on its
        coverage cell alone), relative to the network's level. The other users
        spread over the other awake N1 cells as without local schedules: a
        sleep elsewhere does not move users onto the event's cells. An
        approximation: VIAVI ran whole-network levels only."""
        r_net = n_ues / _BASE_UES
        ref = self._level_tp(r_net, 0)
        share = n_ues / len(_N1_NAMES)
        local = {_N1_NAMES[i]: m for i, m in self._mult.items()}

        def row(cell: str, mean: float) -> dict:
            """One UE report row for a cell around its mean throughput, with the calibrated noise."""
            noise = self._rng.gauss(0, mean * noise_frac) if noise_frac else 0.0
            return {"DRB.UEThpDl": max(0.1, mean + noise), "Viavi.Cell.Name": cell}

        rows = []
        for i, m in sorted(self._mult.items()):
            asleep = _N1_NAMES[i] in self._sleeping
            cell = _N12_NAMES[i] if asleep else _N1_NAMES[i]
            mean = tp_mean * self._level_tp(r_net * m, len(_N1_NAMES) if asleep else 0) / ref
            rows += [row(cell, mean) for _ in range(round(share * m))]
        others = [c for c in awake_n1 if c not in local] or awake_n1
        rest = max(0, n_ues - round(share * len(local)))
        rows += [row(others[i % len(others)], tp_mean) for i in range(rest)]
        return pd.DataFrame(rows, columns=["DRB.UEThpDl", "Viavi.Cell.Name"])

    def _cell_reports(self, n_awake_n1: int) -> pd.DataFrame:
        """21 N1 rows (PRB 0 when asleep) then 21 N12 rows (always awake).

        Besides PRB and the sleep flag, each row has RRC.ConnMean (connected
        users) and RRU.PrbTotUl (uplink PRB %), modelled (_LIGHT_USERS). A
        sleeping N1 cell's users and uplink are counted on its sector's N12
        cell, the uplink at the N1 cell's PRB as is: the mock has no N1/N12
        capacity ratio (coverage_capacity_ratio stays 0, so the rules'
        pair_ratio is 1). The N12 downlink PRB stays the network-wide model."""
        n_ues    = self._n_ues
        rows     = []
        base_prb = _n1_prb(n_ues, n_awake_n1)   # network-average PRB for awake cells
        level    = n_ues / _BASE_UES
        moved: dict[int, tuple[float, float]] = {}

        for i, name in enumerate(_N1_NAMES):
            sleeping = name in self._sleeping
            if self._cal and self._cal["n1_prb"][i] is not None:
                prb = self._cal["n1_prb"][i]
            else:
                # Per-cell PRB scaled by cell load factor — creates spatial variation
                # so only a subset of cells qualify for sleep at any given time.
                prb = round(min(100.0, base_prb * _CELL_LOAD_FACTORS[i]), 1)
            m = self._mult.get(i, 1.0)
            if m != 1.0:                        # a local schedule: its load × m, PRB capped at 100 %
                prb = round(min(100.0, prb * m), 1)
            light = _LIGHT_USERS[i] * level * m
            users = round(prb / 100.0 * _PRB_SAT_UES + light, 1)
            ul = round(min(100.0, prb * _UL_RATIO[i] + light * _LIGHT_UL_PRB), 1)
            if sleeping:
                moved[i] = (users, ul)
                prb = users = ul = 0.0
            elif name in self._caps:              # the same load on a smaller carrier
                prb = round(min(100.0, prb / self._caps[name]), 1)
            rows.append({
                "Viavi.Cell.Name":      name,
                "RRU.PrbTotDl":         prb,
                "Viavi.isEnergySaving": int(sleeping),
                "RRC.ConnMean":         users,
                "RRU.PrbTotUl":         ul,
            })

        n12_prb = _n12_prb(n_ues, n_awake_n1)
        own = n12_prb / 100.0 * _N12_PRB_SAT_UES
        for i, name in enumerate(_N12_NAMES):
            users, ul = moved.get(i, (0.0, 0.0))
            dl = n12_prb
            if i in moved and self._mult.get(i, 1.0) > 1:     # a local event under a sleeping N1 cell
                dl = round(min(100.0, n12_prb + self._n1_base_prb(i, base_prb) * (self._mult[i] - 1)), 1)
            rows.append({
                "Viavi.Cell.Name":      name,
                "RRU.PrbTotDl":         dl,
                "Viavi.isEnergySaving": 0,
                "RRC.ConnMean":         round(own + users, 1),
                "RRU.PrbTotUl":         round(min(100.0, dl * 0.4 + ul), 1),
            })

        return pd.DataFrame(rows)


# ── Scenario ──────────────────────────────────────────────────────────────────

class Scenario:
    """
    Drop-in for viavi.rsg.Scenario. Unlike VIAVI it has the capacity levers
    (capacity_levers: the set_capacity command, plan step 5).

    Usage (same as real VIAVI):
        scenario = Scenario(config_path, rsg_address)
        scenario.config["UE_Configuration"]["UE_Groups"][0]["distribution"][0]["ues"] = 5
        sim = scenario.simulation(force_start=True, adk_pace=True)
        sim.start()
        sim.command("turn_off", cell="gNB01/N1/C1", reason="...")
        sim.run_for("10s")
        df_ue   = sim.query("UEReports",   start=9, stop=10)
        df_cell = sim.query("CellReports", start=9, stop=10)
        sim.finish()
    """

    capacity_levers = True
    local_schedules = True
    cell_multipliers: dict = {}   # local schedules: N1 index -> load factor (make_sim_fns sets it per step)

    def __init__(self, config_path: str, rsg_address: str = "mock://") -> None:
        """Load the RSG config (ai_rsg_config/config.conf, or a built-in
        200-UE default) and the calibration, or the geo twin (MOCK_RSG_MODEL=geo).
        rsg_address is only logged."""
        self._sim_counter = 0
        self.config = self._load_config(config_path)
        self._base_ues = self._total_ues()      # before any traffic profile is applied
        self.calibration = load_calibration()
        self._clock = None                      # the step's virtual time (set_clock), for the geo twin
        self.model = os.getenv("MOCK_RSG_MODEL", "").strip().lower() or "calibrated"
        if self.model not in ("calibrated", "analytic", "geo"):
            raise ValueError(f"MOCK_RSG_MODEL={self.model!r}: use calibrated, analytic or geo")
        if self.model == "analytic":            # the same as MOCK_RSG_CALIBRATION=none
            self.calibration = None
        self.geo = None
        if self.model == "geo":
            from geo_twin.twin import Twin
            self.geo = Twin()
        log.info("Mock RSG ready. rsg_address=%s  config=%s  radio model=%s", rsg_address, config_path,
                 "geo twin" if self.geo else "VIAVI-calibrated" if self.calibration else "analytic")

    def set_clock(self, ts) -> None:
        """The virtual time of the step about to be simulated (experiments/common.make_sim_fns calls it);
        only the geo twin uses it."""
        self._clock = ts

    @staticmethod
    def _load_config(path: str) -> dict:
        """The scenario YAML; callers edit its UE counts to set the traffic level."""
        p = Path(path)
        if p.exists():
            with open(p) as f:
                return yaml.safe_load(f)
        # Minimal valid config for tests that don't have the real file
        return {
            "System": {"batch_mode": True, "duration": 10},
            "UE_Configuration": {
                "UE_Groups": [
                    {"distribution": [{"ues": 50}],  "serviceConfig": [{"targetTput_Mbps": 8}]},
                    {"distribution": [{"ues": 150}], "serviceConfig": [{"targetTput_Mbps": 8}]},
                ]
            },
        }

    def _total_ues(self) -> int:
        """UEs over all groups in the (possibly edited) config, at least 1."""
        total = 0
        for grp in self.config.get("UE_Configuration", {}).get("UE_Groups", []):
            for dist in grp.get("distribution", []):
                total += dist.get("ues", 0)
        return max(1, total)

    def simulation(self, force_start: bool = True, adk_pace: bool = True) -> MockSimulation:
        """Start a fresh simulation at the config's current UE count.

        The traffic level is recovered as current UEs / base UEs and matched
        to a calibrated level. Every new simulation starts with all cells
        awake, like VIAVI; the caller replays the sleeping set with command().
        force_start/adk_pace are accepted for SDK compatibility and ignored.
        """
        self._sim_counter += 1
        sim_id = f"mock-{self._sim_counter:04d}"
        n_ues  = self._total_ues()
        log.info(
            "Starting a new simulation for Scenario with 2 layers, static + indoor UE v5"
        )
        if self.geo is not None:
            from geo_twin.twin import GeoSimulation
            return GeoSimulation(sim_id, self.geo, self._clock, n_ues / self._base_ues, self.cell_multipliers)
        cal = (_calibrated_profile(self.calibration, n_ues / self._base_ues)
               if self.calibration else None)
        return MockSimulation(sim_id, n_ues, cal, self.cell_multipliers, self.calibration)
