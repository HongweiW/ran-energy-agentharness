"""Data-layer plan step 1: the geo twin core (the geotwin package, ../geoTwin) as the harness runs it (geo_twin/, MOCK_RSG_MODEL=geo).

Role in the harness: the regression tests of the twin's physics and of its place behind the mock. They
hold that users get channels that differ by where they are, that a sleep moves users by signal and
removes interference, that the same time gives the same network, and that the twin plugs into the
harness's KPI path and stays near VIAVI's throughput.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from experiments.common import _compute_kpis
from geotwin import layout, network, people, radio
from geo_twin.twin import CALIBRATION_PATH, GeoSimulation, Twin, load_world
from mock_rsg import scenario as ms

DAY = pd.Timestamp("2026-12-11")
WORLD = load_world()
MAPS = radio.maps_for(WORLD)
REF = people.day_for(WORLD, "reference")


def at(h: float) -> pd.Timestamp:
    """A time on the reference day."""
    return DAY + pd.Timedelta(minutes=round(h * 60))


@pytest.fixture(scope="module")
def twin() -> Twin:
    """One twin for the module (its maps are cached per process)."""
    return Twin()


def _users_by_cell(res: network.Result) -> pd.Series:
    """Served data users per serving cell."""
    ue = res.ue[res.ue["Geo.Served"] == 1]
    return ue.groupby("Viavi.Cell.Name").size()


# ── the map and the radio ────────────────────────────────────────────────────

def test_the_world_has_the_mocks_cells_in_the_harness_order():
    """42 cells with the mock's names; the N1 cells in the order the harness numbers them."""
    assert len(WORLD.cells) == 42
    assert [c.name for c in WORLD.n1] == ms._N1_NAMES == sorted(ms._N1_NAMES)
    assert [c.name for c in WORLD.n12] == ms._N12_NAMES
    assert [c.sector_idx for c in WORLD.n1] == list(range(21))


def test_path_loss_grows_with_distance_and_indoor_loss_with_frequency():
    """Farther is weaker; a concrete building costs more at 2.1 GHz than at 700 MHz."""
    pl, _ = radio.pathloss_uma(np.array([50.0, 200.0, 800.0]), 2.1, 25.0, 1.5)
    assert pl[0] < pl[1] < pl[2]
    high = np.array([True])
    assert radio.o2i_loss(2.1, high, np.zeros(1))[0] > radio.o2i_loss(0.7, high, np.zeros(1))[0] + 4.0


def test_cqi_follows_the_ts_38_214_table():
    """Below CQI 1 there is no service; the table's switch points and its top."""
    assert radio.cqi_of(np.array([-10.0, -6.7, 0.2, 10.3, 30.0])).tolist() == [0, 1, 4, 9, 15]
    assert radio.se_of(np.array([0, 15])).tolist() == [0.0, 5.5547]


# ── the people ──────────────────────────────────────────────────────────────

def test_people_are_at_home_at_night_and_at_work_by_day():
    """Offices are empty at 03:00 and full at 11:00; inbound commuters are not in the area at night."""
    office = people.PLACE["office"]
    night, day = REF.at(3.0), REF.at(11.0)
    assert (night.place[night.present] == office).sum() == 0
    assert (day.place[day.present] == office).sum() > 300
    inbound = list(WORLD.population["kinds"]).index("inbound")
    assert not night.present[REF.kind == inbound].any() and day.present[REF.kind == inbound].mean() > 0.9


def test_the_same_day_has_the_same_people():
    """A day is drawn from the world seed and the day key, nothing else."""
    a, b = people.build_day(WORLD, "reference"), people.build_day(WORLD, "reference")
    assert np.array_equal(a.x0, b.x0) and np.array_equal(a.kind, b.kind)
    assert not np.array_equal(a.x0, people.build_day(WORLD, "2024-01-03").x0)


# ── the network ─────────────────────────────────────────────────────────────

def test_users_get_channels_that_differ(twin):
    """CQI spreads over the table at the morning peak; indoor users hear the cells weaker (lower RSRP; their
    SINR need not be lower, since the building weakens the interference as much as the signal)."""
    res = twin.evaluate(at(10.0), 1.0, set())
    ue = res.ue[res.ue["Geo.Served"] == 1]
    assert ue["Geo.CQI"].nunique() >= 10
    assert ue["Geo.CQI"].std() > 2.0
    assert ue[ue["Geo.Indoor"] == 1]["Geo.RSRP"].mean() < ue[ue["Geo.Indoor"] == 0]["Geo.RSRP"].mean() - 5.0
    assert ue["DRB.UEThpDl"].quantile(0.05) < 0.5 * ue["DRB.UEThpDl"].mean()   # not everyone gets the same


