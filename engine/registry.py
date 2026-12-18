"""Registry helpers (winreg) plus a parser for `reg export` files (used for v1 migration)."""

from __future__ import annotations

import codecs
import re
from pathlib import Path
from typing import Any

try:
    import winreg
except ImportError:  # non-Windows: module still importable for tests
    winreg = None  # type: ignore[assignment]

TYPE_NAMES = {1: "SZ", 2: "EXPAND_SZ", 3: "BINARY", 4: "DWORD", 7: "MULTI_SZ", 11: "QWORD"}
TYPE_CODES = {v: k for k, v in TYPE_NAMES.items()}
_HIVE_ALIASES = {
    "HKLM": "HKLM", "HKEY_LOCAL_MACHINE": "HKLM",
    "HKCU": "HKCU", "HKEY_CURRENT_USER": "HKCU",
}


def canon(path: str) -> str:
    """Normalise 'HKLM:\\x', 'HKEY_LOCAL_MACHINE\\x', 'HKLM/x' -> 'HKLM\\x'."""
    p = str(path).replace("/", "\\").strip()
    hive, _, rest = p.partition("\\")
    hive = _HIVE_ALIASES.get(hive.rstrip(":").upper(), hive.rstrip(":").upper())
    return hive + "\\" + rest.strip("\\")


def key_id(path: str, name: str) -> str:
    return "reg|" + canon(path).lower() + "|" + str(name).lower()


def _root_sub(path: str) -> tuple[Any, str]:
    c = canon(path)
    hive, _, sub = c.partition("\\")
    if winreg is None:
        raise OSError("winreg unavailable")
    root = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}.get(hive)
    if root is None:
        raise OSError(f"unsupported hive {hive}")
    return root, sub


def _jsonable(value: Any, typ: str) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def reg_get(path: str, name: str) -> dict[str, Any]:
    """{'exists': bool|None, 'value': ..., 'type': 'DWORD'|...}; exists=None means unreadable."""
    try:
        root, sub = _root_sub(path)
        with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            val, typ = winreg.QueryValueEx(k, name)
            tname = TYPE_NAMES.get(typ, str(typ))
            return {"exists": True, "value": _jsonable(val, tname), "type": tname}
    except FileNotFoundError:
        return {"exists": False, "value": None, "type": None}
    except OSError as exc:
        return {"exists": None, "value": None, "type": None, "error": str(exc)}


def reg_set(path: str, name: str, value: Any, typ: str = "DWORD") -> None:
    typ = (typ or "DWORD").upper()
    code = TYPE_CODES[typ]
    if typ == "DWORD":
        value = int(value) & 0xFFFFFFFF
    elif typ == "QWORD":
        value = int(value) & 0xFFFFFFFFFFFFFFFF
    elif typ in ("SZ", "EXPAND_SZ"):
        value = "" if value is None else str(value)
    elif typ == "MULTI_SZ":
        value = [str(x) for x in (value or [])]
    elif typ == "BINARY":
        value = bytes.fromhex(value) if isinstance(value, str) else bytes(value or b"")
    root, sub = _root_sub(path)
    with winreg.CreateKeyEx(root, sub, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, name, 0, code, value)


