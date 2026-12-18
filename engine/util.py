"""Shared paths, JSON helpers, subprocess helpers and logging."""

from __future__ import annotations

import datetime as _dt
import ipaddress
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Sequence

VERSION = "2.1.0"
APP = "NetOptimizer"

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "engine"
CONFIG = ROOT / "config"
STATE = ROOT / "state"
BACKUPS = ROOT / "backups"
LOGS = ROOT / "logs"

IS_WIN = os.name == "nt"
_OEM = "oem" if IS_WIN else "utf-8"
CREATE_NO_WINDOW = 0x08000000


def ensure_dirs() -> None:
    for d in (STATE, BACKUPS, LOGS):
        d.mkdir(parents=True, exist_ok=True)


def read_json(path: Path | str, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path: Path | str, data: Any) -> None:
    """Atomic JSON write (temp file + replace) so a crash never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str, name: str = "netopt.log") -> None:
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        p = LOGS / name
        if p.exists() and p.stat().st_size > 2_000_000:
            p.replace(p.with_suffix(".old.log"))
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"[{now()}] {msg}\n")
    except OSError:
        pass


def run(cmd: Sequence[str] | str, timeout: float = 60.0, encoding: str = _OEM) -> tuple[int, str, str]:
    """Run a process without a console window. Never raises; returns (rc, stdout, stderr)."""
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if IS_WIN else 0,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:.0f}s"
    except OSError as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout.decode(encoding, "replace"), p.stderr.decode(encoding, "replace")


def run_ps_file(script: Path | str, args: Sequence[str] = (), timeout: float = 120.0) -> tuple[int, str, str]:
    cmd = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(script), *args,
    ]
    return run(cmd, timeout=timeout, encoding="utf-8")


_PS_PRELUDE = ("$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
               "try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch {}\n")


def run_ps_text(script: str, timeout: float = 120.0) -> tuple[int, str, str]:
    """Run a PowerShell script given as text (written to a temp .ps1, UTF-8 with BOM, then deleted)."""
    tmp_dir = STATE / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="ps_", suffix=".ps1", dir=str(tmp_dir))
    os.close(fd)
    path = Path(tmp)
    try:
        path.write_text(_PS_PRELUDE + script, encoding="utf-8-sig")
        return run_ps_file(path, timeout=timeout)
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def ps_quote(s: Any) -> str:
    """Single-quoted PowerShell string literal."""
    return "'" + str(s).replace("'", "''") + "'"


def extract_json(text: str) -> Any:
    """Parse the first JSON object/array in text (tolerates warnings printed before it)."""
    text = text.strip()
    for opener in ("{", "["):
        i = text.find(opener)
        if i >= 0:
            try:
                return json.loads(text[i:])
            except ValueError:
                continue
    return None


def ip_kind(ip: str | None) -> str:
    """Classify an IPv4 address: lan | cgnat | public | invalid."""
    if not ip:
        return "invalid"
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return "invalid"
    if a in ipaddress.ip_network("100.64.0.0/10"):
        return "cgnat"
    if a.is_private or a.is_link_local or a.is_loopback:
        return "lan"
    return "public"


def fmt_ms(v: Any, digits: int = 1) -> str:
    if v is None:
        return "--"
    try:
        return f"{float(v):.{digits}f}"
    except (TypeError, ValueError):
        return "--"
