"""Picker install, reload, name options, and an isolated TPM loader.

Every server uses a temporary socket and starts with ``-f /dev/null``.
Commands pass ``-S``, including ``kill-server``. ``TMUX`` in this process is
replaced with the test server and restored afterwards.
"""

from __future__ import annotations

import fcntl
import os
import pty
import shlex
import shutil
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

from tmux_goto.config import ConfigError, load_name_settings, load_playback_audio
from tmux_goto.bell import (
    BEGIN_HOOK_NAME, BEGIN_OWNER_OPTION,
    END_HOOK_NAME, END_OWNER_OPTION, bell_pane_ids, cleanup_orphan_bells,
    read_pending_bells,
)
from tmux_goto.install import (
    InstallError,
    run_lifecycle,
    collect_hook_targets,
    ensure_picker_close_hook,
    merge_hook_targets,
    modal_geometry,
    socket_from_environ,
)
from tmux_goto.tmux import MISSING_TARGET_MESSAGE, _tmux_quote, guard_worker_server, load_pane_records, run_tmux
from tmux_goto.tree import build_tree_nodes, filter_tree_nodes


REAL_TMUX = shutil.which("tmux")
_ENV_KEYS = ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")


def copy_plugin(dest: Path) -> None:
    dest.mkdir(parents=True)
    shutil.copy2(ROOT / "goto.tmux", dest / "goto.tmux")
    shutil.copy2(ROOT / "tmux-goto.py", dest / "tmux-goto.py")
    shutil.copytree(
        ROOT / "tmux_goto",
        dest / "tmux_goto",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(ROOT / "sounds", dest / "sounds")
    os.chmod(dest / "goto.tmux", 0o755)


def copy_external_source(dest: Path, variable: str, url: str) -> str:
    """Use an explicit checkout's committed tree, or fetch the upstream source."""
    source = os.environ.get(variable)
    if not source:
        subprocess.run(["git", "clone", "--depth", "1", url, str(dest)], check=True, capture_output=True)
        source = str(dest)
    commit = subprocess.run(
        ["git", "-C", source, "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    if os.environ.get(variable):
        dest.mkdir(parents=True)
        archive = dest.parent / (dest.name + ".tar")
        with archive.open("wb") as output:
            subprocess.run(["git", "-C", source, "archive", commit], stdout=output, check=True)
        subprocess.run(["tar", "-xf", str(archive), "-C", str(dest)], check=True)
        archive.unlink()
    return commit


def isolated_tmux_wrapper(directory: Path, socket_path: str) -> Path:
    """Force external scripts and their children onto the owned socket."""
    directory.mkdir()
    wrapper = directory / "tmux"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "index = 0\n"
        "while index < len(args) and args[index].startswith('-'):\n"
        "    option = args[index]\n"
        "    if option == '-S':\n"
        f"        if args[index + 1] != {socket_path!r}: sys.exit('foreign test socket rejected')\n"
        "        del args[index:index + 2]\n"
        "        continue\n"
        "    if option == '-f':\n"
        "        if args[index + 1] != '/dev/null': sys.exit('external config override rejected')\n"
        "        index += 2\n"
        "        continue\n"
        "    if option == '-L': sys.exit('external server override rejected')\n"
        "    index += 1\n"
        "os.environ.pop('TMUX', None)\n"
        "os.environ.pop('TMUX_PANE', None)\n"
        f"os.execv({REAL_TMUX!r}, [{REAL_TMUX!r}, '-S', {socket_path!r}, *args])\n"
    )
    wrapper.chmod(0o755)
    return directory


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-test-")
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmp.name
        self.env = os.environ.copy()
        for name in ("ENV", "BASH_ENV", "ZDOTDIR"):
            self.env.pop(name, None)
        self.env["TERM"] = "xterm-256color"
        self.sock = self._socket_path()
        self.master = None
        self.client = None
        self.addCleanup(self._cleanup)
        self.tmux(
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "alpha",
            "-x",
            "200",
            "-y",
            "40",
            "--",
            "sleep",
            "600",
        )
        os.environ["TMUX"] = self._server_tmux_env()
        self.env["TMUX"] = os.environ["TMUX"]
        # Integration fixtures never use a real audio device.
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        self.assertEqual(socket_from_environ(os.environ["TMUX"]), self.sock)

    def _socket_path(self):
        return str(Path(self.tmp.name) / "tmux.sock")


    def _assert_modal_box(self, modal, window_width, window_height):
        expected = modal_geometry(window_width, window_height)
        fields = self.tmux(
            "display-message",
            "-p",
            "-t",
            modal,
            "#{pane_modal_flag} #{pane_width} #{pane_height} #{pane_left} #{pane_top}",
        ).stdout.split()
        self.assertEqual(fields[0], "1")
        pane_width, pane_height, pane_left, pane_top = (int(value) for value in fields[1:])
        self.assertEqual(
            (pane_width + 2, pane_height + 2, pane_left - 1, pane_top - 1),
            expected,
        )

    def _attach(self, cols, rows):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.master = master
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.client = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", "alpha"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)
        self._wait_until(
            lambda: self.tmux("list-clients", "-F", "#{client_tty}", check=False).stdout.strip() != ""
        )

    def _resize_client(self, rows, cols):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.kill(self.client.pid, signal.SIGWINCH)
        tty = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        self.tmux("refresh-client", "-S", "-t", tty)

    def _window_size(self):
        width, height = self.tmux("display-message", "-p", "#{window_width} #{window_height}").stdout.split()
        return int(width), int(height)

    def _wait_modal(self):
        found = {}

        def ready():
            rows = self.tmux(
                "list-panes",
                "-a",
                "-F",
                "#{pane_id}\t#{pane_modal_flag}",
                check=False,
            ).stdout.splitlines()
            modals = [line.split("\t")[0] for line in rows if line.endswith("\t1")]
            if len(modals) == 1:
                found["id"] = modals[0]
                return True
            return False

        self._wait_until(ready, timeout=5)
        return found["id"]

    def _wait_capture(self, pane_id, text):
        found = {}

        def ready():
            result = self.tmux("capture-pane", "-p", "-t", pane_id, check=False)
            found["text"] = result.stdout
            return text in result.stdout

        self._wait_until(ready, message=lambda: found.get("text", ""))
        return found["text"]

    def _send_literal(self, pane_id, text):
        self.tmux("send-keys", "-t", pane_id, "-l", text)

    def _pane_ids(self):
        result = self.tmux("list-panes", "-a", "-F", "#{pane_id}", check=False)
        return set(result.stdout.split())

    def _server_tmux_env(self):
        marker = Path(self.tmp.name) / "tmux-env.txt"
        self.tmux("run-shell", f"printf %s \"$TMUX\" > {shlex.quote(str(marker))}")
        self._wait_until(lambda: marker.is_file() and marker.stat().st_size > 0)
        return marker.read_text()

    def _format(self, target, fmt):
        return self.tmux("display-message", "-p", "-t", target, fmt).stdout.strip()

    def _assert_plugin_hook_once(self, *args):
        text = self.tmux("show-hooks", *args).stdout
        self.assertEqual(text.count("[tmux-goto]"), 1, text)

    def _assert_installed_hooks_once(self):
        for hook in ("pane-bell", "pane-exited", "window-pane-changed"):
            self._assert_plugin_hook_once("-gw", hook)
        for hook in ("session-window-changed", "client-session-changed", "client-attached", "after-set-hook"):
            self._assert_plugin_hook_once("-g", hook)

    def _assert_hooks_not_installed(self):
        self.assertEqual(self.tmux("show-hooks", "-gw", "pane-bell").stdout, "pane-bell\n")
        self.assertEqual(
            self.tmux("show-hooks", "-g", "client-attached").stdout,
            "client-attached\n",
        )
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-hook-g-pane-bell").stdout, "")

    def _wait_until(self, predicate, timeout=5, message=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._drain()
            if predicate():
                return
            time.sleep(0.05)
        detail = message() if message else ""
        self.fail(f"timed out waiting for isolated tmux state\n{detail}")

    def _read_client(self, timeout=1):
        deadline = time.monotonic() + timeout
        chunks = []
        while time.monotonic() < deadline:
            try:
                chunks.append(os.read(self.master, 65536))
            except BlockingIOError:
                if b"tmux-goto:" in b"".join(chunks):
                    break
                time.sleep(0.05)
        return b"".join(chunks).decode("utf-8", "replace")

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
        if getattr(self, "sock", None):
            subprocess.run(
                ["tmux", "-S", self.sock, "kill-server"],
                capture_output=True,
                env=getattr(self, "env", os.environ),
                check=False,
            )
        client = getattr(self, "client", None)
        if client is not None and client.poll() is None:
            client.kill()
            client.wait(timeout=2)
        master = getattr(self, "master", None)
        if master is not None:
            os.close(master)
            self.master = None
        if getattr(self, "tmp", None) is not None:
            self.tmp.cleanup()
            self.tmp = None
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value



class LifecycleIdentityTest(ServerCase):
    def test_installer_rechecks_identity_at_first_mutation_after_restart(self):
        self._assert_old_lifecycle_stops("install", crash=False)

    def test_all_lifecycle_commands_recheck_identity_after_restart_or_crash(self):
        for command in ("install", "finish-install", "open", "uninstall"):
            for crash in (False, True):
                if command == "install" and not crash:
                    continue
                with self.subTest(command=command, crash=crash):
                    self._assert_old_lifecycle_stops(command, crash=crash)

    def _assert_old_lifecycle_stops(self, command, *, crash):
        # Set up ownership before uninstall, and keep the original TMUX value
        # in the delayed process even when the socket and pane IDs are reused.
        self.env["TMUX"] = self._server_tmux_env()
        if command == "uninstall":
            installed = subprocess.run([str(ROOT / "goto.tmux")], capture_output=True, text=True, env=self.env)
            self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        old_pid = int(self.tmux("display-message", "-p", "#{pid}").stdout.strip())
        case = Path(self.tmp.name) / f"{command}-{crash}"
        case.mkdir()
        ready, release = case / "ready", case / "release"
        pause_token = {"install": "@goto-feature-probe", "finish-install": "@goto-feature-probe", "open": "new-pane", "uninstall": "set-hook"}[command]
        wrapper = case / "tmux"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys, time\n"
            f"assert sys.argv[1:3] == ['-S', {self.sock!r}]\n"
            f"if any({pause_token!r} in arg for arg in sys.argv[3:]):\n"
            f"    pathlib.Path({str(ready)!r}).touch()\n"
            f"    while not pathlib.Path({str(release)!r}).exists(): time.sleep(0.01)\n"
            f"os.execv({REAL_TMUX!r}, [{REAL_TMUX!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o755)
        env = self.env.copy()
        env["PATH"] = str(case) + os.pathsep + env["PATH"]
        argv = [str(ROOT / "goto.tmux")]
        if command == "uninstall":
            argv.append(command)
        elif command != "install":
            argv = [sys.executable, "-B", str(ROOT / "tmux-goto.py"), command]
        worker = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)

        def stop_worker():
            if worker.poll() is None:
                os.killpg(worker.pid, signal.SIGKILL)
            worker.communicate(timeout=2)

        self.addCleanup(stop_worker)
        self.addCleanup(release.touch)
        self._wait_until(ready.exists)
        if crash:
            self.assertEqual(int(self.tmux("display-message", "-p", "#{pid}").stdout.strip()), old_pid)
            os.kill(old_pid, signal.SIGKILL)

            def exited():
                state = subprocess.run(["ps", "-p", str(old_pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
                return not state or state.startswith("Z")

            self._wait_until(exited)
        else:
            self.tmux("kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.assertNotEqual(int(self.tmux("display-message", "-p", "#{pid}").stdout.strip()), old_pid)
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{session_id} #{window_id} #{pane_id}").stdout, "$0 @0 %0\n")
        if command == "uninstall":
            new_env = self.env.copy()
            new_env["TMUX"] = self._server_tmux_env()
            installed = subprocess.run([str(ROOT / "goto.tmux")], capture_output=True, text=True, env=new_env)
            self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        self.tmux("set-option", "-s", "@goto-runtime-return-%99", "1")
        snapshot_commands = (
            ("list-keys", "-T", "prefix"), ("show-options", "-s"),
            ("show-hooks", "-g"), ("show-hooks", "-gw"),
            ("show-options", "-w"), ("list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}"),
        )
        before = [self.tmux(*args).stdout for args in snapshot_commands]
        release.touch()
        stdout, stderr = worker.communicate(timeout=5)
        self.assertEqual(stdout, "")
        self.assertEqual(worker.returncode, 1 if command == "open" else 0, stderr)
        self.assertEqual([self.tmux(*args).stdout for args in snapshot_commands], before)


class InstallServerTest(ServerCase):
    def test_entrypoint_lifecycle_keeps_user_state_and_picker_working(self):
        def entry(*args, error=None):
            result = subprocess.run(
                [str(ROOT / "goto.tmux"), *args], capture_output=True, text=True, env=self.env,
            )
            self.assertEqual(result.returncode, 0)
            if error is None:
                self.assertEqual(result.stderr, "")
            else:
                self.assertIn(error, result.stderr)

        pane = self.tmux(
            "new-window", "-d", "-t", "alpha:", "-n", "integration-target", "-P", "-F", "#{pane_id}", "--", "sh",
        ).stdout.strip()
        self.tmux("set-option", "-w", "-t", pane, "@window_name", "Named window")
        self.tmux("set-option", "-p", "-t", pane, "@pane_name", "Unique integration pane")
        self.tmux("set-option", "-g", "@goto-key", "g")
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        native = {name: self.tmux("show-options", "-gv", name).stdout for name in ("monitor-bell", "bell-action", "visual-bell")}
        self.tmux("set-hook", "-w", "-t", pane, "pane-bell[user]", "set-option -s @integration-user-hook kept")
        entry()
        entry()
        self._assert_installed_hooks_once()
        self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane in read_pending_bells(self.sock))
        self.assertEqual(self.tmux("show-options", "-sqv", "@integration-user-hook").stdout, "kept\n")
        self._attach(120, 40)
        os.write(self.master, b"\x02g")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())
        self.assertIn(pane, read_pending_bells(self.sock))
        self.tmux("bind-key", "-T", "prefix", "g", "display-message", "user-binding")
        self.tmux("set-option", "-g", "@goto-key", "h")
        entry()
        self.assertIn("user-binding", self.tmux("list-keys", "-T", "prefix", "g").stdout)
        os.write(self.master, b"\x02h")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "/")
        self._send_literal(modal, "Unique integration pane")
        self._wait_capture(modal, "Bell: pending")
        self.tmux("send-keys", "-t", modal, "Enter")
        self._wait_until(lambda: modal not in self._pane_ids() and pane not in read_pending_bells(self.sock))
        self.assertEqual(self.tmux("list-clients", "-F", "#{pane_id}").stdout.strip(), pane)
        entry("uninstall")
        self.assertIn("user-binding", self.tmux("list-keys", "-T", "prefix", "g").stdout)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "h", check=False).stdout)
        self.assertIn("[user]", self.tmux("show-hooks", "-w", "-t", pane, "pane-bell").stdout)
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
        self.tmux("set-hook", "-g", "pane-bell[tmux-goto]", "display-message foreign-hook")
        keys = self.tmux("list-keys", "-T", "prefix").stdout
        entry(error="already in use")
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout, keys)
        for name, value in native.items():
            self.assertEqual(self.tmux("show-options", "-gv", name).stdout, value)
        self.assertEqual(self._format(pane, "#{@window_name}"), "Named window")
        self.assertEqual(self._format(pane, "#{@pane_name}"), "Unique integration pane")

    def test_worker_guard_preserves_queues_output_and_resets_after_exceptions(self):
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        literal = "' \" \\ $HOME #{pid} ;"
        with guard_worker_server(self.sock, pid):
            result = run_tmux(self.sock, [
                "set-option", "-s", "@guard-first", literal,
                ";", "set-option", "-s", "@guard-second", "kept",
            ])
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
            # Query output identical to the internal prefix remains query data.
            output = run_tmux(self.sock, ["display-message", "-p", "tmux-goto: worker server accepted"])
            self.assertEqual(output.stdout, "tmux-goto: worker server accepted\n")
        self.assertEqual(self.tmux("show-options", "-sqv", "@guard-first").stdout, literal + "\n")
        self.assertEqual(self.tmux("show-options", "-sqv", "@guard-second").stdout, "kept\n")
        with self.assertRaisesRegex(RuntimeError, "fixture exception"):
            with guard_worker_server(self.sock, "0"):
                rejected = run_tmux(self.sock, ["set-option", "-s", "@guard-rejected", "bad"])
                self.assertNotEqual(rejected.returncode, 0)
                raise RuntimeError("fixture exception")
        self.assertEqual(self.tmux("show-options", "-sqv", "@guard-rejected").stdout, "")
        self.assertEqual(run_tmux(self.sock, ["show-options", "-sqv", "@guard-second"]).stdout, "kept\n")

    def test_default_install_reload_and_server_scope(self):
        before_panes = self._pane_ids()
        run_lifecycle("install")
        run_lifecycle("install")
        run_lifecycle("install")
        listed = self.tmux("list-keys", "-T", "prefix").stdout
        self.assertEqual(listed.count("tmux-goto.py"), 1)
        self.assertEqual(listed.count(" open"), 1)
        tab = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        self.assertIn("run-shell", tab)
        self.assertIn("-B", tab)
        self.assertNotIn("switch-mode", tab)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "root").stdout)
        self.assertEqual(self.tmux("show-options", "-gqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "Tab\n")
        recorded = self.tmux("show-options", "-sqv", "@goto-runtime-command").stdout
        live = self.tmux("list-keys", "-T", "prefix", "-F", "#{key_command}", "Tab").stdout
        self.assertEqual(recorded, live)
        self._assert_installed_hooks_once()
        self.assertEqual(self.tmux("show-options", "-wqv", "@goto-feature-probe").stdout, "")
        self.assertEqual(self._pane_ids(), before_panes)

    def test_key_change_empty_key_and_invalid_values(self):
        run_lifecycle("install")
        self.tmux("set-option", "-g", "@goto-key", "g")
        run_lifecycle("install")
        self.assertNotIn(
            "tmux-goto.py",
            self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout,
        )
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "g").stdout)
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout.count("tmux-goto.py"), 1)

        self.tmux("set-option", "-g", "@goto-key", "NotAKey")
        with self.assertRaises(InstallError):
            run_lifecycle("install")
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "g").stdout)

        self.tmux("set-option", "-g", "@goto-key", "g")
        self.tmux("set-option", "-g", "@goto-window-name-option", "window_name")
        with self.assertRaises(ConfigError):
            run_lifecycle("install")
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "g").stdout)
        self.tmux("set-option", "-gu", "@goto-window-name-option")

        self.tmux("set-option", "-g", "@goto-key", "")
        run_lifecycle("install")
        self.assertNotIn(
            "tmux-goto.py",
            self.tmux("list-keys", "-T", "prefix", "g", check=False).stdout,
        )
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-command").stdout, "")

    def test_overwritten_binding_survives_reload_key_change_and_uninstall(self):
        run_lifecycle("install")
        self.tmux("bind-key", "-T", "prefix", "Tab", "display-message", "user-kept")
        run_lifecycle("install")
        self.tmux("set-option", "-g", "@goto-key", "g")
        run_lifecycle("install")
        tab = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        self.assertIn("user-kept", tab)
        self.assertNotIn("tmux-goto.py", tab)
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "g").stdout)

        self.tmux("set-option", "-w", "@window_name", "keep-me")
        self.tmux("set-option", "-g", "@goto-key", "Tab")
        result = subprocess.run(
            [str(ROOT / "goto.tmux"), "uninstall"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("user-kept", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self.assertNotIn(
            "tmux-goto.py",
            self.tmux("list-keys", "-T", "prefix", "g", check=False).stdout,
        )
        self.assertEqual(self.tmux("show-options", "-gqv", "@goto-key").stdout, "Tab\n")
        self.assertEqual(self.tmux("show-options", "-wv", "@window_name").stdout, "keep-me\n")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")

    def test_invalid_audio_does_not_block_install_and_is_reread(self):
        self.tmux("set-option", "-g", "@goto-bell-sound", "maybe")
        self.tmux("set-option", "-g", "@goto-bell-sound-file", "relative.wav")
        run_lifecycle("install")
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        with self.assertRaises(ConfigError):
            load_playback_audio(self.sock)

        self.tmux("set-option", "-gu", "@goto-bell-sound")
        self.tmux("set-option", "-gu", "@goto-bell-sound-file")
        unset = load_playback_audio(self.sock)
        self.assertTrue(unset.enabled)
        self.assertTrue(unset.sound_file.endswith("/sounds/bell.wav"))

        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        self.tmux("set-option", "-g", "@goto-bell-sound-file", "")
        empty_file = load_playback_audio(self.sock)
        self.assertFalse(empty_file.enabled)
        self.assertEqual(empty_file.sound_file, unset.sound_file)

        self.tmux("set-option", "-g", "@goto-bell-sound-file", "~/bell sounds.wav")
        tilde = load_playback_audio(self.sock)
        self.assertEqual(tilde.sound_file, str(Path.home() / "bell sounds.wav"))
        self.tmux("set-option", "-g", "@goto-bell-sound-file", "~root/bell.wav")
        with self.assertRaises(ConfigError):
            load_playback_audio(self.sock)

    def test_dependency_failure_does_not_bind(self):
        wrapper_dir = Path(self.tmp.name) / "bin"
        wrapper_dir.mkdir()
        wrapper = wrapper_dir / "tmux"
        wrapper.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  case $arg in *'%no-such-pane'*)\n"
            "    echo \"command new-pane: unknown flag -O\" >&2\n"
            "    exit 1\n"
            "  ;; esac\n"
            "done\n"
            f"exec {shlex.quote(REAL_TMUX)} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        saved_path = os.environ["PATH"]
        os.environ["PATH"] = f"{wrapper_dir}{os.pathsep}{saved_path}"
        self.env["PATH"] = os.environ["PATH"]
        try:
            with self.assertRaises(InstallError) as caught:
                run_lifecycle("install")
        finally:
            os.environ["PATH"] = saved_path
            self.env["PATH"] = saved_path
        self.assertIn("modal", str(caught.exception))
        tab = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        self.assertIn("switch-mode", tab)
        self.assertNotIn("tmux-goto.py", tab)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self._assert_hooks_not_installed()

    def test_name_option_fixtures(self):
        self.tmux("rename-window", "-t", "alpha:0", "plain")
        self.tmux("new-window", "-d", "-t", "alpha:", "-n", "spaced", "--", "sleep", "600")
        self.tmux("new-window", "-d", "-t", "alpha:", "-n", "literal", "--", "sleep", "600")
        self.tmux("new-window", "-d", "-t", "alpha:", "-n", "shell", "--", "sleep", "600")
        plain = self._format("alpha:plain", "#{window_id}")
        spaced = self._format("alpha:spaced", "#{window_id}")
        literal = self._format("alpha:literal", "#{window_id}")
        shell = self._format("alpha:shell", "#{window_id}")
        plain_pane = self._format("alpha:plain", "#{pane_id}")
        spaced_pane = self._format("alpha:spaced", "#{pane_id}")
        literal_pane = self._format("alpha:literal", "#{pane_id}")

        self.tmux("set-option", "-g", "@alt_window", "GLOBAL_SESSION")
        self.tmux("set-option", "-wg", "@alt_window", "GLOBAL_WINDOW")
        self.tmux("set-option", "-g", "@alt_pane", "GLOBAL_PANE")
        self.tmux("set-option", "-g", "@goto-window-name-option", "@alt_window")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "@alt_pane")
        self.tmux("set-option", "-w", "-t", plain, "@window_name", "SHOULD_NOT_USE")
        self.tmux("set-option", "-w", "-t", spaced, "@alt_window", "   ")
        self.tmux("set-option", "-p", "-t", spaced_pane, "@alt_pane", "")
        self.tmux("set-option", "-w", "-t", literal, "@alt_window", "#{session_name}")
        self.tmux("set-option", "-p", "-t", literal_pane, "@alt_pane", "it's \"pane\"")
        token = f"$(touch {shlex.quote(str(Path(self.tmp.name) / 'pwned'))})"
        self.tmux("set-option", "-w", "-t", shell, "@alt_window", token)

        names = load_name_settings(self.sock)
        self.assertEqual(names.window_option, "@alt_window")
        self.assertEqual(names.pane_option, "@alt_pane")
        records = load_pane_records(self.sock, "", "", "", "")
        by_window = {}
        for record in records:
            by_window.setdefault(record.window_id, []).append(record)

        self.assertTrue(all(record.window_custom_name == "" for record in by_window[plain]))
        self.assertTrue(all(record.pane_custom_name == "" for record in by_window[plain]))
        self.assertNotIn("GLOBAL_", "".join(record.window_custom_name for record in records))
        self.assertNotIn("SHOULD_NOT_USE", "".join(record.window_custom_name for record in records))
        self.assertTrue(all(record.window_custom_name == "   " for record in by_window[spaced]))
        self.assertEqual(by_window[spaced][0].pane_custom_name, "")
        self.assertTrue(
            all(record.window_custom_name == "#{session_name}" for record in by_window[literal])
        )
        self.assertEqual(by_window[literal][0].pane_custom_name, "it's \"pane\"")
        self.assertTrue(all(record.window_custom_name == token for record in by_window[shell]))
        self.assertFalse((Path(self.tmp.name) / "pwned").exists())
        self.assertNotEqual(plain_pane, "")

        nodes = build_tree_nodes(records, "", "", "")
        raw_map = {record.pane_id: record for record in records}
        self.assertEqual(filter_tree_nodes(nodes, raw_map, "GLOBAL_SESSION"), [])
        self.assertEqual(filter_tree_nodes(nodes, raw_map, "SHOULD_NOT_USE"), [])
        self.assertTrue(filter_tree_nodes(nodes, raw_map, "plain"))
        self.assertTrue(filter_tree_nodes(nodes, raw_map, "#{session_name}"))
        self.assertTrue(filter_tree_nodes(nodes, raw_map, "it's"))

        self.tmux("set-option", "-g", "@goto-window-name-option", "")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "")
        disabled = load_pane_records(self.sock, "", "", "", "")
        self.assertTrue(all(record.window_custom_name == "" for record in disabled))
        self.assertTrue(all(record.pane_custom_name == "" for record in disabled))
        disabled_nodes = build_tree_nodes(disabled, "", "", "")
        disabled_map = {record.pane_id: record for record in disabled}
        self.assertEqual(filter_tree_nodes(disabled_nodes, disabled_map, "#{session_name}"), [])
        self.assertEqual(filter_tree_nodes(disabled_nodes, disabled_map, "it's"), [])
        self.assertTrue(filter_tree_nodes(disabled_nodes, disabled_map, "literal"))
        run_lifecycle("install")

    def test_modal_contract_and_live_names(self):
        self.tmux("rename-window", "-t", "alpha:0", "noteswin")
        self.tmux("set-option", "-g", "remain-on-exit", "on")
        self.tmux("set-option", "-w", "pane-border-lines", "double")
        self.tmux("set-option", "-w", "window-style", "bg=red")
        self.tmux("set-option", "-g", "@goto-window-name-option", "@alt_window")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "@alt_pane")
        self.tmux("set-option", "-w", "-t", "alpha:0", "@alt_window", "VISIBLE")
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("set-option", "-p", "-t", pane, "@alt_pane", "PANESECRET")
        run_lifecycle("install")
        self._attach(200, 40)
        self.tmux("set-option", "-g", "mouse", "on")
        width, height = self._window_size()
        self.assertGreater(width, 150)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "@VISIBLE")
        self._wait_capture(modal, "@PANESECRET")
        self._assert_modal_box(modal, width, height)
        pane_options = self.tmux("show-options", "-p", "-t", modal).stdout
        self.assertIn("pane-border-lines single\n", pane_options)
        self.assertIn("window-style default\n", pane_options)
        self.assertEqual(self.tmux("show-options", "-pv", "-t", modal, "remain-on-exit").stdout, "off\n")

        self.tmux("set-option", "-w", "-t", "alpha:0", "@alt_window", "CHANGED")
        self._resize_client(40, 200)
        stayed = self._wait_capture(modal, "@VISIBLE")
        self.assertNotIn("@CHANGED", stayed)
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())

        self._resize_client(40, 100)
        width, height = self._window_size()
        self.assertLessEqual(width, 150)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "@CHANGED")
        self._assert_modal_box(modal, width, height)
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())

        self.tmux("set-option", "-g", "@goto-window-name-option", "")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "")
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        hidden = self._wait_capture(modal, "noteswin")
        self.assertNotIn("@VISIBLE", hidden)
        self.assertNotIn("@CHANGED", hidden)
        self.assertNotIn("PANESECRET", hidden)
        self.tmux("send-keys", "-t", modal, "/")
        self._send_literal(modal, "PANESECRET")
        self._wait_capture(modal, "0 matches")
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "/")
        self._send_literal(modal, "noteswin")
        found = self._wait_capture(modal, "/ noteswin")
        self.assertNotIn("0 matches", found)
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        os.write(self.master, b"\x1b[<0;1;1M\x1b[<0;1;1m")
        self._wait_until(lambda: modal not in self._pane_ids())

    def test_invalid_key_keeps_the_binding_without_status_or_view_mode(self):
        run_lifecycle("install")
        previous = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        self.assertIn("tmux-goto.py", previous)
        self._attach(80, 24)
        conf = Path(self.tmp.name) / "invalid-key.conf"
        conf.write_text(
            "set -g @goto-key 'NotAKey'\n"
            f"run-shell {shlex.quote(str(ROOT / 'goto.tmux'))}\n"
        )
        sourced = self.tmux("source-file", str(conf), check=False)
        self.assertEqual(sourced.returncode, 0, sourced.stderr)
        self.assertNotIn("tmux-goto:", self._read_client(timeout=1.2))
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_id}").stdout, "$0\n")
        self.assertEqual(self.tmux("list-keys", "-T", "prefix", "Tab").stdout, previous)

        direct = subprocess.run(
            [str(ROOT / "goto.tmux")],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: invalid @goto-key", direct.stderr)
        installed = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tmux-goto.py"), "install"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(installed.returncode, 1, installed.stderr)
        self.assertIn("tmux-goto: invalid @goto-key", installed.stderr)
        finished = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tmux-goto.py"), "finish-install"],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertIn("tmux-goto: invalid @goto-key", finished.stderr)
        self.assertEqual(self.tmux("list-keys", "-T", "prefix", "Tab").stdout, previous)
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")

    def test_modal_rejection_exits_zero_without_view_mode(self):
        self._attach(80, 24)
        log = Path(self.tmp.name) / "modal-calls.txt"
        self._install_tmux_wrapper(
            log,
            "case $arg in *'%no-such-pane'*)\n"
            "      echo \"command new-pane: unknown flag -O\" >&2\n"
            "      exit 1\n"
            "    ;; esac\n",
        )
        try:
            direct = self._run_goto()
            # run-shell uses the server environment, not this process PATH.
            self.tmux("set-environment", "-g", "PATH", self.env["PATH"])
            self.tmux("run-shell", str(ROOT / "goto.tmux"))
        finally:
            self._restore_path()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: tmux server does not support modal panes", direct.stderr)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_id}").stdout, "$0\n")
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")
        self._assert_hooks_not_installed()
        recorded = log.read_text()
        self.assertIn("%no-such-pane", recorded)
        self.assertNotIn("@goto-feature-probe", recorded)
        self.assertNotIn("bind-key", recorded)

    def test_pane_bell_rejection_after_modal_check_does_not_bind(self):
        self._attach(80, 24)
        log = Path(self.tmp.name) / "bell-calls.txt"
        self._install_tmux_wrapper(
            log,
            "case $arg in *'pane-bell'*)\n"
            "      echo \"invalid option: pane-bell\" >&2\n"
            "      exit 1\n"
            "    ;; esac\n",
        )
        try:
            direct = self._run_goto()
            self.tmux("set-environment", "-g", "PATH", self.env["PATH"])
            self.tmux("run-shell", str(ROOT / "goto.tmux"))
        finally:
            self._restore_path()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: tmux server does not support pane-bell", direct.stderr)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_id}").stdout, "$0\n")
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")
        recorded = log.read_text()
        self.assertGreater(recorded.find("pane-bell"), recorded.find("%no-such-pane"))
        self.assertNotIn("@goto-feature-probe", recorded)
        self.assertNotIn("bind-key", recorded)

    def test_option_iteration_failure_after_modal_check_does_not_bind(self):
        self._attach(80, 24)
        log = Path(self.tmp.name) / "iteration-calls.txt"
        self._install_tmux_wrapper(
            log,
            "case $arg in\n"
            "      *'#{O/w:'*)\n"
            "        echo \"option iteration is unavailable\" >&2\n"
            "        exit 1\n"
            "        ;;\n"
            "    esac\n",
        )
        try:
            direct = self._run_goto()
            self.tmux("set-environment", "-g", "PATH", self.env["PATH"])
            self.tmux("run-shell", str(ROOT / "goto.tmux"))
        finally:
            self._restore_path()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: tmux server does not support option iteration", direct.stderr)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("show-options", "-wqv", "@goto-feature-probe", check=False).stdout.strip(), "")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_id}").stdout, "$0\n")
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")
        recorded = log.read_text()
        modal_at = recorded.find("%no-such-pane")
        bell_at = recorded.find("pane-bell")
        probe_at = recorded.find("#{O/w:")
        self.assertGreaterEqual(modal_at, 0)
        self.assertGreater(bell_at, modal_at)
        self.assertGreater(probe_at, bell_at)
        self.assertNotIn("bind-key", recorded)
        self._assert_hooks_not_installed()

    def _run_goto(self):
        return subprocess.run(
            [str(ROOT / "goto.tmux")],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def _install_tmux_wrapper(self, log: Path, reject: str):
        wrapper_dir = Path(self.tmp.name) / "bin"
        wrapper_dir.mkdir(exist_ok=True)
        wrapper = wrapper_dir / "tmux"
        wrapper.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
            "for arg in \"$@\"; do\n"
            f"    {reject}"
            "done\n"
            f"exec {shlex.quote(REAL_TMUX)} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        self._saved_path = os.environ["PATH"]
        os.environ["PATH"] = f"{wrapper_dir}{os.pathsep}{self._saved_path}"
        self.env["PATH"] = os.environ["PATH"]

    def _restore_path(self):
        saved = getattr(self, "_saved_path", None)
        if saved is None:
            return
        os.environ["PATH"] = saved
        self.env["PATH"] = saved
        self._saved_path = None


class QuotedPathTest(ServerCase):
    def _socket_path(self):
        path = Path(self.tmp.name) / "socket, dir" / 'srv "1".sock'
        path.parent.mkdir(parents=True, exist_ok=True)
        return str(path)

    def test_direct_execution_supports_spaces_and_quotes(self):
        plugin = Path(self.tmp.name) / "plugin ' \" \\n\\t\\101 $MARK${MARK} #{pid} ##{pid} #(printf x) $(touch \"$INJECTED\") `printf x`"
        copy_plugin(plugin)
        injected = Path(self.tmp.name) / "injected"
        for key, value in {"MARK": "expanded", "INJECTED": str(injected)}.items():
            self.env[key] = value
            self.tmux("set-environment", "-g", key, value)
        self._attach(120, 40)
        result = subprocess.run(
            [str(plugin / "goto.tmux")],
            capture_output=True,
            text=True,
            env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        listed = self.tmux("list-keys", "-T", "prefix", "-F", "#{key_command}", "Tab").stdout
        self.assertIn(" open", listed)
        self.assertIn("plugin", listed)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.assertFalse((plugin / "tmux_goto" / "__pycache__").exists())
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())

        tty, caller, session_id, window_id = self.tmux(
            "list-clients",
            "-F",
            "#{client_tty}\t#{pane_id}\t#{session_id}\t#{window_id}",
        ).stdout.strip().split("\t")
        command = " ".join(
            [
                "exec",
                sys.executable,
                "-B",
                shlex.quote(str(plugin / "tmux-goto.py")),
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
            caller,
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
        direct = created.stdout.strip()
        self._wait_capture(direct, "j/k: row")
        self.assertFalse((plugin / "__pycache__").exists())
        self.assertFalse(injected.exists())


class QuotedHandoffTest(ServerCase):
    def _socket_path(self):
        self.socket_tmp = tempfile.TemporaryDirectory(prefix="goto-handoff-", dir="/tmp")
        self.addCleanup(self.socket_tmp.cleanup)
        return str(Path(self.socket_tmp.name) / "s,'\"\\$MARK#{pid}##{pid}#(printf x)")

    def _prepare_handoff(self):
        self.tmux("respawn-pane", "-k", "-t", "alpha:0", "sh")
        caller = self._format("alpha:0", "#{pane_id}")
        target = self.tmux(
            "split-window", "-d", "-t", caller, "-P", "-F", "#{pane_id}", "--", "sh",
        ).stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Unique handoff target")
        installed = subprocess.run([str(ROOT / "goto.tmux")], capture_output=True, text=True, env=self.env)
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        self._attach(120, 40)
        tty = self.tmux("list-clients", "-F", "#{client_tty}").stdout.strip()
        return caller, target, tty

    def _open_marked_target(self, caller, target):
        for pane in (caller, target):
            self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
        self._wait_until(lambda: read_pending_bells(self.sock) == {caller, target})
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "/")
        self._send_literal(modal, "Unique handoff target")
        self._wait_capture(modal, "/ Unique handoff target")
        location = self._format(target, "#{session_name}:#{window_index}.#{pane_index}")
        self._wait_capture(modal, "Location: " + location)
        self._wait_capture(modal, "Bell: pending")
        return modal

    def test_prefix_enter_preserves_literal_socket_and_zoom(self):
        caller, target, tty = self._prepare_handoff()
        for zoomed in (False, True):
            with self.subTest(zoomed=zoomed):
                if self._format(caller, "#{window_zoomed_flag}") == "1":
                    self.tmux("resize-pane", "-Z", "-t", caller)
                self.tmux("switch-client", "-c", tty, "-t", caller)
                modal = self._open_marked_target(caller, target)
                if zoomed:
                    self.tmux("resize-pane", "-Z", "-t", caller)
                self.tmux("send-keys", "-t", modal, "Enter")
                self._wait_until(
                    lambda: modal not in self._pane_ids()
                    and self.tmux("list-clients", "-F", "#{pane_id}").stdout.strip() == target
                )
                self.assertEqual(read_pending_bells(self.sock), {caller})
                self.assertEqual(self._format(target, "#{window_zoomed_flag}"), "1" if zoomed else "0")

    def test_vanished_target_reports_failure_on_literal_socket(self):
        caller, target, tty = self._prepare_handoff()
        self.tmux("set-option", "-g", "display-time", "5000")
        modal = self._open_marked_target(caller, target)
        command = "respawn-pane -k -t " + shlex.quote(target) + " sh -c 'exit 0'"
        body = "if-shell -F '#{==:#{hook_old_pane}," + modal + "}' " + shlex.quote(command)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)
        self.tmux("send-keys", "-t", modal, "Enter")
        output = self._read_client(timeout=2)
        self._wait_until(lambda: modal not in self._pane_ids() and target not in self._pane_ids())
        self.assertIn(MISSING_TARGET_MESSAGE, output)
        self.assertEqual(self.tmux("display-message", "-p", "-c", tty, "#{pane_id}").stdout.strip(), caller)
        self.assertEqual(read_pending_bells(self.sock), {caller})


class TpmLoaderTest(ServerCase):
    def test_tpm_loader_installs_and_reloads(self):
        home = Path(self.tmp.name) / "home"
        xdg = home / "empty-config"
        plugins = Path(self.tmp.name) / "plugins"
        home.mkdir()
        xdg.mkdir()
        copy_plugin(plugins / "tmux-goto")
        tpm = Path(self.tmp.name) / "tpm"
        commit = copy_external_source(tpm, "TMUX_GOTO_TPM_SOURCE", "https://github.com/tmux-plugins/tpm.git")
        print(f"TPM commit {commit}", file=sys.stderr)
        conf = home / ".tmux.conf"
        conf.write_text(
            "\n".join(
                [
                    f'set-environment -g TMUX_PLUGIN_MANAGER_PATH "{plugins}/"',
                    "set -g @plugin 'tmux-goto'",
                    f'run-shell "{tpm / "tpm"}"',
                    "",
                ]
            )
        )
        self.tmux("set-environment", "-g", "HOME", str(home))
        self.tmux("set-environment", "-g", "XDG_CONFIG_HOME", str(xdg))
        wrapper = isolated_tmux_wrapper(Path(self.tmp.name) / "bin", self.sock)
        self.tmux("set-environment", "-g", "PATH", str(wrapper) + os.pathsep + self.env["PATH"])
        marker = Path(self.tmp.name) / "loader-env.txt"
        self.tmux(
            "run-shell",
            "printf '%s\\n%s\\n' \"$HOME\" \"$XDG_CONFIG_HOME\" > " + shlex.quote(str(marker)),
        )
        self._wait_until(lambda: marker.is_file() and len(marker.read_text().splitlines()) >= 2)
        home_line, xdg_line = marker.read_text().splitlines()[:2]
        self.assertEqual(home_line, str(home))
        self.assertEqual(xdg_line, str(xdg))

        self._source_tpm(conf)
        self._source_tpm(conf)
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout.count("tmux-goto.py"), 1)

    def _source_tpm(self, conf):
        self.tmux("source-file", str(conf))
        self._wait_until(
            lambda: "tmux-goto.py" in self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout
            and self.tmux("list-keys", "-T", "prefix").stdout.count("tmux-goto.py") == 1,
            timeout=15,
        )


