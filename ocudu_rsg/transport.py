"""How ocudu_rsg talks to oCUDU: the live websockets, or an offline fake.

Role in the harness: the only module that touches the network. Scenario
(scenario.py) calls the same five methods on either transport, so the whole
closed loop runs and is tested offline with FakeTransport and unchanged
against a running DU + CU-CP with LiveTransport.

Live endpoints (both are oCUDU's remote_control websocket; JSON commands):
  DU     OCUDU_DU_WS   (default ws://127.0.0.1:8001): test_mode_traffic_set
         (patched DU, MWC27 scripts/tmexp), metrics_subscribe (1 s reports),
         and cell_deactivate / cell_activate (added in ~/ocudu202612/ocudu_es:
         the gNB-CU Configuration Update a CU-CP's cell lock sends)
  CU-CP  OCUDU_CUCP_WS (default ws://127.0.0.1:8002): cell_lock, cell_unlock,
         cell_status (upstream oCUDU since 2026-11)
How cells are switched: OCUDU_LOCK_VIA=du (default) or cucp. A DU in test
mode has its F1-C on a built-in mock CU and never connects to the CU-CP, so
only "du" works with it; with "du" a cell is off when it is missing from the
DU's report. "cucp" is for a DU with real F1 to the CU-CP.
Power: the Grace hwmon meters MWC27 real/telemetry.py reads (no root needed).
"""
from __future__ import annotations

import glob
import json
import os
import threading
import time
from pathlib import Path

from ocudu_rsg.topology import Topology


class LiveTransport:
    """A running oCUDU DU (test mode) and CU-CP."""

    def __init__(self, du_url: str | None = None, cucp_url: str | None = None) -> None:
        """Point at the DU and CU-CP WebSocket servers (OCUDU_DU_WS, OCUDU_CUCP_WS), find the server's power
        meters, and choose how cells are switched: at the DU (cell_activate / cell_deactivate, the default) or
        at the CU-CP (cell_lock / cell_unlock, OCUDU_LOCK_VIA=cucp).
        """
        self.du_url = du_url or os.getenv("OCUDU_DU_WS", "ws://127.0.0.1:8001")
        self.cucp_url = cucp_url or os.getenv("OCUDU_CUCP_WS", "ws://127.0.0.1:8002")
        self._power = _power_sensors()
        self.lock_via = os.getenv("OCUDU_LOCK_VIA", "du").strip().lower()

    @staticmethod
    def _command(url: str, cmd: dict, timeout: float = 5.0) -> dict:
        """Send one command, return its payload; raise RuntimeError on an error reply.

        The server answers {"cmd", "timestamp", "result": payload} or {"error": ...};
        the payload (e.g. cell_status's admin_state) is returned, {} when there is none."""
        from websockets.sync.client import connect
        with connect(url, max_size=None, open_timeout=3) as ws:
            ws.send(json.dumps(cmd))
            raw = ws.recv(timeout=timeout)
        reply = json.loads(raw) if raw else {}
        if not isinstance(reply, dict):
            return {"reply": reply}
        if reply.get("error"):
            raise RuntimeError(f"{cmd.get('cmd')}: {reply['error']}")
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def du_command(self, cmd: dict) -> dict:
        """Send one command to the DU's WebSocket server and return its payload."""
        return self._command(self.du_url, cmd)

    def cucp_command(self, cmd: dict) -> dict:
        """Send one command to the CU-CP's WebSocket server and return its payload."""
        return self._command(self.cucp_url, cmd)

    def set_cell(self, cgi: dict, on: bool) -> None:
        """Switch one cell on (activate / unlock) or off (deactivate / lock)."""
        if self.lock_via == "cucp":
            self.cucp_command({"cmd": "cell_unlock" if on else "cell_lock", "cgi": cgi})
        else:
            self.du_command({"cmd": "cell_activate" if on else "cell_deactivate", "cgi": cgi})

    def cells_off(self, topo: Topology, names: list[str]) -> set[str]:
        """Which of these cells are off now: missing from the DU's latest report ("du"), or
        not unlocked and enabled at the CU-CP ("cucp"; a lock in progress counts as off)."""
        if self.lock_via == "cucp":
            off = set()
            for n in names:
                st = self.cucp_command({"cmd": "cell_status", "cgi": topo.cgi(topo.by_name(n))})
                if not (st.get("admin_state") == "unlocked" and st.get("operational_state") == "enabled"):
                    off.add(n)
            return off
        reports = self.du_metrics(1.5)
        if not reports:
            raise RuntimeError("no DU metrics report: cannot read the cell states")
        on_pcis = {c.get("cell_metrics", {}).get("pci") for c in reports[-1]["cells"]}
        return {n for n in names if topo.by_name(n).pci not in on_pcis}

    def du_metrics(self, seconds: float) -> list[dict]:
        """The DU's cell reports (those with "cells") received over `seconds`."""
        from websockets.sync.client import connect
        out, end = [], time.monotonic() + seconds
        with connect(self.du_url, max_size=None, open_timeout=3) as ws:
            ws.send(json.dumps({"cmd": "metrics_subscribe"}))
            while (left := end - time.monotonic()) > 0:
                try:
                    m = json.loads(ws.recv(timeout=left))
                except TimeoutError:
                    break
                if isinstance(m, dict) and m.get("cells"):
                    m["_rx"] = time.time()      # when the harness heard it: the PM age (plan step 10)
                    out.append(m)
        return out

    def power_w(self) -> dict[str, float]:
        """Server power by meter, e.g. {"module_w": 412.3, "cpu_w": 151.0}."""
        out = {}
        for k, f in self._power.items():
            try:
                out[k + "_w"] = round(int(Path(f).read_text()) / 1e6, 1)
            except (OSError, ValueError):
                pass
        return out

    def wait(self, seconds: float) -> None:
        """Let the network settle for real time (the fake's wait returns at once)."""
        time.sleep(seconds)


