"""ctypes wrappers for the Windows APIs NetOptimizer needs.

Everything here is locale-independent (no parsing of ping/netsh/powercfg text),
which is what makes the tool behave the same on any Windows language/device.
"""

from __future__ import annotations

import ctypes
import os
import re
import socket
import struct
import time
import uuid
from ctypes import wintypes as wt
from html import unescape
from typing import Any

IS_WIN = os.name == "nt"
INVALID_HANDLE = ctypes.c_void_p(-1).value


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD), ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, text: str) -> "GUID":
        return cls.from_buffer_copy(uuid.UUID(str(text).strip().strip("{}")).bytes_le)

    def text(self) -> str:
        return norm_guid(str(uuid.UUID(bytes_le=bytes(self))))


def norm_guid(g: Any) -> str:
    s = str(g or "").strip().strip("{}").upper()
    return "{" + s + "}" if s else ""


# --------------------------------------------------------------------------- basics
def is_admin() -> bool:
    if not IS_WIN:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def shell_runas(exe: str, params: str, cwd: str | None = None) -> bool:
    """Relaunch via UAC. Returns False if the user declined or it failed."""
    if not IS_WIN:
        return False
    try:
        fn = ctypes.windll.shell32.ShellExecuteW
        fn.restype = ctypes.c_ssize_t
        fn.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int]
        return fn(None, "runas", exe, params, cwd, 1) > 32
    except Exception:
        return False


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wt.DWORD), ("BatteryFullLifeTime", wt.DWORD),
    ]


def power_status() -> dict[str, Any]:
    out: dict[str, Any] = {"on_ac": None, "has_battery": None, "battery_pct": None, "saver": None}
    if not IS_WIN:
        return out
    s = _SYSTEM_POWER_STATUS()
    try:
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            out["on_ac"] = s.ACLineStatus == 1
            out["has_battery"] = s.BatteryFlag not in (128, 255)
            out["battery_pct"] = None if s.BatteryLifePercent == 255 else int(s.BatteryLifePercent)
            out["saver"] = s.SystemStatusFlag == 1
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- processes
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


_k32 = None
if IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    _k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32.OpenProcess.restype = ctypes.c_void_p
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
    _k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wt.FILETIME)] * 4
    _k32.LocalFree.argtypes = [ctypes.c_void_p]


def process_table() -> dict[str, list[int]]:
    """Map lower-case exe name -> [pids]."""
    out: dict[str, list[int]] = {}
    if not _k32:
        return out
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == INVALID_HANDLE:
        return out
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = _k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.setdefault(e.szExeFile.lower(), []).append(int(e.th32ProcessID))
            ok = _k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        _k32.CloseHandle(snap)
    return out


def pid_alive(pid: int | None) -> bool:
    if not pid or not _k32:
        return False
    h = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # access denied => it exists
    try:
        code = wt.DWORD()
        if _k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == 259  # STILL_ACTIVE
        return False
    finally:
        _k32.CloseHandle(h)


def process_start(pid: int | None) -> float | None:
    """Creation time of a process (Unix seconds), or None if it cannot be read. Together with the
    pid it identifies one process: Windows reuses pids, but never with the same creation time."""
    if not pid or not _k32:
        return None
    h = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        t = [wt.FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            return None
        ft = (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
        return (ft - 116444736000000000) / 1e7
    finally:
        _k32.CloseHandle(h)


# --------------------------------------------------------------------------- ICMP
IP_SUCCESS = 0
IP_DEST_NET_UNREACHABLE = 11002
IP_DEST_HOST_UNREACHABLE = 11003
IP_PACKET_TOO_BIG = 11009
IP_REQ_TIMED_OUT = 11010
IP_TTL_EXPIRED_TRANSIT = 11013
IP_GENERAL_FAILURE = 11050
IP_FLAG_DF = 0x2


class _IP_OPTION_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Ttl", ctypes.c_ubyte), ("Tos", ctypes.c_ubyte), ("Flags", ctypes.c_ubyte),
        ("OptionsSize", ctypes.c_ubyte), ("OptionsData", ctypes.c_void_p),
    ]


class _ICMP_ECHO_REPLY(ctypes.Structure):
    _fields_ = [
        ("Address", ctypes.c_uint32), ("Status", ctypes.c_ulong), ("RoundTripTime", ctypes.c_ulong),
        ("DataSize", ctypes.c_ushort), ("Reserved", ctypes.c_ushort), ("Data", ctypes.c_void_p),
        ("Options", _IP_OPTION_INFORMATION),
    ]


_icmp = None
if IS_WIN:
    try:
        _icmp = ctypes.WinDLL("iphlpapi", use_last_error=True)
        _icmp.IcmpCreateFile.restype = ctypes.c_void_p
        _icmp.IcmpCreateFile.argtypes = []
        _icmp.IcmpCloseHandle.restype = wt.BOOL
        _icmp.IcmpCloseHandle.argtypes = [ctypes.c_void_p]
        _icmp.IcmpSendEcho.restype = wt.DWORD
        _icmp.IcmpSendEcho.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_ushort,
            ctypes.POINTER(_IP_OPTION_INFORMATION), ctypes.c_void_p, wt.DWORD, wt.DWORD,
        ]
    except (OSError, AttributeError):
        _icmp = None

