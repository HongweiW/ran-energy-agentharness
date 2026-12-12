"""The people of one day: who is where at any time, indoor or out, with which phone.

Role in the twin: the load of a cell is the people near it. A day's population is drawn once from
world.yaml (population, zones, devices): each person gets a kind (commuter, at home, student, inbound
commuter, visitor, driver), a home and a workplace, a phone and a building, and a schedule of
segments (where, from when to when). Day.at(t) gives everyone's position at time t, vectorised.

A segment goes from (x0, y0) at t0 to (x1, y1) at t1; a stay has the same start and end point. In
plan step 1 every segment is a stay: people change place between two steps without travelling.

Everything is drawn from the world seed and the day key, so the same day always has the same people.
"""
from __future__ import annotations

import math
import zlib
from dataclasses import dataclass

import numpy as np

from geo_twin.layout import World, Zone

PLACES = ("residential", "downtown", "office", "campus", "stadium", "park", "road", "background")
PLACE = {p: i for i, p in enumerate(PLACES)}
BACKGROUND_RADIUS_M = 1100.0
K_MAX = 10                       # segments per person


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

    @property
    def n(self) -> int:
        """Number of people in the day's population."""
        return len(self.kind)

    def at(self, t_h: float) -> State:
        """Everyone's state at t_h hours after midnight (0 <= t_h < 24)."""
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


def _schedule(kind: str, rng: np.random.Generator, places: _Places, home, work, world: World) -> list[tuple]:
    """The day's stays of one person: (t0, t1, (x, y, place, zone)). Gaps are times away from the area."""
    def away_to(kind_shares):
        """A place to go to for an outing."""
        return places.pick(kind_shares)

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


def build_day(world: World, day: str = "reference") -> Day:
    """Draw the population of one day from the world."""
    pop = world.population
    n = int(pop["size"])
    rng = day_rng(world, day, 1)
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

    shape = (n, K_MAX)
    t0 = np.full(shape, np.inf)
    t1 = np.full(shape, -np.inf)
    x0, y0, x1, y1 = (np.zeros(shape) for _ in range(4))
    place = np.full(shape, PLACE["background"], dtype=int)
    indoor = np.zeros(shape, dtype=bool)
    in_car = np.zeros(shape, dtype=bool)
    ul = np.full(shape, np.nan)
    home_x, home_y = np.zeros(n), np.zeros(n)
    for i in range(n):
        home = places.pick(pop["home_zones"])
        work = places.pick(pop["work_zones"])
        home_x[i], home_y[i] = home[0], home[1]
        segs = [s for s in _schedule(kinds[kind[i]], rng, places, home, work, world) if s[1] - s[0] > 1e-6]
        for k, (a, b, (x, y, pk, zone)) in enumerate(segs[:K_MAX]):
            t0[i, k], t1[i, k] = a, b
            x0[i, k] = x1[i, k] = x
            y0[i, k] = y1[i, k] = y
            place[i, k] = PLACE[pk]
            p_in = 0.95 if (x, y) == (home[0], home[1]) else (zone.indoor if zone else 0.8)
            in_car[i, k] = pk == "road"
            indoor[i, k] = (not in_car[i, k]) and rng.random() < p_in
            if zone is not None and zone.ul_mbps is not None:
                ul[i, k] = zone.ul_mbps
    return Day(key=day, kind=kind, rx=rx, has_700=has_700, high_loss=high_loss, depth=depth, o2i_noise=o2i_noise,
               home_x=home_x, home_y=home_y, t0=t0, t1=t1, x0=x0, y0=y0, x1=x1, y1=y1, place=place,
               indoor=indoor, in_car=in_car, ul=ul)


_DAYS: dict[tuple, Day] = {}


def day_for(world: World, day: str = "reference") -> Day:
    """The population of a day, drawn once per process."""
    key = (world.path, world.seed, day)
    if key not in _DAYS:
        if len(_DAYS) > 8:
            _DAYS.clear()
        _DAYS[key] = build_day(world, day)
    return _DAYS[key]
