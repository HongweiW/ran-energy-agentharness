"""The geo twin's map: sites, cells, zones and roads from world.yaml.

Role in the twin: every other module reads the world through load(). Cell names are the harness's
"<site>/<band>/<sector>" (gNB01/N1/C1 ...), so the twin's tables drop into experiments/common._compute_kpis
unchanged; the N1 cells in sorted order are the harness's cell ids 0..20, as on the mock.

GEO_TWIN_WORLD=<path> loads another world file.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).with_name("world.yaml")


@dataclass(frozen=True)
class Cell:
    """One cell: its harness name, site position, layer and boresight."""
    name: str          # gNB01/N1/C1
    site: str
    sector: str
    band: str          # N1 or N12
    x: float
    y: float
    azimuth: float
    sector_idx: int    # the harness cell id of the sector's N1 cell (site-major, sector-minor)


@dataclass(frozen=True)
class Zone:
    """A place people go: a circle with a kind (residential, office, ...)."""
    name: str
    kind: str
    x: float
    y: float
    r: float
    indoor: float
    ul_mbps: float | None = None


@dataclass
class World:
    """Everything world.yaml says, with the cells built from sites x sectors x bands."""
    path: str
    seed: int
    grid: dict
    bands: dict
    antenna: dict
    radio: dict
    selection: dict
    zones: list[Zone]
    roads: list[dict]
    population: dict
    devices: list[dict]
    services: dict
    calendar: dict = field(default_factory=dict)
    cells: list[Cell] = field(default_factory=list)

    @property
    def n1(self) -> list[Cell]:
        """The sleepable capacity cells, in harness cell-id order."""
        return [c for c in self.cells if c.band == "N1"]

    @property
    def n12(self) -> list[Cell]:
        """The coverage cells, in sector order."""
        return [c for c in self.cells if c.band == "N12"]

    def index(self) -> dict[str, int]:
        """{cell name: its row in the cell arrays}."""
        return {c.name: i for i, c in enumerate(self.cells)}

    def zone(self, name: str) -> Zone:
        """The zone with this name."""
        return next(z for z in self.zones if z.name == name)

    def grid_axes(self):
        """(xs, ys): the pixel centres of the coverage grid along x and y."""
        import numpy as np
        g = self.grid
        xs = np.arange(g["x_min"], g["x_max"] + 1e-9, g["step_m"], dtype=float)
        ys = np.arange(g["y_min"], g["y_max"] + 1e-9, g["step_m"], dtype=float)
        return xs, ys

    def road_length(self, road: dict) -> float:
        """Length of a road polyline in metres."""
        pts = road["points"]
        return sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))


def load(path: str | Path | None = None) -> World:
    """Read world.yaml (or GEO_TWIN_WORLD, or path) into a World; cached per path."""
    p = Path(path or os.getenv("GEO_TWIN_WORLD") or DEFAULT_PATH).resolve()
    return _load(str(p))


@lru_cache(maxsize=4)
def _load(path: str) -> World:
    """The parsed world for one file path (load() resolves the path first, so the cache key is stable)."""
    raw = yaml.safe_load(Path(path).read_text())
    sites = raw["sites"]
    sectors = raw["sectors"]
    bands = raw["bands"]
    cells = []
    for s_i, site in enumerate(sites):
        for band in bands:                      # N1 first, then N12, as the mock lists them
            for c_i, sec in enumerate(sectors):
                cells.append(Cell(name=f"{site['name']}/{band}/{sec['name']}", site=site["name"],
                                  sector=sec["name"], band=band, x=float(site["x"]), y=float(site["y"]),
                                  azimuth=float(sec["azimuth"]), sector_idx=s_i * len(sectors) + c_i))
    zones = [Zone(name=z["name"], kind=z["kind"], x=float(z["x"]), y=float(z["y"]), r=float(z["r"]),
                  indoor=float(z.get("indoor", 0.8)),
                  ul_mbps=float(z["ul_mbps"]) if z.get("ul_mbps") is not None else None)
             for z in raw.get("zones", [])]
    shares = sum(d["share"] for d in raw["devices"])
    if abs(shares - 1.0) > 1e-6:
        raise ValueError(f"{path}: device shares add up to {shares}, not 1")
    kinds = raw["population"]["kinds"]
    if abs(sum(k["share"] for k in kinds.values()) - 1.0) > 1e-6:
        raise ValueError(f"{path}: population kind shares do not add up to 1")
    return World(path=path, seed=int(raw.get("seed", 0)), grid=raw["grid"], bands=bands, antenna=raw["antenna"],
                  radio=raw["radio"], selection=raw["selection"], zones=zones, roads=raw.get("roads", []),
                  calendar=raw.get("calendar") or {},
                  population=raw["population"], devices=raw["devices"], services=raw["services"], cells=cells)
