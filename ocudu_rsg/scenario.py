"""oCUDU as the harness's network: a drop-in for viavi.rsg.Scenario.

Role in the harness: experiments/common.connect_scenario returns this when
RAN_BACKEND=ocudu. It has the call surface make_sim_fns uses (config,
simulation(), start / command / run_for / query / finish) so every runner
works unchanged, but the network behind it is real and persistent:

  * sleep / wake = CU-CP cell_lock / cell_unlock (F1AP gNB-CU Configuration
    Update deactivating or activating the cell; TS 38.473);
  * the 24 h traffic schedule = DU test-mode traffic per cell (traffic.py),
    which also emulates where a sleeping cell's users go;
  * KPIs = the DU's 1 s JSON reports (PDSCH PRBs per cell, DL rate per UE),
    plus measured server power.

Sim 1 cannot be a trial on a live network: locking a cell to see what
happens, then unlocking it, is the very disruption the Validator is meant
to prevent. So a live Scenario carries a `twin` (TwinScenario): a
capacity model of the same cells, refitted from every live measurement.
make_sim_fns runs Sim 1 on the twin and observations and Sim 2 on oCUDU.

Stateless SDK, stateful network: each simulation() starts as "every cell
awake" and the caller replays the sleeping set with command(). run_for()
reconciles the network to that set (unlock first, move traffic, then lock),
so replaying a state the network is already in changes nothing.

Users (plan step 5): OCUDU_USERS=geo takes the users per cell, and where a sleeping cell's users go, from
the geo twin at the step's time (ocudu_rsg/geo_users.py) instead of the topology's sector weights and
neighbour shares; OCUDU_SEND_CSI=1 adds the twin users' CQI and rank per test UE to the DU command.

Layout: Scenario (config, connection) -> LiveSession (one observe or Sim 2)
-> report parsing -> TwinScenario / TwinSession (Sim 1).
"""
from __future__ import annotations

import logging
import os
import random
import time

import pandas as pd

from ocudu_rsg import topology as topo_mod
from ocudu_rsg.traffic import du_traffic_command, users_per_cell
from ocudu_rsg.transport import FakeTransport, LiveTransport, PowerSampler

log = logging.getLogger(__name__)

BASE_UES = 200          # the VIAVI scenario's UE count at ratio 1.0; make_sim_fns scales it


def _config() -> dict:
    """A VIAVI-shaped config: make_sim_fns scales these UE counts per profile,
    and the ratio current / BASE_UES is the traffic level sent to the DU."""
    return {
        "System": {"batch_mode": True, "duration": 10},
        "UE_Configuration": {"UE_Groups": [
            {"distribution": [{"ues": BASE_UES}], "serviceConfig": [{"targetTput_Mbps": 8}]}]},
    }


def _ratio(config: dict) -> float:
    """The scenario's UE count as a multiple of the nominal BASE_UES: the load level make_sim_fns set for this
    step's traffic phase.
    """
    total = sum(d.get("ues", 0) for g in config["UE_Configuration"]["UE_Groups"]
                for d in g.get("distribution", []))
    return max(total, 1) / BASE_UES


# ── report parsing ──────────────────────────────────────────────────────────

