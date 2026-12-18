"""Game Mode simulation harness.

Runs the real guardian / watcher code, in as many processes as the real thing uses, with every
network or system change replaced by a fake that only appends a line to <base>/fx.log. All state and
log files go to <base>, never to the real state\\ and logs\\ folders. Anything that would run a real
command (netsh, sc, PowerShell, Task Scheduler) hits a tripwire instead: it is logged as TRIPWIRE and
raises, so the tests fail loudly.

    python tests/guardian_sim.py watcher <base>          # the automatic-profile watcher
    python tests/guardian_sim.py start <base> <mode>     # what Game Mode > 1 / 3 does (prints JSON)
    python tests/guardian_sim.py stop <base>             # what Game Mode > 4 does (prints JSON)
    python tests/guardian_sim.py session <base> ...      # the detached session process start() spawns

The fake game is "running" while <base>/game_running exists; the file lists the running program
names (FakeGame.exe if empty). Programs in <base>/state/settings.json "extra_games" and in the fake
discovery list <base>/state/games_discovered.json count as games too. SIM_ROOT (optional) points at
another copy of the project, e.g. the code before a fix, to run the same scenarios against it.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HARNESS = Path(__file__).resolve()
ROOT = Path(os.environ.get("SIM_ROOT") or HARNESS.parent.parent)
sys.path.insert(0, str(ROOT))

GAME = "FakeGame.exe"
WIFI_GUID = "{00000000-0000-0000-0000-00000000F1F1}"
CATALOG_DELAY_S = 1.0  # the real games.catalog() takes 1-8 s (guardian.log, 2026-12-17)

BASE = Path(".")


def fx(event: str) -> None:
    """Journal of every change the real code would have made to this PC."""
    with open(BASE / "fx.log", "a", encoding="utf-8") as fh:
        fh.write(f"{time.time():.3f} {os.getpid()} {event}\n")


def _tripwire(what: str):
    def trip(*args: Any, **kw: Any) -> Any:
        fx(f"TRIPWIRE {what} {args!r}"[:300])
        raise RuntimeError(f"simulation tried to run a real command: {what}")
    return trip


class FakeWlan:
    """Stands in for winapi.WlanClient: one connected Wi-Fi interface."""

    def __init__(self) -> None:
        self.held = False

    def interfaces(self) -> list[dict[str, Any]]:
        return [{"guid": WIFI_GUID, "description": "Fake Wi-Fi", "state": "connected"}]

    def set_bool(self, guid: str, opcode: int, value: bool) -> int:
        fx(f"wlan_set {opcode}={int(value)}")
        self.held = True
        return 0

    def close(self) -> None:
        if self.held:
            fx("wlan_release")
        self.held = False


class _SubprocessShim:
    """guardian.subprocess: the detached '--guardian-run' child becomes a harness 'session' process."""
    DEVNULL = subprocess.DEVNULL

    @staticmethod
    def Popen(args: list[str], **kw: Any) -> subprocess.Popen:
        args = list(args)
        if "--guardian-run" not in args:
            return _tripwire("Popen")(args)
        rest = args[args.index("--guardian-run") + 1:]
        kw["stderr"] = open(BASE / "session.err", "ab")
        return subprocess.Popen([sys.executable, str(HARNESS), "session", str(BASE)] + rest, **kw)


def setup(base: Path | str) -> None:
    """Point every Game Mode file at <base> and install the fakes, in this process."""
    global BASE
    BASE = Path(base)
    from engine import games, guardian, shaper, system, tasks, util, watcher, winapi

    state, logs = BASE / "state", BASE / "logs"
    state.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    util.STATE, util.LOGS = state, logs  # util.log() reads LOGS when it is called
    guardian.STATE = state
    guardian.STATE_FILE = state / "guardian.json"
    guardian.STOP_FILE = state / "guardian.stop"
    guardian.LAST_FILE = state / "guardian_last.json"
    guardian.LEGACY_FILE = logs / "guardian_active.json"
    if hasattr(guardian, "LOCK_FILE"):
        guardian.LOCK_FILE = state / "guardian.lock"
    if hasattr(guardian, "POLL_S"):
        guardian.POLL_S = 0.2
    guardian.GRACE_S = 1.0
    watcher.STATE_FILE = state / "watcher.json"
    watcher.STOP_FILE = state / "watcher.stop"
    watcher.AUTO_FILE = state / "autogaming.json"
    watcher.POLL_S = 0.2
    if hasattr(watcher, "SETTINGS_FILE"):
        watcher.SETTINGS_FILE = state / "settings.json"
    shaper.MARKER = state / "shaper_active.json"
    shaper.CAL_FILE = state / "shaper.json"
    games.DISCOVERED = state / "games_discovered.json"

    # tripwires: nothing may reach the real system
    guardian.run = _tripwire("guardian.run")
    shaper.run_ps_text = _tripwire("shaper.run_ps_text")
    system.run_ps_file = _tripwire("system.run_ps_file")
    util.run = _tripwire("util.run")
    util.run_ps_text = _tripwire("util.run_ps_text")
    for name in ("register", "delete", "start"):
        if hasattr(tasks, name):
            setattr(tasks, name, _tripwire(f"tasks.{name}"))
    guardian.subprocess = _SubprocessShim
    watcher.subprocess = _SubprocessShim

    # the fake game
    def catalog() -> dict[str, Any]:
        time.sleep(CATALOG_DELAY_S)
        return {}

    def settings() -> dict[str, Any]:
        d: dict[str, Any] = {"gm_mode": "soft"}
        try:
            d.update(json.loads((state / "settings.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        return d

    def discovered() -> list[str]:
        try:
            return [g["exe"] for g in json.loads(games.DISCOVERED.read_text(encoding="utf-8"))["games"]]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def process_table() -> dict[str, list[int]]:
        try:
            names = (BASE / "game_running").read_text(encoding="utf-8").split()
        except OSError:
            return {}
        return {n.lower(): [1] for n in names or [GAME]}

    games.catalog = catalog
    games.trigger_processes = lambda cat, settings=None: [GAME] + list((settings or {}).get("extra_games") or []) + discovered()
    games.all_processes = lambda cat: [GAME]
    games.discover = lambda *a, **k: None
    games.riot_install = lambda: {}
    winapi.process_table = process_table
    winapi.is_admin = lambda: True
    winapi.WlanClient = FakeWlan
    watcher._mutex = lambda: (None, False)  # the real watcher on this PC holds the real mutex
    guardian._settings = settings
    system.audit = lambda: {"adapters": [{"guid": WIFI_GUID, "name": "Wi-Fi"}]}

    # the fake system changes
    def apply(cap_bps: int, exempt: list[str]) -> tuple[bool, str, list[str]]:
        fx(f"shaper_apply {cap_bps}")
        shaper.MARKER.write_text("{}", encoding="utf-8")
        return True, "active", []

    def remove() -> int:
        fx("shaper_remove")
        try:
            shaper.MARKER.unlink()
        except OSError:
            pass
        return 1

    def stop_services(names: list[str]) -> list[str]:
        flag = BASE / "services_paused"
        if flag.exists():
            return []  # already stopped (by another session)
        flag.write_text("DoSvc", encoding="utf-8")
        fx("services_pause DoSvc")
        return ["DoSvc"]

    def start_services(names: list[str]) -> None:
        if names:
            fx("services_resume " + ",".join(names))
            try:
                (BASE / "services_paused").unlink()
            except OSError:
                pass

    def autoconf(name: str, enabled: bool) -> bool:
        fx(f"autoconf {name} {'on' if enabled else 'off'}")
        return True

    shaper.pacer_ok = lambda state: True
    shaper.session_cap = lambda state, settings: (50_000_000, "50 Mbps (simulated)")
    shaper.apply = apply
    shaper.remove = remove
    shaper.add_exemptions = lambda exes: (fx("shaper_exempt " + ",".join(exes)), [])[1]
    guardian._stop_services = stop_services
    guardian._start_services = start_services
    guardian._autoconf = autoconf
    guardian._task = lambda create: fx("cleanup_task " + ("add" if create else "del"))


def main(argv: list[str]) -> int:
    role, base = argv[0], Path(argv[1])
    setup(base)
    from engine import guardian, watcher
    if role == "watcher":
        return watcher.run_watch()
    if role == "session":
        opts = dict(zip(argv[2::2], argv[3::2]))
        kw = {"token": opts["--token"]} if "--token" in opts and "token" in inspect.signature(guardian.run_session).parameters else {}
        guardian.run_session(opts.get("--mode", "soft"), opts.get("--launch"), int(opts.get("--idle", "20")), **kw)
        return 0
    if role == "start":
        ok, msg = guardian.start(argv[2], None, 1)
        print(json.dumps({"ok": ok, "msg": msg}))
        return 0
    if role == "stop":
        print(json.dumps({"ok": guardian.stop()}))
        return 0
    raise SystemExit(f"unknown role {role}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
