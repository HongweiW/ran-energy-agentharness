"""One evaluation of the geo twin: who is connected, which cell serves them, what they get.

Role in the twin: GeoSimulation (geo_twin/sim.py) calls evaluate() with the time, the traffic level, the
sleeping cells and the capacity levers, and gets back the VIAVI-shaped UEReports and CellReports the harness
reads (experiments/common._compute_kpis), plus Geo.* columns the harness does not need yet.

Steps:
  1. connected_users: the people present at t (geo_twin/people.py), of whom some are active data users
     (the network total follows the traffic level: 200 x ratio, as in the VIAVI scenario), voice users or
     light users; a local schedule (a stadium sector) adds or removes users in its sector.
  2. select: each user's received power from every cell (coverage maps + building or car loss per band);
     N1 if its best awake N1 cell is at or above the A4 threshold, else its best N12 cell, else its best
     N1 above that layer's minimum, else no service. A phone without the 700 MHz band cannot use N12.
  3. link + scheduler, iterated to a fixed point: SINR against same-band cells weighted by their load,
     a fast-fading draw, CQI, spectral efficiency, rank; per cell a proportional-fair share (small users
     first, then equal time for data users, none above its 8 Mbit/s target); load = time used.
  4. tables: one UEReports row per served data user, as a network measures them; a data user a sleep
     left without service (its strongest usable cell is asleep) adds a row with 0 Mbit/s on that cell,
     so the harm shows in the sector that caused it; a user with no coverage anyway has no row. One
     CellReports row per cell; Geo.Uncovered counts the users without service by the cell they would use.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from geo_twin.layout import World
from geo_twin.people import PLACES, Day, day_rng
from geo_twin.radio import RadioMaps, THERMAL_DBM_HZ, cqi_of, o2i_loss, se_of

DATA, VOICE, LIGHT = 0, 1, 2
SERVICES = ("data", "voice", "light")
CAR_LOSS_DB = 9.0          # TR 38.901 7.4.3.2 car penetration loss, mean
FIXED_POINT_ROUNDS = 8


@dataclass
class Users:
    """The connected users of one evaluation (people, plus extra users of local schedules)."""
    pid: np.ndarray
    x: np.ndarray
    y: np.ndarray
    indoor: np.ndarray
    in_car: np.ndarray
    high_loss: np.ndarray
    depth: np.ndarray
    o2i_noise: np.ndarray
    rx: np.ndarray
    has_700: np.ndarray
    service: np.ndarray
    place: np.ndarray
    ul_mbps: np.ndarray
    present: int = 0                 # people present in the area (camped, connected or not)

    def __len__(self) -> int:
        """Number of connected users."""
        return len(self.pid)

    def take(self, idx: np.ndarray) -> "Users":
        """The users at these positions, as a new Users."""
        return Users(**{k: (v[idx] if isinstance(v, np.ndarray) else v) for k, v in self.__dict__.items()})

    @staticmethod
    def concat(parts: list["Users"], present: int) -> "Users":
        """Several groups of users as one."""
        keys = [k for k, v in parts[0].__dict__.items() if isinstance(v, np.ndarray)]
        return Users(**{k: np.concatenate([p.__dict__[k] for p in parts]) for k in keys}, present=present)


@dataclass
class Result:
    """What one evaluation returns: the two report tables and a summary for the run log."""
    ue: pd.DataFrame
    cell: pd.DataFrame
    summary: dict = field(default_factory=dict)


def minute_of(t_h: float) -> int:
    """The minute of the day (the slot that seeds activity and fading draws)."""
    return int(round(t_h * 60.0)) % (24 * 60)


def connected_users(world: World, maps: RadioMaps, day: Day, t_h: float, ratio: float,
                    multipliers: dict[int, float] | None = None) -> Users:
    """Who is connected at t_h: active data users (200 x ratio on average), voice and light users."""
    st = day.at(t_h)
    svc = world.services
    slot = minute_of(t_h)
    rng = day_rng(world, day.key, 2, slot)
    u_data, u_voice, u_light = rng.random(day.n), rng.random(day.n), rng.random(day.n)
    prop = svc.get("propensity", {})
    w = np.array([prop.get(p, 1.0) for p in PLACES])[st.place] * st.present
    target = svc["data"]["active_at_ratio_1"] * ratio
    p_data = np.minimum(1.0, target * w / max(w.sum(), 1e-9))
    data = st.present & (u_data < p_data)
    rest = st.present & ~data
    n_rest = max(int(rest.sum()), 1)
    voice = rest & (u_voice < svc["voice"]["per_data_user"] * target / n_rest)
    light = rest & ~voice & (u_light < svc["light"]["per_data_user"] * target / n_rest)
    idx = np.nonzero(data | voice | light)[0]
    service = np.where(data[idx], DATA, np.where(voice[idx], VOICE, LIGHT))
    users = Users(pid=idx, x=st.x[idx], y=st.y[idx], indoor=st.indoor[idx], in_car=st.in_car[idx],
                  high_loss=day.high_loss[idx], depth=day.depth[idx], o2i_noise=day.o2i_noise[idx],
                  rx=day.rx[idx], has_700=day.has_700[idx], service=service, place=st.place[idx],
                  ul_mbps=st.ul_mbps[idx], present=int(st.present.sum()))
    return _local_schedules(world, maps, day, users, slot, multipliers or {}) if multipliers else users


def _local_schedules(world: World, maps: RadioMaps, day: Day, users: Users, slot: int,
                     multipliers: dict[int, float]) -> Users:
    """Users of a local schedule (tools/traffic_profile.py, plan step 6): a sector whose load is m times the
    network's keeps m times its own users. Extra users are copies of the sector's users, moved a little
    (or, in an empty sector, people at random points of its area); m < 1 drops users of the sector."""
    iy, ix = maps.pixel(users.x, users.y)
    home = maps.best_n1_sector[iy, ix]
    keep = np.ones(len(users), dtype=bool)
    extra = []
    for sector, m in sorted(multipliers.items()):
        rng = day_rng(world, day.key, 3, slot, int(sector))
        mine = np.nonzero(home == sector)[0]
        if m < 1.0:
            keep[mine[rng.random(len(mine)) >= m]] = False
            continue
        if len(mine):
            n_new = int(round((m - 1.0) * len(mine)))
            src = users.take(rng.choice(mine, size=n_new))
        else:
            n_new = int(round((m - 1.0) * len(users) / max(1, len(world.n1))))
            px, py = maps.sector_pixels(int(sector))
            if not len(px) or not n_new:
                continue
            pick = rng.integers(0, len(px), n_new)
            src = users.take(rng.integers(0, len(users), n_new)) if len(users) else None
            if src is None:
                continue
            src.x, src.y = px[pick].astype(float), py[pick].astype(float)
        if not n_new:
            continue
        src.x = src.x + rng.normal(0.0, 20.0, n_new)
        src.y = src.y + rng.normal(0.0, 20.0, n_new)
        src.pid = day.n + 100_000 * (int(sector) + 1) + np.arange(n_new)
        extra.append(src)
    return Users.concat([users.take(np.nonzero(keep)[0]), *extra], present=users.present)


def _losses(world: World, maps: RadioMaps, users: Users) -> np.ndarray:
    """Building or car loss of each user towards each cell (dB): shape (users, cells)."""
    out = np.zeros((len(users), len(maps.band_of)))
    for band, spec in world.bands.items():
        cols = maps.band_of == band
        indoor = o2i_loss(spec["freq_ghz"], users.high_loss, users.depth) + users.o2i_noise
        loss = np.where(users.indoor, np.maximum(indoor, 0.0), np.where(users.in_car, CAR_LOSS_DB, 0.0))
        out[:, cols] = loss[:, None]
    return out


def _water_fill(need: np.ndarray, budget: float) -> np.ndarray:
    """Proportional fair with equal time: each user gets an equal share of budget, at most its need;
    what a user does not need goes to the others. Returns the time each user gets."""
    alloc = np.zeros(len(need))
    order = np.argsort(need)
    left, k = budget, len(need)
    for j, u in enumerate(order):
        share = left / (k - j)
        give = min(need[u], share)
        alloc[u] = give
        left -= give
    return alloc


def evaluate(world: World, maps: RadioMaps, users: Users, t_h: float, sleeping: set[str],
             caps: dict[str, float] | None = None, se_scale: float | None = None, day_key: str = "") -> Result:
    """Serve these users with these cells asleep and these capacity shares; the VIAVI-shaped tables."""
    caps = caps or {}
    rad, sel, svc = world.radio, world.selection, world.services
    se_scale = float(rad["se_scale"] if se_scale is None else se_scale)
    cells = world.cells
    names = [c.name for c in cells]
    is_n1 = maps.band_of == "N1"
    awake = np.array([c.band != "N1" or c.name not in sleeping for c in cells])
    share = np.array([1.0 if c.name in sleeping else min(1.0, caps.get(c.name, 1.0)) for c in cells])
    n_u = len(users)

    gain = maps.coupling(users.x, users.y) - _losses(world, maps, users)          # (users, cells) dB
    rsrp = maps.re_dbm[None, :] + gain
    can_use = np.where(is_n1[None, :], True, users.has_700[:, None])                # the device's bands
    usable = can_use & awake[None, :]
    neg = -np.inf
    r_n1 = np.where(usable & is_n1, rsrp, neg)
    r_n12 = np.where(usable & ~is_n1, rsrp, neg)
    b1, b12 = np.argmax(r_n1, axis=1), np.argmax(r_n12, axis=1)
    rows = np.arange(n_u)
    rs1, rs12 = r_n1[rows, b1], r_n12[rows, b12]
    min_rsrp = sel["min_rsrp_dbm"]
    serve = np.where(rs1 >= sel["n1_enter_rsrp_dbm"], b1,
                     np.where(rs12 >= min_rsrp["N12"], b12, np.where(rs1 >= min_rsrp["N1"], b1, -1)))
    # where a user with no service would go: its strongest usable cell, asleep or not
    home_cell = np.argmax(np.where(can_use, rsrp, neg), axis=1)

    # link: SINR against same-band cells weighted by load, to a fixed point with the scheduler
    s_mw = 10.0 ** ((maps.power_dbm[None, :] + gain) / 10.0)
    noise_mw = 10.0 ** (maps.noise_dbm / 10.0)
    ff = day_rng(world, day_key, 4, minute_of(t_h)).normal(0.0, rad["fast_fading_sigma_db"], max(n_u, 1))[:n_u]
    on = serve >= 0
    srv = np.where(on, serve, 0)
    band_cols = {b: maps.band_of == b for b in world.bands}
    srv_band = maps.band_of[srv]
    dl_mbps = np.where(users.service == DATA, svc["data"]["target_mbps"],
                       np.where(users.service == VOICE, svc["voice"]["dl_mbps"], svc["light"]["dl_mbps"]))
    tx_ports = np.array([world.bands[c.band].get("tx_ports", 1) for c in cells])
    carrier_hz = maps.n_prb * 12.0 * maps.scs_hz * share
    eta = np.where(awake, 0.5, 0.0)
    min_load = rad["min_load"]
    for _ in range(FIXED_POINT_ROUNDS):
        interf = np.zeros(n_u)
        for b, cols in band_cols.items():
            tot = s_mw[:, cols] @ eta[cols]
            interf = np.where(srv_band == b, tot, interf)
        interf = interf - s_mw[rows, srv] * eta[srv]
        sinr = 10.0 * np.log10(s_mw[rows, srv] / (np.maximum(interf, 0.0) + noise_mw[srv])) + ff
        cqi = np.where(on, cqi_of(sinr), 0)
        rank = np.where((users.rx >= 2) & (tx_ports[srv] >= 2) & (sinr >= rad["rank2_sinr_db"]), 2, 1)
        rate = (carrier_hz[srv] * rad["dl_share"] * se_of(cqi) * se_scale
                * np.where(rank == 2, rad["rank2_gain"], 1.0) / 1e6)                   # Mbit/s with the cell alone
        ok = on & (cqi > 0) & (rate > 0)
        alloc = np.zeros(n_u)
        load = np.zeros(len(cells))
        for c in np.unique(srv[ok]):
            mine = ok & (srv == c)
            small = mine & (users.service != DATA)
            need = np.zeros(n_u)
            need[mine] = dl_mbps[mine] / rate[mine]
            used = min(1.0, need[small].sum())
            alloc[small] = need[small] * (used / max(need[small].sum(), 1e-12))
            data = np.nonzero(mine & (users.service == DATA))[0]
            if len(data):
                alloc[data] = _water_fill(need[data], 1.0 - used)
            load[c] = alloc[mine].sum()
        eta = 0.5 * eta + 0.5 * np.where(awake, np.maximum(min_load, load), 0.0)
    tp = np.where(ok, alloc * rate, 0.0)

    # uplink: each user's rate with the whole uplink, from its SNR over 10 PRB (power-limited phones)
    ul_noise = THERMAL_DBM_HZ + 10.0 * np.log10(10 * 12 * maps.scs_hz[srv]) + rad["gnb_noise_figure_db"]
    ul_snr = rad["ue_power_dbm"] + gain[rows, srv] - ul_noise - rad["ul_margin_db"]
    ul_rate = carrier_hz[srv] * rad["ul_share"] * se_of(cqi_of(ul_snr)) * se_scale / 1e6
    ul_default = np.where(users.service == DATA, svc["data"]["ul_mbps"],
                          np.where(users.service == VOICE, svc["voice"]["ul_mbps"], svc["light"]["ul_mbps"]))
    ul_want = np.where((users.service == DATA) & ~np.isnan(users.ul_mbps), users.ul_mbps, ul_default)
    ul_need = np.where(ok & (ul_rate > 0), ul_want / np.maximum(ul_rate, 1e-9), 0.0)

    # tables
    cell_rows = []
    for c, name in enumerate(names):
        mine = ok & (srv == c)
        lost = ~ok & (np.where(on, srv, home_cell) == c)
        cq = cqi[mine]
        cell_rows.append({
            "Viavi.Cell.Name": name,
            "RRU.PrbTotDl": round(float(min(100.0, 100.0 * load[c])), 1) if awake[c] else 0.0,
            "Viavi.isEnergySaving": int(not awake[c]),
            "RRC.ConnMean": float(mine.sum()),
            "RRU.PrbTotUl": round(float(min(100.0, 100.0 * ul_need[mine].sum())), 1) if awake[c] else 0.0,
            "DRB.MeanActiveUeDl": float((mine & (users.service == DATA)).sum()),
            "Geo.CqiMean": round(float(cq.mean()), 2) if len(cq) else np.nan,
            "Geo.CqiLowShare": round(float((cq <= 6).mean()), 3) if len(cq) else np.nan,
            "Geo.SinrMean": round(float(sinr[mine].mean()), 2) if mine.any() else np.nan,
            "Geo.Uncovered": float(lost.sum()),
        })
    stranded = ~ok & ~awake[home_cell]              # no service because the cell it would use is asleep
    data_idx = np.nonzero((users.service == DATA) & (ok | stranded))[0]
    where = np.where(ok, srv, home_cell)
    ue = pd.DataFrame({
        "DRB.UEThpDl": np.round(tp[data_idx], 4),
        "Viavi.Cell.Name": [names[c] for c in where[data_idx]],
        "Geo.UeId": users.pid[data_idx],
        "Geo.X": np.round(users.x[data_idx], 1),
        "Geo.Y": np.round(users.y[data_idx], 1),
        "Geo.CQI": cqi[data_idx],
        "Geo.SINR": np.round(np.where(on, sinr, np.nan)[data_idx], 2),
        "Geo.RSRP": np.round(rsrp[rows, where][data_idx], 1),
        "Geo.Rank": np.where(ok, rank, 0)[data_idx],
        "Geo.Indoor": users.indoor[data_idx].astype(int),
        "Geo.Served": ok[data_idx].astype(int),
    })
    served = ok.sum()
    summary = {
        "present": users.present,
        "connected": int(n_u),
        "data_users": int((users.service == DATA).sum()),
        "unserved": int(n_u - served),
        "stranded": int(stranded.sum()),
        "on_n1": round(float((ok & is_n1[srv]).sum() / max(served, 1)), 3),
        "cqi_mean": round(float(cqi[ok].mean()), 2) if served else None,
        "cqi_low_share": round(float((cqi[ok] <= 6).mean()), 3) if served else None,
    }
    return Result(ue=ue, cell=pd.DataFrame(cell_rows), summary=summary)
