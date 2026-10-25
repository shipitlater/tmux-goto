"""Compatibility entry point for the tmux Goto picker."""

from __future__ import annotations

import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from tmux_goto.cli import main


if __name__ == "__main__":
    sys.exit(main())
