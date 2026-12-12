"""The people of one day: who is where at any time, indoor or out, with which phone.

Role in the twin: the load of a cell is the people near it. A day's population is drawn once from
world.yaml (population, zones, devices): each person gets a kind (commuter, at home, student, inbound
commuter, visitor, driver), a home and a workplace, a phone and a building, and a schedule of
segments (where, from when to when). Day.at(t) gives everyone's position at time t, vectorised.

A segment goes from (x0, y0) at t0 to (x1, y1) at t1; a stay has the same start and end point. Between
two places people travel (plan step 2): on foot below 600 m, else by car or public transport (in a
vehicle: car penetration loss); people from outside drive in from the end of a road and out again;
drivers cross the area along a road; in downtown, the park and the stadium people wander between
nearby points. Data sessions are an on/off process per person (Day.sessions): a session that is on at
one step is often still on at the next, so handovers between steps can be counted.

Days that differ (plan step 4): the day key is "reference" (one fixed weekday) or a date. A date has
its day type (weekday, or a weekend day: later outings, no commute, few inbound commuters), its own level of
data activity (Day.level, log-normal around 1) and the events of world.yaml's calendar on it (a match at
the stadium: attendees come from the population, in from outside for those who live elsewhere, and a share
of them are active data users while there, on top of the network's level).

Everything is drawn from the world seed and the day key, so the same day always has the same people.

Layout: Day and State -> day_info (calendar) -> places -> schedules (weekday, weekend, events) -> travel
segments -> sessions -> build_day / day_for.
"""
from __future__ import annotations

import math
import zlib
from dataclasses import dataclass

import numpy as np
import pandas as pd

from geo_twin.layout import World, Zone

PLACES = ("residential", "downtown", "office", "campus", "stadium", "park", "road", "background")
PLACE = {p: i for i, p in enumerate(PLACES)}
BACKGROUND_RADIUS_M = 1100.0
WALK_MPS, CAR_MPS, TRANSIT_MPS, ROAD_MPS = 1.4, 8.0, 5.0, 11.0
WALK_MAX_M = 600.0               # farther than this people ride
WANDER_KINDS = ("downtown", "park", "stadium")
SESSION_ON_MIN, SESSION_OFF_MIN = 10.0, 10.0   # mean data session and gap (minutes): about half the time busy
SESSION_SIGMA = 1.0              # log-normal spread of a session: most are short, some last an hour (video)


def day_rng(world: World, day: str, stream: int, *more: int) -> np.random.Generator:
    """A generator for one purpose (stream) of one day; the same arguments give the same draws."""
    return np.random.default_rng([world.seed, zlib.crc32(day.encode()), stream, *more])


@dataclass
class State:
    """Everyone at one time: present, position, the kind of place, indoor, in a car, upload rate there."""
    present: np.ndarray
    x: np.ndarray
    y: np.ndarray
    place: np.ndarray
    indoor: np.ndarray
    in_car: np.ndarray
    ul_mbps: np.ndarray          # NaN: the service's default