def reg_delete(path: str, name: str) -> None:
    root, sub = _root_sub(path)
    try:
        with winreg.OpenKey(root, sub, 0, winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.DeleteValue(k, name)
    except FileNotFoundError:
        pass


def reg_apply_state(path: str, name: str, state: dict[str, Any], default_type: str = "DWORD") -> None:
    """Make a value match a state dict {'exists', 'value', 'type'}."""
    if state.get("exists"):
        reg_set(path, name, state.get("value"), state.get("type") or default_type)
    else:
        reg_delete(path, name)


def subkeys(path: str) -> list[str]:
    out: list[str] = []
    try:
        root, sub = _root_sub(path)
        with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            i = 0
            while True:
                try:
                    out.append(winreg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
    except OSError:
        pass
    return out


def same_value(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if not a or not b:
        return False
    if bool(a.get("exists")) != bool(b.get("exists")):
        return False
    if not a.get("exists"):
        return True
    va, vb = a.get("value"), b.get("value")
    try:
        return int(va) == int(vb)  # "1" vs 1 vs dword 1
    except (TypeError, ValueError):
        return str(va) == str(vb)


# --------------------------------------------------------------------------- .reg export parser
def _read_reg_text(file: Path) -> str:
    raw = Path(file).read_bytes()
    if raw.startswith(codecs.BOM_UTF16_LE):
        return raw.decode("utf-16")
    if raw.startswith(codecs.BOM_UTF8):
        return raw[3:].decode("utf-8", "replace")
    try:
        return raw.decode("mbcs")
    except (LookupError, UnicodeDecodeError):
        return raw.decode("latin-1")


def _unescape_reg_string(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s)


def _hex_bytes(s: str) -> bytes:
    s = s.replace(",", "").replace(" ", "").replace("\\", "")
    try:
        return bytes.fromhex(s)
    except ValueError:
        return b""


def parse_reg_file(file: Path | str) -> dict[str, dict[str, dict[str, Any]]]:
    """Parse a .reg export -> {canon_key_lower: {value_name_lower: state}}."""
    text = _read_reg_text(Path(file))
    lines: list[str] = []
    buf = ""
    for line in text.splitlines():
        s = line.rstrip()
        if buf:
            s = s.lstrip()
        if s.endswith("\\") and not s.startswith("[") and ("hex" in (buf + s).split("=", 1)[-1][:12] or buf):
            buf += s[:-1]
            continue
        lines.append(buf + s)
        buf = ""
    if buf:
        lines.append(buf)

    data: dict[str, dict[str, dict[str, Any]]] = {}
    cur: str | None = None
    vre = re.compile(r'^"((?:[^"\\]|\\.)*)"=(.*)$')
    for s in lines:
        if s.startswith("[") and s.endswith("]"):
            if s.startswith("[-"):
                cur = None
                continue
            cur = canon(s[1:-1]).lower()
            data.setdefault(cur, {})
            continue
        if cur is None:
            continue
        m = vre.match(s)
        if m:
            name, rhs = _unescape_reg_string(m.group(1)), m.group(2).strip()
        elif s.startswith("@="):
            name, rhs = "", s[2:].strip()
        else:
            continue
        st: dict[str, Any] | None = None
        if rhs.startswith('"') and rhs.endswith('"'):
            st = {"exists": True, "value": _unescape_reg_string(rhs[1:-1]), "type": "SZ"}
        elif rhs.lower().startswith("dword:"):
            st = {"exists": True, "value": int(rhs[6:], 16), "type": "DWORD"}
        elif rhs.lower().startswith("hex(b):"):
            b = _hex_bytes(rhs[7:])
            st = {"exists": True, "value": int.from_bytes(b[:8].ljust(8, b"\0"), "little"), "type": "QWORD"}
        elif rhs.lower().startswith("hex(2):"):
            st = {"exists": True, "value": _hex_bytes(rhs[7:]).decode("utf-16-le", "replace").rstrip("\0"), "type": "EXPAND_SZ"}
        elif rhs.lower().startswith("hex(7):"):
            parts = _hex_bytes(rhs[7:]).decode("utf-16-le", "replace").split("\0")
            st = {"exists": True, "value": [p for p in parts if p], "type": "MULTI_SZ"}
        elif rhs.lower().startswith("hex:"):
            st = {"exists": True, "value": _hex_bytes(rhs[4:]).hex(), "type": "BINARY"}
        if st is not None:
            data[cur][name.lower()] = st
    return data


def reg_lookup(data: dict[str, dict[str, dict[str, Any]]], path: str, name: str) -> dict[str, Any] | None:
    """State of a value in parsed export data; None if the key itself was not exported."""
    key = canon(path).lower()
    if key not in data:
        return None
    return data[key].get(name.lower(), {"exists": False, "value": None, "type": None})
