"""Step-by-step comparison of the harness run and the load-only run: where they differ and why.

    python3 v3/tools/compare_runs.py <harness run dir> <load run dir> [--json out.json]

Per step: the cells each side has asleep, what the data held (the harness's block rules: fault feed, maintenance
schedule through its certified role, services and terminals), the load-only side's sleeps on faulty cells and in
maintenance windows, the geo twin's stranded / unserved users, and the running totals. The state shown at a step is
the one after its actions (post_kpis, as the dashboard shows it), else the observation.
"""
import json, sys
from collections import Counter
from pathlib import Path

SERVICES = ("blk.voice", "blk.priority", "blk.urllc", "blk.n1_only", "blk.co_coverage")


def load(d):
    return [json.loads(l) for l in open(Path(d) / "iterations.jsonl")]


def state(it):
    post = it.get("post_kpis") or {}
    return post if post.get("per_site") else it["pre_kpis"]


def main():
    H, B = load(sys.argv[1]), load(sys.argv[2])
    names = list(H[0]["pre_kpis"]["per_site"])
    nm = lambda cells: [names[c] for c in sorted(cells)]
    tot = Counter()
    rows = []
    for h, b in zip(H, B):
        tb = h["tool_blocks"]
        hits = tb.get("rule_hits") or {}
        faults = set(tb.get("fault_blocked") or [])
        maint = set(sum((v for v in (tb.get("role_blocked") or {}).values()), []))
        services = set(sum((hits.get(k, []) for k in SERVICES), []))
        sh, sb = state(h), state(b)
        hs = {i for i, v in enumerate(sh["per_site"].values()) if v.get("n1_sleeping")}
        bs = {i for i, v in enumerate(sb["per_site"].values()) if v.get("n1_sleeping")}
        gh, gb = sh.get("extra", {}).get("geo", {}), sb.get("extra", {}).get("geo", {})
        bad_f, bad_m = bs & faults, bs & maint
        # sleep orders sent to a cell with an active alarm (a cell whose alarm starts while it sleeps is the
        # harness's x.alarm_asleep exception, not an order); maintenance: steps asleep inside a window
        orders = lambda it: {a["cell_id"] for a in it.get("approved_actions") or [] if a.get("action") == "sleep"}
        h_fo, b_fo = orders(h) & faults, orders(b) & faults
        tot["h_fault_orders"] += len(h_fo); tot["b_fault_orders"] += len(b_fo)
        tot["h_maint"] += len(hs & maint); tot["b_maint"] += len(bad_m)
        tot["h_miss_asleep"] += bool(hs) and sh.get("avg_throughput_mbps", 99) < 5
        tot["b_miss_asleep"] += bool(bs) and sb.get("avg_throughput_mbps", 99) < 5
        tot["h_stranded"] += gh.get("stranded", 0); tot["b_stranded"] += gb.get("stranded", 0)
        tot["h_unserved"] += gh.get("unserved", 0); tot["b_unserved"] += gb.get("unserved", 0)
        wakes = [a for a in h.get("approved_actions") or [] if a.get("action") == "wake"]
        rows.append({
            "step": h["iteration"], "t": h["timestamp"][11:16],
            "h_asleep": len(hs), "b_asleep": len(bs),
            "held_fault": nm(faults - hs), "held_maint": nm(maint - hs), "held_services": nm(services - hs),
            "surge": bool(tb.get("surge_imminent")), "surge_wakes": nm(a["cell_id"] for a in wakes
                                                                       if "surge" in a.get("reason", "")),
            "deep": (h.get("ops") or {}).get("energy", {}).get("asleep_deep", 0),
            "b_fault_asleep": nm(bad_f), "b_maint_asleep": nm(bad_m), "b_fault_orders": nm(b_fo),
            "h_tp": sh.get("avg_throughput_mbps"), "b_tp": sb.get("avg_throughput_mbps"),
            "h_stranded": gh.get("stranded", 0), "b_stranded": gb.get("stranded", 0),
            "h_unserved": gh.get("unserved", 0), "b_unserved": gb.get("unserved", 0),
            "tot": dict(tot)})
    for r in rows:
        print(f"{r['step']:3d} {r['t']} H{r['h_asleep']:2d} B{r['b_asleep']:2d} deep {r['deep']:2d} "
              f"held F{r['held_fault']} M{r['held_maint']} S{r['held_services']} | B orders F{r['b_fault_orders']} "
              f"maint asleep {r['b_maint_asleep']} | str {r['h_stranded']}/{r['b_stranded']} uns {r['h_unserved']}/{r['b_unserved']}"
              f"{' SURGE ' + str(r['surge_wakes']) if r['surge_wakes'] else ''}")
    print(dict(tot))
    if "--json" in sys.argv:
        Path(sys.argv[sys.argv.index("--json") + 1]).write_text(json.dumps({"names": names, "rows": rows}, indent=1))


main()
