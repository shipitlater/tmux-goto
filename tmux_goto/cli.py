"""Picker arguments, install commands, top-level errors, and exit codes."""

from __future__ import annotations

import argparse
import sys

from tmux_goto.config import ConfigError
from tmux_goto.install import (
    InstallError,
    finish_install,
    install_plugin,
    open_picker,
    uninstall_plugin,
)
from tmux_goto.ui.app import PickerApp
from tmux_goto.sound import SoundError, play_sound

_INTERNAL = {"install", "open", "uninstall", "finish-install", "sound"}


def main(argv: list[str] | None = None) -> int:
    """Run the picker, or an internal install, open, or uninstall command.

    The picker still takes ``--socket``, ``--client``, ``--session``,
    ``--window``, and ``--pane``. Missing picker arguments exit 2. A vanished
    move target and other runtime failures exit 1. Cancel, EOF, signals, and
    a completed move exit 0.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in _INTERNAL:
        return _run_internal(args)
    return _run_picker(args)


def _run_internal(args: list[str]) -> int:
    command = args[0]
    if command == "sound":
        return _run_sound(args[1:])
    if len(args) != 1:
        print(f"tmux-goto: {command} does not take arguments", file=sys.stderr)
        return 2
    try:
        if command == "install":
            install_plugin()
        elif command == "finish-install":
            finish_install()
        elif command == "uninstall":
            uninstall_plugin()
        else:
            open_picker()
    except (ConfigError, InstallError) as exc:
        print(f"tmux-goto: {exc}", file=sys.stderr)
        # finish-install is a background run-shell. A non-zero status opens
        # view mode, so that command reports on stderr and exits 0. install
        # stays non-zero; goto.tmux turns that into 0 for TPM and run-shell.
        if command == "finish-install":
            return 0
        return 1
    return 0


def _run_sound(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Play one tmux Goto bell")
    parser.add_argument("--socket", required=True, help="tmux socket path")
    parser.add_argument("--server-pid", required=True, type=int, help="requesting tmux server PID")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    try:
        play_sound(args.socket, args.server_pid)
    except (ConfigError, SoundError, OSError) as exc:
        print(f"tmux-goto: {exc}", file=sys.stderr)
        return 1
    return 0


def _run_picker(argv: list[str]) -> int:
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
