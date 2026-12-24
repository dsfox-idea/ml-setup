"""The end of an install at the terminal: an animation a layer gives (.brl) under the report, and a slowly blinking
"press any key" centred under it. A key ends the wizard's part; the caller starts the agent."""
from __future__ import annotations

import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Callable

from .brl import COLOR_BITS, BrlError, Variant, fitting, frames

log = logging.getLogger(__name__)

TEXT = "press any key"
BLINK_SECONDS = 0.8
SCREEN_SHARE = 0.6  # the animation and the text take at most this part of the window: the report stays in sight
CTRL_C = "\x03"


class Keys:
    """Single key presses from the terminal, without echo: cbreak mode on POSIX, msvcrt on Windows."""

    def __enter__(self) -> "Keys":
        if os.name != "nt":
            import termios
            import tty
            self.descriptor = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.descriptor)
            tty.setcbreak(self.descriptor)
        return self

    def __exit__(self, *exc_info) -> None:
        if os.name != "nt":
            import termios
            termios.tcsetattr(self.descriptor, termios.TCSADRAIN, self.saved)

    def read(self, timeout: float) -> str | None:
        """A key pressed within timeout seconds, None without one."""
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + timeout
            while True:
                if msvcrt.kbhit():
                    return msvcrt.getwch()
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.01)
        import select
        ready, _, _ = select.select([self.descriptor], [], [], max(timeout, 0))
        if not ready:
            return None
        return os.read(self.descriptor, 32).decode(errors="replace") or None


def virtual_terminal() -> bool:
    """Whether the console takes escape sequences: always on POSIX; on Windows once VT processing is on."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        return bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode))
                    and kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except (AttributeError, OSError):
        return False


class Finale:
    def __init__(self, animation: Path | None, out=None, keys: Keys | None = None,
                 clock: Callable[[], float] = time.monotonic, vt: bool | None = None):
        self.animation, self.out, self.keys, self.clock = animation, out or sys.stdout, keys or Keys(), clock
        self.vt = virtual_terminal() if vt is None else vt

    def run(self) -> bool:
        """True when a key was pressed, False on Ctrl+C."""
        columns, rows = shutil.get_terminal_size((80, 24))
        variant = self._variant(columns, int(rows * SCREEN_SHARE) - 2) if self.vt else None
        if not self.vt:
            self.out.write(TEXT.center(columns).rstrip() + "\n")
            self.out.flush()
        try:
            with self.keys:
                return self._play(variant, columns) if self.vt else self._wait()
        except KeyboardInterrupt:
            return False

    def _variant(self, columns: int, rows: int) -> Variant | None:
        if self.animation is None or rows < 1:
            return None
        try:
            return fitting(self.animation, columns, rows)
        except (BrlError, OSError) as error:
            log.info("finale animation %s: %s", self.animation, error)
            return None

    def _wait(self) -> bool:
        while (key := self.keys.read(1.0)) is None:
            pass
        return key != CTRL_C

    def _play(self, variant: Variant | None, columns: int) -> bool:
        height = variant.height + 2 if variant else 1
        out = self.out
        # The area under the report: reserved by new lines, then drawn over from its first line on.
        out.write("\x1b[?25l" + "\n" * (height - 1) + (f"\x1b[{height - 1}A" if height > 1 else "") + "\r\x1b7")
        try:
            return self._loop(variant, columns, height)
        finally:
            out.write("\x1b8" + "\r\n".join("\x1b[0m\x1b[K" for _ in range(height)) + "\x1b8\x1b[0m\x1b[?25h")
            out.flush()

    def _loop(self, variant: Variant | None, columns: int, height: int) -> bool:
        """Frames and the text in the reserved area. A window that changes its size stops the animation: the whole
        area is cleared and the text stays alone."""
        start = due = self.clock()
        size = shutil.get_terminal_size((80, 24))
        pad = " " * ((columns - variant.width) // 2) if variant else ""
        stream = iter(())
        while True:
            current = shutil.get_terminal_size((80, 24))
            if variant is not None and current != size:
                variant = None
            frame = None
            if variant is not None:
                try:
                    frame = next(stream, None)
                    if frame is None:  # the first frame, or a pass over: the animation starts again
                        stream = frames(self.animation, variant)
                        frame = next(stream, None)
                except (BrlError, OSError) as error:  # the install is done: a broken animation leaves the text alone
                    log.info("finale animation %s: %s", self.animation, error)
                    variant = None
            if frame is not None:
                lines = [pad + row for row in self._rows(variant, *frame)] + [""]
            else:
                lines = [""] * (height - 1)
            frame_seconds = float(1 / variant.fps) if frame is not None else BLINK_SECONDS / 4
            shown = int((self.clock() - start) / BLINK_SECONDS) % 2 == 0
            text = (TEXT.center(current[0]).rstrip() if shown else "").replace(TEXT, f"\x1b[1;97m{TEXT}\x1b[0m")
            self.out.write("\x1b8" + "\r\n".join(f"{line}\x1b[0m\x1b[K" for line in [*lines, text]))
            self.out.flush()
            due += frame_seconds
            key = self.keys.read(max(due - self.clock(), 0))
            if key is not None:
                return key != CTRL_C

    @staticmethod
    def _rows(variant: Variant, cells: bytes, colors: bytes) -> list[str]:
        """The frame as text lines: a braille glyph per cell, tinted with the nearest color of the grid."""
        width, cell_colors = variant.width, variant.color_cells
        grid_width = variant.grid[0]
        scale = 255 // ((1 << COLOR_BITS) - 1)
        rows = []
        for row in range(variant.height):
            parts, current = [], None
            for column in range(width):
                if colors:
                    index = 3 * ((row // cell_colors) * grid_width + column // cell_colors)
                    color = (colors[index] * scale, colors[index + 1] * scale, colors[index + 2] * scale)
                    if color != current:
                        parts.append("\x1b[38;2;%d;%d;%dm" % color)
                        current = color
                parts.append(chr(0x2800 + cells[row * width + column]))
            rows.append("".join(parts))
        return rows