@dataclass
class Day:
    """One day's population: per-person attributes and padded segment arrays (people x K_MAX)."""
    key: str
    kind: np.ndarray
    rx: np.ndarray
    has_700: np.ndarray
    high_loss: np.ndarray
    depth: np.ndarray
    o2i_noise: np.ndarray
    home_x: np.ndarray
    home_y: np.ndarray
    t0: np.ndarray
    t1: np.ndarray
    x0: np.ndarray
    y0: np.ndarray
    x1: np.ndarray
    y1: np.ndarray
    place: np.ndarray
    indoor: np.ndarray
    in_car: np.ndarray
    ul: np.ndarray
    s_start: np.ndarray | None = None      # data sessions (people x S, hours; inf = none)
    s_end: np.ndarray | None = None
    s_mark: np.ndarray | None = None       # a uniform draw per session: which sessions are active at a level
    daytype: str = "weekday"               # weekday | saturday | sunday
    level: float = 1.0                     # the day's data activity relative to the profile's level
    events: tuple = ()                     # the calendar events on this day (their world.yaml entries)
    fan: np.ndarray | None = None          # per person: index into events it attends, -1 for none
    fan_mark: np.ndarray | None = None     # per person: a uniform draw; active at the event when under active_share

    def event_users(self, t_h: float, place: np.ndarray, present: np.ndarray) -> np.ndarray:
        """People at an event of this day right now who use data there (on top of the network's level)."""
        out = np.zeros(self.n, dtype=bool)
        for e, ev in enumerate(self.events):
            if ev["start_h"] <= t_h < ev["end_h"]:
                out |= (self.fan == e) & present & (place == PLACE[ev["zone_kind"]]) & (self.fan_mark < ev["active_share"])
        return out

    @property
    def n(self) -> int:
        """Number of people in the day's population."""
        return len(self.kind)

    def at(self, t_h: float) -> State:
        """Everyone's state at t_h hours after midnight (0 <= t_h < 24): network.connected_users reads where
        each person is and whether indoors or in a vehicle. Vectorised over people, about a millisecond."""
        inside = (self.t0 <= t_h) & (t_h < self.t1)
        present = inside.any(axis=1)
        k = np.argmax(inside, axis=1)
        rows = np.arange(self.n)
        t0, t1 = self.t0[rows, k], self.t1[rows, k]
        frac = np.where(t1 > t0, (t_h - t0) / np.maximum(t1 - t0, 1e-9), 0.0)
        x = self.x0[rows, k] + (self.x1[rows, k] - self.x0[rows, k]) * frac
        y = self.y0[rows, k] + (self.y1[rows, k] - self.y0[rows, k]) * frac
        return State(present=present, x=x, y=y, place=self.place[rows, k], indoor=self.indoor[rows, k] & present,
                     in_car=self.in_car[rows, k] & present, ul_mbps=self.ul[rows, k])

    def sessions(self, t_h: float) -> tuple[np.ndarray, np.ndarray]:
        """(busy, mark): whether each person has a data session on at t_h, and that session's mark.
        network.connected_users compares the mark with the level, so the same session stays active from one
        step to the next and its handovers can be counted."""
        on = (self.s_start <= t_h) & (t_h < self.s_end)
        busy = on.any(axis=1)
        k = np.argmax(on, axis=1)
        return busy, np.where(busy, self.s_mark[np.arange(self.n), k], 1.0)


def day_info(world: World, day: str) -> tuple[str, float, tuple]:
    """(day type, level, events) of a day key: the reference weekday, or a date (YYYY-MM-DD).
    Used by build_day; a bad key raises here, which is how GEO_TWIN_DAY typos surface."""
    if day == "reference":
        return "weekday", 1.0, ()
    try:
        date = pd.Timestamp(day)
    except (ValueError, TypeError):
        raise ValueError(f"day {day!r}: 'reference' or a date YYYY-MM-DD") from None
    cal = world.calendar
    daytype = ("weekday", "weekday", "weekday", "weekday", "weekday", "saturday", "sunday")[date.weekday()]
    level = float(np.exp(day_rng(world, day, 6).normal(0.0, float(cal.get("day_level_sigma", 0.0)))))
    zones = {z.name: z for z in world.zones}
    events = []
    for ev in cal.get("events") or []:
        on = date.strftime("%Y-%m-%d") in {str(d) for d in ev.get("dates") or []}
        if "weekday" in ev and date.weekday() == int(ev["weekday"]):
            parity = ev.get("week_parity")
            on |= parity is None or date.isocalendar()[1] % 2 == int(parity)
        if on:
            z = zones[ev["zone"]]
            events.append(dict(ev, zone_kind=z.kind))
    return daytype, round(level, 4), tuple(events)


# ── drawing places ──────────────────────────────────────────────────────────

def _in_zone(rng: np.random.Generator, z: Zone) -> tuple[float, float]:
    """A point uniformly inside a zone's circle."""
    r, a = z.r * math.sqrt(rng.random()), rng.random() * 2 * math.pi
    return z.x + r * math.cos(a), z.y + r * math.sin(a)


def _background(rng: np.random.Generator) -> tuple[float, float]:
    """A point anywhere in the served area."""
    r, a = BACKGROUND_RADIUS_M * math.sqrt(rng.random()), rng.random() * 2 * math.pi
    return r * math.cos(a), r * math.sin(a)


