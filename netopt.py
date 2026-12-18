#!/usr/bin/env python3
"""NetOptimizer 2.1 - find, fix and monitor network problems for online gaming (Windows 10/11).

Run without arguments for the interactive app, or `netopt.py --help` for scriptable commands.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 9):
    sys.stderr.write("NetOptimizer needs Python 3.9 or newer.\n")
    sys.exit(1)

import argparse
import collections
import concurrent.futures as cf
import csv
import json
import queue
import socket
import statistics
import subprocess
import threading
import time
import traceback
from typing import Any, Callable

from engine import actions, diagnose, games, guardian, probes, shaper, system, tweaks, ui, watcher, winapi
from engine.executor import describe
from engine.journal import Journal, migrate_v1, pending_restore
from engine.tweaks import BY_ID, LAYER_NAMES, LAYERS
from engine.ui import BOLD, CYAN, GREEN, GREY, MAGENTA, RED, RESET, YELLOW
from engine.util import LOGS, ROOT, STATE, VERSION, ensure_dirs, log, now, read_json, stamp, write_json

SETTINGS_FILE = STATE / "settings.json"
LAST_DIAG = STATE / "last_diagnosis.json"
CACHE_MAX_AGE = 6 * 3600
DEFAULTS: dict[str, Any] = {
    "game": "valorant", "region": None, "region_source": None, "valorant_smoothing": 0,
    "qos_all_games": True, "guardian_idle_min": 20, "restore_point": False,
    "shaper_on": True, "shaper_pct": shaper.DEFAULT_PCT, "exempt_voice": True, "extra_games": [], "ignored_games": [],
    "gm_mode": "soft",
}
MENU = [  # key, name, short description (menu row), long description (shown for the highlighted item)
    ("1", "Diagnose", "what is wrong, and where", "find what is wrong and where (quick ~15 s, full ~40 s)"),
    ("2", "Live Monitor", "live ping, loss and blame", "real-time ping/loss to router, internet and game region, with blame"),
    ("3", "Network Lab", "route, MTU, DNS, speed, Wi-Fi", "route, MTU, DNS, bufferbloat & speed, Wi-Fi scan, regions, game logs"),
    ("4", "Optimize", "preview and apply fixes", "preview and apply fixes for this PC (Recommended / Maximum / Custom)"),
    ("5", "Game Mode", "gaming profile while you play", "upload shaper, Wi-Fi scan lock, paused downloads - automatic or manual"),
    ("6", "Restore Center", "undo any or all changes", "undo any or all changes, including v1's"),
    ("7", "Router & ISP Advisor", "router and ISP fixes", "fixes that have to be made on the router or by the ISP"),
    ("8", "Settings", "game, region, preferences", "game, region and preferences"),
]
HOP_KIND = {"home": "home", "isp-private": "ISP", "cgnat": "ISP (CGNAT)", "tunnel": "ISP tunnel", "internet": "internet", "unknown": "?"}


# =========================================================================== helpers
def load_settings() -> dict[str, Any]:
    s = read_json(SETTINGS_FILE, {})
    if not isinstance(s, dict):
        s = {}
    return {**DEFAULTS, **{k: v for k, v in s.items() if k in DEFAULTS}}


def save_settings(s: dict[str, Any]) -> None:
    write_json(SETTINGS_FILE, s)


def ms(v: float | None, good: float = 30.0, bad: float = 80.0) -> str:
    if v is None:
        return f"{GREY}-{RESET}"
    return f"{ui.ms_color(v, good, bad)}{v:.1f} ms{RESET}"


def lossf(v: float | None) -> str:
    if v is None:
        return f"{GREY}-{RESET}"
    return f"{ui.loss_color(v)}{v:.1f}%{RESET}"


def speed(mbps: float | None) -> str:
    if not mbps:
        return "?"
    return f"{mbps / 1000:.3g} Gbps" if mbps >= 1000 else f"{mbps:g} Mbps"


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    d = max(0.0, time.time() - ts)
    if d < 90:
        return "just now"
    if d < 5400:
        return f"{d / 60:.0f} min ago"
    if d < 172800:
        return f"{d / 3600:.0f} h ago"
    return f"{d / 86400:.0f} days ago"


def grade_txt(g: str | None) -> str:
    col = {"A+": GREEN, "A": GREEN, "B": CYAN, "C": YELLOW, "D": RED, "F": RED}.get(g or "", GREY)
    return f"{col}{BOLD}{g or '?'}{RESET}"


def rssi_txt(v: int | None) -> str:
    if v is None:
        return f"{GREY}?{RESET}"
    col = GREEN if v >= -60 else (YELLOW if v >= -70 else RED)
    return f"{col}{v} dBm{RESET}"


def game_name(cat: dict[str, Any], gid: str | None) -> str:
    return (cat.get("games", {}).get(gid or "") or {}).get("name", gid or "?")


def friendly(kind: str, v: dict[str, Any] | None, params: dict[str, Any], state: dict[str, Any]) -> str:
    """describe(), but NIC values are shown with the driver's own display text."""
    if kind == "nicadv" and v is not None:
        a = system.adapter(state, params.get("guid"))
        p = next((x for x in (a or {}).get("advanced", []) if str(x.get("kw", "")).lower() == str(params.get("keyword", "")).lower()), None)
        if p:
            names = dict(zip([str(x) for x in p.get("valid_values") or []], p.get("valid_display") or []))
            return names.get(str(v.get("value")), str(v.get("value")))
    return describe(kind, v, params)


def emit(*lines: str) -> None:
    """CLI output: colours only on a real console."""
    if sys.stdout is None:
        return
    tty = sys.stdout.isatty()
    for line in lines:
        print(line if tty else ui.ANSI_RE.sub("", line))


def ensure_region(settings: dict[str, Any], cat: dict[str, Any], scan: bool = True) -> str | None:
    if settings.get("region"):
        return settings["region"]
    region, src = games.region_from_valorant(cat), "VALORANT logs"
    if not region and scan:
        res = probes.region_scan(cat.get("regions", []), count=2)
        if res and res[0].get("min_ms") is not None:
            region, src = res[0]["id"], "latency scan"
    if region:
        settings["region"], settings["region_source"] = region, src
        save_settings(settings)
    return region


