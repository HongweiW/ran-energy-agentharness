"""
Shared helpers for all experiment runners.

- LLM factory (reads .env, same pattern as the PoC)
- VIAVI RSG simulation wrappers (Sim 1 test, Sim 2 apply)
- Output logging helpers

Role in the blueprint: the plumbing every experimental condition shares, so
the conditions differ only in their decision logic. It provides the models
(get_llm, get_validator_llm), the digital twin (connect_scenario returns
VIAVI's Scenario or mock_rsg's, make_sim_fns turns it into the Sim 1 / Sim 2
callbacks AgentHarness takes; with RAN_BACKEND=ocudu it is a real oCUDU
network, see ocudu_rsg/), the 24 h traffic schedule (_TRAFFIC_PROFILES),
the KPI table the Planner reads (_kpi_to_text_viavi), RSG outage handling
(with_rsg_retries) and the run folder layout under output/ (run_config.json,
iterations.jsonl, summary.csv) that reward.py, mock_rsg/calibrate.py and the
analysis notebook read. --resume support (load_resume, Resume) also lives here.

Layout: CML job args → LLM factory → RSG connection → traffic profiles and
retries → KPI extraction → per-iteration sim wrappers (make_sim_fns) →
resume → continuous-sim variant → KPI formatting → output helpers.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from datetime import datetime

import pandas as pd
import requests
from dotenv import load_dotenv, find_dotenv
from langchain_openai import ChatOpenAI

# ── paths ─────────────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent.parent
OUTPUT_DIR   = PROJECT_ROOT / "output"


# ── CML job arguments helper ──────────────────────────────────────────────────

def apply_job_arguments() -> None:
    """Inject CML's JOB_ARGUMENTS env var into sys.argv.

    CML's PBJ Workbench passes the job Arguments field as the JOB_ARGUMENTS
    environment variable rather than directly into sys.argv, so argparse never
    sees them unless we do this explicitly.  Call once at the top of main().
    """
    import shlex
    job_args = os.getenv("JOB_ARGUMENTS", "").strip()
    if job_args:
        sys.argv.extend(shlex.split(job_args))


# ── LLM factory ──────────────────────────────────────────────────────────────

def get_llm(model: str | None = None, api_base: str | None = None,
            timeout: float | None = None) -> ChatOpenAI:
    """The Planner (and default Validator) model on Cloudera AI Inference.

    Uses the OpenAI-compatible endpoint CDSW_API_URL with model LLM_MODEL
    unless overridden. AUTH_MODE=jwt (default) takes the CML session token
    from /tmp/jwt and falls back to CDSW_API_KEY; AUTH_MODE=local is a
    local vLLM server (e.g. Nemotron from MWC27 scripts/llm.sh at
    http://localhost:8000/v1), which needs no key; any other mode uses
    CDSW_API_KEY. Exits the process when no key is found. temperature=0.1
    keeps runs close to repeatable. LLM_MAX_TOKENS (default 4096) caps the
    reply: a reasoning model that thinks in the content needs more.

    timeout: seconds per request (default LLM_TIMEOUT or 120); reasoning models can need more.
    LLM_LOCAL=1 in the environment: get_local_llm instead (a local server that needs no key)."""
    if os.getenv("LLM_LOCAL", "").strip() == "1":
        return get_local_llm(model, api_base, timeout)
    load_dotenv(find_dotenv(), override=True)
    auth_mode = os.getenv("AUTH_MODE", "jwt").strip().lower()

    if auth_mode == "jwt":
        try:
            import json as _json
            token = _json.load(open("/tmp/jwt")).get("access_token", "").strip()
            if token:
                api_key = token
            else:
                raise ValueError
        except Exception:
            api_key = os.getenv("CDSW_API_KEY", "").strip()
    elif auth_mode in ("local", "none"):
        api_key = os.getenv("CDSW_API_KEY", "").strip() or "EMPTY"   # vLLM ignores it unless --api-key is set
    else:
        api_key = os.getenv("CDSW_API_KEY", "").strip()

    if not api_key:
        sys.exit("Error: no API key available. Set CDSW_API_KEY in .env or ensure /tmp/jwt exists.")

    return ChatOpenAI(
        model=(model or os.getenv("LLM_MODEL", "")).strip(),
        openai_api_key=api_key,
        openai_api_base=(api_base or os.getenv("CDSW_API_URL", "")).strip(),
        temperature=0.1,
        max_tokens=int(os.getenv("LLM_MAX_TOKENS", "4096")),
        request_timeout=timeout or float(os.getenv("LLM_TIMEOUT", "120")),
    )


def get_local_llm(model: str | None = None, api_base: str | None = None,
                  timeout: float | None = None) -> ChatOpenAI:
    """A local vLLM server that needs no key (MWC27 scripts/llm.sh: Nemotron at http://localhost:8000/v1),
    whatever .env says: model None takes the first model the server lists. The same settings as
    get_llm otherwise."""
    import json as _json
    import urllib.request
    base = (api_base or os.getenv("LOCAL_LLM_URL", "") or "http://localhost:8000/v1").rstrip("/")
    if not model:
        with urllib.request.urlopen(f"{base}/models", timeout=5) as r:
            model = _json.load(r)["data"][0]["id"]
    return ChatOpenAI(model=model, openai_api_key="EMPTY", openai_api_base=base, temperature=0.1,
                      max_tokens=int(os.getenv("LLM_MAX_TOKENS", "4096")),
                      request_timeout=timeout or float(os.getenv("LLM_TIMEOUT", "120")))


def get_validator_llm(model: str | None = None, api_base: str | None = None) -> ChatOpenAI | None:
    """Return a separate LLM for the Validator, or None if no validator config is set.

    Reads VALIDATOR_MODEL and VALIDATOR_API_URL from .env.  CLI overrides
    (model, api_base) take precedence.  Returns None when neither CLI nor env
    provides a validator model, so the caller can fall back to the planner LLM.
    """
    load_dotenv(find_dotenv(), override=True)
    resolved_model    = (model    or os.getenv("VALIDATOR_MODEL",   "")).strip()
    resolved_api_base = (api_base or os.getenv("VALIDATOR_API_URL", "")).strip()
    if not resolved_model or (os.getenv("LLM_LOCAL", "").strip() == "1" and not model):
        return None             # LLM_LOCAL: the Validator uses the Planner's local model unless named
    return get_llm(model=resolved_model, api_base=resolved_api_base or None)


# ── VIAVI RSG connection ──────────────────────────────────────────────────────

def connect_scenario(rsg_host: str = "", scenario_conf: str | None = None):
    """
    Connect to VIAVI AI RSG and return a Scenario object.

    Derives a stable client hash from the machine's public IP + username,
    constructing the proxy URL http://<rsg_host>:8000/c/<hash>/ — the same
    pattern used in the blueprint PoC notebook.
    """
    load_dotenv(find_dotenv(), override=True)
    if not rsg_host:
        rsg_host = os.getenv("RSG_HOST", "").strip()

    if scenario_conf is None:
        scenario_conf = str(PROJECT_ROOT / "ai_rsg_config" / "config.conf")

    # RAN_BACKEND=ocudu: a real oCUDU DU + CU-CP (ocudu_rsg/); Sim 1 runs on its twin.
    if os.getenv("RAN_BACKEND", "").strip().lower() == "ocudu":
        from ocudu_rsg.scenario import Scenario as OcuduScenario
        print("oCUDU backend active (RAN_BACKEND=ocudu)")
        return OcuduScenario()

    if os.getenv("USE_MOCK_RSG", "").strip().lower() in ("1", "true", "yes"):
        from mock_rsg.scenario import Scenario as MockScenario
        print("Mock RSG active (USE_MOCK_RSG=1)")
        return MockScenario(scenario_conf, "mock://")

    from viavi.rsg import Scenario

    # Check for a full URL override (e.g. RSG_ADDRESS env var)
    rsg_address_override = os.getenv("RSG_ADDRESS", "").strip()
    if rsg_address_override:
        print("Using RSG_ADDRESS override:", rsg_address_override)
        return Scenario(scenario_conf, rsg_address_override)

    if not rsg_host:
        sys.exit("Error: RSG_HOST is not set. Pass --rsg-host or set the RSG_HOST env var.")

    # Verify TCP reachability
    try:
        socket.create_connection((rsg_host, 8000), timeout=5).close()
    except Exception as ex:
        sys.exit(f"Error: cannot reach RSG host {rsg_host}:8000 — {ex}")

    # Derive a stable hash from public IP + username (same method as PoC)
    try:
        public_ip = requests.get("https://api.ipify.org", timeout=5).text.strip()
    except Exception:
        public_ip = "unknownip"
    user_name = os.getenv("HADOOP_USER_NAME", os.getenv("USER", "cdsw"))
    h = hashlib.sha256(f"{public_ip}-{user_name}".encode()).hexdigest()[:8]
    rsg_addr = f"http://{rsg_host}:8000/c/{h}/"
    print(f"RSG addr: {rsg_addr}")

    return Scenario(scenario_conf, rsg_addr)


# ── Traffic profiles (mirrors PoC VTZ model) ──────────────────────────────────
# The 24 h load schedule: UE counts in the RSG config are scaled by ue_ratio.
# The list comes from tools/traffic_profile.py (TRAFFIC_PROFILE picks a
# profile; weekday by default), which tools/traffic_prediction.py reads too.
# mock_rsg/calibrate.py keys its fit on the weekday ratios.

from tools.traffic_profile import active_profiles as _active_profiles  # noqa: E402
from tools.traffic_profile import active_name as _active_name, load as _load_profile  # noqa: E402
from tools.traffic_profile import local_multipliers as _profile_local_multipliers  # noqa: E402

_TRAFFIC_PROFILES = _active_profiles()   # TRAFFIC_PROFILE selects it; weekday by default
_ACTIVE_PROFILE = _load_profile(_active_name())


def _local_multipliers(hour: int) -> dict[int, float]:
    """{cell id: its load / the network's} of the active profile's local schedules at this hour."""
    return _profile_local_multipliers(hour, _ACTIVE_PROFILE)

DEFAULT_THROUGHPUT_MBPS = 8.0
SIM_DURATION            = 10   # seconds per simulation run
# RSG retries. An RSG failure (e.g. "Data not written in Influx") waits each
# delay in turn: a backoff of 1-8 minutes, then every 15 minutes, so the run
# survives an outage of about 2.5 hours (the outage of 2026-11-21 lasted over
# 40 minutes). A 429 "Quota exceeded" waits out the cooldown the server reports
# and does not use up an attempt; MAX_QUOTA_WAITS caps those waits so a run
# cannot hang forever. A run that still fails can be resumed (--resume).
SIM_RETRY_DELAYS_S      = (60, 120, 240, 480) + (900,) * 8
SIM_MAX_ATTEMPTS        = len(SIM_RETRY_DELAYS_S) + 1
MAX_QUOTA_WAITS         = 6
QUOTA_FALLBACK_WAIT_S   = 1800


def _quota_wait_s(exc: Exception) -> int | None:
    """Seconds to wait when exc (or its cause) is an HTTP 429, else None."""
    for e in (exc, exc.__cause__):
        response = getattr(e, "response", None)
        if getattr(response, "status_code", None) == 429:
            try:
                return int(response.json().get("cooldown_remaining_seconds", QUOTA_FALLBACK_WAIT_S)) + 60
            except Exception:
                return QUOTA_FALLBACK_WAIT_S + 60
    return None


def with_rsg_retries(attempt_fn, label: str = "RSG simulation", sleep=None):
    """Call attempt_fn() until it succeeds, waiting between failures (see
    SIM_RETRY_DELAYS_S). Raises RuntimeError when the attempts or quota waits
    run out."""
    import time as _time
    sleep = sleep or _time.sleep
    failures = quota_waits = 0
    while True:
        try:
            return attempt_fn()
        except Exception as exc:
            wait_s = _quota_wait_s(exc)
            if wait_s is not None:
                quota_waits += 1
                if quota_waits > MAX_QUOTA_WAITS:
                    raise RuntimeError(f"{label} failed: RSG quota still exceeded after "
                                       f"{MAX_QUOTA_WAITS} cooldowns") from exc
                print(f"  RSG quota exceeded ({quota_waits}/{MAX_QUOTA_WAITS}); "
                      f"waiting {wait_s}s for the cooldown (not counted as an attempt)...")
            else:
                failures += 1
                if failures >= SIM_MAX_ATTEMPTS:
                    raise RuntimeError(f"{label} failed after {SIM_MAX_ATTEMPTS} attempts") from exc
                wait_s = SIM_RETRY_DELAYS_S[failures - 1]
                print(f"  RSG error in {label} (attempt {failures}/{SIM_MAX_ATTEMPTS}): {exc}. "
                      f"Retrying in {wait_s}s...")
            sleep(wait_s)


def _get_profile(ts: pd.Timestamp) -> dict:
    """The traffic profile active at ts's hour (date ignored)."""
    hour = ts.hour
    for p in _TRAFFIC_PROFILES:
        if p["start_hour"] <= hour < p["start_hour"] + p["duration_hours"]:
            return p
    return _TRAFFIC_PROFILES[0]


def _compute_kpis(sim_ue: pd.DataFrame, sim_cell: pd.DataFrame) -> dict:
    """Convert VIAVI DataFrames to a summary dict the agent can consume.

    Cell names "<site>/<band>/<sector>" are grouped per site+sector, so each
    per_site entry is one N1/N12 pair: {"n1_prb", "n12_prb", "avg_qos"
    (mean UE throughput on that N1 cell, Mbps), "n1_sleeping"}. The sorted
    per_site keys define the integer cell_id the LLMs use everywhere.
    avg_throughput_mbps is the mean per-UE DL throughput, the number compared
    with the operator intent. This dict is logged as pre_kpis/post_kpis.

    A live oCUDU session adds n1_pm_age_s / n12_pm_age_s (plan step 10): seconds
    since the cell's newest report, None when it sent none in the window.

    Where the backend reports them (mock, oCUDU; plan step 4), each entry also
    has n1_ues / n12_ues (RRC.ConnMean), n1_ul_prb / n12_ul_prb (RRU.PrbTotUl)
    and p5_qos, the 5th-percentile user throughput of the sector; the dict has
    p5_throughput_mbps for the whole network. ue_reports counts the UE rows,
    per sector (where avg_qos was measured) and for the network (plan step 6:
    the per-cell forecast tracks the network's users). The decision inputs
    (policies/energy/inputs.yaml) read them; a backend without them leaves the
    keys out and the rules that need them are skipped.
    """
    avg_thp = float(sim_ue["DRB.UEThpDl"].mean()) if len(sim_ue) > 0 else 0.0
    per_site: dict = {}
    extra = {col: key for col, key in (("RRC.ConnMean", "ues"), ("RRU.PrbTotUl", "ul_prb"))
             if col in sim_cell.columns}
    # the geo twin's cell columns (data-layer plan steps 1-2): CQI, active users, handovers, link failures
    geo = {col: key for col, key in (("DRB.MeanActiveUeDl", "active_ues"), ("Geo.CqiMean", "cqi"),
                                      ("Geo.HoOut", "ho_out"), ("Geo.HoIn", "ho_in"), ("Geo.HoFail", "ho_fail"),
                                      ("Geo.Rlf", "rlf"), ("Geo.Uncovered", "uncovered"))
           if col in sim_cell.columns}

    for _, row in sim_cell.iterrows():
        parts = row["Viavi.Cell.Name"].split("/")
        site  = f"{parts[0]}/{parts[2]}"
        band  = parts[1]
        if site not in per_site:
            per_site[site] = {"n1_prb": 0.0, "n12_prb": 0.0, "avg_qos": 0.0, "n1_sleeping": False}
        if band == "N1":
            per_site[site]["n1_prb"]      = float(row.get("RRU.PrbTotDl", 0))
            per_site[site]["n1_sleeping"] = bool(row.get("Viavi.isEnergySaving", 0))
        elif band == "N12":
            per_site[site]["n12_prb"] = float(row.get("RRU.PrbTotDl", 0))
        if band in ("N1", "N12"):
            for col, key in extra.items():
                per_site[site][f"{band.lower()}_{key}"] = float(row[col])
            for col, key in geo.items():
                if not pd.isna(row[col]):                  # a cell with no users has no mean CQI
                    per_site[site][f"{band.lower()}_{key}"] = round(float(row[col]), 2)
            if "PM.AgeS" in sim_cell.columns:      # plan step 10: how old the cell's newest report is (oCUDU)
                age = row["PM.AgeS"]
                per_site[site][f"{band.lower()}_pm_age_s"] = None if age is None or pd.isna(age) else float(age)

    for _, row in sim_ue.iterrows():
        parts = row["Viavi.Cell.Name"].split("/")
        site  = f"{parts[0]}/{parts[2]}"
        if site in per_site:
            per_site[site].setdefault("_qos", []).append(float(row["DRB.UEThpDl"]))

    for s in per_site.values():
        if "_qos" in s:
            qos = s.pop("_qos")
            s["avg_qos"] = sum(qos) / len(qos)
            s["ue_reports"] = len(qos)
            if extra:
                s["p5_qos"] = round(float(pd.Series(qos).quantile(0.05)), 3)
        elif len(sim_ue) > 0:
            s["ue_reports"] = 0     # a sector with no users (the geo twin, oCUDU): its avg_qos 0.0 is not a QoS

    sleeping = sum(1 for s in per_site.values() if s["n1_sleeping"])
    out = {
        "avg_throughput_mbps": round(avg_thp, 3),
        "ue_reports":          len(sim_ue),       # users measured: the per-cell forecaster tracks it
        "sleeping_cells":      sleeping,
        "total_cells":         len(per_site) * 2,
        "per_site":            per_site,
    }
    if extra and len(sim_ue) > 0:
        out["p5_throughput_mbps"] = round(float(sim_ue["DRB.UEThpDl"].quantile(0.05)), 3)
    return out


# ── VIAVI RSG simulation wrappers ─────────────────────────────────────────────

def _is_mock(scenario) -> bool:
    """True for mock_rsg.Scenario and the ocudu_rsg backend, which have no SBA
    endpoint to rate-limit (ocudu_rsg's command() only records the request;
    run_for() talks to the network)."""
    return type(scenario).__module__.startswith(("mock_rsg", "ocudu_rsg"))


def _levers_after(state: dict[int, dict], actions: list[dict]) -> dict[int, dict]:
    """The reduced cells' lever states after these actions: set actions change a lever, a sleep
    resets the cell to full (it comes back from sleep at full capacity). Cells at full are dropped."""
    from agent.energy_policy import default_spec
    from agent.energy_policy.levers import capacity_levers
    full = {n: lv.full for n, lv in capacity_levers(default_spec()).items()}
    out = {c: dict(s) for c, s in state.items()}
    for a in actions:
        c = a["cell_id"]
        if a["action"] == "sleep":
            out.pop(c, None)
        elif a["action"] == "set":
            out.setdefault(c, {})[a["lever"]] = a["state"]
    return {c: {k: v for k, v in s.items() if v != full.get(k)} for c, s in out.items()
            if any(v != full.get(k) for k, v in s.items())}


def _caps(levers: dict[int, dict]) -> dict[int, float]:
    """{cell: the capacity share of its lever states}."""
    from agent.energy_policy import default_spec
    from agent.energy_policy.levers import option_of
    spec = default_spec()
    return {c: option_of(spec, s).capacity for c, s in levers.items()}


def make_sim_fns(scenario, replay_actions: list[dict] | None = None):
    """
    Return (sim_test_fn, sim_apply_fn, set_virtual_ts).

    Both sim functions have signature:
        fn(actions: list[dict]) -> (summary_str, kpi_dict)

    set_virtual_ts(ts: pd.Timestamp) updates the timestamp used to select the
    traffic profile for the next sim run.  Call it once per iteration before
    the harness runs, so UE counts track the virtual 24-hour cycle rather than
    the wall clock (which would always return the same profile for a run that
    completes within a single hour).

    Internally:
    - cell_id integers are mapped to VIAVI full cell names ("Site/N1/Sector")
      on the first simulation run (names discovered from CellReports output).
    - Accumulated sleep state is tracked here and replayed at the start of
      every simulation — the SDK is stateless, so we must reapply history.
    - sim_test_fn does NOT update accumulated state (probe only).
    - sim_apply_fn DOES update accumulated state (confirmed actions).
    - Traffic profile (UE count) is set from current_vts (set via set_virtual_ts).
    - replay_actions: the actions a resumed run already applied (see
      load_resume); they rebuild the accumulated sleep state.
    - A live network (scenario.live, the oCUDU backend) is not probed: a
      Sim 1 with actions runs on scenario.twin, while observations (no
      actions) and Sim 2 run on the network. A session's extra_kpis()
      (server power, offered users) are added to the KPI dict under "extra".
    - Capacity levers (plan step 5, "set" actions): each N1 cell's lever
      states are tracked and replayed like the sleep state, as one
      set_capacity command with the option's capacity share (the backend
      needs scenario.capacity_levers: mock and oCUDU; VIAVI has none). A cell
      put to sleep comes back at full capacity. A cell with a reduced option
      reports it in per_site as n1_levers ({lever: state}) and n1_capacity.
    """
    cell_sleep_state:   dict[str, bool]       = {}   # cell_name -> is_sleeping
    cell_lever_state:   dict[int, dict]       = {}   # cell_id -> {lever: state}, reduced cells only
    cell_name_map:      dict[int, str]         = {}   # int id -> full VIAVI name
    original_ue_dist:   list[list[int]]        = []   # cached from scenario config
    current_vts:        list                   = [None]  # mutable slot for virtual ts

    def set_virtual_ts(ts: pd.Timestamp) -> None:
        """Update the virtual timestamp used to select the traffic profile."""
        current_vts[0] = ts

    def _cache_ue_dist() -> list[list[int]]:
        """The config's original UE counts, saved once so profiles scale from
        the base and not from the previous profile's counts."""
        if not original_ue_dist:
            for grp in scenario.config["UE_Configuration"]["UE_Groups"]:
                original_ue_dist.append([d["ues"] for d in grp.get("distribution", [])])
        return original_ue_dist

    twin = getattr(scenario, "twin", None) if getattr(scenario, "live", False) else None
    last_prediction: dict = {}        # the twin's Sim 1 KPIs, keyed by the actions it tested

    def _apply_profile(profile: dict) -> None:
        """Scale every UE group to the profile's ue_ratio in scenario.config."""
        orig = _cache_ue_dist()
        for g, grp in enumerate(scenario.config["UE_Configuration"]["UE_Groups"]):
            for d, dist in enumerate(grp.get("distribution", [])):
                dist["ues"] = max(1, int(orig[g][d] * profile["ue_ratio"]))
            for svc in grp.get("serviceConfig", []):
                svc["targetTput_Mbps"] = DEFAULT_THROUGHPUT_MBPS

    def _run(actions: list[dict], update_state: bool) -> tuple[str, dict]:
        """One fresh simulation: replay state, apply actions, read KPIs.

        Returns (prompt text from _kpi_to_text_viavi, KPI dict). With
        update_state=True the actions are committed to cell_sleep_state.
        """
        import time as _time

        ts = current_vts[0] if current_vts[0] is not None else pd.Timestamp.now()
        profile = _get_profile(ts)
        _apply_profile(profile)
        if hasattr(scenario, "set_clock"):      # the geo twin places its people by the time of day
            scenario.set_clock(ts)
        # local schedules (plan step 6): the cells of a stadium sector follow their own phases
        mult = _local_multipliers(ts.hour)
        if mult and not getattr(scenario, "local_schedules", False):
            raise RuntimeError(f"TRAFFIC_PROFILE {os.getenv('TRAFFIC_PROFILE')!r} has local schedules: they need "
                               f"the mock or oCUDU backend ({type(scenario).__name__} has none)")
        if getattr(scenario, "local_schedules", False):
            scenario.cell_multipliers = mult

        scenario.config["System"]["batch_mode"] = True
        scenario.config["System"]["duration"]   = SIM_DURATION
        target = twin if (twin is not None and actions and not update_state) else scenario
        extra: dict = {}
        levers_now = _levers_after(cell_lever_state, actions or [])
        if (levers_now or cell_lever_state) and not getattr(target, "capacity_levers", False):
            raise RuntimeError("capacity levers (set actions) need the mock or oCUDU backend: "
                               f"{type(target).__name__} has no set_capacity")

        def _attempt():
            """One simulation on the target (the twin for Sim 1 on oCUDU, else the scenario): start, run,
            query the UE and cell reports, finish. Wrapped in the RSG retry loop.
            """
            sim = target.simulation(force_start=True, adk_pace=True)
            sim.start()

            # Replay accumulated sleep state so each fresh simulation starts from
            # the current network configuration, not a clean slate.
            # Small delay between commands avoids 409 CONFLICT from the SBA
            # endpoint when many cells need to be replayed simultaneously.
            for cell_name, is_sleeping in cell_sleep_state.items():
                cmd = "turn_off" if is_sleeping else "turn_on"
                sim.command(cmd, cell=cell_name, reason="accumulated state")
                if not _is_mock(target):
                    _time.sleep(0.15)

            for cid, share in _caps(cell_lever_state).items():
                sim.command("set_capacity", cell=cell_name_map.get(cid, str(cid)), capacity=share,
                            reason="accumulated state")

            # Apply new actions for this iteration
            for a in (actions or []):
                cell_name = cell_name_map.get(a["cell_id"], str(a["cell_id"]))
                if a["action"] == "sleep":
                    sim.command("turn_off", cell=cell_name, reason=a.get("reason", "energy optimization"))
                elif a["action"] == "wake":
                    sim.command("turn_on",  cell=cell_name, reason=a.get("reason", "capacity needed"))
            for cid, share in _caps(levers_now).items():
                if share != _caps(cell_lever_state).get(cid, 1.0):
                    sim.command("set_capacity", cell=cell_name_map.get(cid, str(cid)), capacity=share,
                                reason="capacity lever")
            for cid in set(_caps(cell_lever_state)) - set(_caps(levers_now)):
                sim.command("set_capacity", cell=cell_name_map.get(cid, str(cid)), capacity=1.0,
                            reason="capacity lever")

            sim.run_for(f"{SIM_DURATION}s")
            sim_ue   = sim.query("UEReports",   start=SIM_DURATION - 1, stop=SIM_DURATION)
            sim_cell = sim.query("CellReports", start=SIM_DURATION - 1, stop=SIM_DURATION)
            if hasattr(sim, "extra_kpis"):
                extra.update(sim.extra_kpis())
            sim.finish()
            return sim_ue, sim_cell

        sim_ue, sim_cell = with_rsg_retries(_attempt, "RSG simulation")

        sim_cell = sim_cell.drop_duplicates(subset=["Viavi.Cell.Name"], keep="last").reset_index(drop=True)

        # Build integer → name map from first results (N1 cells only — only N1 can sleep)
        if not cell_name_map and len(sim_cell) > 0:
            n1_names = sorted(
                sim_cell.loc[sim_cell["Viavi.Cell.Name"].str.contains("/N1/"), "Viavi.Cell.Name"].unique()
            )
            cell_name_map.update({idx: name for idx, name in enumerate(n1_names)})

        kpis = _compute_kpis(sim_ue, sim_cell)
        if extra:
            kpis["extra"] = extra
        # the reduced cells' lever states, as the rules read them (n1_levers, n1_capacity)
        if levers_now:
            keys = sorted(kpis.get("per_site", {}))
            for cid, states in levers_now.items():
                if cid < len(keys) and not kpis["per_site"][keys[cid]].get("n1_sleeping"):
                    kpis["per_site"][keys[cid]]["n1_levers"] = dict(states)
                    kpis["per_site"][keys[cid]]["n1_capacity"] = _caps({cid: states})[cid]

        # Twin fidelity: when Sim 2 applies exactly what the twin predicted in
        # Sim 1, log the prediction error (throughput and N1 PRB per cell).
        if twin is not None:
            key = json.dumps(sorted((a["cell_id"], a["action"]) for a in (actions or [])))
            if target is twin:
                last_prediction.clear()
                last_prediction[key] = kpis
            elif update_state and key in last_prediction:
                pred = last_prediction.pop(key)
                per_sector = {k: round(abs(pred["per_site"][k]["n1_prb"] - v["n1_prb"]), 2)
                              for k, v in kpis["per_site"].items() if k in pred["per_site"]}
                prb_err = list(per_sector.values())
                kpis.setdefault("extra", {})["twin_error"] = {
                    "throughput_mbps": round(pred["avg_throughput_mbps"] - kpis["avg_throughput_mbps"], 3),
                    "n1_prb_mae": round(sum(prb_err) / max(1, len(prb_err)), 2),
                    "per_sector": per_sector}         # the memory store's twin error (plan step 11)

        # Persist state only for the apply simulation
        if update_state:
            for a in (actions or []):
                if a["action"] not in ("sleep", "wake"):
                    continue
                cell_name = cell_name_map.get(a["cell_id"], str(a["cell_id"]))
                cell_sleep_state[cell_name] = (a["action"] == "sleep")
            cell_lever_state.clear()
            cell_lever_state.update(levers_now)

        return _kpi_to_text_viavi(kpis), kpis

    # Sim 1 tests a plan without keeping it; Sim 2 applies it and keeps the sleep and lever state
    def sim_test_fn(actions):  return _run(actions, update_state=False)
    def sim_apply_fn(actions): return _run(actions, update_state=True)

    # Warm-up: run one no-action sim so cell_name_map is populated before
    # the first real call, which would otherwise use invalid integer-as-string
    # cell names and silently apply no sleep commands.
    print("Initialising cell name map...")
    _run([], update_state=False)
    print(f"Cell map ready: {len(cell_name_map)} N1 cells found.")

    # Validate VTZ traffic variation: confirm that force_start picks up
    # scenario.config mutations so UE counts actually change per profile.
    # Uses Night (02:00, ue_ratio=0.1) vs Morning (09:00, ue_ratio=1.0).
    # If force_start re-reads the disk config, both sims return identical
    # throughput and we print a clear warning so the issue is obvious.
    print("Validating VTZ traffic variation (Night vs Morning)...")
    _today = pd.Timestamp.now().normalize()
    current_vts[0] = _today + pd.Timedelta(hours=2)   # 02:00 Night   (0.1×)
    _, _night_kpis   = _run([], update_state=False)
    current_vts[0] = _today + pd.Timedelta(hours=9)   # 09:00 Morning (1.0×)
    _, _morning_kpis = _run([], update_state=False)
    current_vts[0] = None  # reset; caller sets it via set_virtual_ts each iteration

    _night_thp   = _night_kpis.get("avg_throughput_mbps", 0)
    _morning_thp = _morning_kpis.get("avg_throughput_mbps", 0)
    # avg_throughput_mbps is mean PER-UE throughput. Night has 0.1× UEs so each
    # UE gets more bandwidth → Night per-UE throughput > Morning per-UE throughput.
    _ratio = _night_thp / max(_morning_thp, 0.001)
    if _ratio > 1.1:
        print(
            f"VTZ variation confirmed: Night={_night_thp:.2f} Mbps/UE > "
            f"Morning={_morning_thp:.2f} Mbps/UE  "
            f"(Night has ~10× fewer UEs → higher per-UE throughput, ratio={_ratio:.2f}×)"
        )
    elif abs(_ratio - 1.0) < 0.05:
        print(
            f"WARNING: VTZ variation NOT detected. Night={_night_thp:.2f} Mbps, "
            f"Morning={_morning_thp:.2f} Mbps (ratio={_ratio:.2f}) — "
            f"force_start may be re-reading the disk config and discarding "
            f"scenario.config UE-count mutations."
        )
    else:
        print(
            f"VTZ variation detected (ratio={_ratio:.2f}×): "
            f"Night={_night_thp:.2f} Mbps/UE, Morning={_morning_thp:.2f} Mbps/UE"
        )

    if replay_actions:
        replay_sleep_state(cell_sleep_state, cell_name_map, replay_actions)
        cell_lever_state.update(_levers_after({}, replay_actions))
        print(f"Resumed sleep state: {sum(cell_sleep_state.values())} of "
              f"{len(cell_name_map)} N1 cells asleep.")

    return sim_test_fn, sim_apply_fn, set_virtual_ts


def replay_sleep_state(cell_sleep_state: dict, cell_name_map: dict, actions: list[dict]) -> None:
    """Apply actions, in order, to the accumulated sleep state, as sim_apply_fn does (capacity-lever
    actions do not change it)."""
    for a in actions:
        if a["action"] in ("sleep", "wake"):
            cell_sleep_state[cell_name_map.get(a["cell_id"], str(a["cell_id"]))] = (a["action"] == "sleep")


# ── Resuming a run ────────────────────────────────────────────────────────────

def add_resume_arg(parser) -> None:
    """Add --resume RUN_DIR to a VTZ-cycle runner's CLI."""
    parser.add_argument(
        "--resume", default=None, metavar="RUN_DIR",
        help="Continue a run that stopped early (e.g. an RSG outage) in its own folder: "
             "output/<run folder> or its name. The other arguments must match the run's.",
    )


class Resume:
    """What a resumed run needs from the iterations a stopped run saved.

    Runners use done (first iteration to run), applied (passed to
    make_sim_fns as replay_actions), base_ts (virtual midnight) and run_dir
    (where to keep appending).
    """

    def __init__(self, run_dir: Path, config: dict, iterations: list[dict]):
        """Read what a stopped run left: the next iteration, the actions it applied (to rebuild the sleep
        state), its virtual midnight and its folder.
        """
        self.run_dir = run_dir
        self.config  = config
        self.done    = len(iterations)
        # actions applied so far, in order: they rebuild the sleep state
        self.applied = [a for it in iterations for a in (it.get("approved_actions") or [])]
        # the run's virtual midnight, so resumed iterations keep the same clock
        first_ts = iterations[0].get("timestamp") if iterations else None
        self.base_ts = (pd.Timestamp(first_ts).normalize() if first_ts
                        else pd.Timestamp.now().normalize())
        last = iterations[-1] if iterations else {}
        self.last_sleeping = (last.get("post_kpis") or {}).get(
            "sleeping_cells", (last.get("pre_kpis") or {}).get("sleeping_cells"))


def load_resume(run_dir: str | Path, expected: dict) -> Resume:
    """Read a stopped run so it can continue. expected: run_config.json values
    the new invocation must match (condition, intent, iterations, ...).

    run_dir may be a path or a bare folder name under output/. Exits with a
    message when the config differs, the iterations are not 1..n in order, or
    the run is already complete. Side effect: appends a "resumed" entry to the
    run's run_config.json."""
    path = Path(run_dir)
    if not path.exists():
        path = OUTPUT_DIR / Path(run_dir).name
    config_path, its_path = path / "run_config.json", path / "iterations.jsonl"
    if not config_path.exists():
        raise SystemExit(f"--resume: no run_config.json in {path}")
    config = json.loads(config_path.read_text())
    for key, value in expected.items():
        if config.get(key) != value:
            raise SystemExit(f"--resume: {key} is {config.get(key)!r} in {path.name}, "
                             f"but {value!r} now. Use the arguments the run started with.")
    its = [json.loads(line) for line in open(its_path)] if its_path.exists() else []
    its = [it for it in its if it]
    if [it.get("iteration") for it in its] != list(range(1, len(its) + 1)):
        raise SystemExit(f"--resume: the iterations in {its_path} are not 1..{len(its)} in order")
    if len(its) >= config.get("iterations", 0):
        raise SystemExit(f"--resume: {path.name} is already complete ({len(its)} iterations)")
    config.setdefault("resumed", []).append(
        {"at_iteration": len(its) + 1, "time": datetime.now().isoformat(timespec="seconds")})
    config_path.write_text(json.dumps(config, indent=2))
    r = Resume(path, config, its)
    print(f"Resuming {path.name} at iteration {r.done + 1} of {config['iterations']} "
          f"({len(r.applied)} applied actions to replay; the last iteration ended with "
          f"{r.last_sleeping} cells asleep).")
    return r


# ── Continuous VTZ-cycle simulation ──────────────────────────────────────────

VTZ_STEP_S   = 900   # simulated seconds per agent iteration (15 VTZ minutes)
VTZ_SETTLE_S = 30    # simulated seconds to stabilise after commands
VTZ_QUERY_W  = 10    # query window width (last N simulated seconds)


def make_sim_fns_continuous(scenario, step_s: int = VTZ_STEP_S,
                             settle_s: int = VTZ_SETTLE_S,
                             query_window_s: int = VTZ_QUERY_W):
    """
    Return (advance_step, sim_test_fn, sim_apply_fn, finish_sim) for a
    single continuous VIAVI simulation.

    Unlike make_sim_fns(), this starts ONE simulation that runs for the
    full experiment.  VIAVI's internal VTZ clock cycles through Night /
    Morning / Evening traffic profiles naturally, producing the dynamic
    throughput variation visible in the blueprint.

    Call order each iteration:
        kpis = advance_step()          # advance VTZ clock, get pre-action KPIs
        # harness calls sim_test_fn and sim_apply_fn internally
        ...
    Call finish_sim() once at the end.

    sim_test_fn(actions) returns the current (pre-action) KPIs as the
    Sim-1 evidence — no extra simulation time consumed.  The Validator
    therefore sees the live network state and decides whether applying the
    proposed changes is safe.

    sim_apply_fn(actions) issues commands to the running simulation,
    advances settle_s seconds for stabilisation, and returns post-action KPIs.

    NOTE: no runner or test calls this at present; every *_vtzcycle.py runner
    uses make_sim_fns with a virtual clock instead.
    """
    cell_sleep_state: dict[str, bool] = {}
    cell_name_map:    dict[int, str]  = {}
    cumulative_t = [0]
    last_kpis:    list               = [None]

    # Start the simulation with enough duration for a full VTZ cycle + buffer
    total_s = step_s * 110 + settle_s * 110 + 60   # ~29 h of headroom
    scenario.config["System"]["batch_mode"] = True
    scenario.config["System"]["duration"]   = total_s

    sim = scenario.simulation(force_start=True, adk_pace=True)
    sim.start()

    # Warmup: advance briefly so VIAVI populates CellReports
    _WU = SIM_DURATION
    sim.run_for(f"{_WU}s")
    cumulative_t[0] = _WU
    wu_ue   = sim.query("UEReports",   start=_WU - 1, stop=_WU)
    wu_cell = sim.query("CellReports", start=_WU - 1, stop=_WU)
    wu_cell = (wu_cell
               .drop_duplicates(subset=["Viavi.Cell.Name"], keep="last")
               .reset_index(drop=True))
    n1_names = sorted(
        wu_cell.loc[wu_cell["Viavi.Cell.Name"].str.contains("/N1/"),
                    "Viavi.Cell.Name"].unique()
    )
    cell_name_map.update({idx: name for idx, name in enumerate(n1_names)})
    print(f"Continuous VTZ sim started. Cell map: {len(cell_name_map)} N1 cells.")

    def _query_now() -> dict:
        """KPIs over the last query_window_s simulated seconds."""
        t  = cumulative_t[0]
        ue = sim.query("UEReports",   start=max(0, t - query_window_s), stop=t)
        cl = sim.query("CellReports", start=max(0, t - query_window_s), stop=t)
        cl = cl.drop_duplicates(subset=["Viavi.Cell.Name"], keep="last").reset_index(drop=True)
        return _compute_kpis(ue, cl)

    def advance_step() -> dict:
        """Advance one VTZ time step; return current (pre-action) KPIs."""
        sim.run_for(f"{step_s}s")
        cumulative_t[0] += step_s
        last_kpis[0] = _query_now()
        return last_kpis[0]

    def sim_test_fn(actions: list[dict]) -> tuple[str, dict]:
        """Return the pre-action network state as Sim-1 evidence."""
        kpis = last_kpis[0] or {}
        return _kpi_to_text_viavi(kpis), kpis

    def sim_apply_fn(actions: list[dict]) -> tuple[str, dict]:
        """Issue approved commands, settle, return post-action KPIs."""
        for a in (actions or []):
            cell_name = cell_name_map.get(a["cell_id"], str(a["cell_id"]))
            cmd = "turn_off" if a["action"] == "sleep" else "turn_on"
            sim.command(cmd, cell=cell_name, reason=a.get("reason", ""))
            cell_sleep_state[cell_name] = (a["action"] == "sleep")
        sim.run_for(f"{settle_s}s")
        cumulative_t[0] += settle_s
        kpis = _query_now()
        return _kpi_to_text_viavi(kpis), kpis

    def finish_sim() -> None:
        """End the long-running simulation (once, after the last iteration)."""
        sim.finish()

    return advance_step, sim_test_fn, sim_apply_fn, finish_sim


# ── KPI formatting ────────────────────────────────────────────────────────────

def _kpi_to_text_viavi(kpis: dict) -> str:
    """Format VIAVI KPI dict (from _compute_kpis) as a prompt-ready string.

    Integer cell_id is included in each line so the Planner can reference
    it directly in JSON actions.

    This text is both the Planner's "Current Network KPIs" and the
    Validator's "Simulation Results". The first line's
    "avg_throughput=X.XX Mbps  sleeping=Y/Z" format is quoted in the
    Validator prompt and parsed by tune_policy.RuleValidator; keep it stable.
    """
    lines = [f"avg_throughput={kpis['avg_throughput_mbps']:.2f} Mbps  "
             f"sleeping={kpis['sleeping_cells']}/{kpis['total_cells']}"]
    for idx, (site, s) in enumerate(sorted(kpis.get("per_site", {}).items())):
        state = "Sleeping" if s["n1_sleeping"] else "Awake"
        cap = f"  N1_CAP={s['n1_capacity']:.0%}" if s.get("n1_levers") else ""   # a capacity lever cut it
        lines.append(
            f"  cell_id={idx}  {site}: N1_PRB={s['n1_prb']:.1f}%  N12_PRB={s['n12_prb']:.1f}%  "
            f"QoS={s['avg_qos']:.2f} Mbps{' (no users)' if s.get('ue_reports') == 0 else ''}  [{state}]{cap}"
        )
    return "\n".join(lines)


def _kpi_to_text(kpis: dict) -> str:
    """Format KPI dict for the Planner prompt — works for both VIAVI and simple dicts."""
    if "per_site" in kpis:
        return _kpi_to_text_viavi(kpis)
    lines = []
    for cid, k in kpis.items():
        lines.append(
            f"Cell {cid}: throughput={k.get('throughput_mbps','?')} Mbps  "
            f"util={k.get('utilization_pct','?')}%  sleep={k.get('sleep_state','?')}"
        )
    return "\n".join(lines)


def get_current_kpis(scenario, timestamp: pd.Timestamp | None = None) -> dict:
    """
    Run a short no-action simulation to read the current network state.
    Used at the start of each iteration to give the Planner fresh KPIs.

    Pass `timestamp` (the virtual iteration time) so traffic profiles advance
    through a 24-hour cycle across iterations rather than staying fixed at the
    current wall-clock time.  Falls back to now() when omitted.

    Used by the non-VTZ runners (baseline_openloop.py,
    baseline_digital_twin.py, full_harness.py). It starts a fresh
    simulation with no commands, so it does not replay the sleep state that
    make_sim_fns accumulates: the KPIs it returns show every N1 cell awake.
    The *_vtzcycle.py runners read the state via sim_test_fn([]) instead.
    """
    profile = _get_profile(timestamp if timestamp is not None else pd.Timestamp.now())
    if hasattr(scenario, "set_clock"):          # the geo twin places its people by the time of day
        scenario.set_clock(timestamp if timestamp is not None else pd.Timestamp.now())

    orig = []
    for grp in scenario.config["UE_Configuration"]["UE_Groups"]:
        orig.append([d["ues"] for d in grp.get("distribution", [])])
    for g, grp in enumerate(scenario.config["UE_Configuration"]["UE_Groups"]):
        for d, dist in enumerate(grp.get("distribution", [])):
            dist["ues"] = max(1, int(orig[g][d] * profile["ue_ratio"]))
        for svc in grp.get("serviceConfig", []):
            svc["targetTput_Mbps"] = DEFAULT_THROUGHPUT_MBPS

    scenario.config["System"]["batch_mode"] = True
    scenario.config["System"]["duration"]   = SIM_DURATION

    def _attempt():
        """One no-action simulation of the current traffic phase: the UE and cell reports of its last second.
        """
        sim = scenario.simulation(force_start=True, adk_pace=True)
        sim.start()
        sim.run_for(f"{SIM_DURATION}s")
        sim_ue   = sim.query("UEReports",   start=SIM_DURATION - 1, stop=SIM_DURATION)
        sim_cell = sim.query("CellReports", start=SIM_DURATION - 1, stop=SIM_DURATION)
        sim.finish()
        return sim_ue, sim_cell

    sim_ue, sim_cell = with_rsg_retries(_attempt, "get_current_kpis")

    sim_cell = sim_cell.drop_duplicates(subset=["Viavi.Cell.Name"], keep="last").reset_index(drop=True)
    return _compute_kpis(sim_ue, sim_cell)


def make_run_dir(condition_name: str, model_name: str) -> Path:
    """Create output/run_<YYYYmmdd_HHMMSS>_<condition>_<model>/. The name's
    timestamp is what calibrate.py uses to pick the newest run.

    Two runs started in the same second with the same name get their own
    folders (_2, _3, ...): before 2026-12-11 they shared one and wrote their
    steps into the same iterations.jsonl."""
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = OUTPUT_DIR / f"run_{ts}_{condition_name}_{model_name.replace('/', '_')}"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        run_dir = base if n == 1 else base.with_name(f"{base.name}_{n}")
        try:
            run_dir.mkdir()
            return run_dir
        except FileExistsError:
            continue
    raise RuntimeError(f"no free run folder name for {base}")


def save_run_config(run_dir: Path, config: dict) -> None:
    """Write run_config.json to the run directory for provenance tracking.

    Adds "backend" (viavi, mock or ocudu), the data folder and "llm_structured" unless the
    caller set them: ocudu_rsg/build_data.py keeps only oCUDU runs, and
    mock_rsg/calibrate.py should only fit VIAVI ones."""
    config = dict(config)
    if os.getenv("RAN_BACKEND", "").strip().lower() == "ocudu":
        backend = "ocudu"
    elif os.getenv("USE_MOCK_RSG", "").strip().lower() in ("1", "true", "yes"):
        backend = "mock"
    else:
        backend = "viavi"
    config.setdefault("backend", backend)
    if backend == "mock" and os.getenv("MOCK_RSG_MODEL", "").strip():     # calibrated, analytic or geo
        config.setdefault("radio_model", os.environ["MOCK_RSG_MODEL"].strip().lower())
        if config["radio_model"] == "geo":
            from geo_twin.layout import load as load_world
            config.setdefault("geo_world", load_world().path)
            config.setdefault("geo_day", os.getenv("GEO_TWIN_DAY", "").strip() or "reference")
    config.setdefault("data_dir", os.getenv("HARNESS_DATA_DIR", "").strip() or "data/synthetic")
    from tools.traffic_profile import active_name
    config.setdefault("traffic_profile", active_name())
    if os.getenv("FORECAST_PROFILE", "").strip():      # the forecast-wrong stress test (experiments/ops_ab.py)
        config.setdefault("forecast_profile", os.environ["FORECAST_PROFILE"].strip())
    from agent.llm_call import structured_mode
    config.setdefault("llm_structured", structured_mode())   # LLM_STRUCTURED: auto | off (agent/llm_call.py)
    with open(run_dir / "run_config.json", "w") as f:
        json.dump(config, f, indent=2)


def append_result(run_dir: Path, result: dict) -> None:
    """Append a single iteration result to iterations.jsonl (creates file if needed)."""
    with open(run_dir / "iterations.jsonl", "a") as f:
        f.write(json.dumps(result) + "\n")


def save_results(run_dir: Path, results: list[dict]) -> None:
    """Rewrite iterations.jsonl with all results and write summary.csv.

    Used at the end of the non-VTZ runners. The VTZ runners only append
    (append_result), because rewriting would drop the iterations a resumed
    run did before it stopped.
    """
    log_path = run_dir / "iterations.jsonl"
    with open(log_path, "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")

    summary_rows = [
        {
            "iteration":    r["iteration"],
            "condition":    r.get("condition", ""),
            "n_proposed":   r["n_proposed"],
            "n_approved":   r["n_approved"],
            "n_rejected":   r["n_rejected"],
            "planner_s":    r.get("planner_elapsed_s", 0),
            "validator_s":  r.get("validator_elapsed_s", 0),
            "total_s":      r["total_elapsed_s"],
        }
        for r in results
    ]
    pd.DataFrame(summary_rows).to_csv(run_dir / "summary.csv", index=False)
    print(f"✓ Results saved to {run_dir}")