class _Places:
    """Draws points of a kind of place: a zone of that kind (weighted by area) or the background."""

    def __init__(self, world: World, rng: np.random.Generator) -> None:
        """Index the world's zones by kind for the drawing helpers."""
        self.rng = rng
        self.by_kind: dict[str, list[Zone]] = {}
        for z in world.zones:
            self.by_kind.setdefault(z.kind, []).append(z)

    def zone(self, kind: str) -> Zone | None:
        """A zone of this kind, chosen in proportion to its area; None for the background or a missing kind."""
        zs = self.by_kind.get(kind)
        if not zs:
            return None
        w = np.array([z.r ** 2 for z in zs])
        return zs[int(self.rng.choice(len(zs), p=w / w.sum()))]

    def point(self, kind: str) -> tuple[float, float, str, Zone | None]:
        """(x, y, place kind, zone) of a point in a place of this kind (the background when there is none)."""
        z = self.zone(kind)
        if z is None:
            x, y = _background(self.rng)
            return x, y, "background", None
        x, y = _in_zone(self.rng, z)
        return x, y, z.kind, z

    def pick(self, shares: dict[str, float]) -> tuple[float, float, str, Zone | None]:
        """A point in a place of a kind drawn from shares ({kind: share})."""
        kinds = list(shares)
        p = np.array([shares[k] for k in kinds], dtype=float)
        return self.point(kinds[int(self.rng.choice(len(kinds), p=p / p.sum()))])


# ── schedules ───────────────────────────────────────────────────────────────

def _hours(rng: np.random.Generator, mean: float, sd: float, lo: float = 0.0, hi: float = 24.0) -> float:
    """A time of day drawn around mean (hours), kept inside [lo, hi]."""
    return float(min(hi, max(lo, rng.normal(mean, sd))))


def _schedule(kind: str, rng: np.random.Generator, places: _Places, home, work, world: World,
              daytype: str = "weekday") -> list[tuple]:
    """The day's stays of one person: (t0, t1, (x, y, place, zone)). Gaps are times away from the area."""
    def away_to(kind_shares):
        """A place to go to for an outing."""
        return places.pick(kind_shares)

    if daytype != "weekday":
        return _weekend(kind, rng, places, home, world, daytype)

    if kind == "commuter":
        leave = _hours(rng, 7.6, 0.6, 5.5, 10.0)
        back = _hours(rng, 17.4, 0.8, leave + 4.0, 21.0)
        out = [(0.0, leave, home), (leave, back, work)]
        if rng.random() < 0.3:                                  # downtown after work
            end = min(23.5, back + rng.uniform(1.0, 3.0))
            out += [(back, end, away_to({"downtown": 1.0})), (end, 24.0, home)]
        else:
            out.append((back, 24.0, home))
        return out
    if kind == "at_home":
        out, t = [], 0.0
        for mean, p in ((10.5, 0.6), (15.5, 0.4)):
            if rng.random() < p:
                s = _hours(rng, mean, 1.0, t + 0.5, 22.0)
                e = min(23.0, s + rng.uniform(0.7, 2.5))
                out += [(t, s, home), (s, e, away_to({"downtown": 0.6, "park": 0.4}))]
                t = e
        return out + [(t, 24.0, home)]
    if kind == "student":
        leave = _hours(rng, 8.2, 0.4, 6.5, 10.0)
        back = _hours(rng, 15.5, 1.0, leave + 3.0, 19.0)
        out = [(0.0, leave, home), (leave, back, places.point("campus"))]
        if rng.random() < 0.4:
            end = min(23.5, back + rng.uniform(1.5, 4.0))
            return out + [(back, end, away_to({"downtown": 0.7, "park": 0.3})), (end, 24.0, home)]
        return out + [(back, 24.0, home)]
    if kind == "inbound":                                       # away at night: lives outside the area
        arrive = _hours(rng, 8.3, 0.6, 6.0, 11.0)
        leave = _hours(rng, 17.3, 0.8, arrive + 4.0, 21.0)
        out = [(arrive, leave, work)]
        if rng.random() < 0.15:
            out.append((leave, min(23.5, leave + rng.uniform(1.0, 2.5)), away_to({"downtown": 1.0})))
        return out
    if kind == "visitor":
        out = []
        start = _hours(rng, 11.0, 2.0, 7.0, 18.0)
        end = min(23.5, start + rng.uniform(2.0, 6.0))
        out.append((start, end, away_to({"downtown": 0.8, "park": 0.2})))
        if rng.random() < 0.5:
            s = _hours(rng, 19.5, 1.0, end + 0.2, 22.5)
            if s < 23.0:
                out.append((s, min(24.0, s + rng.uniform(1.5, 3.0)), away_to({"downtown": 1.0})))
        return out
    if kind == "driver":                                        # present only while driving through
        out, t = [], 0.0
        for _ in range(1 + int(rng.binomial(2, 0.5))):
            mode = rng.random()
            start = (rng.normal(8.0, 1.0) if mode < 0.35 else rng.normal(17.5, 1.2) if mode < 0.7
                     else rng.uniform(6.0, 23.0))
            start = max(t, min(23.5, start))
            end = min(24.0, start + rng.uniform(0.15, 0.4))
            if end - start > 0.05:
                out.append((start, end, _on_road(rng, world)))
                t = end
        return out
    raise ValueError(f"unknown kind of person {kind!r}")


