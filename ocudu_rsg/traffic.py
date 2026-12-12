"""Offered load per cell, and the DU test-mode command that produces it.

Role in the harness: oCUDU test mode has no mobility. Its test UEs stay in
the cell they attached to, so when the harness puts an N1 cell to sleep
nothing would move its users. This module does the move: it computes how
many users each cell serves for a traffic ratio (the 24 h schedule) and a
set of sleeping N1 cells, then turns that into one test_mode_traffic_set
command (active test UEs per cell, DL Mbit/s per test UE) for the patched DU
(MWC27 scripts/tmexp/ocudu_test_mode_traffic.patch). The scheduler, PRB use
and throughput that result are real; only the reselection is emulated.

Users -> test UEs: a cell with u users activates min(test_ues, ceil(u)) test
UEs, each standing for u / active users and offered that many times the
per-user rate. Per-user throughput is then the cell's measured DL rate / u.
"""
from __future__ import annotations

import math

from ocudu_rsg.topology import Topology


def users_per_cell(topo: Topology, ratio: float, sleeping: set[str],
                   sector_mult: dict[int, float] | None = None) -> dict[str, float]:
    """Users each cell serves at this traffic ratio with these N1 cells asleep.

    sector_mult: {sector index: its load / the network's} for the sectors of a
    local schedule (tools/traffic_profile.py, plan step 6).

    A sector's users split n1_share / (1 - n1_share) between its N1 and N12
    cell. A sleeping N1 cell's users follow topology.shift(): to the listed N1
    neighbours if they are awake, the rest (and the share of a sleeping
    neighbour) to the sector's own N12 cell.
    """
    mean_w = sum(topo.sector_weights) / len(topo.sector_weights)
    out = {c.name: 0.0 for c in topo.cells}
    n1 = {c.sector_idx: c for c in topo.n1}
    n12 = {c.sector_idx: c for c in topo.n12}
    for s, w in enumerate(topo.sector_weights):
        users = topo.users_per_sector * (w / mean_w) * ratio * (sector_mult or {}).get(s, 1.0)
        out[n12[s].name] += users * (1 - topo.n1_share)
        cap_users = users * topo.n1_share
        if n1[s].name not in sleeping:
            out[n1[s].name] += cap_users
            continue
        for (layer, k), frac in topo.shift(s).items():
            target = n1[k] if layer == "N1" and n1[k].name not in sleeping else n12[s]
            out[target.name] += cap_users * frac
    return out


def du_traffic_command(topo: Topology, users: dict[str, float], locked: set[str],
                       csi: dict[str, list[tuple[int, int]]] | None = None) -> dict:
    """The DU's test_mode_traffic_set command for these users per cell.

    active_ues is per DU cell (PCI order); dl_mbps is per test-UE offset
    (cell c owns offsets c*T .. (c+1)*T - 1). Locked cells get no traffic.
    UL is a small constant (the harness only scores DL).

    csi: {cell: [(cqi, rank)] per active test UE} (ocudu_rsg/geo_users.py): adds per-offset "cqi" and "ri"
    lists (0 for an inactive slot) for a DU patch that applies them in test mode; None leaves them out.
    """
    t = topo.test_ues_per_cell
    by_du = sorted(topo.cells, key=lambda c: c.du_index)
    active, dl, cqi, ri = [], [], [], []
    for c in by_du:
        u = 0.0 if c.name in locked else users.get(c.name, 0.0)
        n = min(t, math.ceil(u)) if u > 0 else 0
        active.append(n)
        rate = round(u * topo.user_rate_mbps / n, 3) if n else 0.0
        dl += [rate] * n + [0.0] * (t - n)
        if csi is not None:
            mine = list((csi.get(c.name) or [])[:n])
            mine += [mine[-1] if mine else (15, 2)] * (n - len(mine))     # no twin users: the config's CSI
            cqi += [q for q, _ in mine] + [0] * (t - n)
            ri += [r for _, r in mine] + [0] * (t - n)
    out = {"cmd": "test_mode_traffic_set", "active_ues": active, "dl_mbps": dl, "ul_mbps": 0.5}
    if csi is not None:
        out.update(cqi=cqi, ri=ri)
    return out