class ConfigStartTest(ServerCase):
    """Load goto.tmux from the config before the first session exists."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-test-")
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmp.name
        self.env = os.environ.copy()
        for name in ("ENV", "BASH_ENV", "ZDOTDIR"):
            self.env.pop(name, None)
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env["TERM"] = "xterm-256color"
        self.sock = self._socket_path()
        self.master = None
        self.client = None
        self.addCleanup(self._cleanup)

    def _start_config(self, text, timeout=5):
        conf = Path(self.tmp.name) / "tmux.conf"
        conf.write_text(text)
        started = time.monotonic()
        result = subprocess.run(
            ["tmux", "-S", self.sock, "-f", str(conf), "start-server"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
        )
        return result, time.monotonic() - started

    def _discarded(self, command: str) -> str:
        return f"run-shell {shlex.quote(command + ' >/dev/null 2>&1')}\n"

    def _assert_first_user_session(self):
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_id}").stdout, "$0\n")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}").stdout, "alpha\n")
        self.assertEqual(self.tmux("show-options", "-wqv", "@goto-feature-probe", check=False).stdout.strip(), "")

    def _assert_default_binding_and_no_ownership(self):
        tab = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        self.assertNotIn("tmux-goto.py", tab)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-command").stdout, "")

    def _assert_no_status_announcement(self, text: str):
        self._attach(80, 24)
        self.assertNotIn(text, self._read_client(timeout=1.2))

    def _assert_not_view_mode(self):
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_mode}").stdout.strip(), "")

    def _run_goto_directly(self):
        env = self.env.copy()
        env["TMUX"] = self._server_tmux_env()
        return subprocess.run(
            [str(ROOT / "goto.tmux")],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_config_installs_before_the_first_session(self):
        result, elapsed = self._start_config(
            self._discarded(str(ROOT / "goto.tmux"))
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.5)
        self._wait_until(
            lambda: "tmux-goto.py" in self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout,
            timeout=5,
        )
        self._assert_first_user_session()
        self._assert_not_view_mode()

    def test_deferred_install_preserves_literal_format_paths(self):
        plugin = Path(self.tmp.name) / "plugin #{pid} ##{pid} #(printf x)"
        copy_plugin(plugin)
        command = shlex.quote(str(plugin / "goto.tmux")) + " >/dev/null 2>&1"
        result, _elapsed = self._start_config(
            "run-shell " + _tmux_quote(command.replace("#", "##")) + "\n"
            "new-session -d -s alpha -x 120 -y 40 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self._wait_until(
            lambda: "tmux-goto.py" in self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout
        )
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.assertFalse((plugin / "tmux_goto" / "__pycache__").exists())

    def test_old_deferred_worker_does_not_install_on_reused_socket(self):
        self._assert_restarted_worker_stops("list-windows", False)

    def test_deferred_worker_rechecks_identity_at_the_first_mutation(self):
        self._assert_restarted_worker_stops("@goto-feature-probe", True)

    def _assert_restarted_worker_stops(self, pause_token, with_window):
        config = "set-option -s exit-empty off\n"
        if with_window:
            config += "new-session -d -s alpha -- sleep 600\n"
        self._start_config(config)
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        ready = Path(self.tmp.name) / "worker-ready"
        release = Path(self.tmp.name) / "worker-release"
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "tmux"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys, time\n"
            f"assert sys.argv[1:3] == ['-S', {self.sock!r}]\n"
            f"if any({pause_token!r} in arg for arg in sys.argv[3:]):\n"
            f"    pathlib.Path({str(ready)!r}).touch()\n"
            f"    while not pathlib.Path({str(release)!r}).exists(): time.sleep(0.01)\n"
            f"os.execv({REAL_TMUX!r}, [{REAL_TMUX!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o755)
        worker_env = self.env.copy()
        worker_env["PATH"] = str(bin_dir) + os.pathsep + worker_env["PATH"]
        worker_env["TMUX"] = f"{self.sock},{pid},0"
        worker = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "tmux-goto.py"), "finish-install"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=worker_env, start_new_session=True,
        )
        self.addCleanup(self._stop_worker, worker)
        self._wait_until(ready.exists)
        self.tmux("kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.assertNotEqual(self.tmux("display-message", "-p", "#{pid}").stdout.strip(), pid)
        release.touch()
        stdout, stderr = worker.communicate(timeout=5)
        self.assertEqual((worker.returncode, stdout), (0, ""))
        self._assert_default_binding_and_no_ownership()
        self._assert_hooks_not_installed()

    def _stop_worker(self, worker):
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        worker.communicate(timeout=2)

    def test_binding_survives_a_session_created_after_five_seconds(self):
        result, _elapsed = self._start_config(
            self._discarded(str(ROOT / "goto.tmux"))
            + "run-shell 'sleep 6'\n"
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n",
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self._wait_until(
            lambda: "tmux-goto.py" in self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout,
            timeout=5,
        )
        self._assert_first_user_session()
        self._assert_not_view_mode()

    def test_invalid_key_without_a_client_does_not_block_the_session(self):
        result, elapsed = self._start_config(
            "set -g @goto-key 'NotAKey'\n"
            + self._discarded(str(ROOT / "goto.tmux"))
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.5)
        self._assert_first_user_session()
        self._assert_default_binding_and_no_ownership()
        direct = self._run_goto_directly()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: invalid @goto-key", direct.stderr)
        self._assert_no_status_announcement("tmux-goto:")
        self._assert_not_view_mode()
        self._assert_default_binding_and_no_ownership()

    def test_invalid_name_does_not_bind_or_enter_view_mode(self):
        result, elapsed = self._start_config(
            "set -g @goto-window-name-option 'window_name'\n"
            + self._discarded(str(ROOT / "goto.tmux"))
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.5)
        self._assert_first_user_session()
        self._assert_default_binding_and_no_ownership()
        direct = self._run_goto_directly()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: invalid @goto-window-name-option", direct.stderr)
        self._assert_no_status_announcement("tmux-goto:")
        self._assert_not_view_mode()
        self._assert_default_binding_and_no_ownership()

    def test_missing_python_does_not_install_or_enter_view_mode(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        os.symlink(REAL_TMUX, bin_dir / "tmux")
        os.symlink("/usr/bin/dirname", bin_dir / "dirname")
        self.env["PATH"] = os.pathsep.join((str(bin_dir), "/bin"))
        result, elapsed = self._start_config(
            self._discarded(str(ROOT / "goto.tmux"))
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.5)
        self._assert_first_user_session()
        self._assert_default_binding_and_no_ownership()
        direct = self._run_goto_directly()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: Python 3.10 or newer is required", direct.stderr)
        self._assert_no_status_announcement("tmux-goto:")
        self._assert_not_view_mode()
        self._assert_default_binding_and_no_ownership()

    def test_python_older_than_3_10_does_not_install_or_enter_view_mode(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        os.symlink(REAL_TMUX, bin_dir / "tmux")
        os.symlink("/usr/bin/dirname", bin_dir / "dirname")
        stub = bin_dir / "python3"
        stub.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"-B\" ] && [ \"$2\" = \"-c\" ]; then\n"
            "  printf '%s\\n' '3.9'\n"
            "  exit 0\n"
            "fi\n"
            "echo 'python stub must not install' >&2\n"
            "exit 1\n"
        )
        stub.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(bin_dir), "/bin"))
        result, elapsed = self._start_config(
            self._discarded(str(ROOT / "goto.tmux"))
            + "new-session -d -s alpha -x 80 -y 24 -- sleep 600\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.5)
        self._assert_first_user_session()
        self._assert_default_binding_and_no_ownership()
        direct = self._run_goto_directly()
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("tmux-goto: Python 3.10 or newer is required", direct.stderr)
        self.assertNotIn("python stub must not install", direct.stderr)
        self._assert_no_status_announcement("tmux-goto:")
        self._assert_not_view_mode()
        self._assert_default_binding_and_no_ownership()
        self.assertEqual(self.tmux("show-hooks", "-gw", "pane-bell").stdout, "pane-bell\n")


class HookLifecycleTest(ServerCase):
    def test_close_boundaries_keep_normalized_ownership_and_changed_user_code(self):
        for name, owner in ((BEGIN_HOOK_NAME, BEGIN_OWNER_OPTION), (END_HOOK_NAME, END_OWNER_OPTION)):
            with self.subTest(hook=name):
                run_lifecycle("install")
                run_lifecycle("install")
                self.assertEqual(self.tmux("show-options", "-sqv", owner).stdout, self.tmux("show-options", "-gqv", name).stdout)
                self.tmux("set-hook", "-g", name, "set-option -s @user-boundary kept")
                run_lifecycle("install")
                with self.assertRaisesRegex(InstallError, "was changed"):
                    ensure_picker_close_hook(self.sock)
                self.assertEqual(self.tmux("show-options", "-sqv", "@user-boundary").stdout, "")
                run_lifecycle("uninstall")
                self.assertIn("@user-boundary", self.tmux("show-options", "-gqv", name).stdout)
                self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
                self.tmux("set-hook", "-gu", name)
                run_lifecycle("install")
                run_lifecycle("uninstall")

    def test_close_boundary_names_reject_unowned_and_local_empty_shadows(self):
        session, window, pane = self._format("alpha:0", "#{session_id} #{window_id} #{pane_id}").split()
        for name in (BEGIN_HOOK_NAME, END_HOOK_NAME):
            for scope in (("-g",), ("-t", session), ("-w", "-t", window), ("-p", "-t", pane)):
                with self.subTest(hook=name, scope=scope):
                    self.tmux("set-option", *scope, name, "")
                    try:
                        before = (self.tmux("list-keys", "-T", "prefix").stdout, self.tmux("show-options", "-s").stdout)
                        for operation in (lambda: run_lifecycle("install"), lambda: ensure_picker_close_hook(self.sock)):
                            with self.assertRaisesRegex(InstallError, "already in use"):
                                operation()
                        self.assertEqual((self.tmux("list-keys", "-T", "prefix").stdout, self.tmux("show-options", "-s").stdout), before)
                    finally:
                        self.tmux("set-option", "-u", *scope, name)
            run_lifecycle("install")
            self.tmux("set-option", "-t", session, name, "")
            with self.assertRaisesRegex(InstallError, "local scope"):
                ensure_picker_close_hook(self.sock)
            run_lifecycle("uninstall")
            self.assertEqual(self.tmux("show-options", "-qv", "-t", session, name).stdout, "\n")
            self.tmux("set-option", "-u", "-t", session, name)

    def test_close_executor_keeps_local_user_hooks_and_rejects_changed_code(self):
        session = self._format("alpha:0", "#{session_id}")
        self.tmux("set-hook", "-t", session, "after-set-hook[aaa-user]", "set-option -s @executor-user kept")
        run_lifecycle("install")
        run_lifecycle("install")
        self._assert_plugin_hook_once("-g", "after-set-hook")
        self._assert_plugin_hook_once("-t", session, "after-set-hook")
        ownership = self.tmux("show-options", "-sqv", "@goto-runtime-hook-s-0-after-set-hook").stdout
        current = next(target for target in collect_hook_targets(self.sock) if target.identity == ("session", session, "after-set-hook"))
        self.assertEqual(ownership, current.plugin_body + "\n")
        self.tmux("set-hook", "-t", session, "after-set-hook[tmux-goto]", "set-option -s @foreign-executor ran")
        run_lifecycle("install")
        before = self.tmux("show-options", "-s").stdout
        with self.assertRaisesRegex(InstallError, "was changed"):
            ensure_picker_close_hook(self.sock)
        self.assertEqual(self.tmux("show-options", "-s").stdout, before)
        run_lifecycle("uninstall")
        local = self.tmux("show-hooks", "-t", session, "after-set-hook").stdout
        self.assertIn("[aaa-user]", local)
        self.assertIn("@foreign-executor", local)
        self.assertEqual(self.tmux("show-hooks", "-g", "after-set-hook").stdout, "after-set-hook\n")
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)

    def test_unowned_close_executor_blocks_install_and_direct_setup(self):
        self.tmux("set-hook", "-g", "after-set-hook[tmux-goto]", "set-option -s @foreign-executor kept")
        before_keys = self.tmux("list-keys", "-T", "prefix").stdout
        before_options = self.tmux("show-options", "-s").stdout
        for operation in (lambda: run_lifecycle("install"), lambda: ensure_picker_close_hook(self.sock)):
            with self.assertRaisesRegex(InstallError, "already in use"):
                operation()
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout, before_keys)
        self.assertEqual(self.tmux("show-options", "-s").stdout, before_options)

    def test_local_hooks_survive_reload_and_uninstall(self):
        window_id = self._format("alpha:0", "#{window_id}")
        session_id = self._format("alpha:", "#{session_id}")
        pane_id = self._format("alpha:0", "#{pane_id}")
        self.tmux("set-hook", "-g", "pane-bell[aaa-user]", "display-message global-user")
        self.tmux("set-hook", "-w", "-t", window_id, "pane-bell[aaa-user]", "display-message kept")
        self.tmux("set-hook", "-w", "-t", window_id, "pane-bell[zzz-user]", "display-message later")
        self.tmux("set-hook", "-w", "-t", window_id, "window-pane-changed", "")
        self.tmux("set-hook", "-p", "-t", pane_id, "pane-exited", "")
        self.tmux("set-hook", "-t", session_id, "client-attached[aaa-user]", "display-message session-user")
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sleep", "600")
        inherited = self._format("alpha:1", "#{window_id}")
        before = self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout

        run_lifecycle("install")
        run_lifecycle("install")
        self._assert_installed_hooks_once()
        merged = self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout
        self.assertEqual(merged.count("[tmux-goto]"), 1, merged)
        self.assertEqual(merged.count("[aaa-user]"), 1, merged)
        self.assertEqual(merged.count("[zzz-user]"), 1, merged)
        self.assertLess(merged.index("[aaa-user]"), merged.index("[tmux-goto]"))
        self.assertLess(merged.index("[tmux-goto]"), merged.index("[zzz-user]"))
        for line in before.splitlines():
            if "[tmux-goto]" in line:
                continue
            self.assertIn(line, merged)
        self.assertIn(
            "[tmux-goto]",
            self.tmux("show-hooks", "-w", "-t", window_id, "window-pane-changed").stdout,
        )
        self.assertIn("[tmux-goto]", self.tmux("show-hooks", "-p", "-t", pane_id, "pane-exited").stdout)
        self.assertIn(
            "[tmux-goto]",
            self.tmux("show-hooks", "-t", session_id, "client-attached").stdout,
        )
        self.assertEqual(self.tmux("show-options", "-Hw", "-t", inherited, "pane-bell").stdout, "")
        self.assertIn("[aaa-user]", self.tmux("show-hooks", "-gw", "pane-bell").stdout)

        self.tmux("set-hook", "-w", "-t", inherited, "pane-bell[aaa-user]", "display-message created")
        run_lifecycle("install")
        created = self.tmux("show-hooks", "-w", "-t", inherited, "pane-bell").stdout
        self.assertIn("[aaa-user]", created)
        self.assertEqual(created.count("[tmux-goto]"), 1, created)
        self.assertEqual(self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout, merged)

        self.tmux("set-hook", "-uw", "-t", inherited, "pane-bell")
        self.tmux("set-hook", "-w", "-t", inherited, "pane-bell[new-user]", "display-message replaced")
        run_lifecycle("install")
        replaced = self.tmux("show-hooks", "-w", "-t", inherited, "pane-bell").stdout
        self.assertIn("[new-user]", replaced)
        self.assertNotIn("[aaa-user]", replaced)
        self.assertEqual(replaced.count("[tmux-goto]"), 1, replaced)

        self.tmux("set-hook", "-uw", "-t", inherited, "pane-bell")
        run_lifecycle("install")
        self.assertEqual(self.tmux("show-options", "-Hw", "-t", inherited, "pane-bell").stdout, "")
        self._assert_plugin_hook_once("-gw", "pane-bell")

        self.tmux("set-hook", "-g", "pane-bell[tmux-goto]", "display-message user-changed")
        self.tmux(
            "set-hook",
            "-w",
            "-t",
            window_id,
            "pane-bell[tmux-goto]",
            "display-message local-changed",
        )
        run_lifecycle("install")
        self.assertIn(
            "user-changed",
            self.tmux("show-hooks", "-gw", "pane-bell").stdout,
        )
        self.assertIn(
            "local-changed",
            self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout,
        )
        self.assertIn("kept", self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout)
        self._assert_plugin_hook_once("-gw", "window-pane-changed")

        run_lifecycle("uninstall")
        self.assertIn("user-changed", self.tmux("show-hooks", "-gw", "pane-bell").stdout)
        self.assertIn("global-user", self.tmux("show-hooks", "-gw", "pane-bell").stdout)
        self.assertEqual(
            self.tmux("show-hooks", "-gw", "pane-bell").stdout.count("[tmux-goto]"),
            1,
        )
        local = self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout
        self.assertIn("local-changed", local)
        self.assertIn("kept", local)
        self.assertIn("later", local)
        self.assertEqual(self.tmux("show-hooks", "-gw", "window-pane-changed").stdout, "window-pane-changed\n")
        self.assertEqual(
            self.tmux("show-hooks", "-w", "-t", window_id, "window-pane-changed").stdout,
            "window-pane-changed\n",
        )
        self.assertEqual(self.tmux("show-options", "-Hp", "-t", pane_id, "pane-exited").stdout, "pane-exited\n")
        session_hooks = self.tmux("show-hooks", "-t", session_id, "client-attached").stdout
        self.assertIn("session-user", session_hooks)
        self.assertNotIn("[tmux-goto]", session_hooks)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-hook-g-pane-bell").stdout, "")
        self.assertNotIn(
            "tmux-goto.py",
            self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout,
        )

        with self.assertRaises(InstallError) as caught:
            run_lifecycle("install")
        self.assertIn("already in use", str(caught.exception))
        self.assertIn("user-changed", self.tmux("show-hooks", "-gw", "pane-bell").stdout)
        self.assertEqual(
            self.tmux("show-hooks", "-gw", "window-pane-changed").stdout,
            "window-pane-changed\n",
        )
        self.assertNotIn(
            "tmux-goto.py",
            self.tmux("list-keys", "-T", "prefix", "Tab", check=False).stdout,
        )

    def test_unowned_hook_blocks_install_before_changes(self):
        self.tmux("set-hook", "-g", "pane-bell[tmux-goto]", "display-message foreign")
        before_keys = self.tmux("list-keys", "-T", "prefix", "Tab").stdout
        with self.assertRaises(InstallError) as caught:
            run_lifecycle("install")
        self.assertIn("already in use", str(caught.exception))
        self.assertEqual(self.tmux("list-keys", "-T", "prefix", "Tab").stdout, before_keys)
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-hook-g-pane-bell").stdout, "")
        self.assertIn("foreign", self.tmux("show-hooks", "-gw", "pane-bell").stdout)
        self.assertEqual(
            self.tmux("show-hooks", "-gw", "window-pane-changed").stdout,
            "window-pane-changed\n",
        )
        self.assertEqual(self.tmux("show-options", "-wqv", "@goto-feature-probe").stdout, "")

    def test_stale_merge_skips_a_removed_array_and_scope(self):
        run_lifecycle("install")
        window_id = self._format("alpha:0", "#{window_id}")
        self.tmux("set-hook", "-w", "-t", window_id, "pane-bell[aaa-user]", "display-message kept")
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sleep", "600")
        other = self._format("alpha:1", "#{window_id}")
        self.tmux("set-hook", "-w", "-t", other, "pane-exited[aaa-user]", "display-message other")
        targets = collect_hook_targets(self.sock)
        self.assertTrue(any(target.target == window_id and target.hook == "pane-bell" for target in targets))
        self.assertTrue(any(target.target == other and target.hook == "pane-exited" for target in targets))
        self.tmux("set-hook", "-uw", "-t", window_id, "pane-bell")
        self.tmux("kill-window", "-t", other)
        merge_hook_targets(self.sock, targets)
        self.assertEqual(self.tmux("show-options", "-Hw", "-t", window_id, "pane-bell").stdout, "")
        self.assertNotIn(other, self.tmux("list-windows", "-a", "-F", "#{window_id}").stdout)
        self._assert_installed_hooks_once()
        self.assertNotIn(other, self.tmux("show-options", "-s").stdout)

    def test_linked_window_runs_mark_and_ack_once(self):
        log = Path(self.tmp.name) / "hook-log.txt"
        window_id = self._format("alpha:0", "#{window_id}")
        self.tmux("respawn-pane", "-k", "-t", window_id, "sh")
        caller = self._format(window_id, "#{pane_id}")
        other = self.tmux(
            "split-window",
            "-d",
            "-t",
            caller,
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()
        user = "run-shell " + shlex.quote(f"printf '%s\\n' user >> {shlex.quote(str(log))}")
        ack = "run-shell " + shlex.quote(f"printf '%s\\n' ack >> {shlex.quote(str(log))}")
        shadow = "run-shell " + shlex.quote(f"printf '%s\\n' global >> {shlex.quote(str(log))}")
        self.tmux("set-hook", "-w", "-t", window_id, "pane-bell[aaa-user]", user)
        self.tmux("set-hook", "-w", "-t", window_id, "window-pane-changed[aaa-user]", ack)
        self.tmux("set-hook", "-g", "pane-bell[zzz-shadow]", shadow)
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        run_lifecycle("install")
        listed = self.tmux("list-windows", "-a", "-F", "#{window_id}").stdout.splitlines()
        self.assertGreaterEqual(listed.count(window_id), 2)
        self.assertEqual(
            self.tmux("show-hooks", "-w", "-t", window_id, "pane-bell").stdout.count("[tmux-goto]"),
            1,
        )
        self.tmux("send-keys", "-t", other, "printf '\\a'", "Enter")
        self._wait_until(lambda: other in read_pending_bells(self.sock) and log.is_file())
        self.assertEqual(log.read_text().splitlines(), ["user"])
        self._attach(80, 24)
        self.tmux("select-pane", "-t", other)
        self._wait_until(
            lambda: other not in read_pending_bells(self.sock)
            and log.read_text().splitlines().count("ack") >= 1
        )
        self.assertEqual(log.read_text().splitlines().count("ack"), 1)
        self.assertNotIn("global", log.read_text())
        self.assertNotIn(caller, read_pending_bells(self.sock))

    def test_orphan_cleanup_follows_the_candidate_list(self):
        run_lifecycle("install")
        self.tmux("respawn-pane", "-k", "-t", "alpha:0", "sh")
        living = self._format("alpha:0", "#{pane_id}")
        doomed = self.tmux(
            "split-window",
            "-d",
            "-t",
            living,
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        detached = self._format("beta:", "#{pane_id}")
        self.tmux("new-window", "-d", "-t", "alpha:", "-n", "stay", "--", "sh")
        stayed = self._format("alpha:stay", "#{pane_id}")
        self.tmux("set-option", "-w", "-t", "alpha:stay", "remain-on-exit", "on")
        self.tmux("send-keys", "-t", stayed, "exit", "Enter")
        self._wait_until(lambda: self._format(stayed, "#{pane_dead}") == "1")
        modal = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-s",
            "default",
            "-B",
            "single",
            "-x",
            "40",
            "-y",
            "10",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            living,
            "--",
            "sleep",
            "600",
        ).stdout.strip()
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        for pane_id in (living, doomed, detached, stayed, modal):
            self.tmux("set-option", "-s", f"@goto-bell-{pane_id}", "1")
        self.tmux("kill-pane", "-t", doomed)
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{doomed}").stdout, "1\n")
        self.assertNotIn(doomed, self._pane_ids())
        candidates = bell_pane_ids(self.tmux("show-options", "-s").stdout)
        self.assertIn(doomed, candidates)
        self.assertIn(living, candidates)
        created = self.tmux(
            "split-window",
            "-d",
            "-t",
            living,
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()
        self.tmux("set-option", "-s", f"@goto-bell-{created}", "1")
        cleanup_orphan_bells(self.sock, candidates)
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{doomed}").stdout, "")
        for pane_id in (living, detached, stayed, modal, created):
            self.assertEqual(
                self.tmux("show-options", "-sqv", f"@goto-bell-{pane_id}").stdout,
                "1\n",
                pane_id,
            )
            self.assertIn(pane_id, self._pane_ids())
        cleanup_orphan_bells(self.sock, candidates)
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{created}").stdout, "1\n")
        self.assertEqual(self.tmux("show-options", "-s").stdout.count(f"@goto-bell-{living}"), 1)

        exited = self.tmux(
            "split-window",
            "-d",
            "-t",
            living,
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()
        self.tmux("set-option", "-s", f"@goto-bell-{exited}", "1")
        self.tmux("send-keys", "-t", exited, "exit", "Enter")
        self._wait_until(
            lambda: exited not in self._pane_ids()
            and self.tmux("show-options", "-sqv", f"@goto-bell-{exited}", check=False).stdout == ""
        )
        closed = self.tmux(
            "new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh",
        ).stdout.strip()
        self.tmux("send-keys", "-t", closed, "printf '\\a'", "Enter")
        self._wait_until(lambda: closed in read_pending_bells(self.sock))
        # A removed termination hook is recovered by the real entrypoint.
        self.tmux("set-hook", "-gu", "pane-exited[tmux-goto]")
        self.tmux("kill-window", "-t", closed)
        self.assertNotIn(closed, self._pane_ids())
        installed = subprocess.run([str(ROOT / "goto.tmux")], capture_output=True, text=True, env=self.env)
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        self.assertNotIn(closed, read_pending_bells(self.sock))
        for pane_id in (living, detached, stayed, modal, created):
            self.assertIn(pane_id, read_pending_bells(self.sock))

    def test_install_reload_picker_and_restart_clear_only_dead_bells(self):
        self.tmux("respawn-pane", "-k", "-t", "alpha:0", "sh")
        living = self._format("alpha:0", "#{pane_id}")
        self.tmux("set-option", "-s", f"@goto-bell-{living}", "1")
        self.tmux("set-option", "-s", "@goto-bell-%999", "1")
        run_lifecycle("install")
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{living}").stdout, "1\n")
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-bell-%999").stdout, "")
        run_lifecycle("install")
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{living}").stdout, "1\n")
        missed = self.tmux(
            "split-window",
            "-d",
            "-t",
            living,
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sh",
        ).stdout.strip()
        self.tmux("set-option", "-s", f"@goto-bell-{missed}", "1")
        self.tmux("kill-pane", "-t", missed)
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{missed}").stdout, "1\n")
        run_lifecycle("install")
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{missed}").stdout, "")
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{living}").stdout, "1\n")

        self.tmux("set-option", "-s", "@goto-bell-%998", "1")
        run_lifecycle("open")
        modal = self._wait_modal()
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@goto-bell-%998").stdout == "")
        self.assertEqual(self.tmux("show-options", "-sqv", f"@goto-bell-{living}").stdout, "1\n")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())

        run_lifecycle("uninstall")
        self._assert_hooks_not_installed()
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        run_lifecycle("install")
        self._assert_installed_hooks_once()
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout.count("tmux-goto.py"), 1)

        subprocess.run(
            ["tmux", "-S", self.sock, "kill-server"],
            capture_output=True,
            env=self.env,
            check=False,
        )
        restarted = subprocess.run(
            [
                "tmux",
                "-S",
                self.sock,
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "alpha",
                "-x",
                "80",
                "-y",
                "24",
                "--",
                "sleep",
                "600",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        os.environ["TMUX"] = self._server_tmux_env()
        self.env["TMUX"] = os.environ["TMUX"]
        self._assert_hooks_not_installed()
        self.assertEqual(self.tmux("show-options", "-sqv", "@goto-runtime-key").stdout, "")
        self.assertNotIn("@goto-bell-", self.tmux("show-options", "-s").stdout)
        run_lifecycle("install")
        self._assert_installed_hooks_once()
        self.assertEqual(self.tmux("list-keys", "-T", "prefix").stdout.count("tmux-goto.py"), 1)


if __name__ == "__main__":
    unittest.main()