def _weekend(kind: str, rng: np.random.Generator, places: _Places, home, world: World, daytype: str) -> list[tuple]:
    """A weekend day's stays: those who live here sleep in and go out later (more often on a Saturday);
    of those who work here and live outside, a few come as visitors; drivers have no commute."""
    sat = daytype == "saturday"
    if kind in ("commuter", "at_home", "student"):
        out, t = [], 0.0
        for mean, p in ((11.5, 0.65 if sat else 0.5), (15.5, 0.55 if sat else 0.45)):
            if rng.random() < p:
                s = _hours(rng, mean, 1.2, t + 0.5, 21.0)
                e = min(23.0, s + rng.uniform(1.0, 3.0))
                out += [(t, s, home), (s, e, places.pick({"downtown": 0.55, "park": 0.45}))]
                t = e
        evening = 0.35 if kind == "student" else 0.2
        if sat and rng.random() < evening and t < 19.5:
            s = _hours(rng, 20.0, 0.8, t + 0.3, 22.0)
            e = min(23.9, s + rng.uniform(1.5, 3.5))
            out += [(t, s, home), (s, e, places.pick({"downtown": 1.0}))]
            t = e
        return out + [(t, 24.0, home)]
    if kind == "inbound":
        if rng.random() < float(world.calendar.get("weekend_inbound_share", 0.25)):
            start = _hours(rng, 13.0, 2.5, 9.0, 20.0)
            return [(start, min(23.5, start + rng.uniform(1.5, 4.0)), places.pick({"downtown": 0.7, "park": 0.3}))]
        return []
    if kind == "visitor":
        return _schedule("visitor", rng, places, home, home, world)
    if kind == "driver":
        out, t = [], 0.0
        for _ in range(1 + int(rng.binomial(2, 0.4))):
            start = max(t, min(23.5, rng.uniform(8.0, 23.0)))
            end = min(24.0, start + rng.uniform(0.15, 0.4))
            if end - start > 0.05:
                out.append((start, end, _on_road(rng, world)))
                t = end
        return sorted(out, key=lambda st: st[0])
    raise ValueError(f"unknown kind of person {kind!r}")


def _attend(stays: list[tuple], a: float, b: float, where: tuple) -> list[tuple]:
    """The stays with an event from a to b put in: stays that overlap it are cut around it; one that ends
    less than two hours before it runs on to its start (people go from there)."""
    out = []
    for t0, t1, w in stays:
        if w[2] == "road":
            if t1 <= a or t0 >= b:
                out.append((t0, t1, w))
            continue
        if t1 <= a:
            out.append((t0, a if a - t1 < 2.0 else t1, w))
        elif t0 >= b:
            out.append((t0, t1, w))
        else:
            if t0 < a:
                out.append((t0, a, w))
            if t1 > b:
                out.append((b, t1, w))
    out.append((a, b, where))
    out.sort(key=lambda st: st[0])
    merged = []
    for st in out:                                     # a stay cut to nothing, or the event over another stay
        if st[1] - st[0] > 1e-6:
            merged.append(st)
    return merged


