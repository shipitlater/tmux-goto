"""Capture the caller and open a centered picker modal."""

from __future__ import annotations

import sys
from tmux_goto.bell import BELL_PREFIX
from tmux_goto.config import PLUGIN_ROOT
from tmux_goto.focus import pane_has_focused_client
from tmux_goto.tmux import TmuxError, run_tmux, shell_quote

PICKER_ENTRY = PLUGIN_ROOT / "tmux-goto.py"


def open_shell_command(python_bin: str, entry: str) -> str:
    """Shell command that opens the picker. Paths may contain spaces or quotes."""
    return f"{shell_quote(python_bin)} -B {shell_quote(entry)} open"


def modal_geometry(window_width: int, window_height: int) -> tuple[int, int, int, int]:
    """Return ``(width, height, x, y)`` for a centered modal pane.

    Width is 120 columns when the window is wider than 150, otherwise 80% of
    the window. Height is 65% of the window.
    """
    pane_width = 120 if window_width > 150 else (window_width * 80) // 100
    pane_height = (window_height * 65) // 100
    pos_x = (window_width - pane_width) // 2
    pos_y = (window_height - pane_height) // 2
    return pane_width, pane_height, pos_x, pos_y


def open_picker(socket_path: str, context: tuple[str, str, str, str] | None) -> None:
    """Capture the caller's context, then open the modal picker pane."""
    client, session, window, pane, width, height = _capture_context(socket_path, context)
    pane_width, pane_height, pos_x, pos_y = modal_geometry(width, height)
    # Check before the modal takes input and stops counting as pane focus.
    acknowledge = []
    if pane_has_focused_client(socket_path, pane):
        acknowledge = ["set-option", "-suq", BELL_PREFIX + pane, ";"]
    created = run_tmux(
        socket_path,
        [
            *acknowledge,
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-s",
            "default",
            "-B",
            "single",
            "-x",
            str(pane_width),
            "-y",
            str(pane_height),
            "-X",
            str(pos_x),
            "-Y",
            str(pos_y),
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            pane,
            "--",
            sys.executable,
            "-B",
            str(PICKER_ENTRY),
            "--socket",
            socket_path,
            "--client",
            client,
            "--session",
            session,
            "--window",
            window,
            "--pane",
            pane,
        ],
    )
    if created.returncode != 0:
        detail = created.stderr.strip()
        raise TmuxError(detail or "cannot open the picker")
    lines = created.stdout.strip().splitlines()
    modal = lines[-1] if lines else ""
    if not modal.startswith("%"):
        raise TmuxError("cannot open the picker")
    remain = run_tmux(
        socket_path,
        ["set-option", "-p", "-t", modal, "remain-on-exit", "off"],
    )
    if remain.returncode != 0:
        detail = remain.stderr.strip()
        raise TmuxError(detail or "cannot set remain-on-exit")


def _capture_context(
    socket_path: str, context: tuple[str, str, str, str] | None = None
) -> tuple[str, str, str, str, int, int]:
    """Read the client and the original pane before a modal pane exists."""
    args = ["display-message", "-p"]
    if context is not None:
        _client, session, window, pane = context
        args.extend(["-t", f"{session}:{window}.{pane}"])
    args.append("#{client_tty}\x1f#{session_id}\x1f#{window_id}\x1f#{pane_id}\x1f#{window_width}\x1f#{window_height}")
    result = run_tmux(
        socket_path,
        args,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise TmuxError(detail or "cannot capture the client context")
    text = result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout
    parts = text.split("\x1f")
    if len(parts) != 6:
        raise TmuxError("cannot capture the client context")
    client, session, window, pane, width, height = parts
    if context is not None:
        if (session, window, pane) != context[1:]:
            raise TmuxError("the picker caller's pane no longer exists")
        client = context[0]
    if not width.isdigit() or not height.isdigit() or pane == "":
        raise TmuxError("cannot capture the client context")
    return client, session, window, pane, int(width), int(height)
