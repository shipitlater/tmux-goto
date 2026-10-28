"""Validate a plugin load and register its configured prefix binding."""

from __future__ import annotations

import sys
import time
from tmux_goto.bell import cleanup_orphan_bells
from tmux_goto.config import load_key_setting, load_name_settings
from tmux_goto.hooks import run_hook_script
from tmux_goto.launcher import PICKER_ENTRY, open_shell_command
from tmux_goto.tmux import TmuxError, run_tmux, shell_quote

_PROBE_OPTION = "@goto-feature-probe"


def initialize_plugin(socket_path: str, *, deferred: bool = False) -> None:
    """Register on this server, waiting for its first window only when needed."""
    if deferred:
        if _wait_for_user_window(socket_path) is None:
            return
    else:
        require_server_features(socket_path)
    key = load_key_setting(socket_path)
    _require_bindable_key(socket_path, key)
    load_name_settings(socket_path)
    if _existing_window(socket_path) is None:
        _schedule_window_install(socket_path)
        return
    _require_option_iteration(socket_path)
    if key:
        _bind_picker(socket_path, key)
    run_hook_script(socket_path, "install")
    cleanup_orphan_bells(socket_path)


def _schedule_window_install(socket_path: str) -> None:
    """Bind after the user's window appears.

    Key, name, and dependency checks have already passed. Output is discarded
    and ``finish-install`` exits 0 on a later rejection, so this background
    ``run-shell`` does not notify the client or open view mode.
    """
    command = (
        f"{shell_quote(sys.executable)} -B {shell_quote(str(PICKER_ENTRY))}"
        " finish-install >/dev/null 2>&1"
    ).replace("#", "##")
    result = run_tmux(socket_path, ["run-shell", "-b", command])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise TmuxError(detail or "cannot schedule the picker install")


def require_server_features(socket_path: str) -> None:
    """Check modal panes and pane-bell on this server.

    These probes need no session. Option iteration waits for a user window.
    The client binary version is not used. None of these probes install a
    binding or a hook.
    """
    _require_modal_panes(socket_path)
    _require_pane_bell(socket_path)


def _require_modal_panes(socket_path: str) -> None:
    result = run_tmux(
        socket_path,
        [
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-s",
            "default",
            "-B",
            "single",
            "-t",
            "%no-such-pane",
            "--",
            "true",
        ],
    )
    err = result.stderr
    accepted = "can't find pane" in err or "no current target" in err
    if result.returncode != 0 and accepted and "unknown flag" not in err:
        return
    raise TmuxError("tmux server does not support modal panes")


def _require_pane_bell(socket_path: str) -> None:
    result = run_tmux(socket_path, ["show-hooks", "-g", "pane-bell"])
    if result.returncode != 0 or "invalid option" in result.stderr:
        raise TmuxError("tmux server does not support pane-bell")


def _require_option_iteration(socket_path: str) -> None:
    window_id = _existing_window(socket_path)
    if window_id is None:
        raise TmuxError("tmux server does not support option iteration")
    _probe_option_iteration(socket_path, window_id)


def _wait_for_user_window(socket_path: str) -> str | None:
    """Poll until the user has a window or the server is gone.

    A timeout is not a finished install. ``no current target`` means the
    server is up and the session has not been created yet.
    """
    while True:
        listed = run_tmux(socket_path, ["list-windows", "-F", "#{window_id}"])
        if listed.returncode != 0:
            if _server_is_gone(listed.stderr):
                return None
            time.sleep(0.05)
            continue
        for line in listed.stdout.splitlines():
            if line.startswith("@"):
                return line
        time.sleep(0.05)


def _server_is_gone(stderr: str) -> bool:
    text = stderr.lower()
    return (
        "no server running" in text
        or "error connecting" in text
        or "lost server" in text
    )


def _existing_window(socket_path: str) -> str | None:
    listed = run_tmux(socket_path, ["list-windows", "-F", "#{window_id}"])
    if listed.returncode != 0:
        return None
    for line in listed.stdout.splitlines():
        if line.startswith("@"):
            return line
    return None


def _probe_option_iteration(socket_path: str, window_id: str) -> None:
    try:
        created = run_tmux(
            socket_path,
            ["set-option", "-w", "-t", window_id, _PROBE_OPTION, "yes"],
        )
        if created.returncode != 0:
            raise TmuxError("tmux server does not support option iteration")
        shown = run_tmux(
            socket_path,
            [
                "list-windows",
                "-t",
                window_id,
                "-F",
                "#{O/w:#{?#{==:#{option_name},@goto-feature-probe},yes,}}",
            ],
        )
        if shown.returncode != 0 or shown.stdout.strip() != "yes":
            raise TmuxError("tmux server does not support option iteration")
    finally:
        run_tmux(socket_path, ["set-option", "-wuq", "-t", window_id, _PROBE_OPTION])


def _require_bindable_key(socket_path: str, key: str) -> None:
    """Reject a key tmux will not bind. Empty skips registering a new key.

    ``list-keys`` prints ``invalid key`` when the name cannot be parsed. A
    key that is valid but not bound yet prints ``unknown key`` and is
    accepted. This does not create a session or change a binding, so a bad
    key never schedules the background installer.
    """
    if key == "":
        return
    result = run_tmux(socket_path, ["list-keys", "-T", "prefix", "--", key])
    if "invalid key" in result.stderr:
        raise TmuxError("invalid @goto-key")


def _bind_picker(socket_path: str, key: str) -> None:
    # run-shell expands tmux formats before the shell parses its command.
    command = open_shell_command(sys.executable, str(PICKER_ENTRY)).replace("#", "##")
    # Freeze the invoking client before the shell can be delayed by another job.
    command += " #{q/s:client_tty} #{q/s:session_id} #{q/s:window_id} #{q/s:pane_id}"
    result = run_tmux(
        socket_path,
        ["bind-key", "-T", "prefix", key, "run-shell", command],
    )
    if result.returncode != 0:
        err = result.stderr.strip()
        if "unknown key" in err:
            raise TmuxError("invalid @goto-key")
        raise TmuxError(err or "invalid @goto-key")
