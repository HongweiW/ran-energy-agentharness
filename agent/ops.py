"""
Commercial-operations layer: what a production energy-saving rApp does that
the demo's closed loop does not.

Challenge of the demo (2026-12-10). Compared with how operators run cell
switch-off in commercial networks, the harness differed in three ways, and
this module adds each as an opt-in layer around the unchanged loop:

1. CHANGE CONTROL. The demo switched up to 21 of 21 cells in one 15-minute
   step and woke them all in one step before a surge; on a single snapshot
   the rule baseline flipped cells 336 times a day. Operators cap the blast
   radius of each change, require the low load to persist before acting
   (hysteresis), keep a minimum dwell time between opposite switches (anti
   ping-pong), change at most one cell per site per step so any degradation
   can be traced to one change, and stagger mass wakes so a surge does not
   meet a signalling storm.

2. ENERGY IN WATTS, WITH SLEEP DEPTH. The demo scored "share of cells
   asleep". A business case is kWh and money, and the largest saving is deep
   sleep (radio unit powered down), which only pays when the cell can be
   woken early enough. Each sleep is given the depth that saves the most over
   the time the forecast expects it to last (agent/energy_model.py), sleeps
   that would not pay for their switch are held, deep cells are woken their
   warm-up time ahead of a surge, and a wake of a deep cell takes that
   warm-up: the cell is on air only one lead time later, even in an
   emergency. Every step logs kWh and € saved.

3. VERIFY, THEN ROLL BACK. The demo applied a change and logged the result;
   nothing checked it, and the intent was checked on the network MEAN, so a
   coverage cell at 95 % PRB behind a sleeping capacity cell went unseen.
   Here a sleep is pre-checked per sector on the Sim 1 prediction (coverage
   cell PRB, sector user throughput) and every sleeping cell is re-checked on
   each new measurement. A sector that breaches is rolled back (its cell
   woken at once, bypassing change control) and the cell is quarantined from
   energy saving for a while, as SON verification does.

Role in the harness: AgentHarness (agent/harness.py) holds one OpsLayer per
run when an ops config is given (--ops policies/ops_commercial.yaml) and
calls, per step: begin_step (verification on the new measurement), shape
(inside agent/context.assemble: filters and orders the sleep candidates,
staggers the surge wakes, picks depths), gate_wakes (deep warm-up, dwell on
the Planner's own wakes), precheck (on the Sim 1 KPIs) and end_step (state
and energy accounting, logged under "ops" in iterations.jsonl). Everything
is enforced in code, like the harness's other rules, so neither LLM can
bypass it. Without an ops config nothing changes.

Layout: OpsConfig (+ load_ops) → Shaped (one step's guidance) → OpsLayer.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

import pandas as pd
import yaml

from agent.energy_model import PowerModel, choose_depth, lever_energy, step_energy
from agent.energy_policy import default_spec

STEP_MINUTES = 15

# Defaults: policies/energy (parameters.yaml, the stages in rules.yaml, the
# carrier_sleep power in levers.yaml). policies/ops_commercial.yaml and
# --ops files override them for one run.
_SPEC = default_spec()
_P = _SPEC.defaults()
_POW = _SPEC.power()


@dataclass(frozen=True)
class OpsConfig:
    """The ops layer's settings. Defaults from policies/energy; each field is
    explained there (parameters.yaml, rules.yaml stages, levers.yaml)."""
    name: str = "commercial"
    # 1. change control (stage change_control)
    change_control: bool = _SPEC.stage_enabled("change_control")
    sleep_entry_steps: int = _P["sleep_entry_steps"]
    min_dwell_steps: int = _P["min_dwell_steps"]
    max_sleep_share_per_step: float = _P["max_sleep_share_per_step"]
    max_sleeps_per_site_per_step: int = _P["max_sleeps_per_site_per_step"]
    stagger_surge_wakes: bool = _SPEC.stage_enabled("stagger_wakes")
    # 2. energy and sleep depth (stage sleep_depth; power: levers.yaml carrier_sleep)
    energy_aware: bool = _SPEC.stage_enabled("sleep_depth")
    deep_sleep: bool = _POW["deep_sleep"]
    min_net_saving_kwh: float = _P["min_net_saving_kwh"]
    forecast_horizon_steps: int = _P["forecast_horizon_steps"]
    p_idle_w: float = _POW["p_idle_w"]
    load_slope_w: float = _POW["load_slope_w"]
    p_light_w: float = _POW["p_light_w"]
    p_deep_w: float = _POW["p_deep_w"]
    light_switch_kwh: float = _POW["light_switch_kwh"]
    deep_switch_kwh: float = _POW["deep_switch_kwh"]
    deep_wake_lead_steps: int = _POW["deep_wake_lead_steps"]
    deep_sleep_window: tuple = _P["deep_sleep_window"]
    # 3. verification and rollback (stage verification)
    verification: bool = _SPEC.stage_enabled("verification")
    coverage_prb_max: float = _P["coverage_prb_max"]
    sector_qos_floor: float = _P["sector_qos_floor"]
    quarantine_steps: int = _P["quarantine_steps"]

    def power_model(self) -> PowerModel:
        """The energy model (agent/energy_model.PowerModel) these figures describe; with deep sleep switched
        off, a deep sleep is priced as light.
        """
        return PowerModel(p_idle_w=self.p_idle_w, load_slope_w=self.load_slope_w,
                          p_light_w=self.p_light_w,
                          p_deep_w=self.p_deep_w if self.deep_sleep else self.p_light_w,
                          light_switch_kwh=self.light_switch_kwh, deep_switch_kwh=self.deep_switch_kwh,
                          deep_wake_lead_steps=self.deep_wake_lead_steps)


def load_ops(path: str | Path | None) -> OpsConfig | None:
    """The ops config in a YAML file; None (no ops layer) when path is None."""
    if path is None:
        return None
    data = yaml.safe_load(Path(path).read_text()) or {}
    known = {f.name for f in fields(OpsConfig)}
    unknown = set(data) - known - {"meta"}
    if unknown:
        raise ValueError(f"{path}: unknown ops fields {sorted(unknown)}")
    values = {k: v for k, v in data.items() if k in known}
    values.setdefault("name", Path(path).stem)
    cfg = replace(OpsConfig(), **values)
    cfg = replace(cfg, deep_sleep_window=tuple(cfg.deep_sleep_window))
    _SPEC.check_values({k: v for k, v in values.items() if k in _P}, str(path))   # bounds: parameters.yaml
    return cfg


@dataclass
class Shaped:
    """One step's guidance after the ops layer: what context.assemble shows and enforces."""
    sleep: list[int]
    wake: list[int]
    forced_wake: dict[int, str]           # cell -> reason (rollback, deep warm-up done)
    held: dict[int, str]                  # sleep candidates held back, with the reason
    wake_deferred: list[int]              # surge wakes left for a later step (stagger)
    depth: dict[int, str]                 # planned depth of each sleep
    expected_steps: int | None            # how long the forecast expects a sleep now to last
    held_rule: dict[int, str] = field(default_factory=dict)     # cell -> rule id (rules.yaml stages)
    forced_rule: dict[int, str] = field(default_factory=dict)

    def rule_hits(self) -> dict[str, list[int]]:
        """{rule id: cells} for the holds, staggered wakes and forced wakes of this step."""
        hits: dict[str, list[int]] = {}
        for c, rid in [*self.held_rule.items(), *self.forced_rule.items()]:
            hits.setdefault(rid, []).append(c)
        if self.wake_deferred:
            hits["wake.stagger"] = list(self.wake_deferred)
        return {k: sorted(v) for k, v in hits.items()}

    def lines(self) -> list[str]:
        """Prompt lines for the "### Pre-computed Action Guidance" section."""
        out = []
        if self.held:
            out.append("HELD by operations rules (do not sleep now): "
                       + "; ".join(f"cell {c}: {r}" for c, r in sorted(self.held.items())))
        if self.depth:
            by = {}
            for c, d in self.depth.items():
                by.setdefault(d, []).append(c)
            out.append("Sleep depth: " + ", ".join(f"{d} {sorted(cs)}" for d, cs in sorted(by.items()))
                       + (f" (forecast: asleep ~{self.expected_steps * STEP_MINUTES / 60:.1f} h)"
                          if self.expected_steps else ""))
        if self.wake_deferred:
            out.append(f"Surge wakes staggered: later steps wake {sorted(self.wake_deferred)}")
        if self.forced_wake:
            out.append(f"WAKE these cells (operations: rollback or warm-up done): {sorted(self.forced_wake)}")
            out += [f"  cell {c}: {r}" for c, r in sorted(self.forced_wake.items())]
        return out

    def to_dict(self) -> dict:
        """The shaped step as logged under ops.guidance: the SLEEP and WAKE lists, forced wakes, held cells
        with their reasons, deferred wakes, depths and the expected sleep length.
        """
        return {"sleep": self.sleep, "wake": self.wake,
                "forced_wake": {str(k): v for k, v in self.forced_wake.items()},
                "held": {str(k): v for k, v in self.held.items()},
                "wake_deferred": self.wake_deferred,
                "depth": {str(k): v for k, v in self.depth.items()},
                "expected_steps": self.expected_steps}


