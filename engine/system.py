"""System audit: merges the PowerShell collector with registry, power, WLAN and game data."""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any

from . import games, registry, winapi
from .util import BACKUPS, ENGINE, LOGS, extract_json, log, now, run_ps_file

CLASS_NET = r"HKLM\SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}"
TCPIP_IF = r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"

# Power setting GUIDs (subgroup, setting)
PWR_WIFI = ("19cbb8fa-5279-450e-9fac-8a3d5fedd0c1", "12bbebe6-58d6-4636-95bb-3217ef867c1a")
PWR_ASPM = ("501a4d13-42af-4429-9fd1-a8218c268e20", "ee12f906-d277-404b-b6da-e5fa1a576df5")
PWR_USB = ("2a737441-1930-4402-8d77-b2bebba308a3", "48e6b7a6-50f5-4782-a5d4-53bb8f07e226")

OEM_SERVICES = ["SupportAssistAgent", "Dell SupportAssist Remediation", "DellConnectedServiceDelivery", "DellTechHub", "DiagTrack"]
GAMEMODE_SERVICES = ["DoSvc", "BITS"] + OEM_SERVICES
WATCH_SERVICES = sorted(set(GAMEMODE_SERVICES + ["wuauserv", "WlanSvc", "CloudflareWARP", "RvControlSvc"]))


def nic_class_map() -> dict[str, str]:
    """Interface GUID -> NIC class registry key."""
    out: dict[str, str] = {}
    for sub in registry.subkeys(CLASS_NET):
        if not sub.isdigit():
            continue
        path = CLASS_NET + "\\" + sub
        v = registry.reg_get(path, "NetCfgInstanceId")
        if v.get("exists") and v.get("value"):
            out[winapi.norm_guid(v["value"])] = path
    return out


def _kind(a: dict[str, Any]) -> str:
    if not a.get("physical"):
        return "virtual"
    media = (a.get("media") or "").lower()
    if a.get("ndis_medium") == 9 or "802.11" in media or "wireless" in media:
        return "wifi"
    if a.get("ndis_medium") == 14 or "802.3" in media or "ethernet" in (a.get("description") or "").lower():
        return "ethernet"
    return "other"


def _driver_age_days(date: str | None) -> int | None:
    if not date:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return (_dt.date.today() - _dt.datetime.strptime(date[:10], fmt).date()).days
        except ValueError:
            continue
    return None


def _max_speed_option(a: dict[str, Any]) -> float | None:
    """Highest link speed (Mbps) the adapter's Speed & Duplex setting offers."""
    for p in a.get("advanced", []):
        if p.get("kw") == "*SpeedDuplex":
            best = None
            for d in p.get("valid_display") or []:
                m = re.search(r"([\d.]+)\s*(G|M)bps", d, re.I)
                if m:
                    v = float(m.group(1)) * (1000 if m.group(2).upper() == "G" else 1)
                    best = v if best is None else max(best, v)
            return best
    return None


def _wifi_details(client: winapi.WlanClient, guid: str) -> dict[str, Any]:
    w: dict[str, Any] = {"available": client.ok}
    if not client.ok:
        return w
    conn = client.connection(guid)
    w["connected"] = bool(conn and conn.get("state") == "connected")
    w.update(conn or {})
    w["autoconf"] = client.query_int(guid, winapi.WLAN_AUTOCONF)
    w["background_scan"] = client.query_int(guid, winapi.WLAN_BACKGROUND_SCAN)
    bss = client.bss_list(guid)
    w["bss"] = bss
    if w["connected"]:
        w["rssi"] = client.query_int(guid, winapi.WLAN_RSSI, signed=True)
        cur = next((b for b in bss if b["bssid"] == conn.get("bssid")), None)
        if cur:
            w.update({"band": cur["band"], "channel": cur["channel"], "freq_mhz": cur["freq_mhz"]})
            if w.get("rssi") is None:
                w["rssi"] = cur["rssi"]
        else:
            ch = client.query_int(guid, winapi.WLAN_CHANNEL)
            w["channel"] = ch
            if ch:
                w["band"] = "2.4 GHz" if ch <= 14 else "5 GHz"
    w["profiles"] = client.profiles(guid)
    return w


def run_collector(extra_services: list[str] | None = None, legacy: bool = False, timeout: float = 90) -> dict[str, Any]:
    svcs = sorted(set(WATCH_SERVICES + list(extra_services or [])))
    args = ["-Services", "|".join(svcs)]
    if legacy:
        args.append("-Legacy")
    rc, out, err = run_ps_file(ENGINE / "collect.ps1", args, timeout=timeout)
    data = extract_json(out)
    if not isinstance(data, dict):
        log(f"collector failed rc={rc} err={err.strip()[:500]} out={out.strip()[:300]}")
        return {"ok": False, "error": (err.strip() or out.strip() or f"exit code {rc}")[:400], "adapters": []}
    return data


def legacy_present() -> bool:
    return (BACKUPS / "original_baseline.json").exists() or (LOGS / "guardian_active.json").exists()


