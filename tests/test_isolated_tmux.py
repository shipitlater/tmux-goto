"""Run, cancel, and select-move against an isolated tmux server.

The server uses a dedicated socket in a temporary directory and starts with
`-f /dev/null`. Every tmux command passes `-S`. `TMUX` and `TMUX_PANE` are
removed from this process so the user's server is never queried. Cleanup is
`kill-server` with that same `-S` socket.
"""

from __future__ import annotations

import fcntl
import os
import pty
import shlex
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tmux-goto.py"


class IsolatedTmuxPickerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-test-")
        self.sock = str(Path(self.tmp.name) / "tmux.sock")
        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env["TERM"] = "xterm-256color"
        self.master = None
        self.proc = None
        self.addCleanup(self._cleanup)

    def test_run_cancel_and_select_move(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)

        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index = self._pane_indexes(caller, target)[0]
        capture = self._wait_capture(picker, f"위치: alpha:0.{caller_index}")
        self.assertIn("/ search windows and panes", capture)
        self.assertEqual(self._client_pane(), caller)

        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), caller)

        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"위치: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"위치: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: self._client_pane() == target and picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), target)
        self.assertNotIn(picker, self._pane_ids())

    def _start_attached_client(self):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.master = master
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.proc = subprocess.Popen(
            [
                "tmux",
                "-S",
                self.sock,
                "-f",
                "/dev/null",
                "new-session",
                "-s",
                "alpha",
                "-x",
                "120",
                "-y",
                "40",
                "--",
                "sleep",
                "600",
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)

    def _start_picker(self, target_pane, tty, session_id, window_id, caller):
        command = " ".join(
            [
                "exec",
                sys.executable,
                "-B",
                shlex.quote(str(SCRIPT)),
                "--socket",
                shlex.quote(self.sock),
                "--client",
                shlex.quote(tty),
                "--session",
                shlex.quote(session_id),
                "--window",
                shlex.quote(window_id),
                "--pane",
                shlex.quote(caller),
            ]
        )
        created = self.tmux(
            "split-window",
            "-t",
            target_pane,
            "-v",
            "-l",
            "16",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            command,
        )
        return created.stdout.strip()

    def _wait_client(self):
        found = {}

        def ready():
            result = self.tmux(
                "list-clients",
                "-F",
                "#{client_tty}\t#{pane_id}\t#{session_id}\t#{window_id}",
                check=False,
            )
            if not result.stdout.strip():
                return False
            found["row"] = result.stdout.strip().split("\t")
            return True

        self._wait_until(ready)
        return found["row"]

    def _other_pane(self, window_id, caller):
        listed = self.tmux("list-panes", "-t", window_id, "-F", "#{pane_id}").stdout.split()
        others = [pane_id for pane_id in listed if pane_id != caller]
        self.assertEqual(len(others), 1)
        return others[0]

    def _pane_indexes(self, caller, target):
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_index}").stdout.splitlines()
        indexes = dict(line.split("\t") for line in listed)
        return int(indexes[caller]), int(indexes[target])

    def _pane_ids(self):
        result = self.tmux("list-panes", "-a", "-F", "#{pane_id}", check=False)
        return set(result.stdout.split())

    def _client_pane(self):
        result = self.tmux("list-clients", "-F", "#{pane_id}", check=False)
        return result.stdout.strip()

    def _wait_capture(self, pane_id, text):
        found = {}

        def ready():
            result = self.tmux("capture-pane", "-p", "-t", pane_id, check=False)
            found["text"] = result.stdout
            return text in result.stdout

        self._wait_until(ready, message=lambda: found.get("text", ""))
        return found["text"]

    def _wait_until(self, predicate, timeout=5, message=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._drain()
            if predicate():
                return
            time.sleep(0.05)
        detail = message() if message else ""
        self.fail(f"timed out waiting for isolated tmux state\n{detail}")

    def _drain(self):
        if self.master is None:
            return
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except BlockingIOError:
                return
            if not chunk:
                return

    def tmux(self, *args, check=True):
        command = ["tmux", "-S", self.sock, *args]
        result = subprocess.run(command, capture_output=True, text=True, env=self.env, check=False)
        if check and result.returncode != 0:
            self.fail(f"{command}\nstdout={result.stdout!r}\nstderr={result.stderr!r}")
        return result

    def _cleanup(self):
        if self.sock:
            subprocess.run(
                ["tmux", "-S", self.sock, "kill-server"],
                capture_output=True,
                env=self.env,
                check=False,
            )
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=2)
        if self.master is not None:
            os.close(self.master)
            self.master = None
        if self.tmp is not None:
            self.tmp.cleanup()
            self.tmp = None


if __name__ == "__main__":
    unittest.main()