def cached_measurements(last: Any, state: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
    """MTU + DNS results from the last diagnosis, if recent and on the same connection."""
    if not isinstance(last, dict) or time.time() - (last.get("ts") or 0) > CACHE_MAX_AGE or last.get("primary") != state.get("primary"):
        return None, None
    b = last.get("bundle") or {}
    mtu = b.get("mtu") if isinstance(b.get("mtu"), dict) and b["mtu"].get("path_mtu") else None
    dns = b.get("dns") if isinstance(b.get("dns"), list) and b["dns"] else None
    return mtu, dns


def measure_for_plan(state: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    prim = system.primary(state) or {}
    anchor = probes.pick_anchor()
    with cf.ThreadPoolExecutor(max_workers=2) as ex:
        f_mtu = ex.submit(probes.path_mtu, anchor, prim.get("mtu"))
        f_dns = ex.submit(probes.dns_benchmark, prim.get("dns"), prim.get("gateway"))
        return f_mtu.result(), f_dns.result()


def make_plan(state: dict[str, Any], settings: dict[str, Any], cat: dict[str, Any], mtu: dict[str, Any] | None,
              dns: list[dict[str, Any]] | None, ids: list[str] | None = None) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    ctx = tweaks.Ctx(state, settings, cat, mtu=mtu, dns=dns if isinstance(dns, list) else None)
    return tweaks.plan_all(ctx, ids), ctx.notes


def save_last(state: dict[str, Any], bundle: dict[str, Any], fs: list[dict[str, Any]], score: int, verdict: str,
              report: str, pending: dict[str, Any]) -> dict[str, Any]:
    data = {"time": now(), "ts": time.time(), "primary": state.get("primary"), "score": score, "verdict": verdict,
            "findings": fs, "report": report, "bundle": bundle, "pending": sorted(pending)}
    write_json(LAST_DIAG, data)
    return data


def relaunch_as_admin(argv: list[str]) -> bool:
    params = subprocess.list2cmdline([str(ROOT / "netopt.py")] + [a for a in argv if a != "--no-elevate"])
    return winapi.shell_runas(sys.executable, params, str(ROOT))


# =========================================================================== report builders (TUI + CLI)
def report_lines(b: dict[str, Any], fs: list[dict[str, Any]], score: int, verdict: str, w: int) -> list[str]:
    out = ["", f"  Health  {ui.score_bar(score)}   {BOLD}{verdict}{RESET}", ""]
    tg = b.get("targets") or {}
    rows: list[list[str]] = []

    def row(name: str, r: Any, good: float, bad: float, note: str) -> None:
        if not isinstance(r, dict):
            return
        if r.get("error") and not r.get("received"):
            rows.append([name, f"{GREY}-{RESET}", "", "", "", f"{GREY}{r['error']}{RESET}"])
            return
        rows.append([name, ms(r.get("median_ms"), good, bad), ms(r.get("p95_ms"), good * 1.5, bad * 1.5),
                     ms(r.get("jitter_ms"), max(1.0, good / 5), max(3.0, bad / 5)), lossf(r.get("loss_pct")), f"{GREY}{note}{RESET}"])

    row("Router", b.get("gateway"), 3, 10, tg.get("gateway") or "")
    row("Internet (ping)", b.get("anchor"), 30, 80, (b.get("anchor") or {}).get("target", "") if isinstance(b.get("anchor"), dict) else "")
    row("Game region (ping)", b.get("region"), 50, 100, tg.get("region_name") or "")
    row("Game region (TCP)", b.get("region_tcp"), 50, 100, "connection set-up time")
    row("UDP (game-like)", b.get("udp"), 40, 90, (b.get("udp") or {}).get("target", "") if isinstance(b.get("udp"), dict) else "")
    out += ui.table(rows, ["Measurement", "Median", "p95", "Jitter", "Loss", ""], maxw=w)

    extra = []
    m = b.get("mtu") or {}
    if m.get("path_mtu"):
        extra.append(f"Path MTU {m['path_mtu']}")
    dns = b.get("dns")
    if isinstance(dns, list) and dns:
        cur = next((r for r in dns if r["provider"] == "Current"), None)
        if cur:
            extra.append(f"your DNS {cur['server']} {ms(cur['median_ms'], 20, 60)}")
        extra.append(f"fastest DNS {dns[0]['server']} {ms(dns[0]['median_ms'], 20, 60)}")
    s = (b.get("path") or {}).get("summary") or {}
    hops = (b.get("path") or {}).get("hops") or []
    if hops:
        extra.append(f"route {len(hops)} hops" + (f", loss starts at hop {s['loss_onset']['ttl']}" if s.get("loss_onset") else ", no persistent loss"))
    if extra:
        out += ["", "  " + f" {GREY}|{RESET} ".join(extra)]
    bl = b.get("bloat") or {}
    if bl and not bl.get("error"):
        dn, up = (bl.get("download") or {}).get("mbps"), (bl.get("upload") or {}).get("mbps")
        out.append(f"  Bufferbloat {grade_txt(bl.get('grade'))}  (ping rises +{bl.get('download_delta_ms')} ms while downloading "
                   f"[{grade_txt(bl.get('download_grade'))}], +{bl.get('upload_delta_ms')} ms while uploading [{grade_txt(bl.get('upload_grade'))}])"
                   f"   {GREY}speed ~{dn} down / ~{up} up Mbps{RESET}")
    out += ["", ui.title("Findings", w=w)]
    for f in fs:
        out.append(f"  {ui.badge(f['sev'])} {BOLD}{f['title']}{RESET}" + (f"  {GREEN}[fixable in Optimize]{RESET}" if f.get("tweaks") else ""))
        out += [f"{GREY}{x}{RESET}" for x in ui.wrap(f.get("detail", ""), w, "         ")]
        if f.get("fix"):
            out += [f"{CYAN}{x}{RESET}" for x in ui.wrap("-> " + f["fix"], w, "         ", "            ")]
    return out


def path_lines(res: dict[str, Any], w: int | None = None) -> list[str]:
    if not res.get("hops"):
        return ["", f"  {RED}No route found: {res.get('error', 'no hop answered')}{RESET}"]
    s = res.get("summary") or {}
    rl = set(s.get("rate_limited_hops") or [])
    rows = []
    for h in res["hops"]:
        if not h.get("ip"):
            rows.append([str(h["ttl"]), f"{GREY}*{RESET}", "", "", f"{GREY}no reply{RESET}", "", "", ""])
            continue
        note = f"{GREY}de-prioritises replies (ignore its loss){RESET}" if h["ttl"] in rl else ""
        rows.append([str(h["ttl"]), h["ip"], ui.trunc(h.get("host") or "", 40), HOP_KIND.get(h.get("kind", ""), "?"),
                     lossf(h.get("loss_pct")), ms(h.get("median_ms"), 30, 80), ms(h.get("jitter_ms"), 3, 10), note])
    out = [""] + ui.table(rows, ["Hop", "Address", "Name", "Where", "Loss", "Median", "Jitter", ""], maxw=w) + [""]
    out.append(f"  Destination {res.get('ip')}: " + (f"{GREEN}reached{RESET}" if res.get("reached") else
                                                     f"{YELLOW}did not answer (many servers ignore ping - not a fault){RESET}"))
    if s.get("loss_onset"):
        o = s["loss_onset"]
        out.append(f"  {RED}Loss starts at hop {o['ttl']} ({o['ip']}, {HOP_KIND.get(o['kind'], o['kind'])}) and continues to the end "
                   f"({s.get('final_loss')}% at the destination).{RESET}")
    elif s.get("final_loss") is not None:
        out.append(f"  {GREEN}No loss that persists to the destination ({s['final_loss']}% at the end).{RESET}")
    if rl:
        out.append(f"  {GREY}Loss shown only on hop{'s' if len(rl) > 1 else ''} {', '.join(str(x) for x in sorted(rl))} is routers "
                   f"de-prioritising traceroute replies, not real loss.{RESET}")
    if s.get("biggest_jump_between") and (s.get("biggest_jump_ms") or 0) >= 5:
        a, z = s["biggest_jump_between"]
        out.append(f"  Largest lasting latency step: +{s['biggest_jump_ms']} ms between hop {a} and hop {z}.")
    if s.get("double_nat"):
        out.append(f"  {YELLOW}Double NAT: two home routers in a row (see Router & ISP Advisor).{RESET}")
    if s.get("cgnat"):
        out.append(f"  {CYAN}Carrier-grade NAT (100.64.x.x) inside your ISP.{RESET}")
    if s.get("tunnel"):
        out.append(f"  {CYAN}ISP tunnels IPv4 inside IPv6 (192.0.0.x hop: DS-Lite / 464XLAT).{RESET}")
    return out


def bloat_lines(bl: dict[str, Any], w: int | None = None) -> list[str]:
    if bl.get("error"):
        return ["", f"  {RED}Test failed: {bl['error']}{RESET}"]
    idle, dn, up = bl.get("idle") or {}, bl.get("download") or {}, bl.get("upload") or {}
    rows = [["Idle", ms(idle.get("median_ms")), ms(idle.get("p95_ms")), lossf(idle.get("loss_pct")), "", "", ""]]
    for name, ph, key in (("Downloading", dn, "download"), ("Uploading", up, "upload")):
        rows.append([name, ms(ph.get("median_ms")), ms(ph.get("p95_ms")), lossf(ph.get("loss_pct")),
                     f"+{bl.get(key + '_delta_ms')} ms", grade_txt(bl.get(key + "_grade")), f"~{ph.get('mbps')} Mbps"])
    out = [""] + ui.table(rows, ["Line state", "Ping", "p95", "Loss", "Added", "Grade", "Speed"], maxw=w)
    out += ["", f"  Overall bufferbloat grade: {grade_txt(bl.get('grade'))}   {GREY}(target {bl.get('target')}){RESET}", ""]
    out += [f"{GREY}{x}{RESET}" for x in ui.wrap(
        "Bufferbloat = how much your ping rises when the line is busy. A/A+ is fine. C or worse means lag spikes whenever anyone at home "
        "streams, uploads (cloud backup, video calls) or downloads. It is fixed on the router with SQM / Smart Queue / Adaptive QoS "
        "set to ~85-90% of the speeds above - see Router & ISP Advisor. Speeds are approximate (multi-stream test to public mirrors).",
        w or ui.width(), "  ")]
    return out


def valorant_lines(rep: dict[str, Any], cat: dict[str, Any], w: int | None = None) -> list[str]:
    if not rep.get("logs_found"):
        return ["", f"  {GREY}No VALORANT logs found (play a match first, or the game is not installed).{RESET}"]
    out = ["", f"  Logs analysed: {rep['logs_found']}   shard: {rep.get('shard') or '?'}   preferred pod: {rep.get('preferred_pod') or '?'}"
               f"   -> region {games.region_name(cat, games.region_from_valorant(cat, rep))}"]
    sess = [s for s in rep.get("sessions", []) if s["in_packets"] > 1000]
    if sess:
        rows = [[s["file"], f"{s['duration_s'] / 60:.1f} min", f"{s['in_packets']:,}", lossf(s["loss_pct"]), f"{s['ooo_pct']:.2f}%"] for s in sess[-12:]]
        out += ["", f"  {BOLD}Match network stats (from the game's own counters){RESET}"]
        out += ui.table(rows, ["Log", "Played", "Packets in", "Loss", "Out of order"], maxw=w)
        out.append(f"  Average loss {lossf(rep.get('avg_loss_pct'))} over {rep.get('play_minutes')} min of play")
    be, stalls = rep.get("burst_events") or 0, rep.get("stall_events") or 0
    col = GREEN if be == 0 else (YELLOW if be < 50 else RED)
    out += ["", f"  'Burst Loss Detected' events: {col}{be}{RESET}  {GREY}(at least {rep.get('burst_packets')} packets){RESET}"]
    if be:
        out.append(f"    {be - stalls} x several packets lost within one second")
        out.append(f"    {stalls} x nothing arrived at all for a moment" + (f" (longest {rep.get('stall_max_s') or 0:.2f} s)" if stalls else ""))
    if be:
        out += [f"{GREY}{x}{RESET}" for x in ui.wrap(
            "Bursts are several packets lost at once. Common causes: Wi-Fi background scans (use Game Mode), bufferbloat when someone "
            "uploads (router SQM), or a flaky cable/port. Run Live Monitor during a match to see where they happen.", w or ui.width(), "  ")]
    pods = rep.get("pods") or {}
    if pods:
        rows = [[p, ms(float(v), 50, 100)] for p, v in sorted(pods.items(), key=lambda x: x[1])[:12]]
        out += ["", f"  {BOLD}Ping to game server pods (measured by the game){RESET}"] + ui.table(rows, ["Pod", "Ping"], maxw=w)
    if rep.get("servers"):
        out += ["", f"  Game servers seen: {', '.join(rep['servers'][-6:])}"]
    return out


# =========================================================================== live pings (Monitor + home screen)
class _Sink:
    """Event queue for probes whose loss/spike events nobody reads."""

    @staticmethod
    def put(_item: Any) -> None:
        pass


def per_second(win: list[tuple[float, float | None]], n: int) -> list[float | None]:
    """The last n seconds as one value per second that has samples: its worst ping, None if one was lost."""
    by: dict[int, list[float | None]] = {}
    for t, r in win:
        by.setdefault(int(t), []).append(r)
    vals: list[float | None] = []
    nowi = int(time.time())
    for sec in range(nowi - n + 1, nowi + 1):
        v = by.get(sec)
        if v:
            vals.append(None if any(x is None for x in v) else max(x for x in v if x is not None))
    return vals


class _Probe(threading.Thread):
    """Pings one target 4x per second; pushes loss/spike events for blame analysis."""

    def __init__(self, label: str, role: str, kind: str, addr: Any, thr: tuple[float, float],
                 stop: threading.Event, events: Any, interval: float = 0.25) -> None:
        super().__init__(daemon=True)
        self.label, self.role, self.kind, self.addr, self.thr = label, role, kind, addr, thr
        self.stop_ev, self.events, self.interval = stop, events, interval
        self.samples: collections.deque = collections.deque(maxlen=4800)
        self.sent = self.lost = 0
        self.paused = False
        self.lock = threading.Lock()

    def reset(self) -> None:
        with self.lock:
            self.samples.clear()
            self.sent = self.lost = 0

    def window(self, secs: float) -> list[tuple[float, float | None]]:
        cut = time.time() - secs
        with self.lock:
            return [s for s in self.samples if s[0] >= cut]

    def run(self) -> None:
        pinger = winapi.Pinger() if self.kind == "icmp" else None
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if self.kind == "udp" else None
        base: collections.deque = collections.deque(maxlen=40)
        try:
            while not self.stop_ev.is_set():
                t0 = time.time()
                if not self.paused:
                    if pinger is not None:
                        st, rtt, _ = pinger.echo(self.addr, 1000)
                        if st != winapi.IP_SUCCESS:
                            rtt = None
                    else:
                        rtt = probes.stun_once(sock, self.addr, 1.0)
                    with self.lock:
                        self.samples.append((t0, rtt))
                        self.sent += 1
                        self.lost += 1 if rtt is None else 0
                    if rtt is None:
                        self.events.put((t0, self.role, "loss", None))
                    else:
                        if len(base) >= 12 and rtt > statistics.median(base) * 2 + 25:
                            self.events.put((t0, self.role, "spike", rtt))
                        base.append(rtt)
                self.stop_ev.wait(max(0.02, self.interval - (time.time() - t0)))
        finally:
            if pinger is not None:
                pinger.close()
            if sock is not None:
                sock.close()


class LivePing:
    """The home screen's live graphs: router, internet and game region pinged once a second, only while
    the home screen is open (paused everywhere else, so they never disturb a measurement)."""

    INTERVAL = 1.0

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.probes: list[_Probe] = []
        self.key: tuple[Any, ...] | None = None
        self.paused = True

    def follow(self, app: "App") -> None:
        """Start the probes, or restart them when the connection or the game region changed."""
        prim = system.primary(app.state) or {}
        region = app.settings.get("region")
        key = (prim.get("guid"), prim.get("gateway"), region)
        if key == self.key:
            return
        self.key = key
        self.stop.set()
        self.stop = threading.Event()
        self.probes = []
        threading.Thread(target=self._start, args=(self.stop, prim.get("gateway"), region, app.cat), daemon=True).start()

    def _start(self, stop: threading.Event, gateway: str | None, region: str | None, cat: dict[str, Any]) -> None:
        defs: list[tuple[str, str, str, Any, tuple[float, float]]] = []
        if gateway:
            defs.append(("Router", "router", "icmp", gateway, (3.0, 10.0)))
        defs.append(("Internet", "internet", "icmp", probes.pick_anchor(), (40.0, 90.0)))
        rip = probes.resolve(games.region_host(region)) if region else None
        if rip:
            defs.append((games.region_name(cat, region), "region", "icmp", rip, (60.0, 120.0)))
        if stop.is_set():
            return
        out = []
        for d in defs:
            pr = _Probe(*d, stop=stop, events=_Sink(), interval=self.INTERVAL)
            pr.paused = self.paused
            pr.start()
            out.append(pr)
        self.probes = out

    def pause(self, on: bool) -> None:
        self.paused = on
        for pr in self.probes:
            pr.paused = on

    def close(self) -> None:
        self.stop.set()

    def rows(self, w: int, gh: int = 1) -> tuple[list[str], int]:
        """The Live ping panel's lines for inner width w with graphs gh rows tall, and the graph width
        (= seconds shown)."""
        prs = list(self.probes)
        if not prs:
            return [f"{GREY}starting...{RESET}"], 0
        lw = min(12, max(len(pr.label) for pr in prs))
        left_w = lw + 17 if gh == 1 else max(lw, 16)
        gw = max(8, w - left_w - 1)
        out = []
        for pr in prs:
            win = pr.window(gw + 2)
            recent = [x for x in win if x[0] >= time.time() - 60]
            last = recent[-1][1] if recent else None
            now_txt = (ms(last, *pr.thr) if last is not None else f"{RED}lost{RESET}") if recent else f"{GREY}...{RESET}"
            loss = 100.0 * sum(1 for _, r in recent if r is None) / len(recent) if recent else None
            name = f"{BOLD}{ui.trunc(pr.label, lw)}{RESET}"
            if gh == 1:
                left = [f"{ui.pad(name, lw)} {ui.pad(now_txt, 9)} {lossf(loss)}"]
            else:
                left = [name] + [""] * (gh - 2) + [f"{ui.pad(now_txt, 9)} {lossf(loss)}"]
            g = ui.graph(per_second(win, gw), gw, gh, top=pr.thr[1], good=pr.thr[0], bad=pr.thr[1])
            out += [ui.pad(ui.trunc(left[i], left_w), left_w) + " " + g[i] for i in range(gh)]
        return out, gw


# =========================================================================== Live Monitor
class Monitor:
    WINDOW = 60.0

    def __init__(self, app: "App") -> None:
        self.app = app
        self.stop = threading.Event()
        self.events: queue.Queue = queue.Queue()
        self.probes: list[_Probe] = []
        self.incidents: collections.deque = collections.deque(maxlen=60)
        self.open: dict[str, Any] | None = None
        self.minor = 0
        self.wifi: dict[str, Any] = {}
        self.wifi_events: collections.deque = collections.deque(maxlen=50)
        self.t0 = time.time()
        self.paused = False
        self.msg = ""
        prim = system.primary(app.state) or {}
        self.on_wifi = prim.get("kind") == "wifi"
        self.prim = prim

    # ---------------------------------------------------------------- data
    def _wifi_loop(self, guid: str) -> None:
        with winapi.WlanClient() as w:
            prev: dict[str, Any] | None = None
            while not self.stop.is_set():
                c = w.connection(guid) or {}
                cur = {"ssid": c.get("ssid"), "bssid": c.get("bssid"), "tx": c.get("tx_mbps"), "state": c.get("state"),
                       "rssi": w.query_int(guid, winapi.WLAN_RSSI, signed=True), "channel": w.query_int(guid, winapi.WLAN_CHANNEL)}
                t = time.time()
                if prev:
                    if cur["bssid"] != prev["bssid"]:
                        self.wifi_events.append((t, f"roamed to {cur['bssid']}" if cur["bssid"] else "Wi-Fi disconnected"))
                    elif cur["rssi"] is not None and prev["rssi"] is not None and cur["rssi"] <= prev["rssi"] - 8:
                        self.wifi_events.append((t, f"signal fell {prev['rssi']} -> {cur['rssi']} dBm"))
                self.wifi, prev = cur, cur
                self.stop.wait(1.0)

    def _drain(self) -> None:
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                break
            t = ev[0]
            if self.open and self.open["start"] - 1.2 <= t <= self.open["end"]:
                self.open["items"].append(ev)
                self.open["start"] = min(self.open["start"], t)
                self.open["end"] = max(self.open["end"], t + 1.2)
            else:
                if self.open:
                    self._close()
                self.open = {"start": t, "end": t + 1.2, "items": [ev]}
        if self.open and time.time() > self.open["end"] + 1.3:  # wait for slower timeouts to report
            self._close()

    def _close(self) -> None:
        inc, self.open = self.open, None
        if not inc:
            return
        roles: dict[str, dict[str, Any]] = {}
        for _t, role, kind, rtt in inc["items"]:
            r = roles.setdefault(role, {"loss": 0, "spike": 0, "max": 0.0})
            r[kind] += 1
            if rtt:
                r["max"] = max(r["max"], rtt)
        if set(roles) == {"internet"}:
            self.minor += 1  # ICMP to a public anchor alone: almost always reply rate-limiting
            return
        if "router" in roles:
            cause = "Home network: PC <-> router" + (" (Wi-Fi)" if self.on_wifi else " (cable/port/NIC)")
        elif "region" in roles and ("internet" in roles or "udp" in roles):
            cause = "ISP / upstream (beyond your router)"
        elif "region" in roles:
            cause = "Route to the game region"
        else:
            cause = "Internet (beyond your router)"
        names = {"router": "router", "internet": "internet", "region": "game region", "udp": "UDP"}
        parts = []
        for role, r in roles.items():
            bits = []
            if r["loss"]:
                bits.append(f"{r['loss']} lost")
            if r["spike"]:
                bits.append(f"spike {r['max']:.0f} ms")
            parts.append(f"{names.get(role, role)} {' + '.join(bits)}")
        wifi_note = next((m for t, m in self.wifi_events if inc["start"] - 4 <= t <= inc["end"] + 1), None)
        self.incidents.appendleft({"t": inc["start"], "loss": any(r["loss"] for r in roles.values()), "cause": cause,
                                   "detail": ", ".join(parts), "wifi": wifi_note})

    # ---------------------------------------------------------------- view
    def _render(self) -> None:
        w, h = ui.width(), ui.height()
        lines = list(self.app.header())
        n = max(1, len(self.probes))
        wifi_rows = 1 if self.on_wifi else 0
        free = h - len(lines) - 1 - wifi_rows - 5  # footer, Wi-Fi line, incidents panel (3 rows + borders)
        gh = max(1, min(8, free // n - 2))  # graph rows per target
        gw = max(10, w - 4 - 6)
        for p in self.probes:
            win = p.window(max(self.WINDOW, gw + 1))
            recent = [s for s in win if s[0] >= time.time() - self.WINDOW]
            rtts = [r for _, r in recent if r is not None]
            s = probes.summarize(rtts, len(recent))
            last = recent[-1][1] if recent else None
            now_txt = (ms(last, *p.thr) if last is not None else f"{RED}lost{RESET}") if recent else f"{GREY}...{RESET}"
            loss = lossf(s["loss_pct"] if recent else None)
            if w >= 110:
                total = f"{100.0 * p.lost / p.sent:.1f}% ({p.lost}/{p.sent})" if p.sent else "-"
                right = (f"now {now_txt}  median {ms(s['median_ms'], *p.thr)}  p95 {ms(s['p95_ms'], p.thr[0] * 1.5, p.thr[1] * 1.5)}"
                         f"  jitter {ms(s['jitter_ms'], max(1.0, p.thr[0] / 5), max(3.0, p.thr[1] / 5))}"
                         f"  loss {loss} {GREY}(60 s; {total} in all){RESET}")
            else:
                right = f"now {now_txt}  median {ms(s['median_ms'], *p.thr)}  loss {loss}"
            vals = per_second(win, gw)
            seen = [v for v in vals if v is not None]
            top = max(p.thr[1], max(seen) if seen else 0.0)
            body = []
            for i, gl in enumerate(ui.graph(vals, gw, gh, top=top, good=p.thr[0], bad=p.thr[1])):
                lab = f"{top:>4.0f}" if i == 0 else ("   0" if i == gh - 1 else "")
                body.append(f"{GREY}{lab:>4} {ui.V}{RESET}{gl}")
            lines += ui.panel(p.label, body, w, right=right)
        if self.on_wifi:
            wf = self.wifi
            lines.append(f" Wi-Fi {wf.get('ssid') or '?'}  ch {wf.get('channel') or '?'}  {rssi_txt(wf.get('rssi'))}  "
                         f"link {wf.get('tx') or '?'} Mbps  {GREY}{wf.get('bssid') or ''}{RESET}")
        room = max(1, h - len(lines) - 3)
        inc_lines = []
        if not self.incidents:
            inc_lines.append(f"{GREEN}No loss or lag spikes yet.{RESET}  {GREY}Leave this open while you play to catch problems as they happen.{RESET}")
        for inc in list(self.incidents)[:room]:
            tag = f"{RED}LOSS {RESET}" if inc["loss"] else f"{YELLOW}SPIKE{RESET}"
            wl = f"  {MAGENTA}Wi-Fi: {inc['wifi']}{RESET}" if inc["wifi"] else ""
            inc_lines.append(f"{time.strftime('%H:%M:%S', time.localtime(inc['t']))}  {tag}  {BOLD}{inc['cause']}{RESET}  "
                             f"{GREY}{inc['detail']}{RESET}{wl}")
        if self.minor and len(inc_lines) < room:
            inc_lines.append(f"{GREY}+{self.minor} ping-only blips on the internet anchor ignored (routers de-prioritise ping; UDP unaffected){RESET}")
        lines += ui.panel("Incidents - what broke and where", inc_lines, w, h=room)
        el = int(time.time() - self.t0)
        state = f"{YELLOW}PAUSED{RESET}" if self.paused else f"{GREEN}running{RESET}"
        lines.append(ui.keybar([("Q", "back"), ("P", "pause"), ("R", "reset"), ("S", "save CSV")],
                               f"{BOLD}Live Monitor{RESET} {el // 60:02d}:{el % 60:02d} [{state}]  {GREY}{self.msg}{RESET}"))
        ui.paint([ui.trunc(x, w) for x in lines])

    def _save(self) -> str:
        path = LOGS / f"monitor_{stamp()}.csv"
        with open(path, "w", newline="", encoding="utf-8") as f:
            wr = csv.writer(f)
            wr.writerow(["time", "target", "address", "rtt_ms"])
            for p in self.probes:
                with p.lock:
                    samples = list(p.samples)
                addr = p.addr if isinstance(p.addr, str) else f"{p.addr[0]}:{p.addr[1]}"
                for t, r in samples:
                    wr.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}", p.label, addr,
                                 "" if r is None else r])
            wr.writerow([])
            wr.writerow(["incident_time", "type", "cause", "detail", "wifi"])
            for inc in reversed(self.incidents):
                wr.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(inc["t"])), "loss" if inc["loss"] else "spike",
                             inc["cause"], inc["detail"], inc["wifi"] or ""])
        return str(path)

    def run(self) -> None:
        cat, region = self.app.cat, self.app.settings.get("region")
        with self.app.working("Live Monitor", "Preparing monitor targets..."):
            anchor = probes.pick_anchor()
            rip = probes.resolve(games.region_host(region)) if region else None
            stun = probes.find_stun()
        defs: list[tuple[str, str, str, Any, tuple[float, float]]] = []
        if self.prim.get("gateway"):
            defs.append((f"Router {self.prim['gateway']}", "router", "icmp", self.prim["gateway"], (3.0, 10.0)))
        defs.append((f"Internet {anchor}", "internet", "icmp", anchor, (40.0, 90.0)))
        if rip:
            defs.append((f"{games.region_name(cat, region)} (game region)", "region", "icmp", rip, (60.0, 120.0)))
        if stun:
            defs.append((f"UDP {stun[0]}", "udp", "udp", stun, (40.0, 90.0)))
        for d in defs:
            p = _Probe(*d, stop=self.stop, events=self.events)
            self.probes.append(p)
            p.start()
        if self.on_wifi and self.prim.get("guid"):
            threading.Thread(target=self._wifi_loop, args=(self.prim["guid"],), daemon=True).start()
        ui.flush_keys()
        try:
            while True:
                self._drain()
                self._render()
                k = ui.key(0.5)
                if k in ("q", "ESC", "BACKSPACE"):
                    break
                if k == "p":
                    self.paused = not self.paused
                    for p in self.probes:
                        p.paused = self.paused
                elif k == "r":
                    for p in self.probes:
                        p.reset()
                    self.incidents.clear()
                    self.minor, self.t0, self.msg = 0, time.time(), "reset"
                elif k == "s":
                    self.msg = f"saved {self._save()}"
        finally:
            self.stop.set()