@dataclass
class OpsLayer:
    """The ops layer's state over one run (one per AgentHarness)."""
    cfg: OpsConfig
    intent_mbps: float
    step: int = 0
    timestamp: pd.Timestamp | None = None
    site_keys: list[str] = field(default_factory=list)       # per_site keys; index = cell_id
    streak: dict[int, int] = field(default_factory=dict)     # steps in a row as a sleep candidate
    last_change: dict[int, tuple[int, str]] = field(default_factory=dict)
    depth: dict[int, str] = field(default_factory=dict)      # sleeping cells' depth
    warming: dict[int, int] = field(default_factory=dict)    # deep cell -> step its warm-up ends
    quarantine: dict[int, tuple[int, str]] = field(default_factory=dict)  # cell -> (until step, why)
    rollback: dict[int, str] = field(default_factory=dict)   # this step's rollbacks
    shaped: Shaped | None = None
    _record: dict = field(default_factory=dict)
    _late: set = field(default_factory=set)
    sleep_ratio: dict[int, float] = field(default_factory=dict)   # load ratio when each cell went to sleep
    _ratio_now: float = 1.0
    # capacity levers (plan step 5): the step of each cell's last lever change, and cells whose cut
    # failed the pre-check (no new cut until the step given)
    lever_change: dict[int, int] = field(default_factory=dict)
    lever_hold: dict[int, tuple[int, str]] = field(default_factory=dict)
    # per-cell forecast (plan step 6, $per_cell): {cell: (ratio now, p50 ratios, p90 ratios, confident,
    # surge ratio: the network's or its sector's override)}
    # for the next forecast_horizon_steps, set by agent/context.assemble each step; None = network-wide
    forecast_cells: dict | None = None
    _ratio_cell: dict[int, float] = field(default_factory=dict)
    # structured intents (plan step 8, agent/intent.py): the floors active this step, [(intent id, floor,
    # its sectors)], set by the harness before begin_step. A floor is for an area's users: when any sector
    # of the area is under it, the area's sleeping cells are rolled back, and Sim 1 predicting one under it
    # rejects the area's new sleeps and cuts. A sector is also held to the stricter of its floors and
    # intent × sector_qos_floor on its own.
    floor_groups: list = field(default_factory=list)
    # memory (plan step 11, agent/memory.py): {cell: times of day its deep sleeps warmed up late on past
    # days} for the cells with $max_past_late_wakes of them, set by agent/context.assemble each step. A sleep
    # expected to last into one of those hours (within late_window_h) is light.
    late_hours: dict = field(default_factory=dict)
    late_window_h: float = 1.0
    # scale (plan step 12, agent/coordination.py): this cluster's share of the network-wide cap on new sleeps
    # this step, set by the coordinator before the step; None = no coordinator
    step_budget: int | None = None

    def __post_init__(self) -> None:
        """Build the energy model from the config once per run."""
        self.model = self.cfg.power_model()

    # ── helpers ──────────────────────────────────────────────────────────────
    def _site(self, cid: int) -> str:
        """The site name of a cell ("gNB02"), from its sector key; the cell id when unknown."""
        return self.site_keys[cid].split("/")[0] if cid < len(self.site_keys) else str(cid)

    def _late_ahead(self, c: int, steps: int | None) -> bool:
        """Memory: would a sleep of c starting now, expected to last `steps`, run into an hour its deep
        sleep warmed up late on past days?"""
        hours = self.late_hours.get(c)
        if not hours or self.timestamp is None:
            return False
        now = self.timestamp.hour + self.timestamp.minute / 60
        span = max(steps or 0, 1) * STEP_MINUTES / 60 + self.late_window_h
        return any((t - now) % 24 <= span for t in hours)

    def _sector(self, cid: int) -> str:
        """The sector key of a cell ("gNB02/C1"); the cell id when unknown."""
        return self.site_keys[cid] if cid < len(self.site_keys) else str(cid)

    def _floor(self, sector: str | None) -> tuple[float, str]:
        """The sector's floor and where it comes from: intent × sector_qos_floor, or its intent's own."""
        floor = self.intent_mbps * self.cfg.sector_qos_floor
        own = max((f for _, f, secs in self.floor_groups if sector in secs), default=0.0)
        return (own, " (its intent's floor)") if own > floor else (floor, "")

    def _area_breaches(self, per_site: dict) -> list[tuple[str, frozenset, str]]:
        """[(intent id, its sectors, why)] for each active floor some sector of its area is under."""
        out = []
        for iid, floor, secs in self.floor_groups:
            low = [(k, per_site[k]["avg_qos"]) for k in sorted(secs) if k in per_site
                   and per_site[k].get("ue_reports") and 0.0 < per_site[k].get("avg_qos", 0.0) < floor]
            if low:
                k, v = min(low, key=lambda kv: kv[1])
                out.append((iid, secs, f"intent {iid}: {k} users at {v:.2f} Mbps < {floor:g}"))
        return out

    def _breach(self, s: dict, sector: str | None = None) -> str | None:
        """Why a sector with its capacity cell asleep breaches, or None."""
        if s.get("n12_prb", 0.0) > self.cfg.coverage_prb_max:
            return f"coverage cell at {s['n12_prb']:.0f}% PRB > {self.cfg.coverage_prb_max:.0f}%"
        floor, src = self._floor(sector)
        if 0.0 < s.get("avg_qos", 0.0) < floor:
            return f"sector users at {s['avg_qos']:.2f} Mbps < {floor:.2f}{src}"
        return None

    def _cut_breach(self, s: dict, sector: str | None = None) -> str | None:
        """Why a sector whose capacity cell lost capacity to a lever breaches, or None: the cell itself
        near full, or the sector's users under the floor."""
        if s.get("n1_prb", 0.0) > self.cfg.coverage_prb_max:
            return f"capacity cell at {s['n1_prb']:.0f}% PRB > {self.cfg.coverage_prb_max:.0f}%"
        floor, src = self._floor(sector)
        if 0.0 < s.get("avg_qos", 0.0) < floor:
            return f"sector users at {s['avg_qos']:.2f} Mbps < {floor:.2f}{src}"
        return None

    def _dwell_left(self, cid: int, after: str) -> int:
        """Steps left before the cell may switch again after its last `after` switch."""
        if not self.cfg.change_control or cid not in self.last_change:
            return 0
        step, action = self.last_change[cid]
        return max(0, self.cfg.min_dwell_steps - (self.step - step)) if action == after else 0

    # ── 1. start of step: verify the measurement ─────────────────────────────
    def begin_step(self, iteration: int, timestamp, kpis: dict | None, sleeping: list[int]) -> None:
        """New measurement: reconcile state, verify every sleeping cell, plan rollbacks."""
        self.step, self.timestamp = iteration, pd.Timestamp(timestamp)
        self.rollback, self._record, self._late = {}, {}, set()
        per_site = (kpis or {}).get("per_site") or {}
        if per_site:
            self.site_keys = sorted(per_site)
        asleep = set(sleeping)
        self.depth = {c: d for c, d in self.depth.items() if c in asleep}
        for c in asleep - set(self.depth):
            self.depth[c] = "light"          # asleep before this run, or put to sleep by someone else
        self.warming = {c: s for c, s in self.warming.items() if c in asleep}
        self.sleep_ratio = {c: r for c, r in self.sleep_ratio.items() if c in asleep}
        if not self._in_deep_window(self.timestamp):
            to_light = sorted(c for c, d in self.depth.items() if d == "deep" and c not in self.warming)
            for c in to_light:          # radio back to standby: on air within a step again
                self.depth[c] = "light"
            if to_light:
                self._record["deep_to_light"] = to_light
        self.quarantine = {c: q for c, q in self.quarantine.items() if q[0] > self.step}
        self.lever_hold = {c: q for c, q in self.lever_hold.items() if q[0] > self.step}

        if not (self.cfg.verification and per_site):
            return
        for cid in sorted(asleep):
            if cid in self.warming or cid >= len(self.site_keys):
                continue
            why = self._breach(per_site[self.site_keys[cid]], self.site_keys[cid])
            if why:
                self.rollback[cid] = f"rollback: {why} in {self._sector(cid)}"
                self.quarantine[cid] = (self.step + self.cfg.quarantine_steps, "rolled back at step "
                                        f"{self.step} ({why})")
        for _, secs, why in self._area_breaches(per_site):
            for cid in sorted(asleep):
                if cid in self.rollback or cid in self.warming or cid >= len(self.site_keys) \
                        or self.site_keys[cid] not in secs:
                    continue
                self.rollback[cid] = f"rollback: {why}, {self._sector(cid)} is in its area"
                self.quarantine[cid] = (self.step + self.cfg.quarantine_steps, "rolled back at step "
                                        f"{self.step} ({why})")

    # ── 2. guidance: change control, depth, stagger ──────────────────────────
    def _ratios(self) -> tuple[float, list[float]]:
        """The forecast load ratio now and at each of the next forecast_horizon_steps
        steps (the harness's own forecast looks only 3 steps ahead)."""
        from tools.traffic_prediction import query as forecast
        f = forecast(timestamp=self.timestamp, horizon=self.cfg.forecast_horizon_steps)
        return f["current"]["ue_ratio"], [s["ue_ratio"] for s in f["forecast"]]

    @staticmethod
    def _sleep_end(ratios: list[float], base: float, surge_ratio: float) -> int:
        """Steps from now until the load reaches surge_ratio × base, the load
        at which a cell put to sleep at `base` must be awake again.

        Measured from the load when the cell went to sleep, not from the
        current step: the harness's surge test compares neighbouring steps,
        so a slow rise (weekend: 0.6, 0.8, 1.0...) never counts as a surge
        and the cells stay asleep until QoS breaks and all wake at once."""
        for k, r in enumerate(ratios, start=1):
            if r >= surge_ratio * base:
                return k
        return len(ratios) + 1

    def _cap(self, n_cells: int) -> int:
        """Most sleeps, or planned wakes, in one step."""
        return max(1, math.ceil(self.cfg.max_sleep_share_per_step * n_cells))

    def _in_deep_window(self, ts: pd.Timestamp) -> bool:
        """Whether the time falls in the deep-sleep window (it may wrap midnight)."""
        start, end = self.cfg.deep_sleep_window
        h = ts.hour + ts.minute / 60
        return start <= h < end if start <= end else (h >= start or h < end)

    def _lead(self, c: int) -> int:
        """The steps a cell needs to come back on air: the deep warm-up for a deep sleeper, else 0."""
        return self.model.deep_wake_lead_steps if self.depth.get(c) == "deep" else 0

    def shape(self, cell_ids: list[int], raw_sleep: list[int], raw_wake: list[int],
              surge_step: int | None, utilization: dict[int, float], sleeping: set[int],
              surge_ratio: float, n12_prb: dict[int, float] | None = None,
              due_now: set[int] | None = None) -> Shaped:
        """Turn the harness's raw candidates into what may happen this step. due_now: the planned wakes
        that do not come from the forecast (a coverage cell over its limit, a sector under its floor, a
        rollback hour on past days): the staggered schedule knows only the forecast's deadlines, and
        these go at once."""
        cfg = self.cfg
        raw = set(raw_sleep)
        for c in cell_ids:
            self.streak[c] = self.streak.get(c, 0) + 1 if c in raw else 0
        cap = self._cap(len(cell_ids))

        held: dict[int, str] = {}
        held_rule: dict[int, str] = {}

        def hold(c: int, rule_id: str, why: str) -> None:
            """Hold a sleep candidate back this step, with the rule id and the reason that are logged and
            shown to the Planner.
            """
            held[c], held_rule[c] = why, rule_id

        ok: list[int] = []
        for c in raw_sleep:
            if c in self.quarantine:
                hold(c, "cc.quarantine", f"quarantined until step {self.quarantine[c][0]} ({self.quarantine[c][1]})")
            elif left := self._dwell_left(c, "wake"):
                hold(c, "cc.dwell", f"dwell: woken {cfg.min_dwell_steps - left} step(s) ago, {left} more")
            elif cfg.change_control and self.streak[c] < cfg.sleep_entry_steps:
                hold(c, "cc.hysteresis", f"hysteresis: qualified {self.streak[c]}/{cfg.sleep_entry_steps} steps")
            else:
                ok.append(c)

        now_ratio, ratios = self._ratios()
        self._ratio_now = now_ratio
        end_now = self._sleep_end(ratios, now_ratio, surge_ratio)     # a sleep started now ends here
        # Per cell ($per_cell): each cell's own forecast; a cell on the network's schedule gets the same
        fc = self.forecast_cells

        def path(c: int) -> tuple[float, list[float]]:
            """A cell's forecast: (ratio now, the next ratios), its own with $per_cell, else the network's."""
            return (fc[c][0], fc[c][1]) if fc and c in fc else (now_ratio, ratios)

        def sr(c: int) -> float:
            """The surge ratio that ends a sleep of this cell: its own with $per_cell, else the network's."""
            return fc[c][4] if fc and c in fc else surge_ratio

        def end_of(c: int) -> int:
            """The step at which a sleep of this cell started now is expected to end (the forecast's surge).
            """
            return self._sleep_end(path(c)[1], path(c)[0], sr(c))
        self._ratio_cell = {c: path(c)[0] for c in cell_ids} if fc else {}

        # Forced wakes: rollbacks, and deep cells whose warm-up is over
        forced = dict(self.rollback)
        forced_rule = {c: "verify.rollback" for c in forced}
        for c, ready in self.warming.items():
            if ready <= self.step:
                forced[c], forced_rule[c] = "deep warm-up done: back on air", "depth.warmup"

        # Planned wakes. Each sleeping cell has a deadline: the last step its
        # wake can be issued to be on air before the load passes surge_ratio ×
        # its load at sleep (deep cells their warm-up earlier). With change
        # control, wakes are issued earliest-deadline first, at most `cap` per
        # step except what can no longer wait (cells due now always go).
        asleep = [c for c in sorted(sleeping) if c not in self.warming and c not in forced]
        wake = [c for c in raw_wake if c not in self.warming and c not in forced]
        deferred: list[int] = []
        need = 0
        if cfg.change_control and cfg.stagger_surge_wakes and asleep:
            dl = {c: self._sleep_end(path(c)[1], self.sleep_ratio.get(c, path(c)[0]), sr(c)) - 1
                  - self._lead(c) for c in asleep}
            for d in sorted(set(dl.values())):
                need = max(need, sum(1 for v in dl.values() if v <= d) - cap * max(d, 0))
            order = sorted(asleep, key=lambda c: (dl[c], -(n12_prb or {}).get(c, 0.0), c))
            now = order[:need]
            self._late = {c for c in now if dl[c] < 0}     # due before its warm-up could end
            deferred = sorted(c for c in order[need:] if dl[c] < self.cfg.forecast_horizon_steps)  \
                if need else []
            reactive = {c for c in (due_now or ()) if c in raw_wake and c in asleep}
            wake = sorted(set(now) | reactive)
            deferred = [c for c in deferred if c not in reactive]

        # Hold new sleeps while a wake ramp runs, or when they would end inside the dwell. Per cell:
        # the ramp holds the sites it wakes cells at, and each cell's own sleep end counts
        if cfg.change_control and ok and fc:
            ramp_sites = {self._site(c) for c in wake + deferred} if need else set()
            keep = []
            for c in ok:
                if self._site(c) in ramp_sites:
                    hold(c, "cc.wake_ramp", f"wake ramp under way at {self._site(c)}: no new sleeps there")
                elif end_of(c) - 1 < cfg.min_dwell_steps:
                    hold(c, "cc.short_sleep", f"sleep would end within the {cfg.min_dwell_steps}-step dwell "
                                              f"(this cell's load × {sr(c):g} in {end_of(c)} steps)")
                else:
                    keep.append(c)
            ok = keep
        elif cfg.change_control and ok:
            short = end_now - 1 < cfg.min_dwell_steps
            if need or short:
                for c in ok:
                    if need:
                        hold(c, "cc.wake_ramp", "wake ramp under way: no new sleeps")
                    else:
                        hold(c, "cc.short_sleep", f"sleep would end within the {cfg.min_dwell_steps}-step dwell "
                                                  f"(load × {surge_ratio:g} in {end_now} steps)")
                ok = []

        depth: dict[int, str] = {}
        expected = None
        mem_light: set[int] = set()       # deep allowed, light by memory
        if cfg.energy_aware and ok and fc:
            expected = end_now - 1
            light_only = replace(self.model, deep_wake_lead_steps=10 ** 6)
            for c in list(ok):
                exp_c = end_of(c) - 1
                d = None
                # deep only in the window, while the forecast is confident, and if it pays off even
                # when the load follows the forecast's p90 (the sleep may end sooner)
                if self._in_deep_window(self.timestamp) and (c not in fc or fc[c][3]):
                    p90 = fc[c][2] if c in fc else ratios
                    d, _ = choose_depth(self.model, self._sleep_end(p90, path(c)[0], sr(c)) - 1,
                                        cfg.min_net_saving_kwh)
                    d = d if d == "deep" else None
                    if d and self._late_ahead(c, exp_c):        # memory: it warmed up late at those hours
                        mem_light.add(c)
                        d = None
                if d is None:
                    d, savings = choose_depth(light_only, exp_c, cfg.min_net_saving_kwh)
                if d is None:
                    hold(c, "depth.not_worth",
                         f"not worth it: asleep ~{exp_c * STEP_MINUTES} min saves {max(savings.values()):.3f} kWh")
                    ok.remove(c)
                else:
                    depth[c] = d
        elif cfg.energy_aware and ok:
            expected = end_now - 1
            if self._in_deep_window(self.timestamp):
                d, savings = choose_depth(self.model, expected, cfg.min_net_saving_kwh)
            else:                       # no deep sleep outside the window: rule its warm-up out
                d, savings = choose_depth(replace(self.model, deep_wake_lead_steps=10 ** 6), expected,
                                          cfg.min_net_saving_kwh)
            if d is None:
                for c in ok:
                    hold(c, "depth.not_worth",
                         f"not worth it: asleep ~{expected * STEP_MINUTES} min saves {max(savings.values()):.3f} kWh")
                ok = []
            else:
                depth = {c: d for c in ok}
                late = {c for c in ok if self._late_ahead(c, expected)} if d == "deep" else set()
                if late:                                          # memory: these sleep light, if worth it
                    dl, sl = choose_depth(replace(self.model, deep_wake_lead_steps=10 ** 6), expected,
                                          cfg.min_net_saving_kwh)
                    mem_light |= late
                    for c in sorted(late):
                        if dl is None:
                            hold(c, "depth.not_worth", f"not worth it light (deep warmed up late here on past "
                                                       f"days): saves {max(sl.values()):.3f} kWh")
                            ok.remove(c)
                            del depth[c]
                        else:
                            depth[c] = dl

        budget = self.step_budget
        if (cfg.change_control or budget is not None) and ok:
            per_site: dict[str, int] = {}
            chosen = []
            limit = cap if cfg.change_control else len(ok)
            for c in sorted(ok, key=lambda c: (utilization.get(c, 0.0), c)):   # coldest first
                site = self._site(c)
                if budget is not None and len(chosen) >= budget and len(chosen) < limit:
                    hold(c, "coord.budget", f"network-wide cap: this cluster's share is {budget} new sleeps "
                                            f"this step")
                elif len(chosen) >= limit:
                    hold(c, "cc.rate_limit", f"rate limit: {cap} sleeps per step")
                elif cfg.change_control and per_site.get(site, 0) >= cfg.max_sleeps_per_site_per_step:
                    hold(c, "cc.site_limit", f"one change per site per step ({site})")
                else:
                    chosen.append(c)
                    per_site[site] = per_site.get(site, 0) + 1
            ok = sorted(chosen)
            depth = {c: depth[c] for c in ok if c in depth}

        light = sorted(c for c in mem_light if depth.get(c) == "light")
        if light:
            self._record["memory_light"] = light      # deep would have been allowed: light by memory
        self.shaped = Shaped(sleep=sorted(ok), wake=wake, forced_wake=forced, held=held,
                             wake_deferred=deferred, depth=depth, expected_steps=expected,
                             held_rule=held_rule, forced_rule=forced_rule)
        return self.shaped

    # ── 3. before Sim 1: wakes take their warm-up; dwell on the Planner's wakes
    def gate_wakes(self, proposed: list[dict], harness_wakes: set[int],
                   urgent: set[int] | None = None) -> tuple[list[dict], list[dict]]:
        """Returns (actions to test and apply now, wakes held back with the reason).

        A wake of a deep sleeping cell starts its warm-up instead: the cell
        is woken in the network deep_wake_lead_steps later (as a forced
        wake). A wake the Planner added on its own is held during the dwell
        after the cell's sleep; the harness's wakes (surge, QoS, rollback,
        must be on air) never are. urgent: cells needed on air now (QoS wake,
        rollback): a deep one among them is logged as a late wake."""
        kept, held = [], []
        ready = {c for c, s in self.warming.items() if s <= self.step}
        for a in proposed:
            c = a["cell_id"]
            if a["action"] != "wake":
                kept.append(a)
                continue
            if c in self.warming and c not in ready:
                held.append({**a, "reason": f"deep warm-up in progress, on air at step {self.warming[c]}",
                             "rule_id": "depth.warmup"})
            elif self.depth.get(c) == "deep" and c not in ready and self.model.deep_wake_lead_steps > 0:
                self.warming[c] = self.step + self.model.deep_wake_lead_steps
                self._record.setdefault("deep_wakes_started", []).append(c)
                if c in self._late or c in (urgent or set()) or c in self.rollback:
                    self._record.setdefault("late_wakes", []).append(c)   # needed now, on air later
                held.append({**a, "reason": f"deep warm-up started, on air at step {self.warming[c]}",
                             "rule_id": "depth.warmup"})
            elif c not in harness_wakes and (left := self._dwell_left(c, "sleep")) \
                    and c not in self.rollback:
                held.append({**a, "reason": f"dwell: asleep {self.cfg.min_dwell_steps - left} step(s), "
                                            f"Planner wake held {left} more", "rule_id": "cc.planner_wake_dwell"})
            else:
                kept.append(a)
        if held:
            self._record["wakes_held"] = held
        return kept, held

    def gate_levers(self, proposed: list[dict]) -> list[dict]:
        """Hold capacity cuts (lever actions with reduce) on a cell whose levers changed less than
        min_dwell_steps ago, or whose last cut failed the pre-check. Restores always go."""
        kept, held = [], []
        for a in proposed:
            c = a["cell_id"]
            why = None
            if a["action"] == "set" and a.get("reduce"):
                if c in self.lever_hold:
                    why = ("verify.lever_hold", f"cut held until step {self.lever_hold[c][0]}: {self.lever_hold[c][1]}")
                elif self.cfg.change_control and c in self.lever_change:
                    left = self.cfg.min_dwell_steps - (self.step - self.lever_change[c])
                    if left > 0:
                        why = ("cc.lever_dwell", f"dwell: capacity changed {self.step - self.lever_change[c]} "
                                                 f"step(s) ago, cut held {left} more")
            if why:
                held.append({**a, "rule_id": why[0], "reason": why[1]})
            else:
                kept.append(a)
        if held:
            self._record["levers_held"] = held
        return kept

    # ── 4. after Sim 1: per-sector pre-check of the sleeps ───────────────────
    def precheck(self, proposed: list[dict], sim1_kpis: dict | None) -> tuple[list[dict], list[dict]]:
        """Reject sleeps, and capacity cuts, whose own sector breaches in the Sim 1 prediction. The
        rejected come back as the actions, with the reason."""
        per_site = (sim1_kpis or {}).get("per_site") or {}
        if not (self.cfg.verification and per_site):
            return proposed, []
        keys = sorted(per_site)
        areas = self._area_breaches(per_site)
        kept, rejected = [], []
        for a in proposed:
            c = a["cell_id"]
            why = None
            if c < len(keys):
                if a["action"] == "sleep":
                    why = self._breach(per_site[keys[c]], keys[c])
                elif a["action"] == "set" and a.get("reduce"):
                    why = self._cut_breach(per_site[keys[c]], keys[c])
                if why is None and a["action"] in ("sleep", "set") and (a["action"] == "sleep" or a.get("reduce")):
                    why = next((w for _, secs, w in areas if keys[c] in secs), None)
            if why:
                rejected.append({**a, "reason": f"verification pre-check: Sim 1 predicts {why} in {keys[c]}"})
                hold = (self.step + self.cfg.min_dwell_steps, f"pre-check at step {self.step}: {why}")
                if a["action"] == "sleep":
                    self.quarantine[c] = hold
                else:
                    self.lever_hold[c] = hold
            else:
                kept.append(a)
        if rejected:
            self._record["precheck_rejected"] = list(dict.fromkeys(r["cell_id"] for r in rejected))
        return kept, rejected

    # ── 5. end of step: state and energy ─────────────────────────────────────
    def end_step(self, approved: list[dict], state_kpis: dict | None, price_per_kwh: float | None) -> dict:
        """Record what was applied; return the step's "ops" log record."""
        switches: dict[str, int] = {}
        changes: list[tuple[str, str]] = []
        plan = self.shaped.depth if self.shaped else {}
        for a in approved:
            c = a["cell_id"]
            if a["action"] == "set":                 # a capacity lever: no sleep state changes
                self.lever_change[c] = self.step
                changes.append((a["lever"], a["state"]))
                continue
            self.last_change[c] = (self.step, a["action"])
            if a["action"] == "sleep":
                d = plan.get(c, "light")
                self.depth[c] = d
                self.sleep_ratio[c] = self._ratio_cell.get(c, self._ratio_now)
                switches[d] = switches.get(d, 0) + 1
            else:
                self.depth.pop(c, None)
                self.warming.pop(c, None)
                self.sleep_ratio.pop(c, None)
        per_site = (state_kpis or {}).get("per_site") or {}
        keys = sorted(per_site)
        asleep_now = {i for i, k in enumerate(keys) if per_site[k].get("n1_sleeping")}
        warming = len(asleep_now & set(self.warming))
        by_depth: dict[str, int] = {}
        for c in asleep_now - set(self.warming):
            d = self.depth.get(c, "light")
            by_depth[d] = by_depth.get(d, 0) + 1
        rec = dict(self._record)
        rec["energy"] = step_energy(self.model, by_depth, warming, switches, price_per_kwh,
                                    levers=lever_energy(per_site, changes))
        if self.rollback:
            rec["rollback"] = {str(c): r for c, r in self.rollback.items()}
        if self.shaped:
            rec["guidance"] = self.shaped.to_dict()
        rec["quarantined"] = sorted(self.quarantine)
        return rec


def config_dict(cfg: OpsConfig | None) -> dict | None:
    """The config as recorded in run_config.json."""
    return asdict(cfg) if cfg else None
