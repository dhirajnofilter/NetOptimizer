"""Terminal UI primitives: colours, keys, spinner, panels, graphs, tables (Windows console, no dependencies)."""

from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
import threading
import time
import unicodedata
from typing import Any, Iterable

try:
    import msvcrt
except ImportError:  # pragma: no cover - Windows only tool
    msvcrt = None  # type: ignore[assignment]

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE, GREY = (
    "\033[91m", "\033[92m", "\033[93m", "\033[94m", "\033[95m", "\033[96m", "\033[97m", "\033[90m")
INVERT = "\033[7m"
SEL = "\033[1;97;48;5;24m"  # highlighted menu row: bright white on dark teal
# Glyphs (kept here so the rest of the code stays ASCII)
TL, TR, BL, BR, H, V, LT, RT = "\u250c", "\u2510", "\u2514", "\u2518", "\u2500", "\u2502", "\u251c", "\u2524"
TICK, CROSS, DOT, ARROW, POINTER, UPDN = "\u2713", "\u00d7", "\u00b7", "\u2192", "\u25ba", "\u2191\u2193"
BLOCKS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
SEP = "\x00sep"  # a panel body line drawn as a divider across the panel
ANSI_RE = re.compile(r"\033\[[0-9;?]*[A-Za-z]")
SEV_STYLE = {"critical": (RED, "CRIT"), "warn": (YELLOW, "WARN"), "info": (CYAN, "INFO"), "ok": (GREEN, " OK ")}
IMPACT_STYLE = {"high": (GREEN, "HIGH"), "medium": (CYAN, "MED "), "low": (GREY, "LOW ")}


def enable_vt() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        for std in (-11, -12):
            h = k32.GetStdHandle(std)
            mode = ctypes.c_ulong()
            if k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.SetConsoleMode(h, mode.value | 0x0004)
        k32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass


def size() -> tuple[int, int]:
    s = shutil.get_terminal_size((110, 32))
    return s.columns, s.lines


def width() -> int:
    """Columns to draw in: one less than the window, so a full line never wraps (the Windows console
    moves the cursor to the next line as soon as the last column is written)."""
    return max(20, min(140, size()[0] - 1))


def height() -> int:
    return max(10, size()[1])


def clear() -> None:
    sys.stdout.write("\033[H\033[2J\033[3J")
    sys.stdout.flush()


def out(*lines: str) -> None:
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()


