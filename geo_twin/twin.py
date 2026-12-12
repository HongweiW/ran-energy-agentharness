"""The geo twin as a simulator: Twin (the world, its maps, its days, its calibration) and GeoSimulation.

Role in the harness: mock_rsg.Scenario hands out a GeoSimulation instead of its own MockSimulation when
MOCK_RSG_MODEL=geo. GeoSimulation has the call surface experiments/common.make_sim_fns uses (start /
command / run_for / query / finish / extra_kpis), like the VIAVI SDK, so every runner works unchanged.
Like VIAVI, each simulation starts with every cell awake and the caller replays the sleeping set; the
people, their activity and the fading at a given time are the same in every simulation of that time,
so Sim 1 and Sim 2 of a step differ only by the actions.

The scenario tells the twin the step's virtual time (set_clock, called by make_sim_fns); the traffic
level comes from the scenario's UE count, as on the mock.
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

    def __init__(self, world_path: str | None = None) -> None:
        """Load the world and its maps (computed once per process) and the calibration."""
        self.world = layout.load(world_path)
        self.maps = radio.maps_for(self.world)
        self.calibration = load_calibration(self.world)
        self.se_scale = float(self.calibration["se_scale"] if self.calibration else self.world.radio["se_scale"])

    def day_key(self, ts: pd.Timestamp | None) -> str:
        """Which day's people to use: one reference weekday (plan step 4 adds dated days)."""
        return "reference"

    def evaluate(self, ts: pd.Timestamp | None, ratio: float, sleeping: set[str],
                 caps: dict[str, float] | None = None, multipliers: dict[int, float] | None = None
                 ) -> network.Result:
        """The network at time ts, traffic level ratio, with these N1 cells asleep."""
        ts = pd.Timestamp(ts) if ts is not None else pd.Timestamp.now()
        t_h = ts.hour + ts.minute / 60.0 + ts.second / 3600.0
        day = people.day_for(self.world, self.day_key(ts))
        users = network.connected_users(self.world, self.maps, day, t_h, ratio, multipliers)
        return network.evaluate(self.world, self.maps, users, t_h, sleeping, caps, self.se_scale, day.key)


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

    def start(self) -> None:
        """SDK-style log lines only."""
        log.info("Started simulation '%s'", self._id)

    def finish(self) -> None:
        """SDK-style log line only."""
        log.info("Simulation %s finished.", self._id)

    def command(self, cmd: str, cell: str, reason: str = "", capacity: float | None = None) -> None:
        """turn_off / turn_on an N1 cell, or set_capacity (the share of the carrier it keeps)."""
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
        self._result = self._twin.evaluate(ts, self._ratio, set(self._sleeping), self._caps, self._mult)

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
        """The twin's summary for the step record (kpis["extra"]["geo"])."""
        return {"geo": dict(self._evaluated().summary, se_scale=round(self._twin.se_scale, 3))}