def test_a_sleep_moves_users_by_signal_not_by_a_fixed_share(twin):
    """A sleeping N1 cell's users go to more than one cell, on both layers, as their signal decides."""
    base = twin.evaluate(at(10.0), 1.0, set())
    on = _users_by_cell(base)
    busiest = max((c.name for c in WORLD.n1), key=lambda n: on.get(n, 0))
    ids = set(base.ue[(base.ue["Viavi.Cell.Name"] == busiest) & (base.ue["Geo.Served"] == 1)]["Geo.UeId"])
    slept = twin.evaluate(at(10.0), 1.0, {busiest})
    moved = slept.ue[slept.ue["Geo.UeId"].isin(ids)]
    targets = set(moved[moved["Geo.Served"] == 1]["Viavi.Cell.Name"])
    assert busiest not in targets and len(targets) >= 2
    assert any("/N1/" in t for t in targets) and any("/N12/" in t for t in targets)
    cell = slept.cell.set_index("Viavi.Cell.Name")
    assert cell.loc[busiest, "RRU.PrbTotDl"] == 0.0 and cell.loc[busiest, "Viavi.isEnergySaving"] == 1


def test_a_sleep_also_removes_its_interference(twin):
    """Users who stay on the N1 layer see a better SINR on the whole once a loaded N1 cell sleeps. Not every one
    of them: the sleeping cell's users move onto other cells, whose load (and interference) rises."""
    base = twin.evaluate(at(10.0), 1.0, set())
    loaded = base.cell[base.cell["Viavi.Cell.Name"].str.contains("/N1/")].sort_values("RRU.PrbTotDl").iloc[-1]
    victim = loaded["Viavi.Cell.Name"]
    slept = twin.evaluate(at(10.0), 1.0, {victim})
    stay = base.ue[(base.ue["Geo.Served"] == 1) & base.ue["Viavi.Cell.Name"].str.contains("/N1/")
                   & (base.ue["Viavi.Cell.Name"] != victim)]
    after = slept.ue.set_index("Geo.UeId").loc[stay["Geo.UeId"]]
    same = after["Viavi.Cell.Name"].values == stay["Viavi.Cell.Name"].values
    gain = after["Geo.SINR"].values[same] - stay["Geo.SINR"].values[same]
    assert gain.mean() > 0.1 and gain.max() > 2.0


def test_a_phone_without_the_coverage_band_is_stranded_by_a_sleep(twin):
    """At night with every N1 cell asleep a phone that cannot use N12 has no service, and its row shows
    0 Mbit/s on the cell that slept (so the sector that caused it sees it)."""
    all_n1 = {c.name for c in WORLD.n1}
    stranded = 0
    for h in (1.0, 2.0, 3.0, 4.0):
        res = twin.evaluate(at(h), 0.1, all_n1)
        lost = res.ue[res.ue["Geo.Served"] == 0]
        assert (lost["DRB.UEThpDl"] == 0).all() and lost["Viavi.Cell.Name"].str.contains("/N1/").all()
        stranded += res.summary["stranded"]
    assert stranded > 0


def test_the_same_time_gives_the_same_network():
    """Sim 1 and Sim 2 of a step see the same people, activity and fading: only the actions differ."""
    tw = Twin()
    a, b = GeoSimulation("a", tw, at(9.0), 1.0), GeoSimulation("b", tw, at(9.0), 1.0)
    for s in (a, b):
        s.command("turn_off", cell="gNB03/N1/C2")
        s.run_for("10s")
    pd.testing.assert_frame_equal(a.query("UEReports"), b.query("UEReports"))
    pd.testing.assert_frame_equal(a.query("CellReports"), b.query("CellReports"))


def test_a_local_schedule_adds_users_in_its_sector_only(twin):
    """A stadium multiplier on sector 4 brings more users onto sector 4's cells and leaves others alone."""
    base = twin.evaluate(at(15.0), 0.5, set())
    event = twin.evaluate(at(15.0), 0.5, set(), multipliers={4: 3.0})

    def sector(res: network.Result, i: int) -> float:
        """Data users on the sector's two cells."""
        c = res.cell.set_index("Viavi.Cell.Name")["DRB.MeanActiveUeDl"]
        return c[ms._N1_NAMES[i]] + c[ms._N12_NAMES[i]]

    assert sector(event, 4) >= 2.0 * max(sector(base, 4), 1.0)
    assert sector(event, 0) == pytest.approx(sector(base, 0), abs=1.0)


