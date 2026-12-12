"""
Measured savings against a baseline (plan step 12, roadmap #10 step 3): measurement and verification after IPMVP
Option B (the affected equipment measured), with the statistics of ASHRAE Guideline 14.

  baseline    one or more days with nothing applied (governance recommend mode: the loop decides and logs what it
              would do), same network, same traffic profile.
  treatment   a day with the loop applying its decisions.
  meters      the server's power meters as the oCUDU backend logs them each step (pre_kpis / post_kpis
              extra.server_power, averaged over the metrics window): module_w is the whole Grace module, cpu_w the
              CPU cores (the DU's and CU-CP's compute, and whatever else runs on the server).
  power       each step's state, as it held for the step: the reading after the step's actions (post_kpis) when
              any were applied, else the reading at the start of the step (nothing changed in between).
  energy      each step stands for 15 minutes of the network's day: kWh = W x 0.25 h / 1000.

The baseline model is power = a + b x offered users, fitted by least squares on the baseline days. Offered users
(the traffic the network is asked to carry) is the independent variable because the loop's actions do not change
it, while served throughput and PRB use they do. The adjusted baseline of a treatment step is the model at that
step's offered users; the step's avoided energy is adjusted baseline - measured. The 90 % interval counts the
noise of the treatment's readings and of the fitted line, with the number of baseline points cut for the lag-1
autocorrelation of the residuals (ASHRAE Guideline 14), and, with two or more baseline days, the spread between
days: each baseline day's mean residual is one sample of a day's level, and the treatment day's level is one more
(Student t over the baseline days; with two days that term dominates). The report also fits on each baseline day
and predicts the others (an A/A check): nothing was applied on either, so what it shows is day-to-day drift.

Within the day: a second estimate fits every day at once with its own level (a day term), the offered users and
the cells asleep: power = a_day + b x users + c x asleep. c is the server's power per sleeping cell, and
-c x the treatment's asleep cell-steps x 15 min is the energy the sleeps avoided, with the day-to-day drift fitted
away. It rests on the users term, which the baseline days pin down (nothing sleeps there).

What is not measured: the radio units. The oCUDU server has none (the DU runs in test mode); the harness's energy
model (agent/ops.py, levers.yaml) gives the radio savings, reported next to the measurement as modelled.

    python -m agent.mv --baseline RUN [RUN ...] --treatment RUN [--grid-kg-per-kwh 0.25] [--write DIR]

Role in the harness: the "did it really save energy" check at the end of the chain, run offline after live
oCUDU days (baseline days in governance recommend mode, then a treatment day). agent/daily_report.py calls
report() when a day is given baseline days, so the NOC and management see the measured server saving with its
interval next to the radio saving the energy model claims. Nothing in the live loop reads it.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

STEP_H = 0.25
METERS = ("module_w", "cpu_w")
Z90 = 1.645
# ASHRAE Guideline 14 limits for a baseline model on hourly data
CV_RMSE_MAX, NMBE_MAX = 30.0, 10.0


def samples(run_dir: str | Path) -> list[dict]:
    """One row per step: time, offered users, cells asleep, each meter (W), modelled saving, price, QoS."""
    from tools.energy_pricing import query as price
    rows = sorted((json.loads(x) for x in Path(run_dir, "iterations.jsonl").read_text().splitlines()),
                  key=lambda r: r["iteration"])
    out = []
    for r in rows:
        pre, post = r.get("pre_kpis") or {}, r.get("post_kpis") or {}
        p = (post.get("extra") or {}).get("server_power") or (pre.get("extra") or {}).get("server_power") or {}
        users = (pre.get("extra") or {}).get("offered_users") or {}
        energy = ((r.get("ops") or {}).get("energy") or {})
        out.append({"step": r["iteration"], "timestamp": r["timestamp"], "offered_users": round(sum(users.values()), 1),
                    "asleep": (post or pre).get("sleeping_cells", 0),
                    **{m: p[m] for m in METERS if m in p},
                    "modelled_saved_kwh": float(energy.get("saved_kwh") or 0.0),
                    "price": price(pd.Timestamp(r["timestamp"]))["current_price_per_kwh"],
                    "applied": len(r.get("approved_actions") or []),
                    "recommended": len(r.get("recommended_actions") or []),
                    "qos_violated": bool(r.get("qos_violated")),
                    "throughput": (post or pre).get("avg_throughput_mbps")})
    return out


def fit(xs: list[float], ys: list[float]) -> dict:
    """y = a + b x by least squares, with the ASHRAE Guideline 14 fit statistics."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0
    a = my - b * mx
    res = [y - (a + b * x) for x, y in zip(xs, ys)]
    p = 2 if sxx > 0 else 1
    rmse = math.sqrt(sum(e * e for e in res) / max(1, n - p))
    sst = sum((y - my) ** 2 for y in ys)
    rho = (sum(res[i] * res[i - 1] for i in range(1, n)) / sum(e * e for e in res)) if n > 2 and any(res) else 0.0
    rho = max(0.0, min(0.95, rho))
    return {"a": a, "b": b, "n": n, "mean_x": mx, "mean_y": my, "sxx": sxx, "rmse": rmse,
            "r2": 1 - sum(e * e for e in res) / sst if sst > 0 else 0.0,
            "cv_rmse_pct": 100 * rmse / my if my else None,
            "nmbe_pct": 100 * sum(res) / ((n - p) * my) if my and n > p else None,
            "rho": rho, "n_eff": n * (1 - rho) / (1 + rho)}


