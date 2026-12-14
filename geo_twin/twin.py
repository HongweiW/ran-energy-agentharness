"""The geo twin as a simulator: Twin (the world, its maps, its days, its calibration) and GeoSimulation.

Role in the harness: mock_rsg.Scenario hands out a GeoSimulation instead of its own MockSimulation when
MOCK_RSG_MODEL=geo. GeoSimulation has the call surface experiments/common.make_sim_fns uses (start /
command / run_for / query / finish / extra_kpis), like the VIAVI SDK, so every runner works unchanged.
Like VIAVI, each simulation starts with every cell awake and the caller replays the sleeping set; the
people, their activity and the fading at a given time are the same in every simulation of that time,
so Sim 1 and Sim 2 of a step differ only by the actions.

The scenario tells the twin the step's virtual time (set_clock, called by make_sim_fns); the traffic
level comes from the scenario's UE count, as on the mock.

Memory between steps (plan step 2): the commands a simulation receives first, with the reason
"accumulated state", replay what the previous step applied (make_sim_fns does that). The twin evaluates
that state at the previous step's last snapshot (at that time's traffic level) and uses who was on which
cell then for hysteresis and for the handover and link-failure counters of this step.

Which day (plan step 4): GEO_TWIN_DAY unset or "reference" -> the one reference weekday, every run the
same; "auto" -> the date of each step's time (the harness's days start today); "YYYY-MM-DD" -> that date
for the run's first day and the dates after it for the next days of a multi-day run.

A step's report (plan step 3b) covers the 15 minutes from its time: network.report at report_samples
snapshots (0, 5 and 10 minutes in), averaged as a network's counters over a period.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pandas as pd

from geo_twin import layout, network, people, radio

log = logging.getLogger(__name__)

CALIBRATION_PATH = Path(__file__).with_name("calibration.json")
STEP = pd.Timedelta(minutes=15)          # the harness's step (experiments/common.VTZ_STEP_S)
REPLAY_REASON = "accumulated state"      # the reason make_sim_fns gives the commands that replay the state


def load_calibration(world: layout.World) -> dict | None:
    """The fitted calibration (geo_twin/calibrate.py) for this world, or None.

    GEO_TWIN_CALIBRATION: unset -> geo_twin/calibration.json if it was fitted on this world file;
    none/off -> world.yaml's se_scale; a path -> that file."""
    env = os.getenv("GEO_TWIN_CALIBRATION", "").strip()
    if env.lower() in ("none", "off", "0", "false"):
        return None
    path = Path(env) if env else CALIBRATION_PATH
    if not path.exists():
        if env:
            raise FileNotFoundError(f"GEO_TWIN_CALIBRATION={env}: no such file")
        return None
    cal = json.loads(path.read_text())
    if cal.get("world_file") and Path(cal["world_file"]).name != Path(world.path).name:
        log.warning("geo twin calibration %s was fitted on %s, not %s: ignored", path, cal["world_file"], world.path)
        return None
    return cal


class Twin:
    """The world, its coverage maps, its days and the fitted spectral-efficiency scale."""

    def __init__(self, world_path: str | None = None, day: str | None = None) -> None:
        """Load the world and its maps (computed once per process) and the calibration. day: as GEO_TWIN_DAY
        (None: read GEO_TWIN_DAY)."""
        self.world = layout.load(world_path)
        self.maps = radio.maps_for(self.world)
        self.calibration = load_calibration(self.world)
        self.se_scale = float(self.calibration["se_scale"] if self.calibration else self.world.radio["se_scale"])
        self._prev_cache: dict[tuple, dict] = {}
        mode = (os.getenv("GEO_TWIN_DAY", "") if day is None else day).strip().lower() or "reference"
        if mode not in ("reference", "auto"):
            try:
                mode = pd.Timestamp(mode).strftime("%Y-%m-%d")
            except ValueError:
                raise ValueError(f"GEO_TWIN_DAY={mode!r}: reference, auto or a date YYYY-MM-DD") from None
        self.day_mode = mode
        self._first_day = pd.Timestamp.now().normalize()       # the harness's first day (experiments/common)

    def day_key(self, ts: pd.Timestamp | None) -> str:
        """Which day's people to use at ts: the reference weekday, the date of ts, or the given first date
        plus the days since the harness's first day."""
        if self.day_mode == "reference" or ts is None:
            return "reference"
        ts = pd.Timestamp(ts)
        if self.day_mode == "auto":
            return ts.strftime("%Y-%m-%d")
        return (pd.Timestamp(self.day_mode) + (ts.normalize() - self._first_day)).strftime("%Y-%m-%d")

    def evaluate(self, ts: pd.Timestamp | None, ratio: float, sleeping: set[str],
                 caps: dict[str, float] | None = None, multipliers: dict[int, float] | None = None,
                 baseline: tuple[set[str], dict[str, float]] | None = None) -> network.Result:
        """The network at time ts, traffic level ratio, with these N1 cells asleep. baseline: the sleeping set
        and capacity shares the network was in at the previous step; None for no memory of a previous step.
        Called by GeoSimulation.run_for (every observation, Sim 1 and Sim 2) and by ocudu_rsg/geo_users.py."""
        ts = pd.Timestamp(ts) if ts is not None else pd.Timestamp.now()
        day = people.day_for(self.world, self.day_key(ts))
        samples = [(t_h, network.connected_users(self.world, self.maps, day, t_h, ratio, multipliers))
                   for t_h in self.sample_hours(ts)]
        prev = self._previous(ts, ratio, *baseline) if baseline is not None else None
        return network.report(self.world, self.maps, samples, sleeping, caps, self.se_scale, day.key, prev)

    def sample_hours(self, ts: pd.Timestamp) -> list[float]:
        """The snapshot times (hours after midnight) of the report that starts at ts."""
        n = max(1, int(self.world.radio.get("report_samples", 1)))
        return [_hours(ts + k * STEP / n) for k in range(n)]

    def _previous(self, ts: pd.Timestamp, ratio: float, sleeping: set[str], caps: dict[str, float]) -> dict:
        """{user id: cell index} at the previous step's last snapshot, with the network in the given state,
        at that time's traffic level and local schedules (from the active traffic profile); cached."""
        from tools.traffic_profile import active_name, load, local_multipliers, ratio_at
        before = ts - STEP / max(1, int(self.world.radio.get("report_samples", 1)))
        profile = load(active_name())
        now_r = ratio_at(profile["phases"], ts.hour)
        ratio_before = ratio * ratio_at(profile["phases"], before.hour) / now_r if now_r else ratio
        mult = local_multipliers(before.hour, profile)
        key = (self.day_key(before), round(_hours(before), 4), round(ratio_before, 4), frozenset(sleeping),
               tuple(sorted(caps.items())), tuple(sorted(mult.items())))
        if key not in self._prev_cache:
            if len(self._prev_cache) > 64:
                self._prev_cache.clear()
            day = people.day_for(self.world, key[0])
            t_h = _hours(before)
            users = network.connected_users(self.world, self.maps, day, t_h, ratio_before, mult)
            self._prev_cache[key] = network.evaluate(self.world, self.maps, users, t_h, set(sleeping), caps,
                                                     self.se_scale, day.key).serving
        return self._prev_cache[key]