# =========================================================================== diagnosis checklist
CHECKS = [
    ("detect", "Find your game region"),
    ("pick", "Pick an internet test server"),
    ("gateway", "Router"),
    ("anchor", "Internet"),
    ("region", "Game region (ping)"),
    ("region_tcp", "Game region (TCP connect)"),
    ("udp", "UDP loss (like game traffic)"),
    ("dns", "DNS speed"),
    ("mtu", "Largest packet (MTU)"),
    ("path", "Route, hop by hop"),
    ("bloat", "Bufferbloat & speed"),
    ("valorant", "VALORANT match logs"),
]
_CHECK_THR = {"gateway": (3, 10), "anchor": (30, 80), "region": (50, 100), "region_tcp": (50, 100), "udp": (40, 90)}


def check_summary(key: str, r: Any, cat: dict[str, Any]) -> tuple[str, str]:
    """(ok | warn | fail, one-line result) for one finished check of the diagnosis."""
    if isinstance(r, dict) and r.get("error") and not r.get("received") and not r.get("hops"):
        return "fail", f"{GREY}{r['error']}{RESET}"
    if key == "detect":
        return ("ok", games.region_name(cat, r)) if r else ("warn", f"{YELLOW}not found - choose it in Settings{RESET}")
    if key == "pick":
        return "ok", str(r)
    if key in _CHECK_THR and isinstance(r, dict):
        good, bad = _CHECK_THR[key]
        loss, med = r.get("loss_pct") or 0.0, r.get("median_ms")
        sev = "ok" if loss == 0 and med is not None and med <= bad else ("fail" if loss >= 2 and key in ("gateway", "udp") else "warn")
        return sev, (f"{ms(med, good, bad)}  {GREY}loss{RESET} {lossf(r.get('loss_pct'))}  "
                     f"{GREY}jitter{RESET} {ms(r.get('jitter_ms'), max(1.0, good / 5), max(3.0, bad / 5))}")
    if key == "dns" and isinstance(r, list) and r:
        cur = next((x for x in r if x.get("provider") == "Current"), None)
        best = r[0]
        txt = f"fastest {best['server']} {ms(best.get('median_ms'), 20, 60)}"
        if not cur:
            return "ok", txt
        slow = not cur.get("healthy") or (cur.get("median_ms") or 0) > (best.get("median_ms") or 0) * 2 + 10
        return ("warn" if slow else "ok"), f"yours {ms(cur.get('median_ms'), 20, 60)}  {GREY}{ui.DOT}{RESET}  {txt}"
    if key == "mtu" and isinstance(r, dict) and r.get("path_mtu"):
        if r.get("pmtud_blackhole"):
            return "fail", f"path MTU {r['path_mtu']}  {RED}big packets vanish (black hole){RESET}"
        return "ok", f"path MTU {r['path_mtu']}"
    if key == "path" and isinstance(r, dict):
        hops, sm = r.get("hops") or [], r.get("summary") or {}
        if sm.get("loss_onset"):
            return "warn", f"{len(hops)} hops, {YELLOW}loss from hop {sm['loss_onset']['ttl']} on{RESET}"
        return "ok", f"{len(hops)} hops, no lasting loss"
    if key == "bloat" and isinstance(r, dict):
        if r.get("error"):
            return "fail", f"{GREY}{r['error']}{RESET}"
        g = r.get("grade") or "?"
        return ("ok" if g in ("A+", "A", "B") else "warn"), (f"grade {grade_txt(g)}  {GREY}+{r.get('download_delta_ms')} ms "
                                                            f"downloading, +{r.get('upload_delta_ms')} ms uploading{RESET}")
    if key == "valorant" and isinstance(r, dict):
        if not r.get("logs_found"):
            return "ok", f"{GREY}no logs yet{RESET}"
        be = r.get("burst_events") or 0
        return ("warn" if be else "ok"), f"{be} 'Burst Loss' events in the last {r['logs_found']} logs"
    return "ok", ""


