"""Bounded, server-local audio playback, independent of bell state."""

from __future__ import annotations

import fcntl
import hashlib
import os
import platform
import re
import select
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

from tmux_goto.bell import BELL_PREFIX
from tmux_goto.config import load_playback_audio
from tmux_goto.focus import pane_has_focused_client
from tmux_goto.tmux import guard_worker_server, run_tmux


PLAYBACK_TIMEOUT = 10.0
# A session can override TMPDIR, TMP, TEMP, or HOME. All requests from the
# same user must still open the same lock inode for one tmux server.
_LOCK_DIRECTORY = Path("/tmp") / f"tmux-goto-audio-{os.getuid()}"


class SoundError(Exception):
    """One audio request failed without changing bell state."""


def play_sound(socket_path: str, server_pid: int, pane_id: str = "") -> None:
    """Read current settings and play, or drop an overlapping request.

    The hook supplies its installed server identity. A delayed request must
    not borrow a replacement server's settings or its playback lock. A bell
    in a pane that a focused client is using is cleared and never played,
    whether or not audio is enabled or another request holds the lock.
    """
    if pane_id and re.fullmatch(r"%[0-9]+", pane_id) is None:
        raise SoundError("invalid bell pane ID")
    server_socket = _require_server(socket_path, server_pid)
    if pane_id:
        with guard_worker_server(socket_path, str(server_pid)):
            if pane_has_focused_client(socket_path, pane_id):
                run_tmux(socket_path, ["set-option", "-suq", BELL_PREFIX + pane_id])
                return
    settings = load_playback_audio(socket_path)
    if not settings.enabled:
        return
    _require_sound_file(settings.sound_file)
    lock_fd = _open_lock(server_socket, server_pid)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if _require_server(socket_path, server_pid) != server_socket:
            raise SoundError("the audio request's tmux server no longer exists")
        _supervise(settings.sound_file, lock_fd)
    finally:
        # Never unlink: another worker may already have this inode open.
        # Closing, rather than LOCK_UN, also preserves the supervisor's lock
        # until it has killed and reaped the player after a worker exit.
        os.close(lock_fd)


def _require_server(socket_path: str, server_pid: int) -> str:
    """Verify the connection's PID and return the server's fixed socket.

    A symlink, relative path, or other connection alias must not create a
    second playback identity. Read both fields in the same server query.
    """
    try:
        result = run_tmux(socket_path, ["display-message", "-p", "#{pid}\n#{socket_path}"])
    except OSError as exc:
        raise SoundError(f"cannot read the audio server: {exc}") from exc
    pid, separator, server_socket = result.stdout.removesuffix("\n").partition("\n")
    if result.returncode != 0 or pid != str(server_pid) or not separator or not server_socket:
        raise SoundError("the audio request's tmux server no longer exists")
    return server_socket


def _require_sound_file(path: str) -> None:
    try:
        # O_NONBLOCK avoids waiting if a path names a FIFO or is replaced
        # with one. Open verifies readability for the actual process user.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise SoundError(f"cannot read sound file {path!r}: {exc}") from exc
    if not regular:
        raise SoundError(f"sound file is not a regular file: {path!r}")


def _open_lock(server_socket: str, server_pid: int) -> int:
    directory = _LOCK_DIRECTORY
    identity = hashlib.sha256(os.fsencode(server_socket) + b"\0" + str(server_pid).encode()).hexdigest()
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SoundError("the audio lock directory must be private to the current user")
        fd = os.open(directory / f"{identity}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SoundError("the audio lock must be a private regular file")
        except BaseException:
            os.close(fd)
            raise
        return fd
    except OSError as exc:
        raise SoundError(f"cannot open the audio lock: {exc}") from exc


def _player_commands() -> list[str]:
    system = platform.system()
    if system == "Darwin":
        return ["/usr/bin/afplay"]
    if system == "Linux":
        return [path for name in ("pw-play", "paplay", "aplay") if (path := shutil.which(name))]
    raise SoundError(f"audio playback is not supported on {system}")


def _supervise(path: str, lock_fd: int) -> None:
    """Keep a cleanup owner alive even when the CLI worker is SIGKILLed.

    The child owns the player and shares the flock. Only the parent keeps
    the liveness pipe's write end. EOF makes the child stop/reap the player
    before releasing its lock; no player inherits that descriptor or UI IO.
    """
    owner_read, owner_write = os.pipe()
    try:
        result_read, result_write = os.pipe()
    except OSError:
        os.close(owner_read)
        os.close(owner_write)
        raise
    try:
        pid = os.fork()
    except OSError as exc:
        for fd in (owner_read, owner_write, result_read, result_write):
            os.close(fd)
        raise SoundError(f"cannot start the audio supervisor: {exc}") from exc
    if pid == 0:
        os.close(owner_write)
        os.close(result_read)
        status = 1
        try:
            # A tmux run-shell job may be stopped as a process group. Keep
            # its cleanup owner alive to observe the worker pipe closing.
            os.setsid()
            with open(os.devnull, "r+b") as detached:
                for fd in (0, 1, 2):
                    os.dup2(detached.fileno(), fd)
            error = ""
            try:
                _play(path, owner_read)
            except (OSError, SoundError) as exc:
                error = str(exc)
            os.write(result_write, error.encode("utf-8", "replace"))
            status = 0
        finally:
            os.close(lock_fd)
            os._exit(status)
    os.close(owner_read)
    os.close(result_write)
    try:
        with os.fdopen(result_read, "rb") as result:
            error = result.read().decode("utf-8", "replace")
    finally:
        os.close(owner_write)
        _pid, status = os.waitpid(pid, 0)
    if status != 0:
        raise SoundError("the audio supervisor exited unexpectedly")
    if error:
        raise SoundError(error)


def _play(path: str, owner_fd: int) -> None:
    deadline = time.monotonic() + PLAYBACK_TIMEOUT
    commands = _player_commands()
    if not commands:
        raise SoundError("no audio player found (tried pw-play, paplay, aplay)")
    failures: list[str] = []
    for command in commands:
        _check_owner(owner_fd, deadline, 0)
        try:
            player = subprocess.Popen(
                [command, path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            failures.append(f"{command}: {exc}")
            continue
        try:
            while player.poll() is None:
                _check_owner(owner_fd, deadline, 0.05)
            if player.returncode == 0:
                return
            failures.append(f"{command}: exited {player.returncode}")
        finally:
            # Each player owns a new process group. Also stop descendants
            # that outlive the player, without touching the worker's group.
            try:
                os.killpg(player.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            player.wait()
    raise SoundError("audio playback failed: " + "; ".join(failures))


def _check_owner(owner_fd: int, deadline: float, interval: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SoundError(f"audio playback timed out after {PLAYBACK_TIMEOUT:g} seconds")
    ready, _write, _error = select.select([owner_fd], [], [], min(interval, remaining))
    if ready and os.read(owner_fd, 1) == b"":
        raise SoundError("the audio worker exited")