def avoided(model: dict, xs: list[float], ys: list[float], prices: list[float] | None = None) -> dict:
    """The avoided energy over the steps (kWh) against the model, with its 90 % interval."""
    m = len(xs)
    base = [model["a"] + model["b"] * x for x in xs]
    kwh = sum(b - y for b, y in zip(base, ys)) * STEP_H / 1000
    base_kwh = sum(base) * STEP_H / 1000
    mean_x = sum(xs) / m
    s = model["rmse"]
    n_eff = max(2.0, model["n_eff"])
    infl = (1 + model["rho"]) / (1 - model["rho"])                 # the treatment's readings: same autocorrelation
    lever = (mean_x - model["mean_x"]) ** 2 / model["sxx"] if model["sxx"] > 0 else 0.0
    var_w = s * s * (m * infl + m * m * (1 / n_eff + lever))        # W^2 summed over the steps
    half = Z90 * math.sqrt(var_w) * STEP_H / 1000
    out = {"steps": m, "adjusted_baseline_kwh": round(base_kwh, 4), "measured_kwh": round(sum(ys) * STEP_H / 1000, 4),
           "avoided_kwh": round(kwh, 4), "ci90_kwh": round(half, 4),
           "avoided_pct": round(100 * kwh / base_kwh, 2) if base_kwh else None,
           "significant": abs(kwh) > half}
    if prices is not None:
        out["avoided_eur"] = round(sum((b - y) * STEP_H / 1000 * p for b, y, p in zip(base, ys, prices)), 4)
    return out


def day_term(model: dict, days: list[tuple[list[float], list[float]]], m: int) -> dict:
    """The 90 % half-width (kWh) a treatment day's own level adds, from the spread of the baseline days' mean
    residuals (Student t, k - 1 degrees of freedom): the treatment day's level and the mean of k days' levels."""
    k = len(days)
    if k < 2:
        return {"days": k, "sd_w": None, "half_kwh": 0.0}
    from scipy.stats import t as student_t
    means = [sum(y - (model["a"] + model["b"] * x) for x, y in zip(xs, ys)) / len(xs) for xs, ys in days]
    mu = sum(means) / k
    sd = math.sqrt(sum((v - mu) ** 2 for v in means) / (k - 1))
    half = student_t.ppf(0.95, k - 1) * sd * math.sqrt(1 + 1 / k) * m * STEP_H / 1000
    return {"days": k, "sd_w": round(sd, 3), "t": round(float(student_t.ppf(0.95, k - 1)), 3), "half_kwh": half}


