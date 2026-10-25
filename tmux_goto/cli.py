"""Picker arguments, top-level errors, and process exit codes."""

from __future__ import annotations

import argparse
import sys

from tmux_goto.ui.app import PickerApp


def main(argv: list[str] | None = None) -> int:
    """Parse the five picker arguments and return the process exit code.

    Missing arguments exit 2. A vanished move target and other runtime
    failures exit 1. Cancel, EOF, signals, and a completed move exit 0.
    """
    parser = argparse.ArgumentParser(description="tmux Goto tree picker")
    parser.add_argument("--socket", required=True, help="tmux socket path")
    parser.add_argument("--client", required=True, help="client tty")
    parser.add_argument("--session", required=True, help="original session ID")
    parser.add_argument("--window", required=True, help="original window ID")
    parser.add_argument("--pane", required=True, help="original pane ID")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 1

    try:
        app = PickerApp(
            socket_path=args.socket,
            client_tty=args.client,
            orig_session_id=args.session,
            orig_window_id=args.window,
            orig_pane_id=args.pane,
        )
        return app.run()
    except Exception as exc:
        print(f"tmux-goto: {exc}", file=sys.stderr)
        return 1