class PowerSampler:
    """Server power averaged over a span (plan step 12): the Grace meters average over 50 ms only, so one read is
    a snapshot. Reads transport.power_w() every period seconds from entering the block to leaving it.

        with PowerSampler(t) as ps:
            reports = t.du_metrics(window_s)
        ps.mean()   # {"module_w": ..., "cpu_w": ..., "samples": n, "span_s": ...}
    """

    def __init__(self, transport, period: float = 0.1) -> None:
        """Sample transport.power_w() every period seconds once the block is entered."""
        self.transport, self.period = transport, period
        self.samples: list[dict[str, float]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = self._t1 = 0.0

    def _run(self) -> None:
        """The sampling thread: one reading per period until the block is left."""
        while not self._stop.wait(self.period):
            self.samples.append(self.transport.power_w())

    def __enter__(self) -> "PowerSampler":
        """Take a first reading and start sampling."""
        self._t0 = time.monotonic()
        self.samples.append(self.transport.power_w())
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        """Stop sampling, take a last reading and note the span."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.samples.append(self.transport.power_w())
        self._t1 = time.monotonic()

    def mean(self) -> dict[str, float]:
        """Each meter's mean over the samples, the number of samples and the span; {} without a meter."""
        keys = sorted({k for s in self.samples for k in s})
        if not keys:
            return {}
        out = {k: round(sum(s[k] for s in self.samples if k in s) / sum(1 for s in self.samples if k in s), 2)
               for k in keys}
        return {**out, "samples": len(self.samples), "span_s": round(self._t1 - self._t0, 2)}


def _power_sensors() -> dict[str, str]:
    """Label -> sysfs file of each Grace ACPI power meter (as MWC27 real/telemetry.py)."""
    out = {}
    for d in glob.glob("/sys/class/hwmon/hwmon*/device"):
        try:
            label = Path(d, "power1_oem_info").read_text().strip()
        except OSError:
            continue
        out[label.split(" Power")[0].lower()] = str(Path(d, "power1_average"))
    return out


class FakeTransport:
    """An offline stand-in with a fixed capacity per cell, for tests and dry runs.

    A cell serves min(offered, capacity); its PRB use is offered / capacity,
    capped at 100%. A cell with a DL PRB cap (cell_limits_set dl_max_rbs, as
    the DU's scheduler limits) has capacity × cap / nof_prb and uses at most
    the cap. Power is 250 W + 12 W per active cell + 0.02 W per Mbit/s
    (made-up numbers; they only make energy visible in a dry run).
    """

    def __init__(self, topo: Topology) -> None:
        """An offline DU and CU-CP for one topology: every cell on air, no traffic, no PRB caps."""
        self.topo = topo
        self.locked: set[int] = set()        # nci
        self.traffic: dict | None = None
        self.limits: dict[int, int] = {}     # du_index -> dl_max_rbs (absent or 0: no cap)
        self.log: list[dict] = []
        self.silent: set[int] = set()        # pci: on air but its reports stop (a stale-PM test; plan step 10)

    def du_command(self, cmd: dict) -> dict:
        """Act on a DU command as the real DU would for the fake's state: take the test-mode traffic, switch a
        cell, set or report the PRB caps. Every command is kept in log, so tests can read what was sent.
        """
        self.log.append(cmd)
        if cmd.get("cmd") == "test_mode_traffic_set":
            self.traffic = cmd
        elif cmd.get("cmd") in ("cell_deactivate", "cell_activate"):
            nci = cmd["cgi"]["nci"]
            (self.locked.discard if cmd["cmd"] == "cell_activate" else self.locked.add)(nci)
        elif cmd.get("cmd") == "cell_limits_set":
            for c in cmd["cells"]:
                self.limits[int(c["cell"])] = int(c.get("dl_max_rbs") or 0)
        elif cmd.get("cmd") == "cell_limits_get":
            n = int(cmd.get("nof_cells", 12))
            return {"cells": [{"cell": i, "dl_max_rbs": self.limits.get(i, 0), "ul_max_rbs": 0,
                               "max_ue_grants": 0} for i in range(n)], "period_s": 0.0}
        return {}

    def set_cell(self, cgi: dict, on: bool) -> None:
        """Switch one cell on or off, as at the DU."""
        self.du_command({"cmd": "cell_activate" if on else "cell_deactivate", "cgi": cgi})

    def cells_off(self, topo: Topology, names: list[str]) -> set[str]:
        """The cells of these names that are switched off."""
        return {n for n in names if topo.by_name(n).nci in self.locked}

    def cucp_command(self, cmd: dict) -> dict:
        """Act on a CU-CP command: lock, unlock, or report a cell's state."""
        self.log.append(cmd)
        nci = cmd.get("cgi", {}).get("nci")
        if cmd["cmd"] == "cell_lock":
            self.locked.add(nci)
        elif cmd["cmd"] == "cell_unlock":
            self.locked.discard(nci)
        elif cmd["cmd"] == "cell_status":
            off = nci in self.locked
            return {"admin_state": "locked" if off else "unlocked",
                    "operational_state": "disabled" if off else "enabled", "cell_barred": False}
        return {}

    def _cells(self) -> list[dict]:
        """One DU report's cells: per cell on air (and not silenced), its PRB use and each test UE's served
        rate, from the offered traffic and the cell's capacity under its PRB cap.
        """
        t = self.topo.test_ues_per_cell
        cells = []
        for c in sorted(self.topo.cells, key=lambda c: c.du_index):
            if c.nci in self.locked or c.pci in self.silent:
                continue                       # a deactivated (or silent) cell sends no report
            lay = self.topo.layers[c.layer]
            n_act = self.traffic["active_ues"][c.du_index] if self.traffic else 0
            rates = (self.traffic["dl_mbps"][c.du_index * t: c.du_index * t + n_act]
                     if self.traffic else [])
            offered = sum(rates)
            rbs = self.limits.get(c.du_index) or lay["nof_prb"]
            cap = lay["dl_capacity_mbps"] * rbs / lay["nof_prb"]
            served = min(offered, cap)
            k = served / offered if offered else 0.0
            prb = round(min(1.0, offered / cap) * rbs)
            cells.append({
                "cell_metrics": {"pci": c.pci,
                                 "pdsch_prbs_used_per_tdd_slot_idx": [prb] * 6 + [0] * 4},
                "ue_list": [{"pci": c.pci, "dl_brate": r * k * 1e6, "ul_brate": 0.0} for r in rates],
            })
        return cells

    def du_metrics(self, seconds: float) -> list[dict]:
        """One report, now, whatever the window (the fake has no clock)."""
        now = time.time()
        return [{"timestamp": now, "_rx": now, "cells": self._cells()}]

    def power_w(self) -> dict[str, float]:
        """The made-up server power of the class doc for the cells on air and their traffic."""
        cells = self._cells()
        mbps = sum(u["dl_brate"] for c in cells for u in c["ue_list"]) / 1e6
        return {"module_w": round(250 + 12 * len(cells) + 0.02 * mbps, 1)}

    def wait(self, seconds: float) -> None:
        """Return at once: the fake has nothing to wait for."""
        pass
