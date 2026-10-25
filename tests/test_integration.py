"""Glacier compatibility against committed source and an owned tmux server."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import unittest
from pathlib import Path

from test_install import ROOT, ServerCase, copy_external_source, isolated_tmux_wrapper
from tmux_goto.bell import read_pending_bells


GLACIER_COMMIT = "82270d180477f90f9912f7a1b624040a64a8fdca"


@unittest.skipUnless(os.environ.get("TMUX_GOTO_GLACIER_SOURCE"), "set TMUX_GOTO_GLACIER_SOURCE to a Glacier checkout")
class GlacierIntegrationTest(ServerCase):
    def test_freeze_thaw_preserves_names_and_only_live_server_bells(self):
        base = Path(self.tmp.name)
        glacier = base / "glacier"
        commit = copy_external_source(glacier, "TMUX_GOTO_GLACIER_SOURCE", "")
        self.assertEqual(commit, GLACIER_COMMIT, "use the reviewed Glacier baseline")
        print(f"Glacier commit {commit}", file=sys.stderr)
        home = base / "home"
        home.mkdir()
        (home / ".tmux.conf").write_text("")
        wrapper = isolated_tmux_wrapper(base / "bin", self.sock)
        self.env.update(
            HOME=str(home), XDG_CONFIG_HOME=str(home / "config"),
            XDG_DATA_HOME=str(home / "data"), XDG_CACHE_HOME=str(home / "cache"),
            TMPDIR=str(base), PATH=str(wrapper) + os.pathsep + self.env["PATH"],
        )
        self.snapshots = base / "snapshots"
        self._prepare_server()
        self._run(glacier / "glacier.tmux")
        self._run(ROOT / "goto.tmux")
        self._run(ROOT / "goto.tmux")
        self._assert_installed_hooks_once()
        self.assertEqual(self.tmux("show-hooks", "-g", "session-created").stdout, "session-created\n")
        self.tmux("respawn-pane", "-k", "-t", "alpha:0", "/bin/sh")
        living = self._format("alpha:0", "#{pane_id}")
        doomed = self.tmux(
            "split-window", "-d", "-t", living, "-P", "-F", "#{pane_id}", "--", "/bin/sh",
        ).stdout.strip()
        window_name = "Project ' \" $HOME #{pid} $(touch injected)"
        pane_names = {living: "Live pane", doomed: "Restored pane"}
        self.tmux("set-option", "-w", "-t", living, "@window_name", window_name)
        for pane, name in pane_names.items():
            self.tmux("set-option", "-p", "-t", pane, "@pane_name", name)
            self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
        self._wait_until(lambda: read_pending_bells(self.sock) == {living, doomed})
        runtime = self.tmux("show-options", "-s").stdout
        self.assertIn("@goto-runtime-", runtime)
        self._run(glacier / "scripts" / "freeze.sh", "quiet")
        snapshot = (self.snapshots / "last").read_text()
        options = self._decode_options(snapshot)
        self.assertEqual(
            sorted((scope, name, value) for scope, name, value in options),
            sorted([("window", "@window_name", window_name), *[("pane", "@pane_name", name) for name in pane_names.values()]]),
        )
        for _scope, name, _value in options:
            self.assertFalse(name.startswith(("@goto-bell-", "@goto-runtime-")), name)
        self.assertNotIn("@goto-bell-", snapshot)
        self.assertNotIn("@goto-runtime-", snapshot)
        self.assertEqual(self.tmux("show-options", "-s").stdout, runtime)

        self.tmux("kill-pane", "-t", doomed)
        self.tmux("set-option", "-w", "-t", living, "@window_name", "changed")
        self.tmux("set-option", "-p", "-t", living, "@pane_name", "changed")
        self._run(glacier / "scripts" / "thaw.sh")
        restored = self._format("alpha:0.1", "#{pane_id}")
        self.assertNotEqual(restored, doomed)
        self.assertIn(living, self._pane_ids())
        self.assertEqual(self._format(living, "#{@pane_name}"), "Live pane")
        self.assertEqual(self._format(restored, "#{@pane_name}"), "Restored pane")
        self.assertEqual(self._format(living, "#{@window_name}"), window_name)
        self.assertIn(living, read_pending_bells(self.sock))
        self.assertNotIn(restored, read_pending_bells(self.sock))
        self._run(ROOT / "goto.tmux")
        self.assertEqual(read_pending_bells(self.sock), {living})

        # The snapshot can restore names after restart, but no transient state.
        self.tmux("kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.env["TMUX"] = self._server_tmux_env()
        self._prepare_server()
        self.assertFalse(read_pending_bells(self.sock))
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
        self._run(glacier / "glacier.tmux")
        self._run(glacier / "scripts" / "thaw.sh")
        self.assertEqual(self._format("alpha:0.0", "#{@pane_name}"), "Live pane")
        self.assertEqual(self._format("alpha:0.1", "#{@pane_name}"), "Restored pane")
        self.assertEqual(self._format("alpha:0", "#{@window_name}"), window_name)
        self.assertFalse(read_pending_bells(self.sock))
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
        self._run(ROOT / "goto.tmux")
        self._assert_installed_hooks_once()
        self.assertFalse(read_pending_bells(self.sock))
        self.assertFalse((base / "injected").exists())

    def _prepare_server(self):
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR", "PATH"):
            self.tmux("set-environment", "-g", name, self.env[name])
        self.tmux("set-option", "-g", "default-shell", "/bin/sh")
        self.tmux("set-option", "-g", "default-command", "exec /bin/sh")
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        self.tmux("set-option", "-g", "@frost-dir", str(self.snapshots))
        self.tmux("set-option", "-g", "@frost-auto-save-interval", "0")
        self.tmux("set-option", "-g", "@frost-auto-restore", "off")

    def _run(self, path, *args):
        result = subprocess.run([str(path), *args], capture_output=True, text=True, env=self.env, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def _decode_options(self, snapshot):
        options = []
        for line in snapshot.splitlines():
            fields = line.split("\t")
            if fields[0] not in ("pane_user_option", "window_user_option"):
                continue
            name, value = (base64.b64decode(field.removeprefix("b64:"), validate=True).decode() for field in fields[-2:])
            options.append((fields[0].partition("_")[0], name, value))
        return options


if __name__ == "__main__":
    unittest.main()