def test_a_capacity_cut_raises_the_cells_prb():
    """set_capacity keeps the cell's users on a smaller carrier: its PRB use rises."""
    tw = Twin()
    full = GeoSimulation("f", tw, at(15.0), 0.5)
    cut = GeoSimulation("c", tw, at(15.0), 0.5)
    cut.command("set_capacity", cell="gNB01/N1/C3", capacity=0.5)
    prb = [s.query("CellReports").set_index("Viavi.Cell.Name").loc["gNB01/N1/C3", "RRU.PrbTotDl"] for s in (full, cut)]
    assert prb[1] > prb[0] > 0


# ── in the harness ──────────────────────────────────────────────────────────

def test_the_mock_hands_out_the_twin_and_its_tables_feed_the_kpis(monkeypatch):
    """MOCK_RSG_MODEL=geo: the mock's simulations are the twin's, set_clock moves its people, and the
    harness's KPI dict has users, uplink and a 5th percentile per sector."""
    monkeypatch.setenv("MOCK_RSG_MODEL", "geo")
    scn = ms.Scenario("no-such-config.conf")
    out = {}
    for h in (3, 10):
        scn.set_clock(at(h))
        for grp in scn.config["UE_Configuration"]["UE_Groups"]:
            for d in grp["distribution"]:
                d["ues"] = {3: 5, 10: 50}[h] if grp is scn.config["UE_Configuration"]["UE_Groups"][0] else \
                    {3: 15, 10: 150}[h]
        sim = scn.simulation()
        assert isinstance(sim, GeoSimulation)
        sim.start()
        sim.run_for("10s")
        out[h] = _compute_kpis(sim.query("UEReports"), sim.query("CellReports"))
        assert sim.extra_kpis()["geo"]["connected"] > 0
    assert out[3]["avg_throughput_mbps"] > out[10]["avg_throughput_mbps"]
    assert out[10]["ue_reports"] > 5 * out[3]["ue_reports"]
    site = next(v for v in out[10]["per_site"].values() if v.get("ue_reports"))
    assert {"n1_ues", "n12_ues", "n1_ul_prb", "p5_qos"} <= set(site)
    assert any(v.get("ue_reports") == 0 for v in out[3]["per_site"].values())   # empty sectors are marked


def test_an_unknown_model_is_refused(monkeypatch):
    """A typo in MOCK_RSG_MODEL fails instead of silently running another model."""
    monkeypatch.setenv("MOCK_RSG_MODEL", "goe")
    with pytest.raises(ValueError):
        ms.Scenario("no-such-config.conf")


def test_the_calibration_keeps_the_twin_near_viavi():
    """The fitted file exists for this world, its scale is inside the bounds, and the twin's all-awake
    throughput is within 0.8 Mbit/s of VIAVI at every level."""
    cal = json.loads(CALIBRATION_PATH.read_text())
    assert cal["world_file"] == "viavi_7site.yaml" and 0.5 < cal["se_scale"] < 2.5
    assert cal["error"]["all_awake_max_abs_mbps"] < 0.8
    for lv in cal["levels"].values():
        assert abs(lv["twin_mbps"] - lv["viavi_mbps"]) < 0.8
    assert Twin().se_scale == cal["se_scale"]


def test_a_stand_in_day_runs_on_the_twin(monkeypatch, tmp_path):
    """The full harness runs a day on the twin with the rule stand-ins, and logs the twin's summary."""
    monkeypatch.setenv("MOCK_RSG_MODEL", "geo")
    monkeypatch.setenv("USE_MOCK_RSG", "1")
    from experiments.common import connect_scenario
    from experiments.full_harness_vtzcycle import run
    from experiments.tune_policy import FallbackPlanner, RuleValidator
    results = run(connect_scenario(), "5 Mbps", 96, llm=FallbackPlanner(), validator_llm=RuleValidator(),
                  run_dir=tmp_path, verbose=False)
    assert len(results) == 96
    asleep = [(r.get("post_kpis") or r["pre_kpis"])["sleeping_cells"] for r in results]
    assert max(asleep[:24]) >= 10                       # night: most capacity cells asleep
    geo = [(r.get("post_kpis") or r["pre_kpis"]).get("extra", {}).get("geo") for r in results]
    assert all(g and g["connected"] > 0 for g in geo)


