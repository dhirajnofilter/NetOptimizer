"""Every TUI screen fits the window and draws without errors (netopt.py App, engine/ui.py).

Drives the real screens with scripted keys at 80x24, 110x32 and 160x50, one separate process per
size, with made-up data only: a test Wi-Fi adapter, test measurements and a temporary state folder.
Everything that would measure, change or read this PC's network is faked; anything that would
change the system is a tripwire that fails the test.

Checked on every frame: no line wider than the window minus one column, no more lines than the
window has, no exception, no tripwire. Also: the diagnosis checklist ticks off its checks, and the
home screen draws live ping graphs.

    python -m unittest tests.test_tui_render -v
    python tests/test_tui_render.py --drive 110 32 <empty folder>    # one size; writes result.json
"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent
SIZES = ((80, 24), (110, 32), (160, 50))
ANSI = re.compile(r"\033\[[0-9;?]*[A-Za-z]")
SPLIT = re.compile(r"\r|\033\[\d+;\d+H|\033\[[su]")  # cursor moves: the text after one starts elsewhere

# ============================================================================ made-up data
GUID = "{00000000-0000-4000-8000-0000000000A1}"  # upper case in braces, as winapi.norm_guid makes it
ETH_GUID = "{00000000-0000-4000-8000-0000000000B2}"
GW, MY_IP, ANCHOR, REGION_IP, STUN_IP = "10.0.0.1", "10.0.0.23", "203.0.113.10", "198.51.100.7", "198.51.100.20"
REGION = "eu-west-2"


def _ping(med: float, loss: float = 0.0, ip: str = ANCHOR, sent: int = 50) -> dict[str, Any]:
    lost = round(sent * loss / 100)
    return {"avg_ms": round(med + 0.4, 1), "ip": ip, "jitter_ms": round(med / 12, 1), "loss_pct": loss, "lost": lost,
            "max_ms": round(med * 1.8, 1), "median_ms": med, "min_ms": round(med * 0.8, 1), "p95_ms": round(med * 1.4, 1),
            "received": sent - lost, "sent": sent, "spikes": 0}


def _hop(ttl: int, ip: str | None, kind: str, med: float, loss: float = 0.0, host: str = "") -> dict[str, Any]:
    h = _ping(med, loss, ip or "", sent=20)
    h.update({"ttl": ttl, "ip": ip, "host": host, "kind": kind, "rtt": [med] * 3})
    if not ip:
        h.update({"loss_pct": 100.0, "received": 0, "lost": 20, "median_ms": None, "rtt": []})
    return h


def _bss(ssid: str, mac: int, band: str, ch: int, rssi: int) -> dict[str, Any]:
    return {"ssid": ssid, "bssid": f"02:00:00:00:00:{mac:02x}", "band": band, "channel": ch, "rssi": rssi, "phy": "802.11ax"}


BSS = [_bss("TestNet", 1, "5 GHz", 36, -55), _bss("Neighbour-A", 2, "5 GHz", 40, -71), _bss("Neighbour-B", 3, "2.4 GHz", 6, -80),
       _bss("Neighbour-C", 4, "5 GHz", 36, -77), _bss("Neighbour-D", 5, "2.4 GHz", 1, -84)]
WLAN = {"autoconf": True, "available": [], "background_scan": True, "band": "5 GHz", "bss": BSS, "bssid": BSS[0]["bssid"],
        "channel": 36, "connected": True, "freq_mhz": 5180, "phy": "802.11ax", "profile": "TestNet", "profiles": ["TestNet"],
        "rssi": -55, "rx_mbps": 866, "signal": 80, "ssid": "TestNet", "state": "connected", "tx_mbps": 866}


def _adapter(guid: str, name: str, kind: str, up: bool) -> dict[str, Any]:
    adv = [{"kw": kw, "name": nm, "value": v, "display": d, "valid_values": ["0", "1"], "valid_display": ["Disabled", "Enabled"]}
           for kw, nm, v, d in (("*PacketCoalescing", "Packet Coalescing", "1", "Enabled"),
                                ("*InterruptModeration", "Interrupt Moderation", "1", "Enabled"),
                                ("RoamAggressiveness", "Roaming Aggressiveness", "3", "3. Medium"),
                                ("*FlowControl", "Flow Control", "0", "Disabled"))]
    a = {"name": name, "index": 7 if kind == "wifi" else 9, "guid": guid,
         "description": "Test Wireless Adapter AX000 160MHz" if kind == "wifi" else "Test Gigabit Ethernet Controller",
         "status": "Up" if up else "Disconnected", "media": "Native 802.11" if kind == "wifi" else "802.3",
         "ndis_medium": 16 if kind == "wifi" else 0, "physical": True, "link_speed": "866.7 Mbps" if up else "0 bps",
         "rx_bps": 866700000 if up else 0, "tx_bps": 866700000 if up else 0, "mac": "02-00-00-00-00-0A",
         "pnp_id": "PCI\\VEN_0000&DEV_0000", "driver_provider": "Test", "driver_version": "1.2.3.4", "driver_date": "2024-01-01",
         "mtu": 1500, "metric": 25, "auto_metric": True, "dhcp": True, "connected": up,
         "addresses": [{"ip": MY_IP, "prefix": 24}] if up else [], "dns": [GW] if up else [], "gateway": GW if up else None,
         "route_metric": 0, "advanced": adv, "bindings": {"ms_tcpip": True, "ms_tcpip6": True, "ms_pacer": True},
         "kind": kind, "class_key": "0001" if kind == "wifi" else "0002", "bus": "PCI", "driver_age_days": 800 if kind == "wifi" else 200,
         "max_speed_mbps": 2402.0 if kind == "wifi" else 1000.0, "link_mbps": 866.7 if up else 0.0, "dns_mode": "dhcp"}
    if kind == "wifi":
        a["wlan"] = copy.deepcopy(WLAN)
    return a


SYS_STATE: dict[str, Any] = {
    "time": "2026-01-01 12:00:00", "admin": True, "collector_ok": True, "collector_error": None,
    "os": {"caption": "Windows Test", "version": "10.0.26000", "build": "26000"}, "machine": {"manufacturer": "Test", "model": "Test PC"},
    "adapters": [_adapter(ETH_GUID, "Ethernet", "ethernet", False), _adapter(GUID, "Wi-Fi", "wifi", True)],
    "qos": [{"name": "NetOptimizer Test", "app": "TestGame.exe", "proto": "UDP", "dscp": 46, "profile": "All"}],
    "teredo": "default", "offload": {"ReceiveSideScaling": "enabled", "ReceiveSegmentCoalescing": "enabled", "Chimney": "disabled",
                                     "TaskOffload": "enabled", "PacketCoalescingFilter": "enabled"},
    "udp": {"uro": "enabled", "uso": "enabled"}, "tcp": {"congestion": "cubic", "autotuning": "normal"},
    "services": {n: {"status": "Running", "start_type": "Automatic", "display": d} for n, d in
                 (("DoSvc", "Delivery Optimization"), ("BITS", "Background Intelligent Transfer Service"), ("WlanSvc", "WLAN AutoConfig"))},
    "legacy_firewall_rules": 0, "errors": [],
    "power": {"scheme": "381b4222-f694-41f0-9685-ff5bb260df2e", "on_ac": True, "has_battery": True, "battery_pct": 90, "saver": False,
              "wifi_ac": 0, "wifi_dc": 3, "aspm_ac": 0, "aspm_dc": 2, "usb_ac": 1, "usb_dc": 1},
    "primary": GUID,
    "games": {"running": [], "riot": {"client": None, "valorant_dir": None, "lol_dir": None},
              "valorant": {"installed": False, "config": {}, "network_smoothing": "0"}},
}

VALORANT = {"logs_found": 3, "burst_events": 4, "burst_packets": 37, "stall_events": 1, "stall_max_s": 0.62,
            "sessions": [{"file": f"ShooterGame_{i}.log", "duration_s": 1800 + 60 * i, "in_packets": 120000 + i, "loss_pct": 0.1 * i,
                          "lost": 12 * i, "ooo_pct": 0.01, "out_of_order": 3} for i in range(3)],
            "servers": ["198.51.100.30:7000", "198.51.100.31:7001"], "pods": {"test-pod-1": 31.0, "test-pod-2": 48.0},
            "preferred_pod": "test-pod-1", "shard": "eu", "glz_host": "glz.test", "last_server": "198.51.100.30:7000",
            "avg_loss_pct": 0.1, "avg_ooo_pct": 0.01, "play_minutes": 93, "newest_log_age_days": 1.5}

HOPS = [_hop(1, GW, "home", 1.5, host="router.test"), _hop(2, "100.64.0.1", "cgnat", 6.2), _hop(3, None, "unknown", 0.0),
        _hop(4, "203.0.113.1", "internet", 12.8, loss=20.0), _hop(5, REGION_IP, "internet", 31.0)]
BUNDLE: dict[str, Any] = {
    "time": "2026-01-01 12:00:00", "full": False,
    "targets": {"gateway": GW, "region": REGION, "region_host": f"dynamodb.{REGION}.amazonaws.com", "region_name": "Test region"},
    "path_target": f"dynamodb.{REGION}.amazonaws.com",
    "gateway": _ping(1.6, ip=GW), "anchor": _ping(14.2), "region": _ping(31.5, ip=REGION_IP), "region_tcp": _ping(33.0, ip=REGION_IP),
    "udp": _ping(32.4, loss=3.0, ip=STUN_IP),
    "dns": [{"server": s, "provider": p, "median_ms": m, "avg_ms": m + 1, "max_ms": m * 2, "failures": 0, "healthy": True,
             "private": s.startswith("10."), "sent": 9}
            for s, p, m in (("1.1.1.1", "Cloudflare", 9.8), ("8.8.8.8", "Google", 12.1), (GW, "Current", 21.0), ("9.9.9.9", "Quad9", 25.0))],
    "mtu": {"capped_by_local": True, "frag_needed_from": None, "local_mtu": 1500, "max_payload": 1472, "path_mtu": 1500,
            "pmtud_blackhole": False, "target": ANCHOR},
    "path": {"hops": HOPS, "ip": REGION_IP, "reached": True, "target": f"dynamodb.{REGION}.amazonaws.com",
             "summary": {"biggest_jump_between": [4, 5], "biggest_jump_ms": 18.2, "cgnat": True, "double_nat": False, "final_loss": 0.0,
                         "first_hop": {"ttl": 1, "ip": GW, "kind": "home"}, "loss_onset": None, "rate_limited_hops": [4], "tunnel": False}},
    "valorant": VALORANT,
}
BLOAT = {"target": ANCHOR, "idle": {"median_ms": 15.0, "p95_ms": 19.0, "loss_pct": 0.0},
         "download": {"median_ms": 41.0, "p95_ms": 60.0, "loss_pct": 0.0, "mbps": 180.5, "bytes": 1},
         "upload": {"median_ms": 190.0, "p95_ms": 350.0, "loss_pct": 1.0, "mbps": 41.2, "bytes": 1},
         "download_delta_ms": 26.0, "upload_delta_ms": 175.0, "download_grade": "B", "upload_grade": "F", "grade": "F"}
QUICK_STEPS = 11      # netopt.CHECKS without "bloat"
QUICK_TICKS = 9       # all but udp (3% loss: a red cross) and valorant (burst events: a yellow "!")


# ============================================================================ the driver (child process)
class Done(BaseException):
    """The scripted keys ran out: the screen is left as a user would leave it."""


class Screen(io.TextIOBase):
    def __init__(self) -> None:
        self.buf: list[str] = []

    def write(self, s: str) -> int:
        self.buf.append(s)
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def take(self) -> str:
        out, self.buf = "".join(self.buf), []
        return out


def frame_issues(name: str, out: str, cols: int, rows: int) -> list[str]:
    """Layout problems in everything a screen wrote: each '\\033[H' (cursor home) starts a frame."""
    issues = []
    for fi, fr in enumerate(f for f in out.split("\033[H") if f.strip()):
        lines = fr.replace("\033[2J", "").replace("\033[3J", "").split("\n")
        if len(lines) > rows:
            issues.append(f"{name} frame {fi}: {len(lines)} lines in a {rows}-line window")
        for li, ln in enumerate(lines):
            for seg in SPLIT.split(ln):
                vis = ANSI.sub("", seg)
                if len(vis) > cols - 1:
                    issues.append(f"{name} frame {fi} line {li}: {len(vis)} columns in a {cols}-column window: {vis[:60]!r}")
    return issues


def drive(cols: int, rows: int, base: Path) -> None:
    sys.path.insert(0, str(ROOT))
    import netopt
    from engine import (actions, diagnose, executor, games, guardian, journal, probes, shaper, system, tasks, tweaks, ui,
                        util, watcher, winapi)
    mods = [netopt, actions, diagnose, executor, games, guardian, journal, probes, shaper, system, tasks, tweaks, util, watcher, winapi]
    trips: list[str] = []

    def trip(name: str) -> Callable[..., Any]:
        def f(*_a: Any, **_k: Any) -> Any:
            trips.append(name)
            raise RuntimeError(f"TRIPWIRE {name}")
        return f

    # ---- every file the app reads or writes lives in <base>
    moved = {ROOT / "state": base / "state", ROOT / "logs": base / "logs", ROOT / "backups": base / "backups"}
    for d in moved.values():
        d.mkdir(parents=True, exist_ok=True)
    for m in mods:
        for name, val in list(vars(m).items()):
            if isinstance(val, Path):
                for src, dst in moved.items():
                    if val == src or src in val.parents:
                        setattr(m, name, dst / val.relative_to(src))
    state_dir = base / "state"
    jpath = state_dir / "journal.json"
    netopt.Journal = lambda: journal.Journal(jpath)  # Journal's default path is bound when the class is defined
    netopt.migrate_v1 = lambda _j, _s: 0

    # ---- nothing may change the system or run a command
    for m, names in ((actions, ["apply_changes", "restore", "create_restore_point", "verify"]),
                     (guardian, ["start", "stop", "cleanup", "reserve"]), (watcher, ["install", "uninstall"]),
                     (shaper, ["calibrate", "apply", "remove"]), (tasks, ["register", "delete", "start"]), (executor, ["execute"]),
                     (netopt, ["relaunch_as_admin"]), (winapi, ["Pinger", "shell_runas"])):
        for n in names:
            setattr(m, n, trip(f"{m.__name__}.{n}"))
    for m in mods:
        for n in ("run", "run_ps_text", "run_ps_file"):
            if callable(getattr(m, n, None)):
                setattr(m, n, trip(f"{m.__name__}.{n}"))

    # ---- the system, as read: one test Wi-Fi adapter
    system.audit = lambda: copy.deepcopy(SYS_STATE)
    admin = {"on": True}
    winapi.is_admin = lambda: admin["on"]

    class FakeWlan:
        def __enter__(self) -> "FakeWlan":
            return self

        def __exit__(self, *_exc: Any) -> None:
            pass

        def ok(self) -> bool:
            return True

        def close(self) -> None:
            pass

        def scan(self, _guid: str) -> bool:
            return True

        def bss_list(self, _guid: str) -> list[dict[str, Any]]:
            return copy.deepcopy(BSS)

        def connection(self, _guid: str) -> dict[str, Any]:
            return {"state": "connected", "ssid": "TestNet", "bssid": BSS[0]["bssid"], "tx_mbps": 866}

        def query_int(self, _guid: str, code: Any, signed: bool = False) -> int:
            return -55 if signed else 36

    winapi.WlanClient = FakeWlan

    # ---- measurements
    def fake_measure(state: Any, settings: Any, cat: Any, full: bool = False, progress: Any = None, step: Any = None) -> dict[str, Any]:
        step = step or (lambda *_a: None)
        for k in ["pick", "gateway", "anchor", "region", "region_tcp", "udp", "dns", "mtu", "path"] + (["bloat"] if full else []) + ["valorant"]:
            step(k, "run", None)
            time.sleep(0.01)
            step(k, "done", ANCHOR if k == "pick" else copy.deepcopy(BLOAT if k == "bloat" else BUNDLE[k]))
        b = copy.deepcopy(BUNDLE)
        b["full"] = full
        if full:
            b["bloat"] = copy.deepcopy(BLOAT)
        return b

    diagnose.measure = fake_measure
    diagnose.save_report = lambda *_a: r"logs\report_test.json"
    probes.pick_anchor = lambda *_a, **_k: ANCHOR
    probes.resolve = lambda *_a, **_k: REGION_IP
    probes.find_stun = lambda *_a, **_k: (STUN_IP, 3478)
    probes.path_analysis = lambda *_a, **_k: copy.deepcopy(BUNDLE["path"])
    probes.path_mtu = lambda *_a, **_k: copy.deepcopy(BUNDLE["mtu"])
    probes.dns_benchmark = lambda *_a, **_k: copy.deepcopy(BUNDLE["dns"])
    probes.bufferbloat = lambda *_a, **_k: copy.deepcopy(BLOAT)
    probes.region_scan = lambda regs, count=3: [{"id": r["id"], "name": r.get("name"), "min_ms": 12.0 + 9 * i, "median_ms": 14.0 + 9 * i}
                                                for i, r in enumerate(regs)]
    netopt.measure_for_plan = lambda _s: (copy.deepcopy(BUNDLE["mtu"]), copy.deepcopy(BUNDLE["dns"]))
    games.valorant_logs = lambda *_a, **_k: copy.deepcopy(VALORANT)
    games.riot_install = lambda: {"client": None, "valorant_dir": None, "lol_dir": None}
    found = [{"exe": f"TestGame{i}.exe", "name": f"Test Game {i}", "source": s} for i, s in enumerate(("steam", "epic", "xbox"))]
    games.discover = lambda *_a, **_k: copy.deepcopy(found)
    games.trigger_processes = lambda cat, settings=None, discovered=None: ["VALORANT-Win64-Shipping.exe"] + [g["exe"] for g in found]

    def run_probe(self: Any) -> None:
        """Two minutes of made-up pings at once (one lost now and then), instead of pinging."""
        t_end, base_ms = time.time(), self.thr[0] * 0.6
        n = int(130 / self.interval)
        with self.lock:
            for i in range(n):
                t = t_end - (n - i) * self.interval
                rtt = None if i % 37 == 5 else base_ms + (i % 7) * base_ms * 0.15 + (base_ms * 3 if i % 53 == 9 else 0)
                self.samples.append((t, rtt))
                self.sent += 1
                self.lost += rtt is None
        self.events.put((t_end - 3, self.role, "loss", None))
        self.events.put((t_end - 2, self.role, "spike", base_ms * 4))

    netopt._Probe.run = run_probe

    # ---- plan and journal: a change or three for every fix
    def fake_plan(state: Any, settings: Any, cat: Any, mtu: Any, dns: Any, ids: list[str] | None = None) -> tuple[dict[str, Any], list[str]]:
        plan = {}
        for i, t in enumerate(tweaks.TWEAKS):
            if ids is not None and t.id not in ids:
                continue
            plan[t.id] = [tweaks.change(t, f"test/{t.id}/{n}", "reg",
                                        {"path": r"HKCU\Software\NetOptimizerTest", "name": f"{t.id}{n}", "type": "REG_DWORD"},
                                        {"exists": True, "value": 1, "type": "REG_DWORD"}, {"exists": False, "value": None, "type": None},
                                        f"{t.title}: test setting {n} (not set) -> 1", restart=GUID if t.layer == "adapter" else None)
                          for n in range(1 + i % 3)]
        return plan, ["Some fixes need a measurement first (test note)."]

    netopt.make_plan = fake_plan
    entries = {}
    for i, (lid, _lname) in enumerate(tweaks.LAYERS[:6]):
        entries[f"test/{lid}"] = {"kind": "reg", "layer": lid, "source": "v1" if i == 0 else "v2", "time": "2026-01-01 12:00:00",
                                  "params": {"path": r"HKCU\Software\NetOptimizerTest", "name": lid, "type": "REG_DWORD"},
                                  "original": {"exists": True, "value": 0, "type": "REG_DWORD"}, "summary": f"Test setting of {lid}"}
    util.write_json(jpath, {"version": 2, "created": "2026-01-01 12:00:00", "meta": {"v1_migrated": True}, "entries": entries})

    def fake_pending_restore(jn: Any, state: Any, layers: list[str] | None = None) -> list[dict[str, Any]]:
        out = []
        for n, (key, e) in enumerate(jn.entries.items()):
            if layers and e.get("layer") not in layers:
                continue
            cur = None if n == 4 else {"exists": True, "value": 0 if n == 5 else 1, "type": "REG_DWORD"}
            out.append({"key": key, "kind": e["kind"], "layer": e.get("layer"), "params": e["params"], "value": e["original"],
                        "summary": e.get("summary", key), "current": cur, "source": e.get("source"), "needed": n != 5})
        return out

    netopt.pending_restore = fake_pending_restore

    # ---- Game Mode files: automatic profile on, a watcher "running" (this process), one finished session
    util.write_json(state_dir / "settings.json", {"game": "valorant", "region": REGION, "region_source": "test", "shaper_pct": 60})
    util.write_json(watcher.AUTO_FILE, {"enabled": True})
    util.write_json(watcher.STATE_FILE, {"pid": os.getpid(), "started": "2026-01-01 11:00:00"})
    ev = ["20:15:01 Wi-Fi scan lock ON for 'Wi-Fi' (background scan off=True, streaming mode=True)", "20:15:01 Paused: DoSvc",
          "20:15:02 Upload shaper skipped: not calibrated for this network yet (Game Mode > C)",
          "20:15:02 Game detected: TestGame0.exe - profile active", "21:40:10 Game closed - releasing", "21:40:11 Ended - everything restored"]
    util.write_json(guardian.LAST_FILE, {"auto": True, "mode": "soft", "reason": "game_closed", "ended_ts": time.time() - 3 * 3600, "events": ev})
    fs = diagnose.findings(SYS_STATE, BUNDLE, {})
    score, verdict = diagnose.verdict(fs)
    util.write_json(netopt.LAST_DIAG, {"time": "2026-01-01 12:00:00", "ts": time.time() - 30 * 3600, "primary": GUID, "score": score,
                                       "verdict": verdict, "findings": fs, "report": r"logs\report_test.json", "bundle": BUNDLE, "pending": []})

    # ---- the terminal: a fixed size, scripted keys, everything written is captured
    keys: list[Any] = []
    ui.size = lambda: (cols, rows)

    def key(timeout: float | None = None) -> str | None:
        if timeout is not None:
            time.sleep(0.01)
            if keys and keys[0] == "~":  # "~": timed waits pass until the next blocking read
                return None
        while keys and keys[0] == "~":
            keys.pop(0)
        if not keys:
            raise Done()
        return keys.pop(0)

    def read_line(_prompt: str) -> str:
        return keys.pop(0)[4:] if keys and str(keys[0]).startswith("TXT:") else ""

    ui.key, ui.read_line, ui.flush_keys = key, read_line, lambda: None
    scr = Screen()
    real_stdout, sys.stdout = sys.stdout, scr

    app = netopt.App(netopt.parse_args(["--no-elevate"]), [])
    app.refresh()
    app.live.follow(app)  # start the home screen's (fake) pings now, so the first home frames have graphs
    t0 = time.time()
    while not app.live.probes and time.time() - t0 < 10:
        time.sleep(0.02)
    time.sleep(0.1)
    scr.take()

    def variant(on_admin: bool, gm_active: bool) -> Callable[[], None]:
        def setup() -> None:
            admin["on"] = on_admin
            guardian.status = real_status if not gm_active else (lambda: {
                "active": True, "auto": True, "mode": "soft", "game": "TestGame0.exe", "phase": "playing",
                "started": "2026-01-01 20:15:01", "events": ev[:4]})
            app._head = (0.0, 0, [])
        return setup

    real_status = guardian.status
    plain = variant(True, False)
    screens: list[tuple[str, Callable[[], Any], list[Any], Callable[[], None]]] = [
        ("home", app.main_menu, [None, None, "DOWN", "DOWN", None, "UP", "q"], plain),
        ("home, read-only", app.main_menu, [None, "q"], variant(False, False)),
        ("home, Game Mode on", app.main_menu, [None, "q"], variant(True, True)),
        ("diagnose menu", app.diagnose, ["DOWN", "ESC"], plain),
        ("diagnose quick", lambda: app.diagnose(False), ["~", "DOWN", "PGDN", "END", "HOME", "ESC"], plain),
        ("diagnose full", lambda: app.diagnose(True), ["~", "PGDN", "ESC"], plain),
        ("monitor", app.monitor, [None, None, None, "p", "r", None, "q"], plain),
        ("lab menu", app.lab, ["DOWN", "DOWN", "UP", "ESC"], plain),
        ("lab path", app.lab_path, ["TXT:", "PGDN", "ESC"], plain),
        ("lab mtu", app.lab_mtu, ["ESC"], plain),
        ("lab dns", app.lab_dns, ["ESC"], plain),
        ("lab bloat", app.lab_bloat, ["y", "ESC"], plain),
        ("lab regions", app.lab_regions, ["ESC"], plain),
        ("lab valorant", app.lab_valorant, ["PGDN", "ESC"], plain),
        ("lab adapters", app.lab_adapters, ["PGDN", "ESC"], plain),
        ("optimize recommended", app.optimize, ["r", "DOWN", " ", " ", "ENTER", "n"], plain),
        ("optimize maximum", app.optimize, ["m", "a", "ENTER", "ESC"], plain),
        ("optimize custom", app.optimize, ["c", "PGDN", "PGUP", "ESC"], plain),
        ("game mode", app.game_mode, ["DOWN", None, "p", "u", "v", "l", "END", "ESC"], plain),
        ("game mode, on", app.game_mode, [None, "ESC"], variant(True, True)),
        ("games list", app.games_list, ["x"], plain),
        ("restore center", app.restore_center, ["d", "PGDN", "ESC", "l", "ESC", "a", "n", "ESC"], plain),
        ("advisor", app.advisor, ["PGDN", "ESC"], plain),
        ("settings", app.settings_screen, ["5", "3", "2", "DOWN", "DOWN", "ESC", "ESC"], plain),
        ("pick region", app.pick_region, ["END", "ENTER"], plain),
    ]
    results = []
    for name, fn, script, setup in screens:
        setup()
        keys[:] = list(script)
        err = None
        try:
            fn()
        except Done:
            pass
        except Exception:  # noqa: BLE001 - reported to the test
            err = traceback.format_exc()
        time.sleep(0.05)  # let spinners blank themselves
        out = scr.take()
        frames = [ANSI.sub("", f) for f in out.split("\033[H") if f.strip()]
        results.append({"name": name, "error": err, "frames": len(frames), "issues": frame_issues(name, out, cols, rows),
                        "left_keys": [k for k in keys if k != "~"], "text": frames})
    sys.stdout = real_stdout
    app.live.close()

    check = [f for r in results if r["name"] == "diagnose quick" for f in r["text"] if "Diagnose - quick check" in f]
    last = check[-1] if check else ""
    home = [f for r in results if r["name"] == "home" for f in r["text"]]
    summary = {
        "screens": [{k: v for k, v in r.items() if k != "text"} for r in results],
        "trips": trips,
        "checklist": {"frames": len(check), "ticks": last.count(ui.TICK), "crosses": last.count(ui.CROSS),
                      "done": f"{QUICK_STEPS}/{QUICK_STEPS} done" in last},
        "home_graphs": any("Live ping" in f and any(c in f for c in ui.BLOCKS[:-1]) for f in home),
    }
    (base / "result.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")


# ============================================================================ the test
def _real_files() -> dict[str, tuple[int, int]]:
    """The real files a TUI screen could write: they must not change."""
    out = {}
    for name in ("settings.json", "last_diagnosis.json", "journal.json"):
        p = ROOT / "state" / name
        if p.exists():
            st = p.stat()
            out[name] = (st.st_size, st.st_mtime_ns)
    return out


class ScreensFit(unittest.TestCase):
    maxDiff = None

    def run_size(self, cols: int, rows: int) -> dict[str, Any]:
        base = Path(tempfile.mkdtemp(prefix="netopt_tui_"))
        try:
            p = subprocess.run([sys.executable, str(HERE), "--drive", str(cols), str(rows), str(base)], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=300)
            res = base / "result.json"
            self.assertTrue(res.exists(), f"the driver crashed:\n{p.stderr[-4000:]}")
            return json.loads(res.read_text(encoding="utf-8"))
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_every_screen_fits_the_window(self) -> None:
        before = _real_files()
        for cols, rows in SIZES:
            with self.subTest(size=f"{cols}x{rows}"):
                res = self.run_size(cols, rows)
                self.assertEqual({s["name"]: s["error"] for s in res["screens"] if s["error"]}, {})
                self.assertEqual(res["trips"], [], "something tried to change the system")
                self.assertEqual([i for s in res["screens"] for i in s["issues"]], [])
                self.assertEqual({s["name"]: s["frames"] for s in res["screens"] if not s["frames"]}, {}, "screens that drew nothing")
                self.assertEqual({s["name"]: s["left_keys"] for s in res["screens"] if s["left_keys"]}, {},
                                 "screens that left before all their keys were used")
                cl = res["checklist"]
                self.assertGreater(cl["frames"], 1, "the diagnosis checklist never redrew")
                self.assertEqual((cl["ticks"], cl["crosses"], cl["done"]), (QUICK_TICKS, 1, True), cl)
                self.assertTrue(res["home_graphs"], "the home screen drew no live ping graph")
        self.assertEqual(_real_files(), before, "a real file in state\\ changed")


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--drive":
        drive(int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]))
    else:
        unittest.main()
