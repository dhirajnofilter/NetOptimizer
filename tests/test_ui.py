"""Terminal drawing helpers (engine/ui.py).

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import ui  # noqa: E402
from engine.ui import ANSI_RE, RED, RESET  # noqa: E402


class Text(unittest.TestCase):
    def test_trunc_keeps_colours(self) -> None:
        s = f"ab{RED}cdefgh{RESET}ij"
        self.assertEqual(ui.trunc(s, 10), s)
        t = ui.trunc(s, 6)
        self.assertEqual(ANSI_RE.sub("", t), "abcde~")
        self.assertEqual(ui.vlen(t), 6)
        self.assertIn(RED, t)
        self.assertTrue(t.endswith(RESET), "colour codes after the cut are kept, so the colour is reset")

    def test_wide_characters(self) -> None:
        self.assertEqual(ui.vlen("\u5bb6\U0001F3E0x"), 5)  # CJK + emoji are two columns each
        t = ui.trunc("\u5bb6\U0001F3E0xyz", 4)
        self.assertLessEqual(ui.vlen(t), 4)
        self.assertEqual(ui.vlen(ui.pad("\u5bb6", 4)), 4)

    def test_width_never_reaches_the_last_column(self) -> None:
        for cols in (60, 80, 81, 120, 200):
            with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((cols, 30))):
                self.assertLessEqual(ui.width(), cols - 1, cols)

    def test_table_respects_width(self) -> None:
        rows = [[f"{RED}{'x' * 30}{RESET}", "y" * 40, "z" * 40]]
        for line in ui.table(rows, ["A", "B", "C"], maxw=60):
            self.assertLessEqual(ui.vlen(line), 60)


if __name__ == "__main__":
    unittest.main(verbosity=2)
