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
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.bell import read_pending_bells
from tmux_goto.text import string_width


SCRIPT = ROOT / "tmux-goto.py"
_ENV_KEYS = ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")


class IsolatedTmuxPickerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-test-")
        self.sock = str(Path(self.tmp.name) / "tmux.sock")
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmp.name
        self.env = os.environ.copy()
        self.env["TERM"] = "xterm-256color"
        self.master = None
        self.proc = None
        self.transcript = bytearray()
        self.addCleanup(self._cleanup)

    def test_run_cancel_and_select_move(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)

        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index = self._pane_indexes(caller, target)[0]
        capture = self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.assertIn("/ search windows and panes", capture)
        self.assertIn("j/k: row", capture)
        self.assertEqual(self._client_pane(), caller)

        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), caller)

        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: self._client_pane() == target and picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), target)
        self.assertNotIn(picker, self._pane_ids())

    def test_window_row_moves_to_the_representative_pane(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j", "k", "k", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), caller)
        self.assertNotEqual(self._client_pane(), target)
        self.assertNotEqual(caller_index, target_index)

    def test_mouse_wheel_release_and_second_click(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")

        self._send_literal(picker, "\x1b[<65;1;1M")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self._send_literal(picker, "\x1b[<64;1;1M")
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")

        # Row 5 is the second pane when the tree is session, window, caller, target.
        self._send_literal(picker, "\x1b[<0;2;5M")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self._send_literal(picker, "\x1b[<0;2;5m")
        self.assertEqual(self._client_pane(), caller)
        self.assertIn(picker, self._pane_ids())
        self._send_literal(picker, "\x1b[<0;2;5M")
        self._wait_until(lambda: self._client_pane() == target and picker not in self._pane_ids())

    def test_resize_redraws_below_and_above_the_minimum(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self._resize_client(tty, 12, 30)
        self._wait_capture(picker, "Need at least 40x10")
        self._resize_client(tty, 40, 120)
        restored = self._wait_capture(picker, "j/k: row")
        self.assertNotIn("Need at least 40x10", restored)

    def test_search_hangul_places_the_ime_cursor(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "/")
        self._wait_capture(picker, "Up/Down: move")
        self._send_literal(picker, "한")
        self._wait_capture(picker, "/ 한")
        position = self.tmux("display-message", "-p", "-t", picker, "#{cursor_x} #{cursor_y}")
        column, row = position.stdout.split()
        self.assertEqual(int(row), 0)
        self.assertEqual(int(column), string_width("/ 한"))

    def test_signals_exit_and_leave_the_client(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            picker = self._start_picker(caller, tty, session_id, window_id, caller)
            self._wait_capture(picker, "j/k: row")
            pane_pid = self._pane_pid(picker)
            server_pid = int(self.tmux("display-message", "-p", "#{pid}").stdout.strip())
            self.assertNotEqual(pane_pid, server_pid)
            os.kill(pane_pid, signum)
            self._wait_until(lambda: picker not in self._pane_ids())
            self.assertEqual(self._client_pane(), caller)

    def test_zoomed_move_keeps_the_window_zoomed(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("resize-pane", "-Z", "-t", caller)
        self.assertEqual(self._zoom_flag(window_id), "1")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(
            lambda: self._client_pane() == target
            and picker not in self._pane_ids()
            and self._zoom_flag(window_id) == "1"
        )

    def test_vanished_target_reports_an_error_and_stays(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("set-option", "-g", "display-time", "5000")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sleep", "601")
        target = self._other_pane(window_id, caller)
        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("kill-pane", "-t", target)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), caller)
        self._wait_until(
            lambda: b"The move target no longer exists." in self.transcript,
            message=lambda: self.transcript[-800:],
        )

    def test_bell_updates_during_search_without_refreshing_topology(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        fragment = "#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}"
        border_format = "MARK" + fragment + "END"
        self.tmux("set-option", "-g", "pane-border-status", "top")
        self.tmux("set-option", "-g", "pane-border-format", border_format)
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        env = self.env.copy()
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        env["TMUX"] = f"{self.sock},{pid},0"
        installed = subprocess.run([str(ROOT / "goto.tmux")], capture_output=True, text=True, env=env)
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        shell = self.tmux(
            "new-window",
            "-d",
            "-n",
            "commands",
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()

        picker = self._start_picker(caller, tty, session_id, window_id, caller)
        self._picker_pane = picker
        self._wait_capture(picker, "j/k: row")
        self.assertEqual(
            self.tmux("show-options", "-gv", "pane-border-format").stdout.strip(),
            border_format,
        )
        self.assertEqual(
            self.tmux("show-options", "-pv", "-t", picker, "pane-border-format").stdout.strip(),
            "tmux Go to",
        )
        shell_border = self.tmux(
            "show-options", "-pv", "-t", shell, "pane-border-format", check=False
        )
        self.assertNotIn(
            "tmux Go to",
            shell_border.stdout,
            f"code={shell_border.returncode} stdout={shell_border.stdout!r} stderr={shell_border.stderr!r}",
        )

        self.tmux("new-window", "-d", "-n", "uniqwin", "--", "sleep", "40")
        time.sleep(0.4)
        untouched = self.tmux("capture-pane", "-p", "-t", picker).stdout
        self.assertNotIn("uniqwin", untouched)
        self.assertIn("commands", untouched)

        self.tmux("send-keys", "-t", picker, "/", "s", "h")
        self._wait_capture(picker, "/ sh")
        self._ring(shell)
        listed = self._wait_capture(picker, "[!]")
        self.assertIn("/ sh", listed)
        self.assertIn("Bell: pending", listed)
        bell_lines = [line for line in listed.splitlines() if "[!]" in line]
        self.assertTrue(bell_lines)
        for line in bell_lines:
            self.assertRegex(line, r"\d+\.\d+:")
        for line in listed.splitlines():
            if "●" in line:
                self.assertNotIn("[!]", line)
        reversed_pane = self.tmux("capture-pane", "-e", "-p", "-t", picker).stdout
        self.assertIn("\x1b[7m", reversed_pane)
        self.assertIn("[!]", reversed_pane)
        self.assertLess(reversed_pane.index("\x1b[7m"), reversed_pane.index("[!]"))

        other_tty = self._attach_extra_client(tty)
        self.tmux("switch-client", "-c", other_tty, "-t", "alpha:commands")
        self._wait_until(lambda: shell not in read_pending_bells(self.sock))
        self._wait_until(
            self._search_without_bell,
            message=lambda: self.tmux(
                "capture-pane", "-p", "-t", self._picker_pane, check=False
            ).stdout,
        )
        self.assertIn("/ sh", self.tmux("capture-pane", "-p", "-t", picker).stdout)

        self._ring(shell)
        again = self._wait_capture(picker, "[!]")
        self.assertIn("/ sh", again)
        self.assertNotIn("uniqwin", again)
        self.assertIn("[!]", self.tmux("display-message", "-p", "-t", shell, fragment).stdout)
        self.assertEqual(
            self.tmux("show-options", "-gv", "pane-border-format").stdout.strip(),
            border_format,
        )
        self._drain()
        marked_at = len(self.transcript)
        self.tmux("refresh-client", "-t", tty)
        self._wait_until(lambda: b"MARK[!]" in self.transcript[marked_at:])
        self._resize_client(tty, 40, 40)
        narrowed = self._wait_capture(picker, "[!]")
        self.assertIn("/ sh", narrowed)
        self.assertTrue(any(self._is_bell_pane_line(line) for line in narrowed.splitlines()))

    def _ring(self, pane_id):
        self.tmux("send-keys", "-t", pane_id, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane_id in read_pending_bells(self.sock))

    def _search_without_bell(self):
        text = self.tmux("capture-pane", "-p", "-t", self._picker_pane, check=False).stdout
        return "[!]" not in text and "/ sh" in text

    def _is_bell_pane_line(self, line):
        return "[!]" in line and any(part for part in line.split() if "." in part and ":" in part)

    def _attach_extra_client(self, primary):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        proc = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", "alpha"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)
        self.addCleanup(self._close_extra, proc, master)
        found = {}

        def ready():
            rows = self.tmux("list-clients", "-F", "#{client_tty}", check=False)
            ttys = [line for line in rows.stdout.splitlines() if line and line != primary]
            if not ttys:
                return False
            found["tty"] = ttys[-1]
            return True

        self._wait_until(ready)
        return found["tty"]

    def _close_extra(self, proc, master):
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        os.close(master)

    def test_modal_outside_click_closes_the_picker(self):
        self._start_attached_client()
        tty, caller, session_id, window_id = self._wait_client()
        self.tmux("set-option", "-g", "mouse", "on")
        self._wait_until(
            lambda: b"\x1b[?1000h" in self.transcript
            or b"\x1b[?1002h" in self.transcript
            or b"\x1b[?1003h" in self.transcript
            or b"\x1b[?1006h" in self.transcript
        )
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        os.write(self.master, b"\x1b[<0;110;35M\x1b[<0;110;35m")
        self._wait_until(lambda: picker not in self._pane_ids())
        self.assertEqual(self._client_pane(), caller)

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
        command = self._picker_command(tty, session_id, window_id, caller)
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

    def _start_modal(self, target_pane, tty, session_id, window_id, caller):
        created = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-x",
            "80",
            "-y",
            "20",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            target_pane,
            "--",
            self._picker_command(tty, session_id, window_id, caller),
        )
        pane_id = created.stdout.strip().splitlines()[-1]
        self.assertTrue(pane_id.startswith("%"), created.stdout)
        return pane_id

    def _picker_command(self, tty, session_id, window_id, caller):
        return " ".join(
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

    def _send_literal(self, pane_id, text):
        self.tmux("send-keys", "-t", pane_id, "-l", text)

    def _pane_pid(self, pane_id):
        result = self.tmux("display-message", "-p", "-t", pane_id, "#{pane_pid}")
        return int(result.stdout.strip())

    def _zoom_flag(self, window_id):
        result = self.tmux("display-message", "-p", "-t", window_id, "#{window_zoomed_flag}")
        return result.stdout.strip()

    def _resize_client(self, tty, rows, cols):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.kill(self.proc.pid, signal.SIGWINCH)
        self.tmux("refresh-client", "-S", "-t", tty)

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
            self.transcript.extend(chunk)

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
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
