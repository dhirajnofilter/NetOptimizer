"""Game catalog plus Riot / VALORANT integration (install paths, config, log forensics)."""

from __future__ import annotations

import codecs
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from . import winapi
from .util import CONFIG, STATE, log, now, read_json, write_json

try:
    import winreg
except ImportError:  # non-Windows (tests)
    winreg = None  # type: ignore[assignment]

_FALLBACK_CATALOG: dict[str, Any] = {
    "games": {"valorant": {"name": "VALORANT", "processes": ["VALORANT-Win64-Shipping.exe"], "launcher": "riot"}},
    "regions": [{"id": "ap-south-1", "name": "Mumbai"}],
    "riot_pod_regions": {},
}

LOCALAPPDATA = Path(os.environ.get("LOCALAPPDATA", ""))
PROGRAMDATA = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
VALORANT_EXE = "valorant-win64-shipping.exe"


def catalog() -> dict[str, Any]:
    cat = read_json(CONFIG / "games.json")
    if not isinstance(cat, dict) or not cat.get("games"):
        return _FALLBACK_CATALOG
    return cat


def region_name(cat: dict[str, Any], region_id: str | None) -> str:
    for r in cat.get("regions", []):
        if r.get("id") == region_id:
            return r.get("name", region_id)
    return region_id or "?"


def region_host(region_id: str | None) -> str | None:
    return f"dynamodb.{region_id}.amazonaws.com" if region_id else None


def all_processes(cat: dict[str, Any], game_ids: list[str] | None = None) -> list[str]:
    out: list[str] = []
    for gid, g in cat.get("games", {}).items():
        if game_ids and gid not in game_ids:
            continue
        for p in g.get("processes", []):
            if p not in out:
                out.append(p)
    return out


def running_games(cat: dict[str, Any], table: dict[str, list[int]] | None = None) -> list[str]:
    table = table if table is not None else winapi.process_table()
    found = []
    for gid, g in cat.get("games", {}).items():
        if any(p.lower() in table for p in g.get("processes", [])):
            found.append(gid)
    return found


# --------------------------------------------------------------------------- installed-game discovery
DISCOVERED = STATE / "games_discovered.json"
# Launchers, clients and always-running helpers: never treated as "a game is running".
NEVER_TRIGGER = {
    "steam.exe", "steamwebhelper.exe", "steamservice.exe", "steamerrorreporter.exe", "epicgameslauncher.exe",
    "epicwebhelper.exe", "riotclientservices.exe", "riotclientux.exe", "riotclientuxrender.exe", "riotclientcrashhandler.exe",
    "vgc.exe", "vgtray.exe", "battle.net.exe", "agent.exe", "origin.exe", "eadesktop.exe", "eabackgroundservice.exe",
    "galaxyclient.exe", "ubisoftconnect.exe", "upc.exe", "uplaywebcore.exe", "discord.exe", "explorer.exe", "gamebar.exe",
    "xboxpcapp.exe", "gamingservices.exe", "python.exe", "pythonw.exe", "cmd.exe", "powershell.exe", "conhost.exe",
    "msedge.exe", "chrome.exe", "firefox.exe", "rundll32.exe", "dllhost.exe", "svchost.exe",
}
_SKIP_EXE = re.compile(r"unins|setup|install|redist|dxsetup|dotnet|directx|crash|bugreport|reporter|prereq|cefsharp|"
                       r"webhelper|touchup|cleanup|oalinst|physx|vc_?redist|eac_?setup|easyanticheat_(eos_)?setup|"
                       r"launcher|updater|patcher|diagnos", re.I)
_SKIP_DIR = re.compile(r"^(_?commonredist|redist\w*|directx|dotnet|vcredist|support|__installer|installers?|prereq\w*|"
                       r"thirdparty|extras|tools?|sdk|docs?|crashreport\w*|easyanticheat\w*|battleye|\.\w+)$", re.I)