# ── plan step 2: movement, sessions, handovers ──────────────────────────────

def test_people_travel_between_places_and_drivers_cross_the_area():
    """A commuter is somewhere between home and work during the commute, in a vehicle or on foot; a driver's
    position moves along a road through several cells."""
    kinds = list(WORLD.population["kinds"])
    drivers = np.nonzero(REF.kind == kinds.index("driver"))[0]
    i = drivers[0]
    start, end = REF.t0[i][np.isfinite(REF.t0[i])].min(), REF.t1[i][np.isfinite(REF.t1[i])].max()
    times = np.linspace(start + 1e-4, min(end, start + 0.1) - 1e-4, 12)
    pos = [(REF.at(t).x[i], REF.at(t).y[i]) for t in times]
    assert np.hypot(np.diff([p[0] for p in pos]), np.diff([p[1] for p in pos])).sum() > 500.0
    cells = {int(MAPS.best_n1_sector[MAPS.pixel(np.array([x]), np.array([y]))][0]) for x, y in pos}
    assert len(cells) >= 2
    rush = REF.at(7.9)
    assert rush.in_car.sum() > 10                     # people on the way in


def test_a_data_session_often_lasts_into_the_next_step():
    """Sessions are an on/off process: a quarter or so of the busy people at 10:00 are still in the same
    session at 10:15, so a connected user can hand over between two steps."""
    b1, m1 = REF.sessions(10.0)
    b2, m2 = REF.sessions(10.25)
    same = (b1 & b2 & (m1 == m2)).sum() / b1.sum()
    assert 0.1 < same < 0.5
    assert 0.4 < b1.mean() < 0.6


def test_a_connected_user_keeps_its_cell_within_the_handover_offset():
    """With a previous cell inside A3 offset + hysteresis of the best, the user stays; a fresh choice would
    take the best."""
    t = 10.0
    users = network.connected_users(WORLD, MAPS, REF, t, 1.0)
    fresh = network.evaluate(WORLD, MAPS, users, t, set(), day_key=REF.key)
    gain = MAPS.coupling(users.x, users.y)
    n1 = np.nonzero(MAPS.band_of == "N1")[0]
    prev = {}
    for k, pid in enumerate(users.pid):
        g = gain[k, n1]
        best, second = np.argsort(g)[-1], np.argsort(g)[-2]
        if fresh.serving.get(int(pid)) == n1[best] and g[best] - g[second] < 2.0:
            prev[int(pid)] = int(n1[second])          # it was on the second-best, less than 2 dB down
    assert len(prev) >= 3
    kept = network.evaluate(WORLD, MAPS, users, t, set(), day_key=REF.key, prev=prev)
    assert sum(kept.serving.get(p) == c for p, c in prev.items()) >= 0.8 * len(prev)
    assert kept.summary["handovers"] <= 0.2 * len(prev)


def test_a_sleep_shows_as_forced_handovers_on_the_sleeping_cell():
    """In a simulation that replays the previous state and then sleeps a busy cell, its users hand over
    (forced), counted as Geo.HoOut on that cell."""
    tw = Twin()
    probe = tw.evaluate(at(10.0), 1.0, set())
    on = _users_by_cell(probe)
    busiest = max((c.name for c in WORLD.n1), key=lambda n: on.get(n, 0))
    sim = GeoSimulation("s", tw, at(10.0), 1.0)
    for c in WORLD.n1:
        sim.command("turn_on", cell=c.name, reason="accumulated state")
    sim.command("turn_off", cell=busiest, reason="energy optimization")
    sim.run_for("10s")
    cell = sim.query("CellReports").set_index("Viavi.Cell.Name")
    geo = sim.extra_kpis()["geo"]
    assert geo["forced_handovers"] > 0
    assert cell.loc[busiest, "Geo.HoOut"] == geo["forced_handovers"]     # every user it had left it
    assert cell.loc[busiest, "Geo.HoIn"] == 0


