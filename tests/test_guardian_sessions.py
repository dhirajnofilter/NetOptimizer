"""Game Mode must run as one session per game, whoever starts it (guardian.py, watcher.py).

Each test runs the real watcher / start() / session code in separate processes through
guardian_sim.py, with all network and system changes faked (see that file), and then checks the
fake-change journal and guardian.log. Nothing on this PC is changed.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guardian_sim as sim  # noqa: E402

from engine import guardian  # noqa: E402  (guardian_sim put the project on sys.path)


class GameModeSessions(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="netopt_sim_"))
        sim.setup(self.base)
        self.procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        (self.base / "state" / "watcher.stop").write_text("x", encoding="utf-8")
        for p in self.procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            for pipe in (p.stdout, p.stderr):
                if pipe:
                    pipe.close()
        st = guardian.status()
        if st.get("active") and st.get("pid") != os.getpid():
            subprocess.run(["taskkill", "/PID", str(st["pid"]), "/F"], capture_output=True)
        err = self.base / "session.err"
        if err.exists() and err.read_text(encoding="utf-8", errors="replace").strip():
            print("\n--- session.err ---\n" + err.read_text(encoding="utf-8", errors="replace"))
        shutil.rmtree(self.base, ignore_errors=True)

    # ------------------------------------------------------------------ helpers
    def spawn(self, role: str, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, str(sim.HARNESS), role, str(self.base), *args],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def result(self, p: subprocess.Popen) -> dict[str, Any]:
        out, err = p.communicate(timeout=40)
        self.assertEqual(p.returncode, 0, err)
        return json.loads(out.strip().splitlines()[-1])

    def game(self, on: bool, exe: str = sim.GAME) -> None:
        f = self.base / "game_running"
        if on:
            f.write_text(exe, encoding="utf-8")
        elif f.exists():
            f.unlink()

    def wait(self, what: str, pred: Callable[[], Any], timeout: float = 20.0) -> Any:
        t0 = time.time()
        while time.time() - t0 < timeout:
            v = pred()
            if v:
                return v
            time.sleep(0.1)
        self.fail(f"timed out waiting for: {what}\nguardian.log:\n" + "\n".join(self.glog())
                  + "\nfx.log:\n" + "\n".join(self.fx()))

    def watcher(self) -> None:
        self.spawn("watcher")
        self.wait("watcher running", lambda: "watching 1 game programs" in "\n".join(self.wlog()))

    def playing(self) -> dict[str, Any]:
        return self.wait("a session playing the game", lambda: (lambda s: s if s.get("active") and s.get("phase") == "playing" else None)(guardian.status()))

    def ended(self, n: int = 1) -> None:
        self.wait(f"{n} session(s) ended", lambda: not guardian.status().get("active") and self.count("Game Mode ended - everything restored") >= n)
        time.sleep(1.0)  # room for a second (duplicate) session to show up

    def fx(self) -> list[str]:
        f = self.base / "fx.log"
        return [ln.split(" ", 2)[2] for ln in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def glog(self) -> list[str]:
        f = self.base / "logs" / "guardian.log"
        return [re.sub(r"^\[[^]]*\] ", "", ln) for ln in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def wlog(self) -> list[str]:
        f = self.base / "logs" / "watcher.log"
        return [re.sub(r"^\[[^]]*\] ", "", ln) for ln in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def count(self, text: str) -> int:
        return sum(text in ln for ln in self.glog())

    def last(self) -> dict[str, Any]:
        return guardian.last_session() or {}

    def assert_one_session(self, strong: bool) -> None:
        fx = Counter(e.split(" ")[0] for e in self.fx())
        report = "\nfx.log:\n" + "\n".join(self.fx()) + "\nguardian.log:\n" + "\n".join(self.glog())
        self.assertEqual(fx["TRIPWIRE"], 0, report)
        self.assertEqual(self.count("Game Mode ended - everything restored"), 1, "sessions" + report)
        self.assertEqual(fx["shaper_apply"], 1, "shaper policies applied" + report)
        self.assertEqual(fx["shaper_remove"], 1, "shaper policies removed" + report)
        self.assertEqual(fx["wlan_set"], 2, "Wi-Fi soft lock (scan off + streaming on) set" + report)
        self.assertEqual(fx["wlan_release"], 1, "Wi-Fi soft lock released" + report)
        self.assertEqual(fx["services_pause"], 1, report)
        self.assertEqual(fx["services_resume"], 1, report)
        self.assertEqual(fx["autoconf"], 2 if strong else 0, "strong lock off + on" + report)
        adds = self.fx().count("cleanup_task add")  # (startup cleanup also deletes it, harmlessly)
        self.assertEqual(adds, 1 if strong else 0, report)
        self.assertGreaterEqual(self.fx().count("cleanup_task del"), adds, report)
        dup = [ln for ln, n in Counter(self.glog()).items() if n > 1]
        self.assertEqual(dup, [], "duplicate guardian.log lines" + report)

    # ------------------------------------------------------------------ scenarios
    def test_game_start_auto(self) -> None:
        """Automatic profile on, game starts and closes: one automatic session."""
        self.watcher()
        self.game(True)
        st = self.playing()
        self.assertTrue(st.get("auto"))
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)
        self.assertEqual((self.last().get("auto"), self.last().get("mode"), self.last().get("reason")), (True, "soft", "game_closed"))

    def test_manual_start_while_auto_active(self) -> None:
        """Automatic session running, then Game Mode > 3 (strong): refused, still one session."""
        self.watcher()
        self.game(True)
        self.playing()
        r = self.result(self.spawn("start", "strong"))
        self.assertFalse(r["ok"], r)
        self.assertIn("already running (automatic", r["msg"])
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)
        self.assertEqual((self.last().get("auto"), self.last().get("mode")), (True, "soft"))

    def test_manual_and_auto_start_together(self, game_delay: float = 0.0) -> None:
        """The 2026-12-18 18:16 case: game start and Game Mode > 3 at the same moment."""
        self.watcher()
        p = self.spawn("start", "strong")
        time.sleep(game_delay)
        self.game(True)
        r = self.result(p)
        st = self.playing()
        self.game(False)
        self.ended()
        manual_won = bool(r["ok"])
        self.assert_one_session(strong=manual_won)
        self.assertEqual(st.get("auto"), not manual_won, r)
        self.assertEqual((self.last().get("auto"), self.last().get("mode")), (not manual_won, "strong" if manual_won else "soft"))

    def test_auto_and_manual_start_together(self) -> None:
        """Same, game a moment later: start() found Game Mode free, but the watcher may lock it first."""
        self.test_manual_and_auto_start_together(game_delay=0.35)

    def test_second_session_changes_nothing(self) -> None:
        """A session process that finds Game Mode owned (lock taken after start() checked) exits untouched."""
        lk = guardian._Lock.acquire(guardian._me(token="other", auto=True, mode="soft"))
        self.assertIsNotNone(lk)
        try:
            self.assertTrue(guardian.status().get("active"))
            p = self.spawn("session", "--mode", "strong", "--idle", "1", "--token", "mine")
            p.communicate(timeout=30)
            self.assertEqual(self.fx(), [])
            self.assertEqual(self.glog(), ["Game Mode is already running (automatic, soft lock) - manual start ignored"])
            self.assertFalse((self.base / "state" / "guardian_last.json").exists())
        finally:
            lk.release()
        self.assertFalse(guardian.status().get("active"))

    def test_watcher_loses_lock_race(self) -> None:
        """The watcher saw Game Mode free, but another session locked it first: the watcher changes
        nothing, and starts its own session normally once the lock is free again."""
        self.watcher()
        lk = guardian._Lock.acquire(guardian._me(token="other", auto=False, mode="strong"))
        try:  # owner record not readable yet (as in the instant after another process took the lock)
            os.ftruncate(lk.fd, 0)
            self.game(True)
            self.wait("watcher gave way", lambda: "Game Mode is already running - no second session started" in self.wlog())
            self.assertEqual(self.fx().count("shaper_apply 50000000"), 0)
        finally:
            lk.release()
        st = self.playing()
        self.assertTrue(st.get("auto"))
        self.game(False)
        self.ended()
        fx = Counter(e.split(" ")[0] for e in self.fx())
        self.assertEqual((fx["shaper_apply"], fx["shaper_remove"], fx["services_pause"], fx["services_resume"], fx["TRIPWIRE"]),
                         (1, 1, 1, 1, 0))
        self.assertEqual(self.count("Game Mode ended - everything restored"), 1)

    def test_auto_start_while_manual_active(self) -> None:
        """Game Mode > 3 started by hand, then the game starts: the watcher must not start a second session."""
        self.watcher()
        r = self.result(self.spawn("start", "strong"))
        self.assertTrue(r["ok"], r)
        self.game(True)
        st = self.playing()
        self.assertFalse(st.get("auto"))
        time.sleep(1.5)  # several watcher polls while the manual session is playing
        self.game(False)
        self.ended()
        self.assert_one_session(strong=True)
        self.assertEqual((self.last().get("auto"), self.last().get("mode"), self.last().get("reason")), (False, "strong", "game_closed"))

    def test_manual_stop_is_not_undone_by_watcher(self) -> None:
        """The 2026-12-17 18:13 case: a session started by hand is stopped while the game runs. The
        watcher must not start an automatic one 3 s later; it re-arms once the game is closed."""
        self.watcher()
        self.assertTrue(self.result(self.spawn("start", "strong"))["ok"])
        self.game(True)
        self.assertFalse(self.playing().get("auto"))
        self.assertTrue(self.result(self.spawn("stop"))["ok"])
        self.assertEqual((self.last().get("auto"), self.last().get("reason")), (False, "stopped"))
        time.sleep(2.0)  # ten watcher polls with the game still running
        self.assertFalse(guardian.status().get("active"), "watcher restarted Game Mode right after it was stopped\n"
                         + "\n".join(self.glog()))
        self.assertEqual(self.count("Game Mode ended - everything restored"), 1)
        self.game(False)
        time.sleep(1.0)
        self.game(True)  # game started again: the automatic profile is armed again
        self.assertTrue(self.playing().get("auto"))
        self.game(False)
        self.ended(2)
        fx = Counter(e.split(" ")[0] for e in self.fx())
        self.assertEqual((fx["shaper_apply"], fx["shaper_remove"], fx["TRIPWIRE"]), (2, 2, 0))
        self.assertEqual(self.count("Upload shaper ON"), 2)

    def test_stale_stop_file_does_not_end_next_session(self) -> None:
        """state\\guardian.stop left behind after a session ended (as on 2026-12-18 20:19)."""
        (self.base / "state" / "guardian.stop").write_text("2026-12-18 20:19:13", encoding="utf-8")
        self.watcher()
        self.game(True)
        self.playing()
        time.sleep(1.0)
        self.assertTrue(guardian.status().get("active"), "\n".join(self.glog()))
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)

    def test_cleanup_leaves_live_session_alone(self) -> None:
        """NetOptimizer opening (startup cleanup) while a session runs must not undo its changes."""
        self.watcher()
        self.game(True)
        self.playing()
        self.assertEqual(guardian.cleanup(), [])
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)

    def test_calibration_blocks_game_mode(self) -> None:
        """Calibrating the shaper creates and deletes the same QoS policies as a session, so no session
        may start meanwhile: a manual start is refused, the watcher waits and starts one afterwards,
        and a cleanup leaves the calibration's policy alone."""
        self.watcher()
        lk = guardian.reserve("calibration")
        self.assertIsNotNone(lk)
        try:
            st = guardian.status()
            self.assertEqual((st.get("active"), st.get("cleaning"), st.get("task")), (False, True, "calibration"))
            self.game(True)
            r = self.result(self.spawn("start", "soft"))
            self.assertFalse(r["ok"], r)
            self.assertIn("calibrated", r["msg"])
            self.assertEqual(guardian.cleanup(), [])
            time.sleep(1.5)  # several watcher polls with the game running
            self.assertFalse(guardian.status().get("active"))
            self.assertEqual([e for e in self.fx() if not e.startswith("cleanup_task del")], [])
        finally:
            lk.release()
        self.assertTrue(self.playing().get("auto"))
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)

    def test_watcher_picks_up_added_program(self) -> None:
        """A program added in Detected games is watched at once, without restarting the watcher."""
        self.watcher()
        self.game(True, "Other.exe")
        time.sleep(1.0)
        self.assertFalse(guardian.status().get("active"))  # not a game (yet)
        (self.base / "state" / "settings.json").write_text(json.dumps({"extra_games": ["Other.exe"]}), encoding="utf-8")
        self.wait("watcher reloaded its list", lambda: "game list changed: watching 2 game programs" in self.wlog())
        self.assertTrue(self.playing().get("auto"))
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)

    def test_newly_found_program_already_running_waits_for_restart(self) -> None:
        """A rescan that finds a program which is already running treats it like one running at logon:
        probably an always-on tool, so it counts only after it restarts."""
        self.watcher()
        self.game(True, "Tool.exe")
        found = {"ts": time.time(), "games": [{"exe": "Tool.exe", "name": "Tool", "source": "Steam", "path": "x"}]}
        (self.base / "state" / "games_discovered.json").write_text(json.dumps(found), encoding="utf-8")
        self.wait("watcher reloaded its list", lambda: "game list changed: watching 2 game programs" in self.wlog())
        time.sleep(1.0)
        self.assertIn("already running, ignored until restarted: tool.exe", self.wlog())
        self.assertFalse(guardian.status().get("active"))
        self.game(False)
        time.sleep(0.6)
        self.game(True, "Tool.exe")  # restarted: now it counts
        self.assertTrue(self.playing().get("auto"))
        self.game(False)
        self.ended()
        self.assert_one_session(strong=False)

    def test_killed_session_is_cleaned_up_once(self) -> None:
        """Session process killed mid-game: the lock frees itself and cleanup restores everything once."""
        r = self.result(self.spawn("start", "strong"))
        self.assertTrue(r["ok"], r)
        self.game(True)
        st = self.playing()
        subprocess.run(["taskkill", "/PID", str(st["pid"]), "/F"], capture_output=True)
        self.wait("session process gone", lambda: not guardian.status().get("active"))
        self.assertTrue(guardian.status().get("stale"))
        done = guardian.cleanup()
        self.assertTrue(done)
        self.assertEqual(guardian.cleanup(), [])
        fx = Counter(e.split(" ")[0] for e in self.fx())
        self.assertEqual((fx["shaper_apply"], fx["shaper_remove"]), (1, 1))
        self.assertEqual(fx["services_resume"], 1)
        self.assertEqual(self.fx().count("autoconf Wi-Fi on"), 1)
        self.game(False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