def _on_road(rng: np.random.Generator, world: World) -> tuple[float, float, str, None]:
    """A point on one of the roads, chosen in proportion to its length."""
    roads = world.roads
    lengths = np.array([world.road_length(r) for r in roads])
    road = roads[int(rng.choice(len(roads), p=lengths / lengths.sum()))]
    pts = road["points"]
    s = rng.random() * world.road_length(road)
    for a, b in zip(pts, pts[1:]):
        seg = math.dist(a, b)
        if s <= seg:
            f = s / seg
            return a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, "road", None
        s -= seg
    return pts[-1][0], pts[-1][1], "road", None


def _road_ends(world: World) -> list[tuple[float, float]]:
    """Where the roads leave the area: people from outside come in and go out there."""
    return [tuple(map(float, r["points"][e])) for r in world.roads for e in (0, -1)]


def _leg(rng: np.random.Generator, a: tuple, b: tuple, t0: float, outside: bool = False) -> tuple[list[tuple], float]:
    """Travel from point a to point b starting at t0: ([segment], hours). Mode by distance (on foot below
    WALK_MAX_M, else car or public transport); from or to outside always by car."""
    d = math.dist(a, b)
    if outside or (d > WALK_MAX_M and rng.random() < 0.5):
        v, car = CAR_MPS, True
    elif d > WALK_MAX_M:
        v, car = TRANSIT_MPS, True                      # a bus or tram: vehicle loss, like a car
    else:
        v, car = WALK_MPS, False
    dur = d / v / 3600.0
    return [(t0, t0 + dur, a[0], a[1], b[0], b[1], "road" if car else "background", False, car, np.nan)], dur


def _drive(rng: np.random.Generator, world: World, t0: float) -> list[tuple]:
    """A drive through the area along one road, end to end, from t0."""
    lengths = np.array([world.road_length(r) for r in world.roads])
    road = world.roads[int(rng.choice(len(world.roads), p=lengths / lengths.sum()))]
    pts = [tuple(map(float, p)) for p in road["points"]]
    if rng.random() < 0.5:
        pts = pts[::-1]
    v = ROAD_MPS * rng.uniform(0.8, 1.2)
    out, t = [], t0
    for a, b in zip(pts, pts[1:]):
        dt = math.dist(a, b) / v / 3600.0
        out.append((t, t + dt, a[0], a[1], b[0], b[1], "road", False, True, np.nan))
        t += dt
    return out


def _wander(rng: np.random.Generator, x: float, y: float, kind: str, zone: Zone | None, t0: float, t1: float,
            p_in: float) -> list[tuple]:
    """A stay in a busy place as a walk between nearby points: pauses of 5-25 minutes (indoor or out),
    walks of up to 100 m between them."""
    out, t, here = [], t0, (x, y)
    ul = zone.ul_mbps if zone is not None and zone.ul_mbps is not None else np.nan
    while t < t1 - 1e-6:
        pause = min(t1, t + rng.uniform(5.0, 25.0) / 60.0)
        out.append((t, pause, here[0], here[1], here[0], here[1], kind, bool(rng.random() < p_in), False, ul))
        t = pause
        if t >= t1 - 1e-6:
            break
        a, r = rng.random() * 2 * math.pi, rng.uniform(20.0, 100.0)
        nxt = (here[0] + r * math.cos(a), here[1] + r * math.sin(a))
        if zone is not None and math.dist(nxt, (zone.x, zone.y)) > zone.r:      # stay inside the place
            nxt = (zone.x + (nxt[0] - zone.x) * zone.r / math.dist(nxt, (zone.x, zone.y)),
                   zone.y + (nxt[1] - zone.y) * zone.r / math.dist(nxt, (zone.x, zone.y)))
        end = min(t1, t + math.dist(here, nxt) / WALK_MPS / 3600.0)
        out.append((t, end, here[0], here[1], nxt[0], nxt[1], kind, False, False, ul))
        here, t = nxt, end
    return out