_PAYLOAD_SEED = b"NetOptimizer-latency-probe-"


class Pinger:
    """One ICMP handle. Use one per thread: `with Pinger() as p: p.echo(...)`."""

    def __init__(self) -> None:
        self.h = _icmp.IcmpCreateFile() if _icmp else None
        if self.h in (None, 0, INVALID_HANDLE):
            self.h = None

    @property
    def ok(self) -> bool:
        return self.h is not None

    def close(self) -> None:
        if self.h and _icmp:
            _icmp.IcmpCloseHandle(self.h)
        self.h = None

    def __enter__(self) -> "Pinger":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def echo(self, ip: str, timeout_ms: int = 1000, size: int = 32, ttl: int = 128,
             df: bool = False) -> tuple[int, float | None, str | None]:
        """Send one echo. Returns (status, rtt_ms, responder_ip)."""
        if not self.h:
            return IP_GENERAL_FAILURE, None, None
        try:
            dst = struct.unpack("<I", socket.inet_aton(ip))[0]
        except (OSError, TypeError):
            return IP_GENERAL_FAILURE, None, None
        size = max(0, min(int(size), 65500))
        data = (_PAYLOAD_SEED * (size // len(_PAYLOAD_SEED) + 1))[:size]
        req = ctypes.create_string_buffer(data, max(size, 1))
        reply_len = ctypes.sizeof(_ICMP_ECHO_REPLY) + size + 8 + 256
        reply = ctypes.create_string_buffer(reply_len)
        opt = _IP_OPTION_INFORMATION(max(1, min(255, ttl)), 0, IP_FLAG_DF if df else 0, 0, None)
        t0 = time.perf_counter()
        n = _icmp.IcmpSendEcho(self.h, dst, req, size, ctypes.byref(opt), reply, reply_len, int(timeout_ms))
        dt = (time.perf_counter() - t0) * 1000.0
        if n == 0:
            err = ctypes.get_last_error()
            return (err or IP_REQ_TIMED_OUT), None, None
        r = _ICMP_ECHO_REPLY.from_buffer_copy(reply.raw[: ctypes.sizeof(_ICMP_ECHO_REPLY)])
        src = socket.inet_ntoa(struct.pack("<I", r.Address))
        # High-resolution timer unless Python was descheduled (then trust the kernel's ms value).
        rtt = dt if dt <= r.RoundTripTime + 2.0 else float(r.RoundTripTime)
        return int(r.Status), round(rtt, 2), src


def icmp_available() -> bool:
    return _icmp is not None


# --------------------------------------------------------------------------- power plans
_powr = None
if IS_WIN:
    try:
        _powr = ctypes.WinDLL("powrprof")
        _powr.PowerGetActiveScheme.restype = wt.DWORD
        _powr.PowerGetActiveScheme.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(GUID))]
        for _fn in ("PowerReadACValueIndex", "PowerReadDCValueIndex"):
            getattr(_powr, _fn).restype = wt.DWORD
            getattr(_powr, _fn).argtypes = [
                ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(GUID), ctypes.POINTER(GUID),
                ctypes.POINTER(wt.DWORD),
            ]
    except (OSError, AttributeError):
        _powr = None


def active_power_scheme() -> str | None:
    if not _powr:
        return None
    p = ctypes.POINTER(GUID)()
    if _powr.PowerGetActiveScheme(None, ctypes.byref(p)) != 0 or not p:
        return None
    try:
        return p.contents.text().strip("{}").lower()
    finally:
        _k32.LocalFree(ctypes.cast(p, ctypes.c_void_p))


def read_power(scheme: str, sub: str, setting: str) -> tuple[int | None, int | None]:
    """Return (AC, DC) value index for a power setting of a scheme."""
    if not _powr or not scheme:
        return None, None
    sg, bg, eg = GUID.parse(scheme), GUID.parse(sub), GUID.parse(setting)
    out: list[int | None] = []
    for fn in (_powr.PowerReadACValueIndex, _powr.PowerReadDCValueIndex):
        v = wt.DWORD()
        rc = fn(None, ctypes.byref(sg), ctypes.byref(bg), ctypes.byref(eg), ctypes.byref(v))
        out.append(int(v.value) if rc == 0 else None)
    return out[0], out[1]


