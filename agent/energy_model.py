"""
Cell power model with sleep depths, for decisions in watts and euros.

Role in the harness: the second of the three commercial-operations features
(agent/ops.py). The demo scores energy as "share of N1 cells asleep", which
treats every sleep alike. A commercial energy-saving case is sized in kWh and
money, and most of the saving comes from deep sleep (radio unit powered
down), which is only usable when the cell is woken early enough: a deep
sleeping cell needs a warm-up before it carries traffic again.

The model, per N1 capacity cell (one sector carrier + its radio unit):

    awake        P_IDLE_W + LOAD_SLOPE_W × PRB load       (EARTH macro cell, as dashboard/runs.py)
    light sleep  P_LIGHT_W   carrier off, radio idle;     wake within the step
    deep sleep   P_DEEP_W    radio unit powered down;     wake takes deep_wake_lead_steps

plus a fixed switching energy per sleep/wake cycle (signalling, UE moves,
radio boot). The awake and light-sleep values are the EARTH figures the
dashboard already uses (Auer et al. 2011). The deep-sleep power, the
warm-up time and the switching energies are ASSUMPTIONS, set in
policies/energy/levers.yaml: the shape follows 3GPP TR 38.864 (Rel-18
network energy saving: deeper sleep, lower power, longer and costlier
transition), but TR 38.864 tabulates symbol-level sleep in milliseconds,
not cell switch-off over hours. Replace them with the vendor's figures for
the radio units in the field.

What is saved by a sleeping cell is counted as its idle power minus its
sleep power. The load-dependent part is assumed to move with the traffic to
the cells that absorb it, so it is neither saved nor spent.

The capacity levers (plan step 5; levers.yaml rf_channels, bandwidth) keep a
cell on air: an awake cell in a reduced option saves its states' saving_w.
Symbol shutdown is counted on its own line (symbol_kwh), not in saved_kwh:
the scheduler does it in every awake cell, the harness decides nothing.

Layout: PowerModel (parameters) → sleep-depth choice → per-step accounting →
episode totals for any logged run (runs without the ops layer are scored
with every sleep counted as light, which is what the demo's switch-off is).
"""
from __future__ import annotations

from dataclasses import dataclass

from agent.energy_policy import default_spec
from agent.energy_policy.levers import capacity_levers, option_of, symbol_saving_w

STEP_HOURS = 0.25   # one harness iteration = 15 minutes
_POW = default_spec().power()   # policies/energy/levers.yaml, carrier_sleep


@dataclass(frozen=True)
class PowerModel:
    """Per-cell power figures (W) and transition costs (kWh). Defaults from
    policies/energy/levers.yaml, which gives the source of each figure."""
    p_idle_w: float = _POW["p_idle_w"]                  # EARTH P0, awake at zero load
    load_slope_w: float = _POW["load_slope_w"]          # EARTH Δp·Pmax, extra at 100 % load
    p_light_w: float = _POW["p_light_w"]                # EARTH sleep mode
    p_deep_w: float = _POW["p_deep_w"]                  # assumption: RU powered down
    light_switch_kwh: float = _POW["light_switch_kwh"]  # assumption: one sleep/wake cycle, light
    deep_switch_kwh: float = _POW["deep_switch_kwh"]    # assumption: one cycle, deep
    deep_wake_lead_steps: int = _POW["deep_wake_lead_steps"]   # assumption: on air one step after its wake

    def sleep_power_w(self, depth: str) -> float:
        """Power of a sleeping cell at this depth."""
        return self.p_deep_w if depth == "deep" else self.p_light_w

    def switch_kwh(self, depth: str) -> float:
        """Energy of one sleep/wake cycle at this depth."""
        return self.deep_switch_kwh if depth == "deep" else self.light_switch_kwh

    def saving_kwh(self, depth: str, steps: float) -> float:
        """Net energy saved by sleeping a cell at this depth for `steps` steps
        rather than leaving it awake. Deep sleep spends its last lead steps
        warming up at idle power, so it saves nothing then."""
        if steps <= 0:
            return -self.switch_kwh(depth)
        lead = self.deep_wake_lead_steps if depth == "deep" else 0
        asleep = max(0.0, steps - lead)
        per_step = (self.p_idle_w - self.sleep_power_w(depth)) * STEP_HOURS / 1000.0
        return asleep * per_step - self.switch_kwh(depth)


def choose_depth(model: PowerModel, expected_steps: float, min_net_kwh: float = 0.0) -> tuple[str | None, dict]:
    """The sleep depth that saves the most over the expected sleep, or None
    when neither saves more than min_net_kwh. Returns (depth, savings by depth).

    expected_steps is how long the cell is expected to stay asleep, from the
    traffic forecast. A deep sleep must also fit its warm-up: it needs more
    expected steps than its lead time."""
    options = {"light": model.saving_kwh("light", expected_steps)}
    if expected_steps > model.deep_wake_lead_steps:
        options["deep"] = model.saving_kwh("deep", expected_steps)
    depth = max(options, key=options.get)
    if options[depth] <= min_net_kwh:
        return None, options
    return depth, options


