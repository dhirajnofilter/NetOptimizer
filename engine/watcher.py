"""Automatic gaming profile.

A tiny background process, started at logon by a scheduled task (elevated, no UAC prompt), that
switches Game Mode on when a game starts and off when it closes. Idle cost: one process-list
snapshot every 3 seconds. The session itself runs inside this process (guardian.run_session), so
everything Game Mode does is restored the same way as a manual session.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import time
from typing import Any

from . import games, guardian, tasks, winapi
from .util import CREATE_NO_WINDOW, ROOT, STATE, log, now, read_json, run, write_json

TASK = "NetOptimizer_AutoGaming"
STATE_FILE = STATE / "watcher.json"
STOP_FILE = STATE / "watcher.stop"
AUTO_FILE = STATE / "autogaming.json"
SETTINGS_FILE = STATE / "settings.json"
WLOG = "watcher.log"
POLL_S = 3.0
REFRESH_S = 6 * 3600
MUTEX = "Local\\NetOptimizerWatcher"


def _say(msg: str) -> None:
    log(msg, WLOG)


def enabled() -> bool:
    d = read_json(AUTO_FILE)
    return bool(isinstance(d, dict) and d.get("enabled"))


def status() -> dict[str, Any]:
    st = read_json(STATE_FILE)
    st = st if isinstance(st, dict) else {}
    return {**st, "enabled": enabled(), "running": winapi.pid_alive(st.get("pid"))}


def _mutex() -> tuple[Any, bool]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    h = k32.CreateMutexW(None, False, MUTEX)
    return h, ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def _triggers() -> dict[str, str]:
    cat = games.catalog()
    return {p.lower(): p for p in games.trigger_processes(cat, guardian._settings())}


def _trusted() -> set[str]:
    """Programs that always count, even if they were already running: built-in games and ones you added."""
    return {p.lower() for p in games.all_processes(games.catalog())} | \
           {x.lower() for x in guardian._settings().get("extra_games") or []}


def _inputs() -> tuple[float, float]:
    """Changes whenever the game list can change: programs you added or ignored (settings), or a new
    discovery scan (Detected games > R)."""
    out = []
    for f in (SETTINGS_FILE, games.DISCOVERED):
        try:
            out.append(f.stat().st_mtime)
        except OSError:
            out.append(0.0)
    return out[0], out[1]


def run_watch() -> int:
    """Body of the watcher process (pythonw, started by the logon task)."""
    h, already = _mutex()
    if already:
        return 0
    try:
        STOP_FILE.unlink()
    except OSError:
        pass
    me: dict[str, Any] = {"pid": os.getpid(), "started": now(), "phase": "watching", "game": None, "sessions": 0}
    write_json(STATE_FILE, me)
    _say("watcher started")
    try:
        done = guardian.cleanup()  # leftovers from a crash / shutdown mid-game
        if done:
            _say("startup cleanup: " + "; ".join(done))
    except Exception as exc:
        _say(f"startup cleanup failed: {exc}")
    inputs = _inputs()
    trig = _triggers()
    _say(f"watching {len(trig)} game programs")
    t_refresh = time.time()
    # Discovered programs that are already running at logon are probably always-on tools, not
    # games: ignore them until they restart. Built-in games and ones you added always count.
    trusted = _trusted()
    table = winapi.process_table()
    suppressed: set[str] = {p for p in trig if p in table and p not in trusted}
    if suppressed:
        _say("already running at start, ignored until restarted: " + ", ".join(sorted(suppressed)))
    manual = False  # a Game Mode session this watcher did not start (started by hand) is running
    try:
        while not STOP_FILE.exists():
            if time.time() - t_refresh > REFRESH_S:
                games.discover()
                t_refresh = time.time()
                inputs = (0.0, 0.0)  # reload below
            if _inputs() != inputs:  # you added/ignored a program, or the games were scanned again
                inputs = _inputs()
                old, trig, trusted = trig, _triggers(), _trusted()
                if set(trig) != set(old):
                    _say(f"game list changed: watching {len(trig)} game programs")
                    # same rule as at logon: a newly listed program that is already running counts
                    # only after it restarts, unless it is a built-in game or one you added
                    table = winapi.process_table()
                    late = {p for p in trig if p not in old and p in table and p not in trusted}
                    if late:
                        suppressed |= late
                        _say("already running, ignored until restarted: " + ", ".join(sorted(late)))
            table = winapi.process_table()
            running = [p for p in trig if p in table]
            suppressed &= set(running)  # a suppressed game that closed is armed again
            gs = guardian.status()
            if gs.get("active") or gs.get("cleaning"):
                manual = manual or bool(gs.get("active"))
            else:
                if manual:
                    manual = False
                    if running and (guardian.last_session() or {}).get("reason") in ("stopped", "error"):
                        # a session started by hand was stopped (or failed) while the game runs: same
                        # rule as for our own sessions, don't start again until this game is closed
                        suppressed |= set(running)
                        _say("Game Mode was stopped while the game runs: waiting until it is closed")
                todo = [p for p in running if p not in suppressed]
                if todo:
                    game = trig[todo[0]]
                    _say(f"game started: {game}")
                    me.update(phase="session", game=game, sessions=me["sessions"] + 1, since=now())
                    write_json(STATE_FILE, me)
                    reason = guardian.run_session(guardian._settings().get("gm_mode") or "soft", None, 1, auto=True)
                    if reason == "busy":
                        # a session started by hand got there first: it owns Game Mode, nothing to do
                        _say("Game Mode is already running - no second session started")
                        me.update(phase="watching", game=None, sessions=me["sessions"] - 1)
                    else:
                        _say(f"session ended: {reason}")
                        if reason in ("stopped", "error"):
                            # stopped by you (or failed): don't start again until this game is closed
                            table = winapi.process_table()
                            suppressed |= {p for p in trig if p in table}
                        me.update(phase="watching", game=None, last_reason=reason, last_end=now())
                    write_json(STATE_FILE, me)
                    trig = _triggers()
            time.sleep(POLL_S)
    except Exception as exc:
        _say(f"watcher error: {exc}")
    finally:
        try:
            STATE_FILE.unlink()
        except OSError:
            pass
        _say("watcher stopped")
        if h:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(h))
    return 0


def _spawn() -> bool:
    flags = 0x00000008 | 0x00000200 | CREATE_NO_WINDOW
    try:
        subprocess.Popen([guardian.python_gui(), str(ROOT / "netopt.py"), "--watch"], creationflags=flags, close_fds=True,
                         cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def install() -> tuple[bool, str]:
    if not winapi.is_admin():
        return False, "Administrator rights are required."
    ok, msg = tasks.register(TASK, guardian.python_gui(), f'"{ROOT / "netopt.py"}" --watch', str(ROOT))
    if not ok:
        return False, f"Could not create the logon task: {msg}"
    write_json(AUTO_FILE, {"enabled": True, "since": now()})
    if not status()["running"]:
        if not tasks.start(TASK):
            _spawn()
        for _ in range(40):
            time.sleep(0.25)
            if status()["running"]:
                break
    if status()["running"]:
        return True, "Automatic gaming profile is ON: it starts by itself whenever a game runs."
    return True, "Automatic gaming profile is ON (the watcher starts at your next logon)."


def uninstall() -> tuple[bool, str]:
    st = status()
    STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    STOP_FILE.write_text(now(), encoding="utf-8")
    gs = guardian.status()
    if gs.get("active") and gs.get("auto"):
        guardian.stop()
    for _ in range(40):
        if not status()["running"]:
            break
        time.sleep(0.25)
    if status()["running"] and st.get("pid"):
        run(["taskkill", "/PID", str(int(st["pid"])), "/F"], timeout=15)  # our own watcher process
        guardian.cleanup()
    removed = tasks.delete(TASK)
    write_json(AUTO_FILE, {"enabled": False, "since": now()})
    try:
        STOP_FILE.unlink()
    except OSError:
        pass
    if not removed:
        return False, f"Watcher stopped, but the logon task '{TASK}' could not be deleted (Task Scheduler)."
    return True, "Automatic gaming profile is OFF."