def parse_reports(topo, reports: list[dict], users: dict[str, float], locked: set[str],
                  caps: dict[str, float] | None = None, now: float | None = None):
    """DU reports -> (UEReports, CellReports) in VIAVI's column names.

    PRB %: per cell, the mean of the PDSCH PRBs used over its DL slots (TDD
    slot indices with any PDSCH in the window) / nof_prb; for a cell whose
    capacity a lever cut (caps: {name: share of the carrier}, applied as a DL
    PRB cap) / the PRBs it may use, so 100% is the reduced carrier full. Throughput: the
    cell's DL rate summed over its test UEs, divided by the users it stands
    for, one UEReports row per user (so the mean is per user, as in VIAVI).
    Cells without a report (locked, or down) read 0 PRB and 0 Mbit/s.
    RRC.ConnMean is the users the cell serves (those its test UEs stand for),
    RRU.PrbTotUl their modelled uplink (Topology.ul_prb); 0 when locked.
    With now (a live session, plan step 10): PM.AgeS, seconds since the
    cell's newest report reached the harness; None for a cell with no report
    in the window (asleep, or on air and silent: the stale-PM case).
    """
    prb_rows: dict[int, list[list[float]]] = {}
    rate: dict[int, list[float]] = {}
    heard: dict[int, float] = {}
    for m in reports:
        for c in m.get("cells", []):
            pci = c.get("cell_metrics", {}).get("pci")
            t = m.get("_rx", m.get("timestamp"))
            if t is not None:
                heard[pci] = max(heard.get(pci, 0.0), float(t))
            slots = c.get("cell_metrics", {}).get("pdsch_prbs_used_per_tdd_slot_idx") or []
            prb_rows.setdefault(pci, []).append(slots)
            rate.setdefault(pci, []).append(sum(u.get("dl_brate", 0.0) for u in c.get("ue_list", [])))

    cell_rows, ue_rows = [], []
    for cell in topo.cells:
        nof_prb = topo.layers[cell.layer]["nof_prb"] * (caps or {}).get(cell.name, 1.0)
        rows = prb_rows.get(cell.pci, [])
        prb_pct = 0.0
        if rows:
            width = max(len(r) for r in rows)
            dl_idx = [i for i in range(width) if any(i < len(r) and r[i] > 0 for r in rows)]
            if dl_idx:
                vals = [r[i] for r in rows for i in dl_idx if i < len(r)]
                prb_pct = round(min(100.0, 100.0 * sum(vals) / len(vals) / nof_prb), 1)
        u = users.get(cell.name, 0.0)
        on = cell.name not in locked
        cell_rows.append({"Viavi.Cell.Name": cell.name, "RRU.PrbTotDl": prb_pct,
                          "Viavi.isEnergySaving": int(not on),
                          "RRC.ConnMean": round(u, 1) if on else 0.0,
                          "RRU.PrbTotUl": topo.ul_prb(cell, u) if on else 0.0,
                          **({"PM.AgeS": round(max(0.0, now - heard[cell.pci]), 1) if cell.pci in heard else None}
                             if now is not None else {})})
        if u > 0 and cell.name not in locked:
            mbps = sum(rate.get(cell.pci, [0.0])) / max(1, len(rate.get(cell.pci, []))) / 1e6
            ue_rows += [{"DRB.UEThpDl": mbps / u, "Viavi.Cell.Name": cell.name}] * max(1, round(u))
    return (pd.DataFrame(ue_rows, columns=["DRB.UEThpDl", "Viavi.Cell.Name"]),
            pd.DataFrame(cell_rows))


# ── live network ────────────────────────────────────────────────────────────

class LiveSession:
    """One observation or Sim 2 on oCUDU (what make_sim_fns calls a simulation)."""

    def __init__(self, scn: "Scenario") -> None:
        """A session over the live scenario: no cells asked to sleep yet, no capacity caps."""
        self.scn = scn
        self.desired: set[str] = set()
        self.desired_caps: dict[str, float] = {}   # capacity levers: {cell: share of the carrier}
        self._ue = self._cell = None
        self._extra: dict = {}

    def start(self) -> None:
        """Start a run from all cells awake, as the VIAVI SDK does; the commands that follow say what to
        change.
        """
        self.desired = set()                    # SDK semantics: a fresh run starts all awake
        self.desired_caps = {}

    def command(self, cmd: str, cell: str, reason: str = "", capacity: float | None = None) -> None:
        """turn_off / turn_on a cell, or set_capacity (a capacity lever: the share of the carrier)."""
        if cell not in {c.name for c in self.scn.topo.n1}:
            raise ValueError(f"{cell} is not a sleepable N1 cell of the oCUDU topology")
        if cmd == "set_capacity":
            self.desired_caps[cell] = float(capacity)
            return
        (self.desired.add if cmd == "turn_off" else self.desired.discard)(cell)

    def run_for(self, duration: str) -> None:
        """Bring the network to the desired state, let it settle, measure."""
        scn, t = self.scn, self.scn.transport
        users = scn.users(_ratio(scn.config) * scn.demand_factor(), self.desired)
        wake = scn.locked - self.desired
        sleep = self.desired - scn.locked

        # 1. wake first, so the cells taking users back are on air
        for name in sorted(wake):
            t.set_cell(scn.topo.cgi(scn.topo.by_name(name)), on=True)
        if wake:
            t.wait(scn.unlock_s)
        scn.locked -= wake
        # 1b. capacity levers: the DL PRB cap of every cell on air (a cell going to sleep back to none)
        scn.apply_caps({c.name: (1.0 if c.name in self.desired else self.desired_caps.get(c.name, 1.0))
                        for c in scn.topo.n1 if c.name not in scn.locked})
        # 2. move the users (traffic) to the new layout; the cells to sleep already carry none
        csi = scn.geo.last_csi if scn.geo is not None else None
        t.du_command(du_traffic_command(scn.topo, users, scn.locked | sleep, csi if scn.send_csi else None))
        # 3. lock the cells now empty
        for name in sorted(sleep):
            t.set_cell(scn.topo.cgi(scn.topo.by_name(name)), on=False)
        scn.locked |= sleep
        scn.verify(wake | sleep)

        t.wait(scn.settle_s)
        with PowerSampler(t) as ps:         # the server's power over the metrics window (plan step 12)
            reports = t.du_metrics(scn.window_s)
        if not reports:
            raise RuntimeError("no DU metrics report in the window (DU down or metrics disabled?)")
        self._ue, self._cell = parse_reports(scn.topo, reports, users, scn.locked, scn.caps, now=time.time())
        self._extra = {"server_power": ps.mean() or t.power_w(),
                       "offered_users": {k: round(v, 1) for k, v in users.items()}}
        if csi is not None:
            self._extra["geo_csi"] = {k: [q for q, _ in v] for k, v in sorted(csi.items())}
        if any(f < 1.0 for f in scn.caps.values()):
            self._extra["dl_prb_caps"] = {k: v for k, v in sorted(scn.caps.items()) if v < 1.0}
        scn.twin.learn(self._cell, users, scn.caps)

    def query(self, table: str, start: int = 0, stop: int = 10) -> pd.DataFrame:
        """The UE or cell report table of the last measurement, in the VIAVI column names."""
        return self._ue if table == "UEReports" else self._cell

    def extra_kpis(self) -> dict:
        """Measurements _compute_kpis does not carry: server power, offered users."""
        return self._extra

    def finish(self) -> None:
        """Nothing to release: the network keeps the state the run left."""
        pass


