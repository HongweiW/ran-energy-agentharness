"""
Shadow replay before a policy change ships (plan step 11, roadmap #9 step 4).

    python -m agent.energy_policy shadow RUN [RUN ...] [--write]
    python -m agent.energy_policy shadow --memory DB [--days N] [--write]      # the store's last N days
    python -m agent.energy_policy shadow RUN ... --set prb_sleep_threshold=20   # a what-if, not written

Replays recorded days through the policy folder as it is now (with --policy / --set, through that instead),
open loop, and sets what it would have decided against what each day did:
  sleeps given up   sleeps the day made that the policy would not have had as candidates at that step; their
                    asleep hours in the log, the energy those saved (estimated at the day's own saving per
                    asleep cell-step), and how many of them the day then rolled back or saw breach
                    (a capacity cell asleep, its coverage cell over 85 % PRB or its users under intent)
  new sleeps        candidates the day did not have, at a step where the cell was awake; how many fell in
                    the hour before trouble in that sector in the log (a rollback, its users under intent or
                    its coverage cell over 85 % PRB): sleeping it then would have made that worse
  wakes             steps whose wakes (planned or required) differ
It is an estimate: the network follows the log, not the policy (agent/energy_policy/replay.py). What a
change does closed loop is measured by running it (experiments/ops_ab.py).

--write puts the report in policies/energy/replay_report.json and REPLAY_REPORT.md, with the folder's hash.
`python -m agent.energy_policy check` refuses the policy folder when the report's hash is not the folder's:
a change to the policy files ships with the replay report that shows what it changes.

Role in the harness: the release check of a policy change, run offline. __main__.py's `shadow` command replays
each day through replay.py and calls shadow_day() on it; `check` calls check_report(), so a policy folder
whose files no longer match its replay report is refused.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

COVERAGE_PRB_MAX = 85.0         # as experiments/ops_report.hidden_breaches
TROUBLE_STEPS = 4               # the hour after a new sleep
REPORT_JSON = "replay_report.json"
REPORT_MD = "REPLAY_REPORT.md"


def _trouble(k: dict, intent: float) -> bool:
    """True when a sector's KPIs show trouble: its coverage cell over 85 % PRB, or its users measured but
    under the intent.
    """
    return k.get("n12_prb", 0.0) > COVERAGE_PRB_MAX or 0.0 < k.get("avg_qos", 0.0) < intent


def shadow_day(run_dir: str | Path, rep: dict) -> dict:
    """The shadow estimates of one day from its log and its replay (replay(..., capture=True))."""
    run_dir = Path(run_dir)
    cfg = json.loads((run_dir / "run_config.json").read_text())
    intent = float(str(cfg.get("intent", "5")).split()[0])
    rows = sorted((json.loads(line) for line in (run_dir / "iterations.jsonl").read_text().splitlines()
                   if line.strip()), key=lambda r: r["iteration"])
    per = {s["iteration"]: s for s in rep.get("per_step") or []}
    episodes: list[dict] = []
    open_: dict[int, dict] = {}
    saved = asleep_steps = 0.0
    trouble: dict[int, set[int]] = {}           # iteration -> cells whose sector was in trouble (log)
    for r in rows:
        it = r["iteration"]
        names = sorted(((r.get("pre_kpis") or {}).get("per_site") or {}))
        for a in r.get("approved_actions") or []:
            c = int(a.get("cell_id", -1))
            if a.get("action") == "sleep":
                open_[c] = {"cell": c, "start": it, "steps": 0, "rolled_back": False, "breach": 0}
                episodes.append(open_[c])
            elif a.get("action") == "wake":
                open_.pop(c, None)
        o = r.get("ops") or {}
        rolled = {int(c) for c in o.get("rollback") or {}}
        for c in rolled:
            if c in open_:
                open_[c]["rolled_back"] = True
        saved += float((o.get("energy") or {}).get("saved_kwh") or 0.0)
        post = ((r.get("post_kpis") or r.get("pre_kpis") or {}).get("per_site") or {})
        trouble[it] = set(rolled)
        for j, n in enumerate(names):
            k = post.get(n) or {}
            if _trouble(k, intent):
                trouble[it].add(j)
            if k.get("n1_sleeping"):
                asleep_steps += 1
                if j in open_:
                    open_[j]["steps"] += 1
                    open_[j]["breach"] += _trouble(k, intent)
    per_step_kwh = saved / asleep_steps if asleep_steps else 0.0

    given_up = [e for e in episodes if e["start"] in per and e["cell"] not in per[e["start"]]["replayed_sleep_candidates"]]
    its = sorted(per)
    new = [(it, c) for it in its for c in sorted(set(per[it]["replayed_sleep_candidates"])
                                                 - set(per[it]["logged_sleep_candidates"]))]
    near = [(it, c) for it, c in new if any(c in trouble.get(it + k, ()) for k in range(1, TROUBLE_STEPS + 1))]
    wakes = sum(1 for it in its if per[it]["logged_wake_candidates"] != per[it]["replayed_wake_candidates"]
                or per[it]["logged_required_wake"] != per[it]["replayed_required_wake"])
    differing = {k: v for k, v in (rep.get("steps_differing") or {}).items() if v}
    return {
        "run": run_dir.name, "network": f"{cfg.get('backend', 'viavi')}{'-fake' if cfg.get('ocudu_fake') else ''}",
        "profile": cfg.get("traffic_profile", ""), "steps": rep.get("steps"), "compared": rep.get("compared"),
        "steps_differing": differing, "sleeps_logged": len(episodes),
        "given_up": len(given_up), "given_up_asleep_h": round(sum(e["steps"] for e in given_up) / 4, 2),
        "given_up_kwh_est": round(sum(e["steps"] for e in given_up) * per_step_kwh, 2),
        "given_up_rolled_back": sum(e["rolled_back"] for e in given_up),
        "given_up_breach_steps": sum(e["breach"] for e in given_up),
        "rolled_back_logged": sum(e["rolled_back"] for e in episodes),
        "new_sleeps": len(new), "new_near_trouble": len(near), "wake_steps_differing": wakes,
        "kwh_saved_logged": round(saved, 2),
    }


def totals(days: list[dict]) -> dict:
    """The days' figures summed, plus the number of days and of days on which the policy differs."""
    keys = ("sleeps_logged", "given_up", "given_up_asleep_h", "given_up_kwh_est", "given_up_rolled_back",
            "given_up_breach_steps", "rolled_back_logged", "new_sleeps", "new_near_trouble",
            "wake_steps_differing", "kwh_saved_logged")
    out = {k: round(sum(d[k] for d in days), 2) for k in keys}
    out["days"] = len(days)
    out["days_differing"] = sum(1 for d in days if d["steps_differing"])
    return out


