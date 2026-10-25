"""Raw mode, alternate screen, cursor, mouse tracking, and restore.

``restore`` is idempotent. It runs on a normal return, an exception, EOF,
SIGINT, SIGTERM, SIGHUP, and before a picker handoff. A second call does
not toggle the modes back on.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import termios
import tty


_ENTER_SEQUENCE = "\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h"
_RESTORE_SEQUENCE = "\x1b[?1006l\x1b[?1000l\x1b[?1049l\x1b[?25h"
_EXIT_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Terminal:
    """Own the picker tty for one run."""

    def __init__(self, stdin=None, stdout=None):
        self.stdin = sys.stdin if stdin is None else stdin
        self.stdout = sys.stdout if stdout is None else stdout
        self.resized = False
        self._saved_termios = None
        self._active = False
        self._signals_installed = False
        self._previous_handlers: dict = {}

    def size(self) -> tuple[int, int]:
        """Return ``(columns, rows)``. Fall back to 80x24 when the tty has no size."""
        try:
            measured = os.get_terminal_size(self.stdout.fileno())
            return measured.columns, measured.lines
        except OSError:
            return 80, 24

    def setup(self) -> None:
        """Enable raw mode, the alternate screen, a hidden cursor, and SGR mouse."""
        if self._active:
            return
        descriptor = self.stdin.fileno()
        self._saved_termios = termios.tcgetattr(descriptor)
        self._active = True
        self._install_signals()
        tty.setraw(descriptor)
        self.write(_ENTER_SEQUENCE)

    def restore(self) -> None:
        """Return the tty to the state captured by ``setup``. Safe to call twice."""
        if not self._active:
            return
        self._active = False
        self.write(_RESTORE_SEQUENCE)
        saved = self._saved_termios
        self._saved_termios = None
        if saved is not None:
            with contextlib.suppress(termios.error, OSError):
                termios.tcsetattr(self.stdin.fileno(), termios.TCSAFLUSH, saved)
        self._restore_signals()

    def write(self, data: str) -> None:
        """Write one frame or mode sequence. Ignore a tty that has already closed."""
        with contextlib.suppress(OSError):
            self.stdout.write(data)
            self.stdout.flush()

    def _install_signals(self) -> None:
        if self._signals_installed:
            return
        self._previous_handlers = {
            signum: signal.signal(signum, self._handle_exit) for signum in _EXIT_SIGNALS
        }
        self._previous_handlers[signal.SIGWINCH] = signal.signal(
            signal.SIGWINCH, self._handle_resize
        )
        self._signals_installed = True

    def _restore_signals(self) -> None:
        if not self._signals_installed:
            return
        for signum, handler in self._previous_handlers.items():
            signal.signal(signum, handler)
        self._previous_handlers = {}
        self._signals_installed = False

    def _handle_exit(self, _signum, _frame) -> None:
        self.restore()
        sys.exit(0)

    def _handle_resize(self, _signum, _frame) -> None:
        self.resized = True