# --------------------------------------------------------------------------- WLAN API
WLAN_AUTOCONF = 1
WLAN_BACKGROUND_SCAN = 2
WLAN_MEDIA_STREAMING = 3
WLAN_CURRENT_CONNECTION = 7
WLAN_CHANNEL = 8
WLAN_RSSI = 0x10000102

PHY_NAMES = {
    4: "802.11a", 5: "802.11b", 6: "802.11g", 7: "Wi-Fi 4 (802.11n)", 8: "Wi-Fi 5 (802.11ac)",
    9: "802.11ad", 10: "Wi-Fi 6/6E (802.11ax)", 11: "Wi-Fi 7 (802.11be)",
}
WLAN_STATES = {
    0: "not ready", 1: "connected", 2: "ad-hoc", 3: "disconnecting", 4: "disconnected",
    5: "associating", 6: "discovering", 7: "authenticating",
}


class _DOT11_SSID(ctypes.Structure):
    _fields_ = [("uSSIDLength", ctypes.c_ulong), ("ucSSID", ctypes.c_ubyte * 32)]


class _WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [("InterfaceGuid", GUID), ("strInterfaceDescription", ctypes.c_wchar * 256), ("isState", ctypes.c_uint)]


class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [("dwNumberOfItems", wt.DWORD), ("dwIndex", wt.DWORD), ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1)]


class _WLAN_ASSOCIATION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID), ("dot11BssType", ctypes.c_uint), ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11PhyType", ctypes.c_uint), ("uDot11PhyIndex", ctypes.c_ulong),
        ("wlanSignalQuality", ctypes.c_ulong), ("ulRxRate", ctypes.c_ulong), ("ulTxRate", ctypes.c_ulong),
    ]


class _WLAN_SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("bSecurityEnabled", wt.BOOL), ("bOneXEnabled", wt.BOOL),
        ("dot11AuthAlgorithm", ctypes.c_uint), ("dot11CipherAlgorithm", ctypes.c_uint),
    ]


class _WLAN_CONNECTION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("isState", ctypes.c_uint), ("wlanConnectionMode", ctypes.c_uint), ("strProfileName", ctypes.c_wchar * 256),
        ("wlanAssociationAttributes", _WLAN_ASSOCIATION_ATTRIBUTES),
        ("wlanSecurityAttributes", _WLAN_SECURITY_ATTRIBUTES),
    ]


class _WLAN_RATE_SET(ctypes.Structure):
    _fields_ = [("uRateSetLength", ctypes.c_ulong), ("usRateSet", ctypes.c_ushort * 126)]


class _WLAN_BSS_ENTRY(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID), ("uPhyId", ctypes.c_ulong), ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11BssType", ctypes.c_uint), ("dot11BssPhyType", ctypes.c_uint), ("lRssi", ctypes.c_long),
        ("uLinkQuality", ctypes.c_ulong), ("bInRegDomain", ctypes.c_ubyte), ("usBeaconPeriod", ctypes.c_ushort),
        ("ullTimestamp", ctypes.c_ulonglong), ("ullHostTimestamp", ctypes.c_ulonglong),
        ("usCapabilityInformation", ctypes.c_ushort), ("ulChCenterFrequency", ctypes.c_ulong),
        ("wlanRateSet", _WLAN_RATE_SET), ("ulIeOffset", ctypes.c_ulong), ("ulIeSize", ctypes.c_ulong),
    ]


class _WLAN_BSS_LIST(ctypes.Structure):
    _fields_ = [("dwTotalSize", wt.DWORD), ("dwNumberOfItems", wt.DWORD), ("wlanBssEntries", _WLAN_BSS_ENTRY * 1)]


class _WLAN_PROFILE_INFO(ctypes.Structure):
    _fields_ = [("strProfileName", ctypes.c_wchar * 256), ("dwFlags", wt.DWORD)]


class _WLAN_PROFILE_INFO_LIST(ctypes.Structure):
    _fields_ = [("dwNumberOfItems", wt.DWORD), ("dwIndex", wt.DWORD), ("ProfileInfo", _WLAN_PROFILE_INFO * 1)]