class Scenario:
    """oCUDU DU + CU-CP behind the viavi.rsg.Scenario call surface.

    OCUDU_FAKE=1 uses FakeTransport (no network). OCUDU_SETTLE_S and
    OCUDU_WINDOW_S set the seconds to settle after a change and to measure
    over (defaults 5 and 5); OCUDU_UNLOCK_S the wait after a cell_unlock
    (default 5: the DU restarts the cell's MAC and PHY); OCUDU_VERIFY_S how
    long to wait for the CU-CP to report a changed cell's new state (20).
    """

    live = True
    capacity_levers = True        # set_capacity: a DL PRB cap per cell (DU cell_limits_set)
    local_schedules = True        # cell_multipliers: per-sector demand (plan step 6)
    cell_multipliers: dict = {}   # harness cell id -> load factor; experiments/common.py sets it each step
    geo = None                    # GeoUsers with OCUDU_USERS=geo (set in __init__)
    send_csi = False              # OCUDU_SEND_CSI=1
    _clock = None                 # the step's virtual time (set_clock)

    def __init__(self, transport=None, topology_path: str | None = None) -> None:
        """Load the topology, choose the transport (FakeTransport with OCUDU_FAKE=1, else the live DU and
        CU-CP), read the timing settings from the environment, read back the cells locked and the PRB caps the
        network already has (it outlives a run), and build the twin that Sim 1 uses.
        """
        self.topo = topo_mod.load(topology_path)
        fake = os.getenv("OCUDU_FAKE", "").strip().lower() in ("1", "true", "yes")
        self.transport = transport or (FakeTransport(self.topo) if fake else LiveTransport())
        self.config = _config()
        self.settle_s = float(os.getenv("OCUDU_SETTLE_S", "5"))
        self.window_s = float(os.getenv("OCUDU_WINDOW_S", "5"))
        self.unlock_s = float(os.getenv("OCUDU_UNLOCK_S", "5"))
        self.verify_s = float(os.getenv("OCUDU_VERIFY_S", "20"))
        self.locked = self._read_locked()
        self.caps = self._read_caps()
        self.twin = TwinScenario(self)
        # OCUDU_DEMAND_NOISE (an experiment knob, default 0): the demand each
        # measurement sees is the schedule's × a factor drawn around 1 with this
        # standard deviation (OCUDU_DEMAND_SEED), as real traffic varies within a
        # step. The twin predicts from the schedule alone, so a sleep it passes
        # can still breach (experiments/ops_ab.py uses this to test verification).
        self.demand_noise = float(os.getenv("OCUDU_DEMAND_NOISE", "0") or 0)
        self._rng = random.Random(int(os.getenv("OCUDU_DEMAND_SEED", "1")))
        mode = os.getenv("OCUDU_USERS", "topology").strip().lower() or "topology"
        if mode not in ("topology", "geo"):
            raise ValueError(f"OCUDU_USERS={mode!r}: topology or geo")
        if mode == "geo":
            from ocudu_rsg.geo_users import GeoUsers
            self.geo = GeoUsers(self.topo)
        else:
            self.geo = None
        self.send_csi = os.getenv("OCUDU_SEND_CSI", "").strip().lower() in ("1", "true", "yes")
        self._clock = None
        log.info("oCUDU scenario: %d cells (%d sleepable), %s, %d N1 locked at start",
                 len(self.topo.cells), len(self.topo.n1), type(self.transport).__name__, len(self.locked))

    def set_clock(self, ts) -> None:
        """The step's virtual time (experiments/common.make_sim_fns): the geo twin's users depend on it."""
        self._clock = ts

    def users(self, ratio: float, sleeping: set[str]) -> dict[str, float]:
        """Users per cell at this level with these N1 cells asleep: from the geo twin (OCUDU_USERS=geo) or
        the topology's emulation (traffic.users_per_cell)."""
        if self.geo is not None:
            return self.geo.users(self._clock, ratio, sleeping, self.sector_mult())
        return users_per_cell(self.topo, ratio, sleeping, self.sector_mult())

    def sector_mult(self) -> dict[int, float]:
        """{sector index: load factor} of the local schedules (cell_multipliers is keyed by the
        harness's cell id, the N1 cells in name order)."""
        n1 = sorted(self.topo.n1, key=lambda c: c.name)
        return {n1[i].sector_idx: m for i, m in self.cell_multipliers.items() if i < len(n1)}

    def demand_factor(self) -> float:
        """This measurement's demand relative to the schedule (1 without noise)."""
        if self.demand_noise <= 0:
            return 1.0
        return min(2.0, max(0.5, self._rng.gauss(1.0, self.demand_noise)))

    def _read_locked(self) -> set[str]:
        """N1 cells that are off now (the network outlives the run)."""
        return self.transport.cells_off(self.topo, [c.name for c in self.topo.n1])

    def _read_caps(self) -> dict[str, float]:
        """Each N1 cell's DL PRB cap now, as a share of its carrier (the network outlives the run).
        A DU without cell_limits_get reads as no caps."""
        try:
            got = self.transport.du_command({"cmd": "cell_limits_get", "nof_cells": len(self.topo.cells)})
        except Exception as e:                      # an older DU: no capacity levers there
            log.warning("cell_limits_get failed (%s): assuming no PRB caps", e)
            return {}
        by_index = {int(c["cell"]): int(c.get("dl_max_rbs") or 0) for c in got.get("cells", [])}
        caps = {}
        for c in self.topo.n1:
            rbs = by_index.get(c.du_index, 0)
            if rbs:
                caps[c.name] = round(rbs / self.topo.layers[c.layer]["nof_prb"], 4)
        return caps

    def apply_caps(self, wanted: dict[str, float]) -> None:
        """Set the DL PRB caps that differ from those in force (one cell_limits_set): share 1.0 is no
        cap (0), else round(nof_prb × share) PRBs per slot."""
        cells = []
        for name, share in sorted(wanted.items()):
            if abs(share - self.caps.get(name, 1.0)) < 1e-6:
                continue
            c = self.topo.by_name(name)
            rbs = 0 if share >= 1.0 else max(1, round(self.topo.layers[c.layer]["nof_prb"] * share))
            cells.append({"cell": c.du_index, "dl_max_rbs": rbs, "ul_max_rbs": 0, "max_ue_grants": 0})
            if share >= 1.0:
                self.caps.pop(name, None)
            else:
                self.caps[name] = share
        if cells:
            self.transport.du_command({"cmd": "cell_limits_set", "cells": cells})

    def verify(self, names: set[str]) -> None:
        """Wait until every changed cell is in the state sent; raise after OCUDU_VERIFY_S.

        Off: missing from the DU's report (or locked at the CU-CP). On: reporting again
        (or unlocked and enabled). The DU stops / restarts the cell's MAC and PHY, which
        takes about a second."""
        if not names:
            return
        deadline = time.monotonic() + self.verify_s
        while True:
            off = self.transport.cells_off(self.topo, sorted(names))
            wrong = {n for n in names if (n in self.locked) != (n in off)}
            if not wrong:
                return
            if time.monotonic() > deadline:
                raise RuntimeError(f"cell state not reached in {self.verify_s:g} s: "
                                   + ", ".join(f"{n} {'still on' if n in self.locked else 'still off'}"
                                               for n in sorted(wrong)))
            self.transport.wait(0.5)

    def simulation(self, force_start: bool = True, adk_pace: bool = True) -> LiveSession:
        """A LiveSession: one observation or Sim 2 on the network."""
        return LiveSession(self)


