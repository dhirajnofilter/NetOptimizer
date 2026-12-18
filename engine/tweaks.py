"""Tweak catalog. Each tweak inspects the live system and returns the concrete changes it would make.

Design rules:
  * vendor-agnostic: NIC settings are found by keyword OR display name and set by matching the
    driver's own list of valid values, so Intel / Realtek / Killer / MediaTek / Qualcomm all work;
  * no-ops are never planned (already-optimal settings produce no change);
  * only evidence-based tweaks are in the presets; placebo registry folklore was dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from . import games, probes, registry, system, winapi
from .system import label

LAYERS: list[tuple[str, str]] = [
    ("adapter", "Network adapter"), ("wifi", "Wi-Fi"), ("power", "Power management"), ("ip", "IP & routing"),
    ("dns", "DNS"), ("qos", "Traffic priority (QoS)"), ("stack", "Windows network stack"),
    ("background", "Background traffic"), ("game", "Game settings"), ("legacy", "v1 leftovers"),
]
LAYER_NAMES = dict(LAYERS)
PRESETS = ("recommended", "maximum")

QOS_KEY = r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\QoS"
MMCSS = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
DO_KEY = r"HKLM\SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization"
NDU_KEY = r"HKLM\SYSTEM\CurrentControlSet\Services\Ndu"


@dataclass
class Ctx:
    state: dict[str, Any]
    settings: dict[str, Any]
    catalog: dict[str, Any]
    mtu: dict[str, Any] | None = None
    dns: list[dict[str, Any]] | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class Tweak:
    id: str
    layer: str
    title: str
    why: str
    impact: str  # high | medium | low
    presets: tuple[str, ...] = PRESETS
    caution: str = ""
    needs: tuple[str, ...] = ()  # measurements required: "mtu", "dns"
    admin: bool = True
    plan: Callable[["Tweak", Ctx], list[dict[str, Any]]] | None = None


def change(t: Tweak, key: str, kind: str, params: dict[str, Any], target: dict[str, Any], original: dict[str, Any] | None,
           summary: str, restart: str | None = None, journal: bool = True) -> dict[str, Any]:
    return {"key": key, "kind": kind, "params": params, "target": target, "original": original, "tweak": t.id,
            "layer": t.layer, "summary": summary, "restart_adapter": restart, "journal": journal}


def _reg_change(t: Tweak, path: str, name: str, value: Any, typ: str, summary: str, restart: str | None = None) -> list[dict[str, Any]]:
    cur = registry.reg_get(path, name)
    if cur.get("exists") is None:
        return []
    target = {"exists": True, "value": value, "type": typ}
    if registry.same_value(cur, target):
        return []
    orig = {"exists": cur["exists"], "value": cur["value"], "type": cur["type"]}
    shown = cur["value"] if cur["exists"] else "(not set)"
    return [change(t, registry.key_id(path, name), "reg", {"path": path, "name": name, "type": typ}, target, orig,
                   f"{summary}: {shown} -> {value}", restart=restart)]


# --------------------------------------------------------------------------- NIC helpers
def _find_props(a: dict[str, Any], keywords: tuple[str, ...], name_re: str | None, multi: bool) -> list[dict[str, Any]]:
    props = a.get("advanced", [])
    kws = {k.lower() for k in keywords}
    found = [p for p in props if p.get("kw", "").lower() in kws]
    if name_re and (multi or not found):
        for p in props:
            if p not in found and re.search(name_re, p.get("name") or "", re.I):
                found.append(p)
    return found if multi else found[:1]


def _choose(p: dict[str, Any], patterns: tuple[str, ...], fallback: str | None = None) -> tuple[str, str] | None:
    pairs = list(zip(p.get("valid_values") or [], p.get("valid_display") or []))
    if not pairs:
        return None
    for pat in patterns:
        for v, d in pairs:
            if re.search(pat, d, re.I):
                return str(v), d
    if fallback == "min":
        try:
            v, d = min(pairs, key=lambda x: int(x[0]))
            return str(v), d
        except ValueError:
            return None
    return None


def adv_planner(keywords: tuple[str, ...], name_re: str | None, patterns: tuple[str, ...], kinds: tuple[str, ...] = ("wifi", "ethernet"),
                fallback: str | None = None, multi: bool = False) -> Callable[[Tweak, Ctx], list[dict[str, Any]]]:
    def plan(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
        out = []
        for a in system.adapters_of(ctx.state, kinds):
            for p in _find_props(a, keywords, name_re, multi):
                pick = _choose(p, patterns, fallback)
                if not pick or str(p.get("value")) == pick[0]:
                    continue
                out.append(change(
                    t, f"nicadv|{a['guid']}|{p['kw'].lower()}", "nicadv",
                    {"guid": a["guid"], "adapter": a["name"], "keyword": p["kw"], "label": p.get("name")},
                    {"value": pick[0]}, {"value": str(p.get("value"))},
                    f"{label(a)}: {p.get('name')}: {p.get('display')} -> {pick[1]}", restart=a["guid"]))
        return out
    return plan


# --------------------------------------------------------------------------- planners
def p_nic_power(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for a in system.adapters_of(ctx.state):
        if a.get("class_key"):
            out += _reg_change(t, a["class_key"], "PnPCapabilities", 24, "DWORD",
                               f"{label(a)}: power-off by Windows (PnPCapabilities)", restart=a["guid"])
    return out


def p_band(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for a in system.adapters_of(ctx.state, ("wifi",)):
        band = (a.get("wlan") or {}).get("band")
        pats = (r"6\s*g", r"5\s*g") if band == "6 GHz" else (r"5\s*g",)
        props = _find_props(a, ("RoamingPreferredBandType", "PreferredBand", "BandPreference"), r"prefer\w*\s*band|band\s*prefer", False)
        for p in props:
            pick = _choose(p, pats)
            if pick and str(p.get("value")) != pick[0]:
                out.append(change(t, f"nicadv|{a['guid']}|{p['kw'].lower()}", "nicadv",
                                  {"guid": a["guid"], "adapter": a["name"], "keyword": p["kw"], "label": p.get("name")},
                                  {"value": pick[0]}, {"value": str(p.get("value"))},
                                  f"{label(a)}: {p.get('name')}: {p.get('display')} -> {pick[1]}", restart=a["guid"]))
    return out


def p_speed_duplex(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for a in system.adapters_of(ctx.state, ("ethernet",)):
        p = next((x for x in a.get("advanced", []) if x.get("kw") == "*SpeedDuplex"), None)
        if not p:
            continue
        pick = _choose(p, (r"auto",))
        if not pick or str(p.get("value")) == pick[0]:
            continue
        m = re.search(r"([\d.]+)\s*(G|M)bps", p.get("display") or "", re.I)
        forced = float(m.group(1)) * (1000 if m.group(2).upper() == "G" else 1) if m else None
        if forced is not None and a.get("max_speed_mbps") and forced >= a["max_speed_mbps"]:
            continue  # forced to the maximum anyway - leave it
        out.append(change(t, f"nicadv|{a['guid']}|*speedduplex", "nicadv",
                          {"guid": a["guid"], "adapter": a["name"], "keyword": "*SpeedDuplex", "label": p.get("name")},
                          {"value": pick[0]}, {"value": str(p.get("value"))},
                          f"{label(a)}: Speed & Duplex: {p.get('display')} -> {pick[1]}", restart=a["guid"]))
    return out


def p_2g_fallback(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    re_24 = re.compile(r"(^|[\W_])(2\.?4|2g)(\s*ghz)?($|[\W_])", re.I)
    re_fast = re.compile(r"(^|[\W_])(5|5g|6g|5ghz|6ghz)($|[\W_])", re.I)
    for a in system.adapters_of(ctx.state, ("wifi",)):
        w = a.get("wlan") or {}
        bands: dict[str, set[str]] = {}
        for b in w.get("bss", []):
            bands.setdefault(b["ssid"], set()).add(b["band"])

        def only_24(ssid: str) -> bool:
            if ssid in bands:
                return bands[ssid] == {"2.4 GHz"}
            return bool(re_24.search(ssid)) and not re_fast.search(ssid)

        def fast(ssid: str) -> bool:
            if ssid in bands:
                return bool(bands[ssid] & {"5 GHz", "6 GHz"})
            return bool(re_fast.search(ssid))

        profiles = w.get("profiles", [])
        fast_auto = {p["ssid"] for p in profiles if p.get("mode") == "auto" and fast(p["ssid"])}
        for p in profiles:
            if p["name"] in seen or p.get("mode") != "auto" or not only_24(p["ssid"]):
                continue
            # Only when a faster sibling exists (same name stem, e.g. Home_2G vs Home_5G) or is visible now.
            stem = re_24.sub("", p["ssid"]).strip(" _-").lower()
            sibling = any(re_fast.sub("", s).strip(" _-").lower() == stem for s in fast_auto) or \
                      (w.get("connected") and w.get("band") in ("5 GHz", "6 GHz") and w.get("ssid") != p["ssid"])
            if not sibling:
                continue
            seen.add(p["name"])
            out.append(change(t, f"wlanprofile|{p['name']}", "wlanprofile", {"profile": p["name"], "ssid": p["ssid"]},
                              {"mode": "manual"}, {"mode": "auto"},
                              f"Wi-Fi profile '{p['name']}' (2.4 GHz): connect automatically -> manually"))
    return out


def power_planner(sub: str, setting: str, target: int, name: str, when: Callable[[Ctx], bool] | None = None) -> Callable[[Tweak, Ctx], list[dict[str, Any]]]:
    def plan(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
        pw = ctx.state.get("power", {})
        scheme = pw.get("scheme")
        if not scheme or (when and not when(ctx)):
            return []
        out = []
        ac, dc = winapi.read_power(scheme, sub, setting)
        from .executor import POWER_LABELS
        labels = POWER_LABELS.get(setting, {})
        for mode, cur in (("ac", ac), ("dc", dc)):
            if cur is None or cur == target or (mode == "dc" and pw.get("has_battery") is False):
                continue
            out.append(change(t, f"power|{scheme}|{sub}|{setting}|{mode}", "power",
                              {"scheme": scheme, "sub": sub, "setting": setting, "mode": mode, "label": name},
                              {"value": target}, {"value": cur},
                              f"Power plan ({'plugged in' if mode == 'ac' else 'on battery'}): {name}: {labels.get(cur, cur)} -> {labels.get(target, target)}"))
        return out
    return plan


def _has_wifi(ctx: Ctx) -> bool:
    return bool(system.adapters_of(ctx.state, ("wifi",)))


def _usb_adapter(ctx: Ctx) -> bool:
    return any(a.get("bus") == "usb" for a in system.adapters_of(ctx.state))


def p_mtu(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    a, m = system.primary(ctx.state), ctx.mtu
    if not a or not m or not m.get("path_mtu") or a.get("mtu") is None:
        return []
    target, local = int(m["path_mtu"]), int(a["mtu"])
    if m.get("capped_by_local") or target >= local or target < 1280:
        return []
    why = "black hole: oversized packets vanish" if m.get("pmtud_blackhole") else "avoids fragmentation"
    return [change(t, f"mtu|{a['guid']}", "mtu", {"guid": a["guid"], "adapter": a["name"]}, {"value": target}, {"value": local},
                   f"{label(a)}: IPv4 MTU {local} -> {target} (measured path MTU, {why})")]


def p_vpn_metric(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    prim = system.primary(ctx.state)
    if not prim or prim.get("metric") is None:
        return []
    out = []
    for a in ctx.state.get("adapters", []):
        if a.get("kind") != "virtual" or a.get("status") != "Up" or a.get("metric") is None or a["guid"] == prim["guid"]:
            continue
        eff_prim = (prim.get("route_metric") or 0) + prim["metric"]
        is_full_tunnel = a.get("gateway") and (a.get("route_metric") or 0) + a["metric"] < eff_prim
        if is_full_tunnel or a["metric"] > prim["metric"]:
            continue  # never hijack an intentional full-tunnel VPN; already lower priority
        out.append(change(t, f"metric|{a['guid']}", "metric", {"guid": a["guid"], "adapter": a["name"]},
                          {"auto": False, "value": 500}, {"auto": bool(a.get("auto_metric")), "value": a["metric"]},
                          f"Virtual adapter '{a['name']}': interface priority {a['metric']} -> 500 (below {prim['name']})"))
    return out


def p_teredo(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    cur = (ctx.state.get("teredo") or "").lower()
    if not cur or cur == "disabled":
        return []
    return [change(t, "teredo", "teredo", {}, {"type": "disabled"}, {"type": cur}, f"Teredo IPv6 tunnel: {cur} -> disabled")]


def p_dns(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    a, bench = system.primary(ctx.state), ctx.dns
    if not a or not bench:
        return []
    pick = probes.pick_dns(bench)
    if not pick:
        return []
    by = {r["server"]: r for r in bench}
    cur = list(a.get("dns") or [])
    best = by.get(pick[0])
    cur_r = by.get(cur[0]) if cur else None
    if cur[:2] == list(pick):
        return []
    if cur_r and cur_r["healthy"] and cur_r["median_ms"] is not None and best and best["median_ms"] is not None \
            and cur_r["median_ms"] <= best["median_ms"] + 8:
        return []  # current resolver is already fast and reliable
    cur_txt = ", ".join(cur) or "none"
    cur_ms = f" ({cur_r['median_ms']} ms)" if cur_r and cur_r["median_ms"] is not None else (" (failing)" if cur_r else "")
    return [change(t, f"dns|{a['guid']}", "dns", {"guid": a["guid"], "adapter": a["name"]},
                   {"mode": "static", "servers": list(pick)}, {"mode": a.get("dns_mode", "dhcp"), "servers": cur},
                   f"{label(a)}: DNS {cur_txt}{cur_ms} -> {pick[0]}, {pick[1]} ({best['median_ms']} ms)")]


def p_qos(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    existing = {q["name"].lower(): q for q in ctx.state.get("qos", [])}
    ids = None if ctx.settings.get("qos_all_games", True) else [ctx.settings.get("game")]
    for gid, g in ctx.catalog.get("games", {}).items():
        if ids and gid not in ids:
            continue
        for exe in g.get("processes", []):
            name = f"NetOpt_{exe}"
            q = existing.get(name.lower())
            if q and q.get("dscp") == 46 and str(q.get("profile")).lower() == "all" and str(q.get("app")).lower() == exe.lower():
                continue
            orig = {"exists": True, "app": q["app"], "proto": q["proto"], "dscp": q["dscp"], "profile": q["profile"]} if q else {"exists": False}
            out.append(change(t, f"qos|{name.lower()}", "qos", {"name": name},
                              {"exists": True, "app": exe, "proto": "Both", "dscp": 46, "profile": "All"}, orig,
                              f"DSCP 46 priority tag for {g.get('name', gid)} ({exe})"))
    out += _reg_change(t, QOS_KEY, "Do not use NLA", "1", "SZ", "Apply QoS tags on home networks (Do not use NLA)")
    for q in existing.values():
        if q["name"].lower().startswith("valorantopt_"):
            out.append(change(t, f"qos|{q['name'].lower()}", "qos", {"name": q["name"]}, {"exists": False},
                              {"exists": True, "app": q["app"], "proto": q["proto"], "dscp": q["dscp"], "profile": q["profile"]},
                              f"Remove v1 QoS policy '{q['name']}' (replaced by NetOpt_ policies)", journal=False))
    return out


def p_offload(setting: str, target: str, text: str) -> Callable[[Tweak, Ctx], list[dict[str, Any]]]:
    def plan(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
        cur = ctx.state.get("offload", {}).get(setting)
        if not cur or cur.lower() == target.lower():
            return []
        return [change(t, f"offload|{setting.lower()}", "offload", {"setting": setting}, {"value": target}, {"value": cur}, f"{text}: {cur} -> {target}")]
    return plan


def p_udp(param: str, text: str) -> Callable[[Tweak, Ctx], list[dict[str, Any]]]:
    def plan(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
        cur = ctx.state.get("udp", {}).get(param)
        if cur != "enabled":
            return []
        return [change(t, f"udp|{param}", "udp", {"param": param}, {"value": "disabled"}, {"value": cur}, f"{text}: enabled -> disabled")]
    return plan


def p_tcp(setting: str, bad: Callable[[str], bool], target: str, text: str) -> Callable[[Tweak, Ctx], list[dict[str, Any]]]:
    def plan(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
        cur = (ctx.state.get("tcp") or {}).get(setting)
        if not cur or not bad(str(cur).lower()):
            return []
        shown = target.upper() if setting == "congestion" else target.capitalize()
        return [change(t, f"tcp|{setting}", "tcp", {"setting": setting}, {"value": target}, {"value": str(cur).lower()},
                       f"{text}: {cur} -> {shown}")]
    return plan


def p_pacer(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for a in system.adapters_of(ctx.state):
        b = a.get("bindings") or {}
        if "ms_pacer" in b and not b["ms_pacer"]:
            out.append(change(t, f"binding|{a['guid']}|ms_pacer", "binding",
                              {"guid": a["guid"], "adapter": a["name"], "component": "ms_pacer"}, {"enabled": True}, {"enabled": False},
                              f"{label(a)}: QoS Packet Scheduler: disabled -> enabled"))
    return out


def p_tcp_ack(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    a = system.primary(ctx.state)
    if not a or a.get("kind") == "virtual":
        return []
    path = f"{system.TCPIP_IF}\\{a['guid']}"
    return (_reg_change(t, path, "TcpAckFrequency", 1, "DWORD", f"{label(a)}: TcpAckFrequency")
            + _reg_change(t, path, "TCPNoDelay", 1, "DWORD", f"{label(a)}: TCPNoDelay"))


def p_services(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    out = []
    for name in system.OEM_SERVICES:
        s = ctx.state.get("services", {}).get(name)
        if not s or (s["start_type"] in ("Manual", "Disabled") and s["status"] != "Running"):
            continue
        out.append(change(t, f"service|{name.lower()}", "service", {"name": name},
                          {"start_type": "Manual" if s["start_type"] != "Disabled" else "Disabled", "running": False},
                          {"start_type": s["start_type"], "running": s["status"] == "Running"},
                          f"Service '{s.get('display') or name}': {s['start_type']}/{s['status']} -> Manual/Stopped"))
    return out


def p_valorant(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    vp = ctx.state.get("games", {}).get("valorant", {}).get("config", {})
    path = vp.get("riot_user_settings")
    if not path:
        return []
    if "valorant" in ctx.state.get("games", {}).get("running", []):
        ctx.notes.append("VALORANT is running - close it to change its network settings (it overwrites its config on exit).")
        return []
    smoothing = str(int(ctx.settings.get("valorant_smoothing", 0)))
    wanted = [
        ("EAresIntSettingName::NetworkSmoothing", smoothing, f"Network Buffering = {'Minimum' if smoothing == '0' else 'Moderate'}"),
        ("EAresIntSettingName::PlayerPerfShowPacketLossPercentage", "3", "show packet-loss % stat"),
        ("EAresIntSettingName::PlayerPerfShowPacketsLostTotal", "1", "show packets-lost stat"),
        ("EAresIntSettingName::PlayerPerfShowIncomingPacketLossPercentage", "2", "show incoming-loss graph"),
    ]
    out = []
    for key, val, text in wanted:
        cur = games.ini_get(path, key)
        if cur.get("exists") is None or (cur.get("exists") and cur.get("value") == val):
            continue
        out.append(change(t, f"ini|{path.lower()}|{key.lower()}", "ini", {"path": path, "key": key}, {"exists": True, "value": val},
                          {"exists": bool(cur["exists"]), "value": cur.get("value")}, f"VALORANT: {text} ({cur.get('value') or 'unset'} -> {val})"))
    return out


def p_valorant_fs(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    vp = ctx.state.get("games", {}).get("valorant", {}).get("config", {})
    path = vp.get("game_user_settings")
    if not path or "valorant" in ctx.state.get("games", {}).get("running", []):
        return []
    out = []
    for key in ("FullscreenMode", "PreferredFullscreenMode"):
        cur = games.ini_get(path, key)
        if cur.get("exists") and cur.get("value") != "0":
            out.append(change(t, f"ini|{path.lower()}|{key.lower()}", "ini", {"path": path, "key": key}, {"exists": True, "value": "0"},
                              {"exists": True, "value": cur.get("value")}, f"VALORANT: {key} {cur.get('value')} -> 0 (exclusive fullscreen)"))
    return out


def p_legacy_fw(t: Tweak, ctx: Ctx) -> list[dict[str, Any]]:
    n = ctx.state.get("legacy_firewall_rules")
    if not n:
        return []
    return [change(t, "firewall|valorantopt", "firewall_cleanup", {"pattern": "ValorantOpt_*"}, {"count": 0}, {"count": n},
                   f"Remove {n} unnecessary v1 firewall 'allow' rules (outbound game traffic is already allowed)", journal=False)]


# --------------------------------------------------------------------------- catalog
OFF = r"disable|^off$"
TWEAKS: list[Tweak] = [
    Tweak("nic_power", "adapter", "Stop Windows powering down the network adapter",
          "Windows may put the NIC to sleep to save power; waking it costs latency spikes and drops.", "high", plan=p_nic_power,
          caution="Adapter restarts briefly."),
    Tweak("nic_speed", "adapter", "Ethernet: restore full link speed (Auto-negotiation)",
          "The driver is forced to a lower speed than the port supports - this caps bandwidth and moves "
          "bufferbloat into your PC's link.", "high", plan=p_speed_duplex,
          caution="If you forced 100 Mbps on purpose because a damaged cable drops at 1 Gbps, replace the cable instead."),
    Tweak("nic_coalescing", "adapter", "Disable NIC packet coalescing",
          "Coalescing batches incoming packets to save power, delaying game packets.", "medium",
          plan=adv_planner(("*PacketCoalescing",), r"packet coalescing", (OFF,))),
    Tweak("nic_eee", "adapter", "Ethernet: disable Energy-Efficient / Green Ethernet modes",
          "EEE and 'Green/Lite' modes put the link to sleep between packets, adding micro-stalls.", "medium",
          plan=adv_planner(("*EEE", "EEELinkAdvertisement", "EnableGreenEthernet", "AdvancedEEE", "GigaLite", "PowerSavingMode",
                            "ReduceSpeedOnPowerDown", "ULPMode", "AutoDisableGigabit", "EnableSavePowerNow"),
                           r"energy.?efficient|green ethernet|\bEEE\b|giga(bit)? ?lite|power saving mode|reduce speed on power down|"
                           r"ultra low power|auto disable gigabit|save power now|system idle power saver", (OFF,), ("ethernet",), multi=True)),
    Tweak("nic_roaming", "wifi", "Wi-Fi: lowest roaming aggressiveness",
          "High roaming aggressiveness makes the card scan for other access points mid-game (burst loss).", "high",
          plan=adv_planner(("RoamAggressiveness", "RoamingAggressiveness", "*RoamAggressiveness"), r"roam\w*\s*(aggress|sensitiv)",
                           (r"lowest", r"^\s*1\.", r"\blow\b", r"disable"), ("wifi",), fallback="min"),
          caution="On large mesh networks you may stay on a farther access point a little longer."),
    Tweak("nic_band", "wifi", "Wi-Fi: prefer 5 GHz / 6 GHz", "Avoids the crowded, slower, higher-latency 2.4 GHz band.", "high", plan=p_band),
    Tweak("nic_mimo_ps", "wifi", "Wi-Fi: disable MIMO power save (No SMPS)",
          "SMPS shuts radio chains down between packets; waking them adds latency.", "medium",
          plan=adv_planner(("MIMOPowerSaveMode",), r"mimo power sav", (r"no\s*smps",), ("wifi",))),
    Tweak("nic_uapsd", "wifi", "Wi-Fi: disable U-APSD power save", "U-APSD lets the radio doze and buffer downlink packets.", "low",
          plan=adv_planner(("uAPSDSupport",), r"u-?apsd", (OFF,), ("wifi",))),
    Tweak("nic_throughput_booster", "wifi", "Wi-Fi: disable Throughput Booster",
          "Burst-mode transmission hogs airtime in long bursts which increases jitter.", "low",
          plan=adv_planner(("ThroughputBoosterEnabled",), r"throughput booster", (OFF,), ("wifi",)), presets=("maximum",)),
    Tweak("nic_chload", "wifi", "Wi-Fi: disable channel-load AP selection",
          "Extra passive scanning to rate access points by load.", "low",
          plan=adv_planner(("EnableChLoad4ApSelection",), r"channel.?load", (OFF,), ("wifi",)), presets=("maximum",)),
    Tweak("nic_intmod", "adapter", "Disable interrupt moderation",
          "Moderation delays interrupts to batch packets (lower CPU, higher latency).", "low",
          plan=adv_planner(("*InterruptModeration",), r"interrupt moderation", (OFF,)), presets=("maximum",),
          caution="Slightly higher CPU use at high download speeds."),
    Tweak("wifi_2g_fallback", "wifi", "Stop auto-falling back to a 2.4 GHz network",
          "If the 5 GHz network blips, Windows silently reconnects to the slow 2.4 GHz twin and stays there.", "high",
          plan=p_2g_fallback, caution="You can still connect to those networks manually."),
    Tweak("power_wifi", "power", "Wireless adapter power saving: Maximum Performance",
          "Wi-Fi power-save mode buffers packets at the router while the radio sleeps.", "high",
          plan=power_planner(*system.PWR_WIFI, target=0, name="Wireless adapter", when=_has_wifi)),
    Tweak("power_aspm", "power", "PCI Express link power management: Off",
          "ASPM sleeps the PCIe link to the network card between packets.", "medium",
          plan=power_planner(*system.PWR_ASPM, target=0, name="PCIe link state"), caution="Slightly lower battery life."),
    Tweak("power_usb", "power", "USB selective suspend: Disabled",
          "Lets Windows suspend USB network adapters/dongles.", "medium",
          plan=power_planner(*system.PWR_USB, target=0, name="USB selective suspend", when=_usb_adapter)),
    Tweak("ip_mtu", "ip", "Match MTU to the measured path MTU",
          "If your ISP's path can't carry 1500-byte packets, oversized packets get fragmented or silently dropped.", "medium",
          plan=p_mtu, needs=("mtu",)),
    Tweak("ip_vpn_metric", "ip", "Keep virtual/VPN adapters below the real one",
          "LAN-style VPN adapters (Radmin, ZeroTier, Hamachi...) with a higher priority can capture DNS lookups and broadcasts.", "low",
          plan=p_vpn_metric),
    Tweak("ip_teredo", "ip", "Disable Teredo IPv6 tunnel", "Unneeded tunnel interface; occasionally hijacks IPv6 preference.", "low",
          plan=p_teredo, presets=("maximum",), caution="Some Xbox/peer-to-peer features use Teredo."),
    Tweak("dns_fastest", "dns", "Use the fastest reliable DNS resolvers",
          "Faster lookups for matchmaking/logins and no dependency on a slow or hijacking ISP resolver.", "medium",
          plan=p_dns, needs=("dns",), caution="Static DNS can break hotel/college Wi-Fi login pages - Restore Center reverts it."),
    Tweak("qos_dscp", "qos", "Tag game traffic as high priority (DSCP 46)",
          "Marks game packets 'Expedited Forwarding'. QoS-aware routers can send them first; most ISPs ignore the mark "
          "(measured: no effect on its own on a typical home line). Harmless. Upload lag is fixed by Game Mode's upload shaper.",
          "low", plan=p_qos),
    Tweak("qos_throttling", "qos", "Disable multimedia network throttling",
          "Windows throttles network processing while audio/video plays (e.g. Discord open).", "low",
          plan=lambda t, c: _reg_change(t, MMCSS, "NetworkThrottlingIndex", 0xFFFFFFFF, "DWORD", "NetworkThrottlingIndex"),
          presets=("maximum",)),
    Tweak("stack_bbr2", "stack", "Repair TCP congestion control (BBR2 -> CUBIC)",
          "BBR2 - set by some 'optimizer' tools - is broken on current Windows 11 builds: measured, connections inside the PC "
          "fell from ~5,000 MB/s to 20 MB/s, which slows or breaks launchers that talk to themselves over localhost "
          "(Riot Client, Steam, Discord). It also did not reduce upload lag in tests.", "high",
          plan=p_tcp("congestion", lambda v: v == "bbr2", "cubic", "TCP congestion control (Internet)")),
    Tweak("stack_autotuning", "stack", "Repair TCP receive-window auto-tuning",
          "Auto-tuning set to disabled/restricted (an old 'gaming tweak') caps download speed; in tests it did not lower latency.",
          "medium", plan=p_tcp("autotuning", lambda v: v != "normal", "normal", "TCP auto-tuning level")),
    Tweak("stack_rss", "stack", "Re-enable receive-side scaling (RSS)",
          "Spreads network processing over CPU cores; with RSS off every packet waits for one busy core.", "low",
          plan=p_offload("ReceiveSideScaling", "Enabled", "Receive-side scaling")),
    Tweak("stack_pacer", "stack", "Re-enable the QoS Packet Scheduler",
          "Game Mode's upload shaper and all QoS policies depend on it; some 'optimizer' tools unbind it.", "medium",
          plan=p_pacer),
    Tweak("stack_pcf", "stack", "Disable Windows packet coalescing filter",
          "Lets the NIC hold broadcast/multicast packets; disabling removes a receive delay path.", "low",
          plan=p_offload("PacketCoalescingFilter", "Disabled", "Packet coalescing filter")),
    Tweak("stack_uro", "stack", "Disable UDP receive coalescing (URO)",
          "Windows 11 merges incoming UDP packets; games want each packet delivered immediately.", "medium",
          plan=p_udp("uro", "UDP receive offload")),
    Tweak("stack_uso", "stack", "Disable UDP send offload (USO)", "Batches outgoing UDP segments; minor benefit for games.", "low",
          plan=p_udp("uso", "UDP send offload"), presets=("maximum",)),
    Tweak("stack_tcp_ack", "stack", "Immediate TCP ACKs (TCP-based games/MMOs)",
          "Disables delayed ACK on the main adapter. Only affects TCP games; UDP shooters are unaffected.", "low",
          plan=p_tcp_ack, presets=("maximum",)),
    Tweak("bg_delivery_opt", "background", "Stop Windows Update peer-to-peer uploading",
          "Delivery Optimization can upload updates to other PCs, saturating your upload (bufferbloat).", "medium",
          plan=lambda t, c: _reg_change(t, DO_KEY, "DODownloadMode", 0, "DWORD", "Delivery Optimization mode")),
    Tweak("bg_services", "background", "Set OEM/telemetry services to manual start",
          "Vendor assistants and telemetry wake up to download/upload in the background.", "low",
          plan=p_services, presets=("maximum",)),
    Tweak("bg_ndu", "background", "Disable the Network Data Usage monitor driver",
          "Per-app traffic accounting driver (Ndu) adds overhead on every packet.", "low",
          plan=lambda t, c: (_reg_change(t, NDU_KEY, "Start", 4, "DWORD", "Ndu driver start")
                             if registry.reg_get(NDU_KEY, "Start").get("exists") else []),
          presets=("maximum",), caution="Settings > Data usage will stop counting. Takes effect after reboot."),
    Tweak("game_valorant", "game", "VALORANT: minimum network buffering + packet-loss stats",
          "Minimum buffering = lowest delay; the on-screen stats show if loss is still happening.", "medium",
          plan=p_valorant, admin=False),
    Tweak("game_valorant_fs", "game", "VALORANT: exclusive fullscreen", "Lowest input latency (not a network setting).", "low",
          plan=p_valorant_fs, presets=(), admin=False),
    Tweak("legacy_firewall", "legacy", "Remove v1 firewall rules", "v1 added 'allow' rules that had no effect.", "low",
          plan=p_legacy_fw),
]
BY_ID = {t.id: t for t in TWEAKS}


def plan_all(ctx: Ctx, ids: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for t in TWEAKS:
        if ids is not None and t.id not in ids:
            continue
        if ("mtu" in t.needs and ctx.mtu is None) or ("dns" in t.needs and ctx.dns is None):
            continue
        try:
            ch = t.plan(t, ctx) if t.plan else []
        except Exception as exc:  # a broken planner must never block the others
            ctx.notes.append(f"{t.title}: could not evaluate ({exc})")
            ch = []
        if ch:
            out[t.id] = ch
    return out


def preset_ids(preset: str) -> list[str]:
    return [t.id for t in TWEAKS if preset in t.presets]