# =========================================================================== the app
class App:
    def __init__(self, args: argparse.Namespace, argv: list[str]) -> None:
        self.args, self.argv = args, argv
        self.settings = load_settings()
        self.cat = games.catalog()
        self.state: dict[str, Any] = {}
        self.state_ts = 0.0
        self.journal = Journal()
        self.last = read_json(LAST_DIAG)
        self.pending: dict[str, list[dict[str, Any]]] = {}
        self.notices: list[str] = []
        self.live = LivePing()
        self._cursor: dict[str, int] = {}
        self._head: tuple[float, int, list[str]] = (0.0, 0, [])

    # ---------------------------------------------------------------- plumbing
    def refresh(self, msg: str = "Reading network configuration...") -> None:
        with self.busy(msg):
            self.state = system.audit()
            self.state_ts = time.time()
            self.journal = Journal()  # re-read: the CLI or another window may have changed it
            if not self.journal.meta.get("v1_migrated"):
                n = migrate_v1(self.journal, self.state)
                if n:
                    self.notices.append(f"{CYAN}Imported {n} original values from v1 - Restore Center can undo v1's changes too.{RESET}")
            self.recompute_pending()
        self._head = (0.0, 0, [])
        if not self.state.get("collector_ok"):
            self.notices.append(f"{YELLOW}Some system details could not be read ({self.state.get('collector_error')}).{RESET}")

    def recompute_pending(self) -> None:
        mtu, dns = cached_measurements(self.last, self.state)
        self.pending, _ = make_plan(self.state, self.settings, self.cat, mtu, dns, tweaks.preset_ids("recommended"))

    def fresh(self, max_age: float = 60.0) -> None:
        if time.time() - self.state_ts > max_age:
            self.refresh()

    def guarded(self, fn: Callable[..., Any], *a: Any) -> None:
        try:
            fn(*a)
        except KeyboardInterrupt:
            self.notices.append(f"{GREY}Cancelled.{RESET}")
        except Exception as exc:
            log(traceback.format_exc())
            self.notices.append(f"{RED}Error: {exc} (details in logs\\netopt.log){RESET}")

    # ---------------------------------------------------------------- drawing
    @staticmethod
    def iw() -> int:
        """Width of the text inside a full-width panel."""
        return ui.width() - 4

    def header(self) -> list[str]:
        """The boxed status header on every screen (cached for a second: some screens redraw 8x/s)."""
        w = ui.width()
        t, hw, cached = self._head
        if hw == w and time.time() - t < 1.0:
            return cached
        p = system.primary(self.state)
        narrow = w < 110
        adm = (f"{GREEN}{'Admin' if narrow else 'Administrator'}{RESET}" if winapi.is_admin()
               else f"{YELLOW}{'read-only' if narrow else 'not admin (read-only)'}{RESET}")
        gs = guardian.status()
        if gs.get("active"):
            gm = f"{GREEN}{BOLD}ON{RESET}{GREEN} ({'auto' if gs.get('auto') else gs.get('mode')}, {gs.get('phase')}){RESET}"
        elif gs.get("cleaning"):
            gm = f"{YELLOW}busy{RESET}"
        else:
            gm = f"{CYAN}auto{RESET}" if watcher.enabled() else f"{GREY}off{RESET}"
        sep = f" {GREY}{ui.V}{RESET} "
        last = self.last if isinstance(self.last, dict) else None
        lt = f"{last.get('score')}/100 {GREY}({ago(last.get('ts'))}){RESET}" if last else f"{GREY}not run yet{RESET}"
        reg = self.settings.get("region")
        where = games.region_name(self.cat, reg) if reg else f"{GREY}region not set{RESET}"
        l1 = (f"{adm}{sep}Game Mode {gm}{sep}{game_name(self.cat, self.settings.get('game'))} {GREY}in{RESET} {where}"
              f"{sep}{'Diagnosis' if narrow else 'Last diagnosis'} {lt}")
        if p:
            kind = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "virtual": "VPN/virtual"}.get(p.get("kind", ""), "Adapter")
            link = speed(p.get("link_mbps"))
            if p.get("kind") == "ethernet" and p.get("max_speed_mbps") and (p.get("link_mbps") or 0) < p["max_speed_mbps"] * 0.5:
                link = f"{YELLOW}{link} (port supports {speed(p['max_speed_mbps'])}){RESET}"
            l2 = f"{BOLD}{kind}{RESET} {link}"
            wl = p.get("wlan") or {}
            if p.get("kind") == "wifi" and wl.get("connected"):
                l2 += f" {wl.get('ssid')} {wl.get('band') or ''} ch{wl.get('channel') or '?'} {rssi_txt(wl.get('rssi'))}"
            dns = ", ".join((p.get("dns") or [])[:2]) or "?"
            l2 += (f"{sep}IP {system.ipv4(p) or '?'} {ui.ARROW} {p.get('gateway') or '?'}{sep}DNS {dns}"
                   f"{'' if narrow else ' (' + str(p.get('dns_mode', '?')) + ')'}{sep}MTU {p.get('mtu') or '?'}"
                   f"{sep}{GREY}{p.get('name')}: {p.get('description')}{RESET}")
        else:
            l2 = f"{RED}{BOLD}No active network connection{RESET}"
        lines = ui.panel(f"NetOptimizer {VERSION}", [l1, l2], w, right=f"Undo journal: {len(self.journal.entries)}", color=CYAN)
        self._head = (time.time(), w, lines)
        return lines

    def body_rows(self) -> int:
        """Rows inside the panel of a full screen (header, panel, footer)."""
        return max(1, ui.height() - len(self.header()) - 3)

    def frame(self, title: str, body: list[str], footer: str = "", right: str = "") -> int:
        """Draw a whole screen: the header, one panel titled `title` holding `body` (cut to fit), and a
        footer line. Returns the screen row (1-based) of the first body line."""
        w = ui.width()
        head = self.header()
        rows = self.body_rows()
        ui.paint(head + ui.panel(title, body[:rows], w, right=right, h=rows) + [ui.trunc(footer, w)])
        return len(head) + 2

    def busy(self, msg: str) -> ui.Spinner:
        """A spinner on the footer line of whatever is on screen."""
        return ui.Spinner(msg, row=ui.height(), col=2, w=ui.width() - 2)

    def working(self, title: str, msg: str, body: list[str] | None = None) -> ui.Spinner:
        """A screen saying what is being done, with a spinner under `body`. Use: with app.working(...):"""
        body = list(body or [""])
        row = self.frame(title, body + [""], ui.keybar([("Ctrl+C", "cancel")]))
        return ui.Spinner(msg, row=row + len(body), col=3, w=self.iw())

    def page(self, title: str, lines: list[str], keys: list[tuple[str, str]] | None = None) -> str | None:
        """Scrollable text screen. Returns the key that left it (any key that does not scroll)."""
        top = 0
        ui.flush_keys()
        while True:
            rows = self.body_rows()
            top = max(0, min(top, len(lines) - rows))
            more = len(lines) > rows
            right = f"{top + 1}-{min(len(lines), top + rows)} of {len(lines)}" if more else ""
            bar = list(keys or []) + ([(ui.UPDN + " PgUp PgDn", "scroll")] if more else []) + [("Esc", "back")]
            self.frame(title, lines[top:top + rows], ui.keybar(bar), right=right)
            k = ui.key()
            if not more and k in ("UP", "DOWN", "PGUP", "PGDN", "HOME", "END"):
                continue  # nothing to scroll: stay rather than leave on a scroll key
            if more and k == "UP":
                top -= 1
            elif more and k == "DOWN":
                top += 1
            elif more and k == "PGUP":
                top -= rows
            elif more and k in ("PGDN", " "):
                top += rows
            elif more and k == "HOME":
                top = 0
            elif more and k == "END":
                top = len(lines)
            else:
                return k

    def message(self, title: str, lines: list[str]) -> None:
        self.page(title, [""] + lines)

    # ---------------------------------------------------------------- menus
    @staticmethod
    def _menu_rows(items: list[dict[str, Any]], cur: int, iw: int, desc: bool = True) -> list[str]:
        """Menu lines: key, label, hint, description; the highlighted one in a bar."""
        lw = max((len(it["label"]) for it in items), default=0) + 2
        hw = min(34, max((ui.vlen(it.get("hint") or "") for it in items), default=0))
        out = []
        for i, it in enumerate(items):
            k = it["key"].upper() if len(it["key"]) == 1 else ""
            hint = ui.pad(ui.trunc(it.get("hint") or "", hw), hw) + "  " if hw else ""
            if it.get("off"):
                row = f"   {GREY}{k:>2}  {ui.pad(it['label'], lw)}{ui.ANSI_RE.sub('', hint)}{RESET}"
            else:
                row = f"   {CYAN}{BOLD}{k:>2}{RESET}  {BOLD}{ui.pad(it['label'], lw)}{RESET}{hint}"
            room = iw - ui.vlen(row)
            if desc and it.get("desc") and room > 10:
                row += f"{GREY}{ui.trunc(it['desc'], room)}{RESET}"
            else:
                row = row.rstrip()
                row = row if row.endswith(RESET) else row + RESET
            if i == cur:
                plain = ui.ANSI_RE.sub("", row)
                row = f"{ui.SEL}{ui.pad(' ' + ui.POINTER + plain[2:], iw)}{RESET}"
            out.append(row)
        return out

    @staticmethod
    def _menu_key(k: str | None, items: list[dict[str, Any]], cur: int) -> tuple[int, str | None]:
        """(new highlighted item, key of the item chosen or None)."""
        on = [i for i, it in enumerate(items) if not it.get("off")]
        if not on or k is None:
            return cur, None
        if cur not in on:
            cur = on[0]
        if k in ("UP", "DOWN"):
            return on[(on.index(cur) + (1 if k == "DOWN" else -1)) % len(on)], None
        if k in ("HOME", "PGUP"):
            return on[0], None
        if k in ("END", "PGDN"):
            return on[-1], None
        if k == "ENTER":
            return cur, items[cur]["key"]
        for i in on:
            if len(items[i]["key"]) == 1 and k == items[i]["key"].lower():
                return i, items[i]["key"]
        return cur, None

    def menu(self, title: str, items: list[dict[str, Any]], intro: list[str] | tuple[str, ...] = (),
             outro: list[str] | tuple[str, ...] = (), keys: list[tuple[str, str]] | None = None,
             timeout: float | None = None, name: str | None = None, right: str = "") -> str | None:
        """Choose one item with the arrows + Enter, or by pressing its key. Items: {key, label, desc,
        hint, off}. Returns the item's key, "ESC" to go back, or None after `timeout` seconds without a
        key (so the caller can refresh what it shows and call again: the highlight is kept)."""
        name = name or title
        cur = self._cursor.get(name, -1)
        if not 0 <= cur < len(items) or items[cur].get("off"):
            cur = next((i for i, it in enumerate(items) if not it.get("off")), 0)
        if timeout is None:
            ui.flush_keys()
        while True:
            body = list(intro) + self._menu_rows(items, cur, self.iw()) + list(outro)
            cap = self.body_rows()
            focus = len(intro) + cur
            top = 0 if len(body) <= cap or focus < cap - 1 else min(focus - cap // 2, len(body) - cap)
            bar = [(ui.UPDN, "move"), ("Enter", "choose")] + list(keys or []) + [("Esc", "back")]
            self.frame(title, body[top:], ui.keybar(bar), right=right)
            k = ui.key(timeout)
            self._cursor[name] = cur
            if k is None:
                return None
            if k in ("ESC", "BACKSPACE") or (k == "q" and not any(it["key"] == "q" for it in items)):
                return "ESC"
            cur, chosen = self._menu_key(k, items, cur)
            self._cursor[name] = cur
            if chosen is not None:
                return chosen

    def ask(self, title: str, body: list[str], yes: str, no: str = "Cancel") -> bool:
        return self.menu(title, [{"key": "y", "label": yes}, {"key": "n", "label": no}], intro=body + [""], name=title + "/ask") == "y"

    def prompt(self, title: str, body: list[str], question: str) -> str:
        """One line of text typed on the footer line."""
        self.frame(title, body, "")
        sys.stdout.write(f"\033[{ui.height()};1H\033[2K\033[?25h")
        sys.stdout.flush()
        try:
            return ui.read_line(" " + question)
        finally:
            sys.stdout.write("\033[?25l")
            sys.stdout.flush()

    def pick_many(self, title: str, items: list[dict[str, Any]], selected: set[str],
                  detail: Callable[[dict[str, Any], int], list[str]]) -> set[str] | None:
        """Multi-select list (items: id, label, tag) with a detail pane. Returns the chosen ids, or None."""
        sel = set(selected)
        cur, top = 0, 0
        ui.flush_keys()
        while True:
            iw, rows = self.iw(), self.body_rows()
            detail_rows = min(9, max(3, rows // 3))
            list_rows = max(2, rows - detail_rows - 1)
            if cur < top:
                top = cur
            if cur >= top + list_rows:
                top = cur - list_rows + 1
            body = []
            for i in range(top, min(len(items), top + list_rows)):
                it = items[i]
                box_ = f"{GREEN}[x]{RESET}" if it["id"] in sel else f"{GREY}[ ]{RESET}"
                tag = it.get("tag", "")
                text = ui.trunc(it["label"], iw - 14)
                row = f" {box_} {ui.pad(text, iw - 14)} {tag}"
                body.append(f"{ui.SEL}{ui.pad(ui.ANSI_RE.sub('', row), iw)}{RESET}" if i == cur else row)
            body += [""] * (list_rows - len(body)) + [ui.SEP]
            body += detail(items[cur], iw)[:detail_rows] if items else []
            bar = [(ui.UPDN, "move"), ("Space", "tick"), ("A", "all"), ("N", "none"), ("Enter", "continue"), ("Esc", "cancel")]
            self.frame(title, body, ui.keybar(bar), right=f"{len(sel)}/{len(items)} selected")
            k = ui.key()
            if k == "UP" and cur > 0:
                cur -= 1
            elif k == "DOWN" and cur < len(items) - 1:
                cur += 1
            elif k == "PGUP":
                cur = max(0, cur - list_rows)
            elif k == "PGDN":
                cur = min(len(items) - 1, cur + list_rows)
            elif k == " " and items:
                sel.symmetric_difference_update({items[cur]["id"]})
            elif k == "a":
                sel = {it["id"] for it in items}
            elif k == "n":
                sel = set()
            elif k == "ENTER":
                return sel
            elif k in ("ESC", "q", "BACKSPACE"):
                return None

    # ---------------------------------------------------------------- main loop
    def run(self, start: str | None = None) -> int:
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(f"NetOptimizer {VERSION}")
        except Exception:
            pass
        if not winapi.is_admin() and not self.args.no_elevate:
            ui.out(f"{CYAN}NetOptimizer needs administrator rights to change network settings - asking Windows...{RESET}")
            if relaunch_as_admin(self.argv):
                return 0
            self.notices.append(f"{YELLOW}Running without administrator rights: Diagnose, Monitor and Lab work; fixes need admin (press E).{RESET}")
        sys.stdout.write("\033[?25l")
        ui.clear()
        try:
            if winapi.is_admin():
                gs = guardian.status()
                if gs.get("stale") or (not gs.get("active") and shaper.maybe_leftover()):
                    done = guardian.cleanup()
                    if done:
                        self.notices.append(f"{CYAN}Cleaned up an interrupted Game Mode session: {'; '.join(done)}{RESET}")
            self.refresh()
            if not self.settings.get("region") and ensure_region(self.settings, self.cat, scan=False):
                self.notices.append(f"{CYAN}Game region detected from VALORANT logs: {games.region_name(self.cat, self.settings['region'])}.{RESET}")
            if start == "monitor":
                self.guarded(self.monitor)
            while True:
                try:
                    if not self.main_menu():
                        break
                except KeyboardInterrupt:
                    break
        finally:
            self.live.close()
            sys.stdout.write("\033[?25h")
            ui.clear()
        return 0

    def _main_items(self) -> list[dict[str, Any]]:
        n = len(self.pending)
        gs = guardian.status()
        jn = len(self.journal.entries)
        hints = {
            "4": (f"{YELLOW}{n} fix{'es' if n != 1 else ''} to review{RESET}" if n else f"{GREEN}fixes in place{RESET}"),
            "5": f"{GREEN}ACTIVE{RESET}" if gs.get("active") else (f"{CYAN}AUTO{RESET}" if watcher.enabled() else ""),
            "6": f"{jn} change{'s' if jn != 1 else ''}" if jn else "",
        }
        return [{"key": k, "label": name, "desc": short, "long": desc, "hint": hints.get(k, "")} for k, name, short, desc in MENU]

    def _gm_lines(self, n: int) -> list[str]:
        """Game Mode status and the latest session events, for the home screen (n lines at most)."""
        gs = guardian.status()
        if gs.get("active"):
            g = f"playing {gs['game']}" if gs.get("game") else "waiting for a game"
            out = [f"{GREEN}{BOLD}ON{RESET} {GREY}({'automatic' if gs.get('auto') else (gs.get('mode') or 'soft') + ' lock'}, {g}, since "
                   f"{str(gs.get('started') or '')[11:16]}){RESET}"]
            ev = gs.get("events") or []
        else:
            out = [f"off {GREY}{ui.DOT}{RESET} " + (f"{CYAN}automatic profile ON{RESET} {GREY}- starts by itself with a game{RESET}"
                                                     if watcher.enabled() else f"{GREY}start it from Game Mode (5){RESET}")]
            ls = guardian.last_session() or {}
            ev = ls.get("events") or []
            if ev and n > 2:
                why = {"game_closed": "game closed", "stopped": "stopped by you", "idle": "no game started", "error": "failed"}
                out.append(f"{GREY}Last session ended {ago(ls.get('ended_ts'))} ({why.get(ls.get('reason'), 'ended')}):{RESET}")
        return out + [f"{GREY}{e}{RESET}" for e in ev[-max(0, n - len(out)):]] if n > len(out) else out[:n]

    def _home(self, items: list[dict[str, Any]], cur: int) -> None:
        """The home screen: menu, live ping graphs, last diagnosis, Game Mode and notices, fitted to the window."""
        w, h = ui.width(), ui.height()
        head = self.header()
        avail = h - len(head) - 1
        last = self.last if isinstance(self.last, dict) else None
        n_live = max(1, len(self.live.probes) or 3)
        def diag(dw: int) -> list[str]:
            if not last:
                return ui.wrapc(f"{CYAN}New here? Press 1 - Diagnose tells you what is wrong before anything is changed.{RESET}", dw)
            out = [f"{ui.score_bar(int(last.get('score') or 0), 20)}  {GREY}{ago(last.get('ts'))}{RESET}"]
            for f in [f for f in last.get("findings", []) if f.get("sev") in ("critical", "warn")][:3]:
                t = ui.wrap(f["title"], dw - 7)
                out += [f"{ui.badge(f['sev'])} {t[0]}"] + [f"       {x}" for x in t[1:2]]
            return out

        def live_panel(pw: int, gh: int) -> list[str]:
            rows, gw = self.live.rows(pw - 4, gh)
            return ui.panel("Live ping", rows, pw, right=f"{GREY}last {gw} s{RESET}" if gw else "")

        if w >= 100:  # two columns: menu (+ notices) | live ping, last diagnosis, Game Mode
            lw = min(w // 2, 7 + 22 + 17 + 4)
            rw = w - lw - 1
            notes = [x for n_ in self.notices[-4:] for x in ui.wrapc(n_, lw - 4)]
            menu_body = self._menu_rows(items, cur, lw - 4, desc=False) + [ui.SEP]
            menu_body += [f"{GREY}{x}{RESET}" for x in ui.wrap(items[cur].get("long") or items[cur].get("desc", ""), lw - 4)][:2]
            left = ui.panel("Menu", menu_body, lw)
            if notes:
                left += ui.panel("Notices", notes, lw, color=YELLOW)
            room = avail - len(left) - 2
            if room >= 1:
                left += ui.panel("Last diagnosis", diag(lw - 4)[:room], lw, h=room)
            gh = max(1, min(8, (avail - 2 - 5) // n_live))
            right = live_panel(rw, gh)
            room = avail - len(right) - 2
            if room >= 1:
                right += ui.panel("Game Mode", self._gm_lines(room), rw, h=room)
            body = ui.beside([left[:avail], right[:avail]], [lw, rw])
        else:  # one column, most important first; panels that do not fit are left out
            notes = [x for n_ in self.notices[-4:] for x in ui.wrapc(n_, w - 4)]
            body = ui.panel("Menu", self._menu_rows(items, cur, w - 4), w)
            if notes:
                body += ui.panel("Notices", notes, w, color=YELLOW)
            free = avail - len(body)
            if free >= n_live + 2:
                body += live_panel(w, max(1, min(3, (free - 2 - 4) // n_live)))
            free = avail - len(body)
            if free >= 3:
                body += ui.panel("Last diagnosis", diag(w - 4)[:free - 2], w)
            free = avail - len(body)
            if free >= 4:
                body += ui.panel("Game Mode", self._gm_lines(free - 2), w, h=free - 2)
        bar = [(ui.UPDN, "move"), ("Enter", "open"), ("1-8", "jump"), ("R", "refresh")]
        if not winapi.is_admin():
            bar.append(("E", "run as administrator"))
        ui.paint(head + body[:avail] + [""] * max(0, avail - len(body)) + [ui.trunc(ui.keybar(bar + [("Q", "quit")]), w)])

    def main_menu(self) -> bool:
        handlers: dict[str, Callable[[], Any]] = {
            "1": self.diagnose, "2": self.monitor, "3": self.lab, "4": self.optimize, "5": self.game_mode,
            "6": self.restore_center, "7": self.advisor, "8": self.settings_screen,
        }
        ui.flush_keys()
        self.live.follow(self)
        self.live.pause(False)
        while True:
            items = self._main_items()
            cur = self._cursor.get("main", 0)
            self._home(items, cur)
            k = ui.key(1.0)
            if k is None:
                self.live.follow(self)  # the connection or the game region may have changed
                continue
            self.notices = []
            if k in ("q", "ESC"):
                return False
            self.live.pause(True)
            if k == "r":
                self.guarded(self.refresh)
                return True
            if k == "e" and not winapi.is_admin():
                if relaunch_as_admin(self.argv):
                    return False
                self.notices.append(f"{YELLOW}Elevation was cancelled.{RESET}")
                return True
            cur, chosen = self._menu_key(k, items, cur)
            self._cursor["main"] = cur
            if chosen in handlers:
                self.guarded(handlers[chosen])
                return True
            self.live.pause(False)

    # ---------------------------------------------------------------- 1. diagnose
    def _checks(self, full: bool) -> dict[str, Any]:
        """Run the diagnosis in the background while a checklist ticks off each measurement."""
        steps = [(k, label) for k, label in CHECKS if k != "bloat" or full]
        st: dict[str, list[Any]] = {k: ["wait", None, 0.0] for k, _ in steps}
        q: queue.Queue = queue.Queue()
        out: dict[str, Any] = {}

        def step(k: str, status: str, result: Any = None) -> None:
            q.put((k, status, result, time.time()))

        def work() -> None:
            try:
                step("detect", "run")
                step("detect", "done", ensure_region(self.settings, self.cat, scan=True))
                out["bundle"] = diagnose.measure(self.state, self.settings, self.cat, full, None, step)
            except BaseException as exc:  # handed to the UI thread
                out["error"] = exc

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t0, i = time.time(), 0
        title = f"Diagnose - {'full check (~40 s)' if full else 'quick check (~15 s)'}"
        while True:
            while not q.empty():
                k, status, result, ts = q.get_nowait()
                if k in st:
                    st[k] = [status, result, ts if status == "run" else st[k][2]]
            done = not t.is_alive() and q.empty()
            rows = [""]
            for k, label in steps:
                status, result, ts = st[k]
                if status == "wait":
                    icon, txt = f"{GREY}{ui.DOT}{RESET}", f"{GREY}waiting{RESET}"
                elif status == "run":
                    icon, txt = f"{CYAN}{ui.Spinner.FRAMES[i % len(ui.Spinner.FRAMES)]}{RESET}", f"{GREY}measuring... {time.time() - ts:.0f} s{RESET}"
                elif status == "skip":
                    icon, txt = f"{GREY}-{RESET}", f"{GREY}not needed here{RESET}"
                else:
                    sev, txt = check_summary(k, result, self.cat)
                    icon = {"ok": f"{GREEN}{ui.TICK}{RESET}", "warn": f"{YELLOW}!{RESET}"}.get(sev, f"{RED}{ui.CROSS}{RESET}")
                rows.append(f"  {icon}  {ui.pad(label, 30)} {txt}")
            rows += ["", f"  {GREY}Read-only: nothing is changed. The report follows when every check is done.{RESET}"]
            n_done = sum(1 for k, _ in steps if st[k][0] in ("done", "skip"))
            self.frame(title, rows, ui.keybar([("Ctrl+C", "cancel")], f"{GREY}{time.time() - t0:.0f} s{RESET}"),
                       right=f"{n_done}/{len(steps)} done")
            if done:
                break
            ui.key(0.12)
            i += 1
        if "error" in out:
            raise out["error"]
        time.sleep(0.5)  # let the last tick be seen
        return out["bundle"]

    def diagnose(self, full: bool | None = None) -> None:
        if full is None:
            k = self.menu("Diagnose", [
                {"key": "q", "label": "Quick check", "hint": f"{GREY}~15 s{RESET}",
                 "desc": "router, internet, game region, real UDP loss, DNS, MTU, route hop by hop"},
                {"key": "f", "label": "Full check", "hint": f"{GREY}~40 s{RESET}",
                 "desc": "everything above + bufferbloat and speed test (uses some data)"},
            ], intro=[""], outro=["", f"{GREY}Read-only: nothing is changed.{RESET}"])
            if k not in ("q", "f"):
                return
            full = k == "f"
        self.fresh()
        bundle = self._checks(full)
        with self.busy("Working out which fixes apply to this PC..."):
            mtu = bundle.get("mtu") if isinstance(bundle.get("mtu"), dict) and bundle["mtu"].get("path_mtu") else None
            dns = bundle.get("dns") if isinstance(bundle.get("dns"), list) and bundle["dns"] else None
            self.pending, _ = make_plan(self.state, self.settings, self.cat, mtu, dns, tweaks.preset_ids("recommended"))
            fs = diagnose.findings(self.state, bundle, self.pending)
            score, verdict = diagnose.verdict(fs)
            report = diagnose.save_report(self.state, bundle, fs)
            self.last = save_last(self.state, bundle, fs, score, verdict, report, self.pending)
        self._head = (0.0, 0, [])
        lines = report_lines(bundle, fs, score, verdict, self.iw()) + ["", f"  {GREY}Full report saved: {report}{RESET}"]
        keys = [("O", "optimize"), ("M", "live monitor")] + ([] if full else [("F", "full check")])
        k = self.page("Diagnosis" + (" (full)" if full else " (quick)"), lines, keys)
        if k == "o":
            self.optimize()
        elif k == "m":
            self.monitor()
        elif k == "f" and not full:
            self.diagnose(True)

    # ---------------------------------------------------------------- 2. monitor
    def monitor(self) -> None:
        self.fresh(300)
        Monitor(self).run()

    # ---------------------------------------------------------------- 3. lab
    def lab(self) -> None:
        items = [
            ("1", "Path analysis", "hop-by-hop loss and latency to any host", self.lab_path),
            ("2", "MTU test", "largest packet your connection carries; black-hole detection", self.lab_mtu),
            ("3", "DNS benchmark", "your resolver vs Cloudflare, Google, Quad9, OpenDNS", self.lab_dns),
            ("4", "Bufferbloat & speed", "ping under download/upload load (~25 s, uses data)", self.lab_bloat),
            ("5", "Wi-Fi analyzer", "nearby networks, channel congestion, best channel", self.lab_wifi),
            ("6", "Region latency scan", "ping to every game-server region", self.lab_regions),
            ("7", "VALORANT log analysis", "the game's own loss counters and server pings", self.lab_valorant),
            ("8", "Adapters & drivers", "every adapter, driver age and advanced settings", self.lab_adapters),
            ("9", "Full report", "full diagnosis saved to logs\\", lambda: self.diagnose(True)),
        ]
        fns = {k: f for k, _, _, f in items}
        while True:
            k = self.menu("Network Lab", [{"key": k, "label": n, "desc": d} for k, n, d, _ in items], intro=[""],
                          outro=["", f"{GREY}Read-only tools: none of them changes anything.{RESET}"])
            if k not in fns:
                return
            self.guarded(fns[k])

    def lab_path(self) -> None:
        default = games.region_host(self.settings.get("region")) or "1.1.1.1"
        target = self.prompt("Path analysis", ["", f"{GREY}Tip: the game region endpoint sits in the same datacentre as the game servers.{RESET}"],
                             f"Host or IP [ENTER = {default}]:") or default
        with self.working(f"Path analysis: {target}", f"Tracing and measuring every hop to {target} (~15 s)..."):
            res = probes.path_analysis(target)
        self.page(f"Path analysis: {target}", path_lines(res, self.iw()))

    def lab_mtu(self) -> None:
        self.fresh()
        prim = system.primary(self.state) or {}
        with self.working("MTU test", "Finding the largest packet that passes unfragmented..."):
            m = probes.path_mtu(probes.pick_anchor(), prim.get("mtu"))
        if m.get("error"):
            self.message("MTU test", [f"  {RED}{m['error']}{RESET}"])
            return
        lines = [f"  Largest unfragmented ping payload: {m['max_payload']} bytes  ->  path MTU {BOLD}{m['path_mtu']}{RESET}",
                 f"  Your adapter's MTU: {prim.get('mtu')}", ""]
        if m.get("capped_by_local"):
            note = f"{GREEN}Your adapter's own MTU is the limit - the path carries at least that.{RESET}"
        elif m.get("pmtud_blackhole"):
            note = f"{RED}Black hole: bigger packets vanish without the 'fragmentation needed' reply. Apply the MTU fix in Optimize.{RESET}"
        elif m["path_mtu"] < (prim.get("mtu") or 1500):
            src = f" (signalled by {m['frag_needed_from']})" if m.get("frag_needed_from") else ""
            note = f"{CYAN}The path is smaller than your adapter's MTU{src}. Windows copes, but the MTU fix in Optimize avoids fragmentation.{RESET}"
        else:
            note = f"{GREEN}Full-size packets pass. Nothing to fix.{RESET}"
        lines += ui.wrapc(note, self.iw(), "  ")
        if (prim.get("mtu") or 1500) < 1500 and m.get("capped_by_local"):
            lines += ui.wrapc(f"{GREY}Your adapter MTU is below the 1500 standard - if you did not set that on purpose, "
                              f"Restore Center can put it back.{RESET}", self.iw(), "  ")
        self.message("MTU test", lines)

    def lab_dns(self) -> None:
        self.fresh()
        prim = system.primary(self.state) or {}
        with self.working("DNS benchmark", "Timing DNS lookups on every resolver..."):
            res = probes.dns_benchmark(prim.get("dns"), prim.get("gateway"), rounds=3)
        rows = []
        for r in res:
            mark = f"{CYAN}your DNS{RESET}" if r["provider"] == "Current" else ("router" if r["provider"] == "Router" else r["provider"])
            health = f"{GREEN}OK{RESET}" if r["healthy"] else f"{RED}unreliable{RESET}"
            rows.append([r["server"], mark, ms(r["median_ms"], 20, 60), ms(r["max_ms"], 60, 200), f"{r['failures']}/{r['sent']}", health])
        lines = [""] + ui.table(rows, ["Server", "Provider", "Median", "Worst", "Failed", ""], maxw=self.iw()) + [""]
        pick = probes.pick_dns(res)
        if pick:
            lines.append(f"  Fastest reliable public pair: {BOLD}{pick[0]}, {pick[1]}{RESET}")
        lines += [f"{GREY}{x}{RESET}" for x in ui.wrap(
            "DNS speed affects logins, matchmaking and page loads - not your in-game ping. Optimize only switches DNS if yours is "
            "clearly slower or unreliable.", self.iw(), "  ")]
        self.page("DNS benchmark", lines)

    def lab_bloat(self) -> None:
        if not self.ask("Bufferbloat & speed", ["", "  This saturates your connection for about 15 seconds (download, then upload).",
                                                f"  {GREY}For a fair result, pause other downloads/streams at home. Avoid on metered connections.{RESET}"],
                        "Start the test"):
            return
        self.fresh()
        with self.working("Bufferbloat & speed", "Measuring idle ping, then ping while downloading and uploading..."):
            bl = probes.bufferbloat()
        last = self.last if isinstance(self.last, dict) else None
        if last and isinstance(last.get("bundle"), dict) and not bl.get("error") and last.get("primary") == self.state.get("primary"):
            last["bundle"]["bloat"] = bl  # the advisor and the shaper's fallback speed use the latest result
            write_json(LAST_DIAG, last)
        self.page("Bufferbloat & speed", bloat_lines(bl, self.iw()))

    def lab_wifi(self) -> None:
        self.fresh()
        wifis = [a for a in self.state.get("adapters", []) if a.get("kind") == "wifi" and a.get("wlan")]
        if not wifis:
            self.message("Wi-Fi analyzer", [f"  {GREY}No Wi-Fi adapter found (or the WLAN service is off).{RESET}"])
            return
        a = wifis[0]
        with self.working("Wi-Fi analyzer", "Scanning for nearby networks (~4 s)..."):
            with winapi.WlanClient() as wc:
                wc.scan(a["guid"])
                time.sleep(4)
                bss = wc.bss_list(a["guid"])
                conn = wc.connection(a["guid"]) or {}
        wl = dict(a["wlan"])
        wl["bss"] = bss
        connected = conn.get("state") == "connected"
        cur = next((b for b in bss if b["bssid"] == conn.get("bssid")), None) if connected else None
        if cur:
            wl.update({"bssid": cur["bssid"], "band": cur["band"], "channel": cur["channel"]})
        lines = [""]
        if not connected:
            lines.append(f"  {GREY}'{a['name']}' is not connected - showing nearby networks only.{RESET}")
        rows = []
        for b in sorted(bss, key=lambda x: -x["rssi"])[:40]:
            me = b["bssid"] == conn.get("bssid") and connected
            dfs = "" if not (b["band"] == "5 GHz" and b["channel"] in probes.DFS_5G) else f" {GREY}DFS{RESET}"
            rows.append([f"{GREEN}>{RESET}" if me else " ", ui.trunc(b["ssid"], 28), b["bssid"], b["band"], f"{b['channel']}{dfs}", rssi_txt(b["rssi"]), b.get("phy", "")])
        lines += ui.table(rows, ["", "Network", "BSSID", "Band", "Channel", "Signal", "Standard"], maxw=self.iw())
        ch = probes.wifi_channels(wl)
        lines += ["", f"  Networks seen: {', '.join(f'{v} on {k}' for k, v in sorted(ch.get('by_band', {}).items()))}"]
        if cur:
            lines.append(f"  You: {cur['ssid']} on {cur['band']} channel {cur['channel']}, {rssi_txt(cur['rssi'])}, link {conn.get('tx_mbps')} Mbps")
            if ch.get("overlapping") is not None:
                lines.append(f"  Networks sharing/overlapping your channel: {ch['overlapping']} ({ch.get('strong_overlapping')} strong)")
            if ch.get("load"):
                lines.append("  Channel load (stronger neighbours weigh more): " + ", ".join(f"{k}: {v:.0f}" for k, v in ch["load"].items()))
            if ch.get("dfs"):
                lines.append(f"  {YELLOW}You are on a DFS channel - the router must go silent for 1+ min if it detects radar.{RESET}")
            if ch.get("suggest"):
                lines.append(f"  {CYAN}Suggestion: set your router's {cur['band']} channel to {ch['suggest']} (less crowded).{RESET}")
            elif ch.get("overlapping") is not None:
                lines.append(f"  {GREEN}Your channel is a reasonable choice.{RESET}")
            if cur["band"] == "2.4 GHz":
                lines.append(f"  {YELLOW}You are on 2.4 GHz - switch to the router's 5 GHz network for gaming.{RESET}")
        self.page("Wi-Fi analyzer", lines)

    def lab_regions(self) -> None:
        regs = self.cat.get("regions", [])
        with self.working("Region latency", f"Measuring {len(regs)} regions..."):
            res = probes.region_scan(regs, count=3)
        cur = self.settings.get("region")
        rows = [[f"{GREEN}>{RESET}" if r["id"] == cur else " ", r["name"], f"{GREY}{r['id']}{RESET}", ms(r["min_ms"], 50, 120),
                 ms(r["median_ms"], 50, 120)] for r in res]
        lines = [""] + ui.table(rows, ["", "Region", "", "Best", "Median"], maxw=self.iw()) + [""]
        lines += [f"{GREY}{x}{RESET}" for x in ui.wrap(
            "TCP connect time to each region's AWS endpoint - most game servers (including Riot's) live in these datacentres.", self.iw(), "  ")]
        k = self.page("Region latency", lines, [("S", "use the fastest as my game region")])
        if k == "s" and res and res[0]["min_ms"] is not None:
            self.settings.update(region=res[0]["id"], region_source="latency scan")
            save_settings(self.settings)
            self.notices.append(f"Game region set to {res[0]['name']}.")

    def lab_valorant(self) -> None:
        with self.working("VALORANT log analysis", "Reading VALORANT logs..."):
            rep = games.valorant_logs(8)
        self.page("VALORANT log analysis", valorant_lines(rep, self.cat, self.iw()))

    def lab_adapters(self) -> None:
        self.fresh()
        rows = []
        prim = self.state.get("primary")
        for a in self.state.get("adapters", []):
            age = a.get("driver_age_days")
            age_txt = f"{age // 365}y {age % 365 // 30}m" if age is not None else "?"
            if age and age > 730:
                age_txt = f"{YELLOW}{age_txt}{RESET}"
            rows.append([f"{GREEN}>{RESET}" if a["guid"] == prim else " ", ui.trunc(a["name"], 24), a.get("kind", ""), a.get("status", ""),
                         speed(a.get("link_mbps")) if a.get("status") == "Up" else "", ui.trunc(a.get("description") or "", 38),
                         str(a.get("driver_version") or ""), age_txt, str(a.get("mtu") or ""), str(a.get("metric") or "")])
        lines = [""] + ui.table(rows, ["", "Name", "Kind", "Status", "Link", "Device", "Driver", "Age", "MTU", "Metric"], maxw=self.iw())
        p = system.primary(self.state)
        if p and p.get("advanced"):
            lines += ["", f"  {BOLD}Advanced driver settings of '{p['name']}'{RESET}"]
            lines += ui.table([[x.get("name") or x.get("kw", ""), str(x.get("display") or x.get("value"))] for x in p["advanced"]], maxw=self.iw())
        self.page("Adapters & drivers", lines)

    # ---------------------------------------------------------------- 4. optimize
    def optimize(self) -> None:
        admin = winapi.is_admin()
        outro = [""] + ui.wrapc(f"{GREY}You see every change before anything happens. Original values are journalled; "
                                f"Restore Center undoes any of it.{RESET}", self.iw(), "  ")
        if not admin:
            outro += ui.wrapc(f"{YELLOW}Not running as administrator: only game-setting fixes can be applied (home screen: E).{RESET}",
                              self.iw(), "  ")
        k = self.menu("Optimize", [
            {"key": "r", "label": "Recommended", "desc": "evidence-based fixes with no real downside"},
            {"key": "m", "label": "Maximum", "desc": "Recommended + low-impact tweaks that have small trade-offs"},
            {"key": "c", "label": "Custom", "desc": "choose from every fix that applies to this PC"},
        ], intro=[""], outro=outro)
        if k not in ("r", "m", "c"):
            return
        preset = {"r": "recommended", "m": "maximum", "c": None}[k]
        self.fresh()
        mtu, dns = cached_measurements(self.last, self.state)
        if mtu is None or dns is None:
            with self.working("Optimize", "Measuring path MTU and DNS speed on this connection..."):
                m2, d2 = measure_for_plan(self.state)
            mtu, dns = mtu or m2, dns or d2
        with self.working("Optimize", "Checking what applies to this PC..."):
            plan, notes = make_plan(self.state, self.settings, self.cat, mtu, dns, None)
        in_preset = set(tweaks.preset_ids(preset or "recommended"))
        ids = [t.id for t in tweaks.TWEAKS if t.id in plan and (preset is None or t.id in in_preset)]
        locked = [i for i in ids if BY_ID[i].admin and not admin]
        ids = [i for i in ids if i not in locked]
        if not ids:
            msg = [f"  {GREEN}Nothing to do - every {preset or 'available'} fix is already in place on this PC.{RESET}"] if not locked else \
                  [f"  {YELLOW}{len(locked)} fixes are available but need administrator rights (home screen: E).{RESET}"]
            self.message("Optimize", msg + [f"  {GREY}{n}{RESET}" for n in notes])
            return

        def detail(item: dict[str, Any], w: int) -> list[str]:
            t = BY_ID[item["id"]]
            out = [f"{BOLD}{t.title}{RESET}   {GREY}impact{RESET} {ui.impact(t.impact)}   {GREY}{LAYER_NAMES.get(t.layer, t.layer)}{RESET}"]
            out += [f"{GREY}{x}{RESET}" for x in ui.wrap(t.why, w)][:2]
            if t.caution:
                out.append(f"{YELLOW}{ui.trunc('! ' + t.caution, w)}{RESET}")
            chs = plan[t.id]
            shown = 5 if not t.caution else 4
            out += [ui.trunc(f"  - {c['summary']}", w) for c in chs[:shown]]
            if len(chs) > shown:
                out.append(f"{GREY}  ... and {len(chs) - shown} more{RESET}")
            return out

        items = [{"id": i, "label": BY_ID[i].title, "tag": f"{ui.impact(BY_ID[i].impact)} {GREY}{len(plan[i]):>2}x{RESET}"} for i in ids]
        sel = self.pick_many(f"Optimize: {preset or 'custom'} - review the fixes", items, {i for i in ids if i in in_preset}, detail)
        if not sel:
            return
        changes = [c for i in ids if i in sel for c in plan[i]]
        w = self.iw()
        lines = [""]
        for lid, lname in LAYERS:
            cs = [c for c in changes if c["layer"] == lid]
            if cs:
                lines.append(f"  {BOLD}{lname}{RESET}")
                lines += [ui.trunc(f"    - {c['summary']}", w) for c in cs]
        lines.append("")
        restart = actions.needs_adapter_restart(changes, self.state)
        if restart:
            lines.append(f"  {YELLOW}! Restarts adapter {', '.join(restart)}: the connection drops for 5-15 seconds.{RESET}")
        for i in ids:
            if i in sel and BY_ID[i].caution:
                lines += [f"{YELLOW}{x}{RESET}" for x in ui.wrap(f"! {BY_ID[i].title}: {BY_ID[i].caution}", w, "  ", "    ")]
        lines += [f"  {GREY}{n}{RESET}" for n in notes]
        if locked:
            lines.append(f"  {GREY}{len(locked)} more fixes need administrator rights.{RESET}")
        lines.append(f"  {GREEN}Every original value is journalled first - Restore Center puts it back exactly.{RESET}")
        if self.page(f"Review: {len(changes)} changes", lines, [("Y", "apply now"), ("N", "cancel")]) != "y":
            return
        out = [""]
        if self.settings.get("restore_point") and admin:
            with self.working("Applying", "Creating a System Restore point..."):
                ok, msg = actions.create_restore_point()
            out.append(f"  {GREEN if ok else YELLOW}{msg}{RESET}")
        with self.working("Applying", "Applying...") as sp:
            res = actions.apply_changes(changes, self.state, self.journal, sp.update)
            sp.update("Re-reading the system to verify every change...")
            self.state, self.state_ts = system.audit(), time.time()
            ver = {v["key"]: v for v in actions.verify(changes, self.state)}
            self.recompute_pending()
        self._head = (0.0, 0, [])
        ok_n = 0
        for r in res:
            v = ver.get(r["key"], {})
            if r["ok"] and v.get("ok"):
                ok_n += 1
                out.append(ui.trunc(f"  {GREEN}OK{RESET}   {r['summary']}", w))
            elif r["ok"]:
                out.append(ui.trunc(f"  {YELLOW}??{RESET}   {r['summary']}  {GREY}(accepted, but reads back as {v.get('now')}){RESET}", w))
            else:
                out.append(ui.trunc(f"  {RED}FAIL{RESET} {r['summary']}  {GREY}{r['msg']}{RESET}", w))
        head = f"  {BOLD}{ok_n}/{len(res)} changes applied and verified.{RESET}"
        tail = ["", f"  {GREY}Run Diagnose again to measure the difference. Undo anytime in Restore Center.{RESET}"]
        if any(c["tweak"] == "bg_ndu" for c in changes):
            tail.insert(1, f"  {YELLOW}Some changes take full effect after a reboot.{RESET}")
        self.page("Result", [head] + out + tail)

    # ---------------------------------------------------------------- 5. game mode
    def _shaper_lines(self) -> list[str]:
        s = self.settings
        if not s.get("shaper_on", True):
            return [f"   {BOLD}Upload shaper{RESET}    {GREY}off (U to turn on){RESET}"]
        cap, info = shaper.session_cap(self.state, s)
        cal = shaper.calibration_for(self.state)
        if not cap:
            return [f"   {BOLD}Upload shaper{RESET}    {YELLOW}{info}{RESET}"]
        out = [f"   {BOLD}Upload shaper{RESET}    background uploads capped at {info.split(' (')[0]} - games bypass the cap"]
        if cal and cal.get("before_ms") is not None and cal.get("after_ms") is not None:
            col = GREEN if (cal["after_ms"] or 0) < 20 else YELLOW
            out.append(f"                    measured here: upload lag {RED}+{cal['before_ms']:.0f} ms{RESET} -> {col}+{cal['after_ms']:.0f} ms{RESET}"
                       f" {GREY}({ago(cal.get('ts'))}, {cal.get('label')}){RESET}")
        else:
            out.append(f"                    {GREY}estimated from your last speed test - press C to measure the cap on this network{RESET}")
        return out

    def _calibrate(self) -> str:
        if not winapi.is_admin():
            return f"{YELLOW}Calibration needs administrator rights (home screen: E).{RESET}"
        if guardian.status().get("active"):
            return f"{YELLOW}Stop Game Mode first (4) - calibration replaces the session's shaper.{RESET}"
        self.fresh(30)
        target = games.region_host(self.settings.get("region"))
        lock = guardian.reserve("calibration")  # no Game Mode session may start (and replace the shaper) meanwhile
        if lock is None:
            return f"{YELLOW}Game Mode is busy right now - try again when it is off.{RESET}"
        try:
            with self.working("Game Mode", "Calibrating the upload shaper...",
                              ["", "  Uploading at full speed twice (~25 s): without the shaper, then with it."]) as sp:
                rec = shaper.calibrate(self.state, shaper.clamp_pct(self.settings.get("shaper_pct")), target, sp.update)
        finally:
            lock.release()
        if not rec.get("ok"):
            return f"{RED}Calibration failed: {rec.get('error')}{RESET}"
        txt = (f"{GREEN}Upload {rec['up_mbps']} Mbps. Upload lag +{rec['before_ms']} ms -> +{rec['after_ms']} ms with background "
               f"uploads capped at {rec['cap_mbps']} Mbps.{RESET}")
        if (rec.get("before_ms") or 0) < 15:
            txt += f" {GREY}(Your line barely lags under upload right now - the shaper is a safety net.){RESET}"
        elif (rec.get("after_ms") or 0) > 25:
            txt += f" {YELLOW}Still laggy with the cap: lower it (P) or another device at home is uploading.{RESET}"
        return txt

    def game_mode(self) -> None:
        msg = ""
        with self.busy("Finding installed games..."):
            n_games = len(games.trigger_processes(self.cat, self.settings))
        client = games.riot_install().get("client")
        first = True
        while True:
            gs, ws, s = guardian.status(), watcher.status(), self.settings
            prim = system.primary(self.state) or {}
            if gs.get("active"):
                g = f", playing {gs['game']}" if gs.get("game") else ", waiting for a game"
                how = "automatic" if gs.get("auto") else f"{gs.get('mode')} lock"
                status = f"{GREEN}{BOLD}ACTIVE{RESET} ({how}{g}, since {gs.get('started')})"
            elif gs.get("cleaning"):
                status = f"{YELLOW}busy: {guardian.TASK_TEXT.get(gs.get('task') or '', gs.get('task'))}{RESET}"
            elif ws.get("enabled"):
                w_ = f"{GREEN}watching {n_games} game programs{RESET}" if ws.get("running") else f"{YELLOW}watcher not running - starts at next logon{RESET}"
                status = f"off - {BOLD}automatic profile ON{RESET}: switches itself on when a game starts ({w_})"
            else:
                status = f"{GREY}off{RESET}"
            intro = ["", f"  Status   {status}"]
            if self.body_rows() >= 26:
                wifi = prim.get("kind") == "wifi"
                intro += ["", f"  {BOLD}While a game runs{RESET}"] + self._shaper_lines()
                intro.append(f"   {BOLD}Wi-Fi scan lock{RESET}  " + ("no background Wi-Fi scans (they cause 1-2 s lag bursts)" if wifi else
                                                                    f"{GREY}not on Wi-Fi - nothing to do{RESET}"))
                intro.append(f"   {BOLD}Background{RESET}       Delivery Optimization, BITS and OEM update agents paused")
                intro.append(f"   {GREY}Everything is restored when the game closes. Shaper policies live in memory only (gone after a reboot).{RESET}")
            intro.append("")
            items = [
                {"key": "a", "label": "Automatic profile", "hint": f"{BOLD}{'ON' if ws.get('enabled') else 'OFF'}{RESET}",
                 "desc": f"turns on by itself whenever one of {n_games} detected game programs runs"},
                {"key": "1", "label": "Start now", "desc": "soft Wi-Fi lock"},
                {"key": "2", "label": "Start + launch VALORANT", "desc": "starts the game through the Riot Client", "off": not client},
                {"key": "3", "label": "Start with strong Wi-Fi lock", "desc": "also pauses WLAN AutoConfig while you play"},
                {"key": "4", "label": "Stop now", "desc": "restores everything"},
                {"key": "c", "label": "Calibrate upload shaper", "desc": "~25 s; uploads at full speed twice"},
                {"key": "g", "label": "Detected games", "hint": f"{n_games} programs", "desc": "what counts as a game; add or ignore programs"},
                {"key": "p", "label": "Upload cap", "hint": f"{shaper.clamp_pct(s.get('shaper_pct'))}% of upload", "desc": "lower = safer, higher = faster background uploads"},
                {"key": "u", "label": "Upload shaper", "hint": "on" if s.get("shaper_on", True) else "off"},
                {"key": "v", "label": "Voice chat bypasses the cap", "hint": "yes" if s.get("exempt_voice", True) else "no"},
                {"key": "l", "label": "Wi-Fi lock of automatic sessions", "hint": s.get("gm_mode") or "soft"},
            ]
            outro = []
            if msg:
                outro += [""] + ui.wrapc(msg, self.iw(), "  ")
            ev = gs.get("events") if gs.get("active") else (guardian.last_session() or {}).get("events")
            if ev:
                outro += ["", f"  {BOLD}{'Events' if gs.get('active') else 'Last session'}{RESET}"] + [f"   {GREY}{e}{RESET}" for e in ev[-7:]]
            k = self.menu("Game Mode", items, intro=intro, outro=outro, timeout=None if first else 3.0)
            first = False
            if k is None:
                continue
            if k == "ESC":
                return
            if k in ("1", "2", "3"):
                if not winapi.is_admin():
                    msg = f"{YELLOW}Game Mode needs administrator rights (home screen: E).{RESET}"
                    continue
                with self.working("Game Mode", "Starting Game Mode..."):
                    ok, text = guardian.start("strong" if k == "3" else "soft", "valorant" if k == "2" else None,
                                              int(s.get("guardian_idle_min") or 20))
                msg = f"{GREEN if ok else RED}{text}{RESET}"
            elif k == "4":
                with self.working("Game Mode", "Stopping Game Mode and restoring everything..."):
                    ok = guardian.stop()
                msg = f"{GREEN}Game Mode is off - everything restored.{RESET}" if ok else f"{RED}Could not confirm Game Mode stopped (see logs\\guardian.log).{RESET}"
                if ok and ws.get("enabled"):
                    msg += f" {GREY}(Automatic profile stays on; it re-arms when this game closes.){RESET}"
            elif k == "a":
                if not winapi.is_admin():
                    msg = f"{YELLOW}Needs administrator rights (home screen: E).{RESET}"
                    continue
                with self.working("Game Mode", "Updating the automatic profile..."):
                    ok, text = watcher.uninstall() if ws.get("enabled") else watcher.install()
                msg = f"{GREEN if ok else RED}{text}{RESET}"
            elif k == "c":
                msg = self._calibrate()
            elif k == "g":
                self.games_list()
                n_games = len(games.trigger_processes(self.cat, self.settings))
            elif k in ("p", "u", "v", "l"):
                if k == "p":
                    cur = shaper.clamp_pct(s.get("shaper_pct"))
                    s["shaper_pct"] = next((x for x in shaper.PCT_STEPS if x > cur), shaper.PCT_STEPS[0])
                elif k == "u":
                    s["shaper_on"] = not s.get("shaper_on", True)
                elif k == "v":
                    s["exempt_voice"] = not s.get("exempt_voice", True)
                else:
                    s["gm_mode"] = "strong" if (s.get("gm_mode") or "soft") == "soft" else "soft"
                save_settings(s)
                msg = f"{GREY}Saved - applies from the next Game Mode session.{RESET}" if gs.get("active") else ""
            self._head = (0.0, 0, [])

    def games_list(self) -> None:
        def exe_name(lines: list[str], question: str) -> str:
            name = self.prompt("Detected games", lines, question).strip().strip('"')
            return (name if name.lower().endswith(".exe") else name + ".exe") if name else ""

        while True:
            s = self.settings
            disc = games.discover()
            ign = {x.lower() for x in s.get("ignored_games") or []}

            def show(exes: list[str]) -> str:
                return ", ".join(f"{e} (ignored)" if e.lower() in ign else e for e in exes)

            lines = ["", f"  {BOLD}Built-in{RESET} {GREY}(tuned profiles){RESET}"]
            for gid, g in self.cat.get("games", {}).items():
                lines.append(f"   {g.get('name', gid):<28} {GREY}{show(g.get('processes', []))}{RESET}")
            lines += ["", f"  {BOLD}Found on this PC{RESET} {GREY}(Steam, Epic, Xbox app, Windows game list){RESET}"]
            by: dict[str, list[str]] = {}
            src: dict[str, str] = {}
            for d in disc:
                by.setdefault(d["name"], []).append(d["exe"])
                src[d["name"]] = d["source"]
            lines += [f"   {ui.trunc(n, 28):<28} {GREY}{src[n]:<8} {show(e)}{RESET}" for n, e in sorted(by.items())] or [f"   {GREY}none{RESET}"]
            extra = list(s.get("extra_games") or [])
            ignored = list(s.get("ignored_games") or [])
            lines += ["", f"  {BOLD}Added by you{RESET}"] + ([f"   {x}" for x in extra] or [f"   {GREY}none{RESET}"])
            lines += ["", f"  {BOLD}Ignored{RESET} {GREY}(never switch Game Mode on){RESET}"] + ([f"   {x}" for x in ignored] or [f"   {GREY}none{RESET}"])
            lines += [""] + [f"{GREY}{x}{RESET}" for x in ui.wrap(
                "Automatic mode ignores found programs that were already running when you logged in (always-on tools) until they "
                "restart. Built-in games and programs you add always count. Launchers are never counted as games.", self.iw(), "  ")]
            k = self.page("Detected games", lines, [("A", "add a program"), ("I", "ignore one"), ("D", "undo add/ignore"), ("R", "rescan")])
            if k == "r":
                with self.working("Detected games", "Scanning Steam, Epic, Xbox app and Windows' game list..."):
                    games.discover(refresh=True)
            elif k == "a":
                name = exe_name(lines, "Program file name to add (e.g. mygame.exe), ENTER to cancel:")
                if name and name.lower() in games.NEVER_TRIGGER:
                    self.notices.append(f"{YELLOW}{name} is a launcher/helper that is always running - not added.{RESET}")
                elif name and name.lower() not in {x.lower() for x in extra}:
                    s["extra_games"] = extra + [name]
                    s["ignored_games"] = [x for x in ignored if x.lower() != name.lower()]
                    save_settings(s)
            elif k == "i":
                name = exe_name(lines, "Program file name to ignore (e.g. wallpaper64.exe), ENTER to cancel:")
                if name and name.lower() not in {x.lower() for x in ignored}:
                    s["ignored_games"] = ignored + [name]
                    s["extra_games"] = [x for x in extra if x.lower() != name.lower()]
                    save_settings(s)
            elif k == "d":
                name = exe_name(lines, "Program to take off the 'added' or 'ignored' list, ENTER to cancel:").lower()
                if name:
                    s["extra_games"] = [x for x in extra if x.lower() != name]
                    s["ignored_games"] = [x for x in ignored if x.lower() != name]
                    save_settings(s)
            else:
                return

    # ---------------------------------------------------------------- 6. restore
    @staticmethod
    def _bucket(i: dict[str, Any]) -> str:
        if not i["needed"]:
            return "same"
        return "missing" if i["current"] is None and i["kind"] != "qos" else "todo"

    def restore_center(self) -> None:
        while True:
            self.fresh()
            items = pending_restore(self.journal, self.state)
            rows = []
            for lid, lname in LAYERS + [("other", "Other")]:
                li = [i for i in items if (i.get("layer") or "other") == lid]
                if not li:
                    continue
                c = collections.Counter(self._bucket(i) for i in li)
                rows.append([lname, f"{YELLOW}{c['todo']}{RESET}" if c["todo"] else "0", str(c["same"]), f"{GREY}{c['missing']}{RESET}"])
            todo = [i for i in items if self._bucket(i) == "todo"]
            v1 = [i for i in todo if i.get("source") == "v1"]
            intro = [""]
            if not items:
                intro.append(f"  {GREEN}The journal is empty: NetOptimizer has not changed anything on this PC.{RESET}")
            else:
                intro += ui.table(rows, ["Area", "To restore", "Already original", "Not found"], maxw=self.iw())
                intro += ["", f"  {len(todo)} value(s) differ from the original" + (f" ({len(v1)} of them from v1)." if v1 else ".")]
                intro.append(f"  {GREY}'Not found' = the adapter/file no longer exists; kept in case it comes back.{RESET}")
            intro.append("")
            k = self.menu("Restore Center", [
                {"key": "a", "label": "Restore everything", "off": not todo},
                {"key": "l", "label": "Choose areas to restore", "off": not todo},
                {"key": "v", "label": "Restore only what v1 changed", "off": not v1, "desc": "" if v1 else "no v1 changes left"},
                {"key": "d", "label": "Details", "desc": "every recorded change, now and original", "off": not items},
            ], intro=intro)
            if k not in ("a", "l", "v", "d"):
                return
            if k == "a":
                self.do_restore()
            elif k == "v":
                self.do_restore(source="v1")
            elif k == "l":
                present = [(lid, lname) for lid, lname in LAYERS if any(i.get("layer") == lid and self._bucket(i) == "todo" for i in items)]
                if not present:
                    continue
                its = [{"id": lid, "label": lname, "tag": f"{sum(1 for i in todo if i.get('layer') == lid)} items"} for lid, lname in present]

                def det(item: dict[str, Any], w: int) -> list[str]:
                    return [ui.trunc(f"- {i['summary']}", w) for i in todo if i.get("layer") == item["id"]]

                sel = self.pick_many("Choose areas to restore", its, set(), det)
                if sel:
                    self.do_restore(layers=sorted(sel))
            elif k == "d":
                out = [""]
                for i in sorted(items, key=lambda x: (x.get("layer") or "", x["summary"])):
                    b = self._bucket(i)
                    st = {"todo": f"{YELLOW}changed  {RESET}", "same": f"{GREEN}original {RESET}", "missing": f"{GREY}not found{RESET}"}[b]
                    src = f" {GREY}[v1]{RESET}" if i.get("source") == "v1" else ""
                    out.append(f"  {st}  {LAYER_NAMES.get(i.get('layer') or '', i.get('layer'))}: {i['summary']}{src}")
                    if b == "todo":
                        out.append(f"{GREY}               now {friendly(i['kind'], i['current'], i['params'], self.state)}  ->  original "
                                   f"{friendly(i['kind'], i['value'], i['params'], self.state)}{RESET}")
                self.page("Recorded changes", out)

    def do_restore(self, layers: list[str] | None = None, source: str | None = None) -> None:
        items = [i for i in pending_restore(self.journal, self.state, layers) if source is None or i.get("source") == source]
        todo = [i for i in items if self._bucket(i) == "todo"]
        if not todo:
            out = actions.restore(self.journal, self.state, layers, source)
            self.message("Restore", [f"  {GREEN}Nothing to restore - everything is already at its original value.{RESET}",
                                     f"  {GREY}{out['dropped']} settled journal entries cleaned up.{RESET}"])
            return
        if any(i["kind"] != "ini" for i in todo) and not winapi.is_admin():
            self.message("Restore", [f"  {YELLOW}Restoring system settings needs administrator rights (home screen: E).{RESET}"])
            return
        lines = [""]
        for i in todo:
            lines.append(f"  - {LAYER_NAMES.get(i.get('layer') or '', i.get('layer'))}: {i['summary']}")
            lines.append(f"{GREY}      {friendly(i['kind'], i['current'], i['params'], self.state)}  ->  "
                         f"{friendly(i['kind'], i['value'], i['params'], self.state)}{RESET}")
        restart = actions.needs_adapter_restart(actions.restore_ops(todo, self.state), self.state)
        if restart:
            lines += ["", f"  {YELLOW}! Restarts adapter {', '.join(restart)}: the connection drops for 5-15 seconds.{RESET}"]
        if self.page(f"Restore {len(todo)} original values", lines, [("Y", "restore now"), ("N", "cancel")]) != "y":
            return
        with self.working("Restore", "Restoring...") as sp:
            out = actions.restore(self.journal, self.state, layers, source, sp.update)
            sp.update("Re-reading the system...")
            self.state, self.state_ts = system.audit(), time.time()
            self.recompute_pending()
        self._head = (0.0, 0, [])
        res = out["results"]
        good = sum(1 for r in res if r["ok"])
        lines = [f"  {BOLD}{good}/{len(res)} values restored.{RESET}", ""]
        for r in res:
            lines.append(f"  {GREEN + 'OK' if r['ok'] else RED + 'FAIL'}{RESET}  {r['summary']}" + ("" if r["ok"] else f"  {GREY}{r['msg']}{RESET}"))
        if out["missing"]:
            lines += ["", f"  {GREY}{len(out['missing'])} entries kept because their adapter/file is not present.{RESET}"]
        self.page("Restore result", lines)

    # ---------------------------------------------------------------- 7. advisor
    def advisor(self) -> None:
        last = self.last if isinstance(self.last, dict) else {}
        b = last.get("bundle") or {}
        prim = system.primary(self.state) or {}
        tips: list[tuple[str, str, list[str]]] = []
        bl = b.get("bloat") or {}
        bad = [p for p in ("download", "upload") if bl.get(f"{p}_grade") in ("C", "D", "F")]
        if bad:
            dn, up = (bl.get("download") or {}).get("mbps"), (bl.get("upload") or {}).get("mbps")
            sev = "critical" if any(bl.get(f"{p}_grade") in ("D", "F") for p in bad) else "warn"
            body = ["Your router lets a long queue build up when the line is busy, and game packets wait in it. This is the most common cause of "
                    "'lag only when someone else is online'.",
                    "Fix on the router: turn on SQM / Smart Queue / Adaptive QoS / Bandwidth Control (fq_codel or CAKE if offered) and set the limits a bit below your real speeds"
                    + (f": download about {dn * 0.9:.0f} Mbps, upload about {up * 0.85:.0f} Mbps (measured ~{dn} / ~{up} Mbps)." if dn and up else ".")]
            body.append("Most ISP-supplied routers have no SQM. Then either put a router that has it (OpenWrt with CAKE, ASUS Adaptive QoS, Ubiquiti Smart Queues, "
                        "TP-Link/Netgear QoS with bandwidth limits) behind the ISP box, or ask the ISP for a plan/router with better queue management.")
            body.append("Meanwhile: pause cloud backups (OneDrive/Google Photos), torrents, game/Windows updates and video calls on other devices while you play.")
            grades = ", ".join(p + " " + str(bl.get(p + "_grade")) for p in bad)
            tips.append((sev, f"Bufferbloat ({grades}) - lag whenever the line is busy", body))
        elif not bl:
            tips.append(("info", "Run a Full diagnosis to check bufferbloat",
                         ["Bufferbloat (lag whenever someone else uses the line) is the #1 home cause of lag spikes and only the full check measures it."]))
        else:
            tips.append(("ok", f"Bufferbloat is fine (grade {bl.get('grade')})", ["Your router keeps latency low under load."]))
        s = (b.get("path") or {}).get("summary") or {}
        if s.get("double_nat"):
            tips.append(("warn", "Double NAT: two routers both translating addresses",
                         ["Put the ISP router in bridge mode ('Bridge', 'IP passthrough' or 'DMZ host' to your router) so only your own router does NAT, "
                          "or switch your own router to Access Point mode. Gives an Open NAT type and removes a hop."]))
        if s.get("cgnat"):
            tips.append(("info", "Carrier-grade NAT (shared public IP)",
                         ["Most games work fine. If you get 'strict NAT' in party/voice chat or need to host, ask the ISP for a public (or static) IPv4 address."]))
        if s.get("tunnel"):
            tips.append(("info", "Your ISP carries IPv4 inside IPv6 (DS-Lite / 464XLAT)",
                         ["Keep IPv6 enabled on the PC and router - disabling it can break or slow IPv4.",
                          "The tunnel reduces packet size; the MTU fix in Optimize matches it."]))
        onset = s.get("loss_onset")
        if onset and onset.get("kind") != "home":
            tips.append(("critical", f"Packet loss starts inside the {'ISP' if onset['kind'] != 'internet' else 'internet route'} (hop {onset['ttl']}, {onset['ip']})",
                         ["Report it to your ISP with the time, the hop list (Network Lab > Path analysis) and that loss starts at that hop and continues to the destination.",
                          "If it's past the ISP (internet), a gaming VPN/route optimiser can sometimes avoid the bad link."]))
        if prim.get("kind") == "wifi":
            wl = prim.get("wlan") or {}
            body = []
            if wl.get("band") == "2.4 GHz":
                body.append("You're on 2.4 GHz: use the router's 5 GHz network (give the bands different names if 'Smart Connect' keeps moving you).")
            ch = b.get("wifi_channels") or {}
            if ch.get("dfs"):
                body.append(f"Channel {ch.get('channel')} is a DFS channel; pick 36-48 or 149-161 so radar detection can't silence the router.")
            if ch.get("suggest"):
                body.append(f"Change the router's channel to {ch['suggest']} - it is less crowded here.")
            body += ["Use 80 MHz channel width on 5 GHz; keep WMM enabled (it is what makes the game-priority tags work over Wi-Fi).",
                     "Best of all: an Ethernet cable, or a mesh node with a wired backhaul near the PC. Avoid repeaters/extenders and powerline adapters for gaming."]
            tips.append(("warn" if wl.get("band") == "2.4 GHz" else "info", "Wi-Fi set-up on the router", body))
        if prim.get("kind") == "ethernet" and prim.get("max_speed_mbps") and (prim.get("link_mbps") or 0) < prim["max_speed_mbps"] * 0.5 \
                and "nic_speed" not in self.pending:
            tips.append(("warn", f"Ethernet negotiates only {speed(prim.get('link_mbps'))}",
                         ["The driver is on auto, so the cable or port is the limit: try a Cat5e/Cat6 cable (flat/old cables often have broken pairs) "
                          "and a different router port."]))
        tips.append(("info", "General router hygiene", [
            "Update the router firmware. Enable UPnP only if a game reports strict NAT (most, including VALORANT, need no port forwarding).",
            "Restarting the router regularly does not lower ping; only do it if it misbehaves.",
            "If the ISP router's DNS is slow or failing, Optimize can switch this PC to a faster resolver."]))
        w = self.iw()
        lines = [""]
        if not last:
            lines.append(f"  {YELLOW}No diagnosis yet - run Diagnose (Full) for personalised advice. General advice below.{RESET}")
            lines.append("")
        elif last.get("primary") != self.state.get("primary"):
            lines.append(f"  {YELLOW}The last diagnosis was made on another connection - run Diagnose (Full) again for advice about this one.{RESET}")
            lines.append("")
        order = {"critical": 0, "warn": 1, "info": 2, "ok": 3}
        for sev, ttl, body in sorted(tips, key=lambda x: order[x[0]]):
            lines.append(f"  {ui.badge(sev)} {BOLD}{ttl}{RESET}")
            for para in body:
                lines += ui.wrap("- " + para, w, "         ", "           ")
            lines.append("")
        self.page("Router & ISP Advisor", lines)

    # ---------------------------------------------------------------- 8. settings
    def settings_screen(self) -> None:
        idle_steps = [10, 20, 30, 60, 120]
        while True:
            s = self.settings
            reg = s.get("region")
            src = f" {GREY}(from {s.get('region_source')}){RESET}" if s.get("region_source") else ""
            items = [
                {"key": "1", "label": "Main game", "hint": f"{BOLD}{game_name(self.cat, s.get('game'))}{RESET}"},
                {"key": "2", "label": "Game region", "hint": f"{BOLD}{games.region_name(self.cat, reg) if reg else 'not set'}{RESET}{src}"},
                {"key": "3", "label": "VALORANT network buffering",
                 "hint": f"{BOLD}{'Minimum (lowest delay)' if int(s.get('valorant_smoothing') or 0) == 0 else 'Moderate (smoother on unstable lines)'}{RESET}"},
                {"key": "4", "label": "Priority (QoS) tags for", "hint": f"{BOLD}{'all supported games' if s.get('qos_all_games') else 'main game only'}{RESET}"},
                {"key": "5", "label": "Game Mode auto-off after", "hint": f"{BOLD}{s.get('guardian_idle_min')} min{RESET}",
                 "desc": "without a game running"},
                {"key": "6", "label": "System Restore point first", "hint": f"{BOLD}{'on' if s.get('restore_point') else 'off'}{RESET}",
                 "desc": "slow; the journal already undoes everything"},
            ]
            k = self.menu("Settings", items, intro=[""],
                          outro=["", f"  {GREY}Enter (or the number) changes a setting. Saved in state\\settings.json.{RESET}"])
            if k not in {it["key"] for it in items}:
                return
            if k == "1":
                gl = list(self.cat.get("games", {}).keys())
                if gl:
                    cur = s.get("game")
                    s["game"] = gl[(gl.index(cur) + 1) % len(gl)] if cur in gl else gl[0]
            elif k == "2":
                self.pick_region()
            elif k == "3":
                s["valorant_smoothing"] = 0 if int(s.get("valorant_smoothing") or 0) else 1
            elif k == "4":
                s["qos_all_games"] = not s.get("qos_all_games")
            elif k == "5":
                cur = int(s.get("guardian_idle_min") or 20)
                s["guardian_idle_min"] = next((x for x in idle_steps if x > cur), idle_steps[0])
            elif k == "6":
                s["restore_point"] = not s.get("restore_point")
            save_settings(s)
            self.recompute_pending()
            self._head = (0.0, 0, [])

    def pick_region(self) -> None:
        regs = self.cat.get("regions", [])
        items = [{"key": "a", "label": "Auto-detect", "desc": "VALORANT logs, otherwise the lowest-latency region"}]
        items += [{"key": "@" + r["id"], "label": r["name"], "hint": f"{GREY}{r['id']}{RESET}"} for r in regs]
        cur = self.settings.get("region")
        self._cursor["Game region"] = next((i for i, it in enumerate(items) if it["key"] == "@" + str(cur)), 0)
        k = self.menu("Game region", items, intro=[""], right=f"now: {games.region_name(self.cat, cur) if cur else 'not set'}")
        if k == "a":
            old = (self.settings.get("region"), self.settings.get("region_source"))
            self.settings["region"] = None
            with self.working("Game region", "Detecting..."):
                r = ensure_region(self.settings, self.cat, scan=True)
            if not r:  # keep the region you had
                self.settings["region"], self.settings["region_source"] = old
            self.notices.append(f"Game region: {games.region_name(self.cat, r)}" if r else
                                f"{YELLOW}Could not detect a region - kept {games.region_name(self.cat, old[0]) if old[0] else 'none'}.{RESET}")
        elif k and k.startswith("@"):
            self.settings.update(region=k[1:], region_source="chosen by you")


# =========================================================================== CLI
def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="netopt", description=f"NetOptimizer {VERSION} - network diagnosis and optimisation for gaming.",
                                epilog="Run without arguments for the interactive app.")
    g = p.add_argument_group("commands")
    g.add_argument("--diagnose", action="store_true", help="measure and explain problems (read-only)")
    g.add_argument("--plan", action="store_true", help="show the changes a preset would make (read-only)")
    g.add_argument("--apply", action="store_true", help="apply a preset (admin)")
    g.add_argument("--restore", action="store_true", help="restore journalled original values (admin)")
    g.add_argument("--status", action="store_true", help="connection, journal and Game Mode status")
    g.add_argument("--monitor", action="store_true", help="open the Live Monitor directly")
    g.add_argument("--guardian-start", action="store_true", help="start Game Mode (admin)")
    g.add_argument("--guardian-stop", action="store_true", help="stop Game Mode")
    g.add_argument("--guardian-cleanup", action="store_true", help="undo anything an interrupted Game Mode left behind")
    g.add_argument("--guardian-run", action="store_true", help=argparse.SUPPRESS)
    g.add_argument("--auto", choices=["on", "off"], help="automatic gaming profile: Game Mode turns itself on whenever a game runs (admin)")
    g.add_argument("--calibrate", action="store_true", help="measure upload speed + upload lag and prove the upload shaper (admin)")
    g.add_argument("--games", action="store_true", help="list the games Game Mode recognises (--rescan to search again)")
    g.add_argument("--watch", action="store_true", help=argparse.SUPPRESS)
    o = p.add_argument_group("options")
    o.add_argument("--full", action="store_true", help="with --diagnose: include bufferbloat and speed")
    o.add_argument("--json", action="store_true", help="with --diagnose/--plan/--status/--calibrate: JSON output")
    o.add_argument("--preset", choices=["recommended", "maximum", "all"], default="recommended")
    o.add_argument("--layer", action="append", choices=[lid for lid, _ in LAYERS], help="with --restore: only this area (repeatable)")
    o.add_argument("--v1-only", action="store_true", help="with --restore: only what v1 changed")
    o.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    o.add_argument("--mode", choices=["soft", "strong"], default="soft", help="Game Mode lock type")
    o.add_argument("--idle", type=int, default=20, help="Game Mode: minutes to wait for a game")
    o.add_argument("--launch", choices=["valorant"], help="Game Mode: launch this game")
    o.add_argument("--token", help=argparse.SUPPRESS)  # Game Mode: id of the session guardian.start() asked for
    o.add_argument("--no-elevate", action="store_true", help="do not ask for administrator rights")
    o.add_argument("--rescan", action="store_true", help="with --games: search the PC again")
    return p.parse_args(argv)


def _cli_ask(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _cli_context() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Journal]:
    settings, cat = load_settings(), games.catalog()
    state = system.audit()
    journal = Journal()
    if not journal.meta.get("v1_migrated"):
        n = migrate_v1(journal, state)
        if n:
            emit(f"Imported {n} original values from v1 into the undo journal.")
    return settings, cat, state, journal


def _cli_plan(state: dict[str, Any], settings: dict[str, Any], cat: dict[str, Any], preset: str) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    mtu, dns = cached_measurements(read_json(LAST_DIAG), state)
    if mtu is None or dns is None:
        m2, d2 = measure_for_plan(state)
        mtu, dns = mtu or m2, dns or d2
    ids = None if preset == "all" else tweaks.preset_ids(preset)
    return make_plan(state, settings, cat, mtu, dns, ids)


def _plan_text(plan: dict[str, list[dict[str, Any]]]) -> list[str]:
    out = []
    for lid, lname in LAYERS:
        ts = [t for t in tweaks.TWEAKS if t.layer == lid and t.id in plan]
        if not ts:
            continue
        out.append(f"{BOLD}{lname}{RESET}")
        for t in ts:
            out.append(f"  [{t.impact}] {t.title}" + ("" if t.admin else " (no admin needed)"))
            out += [f"      - {c['summary']}" for c in plan[t.id]]
    return out


def cli(args: argparse.Namespace) -> int:
    if args.guardian_cleanup:
        done = guardian.cleanup()
        emit(*(done or ["Nothing to clean up."]))
        return 0
    if args.guardian_stop:
        ok = guardian.stop()
        emit("Game Mode stopped." if ok else "Could not confirm Game Mode stopped.")
        return 0 if ok else 1
    if args.guardian_start:
        ok, msg = guardian.start(args.mode, args.launch, args.idle)
        emit(msg)
        return 0 if ok else 1
    if args.auto:
        if not winapi.is_admin():
            emit("--auto needs administrator rights: run from an elevated terminal.")
            return 2
        ok, msg = watcher.install() if args.auto == "on" else watcher.uninstall()
        emit(msg)
        return 0 if ok else 1
    if args.games:
        cat, settings = games.catalog(), load_settings()
        disc = games.discover(refresh=args.rescan)
        emit("Built-in:")
        emit(*[f"  {g.get('name', gid)}: {', '.join(g.get('processes', []))}" for gid, g in cat.get("games", {}).items()])
        emit(f"Found on this PC ({len(disc)} programs):")
        emit(*[f"  [{d['source']}] {d['name']}: {d['exe']}" for d in disc] or ["  none"])
        emit("Added by you: " + (", ".join(settings.get("extra_games") or []) or "none"),
             "Ignored (never switch Game Mode on): " + (", ".join(settings.get("ignored_games") or []) or "none"))
        return 0

    settings, cat, state, journal = _cli_context()
    if args.calibrate:
        if not winapi.is_admin():
            emit("--calibrate needs administrator rights: run from an elevated terminal.")
            return 2
        if guardian.status().get("active"):
            emit("Stop Game Mode first (--guardian-stop): calibration replaces the session's shaper.")
            return 1
        ensure_region(settings, cat, scan=False)
        lock = guardian.reserve("calibration")  # no Game Mode session may start (and replace the shaper) meanwhile
        if lock is None:
            emit("Game Mode is busy right now - try again when it is off.")
            return 1
        try:
            rec = shaper.calibrate(state, shaper.clamp_pct(settings.get("shaper_pct")), games.region_host(settings.get("region")),
                                   None if args.json else (lambda m: emit(f"... {m}")))
        finally:
            lock.release()
        if args.json:
            print(json.dumps(rec, indent=2))
        elif rec.get("ok"):
            emit(f"Network     : {rec['label']}",
                 f"Upload      : {rec['up_mbps']} Mbps",
                 f"Upload lag  : +{rec['before_ms']} ms without the shaper (p95 {rec['before_p95_ms']} ms)",
                 f"With shaper : +{rec['after_ms']} ms (p95 {rec['after_p95_ms']} ms), background uploads capped at {rec['cap_mbps']} Mbps"
                 f" ({rec['pct']}%)",
                 "Saved: Game Mode will use this cap on this network.")
        else:
            emit(f"Calibration failed: {rec.get('error')}")
        return 0 if rec.get("ok") else 1
    if args.status:
        p = system.primary(state) or {}
        gs = guardian.status()
        last = read_json(LAST_DIAG)
        info = {
            "version": VERSION, "admin": winapi.is_admin(),
            "connection": {"adapter": p.get("name"), "kind": p.get("kind"), "device": p.get("description"), "link_mbps": p.get("link_mbps"),
                           "ip": system.ipv4(p), "gateway": p.get("gateway"), "dns": p.get("dns"), "mtu": p.get("mtu")},
            "region": settings.get("region"),
            "game_mode": {"active": bool(gs.get("active")), "mode": gs.get("mode"), "phase": gs.get("phase"), "auto_session": bool(gs.get("auto")),
                          "automatic_profile": watcher.enabled(), "watcher_running": bool(watcher.status().get("running"))},
            "upload_shaper": {"on": settings.get("shaper_on", True), "plan": shaper.session_cap(state, settings)[1],
                              "calibration": shaper.calibration_for(state)},
            "journal": {lid: len(v) for lid, v in journal.by_layer().items()},
            "last_diagnosis": {"time": last.get("time"), "score": last.get("score"), "verdict": last.get("verdict")} if isinstance(last, dict) else None,
        }
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            c = info["connection"]
            emit(f"NetOptimizer {VERSION}   admin: {info['admin']}",
                 f"Connection : {c['kind']} '{c['adapter']}' ({c['device']}) {speed(c['link_mbps'])}",
                 f"Addressing : {c['ip']} -> {c['gateway']}   DNS {', '.join(c['dns'] or [])}   MTU {c['mtu']}",
                 f"Region     : {games.region_name(cat, info['region']) if info['region'] else 'not set'}",
                 f"Game Mode  : {'ON (' + ('auto' if gs.get('auto') else str(gs.get('mode'))) + ')' if gs.get('active') else 'off'}"
                 f"   automatic profile: {'ON' if watcher.enabled() else 'off'}"
                 + (" (watcher running)" if watcher.status().get("running") else ""),
                 f"Shaper     : {info['upload_shaper']['plan'] if settings.get('shaper_on', True) else 'off'}",
                 f"Journal    : {sum(info['journal'].values())} recorded change(s) " + str(info["journal"] or ""),
                 "Last check : " + (f"{info['last_diagnosis']['score']}/100 at {info['last_diagnosis']['time']} - {info['last_diagnosis']['verdict']}"
                                     if info["last_diagnosis"] else "never"))
        return 0

    if args.diagnose:
        ensure_region(settings, cat, scan=True)
        bundle = diagnose.measure(state, settings, cat, args.full, None if args.json else (lambda m: emit(f"... {m}")))
        mtu = bundle.get("mtu") if isinstance(bundle.get("mtu"), dict) and bundle["mtu"].get("path_mtu") else None
        dns = bundle.get("dns") if isinstance(bundle.get("dns"), list) and bundle["dns"] else None
        pending, _ = make_plan(state, settings, cat, mtu, dns, tweaks.preset_ids("recommended"))
        fs = diagnose.findings(state, bundle, pending)
        score, verdict = diagnose.verdict(fs)
        report = diagnose.save_report(state, bundle, fs)
        save_last(state, bundle, fs, score, verdict, report, pending)
        if args.json:
            print(json.dumps({"score": score, "verdict": verdict, "findings": fs, "pending_fixes": sorted(pending),
                              "measurements": bundle, "report": report}, indent=2, default=str))
        else:
            emit(*report_lines(bundle, fs, score, verdict, ui.width()), "", f"Report: {report}")
        return 0

    if args.plan or args.apply:
        if args.apply and not winapi.is_admin():
            emit("--apply needs administrator rights: run from an elevated terminal.")
            return 2
        plan, notes = _cli_plan(state, settings, cat, args.preset)
        if args.json and args.plan:
            print(json.dumps({"preset": args.preset, "plan": plan, "notes": notes}, indent=2, default=str))
            return 0
        if not plan:
            emit(f"Nothing to do: every {args.preset} fix is already in place.", *notes)
            return 0
        changes = [c for t in tweaks.TWEAKS if t.id in plan for c in plan[t.id]]
        emit(f"{len(changes)} change(s) in preset '{args.preset}':", *_plan_text(plan), *notes)
        restart = actions.needs_adapter_restart(changes, state)
        if restart:
            emit(f"Note: restarts adapter {', '.join(restart)} (connection drops for 5-15 s).")
        if args.plan:
            return 0
        if not args.yes and not _cli_ask(f"Apply {len(changes)} changes?"):
            emit("Cancelled.")
            return 1
        if settings.get("restore_point"):
            ok, msg = actions.create_restore_point(lambda m: emit(m))
            emit(msg)
        res = actions.apply_changes(changes, state, journal, lambda m: emit(m))
        state = system.audit()
        ver = {v["key"]: v for v in actions.verify(changes, state)}
        bad = 0
        for r in res:
            v = ver.get(r["key"], {})
            tag = "OK  " if r["ok"] and v.get("ok") else ("??  " if r["ok"] else "FAIL")
            bad += tag != "OK  "
            emit(f"{tag} {r['summary']}" + ("" if r["ok"] else f"  ({r['msg']})") + (f"  (reads back as {v.get('now')})" if tag == "??  " else ""))
        emit(f"{len(res) - bad}/{len(res)} applied and verified. Undo with: netopt.py --restore")
        return 0 if not bad else 1

    if args.restore:
        source = "v1" if args.v1_only else None
        items = [i for i in pending_restore(journal, state, args.layer) if source is None or i.get("source") == source]
        todo = [i for i in items if App._bucket(i) == "todo"]
        if todo and any(i["kind"] != "ini" for i in todo) and not winapi.is_admin():
            emit("--restore needs administrator rights: run from an elevated terminal.")
            return 2
        for i in todo:
            emit(f"- {i['summary']}: {friendly(i['kind'], i['current'], i['params'], state)} -> {friendly(i['kind'], i['value'], i['params'], state)}")
        if todo and not args.yes and not _cli_ask(f"Restore {len(todo)} original values?"):
            emit("Cancelled.")
            return 1
        out = actions.restore(journal, state, args.layer, source, lambda m: emit(m))
        for r in out["results"]:
            emit(f"{'OK  ' if r['ok'] else 'FAIL'} {r['summary']}" + ("" if r["ok"] else f"  ({r['msg']})"))
        emit(f"Restored {sum(1 for r in out['results'] if r['ok'])}/{len(out['results'])}; "
             f"{out['dropped']} entries were already original; {len(out['missing'])} kept (target not present).")
        return 0 if all(r["ok"] for r in out["results"]) else 1
    return 0


# =========================================================================== entry
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(argv)
    ensure_dirs()
    if args.guardian_run:  # detached Game Mode process (pythonw: no console)
        guardian.run_session(args.mode, args.launch, args.idle, token=args.token)
        return 0
    if args.watch:  # automatic gaming profile watcher (pythonw, started by the logon task)
        return watcher.run_watch()
    if sys.stdout is not None:
        ui.enable_vt()
    if any((args.diagnose, args.plan, args.apply, args.restore, args.status, args.guardian_start, args.guardian_stop, args.guardian_cleanup,
            args.auto, args.calibrate, args.games)):
        try:
            return cli(args)
        except KeyboardInterrupt:
            emit("Interrupted.")
            return 130
    app = App(args, argv)
    try:
        return app.run(start="monitor" if args.monitor else None)
    except KeyboardInterrupt:
        return 0
    except Exception:
        log(traceback.format_exc())
        sys.stdout.write("\033[?25h\033[0m\n")
        traceback.print_exc()
        input("\nNetOptimizer crashed - details above and in logs\\netopt.log. Press ENTER to exit.")
        return 1
    finally:
        if sys.stdout is not None:
            sys.stdout.write("\033[?25h\033[0m")
            sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