def _cw(ch: str) -> int:
    """Columns one character takes: 2 for wide (CJK, most emoji), 0 for combining marks."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def vlen(s: str) -> int:
    """Visible width of s in columns (colour codes take none)."""
    t = ANSI_RE.sub("", s)
    return len(t) if t.isascii() else sum(_cw(c) for c in t)


def pad(s: str, w: int) -> str:
    return s + " " * max(0, w - vlen(s))


def trunc(s: str, w: int) -> str:
    """s cut to at most w columns, '~' marking the cut. Colours are kept (every colour code is copied,
    including the ones after the cut, so the line ends in the state it would have ended in)."""
    if vlen(s) <= w:
        return s
    if w <= 0:
        return ""
    room, out, pos, cut = w - 1, [], 0, False
    for m in [*ANSI_RE.finditer(s), None]:
        text = s[pos:m.start()] if m else s[pos:]
        for ch in ("" if cut else text):
            c = _cw(ch)
            if c > room:
                out.append("~")
                cut = True
                break
            out.append(ch)
            room -= c
        if m:
            out.append(m.group())
            pos = m.end()
    return "".join(out)


def title(text: str, color: str = CYAN, w: int | None = None) -> str:
    w = w or width()
    t = f" {text} "
    left = 2
    return f"{color}{'─' * left}{BOLD}{t}{RESET}{color}{'─' * max(0, w - left - len(t))}{RESET}"


# --------------------------------------------------------------------------- panels and screens
def paint(lines: list[str]) -> None:
    """Draw a whole screen in place (no clear, so no flicker): cursor home, every line cleared to its
    end, everything below erased. The caller keeps len(lines) <= height() so nothing scrolls."""
    sys.stdout.write("\033[H" + "\033[K\n".join(lines) + "\033[K\033[J")
    sys.stdout.flush()


def panel(title_text: str, lines: Iterable[str], w: int, right: str = "", h: int | None = None,
          color: str = GREY, tcolor: str = CYAN) -> list[str]:
    """A box w columns wide. The title (and the optional right-hand text) sit in the top border; lines
    go inside, cut to fit; with h the inside is exactly h rows (padded or cut). SEP draws a divider."""
    w = max(8, w)
    iw = w - 4
    body = list(lines)
    if h is not None:
        body = body[:h] + [""] * max(0, h - len(body))
    r = f" {trunc(right, max(0, w - 16))} " if right else ""
    t = f" {trunc(title_text, max(0, w - 5 - vlen(r)))} " if title_text else ""
    fill = max(0, w - 3 - vlen(t) - vlen(r))
    out = [f"{color}{TL}{H}{RESET}{tcolor}{BOLD}{t}{RESET}{color}{H * fill}{RESET}{r}{color}{TR}{RESET}"]
    for x in body:
        if x == SEP:
            out.append(f"{color}{LT}{H * (w - 2)}{RT}{RESET}")
        else:
            out.append(f"{color}{V}{RESET} {pad(trunc(x, iw), iw)}{RESET} {color}{V}{RESET}")
    out.append(f"{color}{BL}{H * (w - 2)}{BR}{RESET}")
    return out


def beside(blocks: list[list[str]], widths: list[int], gap: int = 1) -> list[str]:
    """Blocks of lines laid out left to right (each padded to its width)."""
    n = max((len(b) for b in blocks), default=0)
    out = []
    for i in range(n):
        out.append((" " * gap).join(pad(b[i] if i < len(b) else "", wd) for b, wd in zip(blocks, widths)))
    return out


def keybar(pairs: Iterable[tuple[str, str]], extra: str = "") -> str:
    """Footer line: ' Up/Down move  Enter open  Esc back' with the keys highlighted."""
    return " " + "  ".join(f"{CYAN}{BOLD}{k}{RESET} {GREY}{label}{RESET}" for k, label in pairs) + (f"   {extra}" if extra else "")


def graph(values: Iterable[float | None], w: int, h: int = 1, top: float | None = None,
          good: float = 40.0, bad: float = 80.0) -> list[str]:
    """Bar graph of h rows (top row first), newest value on the right; 8 levels per row. None is a lost
    packet: a red mark. Each bar is coloured by the good/bad thresholds."""
    vals = list(values)[-w:] if w > 0 else []
    seen = [v for v in vals if v is not None]
    top = max(top or 0.0, max(seen) if seen else 0.0, 1.0)
    lead = " " * (w - len(vals))
    rows = []
    for r in range(h - 1, -1, -1):
        out, cur = [lead], ""
        for v in vals:
            if v is None:
                col, ch = RED, (CROSS if r == 0 else V)
            else:
                n = min(8, max(0, max(1, round(v / top * h * 8)) - r * 8))
                col, ch = ms_color(v, good, bad), (BLOCKS[n - 1] if n else " ")
            if col != cur:
                out.append(col)
                cur = col
            out.append(ch)
        rows.append("".join(out) + RESET)
    return rows


def wrap(text: str, w: int, indent: str = "", hang: str | None = None) -> list[str]:
    """Lines of at most w characters, indent included. hang is the indent of the second and later
    lines (default: indent), e.g. to line them up under the text after a "- " bullet."""
    if not text:
        return []
    hang = indent if hang is None else hang
    return textwrap.wrap(text, width=max(20 + max(len(indent), len(hang)), w),
                         initial_indent=indent, subsequent_indent=hang) or [indent]


def wrapc(text: str, w: int, indent: str = "", hang: str | None = None) -> list[str]:
    """wrap() for text with colour codes: wraps the visible text, and every line gets the colour the
    text starts with."""
    m = re.match(r"(?:\033\[[0-9;?]*[A-Za-z])+", text)
    lines = wrap(ANSI_RE.sub("", text), w, indent, hang)
    return [m.group(0) + x + RESET for x in lines] if m else lines


def badge(sev: str) -> str:
    col, txt = SEV_STYLE.get(sev, (WHITE, sev[:4].upper()))
    return f"{col}{BOLD}[{txt}]{RESET}"


def impact(level: str) -> str:
    col, txt = IMPACT_STYLE.get(level, (WHITE, level[:4].upper()))
    return f"{col}{txt}{RESET}"


def score_bar(score: int, w: int = 30) -> str:
    col = GREEN if score >= 80 else (YELLOW if score >= 55 else RED)
    n = int(round(w * score / 100))
    return f"{col}{'█' * n}{GREY}{'░' * (w - n)}{RESET} {col}{BOLD}{score}/100{RESET}"


def ms_color(v: float | None, good: float, bad: float) -> str:
    if v is None:
        return GREY
    return GREEN if v <= good else (YELLOW if v <= bad else RED)


def loss_color(v: float | None) -> str:
    if v is None:
        return GREY
    return GREEN if v == 0 else (YELLOW if v < 1 else RED)


# --------------------------------------------------------------------------- keys
_SPECIAL = {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT", "G": "HOME", "O": "END", "I": "PGUP", "Q": "PGDN", "S": "DEL"}


def key(timeout: float | None = None) -> str | None:
    """Blocking key read (or None after timeout). Returns 'UP', 'ENTER', 'ESC', or a lower-case char."""
    if msvcrt is None:
        return (sys.stdin.readline().strip() or "ENTER").lower()
    if timeout is not None:
        end = time.time() + timeout
        while not msvcrt.kbhit():
            if time.time() >= end:
                return None
            time.sleep(0.02)
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        return _SPECIAL.get(msvcrt.getwch(), "?")
    if ch == "\r":
        return "ENTER"
    if ch == "\x1b":
        return "ESC"
    if ch == "\x08":
        return "BACKSPACE"
    if ch == "\x03":
        raise KeyboardInterrupt
    return ch.lower()


def flush_keys() -> None:
    if msvcrt is None:
        return
    while msvcrt.kbhit():
        msvcrt.getwch()


def read_line(prompt: str) -> str:
    flush_keys()
    try:
        return input(f"{BOLD}{prompt}{RESET} ").strip()
    except EOFError:
        return ""


class Spinner:
    """`with Spinner("Working..."): long_task()` - animated status on one line: the cursor's line, or
    with row/col/w a fixed place on the screen (inside a panel), which it blanks again at the end."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, msg: str, row: int | None = None, col: int = 1, w: int | None = None) -> None:
        self.msg = msg
        self.row, self.col, self.w = row, col, w
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._spin, daemon=True)
        self.t0 = time.time()

    def update(self, msg: str) -> None:
        self.msg = msg

    def _put(self, text: str) -> None:
        if self.row is None:
            sys.stdout.write("\r\033[2K" + trunc(text, width()))
        else:
            w = self.w or width()
            sys.stdout.write(f"\033[s\033[{self.row};{self.col}H{pad(trunc(text, w), w)}{RESET}\033[u")
        sys.stdout.flush()

    def _spin(self) -> None:
        i = 0
        while not self._stop.is_set():
            el = time.time() - self.t0
            self._put(f"{CYAN}{self.FRAMES[i % len(self.FRAMES)]}{RESET} {self.msg} {GREY}({el:.0f}s){RESET}")
            i += 1
            self._stop.wait(0.1)

    def __enter__(self) -> "Spinner":
        self._t.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        self._t.join(timeout=1)
        self._put("")


def table(rows: list[list[str]], headers: list[str] | None = None, indent: int = 2, maxw: int | None = None) -> list[str]:
    """Simple aligned table that respects ANSI colours."""
    all_rows = ([headers] if headers else []) + rows
    if not all_rows:
        return []
    ncol = max(len(r) for r in all_rows)
    widths = [0] * ncol
    for r in all_rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], vlen(c))
    lines = []
    for n, r in enumerate(all_rows):
        cells = [pad(c, widths[i]) for i, c in enumerate(r)]
        line = " " * indent + "  ".join(cells).rstrip()
        if headers and n == 0:
            line = f"{BOLD}{GREY}{ANSI_RE.sub('', line)}{RESET}"
        lines.append(trunc(line, maxw or width()))
    return lines