def per_cell(days: list[list[dict]], treatment: list[dict], meter: str) -> dict | None:
    """Within-day estimate: power = a_day + b x users + c x asleep over every day at once. c (W per sleeping
    cell) with its 90 % interval, widened for the residuals' lag-1 autocorrelation; the energy the treatment's
    sleeps avoided. None when nothing slept."""
    all_days = [*days, treatment]
    asleep = sum(r["asleep"] for r in treatment if meter in r)
    if not asleep:
        return None
    rows, ys, day_of = [], [], []
    for j, d in enumerate(all_days):
        for r in d:
            if meter in r:
                rows.append([1.0 if i == j else 0.0 for i in range(len(all_days))] + [r["offered_users"], r["asleep"]])
                ys.append(r[meter])
                day_of.append(j)
    X, y = np.array(rows), np.array(ys)
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    e = y - X @ beta
    dof = max(1, len(y) - X.shape[1])
    cov = (e @ e / dof) * np.linalg.pinv(X.T @ X)
    pairs = [(e[i], e[i - 1]) for i in range(1, len(e)) if day_of[i] == day_of[i - 1]]
    rho = max(0.0, min(0.95, sum(a * b for a, b in pairs) / float(e @ e))) if pairs else 0.0
    se = math.sqrt(cov[-1, -1]) * math.sqrt((1 + rho) / (1 - rho))
    c = float(beta[-1])
    return {"w_per_asleep_cell": round(c, 3), "ci90_w": round(Z90 * se, 3), "rho": round(rho, 3),
            "w_per_user": round(float(beta[-2]), 4), "asleep_cell_steps": asleep,
            "avoided_kwh": round(-c * asleep * STEP_H / 1000, 4), "ci90_kwh": round(Z90 * se * asleep * STEP_H / 1000, 4),
            "significant": abs(c) > Z90 * se}