def to_markdown(report: dict) -> str:
    """The report as REPLAY_REPORT.md: a verdict line and one table row per day plus the totals."""
    t = report["totals"]
    verdict = ("The policy makes the same decisions as the recorded days at every compared step."
               if not t["days_differing"] else
               f"The policy decides differently on {t['days_differing']} of {t['days']} days.")
    lines = [f"# Replay report: policy `{report['policy_hash']}`", "",
             f"Made {report['made']} by `python -m agent.energy_policy shadow --write` (agent/energy_policy/"
             "shadow.py): the policy folder replayed open loop on recorded days. An estimate: the network "
             "follows the log.", "", verdict, "",
             "| Day | Network | Profile | Steps differing | Sleeps (logged) | Given up | Asleep h given up | "
             "kWh given up (est.) | Given up: rolled back / breach steps | New sleeps | New near trouble | "
             "Wake steps differing |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for d in report["days"]:
        diff = ", ".join(f"{k} {v}" for k, v in d["steps_differing"].items()) or "none"
        lines.append(f"| {d['run']} | {d['network']} | {d['profile']} | {diff} | {d['sleeps_logged']} | "
                     f"{d['given_up']} | {d['given_up_asleep_h']} | {d['given_up_kwh_est']} | "
                     f"{d['given_up_rolled_back']} / {d['given_up_breach_steps']} | {d['new_sleeps']} | "
                     f"{d['new_near_trouble']} | {d['wake_steps_differing']} |")
    lines.append(f"| **{t['days']} days** | | | {t['days_differing']} differ | {t['sleeps_logged']} | "
                 f"{t['given_up']} | {t['given_up_asleep_h']} | {t['given_up_kwh_est']} | "
                 f"{t['given_up_rolled_back']} / {t['given_up_breach_steps']} | {t['new_sleeps']} | "
                 f"{t['new_near_trouble']} | {t['wake_steps_differing']} |")
    return "\n".join(lines) + "\n"


def report(days: list[dict], policy_hash: str) -> dict:
    """The report written next to the policy: its hash, when it was made, the days and their totals."""
    return {"policy_hash": policy_hash, "made": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": days, "totals": totals(days)}


def write(rep: dict, folder: Path) -> None:
    """Write the report as replay_report.json and REPLAY_REPORT.md into the policy folder."""
    (folder / REPORT_JSON).write_text(json.dumps(rep, indent=1) + "\n")
    (folder / REPORT_MD).write_text(to_markdown(rep))


def check_report(folder: Path, policy_hash: str) -> str | None:
    """A problem when the folder's replay report is missing or for other policy files, else None."""
    path = folder / REPORT_JSON
    try:
        shown = path.resolve().relative_to(Path(__file__).resolve().parent.parent.parent)
    except ValueError:
        shown = path
    if not path.exists():
        return (f"{shown} is missing: a policy change ships with its replay report "
                "(python -m agent.energy_policy shadow RUN ... --write)")
    have = json.loads(path.read_text()).get("policy_hash")
    if have != policy_hash:
        return (f"the policy files changed since their replay report (report {have}, files {policy_hash}): "
                "replay recorded days through them and write it (python -m agent.energy_policy shadow RUN ... "
                "--write)")
    return None
