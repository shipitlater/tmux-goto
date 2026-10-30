"""Actual client focus reports on owned PTYs and temporary tmux servers."""

from __future__ import annotations

import os
import pty
import subprocess
import unittest
from unittest.mock import patch

from test_install import ServerCase
from tmux_goto.bell import read_pending_bells
from tmux_goto.focus import FOCUS_PREFIX, pane_has_focused_client
from tmux_goto.hooks import install_hooks, remove_hooks
from tmux_goto.cli import run_server_command


class FocusedClientTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.tmux("set-option", "-s", "focus-events", "on")
        install_hooks(self.sock)

    def report(self, event, master=None, tty=None):
        if tty is None:
            tty = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        os.write(self.master if master is None else master, b"\x1b[I" if event == "in" else b"\x1b[O")
        self._wait_until(lambda: self.tmux("show-options", "-sqv", FOCUS_PREFIX + tty).stdout.strip().endswith(":" + event))
        return tty

    def test_initial_flags_are_untrusted_then_real_reports_control_suppression(self):
        pane = self._format("alpha:0", "#{pane_id}")
        self._attach(120, 40)
        self.assertIn("focused", self.tmux("list-clients", "-F", "#{client_flags}").stdout)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        observed_tty = self.report("in")
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        install_hooks(self.sock)
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.report("out")
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        # A session switch sets tmux's initial focused flag again. The last
        # actual report still says out, so that synthetic state is untrusted.
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        tty = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        self.tmux("switch-client", "-c", tty, "-t", "beta")
        self.tmux("switch-client", "-c", tty, "-t", "alpha")
        self.assertIn("focused", self.tmux("list-clients", "-F", "#{client_flags}").stdout)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.report("in")
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.tmux("set-option", "-s", "focus-events", "off")
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.tmux("detach-client", "-t", tty)
        self._wait_until(lambda: self.tmux("show-options", "-sqv", FOCUS_PREFIX + observed_tty).stdout == "")
        self.assertFalse(pane_has_focused_client(self.sock, pane))

    def test_pane_window_modal_copy_mode_and_prefix_are_distinct(self):
        pane = self._format("alpha:0", "#{pane_id}")
        other = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        hidden = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        self._attach(120, 40)
        self.report("in")
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.assertFalse(pane_has_focused_client(self.sock, other))
        self.assertEqual(self._format(hidden, "#{pane_active}"), "1")
        self.assertFalse(pane_has_focused_client(self.sock, hidden))
        self.tmux("select-pane", "-t", other)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.assertTrue(pane_has_focused_client(self.sock, other))
        self.tmux("select-pane", "-t", pane)
        modal = self.tmux("new-pane", "-O", "-t", pane, "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.assertFalse(pane_has_focused_client(self.sock, modal))
        self.tmux("kill-pane", "-t", modal)
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.tmux("copy-mode", "-t", pane)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.tmux("send-keys", "-X", "-t", pane, "cancel")
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        tty = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        self.tmux("switch-client", "-c", tty, "-T", "prefix")
        self.assertFalse(pane_has_focused_client(self.sock, pane))

    def test_any_matching_client_counts_but_unobserved_clients_do_not(self):
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:")
        self.tmux("select-window", "-t", "beta:" + self._format("alpha:0", "#{window_id}"))
        self._attach(120, 40)
        first = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        self.report("out", tty=first)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        client = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", "beta"],
            stdin=slave, stdout=slave, stderr=slave, env=self.env, start_new_session=True,
        )
        os.close(slave)

        def cleanup_client():
            if client.poll() is None:
                client.terminate()
            client.wait(timeout=3)

        self.addCleanup(cleanup_client)
        self._wait_until(lambda: len(self.tmux("list-clients", "-F", "#{client_tty}").stdout.splitlines()) == 2)
        second = next(tty for tty in self.tmux("list-clients", "-F", "#{client_tty}").stdout.splitlines() if tty != first)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.report("in", master, second)
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.report("out", master, second)
        self.assertFalse(pane_has_focused_client(self.sock, pane))
        self.report("in", tty=first)
        self.assertTrue(pane_has_focused_client(self.sock, pane))

    def test_local_hooks_and_removal_preserve_user_entries_and_clear_evidence(self):
        self.tmux("set-hook", "-t", "alpha:", "client-focus-in[user]", "set-option -s @user-focus kept")
        install_hooks(self.sock)
        self._attach(120, 40)
        self.report("in")
        pane = self._format("alpha:0", "#{pane_id}")
        self.assertTrue(pane_has_focused_client(self.sock, pane))
        self.assertEqual(self.tmux("show-options", "-sqv", "@user-focus").stdout, "kept\n")
        remove_hooks(self.sock)
        self.assertNotIn(FOCUS_PREFIX, self.tmux("show-options", "-s").stdout)
        self.assertIn("[user]", self.tmux("show-hooks", "-t", "alpha:", "client-focus-in").stdout)
        self.assertNotIn("[tmux-goto]", self.tmux("show-hooks", "-t", "alpha:", "client-focus-in").stdout)
        self.assertFalse(pane_has_focused_client(self.sock, pane))

    def test_picker_acks_the_focused_origin_but_keeps_other_and_new_bells(self):
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("respawn-pane", "-k", "-t", pane, "sh")
        other = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        run_server_command("install")
        self._attach(120, 40)
        tty = self.report("out")
        self._ring(pane)
        self._ring(other)
        self.report("in", tty=tty)

        # Exercise the binding: the prefix table must have returned to root
        # when the launcher checks focus, before its modal takes input.
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        screen = self._wait_capture(modal, "j/k: row")
        self.assertNotIn(pane, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertNotIn("Bell: pending", screen)

        self._ring(pane)
        self._wait_capture(modal, "Bell: pending")
        self.assertIn(pane, read_pending_bells(self.sock))

    def test_picker_keeps_bells_without_confirmed_terminal_focus(self):
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("respawn-pane", "-k", "-t", pane, "sh")
        self._attach(120, 40)
        for state in ("unknown", "out", "disabled"):
            with self.subTest(focus=state):
                if state == "out":
                    self.report("out")
                elif state == "disabled":
                    self.report("in")
                    self.tmux("set-option", "-s", "focus-events", "off")
                self._ring(pane)
                run_server_command("open")
                modal = self._wait_modal()
                self._wait_capture(modal, "Bell: pending")
                self.assertIn(pane, read_pending_bells(self.sock))
                self.tmux("send-keys", "-t", modal, "q")
                self._wait_until(lambda: modal not in self._pane_ids())

    def _ring(self, pane):
        self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane in read_pending_bells(self.sock))

    def test_query_failure_keeps_audio(self):
        with patch("tmux_goto.focus.run_tmux", side_effect=OSError("unavailable")):
            self.assertFalse(pane_has_focused_client(self.sock, "%0"))


if __name__ == "__main__":
    unittest.main()