def report(baselines: list[str | Path], treatment: str | Path, grid_kg_per_kwh: float = 0.25,
           meters: tuple[str, ...] = METERS) -> dict:
    """The measured savings of one treatment day against the baseline days, per meter: the baseline model and
    whether it meets ASHRAE Guideline 14 (CV(RMSE), NMBE), the avoided kWh, euros and kg CO2e with a 90 %
    interval that includes the day-to-day term, the A/A checks between baseline days, the within-day per-cell
    estimate, and the energy model's radio saving for comparison.
    """
    base_days = {str(b): samples(b) for b in baselines}
    treat = samples(treatment)
    rep: dict = {"baselines": list(base_days), "treatment": str(treatment), "grid_kg_per_kwh": grid_kg_per_kwh,
                 "step_h": STEP_H, "meters": {}}
    tx = [r["offered_users"] for r in treat]
    for meter in meters:
        bx = [r["offered_users"] for d in base_days.values() for r in d if meter in r]
        by = [r[meter] for d in base_days.values() for r in d if meter in r]
        ok = [r for r in treat if meter in r]
        if len(bx) < 3 or not ok:
            continue
        model = fit(bx, by)
        res = avoided(model, [r["offered_users"] for r in ok], [r[meter] for r in ok], [r["price"] for r in ok])
        res["avoided_kg_co2e"] = round(res["avoided_kwh"] * grid_kg_per_kwh, 4)
        dt = day_term(model, [([r["offered_users"] for r in d if meter in r], [r[meter] for r in d if meter in r])
                              for d in base_days.values()], len(ok))
        res["ci90_within_kwh"] = res["ci90_kwh"]
        res["ci90_kwh"] = round(math.sqrt(res["ci90_within_kwh"] ** 2 + dt["half_kwh"] ** 2), 4)
        res["significant"] = abs(res["avoided_kwh"]) > res["ci90_kwh"]
        res["day_term"] = {**dt, "half_kwh": round(dt["half_kwh"], 4)}
        aa = []
        if len(base_days) > 1:                       # A/A: fit on one baseline day, predict another
            for i, (ni, di) in enumerate(base_days.items()):
                for j, (nj, dj) in enumerate(base_days.items()):
                    if i == j:
                        continue
                    mi = fit([r["offered_users"] for r in di if meter in r], [r[meter] for r in di if meter in r])
                    got = avoided(mi, [r["offered_users"] for r in dj if meter in r], [r[meter] for r in dj if meter in r])
                    aa.append({"fit_on": Path(ni).name, "predict": Path(nj).name, "avoided_kwh": got["avoided_kwh"],
                               "ci90_kwh": got["ci90_kwh"], "inside": not got["significant"]})
        rep["meters"][meter] = {
            "model": {k: round(v, 4) if isinstance(v, float) else v for k, v in model.items()},
            "fit_ok": (model["cv_rmse_pct"] is not None and model["cv_rmse_pct"] <= CV_RMSE_MAX
                       and abs(model["nmbe_pct"] or 0.0) <= NMBE_MAX),
            "savings": res, "aa_check": aa,
            "per_cell": per_cell(list(base_days.values()), treat, meter)}
    rep["modelled"] = {"radio_saved_kwh": round(sum(r["modelled_saved_kwh"] for r in treat), 3),
                       "source": "agent/ops.py energy model (radio units, levers.yaml)"}
    rep["service"] = {
        "treatment": {"qos_violated_steps": sum(r["qos_violated"] for r in treat),
                      "min_throughput_mbps": min((r["throughput"] for r in treat if r["throughput"] is not None),
                                                 default=None),
                      "asleep_cell_steps": sum(r["asleep"] for r in treat),
                      "actions_applied": sum(r["applied"] for r in treat)},
        "baseline": {"qos_violated_steps": sum(r["qos_violated"] for d in base_days.values() for r in d),
                     "actions_applied": sum(r["applied"] for d in base_days.values() for r in d),
                     "recommended": sum(r["recommended"] for d in base_days.values() for r in d)}}
    return rep


