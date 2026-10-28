"""Independent command line entry point for Goto hook registration."""

from __future__ import annotations

import argparse
import sys
from tmux_goto.hooks import install_hooks, remove_hooks
from tmux_goto.tmux import TmuxError, guard_worker_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage Goto hooks on one tmux server")
    parser.add_argument("action", choices=("install", "remove"))
    parser.add_argument("--socket", required=True, help="tmux socket path")
    parser.add_argument("--server-pid", required=True, type=int, help="tmux server PID")
    args = parser.parse_args(argv)
    try:
        with guard_worker_server(args.socket, str(args.server_pid)):
            if args.action == "install":
                install_hooks(args.socket)
            else:
                remove_hooks(args.socket)
    except (OSError, TmuxError) as exc:
        print(f"tmux-goto: {exc}", file=sys.stderr)
        return 1
    verb = "installed" if args.action == "install" else "removed"
    print(f"Goto hooks {verb} on this server.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
