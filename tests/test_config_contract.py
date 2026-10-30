"""Option grammar, socket parsing, and modal geometry without a tmux server."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.config import (
    BUNDLED_SOUND,
    ConfigError,
    interpret_sound,
    interpret_sound_file,
    load_name_settings,
    name_token,
)
from tmux_goto.cli import run_server_command
from tmux_goto.launcher import modal_geometry, open_shell_command
from tmux_goto.tmux import TmuxError, socket_from_environ
from tmux_goto.tmux import list_panes_format


class ConfigContractTest(unittest.TestCase):
    def test_custom_names_require_explicit_option_keys(self):
        for raw in (None, ""):
            with self.subTest(raw=raw), patch(
                "tmux_goto.config.read_global_user_option", return_value=raw
            ):
                names = load_name_settings("socket")
                self.assertEqual((names.window_option, names.pane_option), ("", ""))
        with patch("tmux_goto.config.read_global_user_option", side_effect=["@label", "@task"]):
            names = load_name_settings("socket")
            self.assertEqual((names.window_option, names.pane_option), ("@label", "@task"))

    def test_socket_keeps_commas_spaces_and_quotes(self):
        socket = '/tmp/socket, dir/srv "1".sock'
        self.assertEqual(socket_from_environ(f"{socket},423,0"), socket)
        self.assertEqual(socket_from_environ("/tmp/my,socket,9,1"), "/tmp/my,socket")

    def test_socket_rejects_missing_tmux_value(self):
        with self.assertRaises(TmuxError) as caught:
            socket_from_environ("")
        self.assertIn("TMUX is not set", str(caught.exception))
        for value in ("nosep", "/tmp/sock,1", ",1,0", "/tmp/sock,,0", "/tmp/sock,1,"):
            with self.assertRaises(TmuxError):
                socket_from_environ(value)

    def test_missing_tmux_env_does_not_call_tmux(self):
        saved = os.environ.get("TMUX"), os.environ.get("PATH")
        os.environ.pop("TMUX", None)
        os.environ["PATH"] = str(ROOT / "tests")
        try:
            with self.assertRaises(TmuxError) as caught:
                run_server_command("install")
        finally:
            self._restore("TMUX", saved[0])
            self._restore("PATH", saved[1])
        self.assertIn("TMUX is not set", str(caught.exception))

    def test_every_lifecycle_command_rejects_invalid_pid_before_calling_tmux(self):
        saved = os.environ.get("TMUX"), os.environ.get("PATH")
        os.environ["TMUX"] = "/unused-owned-socket,invalid,0"
        os.environ["PATH"] = str(ROOT / "tests")
        try:
            for command in ("install", "finish-install", "open"):
                with self.subTest(command=command), self.assertRaisesRegex(TmuxError, "server PID"):
                    run_server_command(command)
        finally:
            self._restore("TMUX", saved[0])
            self._restore("PATH", saved[1])

    def test_geometry_uses_120_only_above_150(self):
        self.assertEqual(modal_geometry(151, 40)[:2], (120, 26))
        self.assertEqual(modal_geometry(150, 40)[0], 120)
        self.assertEqual(modal_geometry(149, 40)[0], 119)
        self.assertEqual(modal_geometry(200, 40), (120, 26, 40, 7))
        self.assertEqual(modal_geometry(100, 40), (80, 26, 10, 7))

    def test_open_command_quotes_spaces_and_quotes(self):
        entry = '/tmp/plugin "dir"/it\'s/tmux-goto.py'
        command = open_shell_command("/usr/bin/python3", entry)
        self.assertEqual(
            shlex.split(command),
            ["/usr/bin/python3", "-B", entry, "open"],
        )

    def test_name_grammar(self):
        for value in ("@window_name", "@pane_name", "@A", "@_", "@a-b_1", "@1abc"):
            self.assertEqual(name_token("@goto-window-name-option", value), value)
        self.assertEqual(name_token("@goto-window-name-option", ""), "")
        for value in ("window_name", "@", "@a.b", "@a b", "#{session_name}", "@a,b"):
            with self.assertRaises(ConfigError):
                name_token("@goto-window-name-option", value)

    def test_disabled_names_are_absent_from_the_format(self):
        disabled = list_panes_format("", "")
        self.assertNotIn("O/w", disabled)
        self.assertNotIn("O/p", disabled)
        self.assertNotIn("E:", disabled)
        enabled = list_panes_format("@window_name", "@pane_name")
        self.assertIn(
            "#{O/w:#{?#{==:#{option_name},@window_name},#{q/s:option_value},}}",
            enabled,
        )
        self.assertIn(
            "#{O/p:#{?#{==:#{option_name},@pane_name},#{q/s:option_value},}}",
            enabled,
        )
        self.assertNotIn("E:", enabled)
        with self.assertRaises(ConfigError):
            list_panes_format("#{foo}", "@pane_name")

    def test_audio_values_do_not_use_empty_as_the_default_flag(self):
        self.assertTrue(interpret_sound(None))
        self.assertFalse(interpret_sound("off"))
        self.assertTrue(interpret_sound("on"))
        with self.assertRaises(ConfigError):
            interpret_sound("")
        with self.assertRaises(ConfigError):
            interpret_sound("maybe")

    def test_audio_paths(self):
        bundled = Path("/plugin/sounds/bell.wav")
        self.assertEqual(interpret_sound_file(None, bundled), str(bundled))
        self.assertEqual(interpret_sound_file("", bundled), str(bundled))
        self.assertEqual(interpret_sound_file("/tmp/a b \"c\".wav", bundled), '/tmp/a b "c".wav')
        home_file = interpret_sound_file("~/bell sounds.wav", bundled)
        self.assertEqual(home_file, str(Path.home() / "bell sounds.wav"))
        self.assertEqual(interpret_sound_file("~", bundled), str(Path.home()))
        with self.assertRaises(ConfigError):
            interpret_sound_file("~other/bell.wav", bundled)
        with self.assertRaises(ConfigError):
            interpret_sound_file("sounds/bell.wav", bundled)
        with self.assertRaises(ConfigError):
            interpret_sound_file("$HOME/bell.wav", bundled)
        self.assertTrue(str(BUNDLED_SOUND).endswith("/sounds/bell.wav"))

    def test_goto_tmux_rejects_extra_arguments_without_tmux(self):
        saved = os.environ.get("TMUX")
        os.environ.pop("TMUX", None)
        try:
            result = subprocess.run(
                [str(ROOT / "goto.tmux"), "install", "extra"],
                capture_output=True,
                text=True,
            )
        finally:
            self._restore("TMUX", saved)
        self.assertEqual(result.returncode, 0)
        self.assertIn("unsupported arguments", result.stderr)
        self.assertNotIn("TMUX is not set", result.stderr)

    def _restore(self, name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
