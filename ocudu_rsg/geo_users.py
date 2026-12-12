"""Users per oCUDU cell, and their channel, from the geo twin (plan step 5; OCUDU_USERS=geo).

Role in the harness: oCUDU test mode has no mobility, so traffic.users_per_cell emulates where a sleeping
cell's users go with the topology's fixed `neighbours:` shares and spreads users by fixed sector weights.
With OCUDU_USERS=geo the oCUDU sites stand for sites of the geo twin (topology.yaml `geo_sites`, default
S1 = gNB01 and S2 = gNB04, two adjacent sites): the twin is evaluated at the step's time with the sleeping
oCUDU cells asleep, and each oCUDU cell serves what its twin cell serves. So the users move as the twin's
people do (their places, the time of day, the day's events), and a sleeping cell's users go where their
signal takes them: a twin neighbour on one of the two sites, the sector's N12 cell, or a site outside the
lab (the users then leave the oCUDU network, as they would leave a two-site cluster).

Scale: the twin's 200 x ratio active data users are spread over its 21 sectors, oCUDU's
users_per_sector x ratio over each of its sectors; a twin cell's active users times
users_per_sector x n_twin_sectors / 200 is the oCUDU cell's users.

The channel (csi): per oCUDU cell, the CQI and rank of the twin's users on its twin cell, one per active
test UE (evenly spaced quantiles of the cell's users). du_traffic_command sends it as per-test-UE cqi / ri
when OCUDU_SEND_CSI=1, for a DU patch that applies them in test mode (docs/DATA_LAYER_PLAN.md step 5; the
DU side is not built here, and the patched DU of today would not know the fields). It is always logged.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from ocudu_rsg.topology import Topology

DEFAULT_SITES = {"S1": "gNB01", "S2": "gNB04"}


class GeoUsers:
    """The geo twin behind an oCUDU topology: users and CSI per oCUDU cell at a time."""

    def __init__(self, topo: Topology, twin=None, sites: dict[str, str] | None = None) -> None:
        """Map the topology's sites onto the twin's (topology.yaml geo_sites, else DEFAULT_SITES)."""
        if twin is None:
            from geo_twin.twin import Twin
            twin = Twin()
        self.topo, self.twin = topo, twin
        self.sites = dict(sites or getattr(topo, "geo_sites", None) or DEFAULT_SITES)
        names = {c.name for c in twin.world.cells}
        self.to_twin = {}
        for c in topo.cells:
            site, layer, sector = c.name.split("/")
            if site not in self.sites:
                raise ValueError(f"oCUDU site {site} has no geo twin site (topology.yaml geo_sites)")
            name = f"{self.sites[site]}/{layer}/{sector}"
            if name not in names:
                raise ValueError(f"{c.name} -> {name}: no such cell in the geo twin")
            self.to_twin[c.name] = name
        svc = twin.world.services["data"]
        self.scale = topo.users_per_sector * len(twin.world.n1) / float(svc["active_at_ratio_1"])
        self.last_csi: dict[str, list[tuple[int, int]]] = {}

    def users(self, ts, ratio: float, sleeping: set[str],
              sector_mult: dict[int, float] | None = None) -> dict[str, float]:
        """{oCUDU cell: users} at time ts and this level with these oCUDU N1 cells asleep; the CSI of the
        same evaluation is kept in last_csi. Called by Scenario.users for every live measurement and every
        Sim 1 prediction, so the DU traffic and the capacity twin see the same users."""
        twin_sleep = {self.to_twin[n] for n in sleeping}
        twin_sector = {c.sector_idx: next(t.sector_idx for t in self.twin.world.cells if t.name == self.to_twin[c.name])
                       for c in self.topo.n1}
        mult = {twin_sector[s]: m for s, m in (sector_mult or {}).items() if s in twin_sector}
        res = self.twin.evaluate(None if ts is None else pd.Timestamp(ts), ratio, twin_sleep, None, mult or None)
        cell = res.cell.set_index("Viavi.Cell.Name")
        out = {c.name: round(float(cell.loc[self.to_twin[c.name], "DRB.MeanActiveUeDl"]) * self.scale, 2)
               for c in self.topo.cells}
        for n in sleeping:
            out[n] = 0.0
        self.last_csi = self._csi(res.ue, out)
        return out

    def _csi(self, ue: pd.DataFrame, users: dict[str, float]) -> dict[str, list[tuple[int, int]]]:
        """{oCUDU cell: [(cqi, rank)] per active test UE}: evenly spaced quantiles of the twin cell's served
        users, best first."""
        out = {}
        served = ue[ue["Geo.Served"] == 1]
        by_cell = {k: g for k, g in served.groupby("Viavi.Cell.Name")}
        t = self.topo.test_ues_per_cell
        for c in self.topo.cells:
            u = users.get(c.name, 0.0)
            n = min(t, math.ceil(u)) if u > 0 else 0
            g = by_cell.get(self.to_twin[c.name])
            if not n or g is None or not len(g):
                continue
            g = g.sort_values("Geo.CQI", ascending=False)
            pick = np.linspace(0, len(g) - 1, n).round().astype(int)
            out[c.name] = [(int(g["Geo.CQI"].iloc[i]), int(max(1, g["Geo.Rank"].iloc[i]))) for i in pick]
        return out
