"""The oCUDU test network as the harness sees it.

Role in the harness: maps the harness's names ("<site>/<layer>/<sector>",
the form experiments/common._compute_kpis parses) to what oCUDU knows: the
PCI in the DU's metrics, the NR CGI the CU-CP's cell_lock takes, and the
test-UE slots the DU's test_mode_traffic_set addresses. Also holds the
emulated-reselection rule (where a sleeping N1 cell's users go), used by
traffic.py to drive the DU and by build_data.py to write the matching
load_shift_matrix.csv for the interference tool.

Read from ocudu_rsg/topology.yaml, or the file in OCUDU_TOPOLOGY.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).parent / "topology.yaml"


@dataclass(frozen=True)
class Cell:
    """One oCUDU cell: harness name, layer, PCI and NR cell identity."""
    name: str          # "S1/N1/C1"
    layer: str         # "N1" or "N12"
    sector_idx: int    # index of its sector = the harness cell_id of the sector's N1 cell
    pci: int
    nci: int
    du_index: int      # position in the DU's cells list (PCI order); selects its test-UE slots


@dataclass
class Topology:
    """The oCUDU network as the harness sees it (topology.yaml): PLMN, test-UE slots per cell, the N1 and N12
    layers with their capacities, the users per sector and their split, neighbour weights, the cells, and the
    uplink model.
    """
    plmn: str
    test_ues_per_cell: int
    layers: dict
    users_per_sector: float
    n1_share: float
    user_rate_mbps: float
    sector_weights: list[float]
    neighbours: dict[int, dict[int, float]]
    cells: list[Cell] = field(default_factory=list)
    # uplink, modelled (plan step 4): the DU's test UEs send a fixed uplink, so
    # the harness computes UL PRB from the users a cell serves
    user_ul_rate_mbps: float = 0.0
    sector_ul_factors: list[float] = field(default_factory=list)
    # OCUDU_USERS=geo (ocudu_rsg/geo_users.py): which geo twin site each oCUDU site stands for
    geo_sites: dict[str, str] = field(default_factory=dict)

    def ul_prb(self, cell: Cell, users: float) -> float:
        """Modelled uplink PRB % of a cell serving these users (0 without ul_capacity_mbps)."""
        cap = float(self.layers[cell.layer].get("ul_capacity_mbps") or 0.0)
        f = self.sector_ul_factors[cell.sector_idx] if self.sector_ul_factors else 1.0
        if cap <= 0 or users <= 0:
            return 0.0
        return round(min(100.0, 100.0 * users * self.user_ul_rate_mbps * f / cap), 1)

    @property
    def n1(self) -> list[Cell]:
        """Sleepable capacity cells, in cell_id order."""
        return [c for c in self.cells if c.layer == "N1"]

    @property
    def n12(self) -> list[Cell]:
        """Coverage cells, in sector order."""
        return [c for c in self.cells if c.layer == "N12"]

    def by_name(self, name: str) -> Cell:
        """The cell with this name ("S1/N1/C2")."""
        return next(c for c in self.cells if c.name == name)

    def by_pci(self, pci: int) -> Cell | None:
        """The cell with this PCI, or None (a report from a cell the topology does not know)."""
        return next((c for c in self.cells if c.pci == pci), None)

    def cgi(self, cell: Cell) -> dict:
        """The {"plmn", "nci"} object the CU-CP's cell_* remote commands take."""
        return {"plmn": self.plmn, "nci": cell.nci}

    def shift(self, sector_idx: int) -> dict[tuple[str, int], float]:
        """Where the users of a sleeping N1 cell go: {(layer, sector): fraction}.
        Listed N1 neighbours first, the rest to the own sector's N12 cell."""
        out = {("N1", int(k)): float(v) for k, v in self.neighbours.get(sector_idx, {}).items()}
        out[("N12", sector_idx)] = max(0.0, 1.0 - sum(out.values()))
        return out


def load(path: str | Path | None = None) -> Topology:
    """Read topology.yaml (or OCUDU_TOPOLOGY) into a Topology."""
    p = Path(path or os.getenv("OCUDU_TOPOLOGY") or DEFAULT_PATH)
    raw = yaml.safe_load(p.read_text())
    shift_bits = 36 - int(raw["gnb_id_bits"])
    gnb = int(raw["gnb_id"]) << shift_bits

    entries = []
    for i, s in enumerate(raw["sectors"]):
        for layer, key in (("N1", "n1"), ("N12", "n12")):
            c = s[key]
            entries.append((f"{s['site']}/{layer}/{s['sector']}", layer, i, int(c["pci"]),
                            gnb | int(c["sector_id"])))
    order = {pci: k for k, pci in enumerate(sorted(e[3] for e in entries))}
    cells = [Cell(n, layer, i, pci, nci, order[pci]) for n, layer, i, pci, nci in entries]

    n_sec = len(raw["sectors"])
    weights = list(raw.get("sector_weights") or [1.0] * n_sec)
    if len(weights) != n_sec:
        raise ValueError(f"sector_weights has {len(weights)} entries for {n_sec} sectors")
    return Topology(
        plmn=str(raw["plmn"]),
        test_ues_per_cell=int(raw["test_ues_per_cell"]),
        layers=raw["layers"],
        users_per_sector=float(raw["users_per_sector"]),
        n1_share=float(raw["n1_share"]),
        user_rate_mbps=float(raw["user_rate_mbps"]),
        sector_weights=weights,
        user_ul_rate_mbps=float(raw.get("user_ul_rate_mbps", 0.0)),
        sector_ul_factors=[float(x) for x in raw.get("sector_ul_factors") or [1.0] * n_sec],
        neighbours={int(k): {int(a): float(b) for a, b in v.items()}
                    for k, v in (raw.get("neighbours") or {}).items()},
        cells=cells,
        geo_sites={str(k): str(v) for k, v in (raw.get("geo_sites") or {}).items()},
    )
