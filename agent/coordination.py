"""
Coordination at scale (plan step 12, roadmap #10 steps 1-2): a coordinator over the clusters' loops, and the locks
that keep two automation functions from changing the same sector at once.

One loop per cluster (a group of sites; experiments/scale_day.py runs them in worker processes). Before each
step the coordinator gives every cluster:
  a budget   its share of the network-wide cap on new sleeps this step (agent/ops.OpsLayer.step_budget): the
             cap is split by each cluster's demand at the last step, regions behind their energy target first;
             the sleeps past it are held as coord.budget. Wakes are never capped.
  its locks  the sectors another automation function holds a conflicting lock on (AgentHarness.coord_locks):
             a sleep or cut there is refused as coord.locked. Wakes go: they only add capacity.
After the step the energy loop takes a lock on each sector it put to sleep and releases it on the wake, so the
other functions see it.

Conflicts follow the O-RAN conflict-mitigation pattern: each function declares the parameters it changes and
the quantities its changes move. Two functions conflict on a sector when they change the same parameter
(direct) or move the same quantity (indirect, e.g. load-balancing's cell offsets and energy saving's sleeps both
move the sector's load). A function takes a lock before a change and does not change a sector another
conflicting function holds.

Role in the harness: the layer above the per-cluster loops when the network is too big for one loop.
experiments/scale_day.py builds a LockTable and calls budgets() before every step; each cluster's DayLoop then
reads its budget through OpsLayer.step_budget (held sleeps logged as coord.budget) and its locks through
AgentHarness.coord_locks (refused sleeps and cuts logged as coord.locked). Without it, clusters would each
spend the whole network cap and the energy loop would fight load-balancing over the same sectors.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RApp:
    """An automation function as the coordinator sees it: its name, the parameters it changes and the
    quantities those changes move (the O-RAN conflict-mitigation declaration).
    """
    name: str
    changes: frozenset[str]          # the parameters it changes
    moves: frozenset[str]            # the quantities its changes move

    def conflicts(self, other: "RApp") -> bool:
        """True when the two functions change a common parameter (direct conflict) or move a common quantity
        (indirect conflict); a function never conflicts with itself.
        """
        return self.name != other.name and bool(self.changes & other.changes or self.moves & other.moves)


ENERGY = RApp("energy-saving", frozenset({"carrier_sleep", "rf_channels", "bandwidth"}),
              frozenset({"load", "coverage", "power"}))
# stand-ins for the functions a network runs next to it (experiments/scale_day.py)
MLB = RApp("load-balancing", frozenset({"cio"}), frozenset({"load"}))
MRO = RApp("mobility-robustness", frozenset({"handover_offset", "time_to_trigger"}), frozenset({"handovers"}))


@dataclass
class Lock:
    """One function's hold on one sector, from step `since` to step `until` (None: until released). The reason
    is shown in the coordination log record.
    """
    sector: str
    owner: RApp
    since: int
    until: int | None                # the last step it holds; None until released
    reason: str = ""


@dataclass
class LockTable:
    """The coordinator's lock table: at most one lock per (sector, owner)."""
    locks: dict[tuple[str, str], Lock] = field(default_factory=dict)

    def holder(self, sector: str, rapp: RApp, step: int) -> Lock | None:
        """A lock on the sector, active at step, of a function that conflicts with rapp."""
        for (sec, _), lk in self.locks.items():
            if sec == sector and lk.owner.conflicts(rapp) and lk.since <= step and (lk.until is None
                                                                                   or step <= lk.until):
                return lk
        return None

    def take(self, sector: str, rapp: RApp, step: int, until: int | None = None, reason: str = "") -> bool:
        """Take (or extend) rapp's lock on the sector; False when a conflicting function holds it."""
        if self.holder(sector, rapp, step) is not None:
            return False
        key = (sector, rapp.name)
        if key in self.locks:
            self.locks[key].until = until
        else:
            self.locks[key] = Lock(sector, rapp, step, until, reason)
        return True

    def release(self, sector: str, rapp: RApp) -> None:
        """Drop rapp's lock on the sector (the energy loop calls it when it wakes the sector's cell). No-op
        when there is none.
        """
        self.locks.pop((sector, rapp.name), None)

    def expire(self, step: int) -> None:
        """Drop the locks whose last step is before this one."""
        for key in [k for k, lk in self.locks.items() if lk.until is not None and lk.until < step]:
            del self.locks[key]

    def held(self, rapp: RApp, step: int) -> dict[str, Lock]:
        """{sector: lock} of the conflicting locks rapp must respect at this step."""
        out = {}
        for (sec, _), lk in self.locks.items():
            if lk.owner.conflicts(rapp) and lk.since <= step and (lk.until is None or step <= lk.until):
                out.setdefault(sec, lk)
        return out


def budgets(demand: dict[str, int], cap: int | None, priority: dict[str, int] | None = None) -> dict[str, int | None]:
    """Split the cap on new sleeps this step between the clusters. demand: each cluster's wish at the last step
    (its sleeps plus those held by the budget). Clusters with a higher priority (a region behind its energy
    target) are served first, then by demand; one at a time round the clusters, up to demand + 1 (room for new
    demand), then whatever is left round them all. None: no cap."""
    if cap is None:
        return {k: None for k in demand}
    order = sorted(demand, key=lambda k: (-(priority or {}).get(k, 0), -demand[k], k))
    out = {k: 0 for k in demand}
    left = cap
    while left > 0:
        moved = False
        for k in order:
            if left and out[k] < demand[k] + 1:
                out[k] += 1
                left -= 1
                moved = True
        if not moved:
            break
    i = 0
    while left > 0 and order:
        out[order[i % len(order)]] += 1
        left -= 1
        i += 1
    return out