# ── twin for Sim 1 ──────────────────────────────────────────────────────────

class TwinScenario:
    """Predicts a layout's KPIs from a capacity per cell; never touches the network.

    Each cell's capacity (Mbit/s at 100% PRB) starts at the topology value and
    is refitted from every live measurement where the cell was busy enough
    (PRB >= 5%) to be measured: capacity ~ served / PRB share. Sim 1 thus
    predicts from what oCUDU actually delivered, the same idea as
    mock_rsg/calibrate.py for VIAVI.
    """

    live = False
    capacity_levers = True
    local_schedules = True        # demand from the live scenario's cell_multipliers

    def __init__(self, live: Scenario) -> None:
        """A twin of the live scenario, sharing its config (UE counts) and starting from the topology's
        capacity per cell.
        """
        self.live_scn = live
        self.topo = live.topo
        self.config = live.config               # same UE counts: make_sim_fns edits one dict
        self.capacity = {c.name: float(self.topo.layers[c.layer]["dl_capacity_mbps"]) for c in self.topo.cells}

    def learn(self, cell_df: pd.DataFrame, users: dict[str, float], caps: dict[str, float] | None = None) -> None:
        """caps: the cells' capacity-lever shares; a capped cell's PRB % is of its reduced carrier,
        so its estimate is scaled back to the full carrier."""
        rate = self.topo.user_rate_mbps
        for _, row in cell_df.iterrows():
            name, prb = row["Viavi.Cell.Name"], float(row["RRU.PrbTotDl"])
            offered = users.get(name, 0.0) * rate
            if prb >= 5.0 and prb < 99.0 and offered > 0:
                est = offered / (prb / 100.0) / (caps or {}).get(name, 1.0)
                self.capacity[name] = round(0.7 * self.capacity[name] + 0.3 * est, 1)

    def simulation(self, force_start: bool = True, adk_pace: bool = True) -> "TwinSession":
        """A TwinSession: one Sim 1 prediction."""
        return TwinSession(self)