# Stores also install launchers, tools and always-on apps (matched on the display name, any store);
# treating them as games would keep Game Mode on for as long as they run.
_SKIP_APP = re.compile(r"\blauncher\b|proton|steam linux runtime|steamworks|redistributable|steamvr|dedicated server|wallpaper engine|"
                         r"lossless scaling|soundpad|voicemod|obs studio|fps monitor|rivatuner|blender|aseprite|krita|rpg maker|"
                         r"game ?maker|godot|substance|3dmark|furmark|benchmark|desktop mate|bongo cat|crosshair ?x|playnite|"
                         r"spacedesk|virtual desktop|vtube studio|animaze|facerig|clip studio|vegas|movavi|audacity|davinci|"
                         r"rainmeter|sound ?blaster|nahimic|tobii|razer|logitech|corsair|steelseries", re.I)


def _scan_exes(root: Path, max_depth: int = 4, max_entries: int = 4000, keep: int = 6) -> list[str]:
    """Largest plausible game executables under an install folder (main game exes are big)."""
    found: list[tuple[int, str]] = []
    budget = [max_entries]

    def walk(d: Path, depth: int) -> None:
        if depth > max_depth or budget[0] <= 0:
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for e in entries:
            budget[0] -= 1
            if budget[0] <= 0:
                return
            try:
                if e.is_dir(follow_symlinks=False):
                    if not _SKIP_DIR.match(e.name):
                        walk(Path(e.path), depth + 1)
                elif e.name.lower().endswith(".exe") and not _SKIP_EXE.search(e.name):
                    found.append((e.stat().st_size, e.name))
            except OSError:
                continue

    walk(root, 0)
    found.sort(reverse=True)
    out: list[str] = []
    for _, name in found:
        if name.lower() not in {x.lower() for x in out}:
            out.append(name)
        if len(out) >= keep:
            break
    return out


def _reg_str(hive: Any, path: str, name: str) -> str | None:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(hive, path) as k:
            v = winreg.QueryValueEx(k, name)[0]
            return str(v) if v else None
    except OSError:
        return None


def _steam() -> list[dict[str, Any]]:
    if winreg is None:
        return []
    root = _reg_str(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath") or \
        _reg_str(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath")
    if not root or not Path(root).exists():
        return []
    libs = [Path(root)]
    try:
        vdf = (Path(root) / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="ignore")
        for p in re.findall(r'"path"\s+"([^"]+)"', vdf):
            lp = Path(p.replace("\\\\", "\\"))
            if lp.exists() and all(lp.resolve() != x.resolve() for x in libs):
                libs.append(lp)
    except OSError:
        pass
    out = []
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                txt = acf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            m_name, m_dir = re.search(r'"name"\s+"([^"]+)"', txt), re.search(r'"installdir"\s+"([^"]+)"', txt)
            if not m_name or not m_dir or _SKIP_APP.search(m_name.group(1)):
                continue
            d = lib / "steamapps" / "common" / m_dir.group(1)
            if d.is_dir():
                for exe in _scan_exes(d):
                    out.append({"exe": exe, "name": m_name.group(1), "source": "Steam", "path": str(d)})
    return out


def _epic() -> list[dict[str, Any]]:
    out = []
    for f in (PROGRAMDATA / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests").glob("*.item"):
        try:
            j = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError):
            continue
        loc, name = j.get("InstallLocation"), j.get("DisplayName") or f.stem
        if not loc or not Path(loc).is_dir() or "UE_" in str(j.get("AppName", "")):
            continue
        exes = [Path(j["LaunchExecutable"]).name] if j.get("LaunchExecutable") else []
        exes += [e for e in _scan_exes(Path(loc)) if e.lower() not in {x.lower() for x in exes}]
        out += [{"exe": e, "name": name, "source": "Epic", "path": loc} for e in exes]
    return out


def _xbox() -> list[dict[str, Any]]:
    out = []
    for drive in "CDEFGHIJ":
        base = Path(f"{drive}:/XboxGames")
        if not base.is_dir():
            continue
        for cfg in base.glob("*/Content/MicrosoftGame.config"):
            try:
                txt = cfg.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            m = re.search(r'DefaultDisplayName="([^"]+)"', txt)
            name = m.group(1) if m and not m.group(1).startswith("ms-resource") else cfg.parent.parent.name
            for exe in re.findall(r'<Executable\b[^>]*\bName="([^"]+)"', txt):
                out.append({"exe": Path(exe).name, "name": name, "source": "Xbox", "path": str(cfg.parent)})
    return out