def _hours(ts: pd.Timestamp) -> float:
    """Hours after midnight."""
    return ts.hour + ts.minute / 60.0 + ts.second / 3600.0


class GeoSimulation:
    """One simulation on the twin: start -> commands -> run_for -> query -> finish, as the VIAVI SDK."""

    def __init__(self, sim_id: str, twin: Twin, ts: pd.Timestamp | None, ratio: float,
                 multipliers: dict[int, float] | None = None) -> None:
        """A fresh simulation at this time and traffic level, every cell awake."""
        self._id = sim_id
        self._twin = twin
        self._ts = ts
        self._ratio = ratio
        self._mult = dict(multipliers or {})
        self._sleeping: set[str] = set()
        self._caps: dict[str, float] = {}
        self._result: network.Result | None = None
        self._t = 0
        self._baseline: tuple[set[str], dict[str, float]] | None = None   # frozen at the first new action

    def start(self) -> None:
        """SDK-style log lines only."""
        log.info("Started simulation '%s'", self._id)

    def finish(self) -> None:
        """SDK-style log line only."""
        log.info("Simulation %s finished.", self._id)

    def command(self, cmd: str, cell: str, reason: str = "", capacity: float | None = None) -> None:
        """turn_off / turn_on an N1 cell, or set_capacity (the share of the carrier it keeps). The commands
        before the first one with another reason than REPLAY_REASON are the state of the previous step."""
        if reason != REPLAY_REASON and self._baseline is None:
            self._baseline = (set(self._sleeping), dict(self._caps))
        if cmd == "turn_off":
            self._sleeping.add(cell)
        elif cmd == "turn_on":
            self._sleeping.discard(cell)
        elif cmd == "set_capacity":
            if capacity is None or capacity >= 1.0:
                self._caps.pop(cell, None)
            else:
                self._caps[cell] = float(capacity)
        self._result = None

    def run_for(self, duration: str) -> None:
        """Advance the clock by "<n>s" and evaluate the network in its state at the end."""
        self._t += int(duration.rstrip("s"))
        ts = None if self._ts is None else pd.Timestamp(self._ts) + pd.Timedelta(seconds=self._t)
        base = self._baseline or (set(self._sleeping), dict(self._caps))
        self._result = self._twin.evaluate(ts, self._ratio, set(self._sleeping), self._caps, self._mult, base)

    def _evaluated(self) -> network.Result:
        """The result of the last run_for (evaluating now if there was none since the last command)."""
        if self._result is None:
            self.run_for("0s")
        return self._result

    def query(self, table: str, start: int = 0, stop: int = 10) -> pd.DataFrame:
        """UEReports or CellReports of the last evaluation; another table gives an empty frame."""
        res = self._evaluated()
        if table == "UEReports":
            return res.ue.copy()
        if table == "CellReports":
            return res.cell.copy()
        return pd.DataFrame()

    def extra_kpis(self) -> dict:
        """The twin's summary for the step record (kpis["extra"]["geo"]), with the data users the dashboard
        draws: position (m), CQI, throughput and whether they have service, as parallel lists."""
        res = self._evaluated()
        ue = res.ue
        day = people.day_for(self._twin.world, self._twin.day_key(self._ts))
        return {"geo": dict(res.summary, se_scale=round(self._twin.se_scale, 3), day=day.key, daytype=day.daytype,
                            day_level=day.level, events=[e["name"] for e in day.events], ues={
            "x": ue["Geo.X"].round().astype(int).tolist(),
            "y": ue["Geo.Y"].round().astype(int).tolist(),
            "cqi": ue["Geo.CQI"].astype(int).tolist(),
            "tp": ue["DRB.UEThpDl"].round(1).tolist(),
            "served": ue["Geo.Served"].astype(int).tolist(),
            "indoor": ue["Geo.Indoor"].astype(int).tolist(),
            "place": ue["Geo.Place"].astype(int).tolist() if "Geo.Place" in ue else [],
        }, places=list(people.PLACES))}