class TwinSession:
    """One Sim 1 on the twin: the cells to sleep and the caps are recorded, and run_for predicts the UE and
    cell tables from the twin's capacities without touching the network.
    """
    def __init__(self, twin: TwinScenario) -> None:
        """A prediction over this twin, from all cells awake."""
        self.twin = twin
        self.sleeping: set[str] = set()
        self.caps: dict[str, float] = {}
        self._ue = self._cell = None

    def start(self) -> None:
        """Start from all cells awake with no caps."""
        self.sleeping = set()
        self.caps = {}

    def command(self, cmd: str, cell: str, reason: str = "", capacity: float | None = None) -> None:
        """Record a turn_off, turn_on or set_capacity for the prediction."""
        if cmd == "set_capacity":
            self.caps[cell] = float(capacity)
            return
        (self.sleeping.add if cmd == "turn_off" else self.sleeping.discard)(cell)

    def run_for(self, duration: str) -> None:
        """Predict the layout: spread the users over the cells left on air (as the live network would), then
        each cell's PRB from its offered load over its learned capacity (under its cap), and each user's
        throughput as the served load shared out.
        """
        topo, rate = self.twin.topo, self.twin.topo.user_rate_mbps
        users = self.twin.live_scn.users(_ratio(self.twin.config), self.sleeping)
        cells, ues = [], []
        for c in topo.cells:
            off = c.name in self.sleeping
            offered = 0.0 if off else users[c.name] * rate
            cap = self.twin.capacity[c.name] * (1.0 if off else self.caps.get(c.name, 1.0))
            cells.append({"Viavi.Cell.Name": c.name, "Viavi.isEnergySaving": int(off),
                          "RRU.PrbTotDl": round(min(100.0, 100.0 * offered / cap), 1),
                          "RRC.ConnMean": 0.0 if off else round(users[c.name], 1),
                          "RRU.PrbTotUl": 0.0 if off else topo.ul_prb(c, users[c.name])})
            if offered > 0:
                ues += [{"DRB.UEThpDl": min(offered, cap) / users[c.name], "Viavi.Cell.Name": c.name}] \
                    * max(1, round(users[c.name]))
        self._ue = pd.DataFrame(ues, columns=["DRB.UEThpDl", "Viavi.Cell.Name"])
        self._cell = pd.DataFrame(cells)

    def query(self, table: str, start: int = 0, stop: int = 10) -> pd.DataFrame:
        """The predicted UE or cell table."""
        return self._ue if table == "UEReports" else self._cell

    def extra_kpis(self) -> dict:
        """Marks the KPIs as the twin's prediction, not a measurement."""
        return {"predicted_by": "twin"}

    def finish(self) -> None:
        """Nothing to release."""
        pass