_wlan = None
if IS_WIN:
    try:
        _wlan = ctypes.WinDLL("wlanapi")
        _wlan.WlanOpenHandle.restype = wt.DWORD
        _wlan.WlanOpenHandle.argtypes = [wt.DWORD, ctypes.c_void_p, ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_void_p)]
        _wlan.WlanCloseHandle.restype = wt.DWORD
        _wlan.WlanCloseHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        _wlan.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        _wlan.WlanEnumInterfaces.restype = wt.DWORD
        _wlan.WlanEnumInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST))]
        _wlan.WlanQueryInterface.restype = wt.DWORD
        _wlan.WlanQueryInterface.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(wt.DWORD), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint),
        ]
        _wlan.WlanSetInterface.restype = wt.DWORD
        _wlan.WlanSetInterface.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_uint, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p]
        _wlan.WlanGetNetworkBssList.restype = wt.DWORD
        _wlan.WlanGetNetworkBssList.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint, wt.BOOL,
            ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(_WLAN_BSS_LIST)),
        ]
        _wlan.WlanGetProfileList.restype = wt.DWORD
        _wlan.WlanGetProfileList.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(_WLAN_PROFILE_INFO_LIST))]
        _wlan.WlanGetProfile.restype = wt.DWORD
        _wlan.WlanGetProfile.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(GUID), wt.LPCWSTR, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
        ]
        _wlan.WlanScan.restype = wt.DWORD
        _wlan.WlanScan.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    except (OSError, AttributeError):
        _wlan = None


def freq_info(khz: int) -> tuple[str, int | None]:
    """Center frequency (kHz) -> (band label, channel)."""
    mhz = khz / 1000.0
    if 2400 <= mhz < 2500:
        return "2.4 GHz", 14 if round(mhz) == 2484 else int(round((mhz - 2407) / 5))
    if 4900 <= mhz < 5925:
        return "5 GHz", int(round((mhz - 5000) / 5))
    if 5925 <= mhz <= 7125:
        return "6 GHz", 2 if round(mhz) == 5935 else int(round((mhz - 5950) / 5))
    return "?", None


def _ssid(s: _DOT11_SSID) -> str:
    n = min(int(s.uSSIDLength), 32)
    raw = bytes(s.ucSSID[:n])
    return raw.decode("utf-8", "replace") if n else ""


def _mac(b: Any) -> str:
    return ":".join(f"{x:02X}" for x in bytes(b))


def _parse_profile_xml(xml: str) -> dict[str, Any]:
    def grab(pat: str) -> str | None:
        m = re.search(pat, xml, re.S | re.I)
        return unescape(m.group(1).strip()) if m else None

    return {
        "ssid": grab(r"<SSID>.*?<name>(.*?)</name>") or grab(r"<name>(.*?)</name>") or "",
        "mode": (grab(r"<connectionMode>(.*?)</connectionMode>") or "").lower() or None,
        "auto_switch": (grab(r"<autoSwitch>(.*?)</autoSwitch>") or "").lower() == "true",
    }