def to_markdown(rep: dict) -> str:
    """The report as a page for the operator."""
    names = {"module_w": "Server module (Grace)", "cpu_w": "CPU cores"}
    t = rep["service"]["treatment"]
    L = ["# Measured savings", "",
         f"Treatment `{Path(rep['treatment']).name}` against baseline "
         + ", ".join(f"`{Path(b).name}`" for b in rep["baselines"])
         + (f" (nothing applied there; {rep['service']['baseline']['recommended']} actions recommended)"
            if not rep["service"]["baseline"]["actions_applied"] else
            f" — **not a baseline: {rep['service']['baseline']['actions_applied']} actions were applied there**")
         + ". Each step stands for 15 minutes.", "",
         "| Meter | Adjusted baseline kWh | Measured kWh | Avoided kWh (90 % interval) | Avoided % | € | kg CO2e |"
         " Baseline fit |", "|---|---|---|---|---|---|---|---|"]
    for meter, m in rep["meters"].items():
        s, md = m["savings"], m["model"]
        fit_txt = (f"R² {md['r2']:.2f}, CV(RMSE) {md['cv_rmse_pct']:.1f} %, NMBE {md['nmbe_pct']:+.1f} %, "
                   f"n {md['n']} ({md['n_eff']:.0f} effective){'' if m['fit_ok'] else ', **outside ASHRAE 14**'}")
        L.append(f"| {names.get(meter, meter)} | {s['adjusted_baseline_kwh']:.3f} | {s['measured_kwh']:.3f} | "
                 f"{s['avoided_kwh']:+.3f} ± {s['ci90_kwh']:.3f}{'' if s['significant'] else ' (not significant)'} | "
                 f"{s['avoided_pct']:+.2f} | {s['avoided_eur']:+.4f} | {s['avoided_kg_co2e']:+.4f} | {fit_txt} |")
    dts = [(names.get(meter, meter), m["savings"].get("day_term") or {}) for meter, m in rep["meters"].items()]
    L += ["", f"Model: power = a + b × offered users, on the baseline days. CO2e at {rep['grid_kg_per_kwh']} kg/kWh "
          "(an assumption: set your grid's factor)."]
    if any(dt.get("sd_w") is not None for _, dt in dts):
        L.append("The interval includes the spread between days: " + "; ".join(
            f"{n}: the baseline days' levels differ by {dt['sd_w']} W (sd), ± {dt['half_kwh']:.3f} kWh with t = {dt['t']} "
            f"over {dt['days']} days" for n, dt in dts if dt.get("sd_w") is not None)
            + ". More baseline days narrow it.")
    L.append("")
    pcs = [(meter, m["per_cell"]) for meter, m in rep["meters"].items() if m.get("per_cell")]
    if pcs:
        L += ["Within the day (every day with its own level; power = a_day + b × users + c × cells asleep):", "",
              "| Meter | Per sleeping cell (90 %) | Asleep cell-steps | Avoided by the sleeps, kWh (90 %) |",
              "|---|---|---|---|"]
        for meter, pc in pcs:
            L.append(f"| {names.get(meter, meter)} | {pc['w_per_asleep_cell']:+.2f} ± {pc['ci90_w']:.2f} W | "
                     f"{pc['asleep_cell_steps']} | {pc['avoided_kwh']:+.3f} ± {pc['ci90_kwh']:.3f}"
                     f"{'' if pc['significant'] else ' (not significant)'} |")
        L.append("")
    aa = [(meter, x) for meter, m in rep["meters"].items() for x in m["aa_check"]]
    if aa:
        L += ["A/A check (fit on one baseline day, predict another; nothing was applied on either, so this is "
              "day-to-day drift; the interval here is the within-day one):", ""]
        L += [f"- {names.get(meter, meter)}: fit on `{x['fit_on']}`, `{x['predict']}` shows "
              f"{x['avoided_kwh']:+.3f} ± {x['ci90_kwh']:.3f} kWh, {'inside' if x['inside'] else '**outside**'} "
              f"its interval" for meter, x in aa]
        L.append("")
    L += [f"Modelled, not measured: {rep['modelled']['radio_saved_kwh']:.2f} kWh saved at the radio units "
          f"({rep['modelled']['source']}).", "",
          f"Service on the treatment day: {t['actions_applied']} actions applied, {t['asleep_cell_steps']} cell-steps "
          f"asleep, {t['qos_violated_steps']} steps below intent "
          f"(baseline days: {rep['service']['baseline']['qos_violated_steps']}), lowest mean throughput "
          f"{t['min_throughput_mbps']} Mbit/s.", ""]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> None:
    """CLI: print the M&V report as Markdown and, with --write, keep mv_report.json and MV_REPORT.md."""
    p = argparse.ArgumentParser(description="Measured savings of a treatment day against baseline days.")
    p.add_argument("--baseline", nargs="+", required=True)
    p.add_argument("--treatment", required=True)
    p.add_argument("--grid-kg-per-kwh", type=float, default=0.25)
    p.add_argument("--write", default=None, help="folder for mv_report.json and MV_REPORT.md")
    a = p.parse_args(argv)
    rep = report(a.baseline, a.treatment, a.grid_kg_per_kwh)
    md = to_markdown(rep)
    if a.write:
        out = Path(a.write)
        out.mkdir(parents=True, exist_ok=True)
        (out / "mv_report.json").write_text(json.dumps(rep, indent=1))
        (out / "MV_REPORT.md").write_text(md)
    print(md)


if __name__ == "__main__":
    main()