def lever_energy(per_site: dict, changes: list[tuple[str, str]] = ()) -> dict:
    """The capacity levers' kWh in one step, from the measured state: each awake N1 cell's lever states
    (per_site n1_levers; none: full) and PRB load. changes: the (lever, state) changes applied this step.

    {"by_lever": {lever: kWh saved}, "switch_kwh": kWh spent on the changes, "symbol_kwh": what symbol
    shutdown saves in the awake cells, counted apart}."""
    spec = default_spec()
    levers = capacity_levers(spec)
    watts = {name: 0.0 for name in levers}
    symbol_w = 0.0
    for v in per_site.values():
        if v.get("n1_sleeping"):
            continue
        for name, state in option_of(spec, v.get("n1_levers") or {}).states:
            watts[name] += levers[name].states[state].saving_w
        symbol_w += symbol_saving_w(spec, float(v.get("n1_prb") or 0.0))
    spent = sum(levers[lv].states[st].switch_kwh for lv, st in changes if lv in levers)
    return {"by_lever": {k: w * STEP_HOURS / 1000.0 for k, w in watts.items()},
            "switch_kwh": spent, "symbol_kwh": symbol_w * STEP_HOURS / 1000.0}


def step_energy(model: PowerModel, asleep: dict[str, int], warming: int, switches: dict[str, int],
                price_per_kwh: float | None, levers: dict | None = None) -> dict:
    """Energy saved in one step against the same network all awake.

    asleep: {"light": n, "deep": n} cells asleep for the step; warming: deep
    cells booting (they draw idle power, so save nothing); switches: sleep
    cycles started this step by depth (their switching energy is charged
    when the sleep starts). levers: lever_energy() of the step, adding the
    capacity levers' saving (net of their changes) to saved_kwh, the saving
    by lever (by_lever, carrier_sleep included) and symbol_kwh."""
    saved = sum(n * (model.p_idle_w - model.sleep_power_w(d)) for d, n in asleep.items()) \
        * STEP_HOURS / 1000.0
    spent = sum(n * model.switch_kwh(d) for d, n in switches.items())
    net = saved - spent
    by_lever = {"carrier_sleep": net}
    if levers:
        by_lever.update(levers["by_lever"])
        lever_net = sum(levers["by_lever"].values()) - levers["switch_kwh"]
        spent += levers["switch_kwh"]
        net += lever_net
    out = {"asleep_light": asleep.get("light", 0), "asleep_deep": asleep.get("deep", 0),
           "warming": warming, "switch_kwh": round(spent, 4), "saved_kwh": round(net, 4)}
    if price_per_kwh is not None:
        out["saved_eur"] = round(net * price_per_kwh, 4)
    if levers:
        out["by_lever"] = {k: round(v, 4) for k, v in by_lever.items()}
        out["lever_switch_kwh"] = round(levers["switch_kwh"], 4)
        out["symbol_kwh"] = round(levers["symbol_kwh"], 4)
    return out


def episode_energy(iterations: list[dict], model: PowerModel | None = None) -> dict:
    """kWh and € saved over a logged run, against the same network all awake.

    Rows with an "ops" record (runs with the ops layer) are summed as
    logged. Other rows are scored as the demo's switch-off: every sleeping
    cell in light sleep, one light switching cost per applied sleep; and the
    capacity levers from the state (lever_energy). by_lever: kWh by lever
    (carrier_sleep net of its switching); symbol_kwh: symbol shutdown, apart."""
    from tools.energy_pricing import query as price_query

    model = model or PowerModel()
    kwh = eur = symbol = 0.0
    by_lever: dict[str, float] = {}
    deep_steps = light_steps = 0
    for it in iterations:
        ops = (it.get("ops") or {}).get("energy")
        if not ops:
            state = it.get("post_kpis") or it.get("pre_kpis") or {}
            n_asleep = state.get("sleeping_cells", 0)
            approved = it.get("approved_actions", [])
            n_sleeps = sum(1 for a in approved if a.get("action") == "sleep")
            changes = [(a["lever"], a["state"]) for a in approved if a.get("action") == "set"]
            price = price_query(it["timestamp"])["current_price_per_kwh"]
            ops = step_energy(model, {"light": n_asleep}, 0, {"light": n_sleeps}, price,
                              levers=lever_energy(state.get("per_site") or {}, changes))
        kwh += ops["saved_kwh"]
        eur += ops.get("saved_eur", 0.0)
        deep_steps += ops["asleep_deep"]
        light_steps += ops["asleep_light"]
        symbol += ops.get("symbol_kwh", 0.0)
        for k, v in (ops.get("by_lever") or {}).items():
            by_lever[k] = by_lever.get(k, 0.0) + v
    return {"saved_kwh": round(kwh, 3), "saved_eur": round(eur, 3),
            "deep_cell_hours": round(deep_steps * STEP_HOURS, 2),
            "light_cell_hours": round(light_steps * STEP_HOURS, 2),
            "by_lever": {k: round(v, 3) for k, v in by_lever.items()},
            "symbol_kwh": round(symbol, 3)}