def _segments(rng: np.random.Generator, world: World, stays: list[tuple], home: tuple) -> list[tuple]:
    """A person's stays as segments (t0, t1, x0, y0, x1, y1, place, indoor, in_car, ul): travel legs between
    places, legs in from and out to the area's edge, drives along roads, wandering in busy places."""
    ends = _road_ends(world)
    out: list[tuple] = []
    prev = None                                          # (x, y, end time) of the last stay
    for a, b, (x, y, kind, zone) in stays:
        if kind == "road":                               # a driver crossing the area
            out += _drive(rng, world, a)
            prev = None
            continue
        start = a
        if prev is not None and prev[2] < a - 1e-6:      # away in between: out to the edge, back in later
            exit_ = min(ends, key=lambda e: math.dist(e, (prev[0], prev[1])))
            legs, dur = _leg(rng, (prev[0], prev[1]), exit_, prev[2], True)
            out += [(lg[0], min(lg[1], a), *lg[2:]) for lg in legs]
            prev = None
        if prev is not None and abs(prev[2] - a) < 1e-6 and (prev[0], prev[1]) != (x, y):
            legs, dur = _leg(rng, (prev[0], prev[1]), (x, y), a)
            if dur < 0.8 * (b - a):
                out += legs
                start = a + dur
        elif prev is None and a > 1e-6 and not (out and out[-1][1] > a - 1e-6):   # coming in from outside
            entry = min(ends, key=lambda e: math.dist(e, (x, y)))
            legs, dur = _leg(rng, entry, (x, y), max(0.0, a - math.dist(entry, (x, y)) / CAR_MPS / 3600), True)
            out += [(lg[0], min(lg[1], a), *lg[2:]) for lg in legs]
        p_in = 0.95 if (x, y) == (home[0], home[1]) else (zone.indoor if zone else 0.8)
        if kind in WANDER_KINDS and b - start > 0.3:
            out += _wander(rng, x, y, kind, zone, start, b, p_in)
        else:
            ul = zone.ul_mbps if zone is not None and zone.ul_mbps is not None else np.nan
            out.append((start, b, x, y, x, y, kind, bool(rng.random() < p_in), False, ul))
        prev = (x, y, b)
    if prev is not None and prev[2] < 24.0 - 1e-6 and not any(
            abs(st[0] - prev[2]) < 1e-6 for st in stays):    # leaves the area after its last stay
        exit_ = min(ends, key=lambda e: math.dist(e, (prev[0], prev[1])))
        legs, _ = _leg(rng, (prev[0], prev[1]), exit_, prev[2], True)
        out += [(lg[0], min(lg[1], 24.0), *lg[2:]) for lg in legs]
    return [sg for sg in out if sg[1] - sg[0] > 1e-9]


