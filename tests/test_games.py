"""Game detection and VALORANT log reading (engine/games.py). Synthetic data only, nothing on this PC is read.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import games  # noqa: E402

LOG = """\
[2026.12.14-12.39.22:306][ 95]LogAresNetDriver: Warning: [Client] Burst Loss Detected!  3 packets dropped this second (>= 3)
[2026.12.14-12.54.44:630][380]LogAresNetDriver: Warning: [Client] Burst Loss Detected!  0.75s time since last message on connection (> 96 missed packets).
[2026.12.14-12.56.21:956][ 44]LogAresNetDriver: Warning: [Client] Burst Loss Detected!  1.50s time since last message on connection (> 192 missed packets).
[2026.12.14-12.58.02:001][ 12]LogAresNetDriver: Warning: [Client] Burst Loss Detected!  5 packets dropped this second (>= 3)
[2026.12.14-12.59.00:000][ 13]LogAresNetDriver: Warning: [Client] Burst Loss Detected!  something new
"""


class ValorantLogs(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="netopt_games_"))
        self.old = games.LOCALAPPDATA
        games.LOCALAPPDATA = self.tmp
        logs = self.tmp / "VALORANT" / "Saved" / "Logs"
        logs.mkdir(parents=True)
        (logs / "ShooterGame.log").write_text(LOG, encoding="utf-8")

    def tearDown(self) -> None:
        games.LOCALAPPDATA = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_both_kinds_of_burst_line(self) -> None:
        """'N packets dropped' bursts and '0.75s time since last message (> 96 missed packets)' stalls.
        A stall used to be read as a burst of 0 (or 1) packets."""
        rep = games.valorant_logs(4)
        self.assertEqual(rep["logs_found"], 1)
        self.assertEqual(rep["burst_events"], 5)  # every line counts as an event, also an unknown kind
        self.assertEqual(rep["stall_events"], 2)
        self.assertEqual(rep["stall_max_s"], 1.5)
        self.assertEqual(rep["burst_packets"], 3 + 96 + 192 + 5)

    def test_no_logs(self) -> None:
        shutil.rmtree(self.tmp / "VALORANT")
        rep = games.valorant_logs(4)
        self.assertEqual((rep["logs_found"], rep["burst_events"], rep["stall_events"]), (0, 0, 0))


class Discovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="netopt_games_"))
        self.saved = {n: getattr(games, n) for n in ("DISCOVERED", "catalog", "_windows_gamebar", "_steam", "_epic", "_xbox")}
        games.DISCOVERED = self.tmp / "games_discovered.json"
        games.catalog = lambda: {"games": {"valorant": {"name": "VALORANT", "processes": ["VALORANT-Win64-Shipping.exe"]}}}
        games._windows_gamebar = lambda: [{"exe": "VALORANT-Win64-Shipping.exe", "name": "Win64", "source": "Windows", "path": "v"}]
        games._steam = lambda: [{"exe": "Racer.exe", "name": "Some Racer", "source": "Steam", "path": "r"},
                                {"exe": "UnityCrashHandler64.exe", "name": "Some Racer", "source": "Steam", "path": "r"}]
        games._epic = lambda: [{"exe": "GameLauncher.exe", "name": "Shooter", "source": "Epic", "path": "s"},
                               {"exe": "Shooter-Win64-Shipping.exe", "name": "Shooter", "source": "Epic", "path": "s"}]
        games._xbox = lambda: [{"exe": "Minecraft.exe", "name": "Minecraft Launcher", "source": "Xbox", "path": "m"}]

    def tearDown(self) -> None:
        for n, v in self.saved.items():
            setattr(games, n, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_launchers_and_helpers_are_not_games(self) -> None:
        """Every store gets the same filters (they used to apply to Steam and Epic folder scans only):
        the Xbox 'Minecraft Launcher' package or an Epic launch stub must not switch Game Mode on."""
        found = sorted(g["exe"] for g in games.discover(refresh=True))
        self.assertEqual(found, ["Racer.exe", "Shooter-Win64-Shipping.exe"])

    def test_cache_from_an_older_version_is_filtered_too(self) -> None:
        old = {"ts": time.time(), "games": [{"exe": "Minecraft.exe", "name": "Minecraft Launcher", "source": "Xbox"},
                                            {"exe": "Racer.exe", "name": "Some Racer", "source": "Steam"}]}
        games.DISCOVERED.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual([g["exe"] for g in games.discover()], ["Racer.exe"])

    def test_trigger_processes(self) -> None:
        cat = games.catalog()
        disc: list[dict[str, Any]] = [{"exe": "Racer.exe", "name": "Some Racer", "source": "Steam"}]
        settings = {"extra_games": ["Mine.exe", "steam.exe"], "ignored_games": ["racer.exe"]}
        self.assertEqual(games.trigger_processes(cat, settings, disc), ["VALORANT-Win64-Shipping.exe", "Mine.exe"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