def _windows_gamebar() -> list[dict[str, Any]]:
    """Games Windows itself recognised (Game Bar / Game Mode list)."""
    if winreg is None:
        return []
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"System\GameConfigStore\Children") as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                path = _reg_str(winreg.HKEY_CURRENT_USER, rf"System\GameConfigStore\Children\{sub}", "MatchedExeFullPath")
                if path and Path(path).exists():
                    out.append({"exe": Path(path).name, "name": Path(path).parent.name, "source": "Windows", "path": str(Path(path).parent)})
    except OSError:
        pass
    return out


def _plausible(g: dict[str, Any]) -> bool:
    """A discovered program that can stand for 'a game is running': not a launcher, tool or helper."""
    exe, name = str(g.get("exe") or ""), str(g.get("name") or "")
    return bool(exe) and exe.lower() not in NEVER_TRIGGER and not _SKIP_EXE.search(exe) and not _SKIP_APP.search(name)


def discover(max_age_h: float = 24.0, refresh: bool = False) -> list[dict[str, Any]]:
    """Installed games found via Steam, Epic, Xbox app and Windows' own game list (cached)."""
    cached = read_json(DISCOVERED)
    if not refresh and isinstance(cached, dict) and time.time() - (cached.get("ts") or 0) < max_age_h * 3600:
        # filtered again: the cache may come from a version with fewer filters
        return [g for g in cached.get("games") or [] if isinstance(g, dict) and _plausible(g)]
    known = {p.lower() for p in all_processes(catalog())}
    seen: set[str] = set()
    games: list[dict[str, Any]] = []
    for src in (_windows_gamebar, _steam, _epic, _xbox):
        try:
            items = src()
        except Exception as exc:  # one broken store must not hide the others
            log(f"game discovery {src.__name__} failed: {exc}")
            continue
        # an install folder holding a built-in game is already covered by its tuned process list:
        # its other programs (launchers, helpers, crash tools) must not trigger Game Mode
        covered = {g.get("path") for g in items if g["exe"].lower() in known}
        for g in items:
            low = g["exe"].lower()
            if low in seen or low in known or g.get("path") in covered or not _plausible(g):
                continue
            seen.add(low)
            games.append(g)
    try:
        write_json(DISCOVERED, {"time": now(), "ts": time.time(), "games": games})
    except OSError:
        pass
    return games


def trigger_processes(cat: dict[str, Any], settings: dict[str, Any] | None = None,
                      discovered: list[dict[str, Any]] | None = None) -> list[str]:
    """Every program that means 'a game is running': catalog + discovered + your own additions,
    minus the ones you told it to ignore."""
    settings = settings or {}
    ignored = {x.lower() for x in settings.get("ignored_games") or []}
    out = [p for p in all_processes(cat) if p.lower() not in ignored]
    extra = list(settings.get("extra_games") or [])
    disc = discovered if discovered is not None else discover()
    low = {p.lower() for p in out} | ignored
    for exe in extra + [g["exe"] for g in disc]:
        if exe and exe.lower() not in low and exe.lower() not in NEVER_TRIGGER:
            low.add(exe.lower())
            out.append(exe)
    return out


# --------------------------------------------------------------------------- Riot install
def riot_install() -> dict[str, Any]:
    info: dict[str, Any] = {"client": None, "valorant_dir": None, "lol_dir": None}
    rc = read_json(PROGRAMDATA / "Riot Games" / "RiotClientInstalls.json", {}) or {}
    for k in ("rc_live", "rc_default"):
        p = rc.get(k)
        if p and Path(p).exists():
            info["client"] = str(Path(p))
            break
    for inst in (rc.get("associated_client") or {}):
        low = inst.lower()
        if "valorant" in low and Path(inst).exists():
            info["valorant_dir"] = str(Path(inst))
        elif "league" in low and Path(inst).exists():
            info["lol_dir"] = str(Path(inst))
    meta = PROGRAMDATA / "Riot Games" / "Metadata" / "valorant.live" / "valorant.live.product_settings.yaml"
    if not info["valorant_dir"] and meta.exists():
        try:
            m = re.search(r'product_install_full_path:\s*"?([^"\r\n]+)"?', meta.read_text(encoding="utf-8", errors="ignore"))
            if m and Path(m.group(1)).exists():
                info["valorant_dir"] = str(Path(m.group(1)))
        except OSError:
            pass
    if not info["client"]:
        for drive in "CDEFG":
            p = Path(f"{drive}:/Riot Games/Riot Client/RiotClientServices.exe")
            if p.exists():
                info["client"] = str(p)
                break
    return info


