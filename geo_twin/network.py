"""One evaluation of the geo twin: who is connected, which cell serves them, what they get.

Role in the twin: GeoSimulation (geo_twin/twin.py) calls evaluate() with the time, the traffic level, the
sleeping cells and the capacity levers, and gets back the VIAVI-shaped UEReports and CellReports the harness
reads (experiments/common._compute_kpis), plus Geo.* columns the harness does not need yet.

Steps:
  1. connected_users: the people present at t (geo_twin/people.py), of whom some are active data users
     (the network total follows the traffic level: 200 x ratio, as in the VIAVI scenario), voice users or
     light users; a local schedule (a stadium sector) adds or removes users in its sector.
  2. select: each user's received power from every cell (coverage maps + building or car loss per band);
     N1 if its best awake N1 cell is at or above the A4 threshold, else its best N12 cell, else its best
     N1 above that layer's minimum, else no service. A phone without the 700 MHz band cannot use N12.
     A user that was connected at the previous step (prev, plan step 2) keeps its cell while it is awake
     and within the handover offset of the best (A3 offset + hysteresis), and stays on N1 down to the A2
     threshold: connected-mode mobility with hysteresis instead of a fresh choice every step.
  3. link + scheduler, iterated to a fixed point: SINR against same-band cells weighted by their load,
     a fast-fading draw, CQI, spectral efficiency, rank; per cell a proportional-fair share (small users
     first, then equal time for data users, none above its 8 Mbit/s target); load = time used.
  4. tables: one UEReports row per served data user, as a network measures them; a data user a sleep
     left without service (its strongest usable cell is asleep) adds a row with 0 Mbit/s on that cell,
     so the harm shows in the sector that caused it; a user with no coverage anyway has no row. One
     CellReports row per cell; Geo.Uncovered counts the users without service by the cell they would use.
  5. mobility counters against the previous snapshot (prev): a user connected at both on another cell
     now made a handover (Geo.HoOut on the old cell, Geo.HoIn on the new; forced when the old cell is
     asleep); one that arrives below ho_fail_sinr_db failed it (Geo.HoFail); one with service then and
     none now lost the link (Geo.Rlf, on its old cell).

report() is what the harness sees for a 15-minute step (plan step 3b): evaluate() at several snapshots
(world.yaml radio.report_samples, 5 minutes apart), each against the one before, merged as a network's
counters over a reporting period: the gauges (PRB load, users, CQI) are the mean over the snapshots, the
event counters (handovers, link failures) their sum, and a user's throughput its mean over the snapshots
it was active in, as DRB.UEThpDl is. One snapshot reported as 15 minutes would make a cell's PRB load jump
with the handful of data users it has at one instant.

Layout: Users and Result -> connected_users (+ local schedules) -> losses, scheduler -> evaluate ->
report and merge -> hysteresis.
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
    serving: dict = field(default_factory=dict)     # {user id: cell index} of the users with service


def minute_of(t_h: float) -> int:
    """The minute of the day (the slot that seeds activity and fading draws)."""
    return int(round(t_h * 60.0)) % (24 * 60)


def connected_users(world: World, maps: RadioMaps, day: Day, t_h: float, ratio: float,
                    multipliers: dict[int, float] | None = None) -> Users:
    """Who is connected at t_h: active data users (200 x ratio x the day's level on average, plus the users of
    an event), voice and light users. Called once per snapshot by Twin.evaluate, the calibration bench and
    build_data; the result goes to evaluate."""
    st = day.at(t_h)
    svc = world.services
    slot = minute_of(t_h)
    rng = day_rng(world, day.key, 2, slot)
    u_voice, u_light = rng.random(day.n), rng.random(day.n)
    prop = svc.get("propensity", {})
    busy, mark = day.sessions(t_h)
    w = np.array([prop.get(p, 1.0) for p in PLACES])[st.place] * (st.present & busy)
    target = svc["data"]["active_at_ratio_1"] * ratio * day.level
    # a busy person is an active data user when its session's mark is under q x its propensity there, q set so
    # that the expected count is the level's target: a session stays active from step to step at one level
    q = target / max(w.sum(), 1e-9)
    for _ in range(3):                                  # people at 1 hold more than their share: spread the rest
        p_data = np.minimum(1.0, q * w)
        short = target - p_data.sum()
        free = w[(q * w < 1.0) & (w > 0)].sum()
        if short <= 1e-6 or free <= 0:
            break
        q += short / free
    data = st.present & busy & (mark < np.minimum(1.0, q * w))
    if day.events:                                      # a crowd at an event: its users come on top (plan step 4)
        data |= day.event_users(t_h, st.place, st.present)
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
             caps: dict[str, float] | None = None, se_scale: float | None = None, day_key: str = "",
             prev: dict[int, int] | None = None) -> Result:
    """Serve these users with these cells asleep and these capacity shares; the VIAVI-shaped tables.
    One snapshot: report() calls it per snapshot, build_data.load_shift and the tests call it directly.
    prev: {user id: cell index} at the previous step (the state the network was in), for hysteresis and the
    handover and link-failure counters; None for a fresh choice and no counters."""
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
    before = np.array([(prev or {}).get(int(i), -1) for i in users.pid], dtype=int)
    if prev:
        serve = _hysteresis(sel, is_n1, usable, rsrp, before, serve, b1, rs1, rs12)

    # link: SINR against same-band cells weighted by load, to a fixed point with the scheduler
    s_mw = 10.0 ** ((maps.power_dbm[None, :] + gain) / 10.0)
    noise_mw = 10.0 ** (maps.noise_dbm / 10.0)
    ff = day_rng(world, day_key, 4, minute_of(t_h)).normal(0.0, rad["fast_fading_sigma_db"], max(n_u, 1))[:n_u]
    ff = ff * np.where(users.in_car, 1.5, 1.0)          # a moving user's channel changes more between reports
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

    # mobility counters against the previous step
    n_c = len(cells)
    ho_out, ho_in, ho_fail, rlf = (np.zeros(n_c, dtype=int) for _ in range(4))
    was = before >= 0
    moved = was & ok & (srv != before)
    lost_link = was & ~ok
    failed = moved & (sinr < sel.get("ho_fail_sinr_db", -3.0))
    np.add.at(ho_out, before[moved], 1)
    np.add.at(ho_in, srv[moved], 1)
    np.add.at(ho_fail, before[failed], 1)
    np.add.at(rlf, before[lost_link], 1)
    forced = moved & ~awake[np.maximum(before, 0)]
    # where users went (the dashboard's Traffic view): "old cell>new cell" -> [handovers, of which forced by a
    # sleep]; "old cell>-" counts the users who lost the link
    flows: dict[str, list[int]] = {}
    for a, b, f in zip(before[moved], srv[moved], forced[moved]):
        e = flows.setdefault(f"{names[a]}>{names[b]}", [0, 0])
        e[0] += 1
        e[1] += int(f)
    for a in before[lost_link]:
        flows.setdefault(f"{names[a]}>-", [0, 0])[0] += 1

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
            "Geo.VoiceUes": float((mine & (users.service == VOICE)).sum()),
            "Geo.No700Share": round(float((~users.has_700[mine]).mean()), 3) if mine.any() else np.nan,
            "Geo.CqiMean": round(float(cq.mean()), 2) if len(cq) else np.nan,
            "Geo.CqiLowShare": round(float((cq <= 6).mean()), 3) if len(cq) else np.nan,
            "Geo.SinrMean": round(float(sinr[mine].mean()), 2) if mine.any() else np.nan,
            "Geo.Uncovered": float(lost.sum()),
            "Geo.HoOut": int(ho_out[c]),
            "Geo.HoIn": int(ho_in[c]),
            "Geo.HoFail": int(ho_fail[c]),
            "Geo.Rlf": int(rlf[c]),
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
        "Geo.Place": users.place[data_idx].astype(int),
    })
    served = ok.sum()
    summary = {
        "present": users.present,
        "connected": int(n_u),
        "data_users": int((users.service == DATA).sum()),
        "unserved": int(n_u - served),
        "stranded": int(stranded.sum()),
        "handovers": int(moved.sum()),
        "forced_handovers": int(forced.sum()),
        "ho_failures": int(failed.sum()),
        "rlf": int(lost_link.sum()),
        "in_vehicle": int(users.in_car.sum()),
        "on_n1": round(float((ok & is_n1[srv]).sum() / max(served, 1)), 3),
        "cqi_mean": round(float(cqi[ok].mean()), 2) if served else None,
        "cqi_low_share": round(float((cqi[ok] <= 6).mean()), 3) if served else None,
        # data users by the kind of place they are at (people.PLACES), and where users moved (see flows)
        "place_users": {PLACES[i]: int(v) for i, v in
                        enumerate(np.bincount(users.place[users.service == DATA], minlength=len(PLACES)))},
        "flows": flows,
    }
    serving = {int(pid): int(c) for pid, c in zip(users.pid[ok], srv[ok])}
    return Result(ue=ue, cell=pd.DataFrame(cell_rows), summary=summary, serving=serving)


GAUGES = ("RRU.PrbTotDl", "RRC.ConnMean", "RRU.PrbTotUl", "DRB.MeanActiveUeDl", "Geo.CqiMean", "Geo.CqiLowShare",
          "Geo.SinrMean", "Geo.Uncovered", "Geo.VoiceUes", "Geo.No700Share")
EVENTS = ("Geo.HoOut", "Geo.HoIn", "Geo.HoFail", "Geo.Rlf")
SUMMARY_EVENTS = ("handovers", "forced_handovers", "ho_failures", "rlf")
SUMMARY_FLOWS = ("flows",)          # dicts of event counts: summed over the snapshots, key by key


def report(world: World, maps: RadioMaps, samples: list[tuple[float, Users]], sleeping: set[str],
           caps: dict[str, float] | None = None, se_scale: float | None = None, day_key: str = "",
           prev: dict[int, int] | None = None) -> Result:
    """The reports of one period: evaluate() at each (t_h, users) snapshot in order, each with the serving
    cells of the one before (the first with prev), merged (see the module docstring). This is what the harness
    reads as a step (through Twin.evaluate and GeoSimulation.query), and what the calibration fits."""
    results = []
    for t_h, users in samples:
        res = evaluate(world, maps, users, t_h, sleeping, caps, se_scale, day_key, prev)
        results.append(res)
        prev = res.serving
    return merge(results)


def merge(results: list[Result]) -> Result:
    """Snapshots of one period as one report: gauges averaged, events summed, users averaged over the
    snapshots they were active in (their last position, cell and service; their mean CQI and SINR)."""
    if len(results) == 1:
        return results[0]
    cells = pd.concat([r.cell for r in results])
    agg = {c: "mean" for c in GAUGES if c in cells.columns}
    agg.update({c: "sum" for c in EVENTS if c in cells.columns})
    agg["Viavi.isEnergySaving"] = "last"
    cell = cells.groupby("Viavi.Cell.Name", sort=False).agg(agg).reset_index()
    for c in GAUGES:
        if c in cell.columns:
            cell[c] = cell[c].round(3 if c == "Geo.CqiLowShare" else 2)
    cell = cell[results[-1].cell.columns]
    ues = pd.concat([r.ue for r in results])
    if len(ues):
        last = ues.groupby("Geo.UeId", sort=False).last()
        mean = ues.groupby("Geo.UeId", sort=False)[["DRB.UEThpDl", "Geo.SINR", "Geo.RSRP"]].mean()
        cqi = ues.groupby("Geo.UeId", sort=False)["Geo.CQI"].mean().round().astype(int)
        last[["DRB.UEThpDl", "Geo.SINR", "Geo.RSRP"]] = mean.round({"DRB.UEThpDl": 4, "Geo.SINR": 2, "Geo.RSRP": 1})
        last["Geo.CQI"] = cqi
        ue = last.reset_index()[results[-1].ue.columns]
    else:
        ue = results[-1].ue
    summary = {}
    for k, v in results[-1].summary.items():
        vals = [r.summary.get(k) for r in results]
        if k in SUMMARY_EVENTS:
            summary[k] = int(sum(vals))
        elif k in SUMMARY_FLOWS:
            tot: dict[str, list[int]] = {}
            for d in vals:
                for key, cnt in (d or {}).items():
                    e = tot.setdefault(key, [0, 0])
                    e[0] += cnt[0]
                    e[1] += cnt[1]
            summary[k] = tot
        elif all(isinstance(x, dict) for x in vals):          # gauges by key (place_users): the mean
            keys = dict.fromkeys(kk for d in vals for kk in d)
            summary[k] = {kk: round(float(np.mean([d.get(kk, 0) for d in vals])), 1) for kk in keys}
        elif all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in vals):
            m = float(np.mean(vals))
            summary[k] = round(m, 3) if isinstance(v, float) else int(round(m))
        else:
            summary[k] = v
    summary["samples"] = len(results)
    return Result(ue=ue, cell=cell, summary=summary, serving=results[-1].serving)


def _hysteresis(sel: dict, is_n1: np.ndarray, usable: np.ndarray, rsrp: np.ndarray, before: np.ndarray,
                fresh: np.ndarray, b1: np.ndarray, rs1: np.ndarray, rs12: np.ndarray) -> np.ndarray:
    """The serving cell of users who had one at the previous step: keep it while it is awake, usable and
    within A3 offset + hysteresis of the best cell of its layer (on N1: down to the A2 threshold; on N12:
    until the best N1 reaches A4); a better N1 cell by more than the offset takes an N1 user over.
    Users without a previous cell, or whose cell cannot keep them, get the fresh choice."""
    rows = np.arange(len(before))
    has = (before >= 0) & usable[rows, np.maximum(before, 0)]
    p = np.maximum(before, 0)
    p_rsrp = rsrp[rows, p]
    margin = sel["a3_offset_db"] + sel["hysteresis_db"]
    on_n1 = has & is_n1[p] & (p_rsrp >= sel["n1_leave_rsrp_dbm"])
    keep_n1 = on_n1 & (p_rsrp >= rs1 - margin)
    to_n1 = on_n1 & ~keep_n1                                   # a stronger N1 neighbour by more than the offset
    keep_n12 = (has & ~is_n1[p] & (rs1 < sel["n1_enter_rsrp_dbm"]) & (p_rsrp >= rs12 - margin)
                & (p_rsrp >= sel["min_rsrp_dbm"]["N12"]))
    return np.where(keep_n1 | keep_n12, before, np.where(to_n1, b1, fresh))
