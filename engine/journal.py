"""Change journal: the ORIGINAL value of everything NetOptimizer has ever changed.

Rules:
  * an original is recorded only the first time a key is touched, so re-applying never
    overwrites the true original;
  * restoring a key removes it from the journal;
  * every apply/restore archives a copy of the journal under backups/.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import executor, games, registry, system, winapi
from .util import BACKUPS, STATE, log, now, read_json, stamp, write_json

JOURNAL = STATE / "journal.json"


class Journal:
    def __init__(self, path: Path = JOURNAL) -> None:
        self.path = path
        data = read_json(path, None)
        if not isinstance(data, dict) or "entries" not in data:
            data = {"version": 2, "created": now(), "meta": {}, "entries": {}}
        self.data = data

    @property
    def entries(self) -> dict[str, dict[str, Any]]:
        return self.data["entries"]

    @property
    def meta(self) -> dict[str, Any]:
        return self.data.setdefault("meta", {})

    def has(self, key: str) -> bool:
        return key in self.entries

    def record(self, change: dict[str, Any], source: str = "v2") -> bool:
        """Remember the original for a change. Returns True if a new entry was created."""
        key = change["key"]
        if key in self.entries:
            return False
        self.entries[key] = {
            "kind": change["kind"], "layer": change.get("layer", "other"), "tweak": change.get("tweak"),
            "params": change["params"], "original": change["original"], "summary": change.get("summary", ""),
            "source": source, "recorded": now(),
        }
        return True

    def remove(self, key: str) -> None:
        self.entries.pop(key, None)

    def by_layer(self) -> dict[str, list[tuple[str, dict[str, Any]]]]:
        out: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for k, e in self.entries.items():
            out.setdefault(e.get("layer", "other"), []).append((k, e))
        return out

    def save(self) -> None:
        self.data["updated"] = now()
        write_json(self.path, self.data)

    def archive(self, reason: str) -> Path | None:
        if not self.path.exists():
            return None
        dst = BACKUPS / "journal" / f"journal_{stamp()}_{reason}.json"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.path, dst)
        return dst


def pending_restore(journal: Journal, state: dict[str, Any], layers: list[str] | None = None) -> list[dict[str, Any]]:
    """Journal entries whose live value differs from the original (i.e. restore would do something)."""
    out = []
    for key, e in journal.entries.items():
        if layers and e.get("layer") not in layers:
            continue
        cur = executor.current(e["kind"], e["params"], state)
        out.append({
            "key": key, "kind": e["kind"], "layer": e.get("layer"), "params": e["params"], "value": e["original"],
            "summary": e.get("summary", key), "current": cur, "source": e.get("source"),
            "needed": not executor.same(e["kind"], cur, e["original"]),
        })
    return out


# --------------------------------------------------------------------------- v1 migration
_V1_SERVICES = ["SupportAssistAgent", "Dell SupportAssist Remediation", "DellConnectedServiceDelivery", "DoSvc", "CloudflareWARP"]
_V1_NIC_KWS = ["RoamAggressiveness", "RoamingPreferredBandType", "*PacketCoalescing", "ThroughputBoosterEnabled", "EnableChLoad4ApSelection"]
_V1_VAL_KEYS = [
    "EAresIntSettingName::NetworkSmoothing", "EAresIntSettingName::PlayerPerfShowPacketLossPercentage",
    "EAresIntSettingName::PlayerPerfShowPacketsLostTotal", "EAresIntSettingName::PlayerPerfShowIncomingPacketLossPercentage",
]
_V1_PL_KEYS = ["OocOn", "SetTimerResolutionAtStartup", "GamingModeEnabled", "GamingChangePowerPlan", "AutomaticGamingModeProcessPaths", "DefaultPriorities"]
MMCSS = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
TCPIP = r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"


def _bak_ini_values(path: Path, keys: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return out
    for k in keys:
        out[k] = games.ini_get(path, k)
    return out


def migrate_v1(journal: Journal, state: dict[str, Any]) -> int:
    """Seed the journal with the pre-v1 originals so 'Restore' also undoes v1's changes.

    Only entries whose live value still differs from the v1 baseline are added.
    """
    if journal.meta.get("v1_migrated"):
        return 0
    base = read_json(BACKUPS / "original_baseline.json")
    journal.meta["v1_migrated"] = True
    if not isinstance(base, dict) or not base.get("original_backup"):
        journal.save()
        return 0
    folder = Path(base["original_backup"])
    if not folder.exists():
        folder = BACKUPS / folder.name
    snap = read_json(folder / "snapshot.json")
    if not isinstance(snap, dict):
        journal.save()
        return 0

    regs: dict[str, dict[str, dict[str, Any]]] = {}
    for f in folder.glob("*.reg"):
        try:
            regs.update(registry.parse_reg_file(f))
        except OSError:
            continue

    seeds: list[dict[str, Any]] = []

    def seed(key: str, kind: str, layer: str, params: dict[str, Any], original: dict[str, Any] | None, summary: str) -> None:
        if original is None:
            return
        seeds.append({"key": key, "kind": kind, "layer": layer, "tweak": "v1", "params": params, "original": original, "summary": summary})

    def seed_reg(path: str, name: str, layer: str, fallback: Any = "__none__") -> None:
        orig = registry.reg_lookup(regs, path, name)
        if orig is None and fallback != "__none__":
            orig = {"exists": fallback is not None, "value": fallback, "type": "DWORD" if isinstance(fallback, int) else "SZ"}
        if orig is not None:
            seed(registry.key_id(path, name), "reg", layer, {"path": path, "name": name, "type": orig.get("type") or "DWORD"},
                 {"exists": bool(orig.get("exists")), "value": orig.get("value"), "type": orig.get("type")}, f"{path.split(chr(92))[-1]}\\{name}")

    wifi = snap.get("wifi") or {}
    wguid = winapi.norm_guid(wifi.get("guid"))
    class_key = registry.canon(wifi["class_key"]) if wifi.get("class_key") else None

    # NIC advanced properties (Wi-Fi)
    adv = wifi.get("advanced") or {}
    for kw in _V1_NIC_KWS:
        if kw in adv:
            seed(f"nicadv|{wguid}|{kw.lower()}", "nicadv", "adapter", {"guid": wguid, "adapter": wifi.get("name"), "keyword": kw, "label": adv[kw].get("DisplayName", kw)},
                 {"value": str(adv[kw].get("RegistryValue"))}, f"Wi-Fi: {adv[kw].get('DisplayName', kw)}")
    if class_key:
        seed_reg(class_key, "PnPCapabilities", "adapter", fallback=None)
        for n in ("*WdiRscIPv4", "*WdiRscIPv6", "SkipOverDtimEnable", "LprxEnable"):
            seed_reg(class_key, n, "legacy")
        for c in ("ms_lltdio", "ms_rspndr", "ms_lldp"):
            if c in (wifi.get("bindings") or {}):
                seed(f"binding|{wguid}|{c}", "binding", "legacy", {"guid": wguid, "component": c}, {"enabled": bool(wifi["bindings"][c])}, f"Wi-Fi binding {c}")
    if wifi.get("mtu"):
        seed(f"mtu|{wguid}", "mtu", "ip", {"guid": wguid, "adapter": wifi.get("name")}, {"value": int(wifi["mtu"])}, "Wi-Fi IPv4 MTU")
    if wifi.get("interface_metric") is not None:
        seed(f"metric|{wguid}", "metric", "ip", {"guid": wguid, "adapter": wifi.get("name")}, {"auto": True, "value": int(wifi["interface_metric"])}, "Wi-Fi interface metric")
    ns = registry.reg_lookup(regs, f"{TCPIP}\\Interfaces\\{wguid}", "NameServer")
    if ns is not None or wifi.get("dns_servers"):
        static = bool(ns and ns.get("exists") and str(ns.get("value") or "").strip())
        servers = [s for s in str(ns.get("value") or "").replace(",", " ").split()] if static else list(wifi.get("dns_servers") or [])
        seed(f"dns|{wguid}", "dns", "dns", {"guid": wguid, "adapter": wifi.get("name")}, {"mode": "static" if static else "dhcp", "servers": servers}, "Wi-Fi DNS servers")
    for v in (snap.get("routing_and_tunnels") or {}).get("vpn_interfaces") or []:
        a = next((x for x in state.get("adapters", []) if x.get("name") == v.get("Alias")), None)
        if a:
            seed(f"metric|{a['guid']}", "metric", "ip", {"guid": a["guid"], "adapter": a["name"]}, {"auto": False, "value": int(v.get("Metric", 0))}, f"{a['name']} interface metric")
    teredo = (snap.get("routing_and_tunnels") or {}).get("teredo_type")
    if teredo:
        seed("teredo", "teredo", "ip", {}, {"type": str(teredo).lower()}, "Teredo tunnelling")
    if "connect automatically" in str(wifi.get("sanju_2g_connection_mode", "")).lower():
        seed("wlanprofile|sanju_2G", "wlanprofile", "wifi", {"profile": "sanju_2G"}, {"mode": "auto"}, "Wi-Fi profile 'sanju_2G' auto-connect")

    tcp = snap.get("tcp_udp_offloads") or {}
    if tcp.get("packet_coalescing_filter"):
        seed("offload|packetcoalescingfilter", "offload", "stack", {"setting": "PacketCoalescingFilter"}, {"value": tcp["packet_coalescing_filter"]}, "Packet coalescing filter")
    if tcp.get("udp_send_offload") in ("enabled", "disabled"):
        seed("udp|uso", "udp", "stack", {"param": "uso"}, {"value": tcp["udp_send_offload"]}, "UDP send offload")
    if wguid:
        for n in ("TcpAckFrequency", "TCPNoDelay", "TcpDelAckTicks"):
            seed_reg(f"{TCPIP}\\Interfaces\\{wguid}", n, "stack")
    for n in ("DefaultTTL", "MaxUserPort", "TcpTimedWaitDelay", "EnablePMTUDiscovery"):
        seed_reg(TCPIP, n, "legacy")
    seed_reg(r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\QoS", "Do not use NLA", "qos")
    seed_reg(r"HKLM\SOFTWARE\Policies\Microsoft\Windows\Psched", "NonBestEffortLimit", "legacy")
    seed_reg(MMCSS, "NetworkThrottlingIndex", "qos")
    seed_reg(MMCSS, "SystemResponsiveness", "legacy")
    for n in ("GPU Priority", "Priority", "Scheduling Category", "SFIO Priority"):
        seed_reg(MMCSS + r"\Tasks\Games", n, "legacy")
    for n in ("MaxCacheTtl", "MaxNegativeCacheTtl", "NegativeSOACacheTime"):
        seed_reg(r"HKLM\SYSTEM\CurrentControlSet\Services\Dnscache\Parameters", n, "legacy")
    seed_reg(r"HKLM\SOFTWARE\Policies\Microsoft\Windows\DeliveryOptimization", "DODownloadMode", "background", fallback=tcp.get("delivery_opt_mode"))
    if tcp.get("ndu_start") is not None:
        seed_reg(r"HKLM\SYSTEM\CurrentControlSet\Services\Ndu", "Start", "background", fallback=int(tcp["ndu_start"]))

    pw = snap.get("power") or {}
    scheme = state.get("power", {}).get("scheme")
    if scheme:
        for name, (sub, setting) in (("wifi_power_save", system.PWR_WIFI), ("pcie_aspm", system.PWR_ASPM), ("usb_suspend", system.PWR_USB)):
            for mode in ("ac", "dc"):
                v = pw.get(f"{name}_{mode}")
                if v is not None:
                    seed(f"power|{scheme}|{sub}|{setting}|{mode}", "power", "power",
                         {"scheme": scheme, "sub": sub, "setting": setting, "mode": mode, "label": name}, {"value": int(v)}, f"Power ({mode.upper()}) {name}")

    for svc in _V1_SERVICES:
        s = (snap.get("services") or {}).get(svc)
        if s:
            seed(f"service|{svc.lower()}", "service", "background", {"name": svc},
                 {"start_type": s.get("StartType"), "running": s.get("Status") == "Running"}, f"Service {svc}")

    for q in (snap.get("qos_and_mmcss") or {}).get("qos_policies") or []:
        if q.get("Name") and not str(q["Name"]).lower().startswith("valorantopt_"):
            seed(f"qos|{str(q['Name']).lower()}", "qos", "qos", {"name": q["Name"]},
                 {"exists": True, "app": q.get("App"), "proto": q.get("Proto") or "Both", "dscp": int(q.get("DSCP", 46)), "profile": q.get("Profile") or "All"},
                 f"QoS policy {q['Name']}")

    vp = games.valorant_config_paths()
    if vp.get("riot_user_settings"):
        for k, v in _bak_ini_values(folder / "RiotUserSettings.ini.bak", _V1_VAL_KEYS).items():
            seed(f"ini|{vp['riot_user_settings'].lower()}|{k.lower()}", "ini", "game", {"path": vp["riot_user_settings"], "key": k}, v, f"VALORANT {k.split('::')[-1]}")
    if vp.get("game_user_settings"):
        for k, v in _bak_ini_values(folder / "GameUserSettings.ini.bak", ["FullscreenMode", "PreferredFullscreenMode"]).items():
            seed(f"ini|{vp['game_user_settings'].lower()}|{k.lower()}", "ini", "game", {"path": vp["game_user_settings"], "key": k}, v, f"VALORANT {k}")
    pl = Path(games.PROGRAMDATA) / "ProcessLasso" / "config" / "prolasso.ini"
    if pl.exists():
        for k, v in _bak_ini_values(folder / "prolasso.ini.bak", _V1_PL_KEYS).items():
            seed(f"ini|{str(pl).lower()}|{k.lower()}", "ini", "legacy", {"path": str(pl), "key": k}, v, f"Process Lasso {k}")

    added = 0
    for s in seeds:
        if journal.has(s["key"]):
            continue
        cur = executor.current(s["kind"], s["params"], state)
        if cur is not None and executor.same(s["kind"], cur, s["original"]):
            continue  # v1 never changed it (or it was already put back)
        if journal.record(s, source="v1"):
            added += 1
    journal.meta["v1_baseline"] = str(folder)
    journal.save()
    log(f"v1 migration: {added} original values imported from {folder}")
    return added