def audit(extra_services: list[str] | None = None) -> dict[str, Any]:
    """Full read-only snapshot of everything NetOptimizer looks at."""
    ps = run_collector(extra_services, legacy=legacy_present())
    class_map = nic_class_map()
    adapters: list[dict[str, Any]] = []
    with winapi.WlanClient() as wlan:
        wlan_ifaces = {i["guid"]: i for i in wlan.interfaces()}
        for a in ps.get("adapters", []) or []:
            a["guid"] = winapi.norm_guid(a.get("guid"))
            a["kind"] = _kind(a)
            a["class_key"] = class_map.get(a["guid"])
            a["bus"] = "usb" if str(a.get("pnp_id", "")).upper().startswith("USB\\") else ("pci" if str(a.get("pnp_id", "")).upper().startswith("PCI\\") else "other")
            a["driver_age_days"] = _driver_age_days(a.get("driver_date"))
            a["max_speed_mbps"] = _max_speed_option(a)
            a["link_mbps"] = round(max(a.get("rx_bps") or 0, a.get("tx_bps") or 0) / 1e6, 1)
            a["addresses"] = a.get("addresses") or []
            a["dns"] = a.get("dns") or []
            a["advanced"] = a.get("advanced") or []
            a["bindings"] = a.get("bindings") or {}
            ns = registry.reg_get(f"{TCPIP_IF}\\{a['guid']}", "NameServer")
            a["dns_mode"] = "static" if ns.get("exists") and str(ns.get("value") or "").strip() else "dhcp"
            if a["kind"] == "wifi" and a["guid"] in wlan_ifaces:
                a["wlan"] = _wifi_details(wlan, a["guid"])
            adapters.append(a)

    scheme = winapi.active_power_scheme()
    pstat = winapi.power_status()
    power: dict[str, Any] = {"scheme": scheme, **pstat}
    for name, (sub, setting) in (("wifi", PWR_WIFI), ("aspm", PWR_ASPM), ("usb", PWR_USB)):
        ac, dc = winapi.read_power(scheme, sub, setting) if scheme else (None, None)
        power[f"{name}_ac"], power[f"{name}_dc"] = ac, dc

    state: dict[str, Any] = {
        "time": now(),
        "admin": winapi.is_admin(),
        "collector_ok": bool(ps.get("ok")),
        "collector_error": ps.get("error"),
        "os": ps.get("os", {}),
        "machine": ps.get("machine", {}),
        "adapters": adapters,
        "qos": ps.get("qos") or [],
        "teredo": ps.get("teredo"),
        "offload": ps.get("offload") or {},
        "udp": ps.get("udp") or {},
        "tcp": ps.get("tcp") or {},
        "services": ps.get("services") or {},
        "legacy_firewall_rules": ps.get("legacy_firewall_rules"),
        "errors": ps.get("errors") or [],
        "power": power,
    }
    state["primary"] = pick_primary(adapters)
    cat = games.catalog()
    vpaths = games.valorant_config_paths()
    state["games"] = {
        "running": games.running_games(cat),
        "riot": games.riot_install(),
        "valorant": {
            "installed": games.valorant_installed(),
            "config": vpaths,
            "network_smoothing": games.ini_get(vpaths.get("riot_user_settings"), "EAresIntSettingName::NetworkSmoothing").get("value"),
        },
    }
    return state


def pick_primary(adapters: list[dict[str, Any]]) -> str | None:
    """The adapter Windows actually uses for internet traffic (lowest route+interface metric)."""
    cands = [a for a in adapters if a.get("gateway") and a.get("status") == "Up" and a.get("connected") is not False]
    if not cands:
        cands = [a for a in adapters if a.get("physical") and a.get("status") == "Up"]
    if not cands:
        return None
    cands.sort(key=lambda a: ((a.get("route_metric") or 0) + (a.get("metric") or 0), not a.get("physical")))
    return cands[0]["guid"]


def adapter(state: dict[str, Any], guid: str | None) -> dict[str, Any] | None:
    g = winapi.norm_guid(guid)
    return next((a for a in state.get("adapters", []) if a.get("guid") == g), None)


def primary(state: dict[str, Any]) -> dict[str, Any] | None:
    return adapter(state, state.get("primary"))


def adapters_of(state: dict[str, Any], kinds: tuple[str, ...] = ("wifi", "ethernet")) -> list[dict[str, Any]]:
    return [a for a in state.get("adapters", []) if a.get("kind") in kinds and a.get("status") in ("Up", "Disconnected")]


def label(a: dict[str, Any] | None) -> str:
    if not a:
        return "?"
    kind = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "virtual": "Virtual"}.get(a.get("kind", ""), "Adapter")
    return f"{kind} '{a.get('name')}'"


def ipv4(a: dict[str, Any] | None) -> str | None:
    if not a:
        return None
    for x in a.get("addresses", []):
        ip = x.get("ip") if isinstance(x, dict) else None
        if ip and not ip.startswith("169.254."):
            return ip
    return None
