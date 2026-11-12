"""Fake audio players and actual hooks on owned temporary tmux servers."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from test_install import ROOT, ServerCase, copy_plugin
from tmux_goto import sound
from tmux_goto.tmux import _tmux_quote
from tmux_goto.bell import read_pending_bells
from tmux_goto.config import AudioSettings, BUNDLED_SOUND
from tmux_goto.focus import pane_has_focused_client


FAKE_PLAYER = r'''
import json, os, pathlib, signal, subprocess, sys, time
control = json.loads(pathlib.Path(os.environ["FAKE_CONTROL"]).read_text())
name = pathlib.Path(sys.argv[0]).name
behavior = control.get(name, {})
null = os.stat(os.devnull)
extra = []
for fd in range(3, 256):
    try:
        os.fstat(fd)
        extra.append(fd)
    except OSError:
        pass
event = {"name": name, "argv": sys.argv[1:], "pid": os.getpid(),
         "parent": os.getppid(), "extra_fds": extra,
         "tmpdir": os.environ.get("TMPDIR"),
         "stdio_detached": all(os.fstat(fd).st_rdev == null.st_rdev for fd in (0, 1, 2)),
         "stdin_eof": os.read(0, 1) == b""}
if os.environ.get("SOUND_SOCKET") and os.environ.get("SOUND_PANE"):
    event["mark"] = subprocess.run(
        [os.environ["REAL_TMUX"], "-S", os.environ["SOUND_SOCKET"],
         "show-options", "-sqv", "@goto-bell-" + os.environ["SOUND_PANE"]],
        capture_output=True, text=True).stdout.strip()
fd = os.open(os.environ["FAKE_LOG"], os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
os.write(fd, (json.dumps(event) + "\n").encode())
os.close(fd)
print("player stdout must stay detached", flush=True)
print("player stderr must stay detached", file=sys.stderr, flush=True)
if behavior.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if behavior.get("release"):
    while not pathlib.Path(behavior["release"]).exists():
        time.sleep(0.01)
time.sleep(behavior.get("delay", 0))
sys.exit(behavior.get("exit", 0))
'''


def install_fake_players(directory: Path) -> None:
    directory.mkdir()
    for name in ("pw-play", "paplay", "aplay"):
        player = directory / name
        player.write_text(f"#!{sys.executable}\n" + FAKE_PLAYER)
        player.chmod(0o755)


def events(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class SoundTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="goto-audio-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        install_fake_players(self.bin)
        self.control = self.base / "control.json"
        self.control.write_text("{}")
        self.log = self.base / "players.jsonl"
        self.audio = self.base / "bell ' \" #{pid} $(touch injected).wav"
        self.audio.write_bytes(BUNDLED_SOUND.read_bytes())
        self.env = os.environ.copy()
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)
        self.env.update(
            PATH=str(self.bin),
            FAKE_CONTROL=str(self.control),
            FAKE_LOG=str(self.log),
            PYTHONPATH=str(ROOT),
            HOME=str(self.base),
            TMPDIR=str(self.base),
        )
        self.runner = self.base / "worker.py"
        self.runner.write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "from tmux_goto import sound\n"
            "from tmux_goto.cli import main\n"
            "from tmux_goto.config import AudioSettings\n"
            "sound.platform.system = lambda: 'Linux'\n"
            "sound._require_server = lambda socket, pid: socket\n"
            "sound.load_playback_audio = lambda socket: AudioSettings(True, os.environ['AUDIO_FILE'])\n"
            "sound.PLAYBACK_TIMEOUT = float(os.environ.get('AUDIO_TIMEOUT', '10'))\n"
            "sound._LOCK_DIRECTORY = Path(os.environ['AUDIO_LOCK_DIRECTORY'])\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )
        self.env["AUDIO_FILE"] = str(self.audio)
        self.env["AUDIO_LOCK_DIRECTORY"] = str(self.base / f"tmux-goto-audio-{os.getuid()}")
        self.workers: list[subprocess.Popen] = []
        self.addCleanup(self._cleanup_workers)

    def _cleanup_workers(self):
        for worker in self.workers:
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=3)
        for event in events(self.log):
            self._wait(lambda: not process_exists(event["pid"]))

    def _wait(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail("timed out waiting for the fake audio player")

    def _start(self, socket="/owned/server.sock", pid=123, **env):
        worker = subprocess.Popen(
            [sys.executable, "-B", str(self.runner), "sound", "--socket", socket,
             "--server-pid", str(pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=self.base, env={**self.env, **env},
            start_new_session=True,
        )
        self.workers.append(worker)
        return worker

    def _run(self, **kwargs):
        worker = self._start(**kwargs)
        out, err = worker.communicate(timeout=3)
        return worker.returncode, out, err

    def test_bundle_is_short_uncompressed_pcm(self):
        with wave.open(str(BUNDLED_SOUND), "rb") as audio:
            self.assertEqual(audio.getcomptype(), "NONE")
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getnchannels(), 1)
            self.assertGreaterEqual(audio.getnframes() / audio.getframerate(), 0.2)
            self.assertLessEqual(audio.getnframes() / audio.getframerate(), 0.5)

    def test_macos_uses_the_absolute_system_player(self):
        with patch.object(sound.platform, "system", return_value="Darwin"):
            self.assertEqual(sound._player_commands(), ["/usr/bin/afplay"])

    def test_linux_fallback_stops_at_success_and_passes_one_literal_path(self):
        self.control.write_text(json.dumps({"pw-play": {"exit": 1}}))
        self.assertEqual(self._run(), (0, "", ""))
        played = events(self.log)
        self.assertEqual([event["name"] for event in played], ["pw-play", "paplay"])
        for event in played:
            self.assertEqual(event["argv"], [str(self.audio)])
            self.assertTrue(event["stdio_detached"])
            self.assertTrue(event["stdin_eof"])
            self.assertEqual(event["extra_fds"], [])
        self.assertFalse((self.base / "injected").exists())

    def test_linux_skips_missing_and_unstartable_players(self):
        (self.bin / "pw-play").unlink()
        (self.bin / "paplay").write_text("#!/missing/interpreter\n")
        self.assertEqual(self._run(), (0, "", ""))
        self.assertEqual([event["name"] for event in events(self.log)], ["aplay"])

    def test_all_player_failures_and_missing_players_have_diagnostics(self):
        self.control.write_text(json.dumps({name: {"exit": 3} for name in ("pw-play", "paplay", "aplay")}))
        code, out, err = self._run()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("audio playback failed", err)
        self.assertEqual([event["name"] for event in events(self.log)], ["pw-play", "paplay", "aplay"])
        for player in self.bin.iterdir():
            player.unlink()
        code, out, err = self._run()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no audio player found", err)

    def test_missing_directory_fifo_and_unreadable_files_fail_before_playback(self):
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        unreadable = self.base / "unreadable.wav"
        unreadable.write_bytes(b"not readable")
        unreadable.chmod(0)
        paths = [self.base / "missing.wav", self.base, fifo]
        if os.getuid() != 0:
            paths.append(unreadable)
        for path in paths:
            with self.subTest(path=path):
                code, out, err = self._run(AUDIO_FILE=str(path))
                self.assertEqual((code, out), (1, ""))
                self.assertIn("sound file", err)
        self.assertEqual(events(self.log), [])

    def test_lock_drops_overlaps_and_distinguishes_socket_and_server_pid(self):
        release = self.base / "release"
        self.control.write_text(json.dumps({"pw-play": {"release": str(release)}}))
        first = self._start()
        self._wait(lambda: len(events(self.log)) == 1)
        self.assertEqual(self._run(), (0, "", ""))
        self.assertEqual(len(events(self.log)), 1)
        other_server = self._start(pid=124)
        other_socket = self._start(socket="/owned/other.sock")
        self._wait(lambda: len(events(self.log)) == 3)
        locks = list(self.base.glob("tmux-goto-audio-*/*.lock"))
        self.assertEqual(len(locks), 3)
        inodes = {path: path.stat().st_ino for path in locks}
        self.assertEqual(stat.S_IMODE(locks[0].parent.stat().st_mode), 0o700)
        self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in locks))
        release.touch()
        for worker in (first, other_server, other_socket):
            self.assertEqual(worker.communicate(timeout=3), ("", ""))
            self.assertEqual(worker.returncode, 0)
        self.assertEqual(self._run(), (0, "", ""))
        self.assertEqual({path: path.stat().st_ino for path in locks}, inodes)

    def test_fallbacks_share_one_timeout_and_reap_the_player(self):
        self.control.write_text(json.dumps({
            "pw-play": {"delay": 0.8, "exit": 1},
            "paplay": {"delay": 30, "ignore_term": True},
        }))
        started = time.monotonic()
        code, out, err = self._run(AUDIO_TIMEOUT="2")
        elapsed = time.monotonic() - started
        self.assertEqual((code, out), (1, ""))
        self.assertIn("timed out after 2 seconds", err)
        self.assertLess(elapsed, 2.5)
        played = events(self.log)
        self.assertEqual([event["name"] for event in played], ["pw-play", "paplay"])
        self.assertTrue(all(not process_exists(event["pid"]) for event in played))
        self.control.write_text("{}")
        self.assertEqual(self._run(), (0, "", ""))

    def test_sigkill_worker_stops_and_reaps_player_before_reusing_lock(self):
        self.control.write_text(json.dumps({"pw-play": {"delay": 30, "ignore_term": True}}))
        worker = self._start()
        self._wait(lambda: len(events(self.log)) == 1)
        player = events(self.log)[0]
        self.assertTrue(process_exists(player["pid"]))
        worker.kill()
        self.assertEqual(worker.communicate(timeout=3), ("", ""))
        self.assertEqual(worker.returncode, -signal.SIGKILL)
        self._wait(lambda: not process_exists(player["pid"]))
        self.control.write_text("{}")
        self.assertEqual(self._run(), (0, "", ""))
        self.assertEqual(len(events(self.log)), 2)
        self.assertEqual(len(list(self.base.glob("tmux-goto-audio-*/*.lock"))), 1)

    def test_worker_process_group_signal_preserves_the_cleanup_owner(self):
        self.control.write_text(json.dumps({"pw-play": {"delay": 30}}))
        worker = self._start()
        self._wait(lambda: len(events(self.log)) == 1)
        player = events(self.log)[0]
        self.assertNotEqual(os.getpgid(player["parent"]), os.getpgid(worker.pid))
        os.killpg(worker.pid, signal.SIGTERM)
        self.assertEqual(worker.communicate(timeout=3), ("", ""))
        self.assertEqual(worker.returncode, -signal.SIGTERM)
        self._wait(lambda: not process_exists(player["pid"]))
        self.control.write_text("{}")
        self.assertEqual(self._run(), (0, "", ""))

    def test_repeated_success_and_failure_do_not_leak_worker_descriptors(self):
        def open_fds():
            found = set()
            for fd in range(3, 256):
                try:
                    os.fstat(fd)
                    found.add(fd)
                except OSError:
                    pass
            return found

        before = open_fds()
        with (
            patch.object(sound, "_require_server", side_effect=lambda socket, pid: socket),
            patch.object(sound, "load_playback_audio", return_value=AudioSettings(True, str(self.audio))),
            patch.object(sound.platform, "system", return_value="Linux"),
            patch.object(sound, "_LOCK_DIRECTORY", Path(self.env["AUDIO_LOCK_DIRECTORY"])),
            patch.dict(os.environ, self.env),
        ):
            sound.play_sound("/owned/server.sock", 123)
            self.control.write_text(json.dumps({name: {"exit": 1} for name in ("pw-play", "paplay", "aplay")}))
            with self.assertRaises(sound.SoundError):
                sound.play_sound("/owned/server.sock", 123)
        self.assertEqual(open_fds(), before)


class AudioHookTest(ServerCase):
    def _socket_path(self):
        # macOS's default temporary root leaves too little sockaddr_un space.
        self.socket_tmp = tempfile.TemporaryDirectory(prefix="goto-s-", dir="/tmp")
        self.addCleanup(self.socket_tmp.cleanup)
        return str(Path(self.socket_tmp.name) / "s,'\"\\$MARK${MARK}#{pid}##{pid}#(printf x)")

    def setUp(self):
        super().setUp()
        self.base = Path(self.tmp.name)
        self.bin = self.base / "bin"
        install_fake_players(self.bin)
        self.control = self.base / "control.json"
        self.control.write_text("{}")
        self.log = self.base / "players.jsonl"
        self.requests = self.base / "requests.jsonl"
        self.audio = self.base / "sound ' \" \\n\\t\\101\\u0041 $MARK${MARK} #{pid} ##{pid} #(printf x) $(touch injected).wav"
        self.audio.write_bytes(BUNDLED_SOUND.read_bytes())
        self.plugin = self.base / "plugin ' \" \\n\\t\\101\\u0041 $MARK${MARK} ~ #{pid} ##{pid} #(printf x) `printf x` $(printf x);,"
        copy_plugin(self.plugin)
        # Observe completed CLI requests without replacing Rust sound behavior.
        self.native = self.plugin / "native-tmux-goto"
        shutil.copy2(self.plugin / "bin" / "tmux-goto", self.native)
        self.observer = (
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            f"result = subprocess.run([{str(self.native)!r}, *sys.argv[1:]])\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'sound':\n"
            "    fd = os.open(os.environ['SOUND_REQUESTS'], os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)\n"
            "    os.write(fd, (json.dumps({'code': result.returncode, 'argv': sys.argv[1:]}) + '\\n').encode())\n"
            "    os.close(fd)\n"
            "sys.exit(result.returncode)\n"
        )
        self.env.update(
            HOME=str(self.base), TMPDIR=str(self.base),
            PATH=str(self.bin) + os.pathsep + self.env["PATH"],
            FAKE_CONTROL=str(self.control), FAKE_LOG=str(self.log),
            SOUND_SOCKET=self.sock, REAL_TMUX=shutil.which("tmux"), SOUND_REQUESTS=str(self.requests),
            TMUX_GOTO_SOUND_SYSTEM="Linux",
            MARK="expanded",
        )
        for name in ("HOME", "TMPDIR", "PATH", "FAKE_CONTROL", "FAKE_LOG", "SOUND_SOCKET", "REAL_TMUX", "SOUND_REQUESTS", "MARK", "TMUX_GOTO_SOUND_SYSTEM"):
            self.tmux("set-environment", "-g", name, self.env[name])
        self.pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        self.server_pids = {self.pid}
        self.lock_sockets = {self.sock, self.tmux("display-message", "-p", "#{socket_path}").stdout[:-1]}
        self.tmux("set-option", "-g", "@goto-bell-sound", "on")
        self.tmux("set-option", "-g", "@goto-bell-sound-file", str(self.audio))
        self._install()
        self.addCleanup(self._cleanup_audio)

    def _cleanup_audio(self):
        self.control.write_text("{}")
        self.tmux("kill-server", check=False)
        for event in events(self.log):
            try:
                os.kill(event["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        # Only remove this fixture's socket/PID locks, after its server and
        # player have stopped. Other requests in the shared root stay intact.
        for pid, socket_path in ((pid, path) for pid in self.server_pids for path in self.lock_sockets):
            identity = hashlib.sha256(os.fsencode(socket_path) + b"\0" + pid.encode()).hexdigest()
            path = sound._LOCK_DIRECTORY / f"{identity}.lock"

            def remove_owned_lock():
                try:
                    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
                except FileNotFoundError:
                    return True
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
                    path.unlink()
                    return True
                finally:
                    os.close(fd)

            self._wait_until(remove_owned_lock, timeout=3)

    def _install(self):
        shutil.copy2(self.native, self.plugin / "bin" / "tmux-goto")
        result = subprocess.run(
            [str(self.plugin / "goto.tmux")],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        entry = self.plugin / "bin" / "tmux-goto"
        entry.write_text(self.observer)
        entry.chmod(0o755)

    def _sound(self, pid=None):
        return subprocess.run(
            [str(self.plugin / "bin" / "tmux-goto"), "sound",
             "--socket", self.sock, "--server-pid", self.pid if pid is None else pid],
            capture_output=True, text=True, env=self.env, timeout=3,
        )

    def _bell_pane(self, session="alpha"):
        pane = self.tmux(
            "new-window", "-t", session + ":", "-d", "-P", "-F", "#{pane_id}", "--", "sh"
        ).stdout.strip()
        self.env["SOUND_PANE"] = pane
        self.tmux("set-environment", "-g", "SOUND_PANE", pane)
        return pane

    def _ring(self, pane):
        self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane in read_pending_bells(self.sock))

    def test_actual_hook_marks_first_keeps_input_responsive_and_drops_overlap(self):
        pane = self._bell_pane()
        release = self.base / "release"
        self.control.write_text(json.dumps({"pw-play": {"release": str(release)}}))
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self._ring(pane)
        self._wait_until(lambda: len(events(self.log)) == 1)
        self.assertEqual(events(self.log)[0]["mark"], "1")
        self.assertEqual(events(self.log)[0]["argv"], [str(self.audio)])
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) == 1)
        other = self.tmux(
            "split-window", "-d", "-t", pane, "-P", "-F", "#{pane_id}", "--", "sh"
        ).stdout.strip()
        self._ring(other)
        self._wait_until(lambda: len(events(self.requests)) == 2)
        barrier = self.base / "barrier"
        self.tmux("send-keys", "-t", pane, "printf ready > " + shlex.quote(str(barrier)), "Enter")
        self._wait_until(barrier.exists)
        self.tmux("send-keys", "-t", modal, "/", "s", "h")
        self._wait_capture(modal, "/ sh")
        self.assertEqual(len(events(self.log)), 1)
        self.assertIn(pane, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_mode}").stdout.strip(), "")
        release.touch()
        self._wait_until(lambda: not process_exists(events(self.log)[0]["pid"]))
        self.tmux("send-keys", "-t", modal, "C-c")
        self._wait_until(lambda: modal not in self._pane_ids())
        self.assertIn(pane, read_pending_bells(self.sock))
        self.assertFalse((self.base / "injected").exists())

    def test_sessions_and_direct_requests_share_lock_across_tmpdirs(self):
        roots = [self.base / name for name in ("alpha-tmp", "beta-tmp", "direct-tmp")]
        for root in roots:
            root.mkdir()
        self.tmux("set-environment", "-t", "alpha", "TMPDIR", str(roots[0]))
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        self.tmux("set-environment", "-t", "beta", "TMPDIR", str(roots[1]))
        alpha = self._bell_pane("alpha")
        beta = self._bell_pane("beta")
        self.env["TMPDIR"] = str(roots[2])
        release = self.base / "release"
        self.control.write_text(json.dumps({"pw-play": {"release": str(release)}}))
        try:
            self._ring(alpha)
            self._wait_until(lambda: len(events(self.log)) == 1)
            self.assertEqual(events(self.log)[0]["tmpdir"], str(roots[0]))
            self._ring(beta)
            self._wait_until(lambda: len(events(self.requests)) == 1 or len(events(self.log)) > 1)
            self.assertEqual(len(events(self.log)), 1, "different session TMPDIR bypassed the server lock")
            direct = self._sound()
            self.assertEqual((direct.returncode, direct.stderr), (0, ""))
            self.assertEqual(len(events(self.log)), 1)
        finally:
            release.touch()
        self._wait_until(lambda: not process_exists(events(self.log)[0]["pid"]))

        release.unlink()
        direct = subprocess.Popen(
            [str(self.plugin / "bin" / "tmux-goto"), "sound",
             "--socket", self.sock, "--server-pid", self.pid],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env,
        )
        try:
            self._wait_until(lambda: len(events(self.log)) == 2)
            self.assertEqual(events(self.log)[1]["tmpdir"], str(roots[2]))
            completed = len(events(self.requests))
            self._ring(alpha)
            self._wait_until(lambda: len(events(self.requests)) > completed)
            self.assertEqual(len(events(self.log)), 2)
        finally:
            release.touch()
            output = direct.communicate(timeout=3)
        self.assertEqual((direct.returncode, output), (0, ("", "")))

    def test_literal_hash_paths_reach_global_and_local_audio_hooks(self):
        direct = self._sound()
        self.assertEqual((direct.returncode, direct.stderr), (0, ""))
        self.assertEqual(len(events(self.log)), 1)
        pane = self._bell_pane()
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.assertEqual(len(events(self.log)), 2)
        self.tmux("set-hook", "-w", "-t", pane, "pane-bell[user]", "set-option -s @hash-path-user 1")
        self._install()
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.assertEqual(len(events(self.log)), 3)
        for event in events(self.log):
            self.assertEqual(event["argv"], [str(self.audio)])
        for index, request in enumerate(events(self.requests)):
            expected = ["sound", "--socket", self.sock, "--server-pid", self.pid]
            if index:
                expected += ["--pane", pane]
            self.assertEqual(request["argv"], expected)
        self.assertEqual(self.tmux("show-options", "-sqv", "@hash-path-user").stdout.strip(), "1")

    def test_observed_focus_suppresses_audio_and_mark_without_changing_native_bells(self):
        self.tmux("set-option", "-s", "focus-events", "on")
        pane = self._bell_pane()
        self.tmux("select-window", "-t", pane)
        self._attach(120, 40)
        native = {name: self.tmux("show-options", "-gv", name).stdout
                  for name in ("bell-action", "visual-bell", "monitor-bell")}

        def ring_and_wait(expected_players, expected_mark):
            completed = len(events(self.requests))
            self.tmux("send-keys", "-t", pane, "printf '\\a'", "Enter")
            self._wait_until(lambda: len(events(self.requests)) > completed)
            self.assertEqual(events(self.requests)[-1]["code"], 0)
            self.assertEqual(len(events(self.log)), expected_players)
            self.assertEqual(pane in read_pending_bells(self.sock), expected_mark)

        self.assertFalse(pane_has_focused_client(self.sock, pane))
        ring_and_wait(1, True)
        os.write(self.master, b"\x1b[I")
        self._wait_until(lambda: pane_has_focused_client(self.sock, pane))
        ring_and_wait(1, False)
        os.write(self.master, b"\x1b[O")
        self._wait_until(lambda: not pane_has_focused_client(self.sock, pane))
        ring_and_wait(2, True)
        os.write(self.master, b"\x1b[I")
        self._wait_until(lambda: pane_has_focused_client(self.sock, pane))
        modal = self.tmux("new-pane", "-O", "-t", pane, "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        ring_and_wait(3, True)
        self.tmux("kill-pane", "-t", modal)
        self._wait_until(lambda: pane_has_focused_client(self.sock, pane))
        ring_and_wait(3, False)
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        ring_and_wait(3, False)
        self.tmux("set-option", "-g", "@goto-bell-sound", "on")
        self.tmux("set-option", "-s", "focus-events", "off")
        ring_and_wait(4, True)
        for name, value in native.items():
            self.assertEqual(self.tmux("show-options", "-gv", name).stdout, value)

    def test_tmux_command_arguments_preserve_literal_parser_characters(self):
        values = [
            "$MARK ${MARK}", "~", "~/path", "~root/path", "line\n  # comment\n\t tail",
            "".join(chr(code) for code in range(1, 128)), "한글 경로",
        ]
        for value in values:
            with self.subTest(value=value):
                command = "set-option -s @quote-roundtrip " + _tmux_quote(value)
                self.tmux("if-shell", "-F", "1", command, "")
                result = subprocess.run(
                    ["tmux", "-S", self.sock, "show-options", "-sqv", "@quote-roundtrip"],
                    capture_output=True, env=self.env,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, value.encode() + b"\n")

    def test_socket_aliases_share_one_server_lock(self):
        socket_root = Path(self.socket_tmp.name)
        alias = socket_root / "alias.sock"
        alias.symlink_to(self.sock)
        directory_alias = socket_root / "directory-alias"
        directory_alias.symlink_to(socket_root, target_is_directory=True)
        (socket_root / "subdir").mkdir()
        connections = [
            str(alias), str(directory_alias / Path(self.sock).name),
            str(socket_root / "subdir" / ".." / Path(self.sock).name), "alias.sock",
        ]
        self.lock_sockets.update(connections)
        expected_identity = self.tmux("display-message", "-p", "#{pid}\n#{socket_path}").stdout
        for connection in connections:
            result = subprocess.run(
                ["tmux", "-S", connection, "display-message", "-p", "#{pid}\n#{socket_path}"],
                capture_output=True, text=True, cwd=socket_root, env=self.env,
            )
            self.assertEqual((result.returncode, result.stdout), (0, expected_identity))
        release = self.base / "release"
        self.control.write_text(json.dumps({"pw-play": {"release": str(release)}}))
        workers = []

        def start(connection):
            worker = subprocess.Popen(
                [str(self.plugin / "bin" / "tmux-goto"), "sound",
                 "--socket", connection, "--server-pid", self.pid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                cwd=socket_root, env=self.env,
            )
            workers.append(worker)
            return worker

        try:
            pane = self._bell_pane()
            self._ring(pane)
            self._wait_until(lambda: len(events(self.log)) == 1)
            for connection in connections:
                worker = start(connection)
                self._wait_until(lambda: worker.poll() is not None or len(events(self.log)) > 1)
                self.assertEqual(len(events(self.log)), 1, "a socket alias bypassed the server lock")
                self.assertEqual((worker.communicate(timeout=3), worker.returncode), (("", ""), 0))
        finally:
            release.touch()
            for worker in workers:
                worker.communicate(timeout=3)
        self._wait_until(lambda: len(events(self.requests)) == 5)
        release.unlink()
        try:
            worker = start(str(alias))
            self._wait_until(lambda: len(events(self.log)) == 2)
            completed = len(events(self.requests))
            self._ring(pane)
            self._wait_until(lambda: len(events(self.requests)) > completed)
            self.assertEqual(len(events(self.log)), 2)
        finally:
            release.touch()
            output = worker.communicate(timeout=3)
        self.assertEqual((output, worker.returncode), (("", ""), 0))

    def test_options_are_reread_and_failures_leave_marks_without_view_mode(self):
        pane = self._bell_pane()
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        self.assertEqual(self._sound().returncode, 0)
        self.assertEqual(events(self.log), [])
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.assertEqual(events(self.log), [])
        self.tmux("set-option", "-g", "@goto-bell-sound", "invalid")
        direct = self._sound()
        self.assertEqual(direct.returncode, 1)
        self.assertIn("invalid @goto-bell-sound", direct.stderr)
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.tmux("set-option", "-g", "@goto-bell-sound", "on")
        self.tmux("set-option", "-g", "@goto-bell-sound-file", str(self.base / "missing.wav"))
        self.assertIn("cannot read sound file", self._sound().stderr)
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.tmux("set-option", "-g", "@goto-bell-sound-file", "~/" + self.audio.name)
        self.control.write_text(json.dumps({name: {"exit": 1} for name in ("pw-play", "paplay", "aplay")}))
        direct = self._sound()
        self.assertEqual(direct.returncode, 1)
        self.assertIn("audio playback failed", direct.stderr)
        completed = len(events(self.requests))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.requests)) > completed)
        self.assertEqual(len(events(self.log)), 6)
        self.assertIn(pane, read_pending_bells(self.sock))
        capture = self.tmux("capture-pane", "-p", "-t", pane).stdout
        self.assertNotIn("tmux-goto:", capture)
        self.assertNotIn("player stderr", capture)
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_mode}").stdout.strip(), "")
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "/", "s", "h")
        self._wait_capture(modal, "/ sh")
        self.tmux("send-keys", "-t", modal, "C-c")
        self._wait_until(lambda: modal not in self._pane_ids())

    def test_reload_registers_mark_hook_and_keeps_one_audio_request(self):
        from tmux_goto.bell import MARK_HOOK_BODY

        self.tmux("set-hook", "-g", "pane-bell[tmux-goto]", MARK_HOOK_BODY)
        self._install()
        self._install()
        live = self.tmux("show-options", "-gHw", "-F", "#{option_value}", "pane-bell").stdout
        recorded = self.tmux("show-options", "-sqv", "@goto-runtime-hook-g-pane-bell").stdout
        self.assertIn("sound --socket", live)
        self.assertEqual(recorded, "")
        pane = self._bell_pane()
        self._ring(pane)
        self._wait_until(lambda: len(events(self.log)) == 1)
        self._wait_until(lambda: not process_exists(events(self.log)[0]["pid"]))
        self.assertEqual(len(events(self.log)), 1)

    def test_stale_server_identity_does_not_play_on_reused_socket(self):
        old_pid = self.pid
        self.tmux("kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        self.server_pids.add(self.pid)
        self.assertNotEqual(self.pid, old_pid)
        self.tmux("set-option", "-g", "@goto-bell-sound-file", str(self.audio))
        stale = self._sound(pid=old_pid)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("server no longer exists", stale.stderr)
        self.assertEqual(events(self.log), [])
        self.assertEqual(self._sound().returncode, 0)
        self.assertEqual(len(events(self.log)), 1)

    def test_server_shutdown_cleans_a_running_player_within_the_request_limit(self):
        pane = self._bell_pane()
        self.control.write_text(json.dumps({"pw-play": {"delay": 30, "ignore_term": True}}))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.log)) == 1)
        player_pid = events(self.log)[0]["pid"]
        started = time.monotonic()
        self.tmux("kill-server")
        self._wait_until(lambda: not process_exists(player_pid), timeout=11)
        self.assertLess(time.monotonic() - started, 10.5)

    def test_running_old_worker_does_not_block_or_modify_restarted_server(self):
        old_pid = self.pid
        pane = self._bell_pane()
        self.control.write_text(json.dumps({"pw-play": {"delay": 30, "ignore_term": True}}))
        self._ring(pane)
        self._wait_until(lambda: len(events(self.log)) == 1)
        player_pid = events(self.log)[0]["pid"]
        self.assertTrue(process_exists(player_pid))
        self.tmux("kill-server")
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        self.server_pids.add(self.pid)
        self.assertNotEqual(old_pid, self.pid)
        self.env["TMUX"] = self._server_tmux_env()
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
        self.assertFalse(read_pending_bells(self.sock))
        for name in ("HOME", "TMPDIR", "PATH", "FAKE_CONTROL", "FAKE_LOG", "SOUND_SOCKET", "REAL_TMUX", "SOUND_REQUESTS", "MARK", "TMUX_GOTO_SOUND_SYSTEM"):
            self.tmux("set-environment", "-g", name, self.env[name])
        self.tmux("set-option", "-g", "@goto-bell-sound", "on")
        self.tmux("set-option", "-g", "@goto-bell-sound-file", str(self.audio))
        self.control.write_text("{}")
        self._install()
        installed = self.tmux("show-options", "-s").stdout
        fresh = self._bell_pane()
        self._ring(fresh)
        self._wait_until(lambda: len(events(self.log)) == 2)
        self.assertTrue(process_exists(player_pid), "new playback must not wait for the old server's lock")
        self._attach(120, 40)
        os.write(self.master, b"\x02\t")
        picker = self._wait_modal()
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: not process_exists(player_pid), timeout=11)
        self.assertIn(fresh, read_pending_bells(self.sock))
        self.assertIn("bin/tmux-goto", self.tmux("list-keys", "-T", "prefix", "Tab").stdout)
        for line in installed.splitlines():
            if line.startswith("@goto-runtime-"):
                self.assertIn(line, self.tmux("show-options", "-s").stdout)
