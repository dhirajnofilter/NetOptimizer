"""Game Mode (the gaming profile): runs while you play, then restores everything by itself.

While on:
  * Upload shaper - background uploads are capped just below your line's upload speed so they can
    never fill the modem queue; games (and optionally voice chat) bypass the cap. Session-only QoS
    policies: never written to disk, gone after a reboot. See shaper.py.
  * Wi-Fi soft lock - WLAN API 'background scan off' + 'streaming mode' on the connected Wi-Fi
    interface. Owned by our WLAN handle, so Windows reverts them automatically if this process exits.
  * Background download services paused (Delivery Optimization, BITS, OEM agents); only the ones
    that were running are restarted afterwards.
  * Strong lock (optional) - also disables WLAN AutoConfig on the interface. Persistent, so it is
    protected three ways: restored on exit, auto-healed if Wi-Fi drops, and a run-at-logon cleanup
    task in case the PC is shut down mid-game.

Started manually (detached pythonw process) or automatically by the watcher (watcher.py) when a
game starts. A session ends when the game has been closed for GRACE_S seconds.

Only one session can own Game Mode: it must take LOCK_FILE before it changes anything, and a second
start (manual or automatic) that finds the lock taken changes nothing and returns "busy". So the
shaper, the Wi-Fi locks and the paused services are applied and restored exactly once.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

try:
    import msvcrt
except ImportError:  # not Windows
    msvcrt = None  # type: ignore[assignment]
    import fcntl

from . import games, shaper, system, tasks, winapi
from .util import LOGS, ROOT, STATE, CREATE_NO_WINDOW, log, now, read_json, run, write_json

STATE_FILE = STATE / "guardian.json"
STOP_FILE = STATE / "guardian.stop"
LAST_FILE = STATE / "guardian_last.json"
LOCK_FILE = STATE / "guardian.lock"
LEGACY_FILE = LOGS / "guardian_active.json"
TASK_NAME = "NetOptimizer_GameModeCleanup"
GLOG = "guardian.log"
GRACE_S = 15.0
POLL_S = 2.0
LOCK_BYTE = 1 << 20  # the OS lock covers one byte far past the owner record, so others can still read the record


def _say(msg: str) -> None:
    log(msg, GLOG)


def _settings() -> dict[str, Any]:
    s = read_json(STATE / "settings.json", {})
    return s if isinstance(s, dict) else {}


# --------------------------------------------------------------------------- single-owner lock
def _byte_lock(fd: int, on: bool) -> None:
    """Take (non-blocking) or drop the OS lock on LOCK_FILE. Raises OSError if another process holds it."""
    os.lseek(fd, LOCK_BYTE, os.SEEK_SET)
    if msvcrt:
        msvcrt.locking(fd, msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
    else:
        fcntl.lockf(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if on else fcntl.LOCK_UN, 1, LOCK_BYTE)


class _Lock:
    """Game Mode owner lock. Windows holds a byte-range lock on LOCK_FILE for as long as the owner's
    handle is open and releases it if the process dies, so taking it is atomic and a crash never leaves
    it stuck. The file also holds the owner record (pid, process start time, token, auto, mode) that
    status() reads and checks with a pid-alive test. The file is never deleted (deleting a lock file
    lets two processes lock two different files); an empty file means no owner."""

    def __init__(self, fd: int) -> None:
        self.fd: int | None = fd

    @classmethod
    def acquire(cls, owner: dict[str, Any]) -> "_Lock | None":
        """None if another process owns Game Mode. Raises OSError if the lock file cannot be used."""
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(LOCK_FILE), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        try:
            _byte_lock(fd, True)
        except OSError:
            os.close(fd)
            return None
        lk = cls(fd)
        try:
            data = json.dumps(owner).encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, data)
            os.ftruncate(fd, len(data))
        except OSError:
            lk.release()
            raise
        return lk

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            os.ftruncate(fd, 0)  # no owner
        except OSError:
            pass
        try:
            _byte_lock(fd, False)
        except OSError:
            pass
        os.close(fd)


def _me(**extra: Any) -> dict[str, Any]:
    pid = os.getpid()
    return {"pid": pid, "ptime": winapi.process_start(pid), "started": now(), **extra}


def _alive(rec: dict[str, Any]) -> bool:
    """Is the process that wrote rec still running (and not a newer process that got the same pid)?"""
    pid = rec.get("pid")
    if not winapi.pid_alive(pid):
        return False
    t0 = winapi.process_start(pid)
    if t0 is None:
        return True
    if rec.get("ptime") is not None:
        return abs(t0 - float(rec["ptime"])) < 0.01
    try:  # record of the previous version: no ptime, only the start time
        started = time.mktime(time.strptime(str(rec.get("started")), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return True
    return t0 <= started + 2.0


def _owner() -> dict[str, Any] | None:
    """The live owner record from LOCK_FILE, or None (free, or its process is gone)."""
    for _ in range(4):
        try:
            raw = LOCK_FILE.read_bytes()
        except OSError:
            return None
        if not raw.strip():
            return None
        try:
            rec = json.loads(raw.decode("utf-8"))
        except ValueError:
            time.sleep(0.05)  # being written right now
            continue
        return rec if isinstance(rec, dict) and _alive(rec) else None
    return None


def _describe(st: dict[str, Any]) -> str:
    g = f", {st['game']}" if st.get("game") else ""
    return f"{'automatic' if st.get('auto') else 'started by hand'}, {st.get('mode') or 'soft'} lock{g}"


def _clear_stop() -> None:
    try:
        STOP_FILE.unlink()
    except OSError:
        pass


def _stop_requested(token: str) -> bool:
    """A stop request for this session. One aimed at another session (token mismatch) is ignored."""
    if not STOP_FILE.exists():
        return False
    d = read_json(STOP_FILE)
    return not (isinstance(d, dict) and d.get("token") and d.get("token") != token)


def status() -> dict[str, Any]:
    """Game Mode as seen from any process. active: a session owns Game Mode. cleaning: a job that must
    not overlap a session holds the lock instead (task: "cleanup" or "calibration")."""
    legacy = LEGACY_FILE.exists()
    st = read_json(STATE_FILE)
    st = st if isinstance(st, dict) else None
    own = _owner()
    if own and own.get("cleanup"):
        return {"active": False, "cleaning": True, "task": own.get("task") or "cleanup", "stale": False, "legacy": legacy}
    if own:
        info = st if st and st.get("token") == own.get("token") else {}
        return {**own, **info, "active": True, "stale": legacy, "legacy": legacy}
    if st and not st.get("token") and _alive(st):
        # session of the previous version (no lock), e.g. in a watcher started before the update
        return {**st, "active": True, "stale": legacy, "legacy": legacy}
    if st:
        return {**st, "active": False, "stale": True, "legacy": legacy}
    return {"active": False, "stale": legacy, "legacy": legacy}


def _settle(wait: float = 30.0) -> dict[str, Any]:
    """status(), after waiting out a cleanup() that is running in another process (a few seconds; a
    calibration takes longer and is not waited for)."""
    t0 = time.time()
    st = status()
    while st.get("cleaning") and st.get("task") == "cleanup" and time.time() - t0 < wait:
        time.sleep(0.25)
        st = status()
    return st


TASK_TEXT = {"cleanup": "cleaning up after an earlier session", "calibration": "the upload shaper is being calibrated"}


def reserve(task: str) -> "_Lock | None":
    """Hold Game Mode's owner lock for a job that must not overlap a session, such as the shaper
    calibration (both create and delete the same QoS policies). While it is held, no session starts:
    the watcher waits, start() refuses. None if a session or another job holds it. Call release()."""
    try:
        return _Lock.acquire(_me(token=task, cleanup=True, task=task))
    except OSError as exc:
        _say(f"{task}: could not open {LOCK_FILE.name}: {exc}")
        return None


def python_gui() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def _session_cmd(mode: str, launch: str | None, idle_minutes: int, token: str) -> list[str]:
    args = [python_gui(), str(ROOT / "netopt.py"), "--guardian-run", "--mode", mode, "--idle", str(idle_minutes),
            "--token", token]
    if launch:
        args += ["--launch", launch]
    return args


def start(mode: str = "soft", launch: str | None = None, idle_minutes: int = 20) -> tuple[bool, str]:
    st = _settle()
    if st.get("active"):
        return False, f"Game Mode is already running ({_describe(st)}). Stop it first to start it another way."
    if st.get("cleaning"):
        return False, f"Game Mode cannot start right now: {TASK_TEXT.get(st.get('task') or '', 'busy')}. Try again in a moment."
    if st.get("stale"):
        cleanup()
    if not winapi.is_admin():
        return False, "Administrator rights are required."
    token = uuid.uuid4().hex
    flags = 0x00000008 | 0x00000200 | CREATE_NO_WINDOW  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    try:
        proc = subprocess.Popen(_session_cmd(mode, launch, idle_minutes, token), creationflags=flags, close_fds=True,
                                cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as exc:
        return False, f"Could not start Game Mode: {exc}"
    for _ in range(80):
        time.sleep(0.25)
        s = status()
        if s.get("active") and s.get("token") == token:
            if s.get("phase") in ("watching", "playing"):
                return True, "Game Mode is active."
            if s.get("phase") == "failed":
                return False, s.get("error", "Game Mode failed to start.")
        elif proc.poll() is not None:  # our session process has exited
            last = read_json(LAST_FILE)
            if isinstance(last, dict) and last.get("token") == token:
                ev = "; ".join(e.split(" ", 1)[-1] for e in (last.get("events") or [])[-2:])
                return False, last.get("error") or f"Game Mode ended immediately ({ev or 'no details'})."
            if s.get("active"):  # another session took Game Mode first; ours changed nothing
                return False, f"Game Mode is already running ({_describe(s)}). Stop it first to start it another way."
            return False, "Game Mode did not start (see logs\\guardian.log)."
    s = status()
    return bool(s.get("active") and s.get("token") == token), "Game Mode started (still initialising)."


def last_session() -> dict[str, Any] | None:
    st = read_json(LAST_FILE)
    return st if isinstance(st, dict) else None


def stop(wait: float = 20.0) -> bool:
    st = _settle()
    if st.get("active"):
        write_json(STOP_FILE, {"token": st.get("token"), "pid": st.get("pid"), "at": now()})
        t0 = time.time()
        while time.time() - t0 < wait:
            if not status().get("active"):
                break
            time.sleep(0.3)
    if status().get("stale") or STATE_FILE.exists():
        cleanup()
    if status().get("active"):
        return False
    _clear_stop()  # nothing is running: a stop request left on disk would end the next session at once
    return True


def _start_services(names: list[str]) -> None:
    for n in names:
        run(["sc", "start", n], timeout=20)


def _stop_services(names: list[str]) -> list[str]:
    stopped = []
    for n in names:
        rc, out, _ = run(["sc", "query", n], timeout=10)
        if rc != 0 or "RUNNING" not in out.upper():
            continue
        rc2, out2, err2 = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                               f"Stop-Service -Name '{n}' -Force -ErrorAction Stop"], timeout=30)
        if rc2 == 0:
            stopped.append(n)
        else:
            _say(f"could not stop {n}: {(err2 or out2).strip()[:200]}")
    return stopped


def _autoconf(iface_name: str, enabled: bool) -> bool:
    rc, out, err = run(f'netsh wlan set autoconfig enabled={"yes" if enabled else "no"} interface="{iface_name}"', timeout=20)
    return rc == 0


def _task(create: bool) -> None:
    if create:
        ok, msg = tasks.register(TASK_NAME, python_gui(), f'"{ROOT / "netopt.py"}" --guardian-cleanup', str(ROOT))
        if not ok:
            _say(f"could not register cleanup task: {msg}")
    else:
        tasks.delete(TASK_NAME)


def cleanup() -> list[str]:
    """Undo anything a previous (crashed / killed / v1) Game Mode session left behind. Does nothing
    while a live session owns Game Mode: that session restores its own changes."""
    try:
        lk = _Lock.acquire(_me(token="cleanup", cleanup=True))
    except OSError as exc:
        _say(f"cleanup skipped: could not open {LOCK_FILE.name}: {exc}")
        return []
    if lk is None:
        return []
    try:
        return _cleanup_locked()
    finally:
        lk.release()


def _cleanup_locked() -> list[str]:
    done: list[str] = []
    live = False
    for f in (STATE_FILE, LEGACY_FILE):
        st = read_json(f)
        if not isinstance(st, dict):
            continue
        if f == STATE_FILE and not st.get("token") and _alive(st):
            live = True
            continue  # a live session of the previous version (no lock) cleans up after itself
        names = st.get("strong_locked") or ([st["wifi_name"]] if st.get("wifi_name") else [])
        for n in names:
            if _autoconf(n, True):
                done.append(f"WLAN AutoConfig re-enabled on '{n}'")
        svcs = st.get("paused_services") or []
        if svcs:
            _start_services(svcs)
            done.append("Restarted services: " + ", ".join(svcs))
        try:
            f.unlink()
        except OSError:
            pass
    if not live and shaper.maybe_leftover():
        n = shaper.remove()
        done.append(f"Removed {n} leftover upload-shaper polic{'y' if n == 1 else 'ies'}")
    if not live:
        _task(False)
    try:
        STOP_FILE.unlink()
    except OSError:
        pass
    if done:
        _say("cleanup: " + "; ".join(done))
    return done


def _start_shaper(st: dict[str, Any], state: dict[str, Any], settings: dict[str, Any], running: list[str],
                  event: Callable[[str], None]) -> None:
    if not settings.get("shaper_on", True):
        event("Upload shaper: turned off in Game Mode options")
        return
    if not state.get("adapters"):
        event("Upload shaper skipped: could not read the network configuration")
        return
    if not shaper.pacer_ok(state):
        event("Upload shaper skipped: the QoS Packet Scheduler is turned off on your adapter (Optimize > Windows network stack)")
        return
    cap, info = shaper.session_cap(state, settings)
    if not cap:
        event(f"Upload shaper skipped: {info}")
        return
    exempt = list(running) + (list(shaper.VOICE_APPS) if settings.get("exempt_voice", True) else [])
    ok, msg, failed = shaper.apply(cap, exempt)
    if not ok:
        event(f"Upload shaper failed: {msg}")
        return
    st["shaper"] = {"cap_mbps": round(cap / 1e6, 1), "info": info, "exempt": [e for e in exempt if e not in failed]}
    event(f"Upload shaper ON: background uploads capped at {info}; games bypass it")
    if failed:
        event("Could not exempt: " + ", ".join(failed))


def run_session(mode: str = "soft", launch: str | None = None, idle_minutes: int = 20, auto: bool = False,
                token: str | None = None) -> str:
    """Body of a Game Mode session (detached process, or inside the watcher). Returns why it ended:
    game_closed | stopped | idle | error, or busy if another session already owns Game Mode (then this
    call changed nothing)."""
    token = token or uuid.uuid4().hex
    who = "automatic" if auto else "manual"
    try:
        lock = _Lock.acquire(_me(token=token, auto=auto, mode=mode, launch=launch))
    except OSError as exc:
        _say(f"Game Mode could not start ({who}): {LOCK_FILE.name}: {exc}")
        return "error"
    if lock is None:
        cur = status()
        if cur.get("cleaning"):
            _say(f"Game Mode is busy ({TASK_TEXT.get(cur.get('task') or '', 'busy')}) - {who} start ignored")
            return "busy"
        _say(f"Game Mode is already running ({_describe(cur) if cur.get('active') else 'starting'}) - {who} start ignored")
        return "busy"
    try:
        old = read_json(STATE_FILE)
        if isinstance(old, dict) and not old.get("token") and old.get("pid") != os.getpid() and _alive(old):
            _say(f"Game Mode is already running (previous version, pid {old.get('pid')}) - {who} start ignored")
            return "busy"
        _clear_stop()  # a stop request still on disk was meant for an earlier session
        return _session(mode, launch, idle_minutes, auto, token)
    finally:
        lock.release()


def _session(mode: str, launch: str | None, idle_minutes: int, auto: bool, token: str) -> str:
    """The session itself. Runs only while holding the owner lock."""
    pid = os.getpid()
    st: dict[str, Any] = {"pid": pid, "ptime": winapi.process_start(pid), "token": token, "started": now(), "mode": mode,
                          "auto": auto, "phase": "starting", "soft_locked": [], "strong_locked": [], "paused_services": [],
                          "shaper": None, "game": None, "events": []}
    reason = "ended"

    def save() -> None:
        for _ in range(5):
            try:
                write_json(STATE_FILE, st)
                return
            except OSError:  # Windows: a reader had the file open during the replace
                time.sleep(0.1)

    def event(msg: str) -> None:
        _say(msg)
        st["events"] = (st.get("events") or [])[-24:] + [f"{time.strftime('%H:%M:%S')} {msg}"]
        save()

    def running_now() -> list[str]:
        table = winapi.process_table()
        return sorted(names[p] for p in names if p in table)

    names: dict[str, str] = {}
    save()  # first, before the slow catalog scan: a watcher of the previous version only sees this file
    wlan = winapi.WlanClient()
    try:
        cat = games.catalog()
        settings = _settings()
        names.update({p.lower(): p for p in games.trigger_processes(cat, settings)})
        if auto:
            event("Game detected - automatic gaming profile starting")
        wifi = [it for it in wlan.interfaces() if it["state"] == "connected"]
        ad_names: dict[str, str] = {}
        state: dict[str, Any] = {}
        try:
            state = system.audit()
            for a in state.get("adapters", []):
                ad_names[a["guid"]] = a["name"]
        except Exception as exc:
            _say(f"audit failed: {exc}")
        for it in wifi:
            g = it["guid"]
            e1 = wlan.set_bool(g, winapi.WLAN_BACKGROUND_SCAN, False)
            e2 = wlan.set_bool(g, winapi.WLAN_MEDIA_STREAMING, True)
            if e1 == 0 or e2 == 0:
                st["soft_locked"].append(g)
                event(f"Wi-Fi scan lock ON for '{ad_names.get(g, it['description'])}' (background scan off={e1 == 0}, streaming mode={e2 == 0})")
            else:
                event(f"Driver refused soft lock (errors {e1}/{e2})")
            if mode == "strong" and g in ad_names:
                if _autoconf(ad_names[g], False):
                    st["strong_locked"].append(ad_names[g])
                    event(f"WLAN AutoConfig disabled on '{ad_names[g]}' (strong lock)")
        if st["strong_locked"]:
            _task(True)
            st["cleanup_task"] = True

        st["paused_services"] = _stop_services(system.GAMEMODE_SERVICES)
        if st["paused_services"]:
            event("Paused: " + ", ".join(st["paused_services"]))

        _start_shaper(st, state, settings, running_now(), event)

        if launch == "valorant":
            client = games.riot_install().get("client")
            if client:
                subprocess.Popen([client, "--launch-product=valorant", "--launch-patchline=live"], close_fds=True,
                                 creationflags=0x00000008)
                event("Launched VALORANT via Riot Client")
            else:
                event("Riot Client not found - launch the game manually")

        st["phase"] = "watching"
        save()
        seen = False
        t_idle = time.time()
        t_gone: float | None = None
        while True:
            if _stop_requested(token):
                event("Stop requested")
                reason = "stopped"
                break
            running = running_now()
            if running:
                t_gone = None
                if not seen:
                    seen = True
                    st["game"] = running[0]
                    st["phase"] = "playing"
                    event(f"Game detected: {running[0]} - profile active")
                sh = st.get("shaper")
                if sh:
                    new = [p for p in running if p not in sh["exempt"]]
                    if new:
                        failed = shaper.add_exemptions(new)
                        sh["exempt"] += [p for p in new if p not in failed]
                        event(f"Upload shaper: {', '.join(new)} bypasses the cap" + (f" (failed: {', '.join(failed)})" if failed else ""))
            elif seen:
                if t_gone is None:
                    t_gone = time.time()
                elif time.time() - t_gone >= GRACE_S:
                    event("Game closed - releasing")
                    reason = "game_closed"
                    break
            elif idle_minutes and time.time() - t_idle > idle_minutes * 60:
                event(f"No game started within {idle_minutes} min - releasing")
                reason = "idle"
                break
            # Strong-lock self-heal: if Wi-Fi dropped, AutoConfig must be on to reconnect.
            for name in list(st["strong_locked"]):
                gid = next((g for g, n in ad_names.items() if n == name), None)
                if gid and not any(i["guid"] == gid and i["state"] == "connected" for i in wlan.interfaces()):
                    event(f"Wi-Fi '{name}' dropped - re-enabling AutoConfig to reconnect")
                    _autoconf(name, True)
                    for _ in range(30):
                        time.sleep(1)
                        if any(i["guid"] == gid and i["state"] == "connected" for i in wlan.interfaces()):
                            break
                    if any(i["guid"] == gid and i["state"] == "connected" for i in wlan.interfaces()):
                        _autoconf(name, False)
                        event(f"Reconnected - strong lock re-applied on '{name}'")
                    else:
                        st["strong_locked"].remove(name)
                        event(f"'{name}' did not reconnect - strong lock released")
                    save()
            time.sleep(POLL_S)
    except Exception as exc:
        st["phase"] = "failed"
        st["error"] = str(exc)
        reason = "error"
        event(f"Guardian error: {exc}")
    finally:
        if st.get("shaper") or shaper.maybe_leftover():
            shaper.remove()
        for name in st.get("strong_locked", []):
            _autoconf(name, True)
        _start_services(st.get("paused_services", []))
        wlan.close()  # releases soft lock (Windows restores background scanning)
        if st.get("cleanup_task"):
            _task(False)
        _say("Game Mode ended - everything restored")
        st["events"] = (st.get("events") or [])[-24:] + [f"{time.strftime('%H:%M:%S')} Ended - everything restored"]
        try:
            write_json(LAST_FILE, {**st, "ended": now(), "ended_ts": time.time(), "reason": reason})
        except OSError:
            pass
        for f in (STATE_FILE, STOP_FILE):  # before the lock is released (run_session)
            try:
                f.unlink()
            except OSError:
                pass
    return reason
