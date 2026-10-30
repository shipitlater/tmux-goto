"""Read pane metadata from an isolated tmux server.

The server uses a dedicated socket in a temporary directory and starts with
`-f /dev/null`. Every tmux command passes `-S`. `TMUX` and `TMUX_PANE` are
removed, and `TMUX_TMPDIR` points at the temporary directory, so a missing
`-S` cannot fall back to the live server. Cleanup is `kill-server` with that
same `-S` socket.

Expected names come from `show-options -w` / `-p` and from plain `list-panes`
formats. `#{@window_name}` and `#{@pane_name}` are checked only to prove a
parent value exists and was not copied into the local fields.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.tmux import load_pane_records
from tmux_goto.tree import build_tree_nodes, filter_tree_nodes


_STRUCT_NAMES = (
    "session_id",
    "session_name",
    "session_windows",
    "window_id",
    "window_index",
    "window_name",
    "window_active",
    "pane_id",
    "pane_index",
    "pane_title",
    "pane_current_command",
    "pane_current_path",
    "pane_active",
    "pane_modal_flag",
    "window_modal_pane",
    "pane_zoomed_flag",
    "pane_synchronized",
)
_INT_FIELDS = {
    "session_windows",
    "window_index",
    "window_active",
    "pane_index",
    "pane_active",
    "pane_modal_flag",
    "pane_zoomed_flag",
    "pane_synchronized",
}
_STRUCT_FORMAT = "\x1f".join(f"#{{{name}}}" for name in _STRUCT_NAMES)
_ENV_KEYS = ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")


class IsolatedMetadataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-test-")
        self.sock = str(Path(self.tmp.name) / "tmux.sock")
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmp.name
        self.env = os.environ.copy()
        self.addCleanup(self._cleanup)

    def test_local_names_for_sessions_and_linked_window(self):
        self.tmux(
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "alpha",
            "-c",
            self.tmp.name,
            "--",
            "sleep",
            "300",
        )
        self.tmux(
            "new-window",
            "-d",
            "-t",
            "alpha:",
            "-n",
            "notes",
            "-c",
            self.tmp.name,
            "--",
            "sleep",
            "300",
        )
        self.tmux(
            "split-window",
            "-d",
            "-t",
            "alpha:notes",
            "-c",
            self.tmp.name,
            "--",
            "sleep",
            "300",
        )
        self.tmux(
            "new-session",
            "-d",
            "-s",
            "zeta",
            "-c",
            self.tmp.name,
            "--",
            "sleep",
            "300",
        )

        alpha_window = self._format("alpha:0", "#{window_id}")
        notes_window = self._format("alpha:notes", "#{window_id}")
        zeta_window = self._format("zeta:0", "#{window_id}")
        alpha_pane = self._format("alpha:0", "#{pane_id}")
        notes_panes = self.tmux("list-panes", "-t", notes_window, "-F", "#{pane_id}").stdout.split()
        self.assertEqual(len(notes_panes), 2)
        self.tmux("link-window", "-s", notes_window, "-t", "zeta:")

        self.tmux("set-option", "-g", "@window_name", "GLOBAL_SESSION_WINDOW")
        self.tmux("set-option", "-g", "@pane_name", "GLOBAL_SESSION_PANE")
        self.tmux("set-option", "-wg", "@window_name", "GLOBAL_WINDOW_PARENT")
        self.tmux("set-option", "-wg", "@pane_name", "GLOBAL_PANE_PARENT")
        self.tmux("set-option", "-w", "-t", alpha_window, "@window_name", "   ")
        self.tmux("set-option", "-w", "-t", notes_window, "@window_name", "linked local")
        self.tmux("set-option", "-p", "-t", notes_panes[0], "@pane_name", "pane local")
        self.tmux("set-option", "-p", "-t", notes_panes[1], "@pane_name", "")

        listed_windows = set(
            self.tmux("list-panes", "-a", "-F", "#{session_name}\t#{window_id}").stdout.splitlines()
        )
        self.assertIn(f"alpha\t{notes_window}", listed_windows)
        self.assertIn(f"zeta\t{notes_window}", listed_windows)
        self.assertEqual(
            self.tmux("show-options", "-gv", "@window_name").stdout.strip(),
            "GLOBAL_SESSION_WINDOW",
        )
        self.assertEqual(
            self.tmux("show-options", "-wgv", "@window_name").stdout.strip(),
            "GLOBAL_WINDOW_PARENT",
        )
        self.assertEqual(
            self.tmux("show-options", "-wgv", "@pane_name").stdout.strip(),
            "GLOBAL_PANE_PARENT",
        )

        for value in (None, ""):
            if value is not None:
                self.tmux("set-option", "-g", "@goto-window-name-option", value)
                self.tmux("set-option", "-g", "@goto-pane-name-option", value)
            disabled = load_pane_records(self.sock, "", "", "", "")
            self.assertTrue(all(record.window_custom_name == "" for record in disabled))
            self.assertTrue(all(record.pane_custom_name == "" for record in disabled))
            nodes = build_tree_nodes(disabled)
            raw_map = {record.pane_id: record for record in disabled}
            self.assertEqual(filter_tree_nodes(nodes, raw_map, "linked local"), [])
            self.assertEqual(filter_tree_nodes(nodes, raw_map, "pane local"), [])
        self.assertEqual(self._local_option("-wv", notes_window, "@window_name"), "linked local")
        self.assertEqual(self._local_option("-pv", notes_panes[0], "@pane_name"), "pane local")
        self.tmux("set-option", "-g", "@goto-window-name-option", "@window_name")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "@pane_name")
        records = load_pane_records(self.sock, "", "", "", "")
        listed_sessions = set(self.tmux("list-sessions", "-F", "#{session_name}").stdout.split())
        self.assertEqual(listed_sessions, {"alpha", "zeta"})
        self.assertEqual({record.session_name for record in records}, listed_sessions)

        linked = [record for record in records if record.window_id == notes_window]
        self.assertEqual({record.session_name for record in linked}, {"alpha", "zeta"})
        self.assertTrue(all(record.window_custom_name == "linked local" for record in linked))
        self.assertEqual(
            sorted(record.pane_id for record in linked),
            sorted(notes_panes + notes_panes),
        )

        spaced = [record for record in records if record.window_id == alpha_window]
        self.assertTrue(spaced)
        self.assertTrue(all(record.window_custom_name == "   " for record in spaced))

        unset_window = [record for record in records if record.window_id == zeta_window]
        self.assertTrue(unset_window)
        self.assertTrue(all(record.window_custom_name == "" for record in unset_window))
        self.assertEqual(self._format(zeta_window, "#{@window_name}"), "GLOBAL_WINDOW_PARENT")

        by_pane = {(record.session_name, record.pane_id): record for record in records}
        for session_name in ("alpha", "zeta"):
            self.assertEqual(by_pane[(session_name, notes_panes[0])].pane_custom_name, "pane local")
            self.assertEqual(by_pane[(session_name, notes_panes[1])].pane_custom_name, "")
        self.assertEqual(by_pane[("alpha", alpha_pane)].pane_custom_name, "")
        self.assertEqual(self._format(alpha_pane, "#{@pane_name}"), "GLOBAL_PANE_PARENT")
        self.assertEqual(self._local_option("-pv", notes_panes[1], "@pane_name"), "")

        for record in records:
            self.assertNotIn("GLOBAL_", record.window_custom_name)
            self.assertNotIn("GLOBAL_", record.pane_custom_name)

        listed = self.tmux("list-panes", "-a", "-F", _STRUCT_FORMAT).stdout.splitlines()
        self.assertEqual(len(listed), len(records))
        for line, record in zip(listed, records):
            parts = line.split("\x1f")
            self.assertEqual(len(parts), len(_STRUCT_NAMES), line)
            expected = dict(zip(_STRUCT_NAMES, parts))
            for name in _INT_FIELDS:
                expected[name] = int(expected[name])
            expected["window_custom_name"] = self._local_option(
                "-wv", expected["window_id"], "@window_name"
            )
            expected["pane_custom_name"] = self._local_option(
                "-pv", expected["pane_id"], "@pane_name"
            )
            self.assertEqual(dataclasses.asdict(record), expected)

    def _format(self, target, fmt):
        return self.tmux("display-message", "-p", "-t", target, fmt).stdout.strip()

    def _local_option(self, scope, target, name):
        result = self.tmux("show-options", scope, "-t", target, name, check=False)
        if result.returncode != 0:
            self.assertEqual(result.stdout, "")
            return ""
        self.assertTrue(result.stdout.endswith("\n"), repr(result.stdout))
        return result.stdout[:-1]

    def tmux(self, *args, check=True):
        command = ["tmux", "-S", self.sock, *args]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        if check and result.returncode != 0:
            self.fail(f"{command}\nstdout={result.stdout!r}\nstderr={result.stderr!r}")
        return result

    def _cleanup(self):
        try:
            subprocess.run(
                ["tmux", "-S", self.sock, "kill-server"],
                capture_output=True,
                env=self.env,
                check=False,
            )
        finally:
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self.tmp.cleanup()
            self.tmp = None


if __name__ == "__main__":
    unittest.main()
