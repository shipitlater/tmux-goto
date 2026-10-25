"""Pane bell marks, visits, and handoff acks on an isolated tmux server.

Every server uses a temporary socket and ``-f /dev/null``. Commands pass
``-S``. ``TMUX`` and ``TMUX_PANE`` are removed so the user's server is never
used. Cleanup is ``kill-server`` with that socket.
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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.bell import (
    EXIT_HOOK_BODY,
    EXIT_HOOK_NAME,
    MARK_HOOK_BODY,
    MARK_HOOK_NAME,
    RETURN_CLIENT_OPTION,
    RETURN_PANE_OPTION,
    RETURN_PICKER_OPTION,
    bell_pane_ids,
    orphan_cleanup_argv,
    parse_pending_bells,
    read_pending_bells,
    state_hooks,
)
from tmux_goto.tmux import MISSING_TARGET_MESSAGE, SWITCH_FAILED_MESSAGE, queue_picker_handoff


SCRIPT = ROOT / "tmux-goto.py"
_ENV_KEYS = ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")


class ParsePendingBellsTest(unittest.TestCase):
    def test_hook_bodies_are_tmux_commands_without_audio_or_delay(self):
        bodies = [body for _name, body in state_hooks()]
        self.assertIn((MARK_HOOK_NAME, MARK_HOOK_BODY), state_hooks())
        self.assertEqual(MARK_HOOK_BODY, 'set-option -s "@goto-bell-#{hook_pane}" 1')
        self.assertEqual(EXIT_HOOK_BODY, 'set-option -u -s "@goto-bell-#{hook_pane}"')
        self.assertIn((EXIT_HOOK_NAME, EXIT_HOOK_BODY), state_hooks())
        for body in bodies:
            self.assertNotIn("run-shell", body)
            self.assertNotIn("sleep", body)
            self.assertNotIn("afplay", body)
            self.assertNotIn("paplay", body)

    def test_server_table_keeps_only_unacknowledged_pane_ids(self):
        text = "\n".join(
            [
                "@goto-bell-%1 1",
                '@goto-bell-%2 "1"',
                "@goto-bell-%3 0",
                "@goto-bell-sound off",
                '@goto-return-pane "%0"',
                "monitor-bell off",
                'dark-theme-black "#{?#{e|>=:#{client_colours},256},gray5,black}"',
            ]
        )
        self.assertEqual(parse_pending_bells(text), {"%1", "%2"})

    def test_orphan_cleanup_checks_each_candidate_in_one_command(self):
        text = "\n".join(
            [
                "@goto-bell-%10 1",
                "@goto-bell-%2 0",
                '@goto-bell-%2 "1"',
                "@goto-bell-sound off",
                "@goto-return-pane %4",
                "@goto-bell-%x 1",
                "@goto-bell- 1",
            ]
        )
        self.assertEqual(bell_pane_ids(text), ("%2", "%10"))
        self.assertEqual(
            orphan_cleanup_argv(["%42"]),
            [
                "if-shell",
                "-F",
                "#{S:#{W:#{P:#{?#{==:#{pane_id},%42},1,}}}}",
                "",
                "set-option -suq @goto-bell-%42",
            ],
        )
        two = orphan_cleanup_argv(["%1", "%2"])
        self.assertEqual(two.count(";"), 1)
        self.assertNotIn("run-shell", two)
        self.assertNotIn("-b", two)
        self.assertEqual(two[0], "if-shell")
        self.assertEqual(two[1], "-F")
        self.assertEqual(two[3], "")
        self.assertEqual(two[4], "set-option -suq @goto-bell-%1")
        for pane_id in ("", "42", "%", "%42x", "%42;id", "%%1"):
            with self.assertRaises(ValueError):
                orphan_cleanup_argv([pane_id])


class BellStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-bell-")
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
        self.extra_procs = []
        self.extra_masters = []
        self.addCleanup(self._cleanup)

    def test_real_bells_mark_repeat_and_share_a_linked_pane(self):
        tty, caller, _session, _window = self._start_client()
        self._install_hooks()
        native = self._native_bell_settings()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._ring(caller)
        self._ring(other)
        pending = read_pending_bells(self.sock)
        self.assertEqual(pending, {caller, other})
        self.assertEqual(self._bell_value(caller), "1")
        self.assertNotIn("@goto-bell-", self.tmux("show-options", "-p", "-t", caller).stdout)
        self.assertNotIn("@goto-bell-", self.tmux("show-options", "-w", "-t", caller).stdout)

        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.split()
        self.assertGreaterEqual(listed.count(caller), 2)
        self.assertEqual(read_pending_bells(self.sock), {caller, other})

        # new-session leaves the detached session newer than alpha, so the
        # pane hook would treat the next select as detached. A key on the
        # attached client makes alpha current again without changing panes.
        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("select-pane", "-t", other)
        self._wait_until(lambda: read_pending_bells(self.sock) == {caller})
        self.assertEqual(self.tmux("show-options", "-gv", "focus-events").stdout.strip(), "off")
        self.assertEqual(self.tmux("show-options", "-gv", "monitor-bell").stdout.strip(), "off")
        self.assertEqual(self._native_bell_settings(), native)

        self.tmux("new-session", "-d", "-s", "gamma", "--", "sh")
        self.tmux("split-window", "-d", "-t", "gamma:0", "--", "sh")
        detached = self.tmux("list-panes", "-s", "-t", "gamma", "-F", "#{pane_id}").stdout.split()
        for pane_id in detached:
            self._ring(pane_id)
        self.tmux("select-pane", "-t", detached[1])
        self._wait_until(lambda: set(detached).issubset(read_pending_bells(self.sock)))

        self._ring(other)
        self.tmux("select-window", "-t", "alpha:0")
        current = self.tmux("display-message", "-p", "-c", tty, "#{pane_id}").stdout.strip()
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sh")
        created = self.tmux("display-message", "-p", "-t", "alpha:1", "#{pane_id}").stdout.strip()
        self._ring(created)
        self.tmux("select-window", "-t", "alpha:1")
        self._wait_until(lambda: created not in read_pending_bells(self.sock))
        self.assertIn(current, read_pending_bells(self.sock))

        self.tmux("respawn-pane", "-k", "-t", other, "sh", "-c", "exit 0")
        self._wait_until(lambda: other not in self._pane_ids())
        self.assertNotIn(other, read_pending_bells(self.sock))

    def test_detached_link_does_not_ack_until_an_attached_visit(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        self._ring(caller)
        self._ring(other)

        # The attached client is showing this window. The select targets the
        # detached session that links it.
        self.tmux("select-pane", "-t", f"beta:1.{other}")
        self.assertEqual(self._client_pane(tty), other)
        self.assertEqual(read_pending_bells(self.sock), {caller, other})

        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self._ring(caller)
        self.tmux("switch-client", "-c", tty, "-t", other)
        self._wait_until(lambda: other not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

        self._ring(other)
        self.tmux("select-pane", "-t", caller)
        self._ring(caller)
        picker = self.tmux(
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
            caller,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        self.tmux("set-option", "-s", RETURN_PANE_OPTION, caller)
        self.tmux("set-option", "-s", RETURN_CLIENT_OPTION, tty)
        self.tmux("set-option", "-s", RETURN_PICKER_OPTION, picker)
        self.tmux("kill-pane", "-t", picker)
        self._wait_until(lambda: not self._option_set(RETURN_PANE_OPTION))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_CLIENT_OPTION))
        self.assertFalse(self._option_set(RETURN_PICKER_OPTION))

        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.assertFalse(self._option_set(RETURN_PANE_OPTION))
        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_visits_ack_the_displayed_pane_and_picker_dismissal(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "mouse", "on")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)

        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        other_tty = self._attach_client("beta")
        second = self._client_pane(other_tty)
        self._ring(second)
        self.tmux("switch-client", "-c", tty, "-t", second)
        self._wait_until(lambda: second not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", tty, "-t", "alpha")

        self.tmux("detach-client", "-t", tty)
        self._ring(target)
        self.assertIn(target, read_pending_bells(self.sock))
        tty, _pane, session_id, window_id = self._reattach()
        landed = self._client_pane(tty)
        self._wait_until(lambda: landed not in read_pending_bells(self.sock))

        self._ring(caller)
        self._ring(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, self._location_line(target))
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "a")
        self.assertIn(target, read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.tmux("send-keys", "-t", picker, "Escape")
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(target, read_pending_bells(self.sock))

        self._ring(caller)
        self._wait_until(
            lambda: b"\x1b[?1000h" in self.transcript
            or b"\x1b[?1002h" in self.transcript
            or b"\x1b[?1003h" in self.transcript
            or b"\x1b[?1006h" in self.transcript
        )
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.assertIn(caller, read_pending_bells(self.sock))
        os.write(self.master, b"\x1b[<0;110;35M\x1b[<0;110;35m")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(target, read_pending_bells(self.sock))

    def test_successful_handoff_acks_only_the_reached_pane(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: self._client_pane(tty) == target and picker not in self._pane_ids())
        self._wait_until(lambda: target not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_PANE_OPTION))
        self._ring(target)
        self.assertIn(target, read_pending_bells(self.sock))

        # The picker opens on the pane that is current, so that pane is both
        # the return event and the window's representative.
        self._ring(caller)
        picker = self._start_modal(target, tty, session_id, window_id, target)
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "k", "k", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and self._client_pane(tty) == target)
        self._wait_until(lambda: target not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

    def test_one_command_acks_only_the_final_pane(self):
        tty, caller, _session_id, _window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._ring(other)
        self.tmux("select-pane", "-t", other, ";", "select-pane", "-t", caller)
        self.assertEqual(self._client_pane(tty), caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_visit_hook_acks_each_successful_handoff_target(self):
        tty, caller, session_id, caller_window = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sh")
        foreign = self.tmux("display-message", "-p", "-t", "alpha:1", "#{pane_id}").stdout.strip()
        foreign_window = self.tmux("display-message", "-p", "-t", "alpha:1", "#{window_id}").stdout.strip()
        self._ring(caller)
        self._ring(other)
        self._ring(foreign)

        self._queue_sleep_handoff(tty, caller, other, session_id, caller_window)
        self._wait_until(lambda: other not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(foreign, read_pending_bells(self.sock))

        self._ring(other)
        self._queue_sleep_handoff(tty, other, caller, session_id, caller_window)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertIn(foreign, read_pending_bells(self.sock))

        self._ring(caller)
        self._queue_sleep_handoff(tty, caller, foreign, session_id, foreign_window)
        self._wait_until(lambda: foreign not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_bell_marked_after_the_visit_hook_survives_handoff(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux(
            "set-hook",
            "-g",
            "client-session-changed[zz-mark]",
            'set-option -s "@goto-bell-#{hook_pane}" 1',
        )
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._queue_sleep_handoff(tty, caller, other, session_id, window_id)
        self.assertEqual(self._client_pane(tty), other)
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertEqual(self._bell_value(other), "1")
        self.assertIn(caller, read_pending_bells(self.sock))
        self._remove_hook("client-session-changed[zz-mark]")

    def test_failed_moves_keep_bells_until_a_later_visit(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "display-time", "5000")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)

        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", target, "exit", "Enter")
        self._wait_until(lambda: target not in self._pane_ids())
        self.assertNotIn(target, read_pending_bells(self.sock))
        self.tmux("send-keys", "-t", picker, "j", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript)
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_PANE_OPTION))
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        replacement = self._other_pane(caller)
        self.tmux("select-pane", "-t", replacement)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))

        self._ring(caller)
        self._ring(replacement)
        self._install_death_hook(replacement)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, replacement_index = self._pane_indexes(caller, replacement)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{replacement_index}")
        message_at = len(self.transcript)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and replacement not in self._pane_ids())
        self._wait_until(
            lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript[message_at:]
        )
        self.assertNotIn(SWITCH_FAILED_MESSAGE.encode(), self.transcript[message_at:])
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(replacement, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_PANE_OPTION))
        self._remove_hook("window-pane-changed[00-fail]")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        alive = self._other_pane(caller)
        self._ring(alive)
        self.tmux("select-pane", "-t", alive)
        self._wait_until(lambda: alive not in read_pending_bells(self.sock))
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))

        other_tty = self._attach_client("alpha")
        self._ring(caller)
        self._ring(alive)
        self._install_disconnect_hook(tty)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "j", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: tty not in self._client_ttys())
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(alive, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_PANE_OPTION))
        # display-message -c cannot reach a client that has already detached.
        self._remove_hook("window-pane-changed[00-fail]")
        self.tmux("switch-client", "-c", other_tty, "-t", alive)
        self._wait_until(lambda: alive not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

    def test_delayed_return_hook_suppresses_and_then_lets_visits_through(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks(visit=False)
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        # select-pane does not move an attached client onto another window.
        self.tmux("split-window", "-t", caller, "-d", "-v", "--", "sh")
        third = next(
            pane_id
            for pane_id in self.tmux("list-panes", "-t", "alpha:0", "-F", "#{pane_id}").stdout.split()
            if pane_id not in {caller, target}
        )
        self._ring(caller)
        self._ring(target)
        self._ring(third)
        self._install_death_hook(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self._move_to_location(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and target not in self._pane_ids())
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(target, read_pending_bells(self.sock))
        self.assertTrue(self._option_set(RETURN_PANE_OPTION))
        self.assertEqual(self._option_value(RETURN_PANE_OPTION), caller)
        self._remove_hook("window-pane-changed[00-fail]")

        self._install_hooks()
        self.tmux("select-pane", "-t", third)
        self._wait_until(lambda: third not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertTrue(self._option_set(RETURN_PANE_OPTION))
        # The picker is already gone, so this select is a real visit. It acks
        # and must not consume the identity the missed return left behind.
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertTrue(self._option_set(RETURN_PANE_OPTION))
        self._ring(caller)
        self.tmux("select-pane", "-t", third)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertTrue(self._option_set(RETURN_CLIENT_OPTION))
        self.assertTrue(self._option_set(RETURN_PICKER_OPTION))

    def test_foreign_select_pane_acks_without_consuming_the_return(self):
        tty, caller, _session_id, _window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self.tmux("select-pane", "-t", other)
        other_tty = self._attach_client("alpha")
        self._ring(caller)
        picker = self.tmux(
            "split-window",
            "-t",
            other,
            "-d",
            "-l",
            "4",
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        self.tmux("set-option", "-s", RETURN_PANE_OPTION, caller)
        self.tmux("set-option", "-s", RETURN_CLIENT_OPTION, tty)
        self.tmux("set-option", "-s", RETURN_PICKER_OPTION, picker)

        # Client B runs select-pane. window-pane-changed still has an empty
        # hook_client; hook_old_pane is the pane B left, not the picker.
        b_pane = self.tmux("display-message", "-p", "-c", other_tty, "#{pane_id}").stdout.strip()
        self.tmux(
            "send-keys",
            "-t",
            b_pane,
            f"tmux -S {self.sock} select-pane -t {caller}",
            "Enter",
        )
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertTrue(self._option_set(RETURN_PANE_OPTION))
        self.assertEqual(self._option_value(RETURN_PANE_OPTION), caller)
        self.assertEqual(self._option_value(RETURN_PICKER_OPTION), picker)

        self._ring(caller)
        self.tmux("select-pane", "-t", picker)
        self.tmux("kill-pane", "-t", picker)
        self._wait_until(lambda: not self._option_set(RETURN_PANE_OPTION))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertFalse(self._option_set(RETURN_CLIENT_OPTION))
        self.assertFalse(self._option_set(RETURN_PICKER_OPTION))

    def test_queue_reports_a_vanished_target_as_missing(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "display-time", "5000")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)
        self._install_death_hook(target)
        picker = self.tmux(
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
            caller,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        message_at = len(self.transcript)
        # The picker hands this compound target to switch-client. After the
        # pane dies, display-message -t still exits 0 and names another pane.
        queue_picker_handoff(
            self.sock,
            picker,
            tty,
            f"{session_id}:{window_id}.{target}",
            caller,
        )
        self._wait_until(lambda: picker not in self._pane_ids() and target not in self._pane_ids())
        self._wait_until(lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript[message_at:])
        self.assertNotIn(SWITCH_FAILED_MESSAGE.encode(), self.transcript[message_at:])
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(target, read_pending_bells(self.sock))
        self._remove_hook("window-pane-changed[00-fail]")

    def _start_client(self):
        self._start_attached_client()
        return self._wait_client()

    def _install_hooks(self, visit=True):
        for name, body in state_hooks():
            if not visit and name not in {MARK_HOOK_NAME, EXIT_HOOK_NAME}:
                continue
            self.tmux("set-hook", "-g", name, body)

    def _install_death_hook(self, pane_id):
        command = "respawn-pane -k -t " + shlex.quote(pane_id) + " sh -c 'exit 0'"
        body = "if-shell -F '#{?#{@goto-return-pane},1,0}' " + shlex.quote(command)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)

    def _install_disconnect_hook(self, tty):
        # kill-client inside a hook does not drop the client on tmux 3.8.
        # detach-client does, and it runs before switch-client in the queue.
        command = "detach-client -t " + shlex.quote(tty)
        body = "if-shell -F '#{?#{@goto-return-pane},1,0}' " + shlex.quote(command)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)

    def _remove_hook(self, name):
        self.tmux("set-hook", "-gu", name)

    def _native_bell_settings(self):
        return (
            self.tmux("show-options", "-gv", "bell-action").stdout.strip(),
            self.tmux("show-options", "-gv", "visual-bell").stdout.strip(),
        )

    def _ring(self, pane_id):
        self.tmux("send-keys", "-t", pane_id, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane_id in read_pending_bells(self.sock))

    def _bell_value(self, pane_id):
        result = self.tmux("show-options", "-s", "-v", f"@goto-bell-{pane_id}", check=False)
        return result.stdout.strip()

    def _queue_sleep_handoff(self, tty, origin, target, session_id, window_id):
        picker = self.tmux(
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
            origin,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        queue_picker_handoff(
            self.sock,
            picker,
            tty,
            f"{session_id}:{window_id}.{target}",
            origin,
        )
        self._wait_until(
            lambda: picker not in self._pane_ids() and self._client_pane(tty) == target
        )

    def _bell_value(self, pane_id):
        result = self.tmux("show-options", "-s", "-v", f"@goto-bell-{pane_id}", check=False)
        return result.stdout.strip()

    def _option_set(self, name):
        result = self.tmux("show-options", "-s", "-v", name, check=False)
        return result.returncode == 0

    def _option_value(self, name):
        return self.tmux("show-options", "-s", "-v", name).stdout.strip()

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
                "sh",
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)

    def _attach_client(self, session):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        proc = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", session],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)
        self.extra_masters.append(master)
        self.extra_procs.append(proc)
        found = {}

        def ready():
            rows = self.tmux("list-clients", "-F", "#{client_tty}\t#{session_name}", check=False)
            for line in rows.stdout.splitlines():
                tty, name = line.split("\t")
                if name == session and tty != self._primary_tty():
                    found["tty"] = tty
                    return True
            return False

        self._wait_until(ready)
        return found["tty"]

    def _primary_tty(self):
        if self.proc is None:
            return ""
        rows = self.tmux("list-clients", "-F", "#{client_tty}\t#{client_pid}", check=False)
        for line in rows.stdout.splitlines():
            tty, pid = line.split("\t")
            if pid == str(self.proc.pid):
                return tty
        return ""

    def _reattach(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=2)
        if self.master is not None:
            os.close(self.master)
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
        self.master = master
        self.proc = proc
        self.transcript = bytearray()
        return self._wait_client()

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
        pid = str(self.proc.pid)

        def ready():
            result = self.tmux(
                "list-clients",
                "-F",
                "#{client_tty}\t#{pane_id}\t#{session_id}\t#{window_id}\t#{client_pid}",
                check=False,
            )
            for line in result.stdout.splitlines():
                tty, pane_id, session_id, window_id, client_pid = line.split("\t")
                if client_pid == pid:
                    found["row"] = (tty, pane_id, session_id, window_id)
                    return True
            return False

        self._wait_until(ready)
        return found["row"]

    def _other_pane(self, caller):
        listed = self.tmux("list-panes", "-t", "alpha:0", "-F", "#{pane_id}").stdout.split()
        others = [pane_id for pane_id in listed if pane_id != caller]
        self.assertGreaterEqual(len(others), 1)
        return others[-1]

    def _pane_indexes(self, caller, target):
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_index}").stdout.splitlines()
        indexes = {}
        for line in listed:
            pane_id, index = line.split("\t")
            indexes[pane_id] = int(index)
        return indexes[caller], indexes[target]

    def _location_line(self, pane_id):
        index = self.tmux("display-message", "-p", "-t", pane_id, "#{window_index}.#{pane_index}")
        session = self.tmux("display-message", "-p", "-t", pane_id, "#{session_name}").stdout.strip()
        return f"Location: {session}:{index.stdout.strip()}"

    def _pane_ids(self):
        result = self.tmux("list-panes", "-a", "-F", "#{pane_id}", check=False)
        return set(result.stdout.split())

    def _client_pane(self, tty):
        result = self.tmux("display-message", "-p", "-c", tty, "#{pane_id}", check=False)
        return result.stdout.strip()

    def _client_ttys(self):
        result = self.tmux("list-clients", "-F", "#{client_tty}", check=False)
        return set(result.stdout.split())

    def _move_to_location(self, picker, text):
        for _ in range(8):
            captured = self.tmux("capture-pane", "-p", "-t", picker, check=False).stdout
            if text in captured:
                return
            self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, text)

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
        bells = ""
        try:
            bells = "\n".join(
                line
                for line in self.tmux("show-options", "-s", check=False).stdout.splitlines()
                if line.startswith("@goto")
            )
        except Exception:
            pass
        self.fail(f"timed out waiting for isolated tmux state\n{detail}\n{bells}")

    def _send_literal(self, pane_id, text):
        self.tmux("send-keys", "-t", pane_id, "-l", text)

    def _drain(self):
        for master in [self.master, *self.extra_masters]:
            if master is None:
                continue
            while True:
                try:
                    chunk = os.read(master, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                if master is self.master:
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
        for proc in [self.proc, *self.extra_procs]:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        for master in [self.master, *self.extra_masters]:
            if master is not None:
                os.close(master)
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
