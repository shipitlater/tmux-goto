"""Optional hook controls through the standalone script and picker menu."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_install import ROOT, ServerCase, copy_plugin
from tmux_goto.cli import run_server_command
from tmux_goto.ui.app import PickerApp
from tmux_goto.ui.input import Key, Mouse
from test_picker_ui import app_from_fixture


class HookMenuStateTest(unittest.TestCase):
    def test_menu_calls_script_without_changing_picker_selection(self):
        app = PickerApp("owned-socket", "tty", "$1", "@1", "%1")
        app.load_records(list(app_from_fixture().raw_records_map.values()))
        app.current_index, app.scroll_offset = 5, 0
        app.apply_key(Key("m"))
        self.assertTrue(app.menu_open)
        with patch("tmux_goto.ui.app.run_hook_script", return_value="Goto hooks removed on this server.") as call:
            app.apply_key(Key("j"))
            app.apply_key(Key("enter"))
            call.assert_called_once_with("owned-socket", "remove", None)
        self.assertIn("removed", app.menu_message)
        app.apply_key(Key("esc"))
        self.assertFalse(app.menu_open)
        self.assertEqual((app.current_index, app.scroll_offset), (5, 0))
        app.begin_search()
        app.apply_key(Key("m"))
        self.assertFalse(app.menu_open)
        self.assertEqual(app.search_query, "m")

    def test_script_error_stays_in_menu_and_mouse_can_retry(self):
        app = PickerApp("owned-socket", "tty", "$1", "@1", "%1")
        app.apply_key(Key("m"))
        with patch("tmux_goto.ui.app.run_hook_script", side_effect=RuntimeError("server unavailable")):
            app.apply_key(Key("i"))
        self.assertTrue(app.menu_open)
        self.assertIn("Failed: server unavailable", app.menu_message)
        with patch("tmux_goto.ui.app.run_hook_script", return_value="Goto hooks installed on this server.") as call:
            app.apply_mouse(Mouse(0, 2, 4, True))
            call.assert_not_called()
            app.apply_mouse(Mouse(0, 2, 4, False))
            call.assert_called_once()
        self.assertIsNone(app.apply_key(Key("esc")))
        self.assertEqual(app.apply_key(Key("ctrl-c")), 0)


class HookControlsServerTest(ServerCase):
    def test_script_from_another_directory_preserves_literal_paths_and_other_hooks(self):
        plugin = Path(self.tmp.name) / "plugin ' #{literal}"
        copy_plugin(plugin)
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("set-hook", "-g", "pane-bell[user]", "set-option -s @user-bell kept")
        self.tmux("set-hook", "-p", "-t", pane, "pane-exited[user]", "display-message user-pane")
        self.tmux("bind-key", "-T", "prefix", "g", "display-message", "kept-key")
        before = self.tmux("list-keys", "-T", "prefix").stdout
        pid = self._format(pane, "#{pid}")
        for action in ("install", "install", "remove", "remove", "install"):
            result = subprocess.run(
                [sys.executable, "-B", str(plugin / "goto-hooks.py"), action,
                 "--socket", self.sock, "--server-pid", pid],
                cwd="/", env=self.env, capture_output=True, text=True,
            )
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertIn("on this server", result.stdout)
            self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout, before)
            self.assertIn("[user]", self.tmux("show-hooks", "-g", "pane-bell").stdout)
            local = self.tmux("show-hooks", "-p", "-t", pane, "pane-exited").stdout
            self.assertIn("user-pane", local)
            if action == "remove":
                self._assert_hooks_not_installed()
                self.assertNotIn("[tmux-goto]", local)
            else:
                self._assert_installed_hooks_once()
                self.assertEqual(local.count("[tmux-goto]"), 1)

    def test_hook_script_rejects_a_different_server_pid_without_mutation(self):
        run_server_command("install")
        before = self.tmux("show-options", "-s").stdout
        hook = self.tmux("show-hooks", "-g", "pane-bell").stdout
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "goto-hooks.py"), "remove",
             "--socket", self.sock, "--server-pid", "0"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.tmux("show-options", "-s").stdout, before)
        self.assertEqual(self.tmux("show-hooks", "-g", "pane-bell").stdout, hook)

    def test_menu_removes_reinstalls_and_keeps_the_binding_and_picker(self):
        run_server_command("install")
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        initial = self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "m")
        self._wait_capture(modal, "Goto Hooks (this server)")
        self.tmux("send-keys", "-t", modal, "r")
        self._wait_capture(modal, "Goto hooks removed on this server.")
        self._assert_hooks_not_installed()
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self.tmux("send-keys", "-t", modal, "Escape")
        returned = self._wait_capture(modal, "j/k: row")
        self.assertEqual(initial, returned)
        self.tmux("send-keys", "-t", modal, "m", "i")
        self._wait_capture(modal, "Goto hooks installed on this server.")
        self._assert_installed_hooks_once()
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "Enter")
        self._wait_until(lambda: modal not in self._pane_ids())
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "m", "r")
        self._wait_capture(modal, "Goto hooks removed on this server.")
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "Enter")
        self._wait_until(lambda: modal not in self._pane_ids())
        self.assertEqual(self.tmux("list-clients", "-F", "#{pane_in_mode}").stdout.strip(), "0")


if __name__ == "__main__":
    unittest.main()