def test_a_user_who_had_service_and_loses_it_is_a_link_failure_on_its_old_cell():
    """Night, every N1 cell asleep after a step with all awake: users on N1 without the coverage band lose
    the link, counted on the N1 cell they were on."""
    lost = 0
    for t in (1.0, 2.0, 3.0, 4.0, 5.0):
        users = network.connected_users(WORLD, MAPS, REF, t, 0.1)
        before = network.evaluate(WORLD, MAPS, users, t, set(), day_key=REF.key)
        after = network.evaluate(WORLD, MAPS, users, t, {c.name for c in WORLD.n1}, day_key=REF.key,
                                 prev=before.serving)
        rlf = after.cell.set_index("Viavi.Cell.Name")["Geo.Rlf"]
        assert rlf[rlf > 0].index.str.contains("/N1/").all()
        assert after.summary["rlf"] == rlf.sum()
        lost += after.summary["rlf"]
    assert lost > 0


def test_the_replayed_state_is_the_previous_step():
    """Commands with the replay reason are the previous step's state; the first other command freezes it, so
    a step that only observes counts mobility handovers and no forced ones."""
    tw = Twin()
    sim = GeoSimulation("o", tw, at(8.75), 1.5)
    sim.command("turn_off", cell="gNB07/N1/C3", reason="accumulated state")
    sim.run_for("10s")
    geo = sim.extra_kpis()["geo"]
    assert geo["forced_handovers"] == 0 and geo["handovers"] > 0      # people moving at the morning rush


# ── plan step 3b: a step's report covers its 15 minutes ─────────────────────

def _snapshots(t: float, ratio: float, n: int = 3):
    """The (time, users) snapshots of a report starting at t, as Twin.evaluate builds them."""
    return [(t + k * 0.25 / n, network.connected_users(WORLD, MAPS, REF, t + k * 0.25 / n, ratio)) for k in range(n)]


def test_a_report_averages_the_gauges_and_sums_the_events():
    """PRB load and users are the mean of the snapshots, handovers their sum (each snapshot against the one
    before), a user's throughput its mean over the snapshots it was active in."""
    samples = _snapshots(18.0, 1.5)
    rep = network.report(WORLD, MAPS, samples, set(), day_key=REF.key)
    snaps, prev = [], None
    for t, u in samples:
        snaps.append(network.evaluate(WORLD, MAPS, u, t, set(), day_key=REF.key, prev=prev))
        prev = snaps[-1].serving
    prb = np.mean([s.cell["RRU.PrbTotDl"].to_numpy() for s in snaps], axis=0)
    assert np.allclose(rep.cell["RRU.PrbTotDl"].to_numpy(), prb, atol=0.01)
    assert rep.cell["Geo.HoOut"].sum() == sum(s.cell["Geo.HoOut"].sum() for s in snaps) > 0
    assert rep.summary["handovers"] == sum(s.summary["handovers"] for s in snaps) and rep.summary["samples"] == 3
    one = snaps[0].ue["Geo.UeId"].iloc[0]
    tps = [s.ue.set_index("Geo.UeId")["DRB.UEThpDl"].get(one) for s in snaps]
    assert rep.ue.set_index("Geo.UeId").loc[one, "DRB.UEThpDl"] == pytest.approx(np.mean([x for x in tps if x is not None]), abs=1e-3)
    assert set(rep.ue["Geo.UeId"]) == set().union(*(set(s.ue["Geo.UeId"]) for s in snaps))


def test_a_cell_load_moves_less_from_step_to_step_than_a_snapshot():
    """The averaged reports of the working day change less between steps than single snapshots do."""
    hours = [9 + q / 4 for q in range(4 * 9)]
    n1 = [c.name for c in WORLD.n1]

    def jumps(n):
        """Mean step-to-step change of the N1 cells' PRB load with n snapshots per report."""
        prb = [network.report(WORLD, MAPS, _snapshots(t, 1.0, n), set(), day_key=REF.key)
               .cell.set_index("Viavi.Cell.Name").loc[n1, "RRU.PrbTotDl"].to_numpy() for t in hours]
        return float(np.mean(np.abs(np.diff(prb, axis=0))))
    assert jumps(3) < 0.85 * jumps(1)


# ── plan step 4: days that differ ───────────────────────────────────────────

def test_two_dates_differ_and_a_weekend_is_not_a_weekday():
    """Two weekdays have different people and levels; on a Saturday the morning rush is gone and fewer people
    come into the area; an unknown day key is refused."""
    wed, thu = people.day_for(WORLD, "2024-01-03"), people.day_for(WORLD, "2024-01-04")
    sat = people.day_for(WORLD, "2024-01-06")
    assert (wed.daytype, sat.daytype) == ("weekday", "saturday")
    assert wed.level != thu.level and 0.7 < wed.level < 1.3
    assert not np.array_equal(wed.at(10.0).x, thu.at(10.0).x)
    assert sat.at(8.0).in_car.sum() < 0.3 * wed.at(8.0).in_car.sum()
    assert sat.at(11.0).present.sum() < 0.9 * wed.at(11.0).present.sum()
    with pytest.raises(ValueError):
        people.day_info(WORLD, "someday")