class WlanClient:
    """Wrapper around a WLAN API client handle.

    Note: interface settings made with set_bool() (background scan / streaming mode)
    are owned by this handle and Windows reverts them automatically when it closes
    or the process dies - which is exactly why Game Mode uses them.
    """

    def __init__(self) -> None:
        self.h: ctypes.c_void_p | None = None
        if not _wlan:
            return
        ver, h = wt.DWORD(), ctypes.c_void_p()
        if _wlan.WlanOpenHandle(2, None, ctypes.byref(ver), ctypes.byref(h)) == 0:
            self.h = h

    @property
    def ok(self) -> bool:
        return self.h is not None

    def close(self) -> None:
        if self.h and _wlan:
            _wlan.WlanCloseHandle(self.h, None)
        self.h = None

    def __enter__(self) -> "WlanClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def interfaces(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.h:
            return out
        p = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
        if _wlan.WlanEnumInterfaces(self.h, None, ctypes.byref(p)) != 0 or not p:
            return out
        try:
            n = p.contents.dwNumberOfItems
            arr = (_WLAN_INTERFACE_INFO * n).from_address(ctypes.addressof(p.contents.InterfaceInfo))
            for it in arr:
                out.append({
                    "guid": it.InterfaceGuid.text(),
                    "description": it.strInterfaceDescription,
                    "state": WLAN_STATES.get(it.isState, str(it.isState)),
                })
        finally:
            _wlan.WlanFreeMemory(p)
        return out

    def _query(self, guid: str, opcode: int) -> tuple[ctypes.c_void_p | None, int]:
        g = GUID.parse(guid)
        size, data, vtype = wt.DWORD(), ctypes.c_void_p(), ctypes.c_uint()
        rc = _wlan.WlanQueryInterface(self.h, ctypes.byref(g), opcode, None, ctypes.byref(size), ctypes.byref(data), ctypes.byref(vtype))
        if rc != 0 or not data.value:
            return None, 0
        return data, size.value

    def query_int(self, guid: str, opcode: int, signed: bool = False) -> int | None:
        if not self.h:
            return None
        data, size = self._query(guid, opcode)
        if data is None:
            return None
        try:
            ctype = ctypes.c_long if signed else ctypes.c_ulong
            return int(ctype.from_address(data.value).value)
        finally:
            _wlan.WlanFreeMemory(data)

    def set_bool(self, guid: str, opcode: int, value: bool) -> int:
        """Returns the Win32 error code (0 = success)."""
        if not self.h:
            return 50  # ERROR_NOT_SUPPORTED
        g = GUID.parse(guid)
        b = wt.BOOL(1 if value else 0)
        return int(_wlan.WlanSetInterface(self.h, ctypes.byref(g), opcode, ctypes.sizeof(b), ctypes.byref(b), None))

    def connection(self, guid: str) -> dict[str, Any] | None:
        if not self.h:
            return None
        data, _ = self._query(guid, WLAN_CURRENT_CONNECTION)
        if data is None:
            return None
        try:
            c = _WLAN_CONNECTION_ATTRIBUTES.from_address(data.value)
            a = c.wlanAssociationAttributes
            return {
                "state": WLAN_STATES.get(c.isState, str(c.isState)),
                "profile": c.strProfileName,
                "ssid": _ssid(a.dot11Ssid),
                "bssid": _mac(a.dot11Bssid),
                "phy": PHY_NAMES.get(a.dot11PhyType, f"type {a.dot11PhyType}"),
                "signal": int(a.wlanSignalQuality),
                "rx_mbps": round(a.ulRxRate / 1000.0, 1),
                "tx_mbps": round(a.ulTxRate / 1000.0, 1),
            }
        finally:
            _wlan.WlanFreeMemory(data)

    def bss_list(self, guid: str) -> list[dict[str, Any]]:
        """Cached scan results (no new scan is triggered)."""
        out: list[dict[str, Any]] = []
        if not self.h:
            return out
        g = GUID.parse(guid)
        p = ctypes.POINTER(_WLAN_BSS_LIST)()
        if _wlan.WlanGetNetworkBssList(self.h, ctypes.byref(g), None, 3, False, None, ctypes.byref(p)) != 0 or not p:
            return out
        try:
            n = p.contents.dwNumberOfItems
            arr = (_WLAN_BSS_ENTRY * n).from_address(ctypes.addressof(p.contents.wlanBssEntries))
            for e in arr:
                band, ch = freq_info(int(e.ulChCenterFrequency))
                out.append({
                    "ssid": _ssid(e.dot11Ssid) or "<hidden>",
                    "bssid": _mac(e.dot11Bssid),
                    "rssi": int(e.lRssi),
                    "quality": int(e.uLinkQuality),
                    "freq_mhz": round(e.ulChCenterFrequency / 1000.0),
                    "band": band,
                    "channel": ch,
                    "phy": PHY_NAMES.get(e.dot11BssPhyType, ""),
                })
        finally:
            _wlan.WlanFreeMemory(p)
        return out

    def profiles(self, guid: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.h:
            return out
        g = GUID.parse(guid)
        p = ctypes.POINTER(_WLAN_PROFILE_INFO_LIST)()
        if _wlan.WlanGetProfileList(self.h, ctypes.byref(g), None, ctypes.byref(p)) != 0 or not p:
            return out
        try:
            n = p.contents.dwNumberOfItems
            arr = (_WLAN_PROFILE_INFO * n).from_address(ctypes.addressof(p.contents.ProfileInfo))
            names = [it.strProfileName for it in arr]
        finally:
            _wlan.WlanFreeMemory(p)
        for name in names:
            xml_p, flags, access = ctypes.c_void_p(), wt.DWORD(0), wt.DWORD()
            info: dict[str, Any] = {"name": name, "ssid": name, "mode": None, "auto_switch": False}
            if _wlan.WlanGetProfile(self.h, ctypes.byref(g), name, None, ctypes.byref(xml_p), ctypes.byref(flags), ctypes.byref(access)) == 0 and xml_p.value:
                try:
                    info.update(_parse_profile_xml(ctypes.wstring_at(xml_p.value)))
                finally:
                    _wlan.WlanFreeMemory(xml_p)
            out.append(info)
        return out

    def scan(self, guid: str) -> bool:
        if not self.h:
            return False
        g = GUID.parse(guid)
        return _wlan.WlanScan(self.h, ctypes.byref(g), None, None, None) == 0


def wlan_available() -> bool:
    return _wlan is not None