def _sessions(rng: np.random.Generator, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each person's data sessions over the day: on (log-normal, mean SESSION_ON_MIN) and off
    (exponential, mean SESSION_OFF_MIN) in turn; a mark per session. Arrays people x S, padded with inf."""
    rows = []
    for _ in range(n):
        t = rng.exponential(SESSION_OFF_MIN) / 60.0
        starts, ends = [], []
        while t < 24.0:
            on = rng.lognormal(math.log(SESSION_ON_MIN) - SESSION_SIGMA ** 2 / 2, SESSION_SIGMA) / 60.0
            starts.append(t)
            ends.append(min(24.0, t + on))
            t += on + rng.exponential(SESSION_OFF_MIN) / 60.0
        rows.append((starts, ends))
    width = max(len(r[0]) for r in rows)
    s0, s1 = np.full((n, width), np.inf), np.full((n, width), -np.inf)
    for i, (a, b) in enumerate(rows):
        s0[i, :len(a)], s1[i, :len(b)] = a, b
    return s0, s1, rng.random((n, width))


def build_day(world: World, day: str = "reference") -> Day:
    """Draw the population of one day from the world (about 0.7 s for 3000 people). Called through day_for
    by Twin.evaluate, the calibration bench and build_data; everything the network model knows about people
    comes from the Day it returns."""
    pop = world.population
    n = int(pop["size"])
    rng = day_rng(world, day, 1)
    daytype, level, events = day_info(world, day)
    places = _Places(world, rng)
    kinds = list(pop["kinds"])
    kind_p = np.array([pop["kinds"][k]["share"] for k in kinds])
    kind = rng.choice(len(kinds), size=n, p=kind_p / kind_p.sum())
    dev_p = np.array([d["share"] for d in world.devices])
    dev = rng.choice(len(world.devices), size=n, p=dev_p / dev_p.sum())
    rx = np.array([world.devices[d]["rx"] for d in dev])
    has_700 = np.array(["N12" in world.devices[d]["bands"] for d in dev])
    rad = world.radio
    high_loss = rng.random(n) < rad["o2i_high_loss_share"]
    depth = rng.uniform(0.0, rad["indoor_depth_max_m"], n)
    o2i_noise = np.where(high_loss, rng.normal(0, 6.5, n), rng.normal(0, 4.4, n))   # TR 38.901 sigma_P

    # who goes to each event: weighted by kind (no drivers), drawn on a stream of its own
    fan = np.full(n, -1, dtype=int)
    erng = day_rng(world, day, 7)
    weight = {"visitor": 3.0, "student": 2.0, "at_home": 1.5, "commuter": 1.0, "inbound": 1.0, "driver": 0.0}
    for e, ev in enumerate(events):
        w = np.array([weight.get(kinds[k], 1.0) for k in kind]) * (fan < 0)
        m = min(int(ev["attendance"]), int((w > 0).sum()))
        fan[erng.choice(n, size=m, replace=False, p=w / w.sum())] = e
    fan_mark = erng.random(n)

    per_person, home_x, home_y = [], np.zeros(n), np.zeros(n)
    for i in range(n):
        home = places.pick(pop["home_zones"])
        work = places.pick(pop["work_zones"])
        home_x[i], home_y[i] = home[0], home[1]
        stays = [s for s in _schedule(kinds[kind[i]], rng, places, home, work, world, daytype) if s[1] - s[0] > 1e-6]
        if fan[i] >= 0:
            ev = events[fan[i]]
            a = _hours(erng, ev["start_h"] - 0.5, 0.3, 0.0, ev["start_h"] + 0.3)
            b = _hours(erng, ev["end_h"] + 0.1, 0.15, ev["end_h"] - 0.3, 23.9)
            stays = _attend(stays, a, b, places.point(ev["zone_kind"]))
        per_person.append(_segments(rng, world, stays, home))
    k_max = max(1, max(len(p) for p in per_person))
    shape = (n, k_max)
    t0 = np.full(shape, np.inf)
    t1 = np.full(shape, -np.inf)
    x0, y0, x1, y1 = (np.zeros(shape) for _ in range(4))
    place = np.full(shape, PLACE["background"], dtype=int)
    indoor = np.zeros(shape, dtype=bool)
    in_car = np.zeros(shape, dtype=bool)
    ul = np.full(shape, np.nan)
    for i, segs in enumerate(per_person):
        for k, (a, b, xa, ya, xb, yb, pk, ind, car, u) in enumerate(segs):
            t0[i, k], t1[i, k] = a, b
            x0[i, k], y0[i, k], x1[i, k], y1[i, k] = xa, ya, xb, yb
            place[i, k] = PLACE[pk]
            indoor[i, k], in_car[i, k], ul[i, k] = ind, car, u
    s0, s1, mark = _sessions(day_rng(world, day, 5), n)
    return Day(key=day, kind=kind, rx=rx, has_700=has_700, high_loss=high_loss, depth=depth, o2i_noise=o2i_noise,
               home_x=home_x, home_y=home_y, t0=t0, t1=t1, x0=x0, y0=y0, x1=x1, y1=y1, place=place,
               indoor=indoor, in_car=in_car, ul=ul, s_start=s0, s_end=s1, s_mark=mark,
               daytype=daytype, level=level, events=events, fan=fan, fan_mark=fan_mark)


_DAYS: dict[tuple, Day] = {}


def day_for(world: World, day: str = "reference") -> Day:
    """The population of a day, drawn once per process (at most 9 days kept). Every caller goes through here,
    so Sim 1 and Sim 2 of a step see the same people."""
    key = (world.path, world.seed, day)
    if key not in _DAYS:
        if len(_DAYS) > 8:
            _DAYS.clear()
        _DAYS[key] = build_day(world, day)
    return _DAYS[key]
