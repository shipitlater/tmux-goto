"""Release bytes through HTTPS bootstrap and an isolated Rust runtime."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import time
import unittest

import test_binary_install as download_fixture
from test_install import ROOT, REAL_TMUX, ServerCase, copy_external_source, copy_plugin


class ReleaseBootstrapTest(ServerCase):
    def test_release_download_install_and_runtime_without_python_or_rust(self):
        fixture = download_fixture.BinaryInstallTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        version = (ROOT / "VERSION").read_text().strip()
        assets = Path(os.environ.get("TMUX_GOTO_RELEASE_ASSETS", ROOT / "dist"))
        asset = download_fixture.host_asset()
        payload = (assets / asset).read_bytes()
        sums = (assets / "SHA256SUMS").read_bytes()
        self.assertIn(f"{hashlib.sha256(payload).hexdigest()}  {asset}\n".encode(), sums)
        stage = fixture.stage_download("real-release", version=version)
        stage.binary.unlink()
        shutil.copy2(ROOT / "goto.tmux", stage.root / "goto.tmux")
        shutil.copytree(ROOT / "sounds", stage.root / "sounds")
        server, cert = fixture.start_https("normal", sums, payload)
        env = fixture.real_curl_env(stage, server, cert, trust=True)
        started = time.monotonic()
        result = subprocess.run(
            [str(stage.root / "goto.tmux")], env=env,
            cwd=fixture.other_cwd(), capture_output=True, text=True, timeout=40,
        )
        elapsed = time.monotonic() - started
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(stage.binary.read_bytes(), payload)
        self.assertEqual(download_fixture.leftovers(stage.root), [])
        self.assertEqual(len(server.paths), 2)
        self._assert_installed_hooks_once()
        print(json.dumps({"first_download_and_install_seconds": elapsed,
                          "version": version, "asset": asset}), flush=True)

        runtime = Path(self.tmp.name) / "runtime"
        runtime.mkdir()
        tools = ("sh", "dirname", "cat", "cmp", "mkdir", "mv", "rm", "rmdir",
                 "ps", "awk", "sed", "sleep", "date", "od", "tr", "stat", "ls", "tmux")
        for name in tools:
            tool = shutil.which(name)
            self.assertIsNotNone(tool, name)
            (runtime / name).symlink_to(tool)
        player_log = Path(self.tmp.name) / "player.log"
        download_fixture.write_exe(
            runtime / "pw-play", '#!/bin/sh\nprintf "%s\\n" "$1" >> "$PLAYER_LOG"\n',
        )
        env.update(PATH=str(runtime), TMUX_GOTO_SOUND_SYSTEM="Linux",
                   TMUX_GOTO_AUDIO_LOCK_DIRECTORY=str(Path(self.tmp.name) / "audio-locks"),
                   PLAYER_LOG=str(player_log))
        for name in ("python3", "python", "cargo", "rustc", "git", "curl", "shasum", "sha256sum"):
            self.assertIsNone(shutil.which(name, path=env["PATH"]), name)
        for name in ("PATH", "TMUX_GOTO_SOUND_SYSTEM", "TMUX_GOTO_AUDIO_LOCK_DIRECTORY", "PLAYER_LOG"):
            self.tmux("set-environment", "-g", name, env[name])
        result = subprocess.run([str(stage.root / "goto.tmux")], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(len(server.paths), 2, "matching binary must skip downloads")
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "m", "r")
        self._wait_capture(modal, "Goto hooks removed on this server.")
        self.tmux("send-keys", "-t", modal, "i")
        self._wait_capture(modal, "Goto hooks installed on this server.")
        self.tmux("send-keys", "-t", modal, "q", "q")
        self._wait_until(lambda: modal not in self._pane_ids())
        self.tmux("set-option", "-g", "@goto-bell-sound", "on")
        pid = self._format("alpha:0", "#{pid}")
        sound = subprocess.run([str(stage.binary), "sound", "--socket", self.sock,
                                "--server-pid", pid], env=env,
                               capture_output=True, text=True, timeout=5)
        self.assertEqual((sound.returncode, sound.stdout, sound.stderr), (0, "", ""))
        self.assertEqual(player_log.read_text(), str(stage.root / "sounds" / "bell.wav") + "\n")


@unittest.skipUnless(os.environ.get("TMUX_GOTO_PREVIOUS_ASSETS"),
                     "set TMUX_GOTO_PREVIOUS_ASSETS to a different validated release")
class TpmUpgradeTest(ServerCase):
    def test_real_tpm_upgrade_clean_reinstall_and_python_rollback(self):
        fixture = download_fixture.BinaryInstallTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        assets = Path(os.environ.get("TMUX_GOTO_RELEASE_ASSETS", ROOT / "dist"))
        previous = Path(os.environ["TMUX_GOTO_PREVIOUS_ASSETS"])
        asset = download_fixture.host_asset()
        old_version = subprocess.check_output([str(previous / asset), "--version"], text=True).strip()
        version = (ROOT / "VERSION").read_text().strip()
        self.assertNotEqual(old_version, version)
        stage = fixture.stage_download("tpm-release", version=old_version)
        server, cert = fixture.start_https("normal", (previous / "SHA256SUMS").read_bytes(),
                                          (previous / asset).read_bytes())
        base = Path(self.tmp.name)
        upstream, plugins, home, tpm = (base / name for name in ("upstream", "plugins", "home", "tpm"))
        home.mkdir()
        (home / "config").mkdir()
        plugins.mkdir()
        kept_plugin = plugins / "kept-plugin"
        kept_plugin.mkdir()
        (kept_plugin / "sentinel").write_text("other plugin state\n")
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "init", "-q", str(kept_plugin)],
                       check=True, capture_output=True)
        copy_plugin(upstream)
        shutil.rmtree(upstream / "bin")
        (upstream / ".gitignore").write_text("bin/\n")
        (upstream / "VERSION").write_text(old_version + "\n")

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-C", str(upstream), *args], text=True, stderr=subprocess.PIPE,
            ).strip()

        git("init", "-b", "main")
        git("add", ".")
        git("commit", "-m", "Previous validated release")
        old_commit = git("rev-parse", "HEAD")
        tpm_commit = copy_external_source(tpm, "TMUX_GOTO_TPM_SOURCE", "https://github.com/tmux-plugins/tpm.git")
        canonical = "https://github.com/shipitlater/tmux-goto"
        env = fixture.real_curl_env(stage, server, cert, trust=True)
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), TERM=self.env["TERM"],
                   GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{upstream}.insteadOf",
                   GIT_CONFIG_VALUE_0=canonical)
        wrapper = fixture.stub_dir() / "tmux"
        wrapper.write_text(
            "#!/bin/sh\nexpect=\nfor arg do\n"
            f"  if [ \"$expect\" = socket ] && [ \"$arg\" != {shlex.quote(self.sock)} ]; then exit 1; fi\n"
            "  if [ \"$expect\" = config ] && [ \"$arg\" != /dev/null ]; then exit 1; fi\n"
            "  expect=\n  case \"$arg\" in -S) expect=socket ;; -f) expect=config ;; -L) exit 1 ;; esac\ndone\n"
            f"exec {shlex.quote(REAL_TMUX)} -S {shlex.quote(self.sock)} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        self.env.update(env)
        self.tmux("set-environment", "-g", "TMUX_PLUGIN_MANAGER_PATH", str(plugins) + "/")
        for name in ("HOME", "XDG_CONFIG_HOME", "PATH", "CURL_LOG", "CURL_PORT", "REAL_CURL",
                     "CURL_CA_BUNDLE", "SSL_CERT_FILE", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
            self.tmux("set-environment", "-g", name, env[name])
        conf = home / ".tmux.conf"

        def configure(enabled):
            lines = [f'set-environment -g TMUX_PLUGIN_MANAGER_PATH "{plugins}/"',
                     "set -g @plugin 'kept-plugin'"]
            if enabled:
                lines.append(f"set -g @plugin '{canonical}'")
            lines.append(f'run-shell "{tpm / "tpm"}"')
            conf.write_text("\n".join(lines) + "\n")

        def manager(action, *args):
            result = subprocess.run([str(tpm / "bin" / action), *args], env=self.env,
                                    capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

        installed = plugins / "tmux-goto"

        def load(expected):
            self.tmux("source-file", str(conf))
            self._wait_until(lambda: (installed / "bin" / "tmux-goto").exists() and
                             subprocess.check_output([str(installed / "bin" / "tmux-goto"), "--version"],
                                                     text=True).strip() == expected,
                             timeout=35, message=lambda: repr(server.paths))
            self._wait_until(lambda: "[tmux-goto]" in self.tmux("show-hooks", "-gw", "pane-bell").stdout)

        def picker():
            os.write(self.master, b"\x02\t")
            modal = self._wait_modal()
            self._wait_capture(modal, "j/k: row")
            self.tmux("send-keys", "-t", modal, "q")
            self._wait_until(lambda: modal not in self._pane_ids())

        configure(True)
        install_output = manager("install_plugins")
        self.assertTrue((installed / "goto.tmux").exists(), install_output)
        self.assertFalse((installed / "bin").exists(), "TPM clone must not contain a binary")
        load(old_version)
        self.assertEqual((installed / "bin" / "tmux-goto").read_bytes(), (previous / asset).read_bytes())
        self._attach(120, 40)
        picker()
        self.tmux("set-hook", "-g", "pane-bell[user]", "set-option -s @user-hook kept")
        self.tmux("set-option", "-g", "@user-option", "kept")
        self.tmux("bind-key", "-T", "prefix", "g", "display-message", "user-key")
        (upstream / "VERSION").write_text(version + "\n")
        git("add", "VERSION")
        git("commit", "-m", "Next validated release")
        new_commit = git("rev-parse", "HEAD")
        self.assertIn("update success", manager("update_plugins", "tmux-goto"))
        checkout = subprocess.check_output(["git", "-C", str(installed), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(checkout, new_commit)
        self.assertEqual((installed / "VERSION").read_text().strip(), version)
        self.assertEqual((installed / "bin" / "tmux-goto").read_bytes(), (previous / asset).read_bytes())
        server.sums, server.payload = (assets / "SHA256SUMS").read_bytes(), (assets / asset).read_bytes()
        load(version)
        self.assertEqual((installed / "bin" / "tmux-goto").read_bytes(), (assets / asset).read_bytes())
        self.assertEqual(download_fixture.leftovers(installed), [])
        downloads = len(server.paths)
        load(version)
        self.assertEqual(len(server.paths), downloads)
        picker()
        configure(False)
        manager("clean_plugins")
        self.assertFalse(installed.exists())
        self.assertEqual((kept_plugin / "sentinel").read_text(), "other plugin state\n")
        self.assertIn(str(installed), self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        self._assert_installed_hooks_once()
        pid = self._format("alpha:0", "#{pid}")
        subprocess.run([str(ROOT / "goto-hooks"), "remove", "--socket", self.sock,
                        "--server-pid", pid], env=self.env, check=True, capture_output=True)
        self._assert_hooks_not_installed()
        self.assertIn("[user]", self.tmux("show-hooks", "-g", "pane-bell").stdout)
        subprocess.run([sys.executable, "-B", str(ROOT / "tmux-goto.py"), "install"],
                       env=self.env, check=True, capture_output=True)
        self.assertIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        picker()
        configure(True)
        manager("install_plugins")
        load(version)
        picker()
        runtime = base / "runtime"
        runtime.mkdir()
        for tool in ("sh", "bash", "dirname", "basename", "cat", "cmp", "mkdir", "mv", "rm",
                     "rmdir", "ps", "awk", "sed", "sleep", "date", "od", "tr", "stat", "ls",
                     "find", "cut", "grep", "sort", "head", "xargs", "wc", "tput"):
            (runtime / tool).symlink_to(shutil.which(tool))
        shutil.copy2(wrapper, runtime / "tmux")
        self.env["PATH"] = str(runtime)
        self.tmux("set-environment", "-g", "PATH", self.env["PATH"])
        for tool in ("python3", "cargo", "rustc", "git", "curl"):
            self.assertIsNone(shutil.which(tool, path=self.env["PATH"]))
        load(version)
        picker()
        self.assertEqual(len(server.paths), downloads + 2, "reinstall downloads once; cached TPM reload does not")
        self.assertIn("user-key", self.tmux("list-keys", "-T", "prefix", "g").stdout)
        self.assertEqual(self.tmux("show-options", "-gqv", "@user-option").stdout, "kept\n")
        self.assertIn("[user]", self.tmux("show-hooks", "-g", "pane-bell").stdout)
        self.assertEqual((kept_plugin / "sentinel").read_text(), "other plugin state\n")
        print(json.dumps({"tpm_commit": tpm_commit, "previous_version": old_version,
                          "version": version, "fixture_commits": [old_commit, new_commit],
                          "https_requests": len(server.paths)}), flush=True)