def test_a_match_day_fills_the_stadium_and_its_cells():
    """Every other Saturday the calendar has a match: its attendees are at the stadium in the evening and a
    share of them use data there, on top of the level; on other days the stadium is empty."""
    match, other = people.day_for(WORLD, "2024-01-13"), people.day_for(WORLD, "2024-01-06")
    assert [e["name"] for e in match.events] == ["match"] and not other.events
    st = match.at(20.0)
    at_stadium = st.place == people.PLACE["stadium"]
    assert at_stadium.sum() >= 400 and (other.at(20.0).place == people.PLACE["stadium"]).sum() == 0
    tw = Twin(day="auto")
    ts = pd.Timestamp("2024-01-13 20:00")
    m = tw.evaluate(ts, 1.2, set()).cell.set_index("Viavi.Cell.Name")
    o = tw.evaluate(pd.Timestamp("2024-01-06 20:00"), 1.2, set()).cell.set_index("Viavi.Cell.Name")
    near = [c.name for c in WORLD.cells if np.hypot(c.x - 433, c.y + 520) < 300]
    assert m.loc[near, "DRB.MeanActiveUeDl"].sum() > 2 * o.loc[near, "DRB.MeanActiveUeDl"].sum() + 50


def test_geo_twin_day_picks_the_day(monkeypatch):
    """GEO_TWIN_DAY: unset is the reference day; a date is that date on the run's first day and the next date
    a day later; auto is the step's own date; anything else is refused."""
    today = pd.Timestamp.now().normalize()
    monkeypatch.delenv("GEO_TWIN_DAY", raising=False)
    assert Twin().day_key(today + pd.Timedelta(hours=9)) == "reference"
    monkeypatch.setenv("GEO_TWIN_DAY", "2024-01-13")
    tw = Twin()
    assert tw.day_key(today + pd.Timedelta(hours=9)) == "2024-01-13"
    assert tw.day_key(today + pd.Timedelta(days=1, hours=2)) == "2024-01-14"
    assert Twin(day="auto").day_key(pd.Timestamp("2025-03-01 10:00")) == "2025-03-01"
    with pytest.raises(ValueError):
        Twin(day="tomorrow")


def test_the_data_folder_comes_from_the_twin(tmp_path):
    """geo_twin.build_data writes the tools' folder: a history of dated days that are not one repeated day (a
    weekend differs), each N1 cell's service mix and its load shift from the twin, the rest synthetic."""
    from geo_twin import build_data
    if not (build_data.SYNTHETIC / "catalog.yaml").exists():
        pytest.skip("data/synthetic/ not generated")
    prov = build_data.build(tmp_path, start="2024-01-05", days=2, every=8, tw=Twin(day="reference"))
    assert prov["historical_kpi.csv"].startswith("geo twin") and prov["faults.csv"].startswith("synthetic")
    h = pd.read_csv(tmp_path / "historical_kpi.csv", parse_dates=["timestamp"])
    assert len(h) == 2 * 12 * 21 and set(h.cell_id) == set(range(21))
    fri = h[h.timestamp.dt.day == 5].utilization_pct.to_numpy()
    sat = h[h.timestamp.dt.day == 6].utilization_pct.to_numpy()
    assert not np.allclose(fri, sat)
    assert h[h.timestamp.dt.hour < 6].sleep_state.mean() > 0.3 and h[h.timestamp.dt.hour == 10].sleep_state.sum() == 0
    sm = pd.read_csv(tmp_path / "service_mix.csv")
    assert len(sm) == 96 * 21 and sm.voice_ues.sum() > 0 and sm.n1_only_share.between(0, 0.3).all()
    graph = json.loads((tmp_path / "neighbor_graph.json").read_text())
    assert set(graph) == {str(i) for i in range(21)} and sum(map(len, graph.values())) > 21
    m = pd.read_csv(tmp_path / "load_shift_matrix.csv")
    assert (m.groupby("sleeping_cell").load_shift_fraction.sum() <= 1.0 + 1e-6).all()
    assert len(pd.read_csv(tmp_path / "traffic_forecast.csv")) > 0