def valorant_config_paths() -> dict[str, str | None]:
    cfg = LOCALAPPDATA / "VALORANT" / "Saved" / "Config"
    out: dict[str, str | None] = {"uid": None, "riot_user_settings": None, "game_user_settings": None}
    rlm = cfg / "WindowsClient" / "RiotLocalMachine.ini"
    try:
        m = re.search(r"LastKnownUser=([0-9a-fA-F-]+)", rlm.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        m = None
    if not m:
        return out
    uid = m.group(1)
    out["uid"] = uid
    for d in sorted(cfg.glob(f"{uid}*")):
        if not d.is_dir():
            continue
        rus, gus = d / "Windows" / "RiotUserSettings.ini", d / "WindowsClient" / "GameUserSettings.ini"
        if rus.exists() and not out["riot_user_settings"]:
            out["riot_user_settings"] = str(rus)
        if gus.exists() and not out["game_user_settings"]:
            out["game_user_settings"] = str(gus)
    return out


def valorant_installed() -> bool:
    return (LOCALAPPDATA / "VALORANT").exists() or bool(riot_install().get("valorant_dir"))


# --------------------------------------------------------------------------- INI editing
def _ini_load(path: Path) -> tuple[list[str], bool, str]:
    raw = path.read_bytes()
    bom = raw.startswith(codecs.BOM_UTF8)
    text = raw[3:].decode("utf-8", "surrogateescape") if bom else raw.decode("utf-8", "surrogateescape")
    nl = "\r\n" if "\r\n" in text else "\n"
    return text.splitlines(), bom, nl


def ini_get(path: str | Path | None, key: str) -> dict[str, Any]:
    if not path or not Path(path).exists():
        return {"exists": None, "value": None}
    try:
        lines, _, _ = _ini_load(Path(path))
    except OSError:
        return {"exists": None, "value": None}
    pre = key.lower() + "="
    for ln in lines:
        if ln.strip().lower().startswith(pre):
            return {"exists": True, "value": ln.split("=", 1)[1].strip()}
    return {"exists": False, "value": None}


def ini_set(path: str | Path, key: str, value: str | None) -> None:
    """Set (or remove when value is None) `key=value`, preserving BOM, newlines and read-only flag."""
    p = Path(path)
    lines, bom, nl = _ini_load(p)
    pre = key.lower() + "="
    idx = next((i for i, ln in enumerate(lines) if ln.strip().lower().startswith(pre)), None)
    if value is None:
        if idx is None:
            return
        del lines[idx]
    elif idx is not None:
        lines[idx] = f"{key}={value}"
    else:
        family = key.split("::")[0].lower() + "::" if "::" in key else None
        insert_at = None
        if family:
            for i, ln in enumerate(lines):
                if ln.strip().lower().startswith(family):
                    insert_at = i + 1
        if insert_at is None:
            while lines and not lines[-1].strip():
                lines.pop()
            insert_at = len(lines)
        lines.insert(insert_at, f"{key}={value}")
    data = (nl.join(lines) + nl).encode("utf-8", "surrogateescape")
    if bom:
        data = codecs.BOM_UTF8 + data
    mode = p.stat().st_mode
    readonly = not (mode & stat.S_IWRITE)
    if readonly:
        os.chmod(p, mode | stat.S_IWRITE)
    try:
        p.write_bytes(data)
    finally:
        if readonly:
            os.chmod(p, p.stat().st_mode & ~stat.S_IWRITE)


# --------------------------------------------------------------------------- VALORANT log forensics
_RE_SESSION = re.compile(
    r"TotalLifetime:\s*([\d.]+)s\s*\r?\n\s*->\s*InTotalPackets:\s*(\d+)\s*\r?\n\s*->\s*InTotalPacketsLost:\s*(\d+)\s*\(([\d.]+)%\)"
    r"\s*\r?\n\s*->\s*InOutOfOrderPackets:\s*(\d+)\s*\(([\d.]+)%\)"
)
_RE_POD = re.compile(r"aresriot\.[\w-]+\.([a-z]+)-gp-([a-z0-9]+)-\d+=(\d+)")
_RE_PREF = re.compile(r"preferredgamepods=aresriot\.[\w-]+\.[a-z]+-gp-([a-z0-9]+)-\d+")
_RE_SERVER = re.compile(r"Beginning travel to (\d{1,3}(?:\.\d{1,3}){3}):(\d+)")
# Two kinds of "Burst Loss Detected!" line (VALORANT 2026):
#   "Burst Loss Detected!  3 packets dropped this second (>= 3)"
#   "Burst Loss Detected!  0.75s time since last message on connection (> 96 missed packets)."  <- a stall
_RE_BURST = re.compile(r"Burst Loss Detected!([^\r\n]*)")
_RE_DROPPED = re.compile(r"\s*(\d+) packets dropped")
_RE_STALL = re.compile(r"\s*(\d+(?:\.\d+)?)s time since last message[^(\r\n]*\(>\s*(\d+) missed packets")
_RE_SHARD = re.compile(r"glz-([a-z0-9]+)-1\.([a-z0-9]+)\.a\.pvp\.net")


def valorant_logs(max_files: int = 4) -> dict[str, Any]:
    logs_dir = LOCALAPPDATA / "VALORANT" / "Saved" / "Logs"
    rep: dict[str, Any] = {
        "logs_found": 0, "burst_events": 0, "burst_packets": 0, "stall_events": 0, "stall_max_s": 0.0,
        "sessions": [], "servers": [],
        "pods": {}, "preferred_pod": None, "shard": None, "glz_host": None, "last_server": None,
    }
    if not logs_dir.exists():
        return rep
    files = sorted(logs_dir.glob("ShooterGame*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    rep["logs_found"] = len(files)
    if files:
        rep["newest_log_age_days"] = round((time.time() - files[0].stat().st_mtime) / 86400, 1)
    servers: list[str] = []
    for lf in files:
        try:
            text = lf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in _RE_BURST.finditer(text):
            rep["burst_events"] += 1
            d = _RE_DROPPED.match(m.group(1))
            st = None if d else _RE_STALL.match(m.group(1))
            if d:
                rep["burst_packets"] += int(d.group(1))
            elif st:  # nothing arrived for a while: counts its missed packets (a lower bound)
                rep["stall_events"] += 1
                rep["stall_max_s"] = max(rep["stall_max_s"], float(st.group(1)))
                rep["burst_packets"] += int(st.group(2))
        for m in _RE_POD.finditer(text):
            rep["pods"].setdefault(m.group(2), int(m.group(3)))
        if not rep["preferred_pod"]:
            m = _RE_PREF.search(text)
            if m:
                rep["preferred_pod"] = m.group(1)
        if not rep["shard"]:
            m = _RE_SHARD.search(text)
            if m:
                rep["shard"] = m.group(2)
                rep["glz_host"] = m.group(0)
        file_servers = [m.group(1) for m in _RE_SERVER.finditer(text)]
        if file_servers and not rep["last_server"]:
            rep["last_server"] = file_servers[-1]
        for s in file_servers:
            if s not in servers:
                servers.append(s)
        for m in _RE_SESSION.finditer(text):
            rep["sessions"].append({
                "file": lf.name, "duration_s": float(m.group(1)), "in_packets": int(m.group(2)),
                "lost": int(m.group(3)), "loss_pct": float(m.group(4)),
                "out_of_order": int(m.group(5)), "ooo_pct": float(m.group(6)),
            })
    rep["servers"] = servers
    sess = [s for s in rep["sessions"] if s["in_packets"] > 1000]
    if sess:
        tot = sum(s["in_packets"] for s in sess)
        rep["avg_loss_pct"] = round(100.0 * sum(s["lost"] for s in sess) / tot, 3)
        rep["avg_ooo_pct"] = round(100.0 * sum(s["out_of_order"] for s in sess) / tot, 3)
        rep["play_minutes"] = round(sum(s["duration_s"] for s in sess) / 60.0, 1)
    return rep


def region_from_valorant(cat: dict[str, Any], rep: dict[str, Any] | None = None) -> str | None:
    rep = rep or valorant_logs(2)
    pod = rep.get("preferred_pod")
    if not pod and rep.get("pods"):
        pod = min(rep["pods"], key=rep["pods"].get)
    return (cat.get("riot_pod_regions") or {}).get(pod or "")
