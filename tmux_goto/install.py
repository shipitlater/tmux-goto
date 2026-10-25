"""Install and remove the picker key binding.

Feature checks and option validation finish before any prefix binding is
added or removed. A binding this plugin installed, and the user later
replaced, is left in place. Hook installation is not part of this installer.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from tmux_goto.config import load_key_setting, load_name_settings
from tmux_goto.tmux import run_tmux


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PICKER_ENTRY = PLUGIN_ROOT / "tmux-goto.py"
RUNTIME_KEY = "@goto-runtime-key"
RUNTIME_COMMAND = "@goto-runtime-command"
_PROBE_OPTION = "@goto-feature-probe"


class InstallError(Exception):
    """The picker binding was not changed because install could not continue."""


def shell_quote(value: str) -> str:
    """Quote one string for a POSIX shell single-quoted word."""
    return "'" + value.replace("'", "'\\''") + "'"


def open_shell_command(python_bin: str, entry: str) -> str:
    """Shell command that opens the picker. Paths may contain spaces or quotes."""
    return f"{shell_quote(python_bin)} -B {shell_quote(entry)} open"


def socket_from_environ(tmux_env: str) -> str:
    """Return the socket from ``TMUX`` by removing the trailing pid and index.

    The socket itself may contain commas, spaces, and quotes. Only the last
    two comma-separated fields are removed.
    """
    if tmux_env == "":
        raise InstallError("TMUX is not set; run this inside tmux")
    if tmux_env.count(",") < 2:
        raise InstallError("cannot parse the tmux socket from TMUX")
    rest, index = tmux_env.rsplit(",", 1)
    socket_path, pid = rest.rsplit(",", 1)
    if socket_path == "" or pid == "" or index == "":
        raise InstallError("cannot parse the tmux socket from TMUX")
    return socket_path


def modal_geometry(window_width: int, window_height: int) -> tuple[int, int, int, int]:
    """Return ``(width, height, x, y)`` for a centered modal pane.

    Width is 120 columns when the window is wider than 150, otherwise 80% of
    the window. Height is 65% of the window.
    """
    pane_width = 120 if window_width > 150 else (window_width * 80) // 100
    pane_height = (window_height * 65) // 100
    pos_x = (window_width - pane_width) // 2
    pos_y = (window_height - pane_height) // 2
    return pane_width, pane_height, pos_x, pos_y


def install_plugin() -> None:
    """Validate the server and options, then install the owned picker binding.

    Modal panes and ``pane-bell`` are checked immediately. The key and the
    name options are validated before any binding change and before a
    background job is scheduled. Option iteration and the binding run only
    against a window the user already has. When startup has not created one
    yet, a background job does that work after it appears.
    """
    try:
        socket_path = socket_from_environ(os.environ.get("TMUX", ""))
        require_server_features(socket_path)
        key = load_key_setting(socket_path)
        _require_bindable_key(socket_path, key)
        load_name_settings(socket_path)
        if _existing_window(socket_path) is None:
            _schedule_window_install(socket_path)
            return
        _install_on_existing_window(socket_path, key)
    except FileNotFoundError as exc:
        raise InstallError("tmux is required") from exc


def finish_install() -> None:
    """Probe option iteration and bind once the user's window exists.

    Scheduled only after modal panes, pane-bell, the key, and the name
    options have been accepted. This does not create a session or schedule
    another job. A later rejection raises and does not change a binding.
    """
    try:
        socket_path = socket_from_environ(os.environ.get("TMUX", ""))
        if _wait_for_user_window(socket_path) is None:
            return
        key = load_key_setting(socket_path)
        _require_bindable_key(socket_path, key)
        load_name_settings(socket_path)
        _install_on_existing_window(socket_path, key)
    except FileNotFoundError as exc:
        raise InstallError("tmux is required") from exc


def _install_on_existing_window(socket_path: str, key: str) -> None:
    _require_option_iteration(socket_path)
    apply_binding(socket_path, key)


def _schedule_window_install(socket_path: str) -> None:
    """Bind after the user's window appears.

    Key, name, and dependency checks have already passed. Output is discarded
    and ``finish-install`` exits 0 on a later rejection, so this background
    ``run-shell`` does not notify the client or open view mode.
    """
    command = (
        f"{shell_quote(sys.executable)} -B {shell_quote(str(PICKER_ENTRY))}"
        " finish-install >/dev/null 2>&1"
    ).replace("#{", "##{")
    result = run_tmux(socket_path, ["run-shell", "-b", command])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or "cannot schedule the picker install")


def uninstall_plugin() -> None:
    """Remove the owned picker binding and its server-scope record."""
    try:
        socket_path = socket_from_environ(os.environ.get("TMUX", ""))
        owned_key, owned_command = _read_ownership(socket_path)
        if owned_key is not None and owned_command is not None:
            _release_if_owned(socket_path, owned_key, owned_command)
        _clear_ownership(socket_path)
    except FileNotFoundError as exc:
        raise InstallError("tmux is required") from exc


def open_picker() -> None:
    """Capture the caller's context, then open the modal picker pane."""
    try:
        socket_path = socket_from_environ(os.environ.get("TMUX", ""))
        client, session, window, pane, width, height = _capture_context(socket_path)
        pane_width, pane_height, pos_x, pos_y = modal_geometry(width, height)
        created = run_tmux(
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
                "-x",
                str(pane_width),
                "-y",
                str(pane_height),
                "-X",
                str(pos_x),
                "-Y",
                str(pos_y),
                "-P",
                "-F",
                "#{pane_id}",
                "-t",
                pane,
                "--",
                sys.executable,
                "-B",
                str(PICKER_ENTRY),
                "--socket",
                socket_path,
                "--client",
                client,
                "--session",
                session,
                "--window",
                window,
                "--pane",
                pane,
            ],
        )
        if created.returncode != 0:
            detail = created.stderr.strip()
            raise InstallError(detail or "cannot open the picker")
        lines = created.stdout.strip().splitlines()
        modal = lines[-1] if lines else ""
        if not modal.startswith("%"):
            raise InstallError("cannot open the picker")
        remain = run_tmux(
            socket_path,
            ["set-option", "-p", "-t", modal, "remain-on-exit", "off"],
        )
        if remain.returncode != 0:
            detail = remain.stderr.strip()
            raise InstallError(detail or "cannot set remain-on-exit")
    except FileNotFoundError as exc:
        raise InstallError("tmux is required") from exc


def require_server_features(socket_path: str) -> None:
    """Check modal panes and pane-bell on this server.

    These probes need no session. Option iteration waits for a user window.
    The client binary version is not used. None of these probes install a
    binding or a hook.
    """
    _require_modal_panes(socket_path)
    _require_pane_bell(socket_path)


def apply_binding(socket_path: str, key: str) -> None:
    """Install, refresh, or remove only the binding recorded for this plugin.

    The first install claims ``key`` even when tmux already has a default
    binding there. A later reload replaces that binding only while the live
    command still matches the command this plugin recorded. A command the
    user wrote over it is kept.
    """
    owned_key, owned_command = _read_ownership(socket_path)
    if key == "":
        if owned_key is not None and owned_command is not None:
            _release_if_owned(socket_path, owned_key, owned_command)
        _clear_ownership(socket_path)
        return

    if (
        owned_key == key
        and owned_command is not None
        and _is_foreign(socket_path, key, owned_command)
    ):
        return

    _bind_picker(socket_path, key)
    command = _current_binding(socket_path, key)
    if command is None:
        raise InstallError("failed to install the picker binding")
    if owned_key is not None and owned_key != key and owned_command is not None:
        _release_if_owned(socket_path, owned_key, owned_command)
    _write_ownership(socket_path, key, command)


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
    raise InstallError("tmux server does not support modal panes")


def _require_pane_bell(socket_path: str) -> None:
    result = run_tmux(socket_path, ["show-hooks", "-g", "pane-bell"])
    if result.returncode != 0 or "invalid option" in result.stderr:
        raise InstallError("tmux server does not support pane-bell")


def _require_option_iteration(socket_path: str) -> None:
    window_id = _existing_window(socket_path)
    if window_id is None:
        raise InstallError("tmux server does not support option iteration")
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
            raise InstallError("tmux server does not support option iteration")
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
            raise InstallError("tmux server does not support option iteration")
    finally:
        run_tmux(socket_path, ["set-option", "-wuq", "-t", window_id, _PROBE_OPTION])


def _capture_context(socket_path: str) -> tuple[str, str, str, str, int, int]:
    """Read the client and the original pane before a modal pane exists."""
    result = run_tmux(
        socket_path,
        [
            "display-message",
            "-p",
            "#{client_tty}\x1f#{session_id}\x1f#{window_id}\x1f#{pane_id}\x1f#{window_width}\x1f#{window_height}",
        ],
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or "cannot capture the client context")
    text = result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout
    parts = text.split("\x1f")
    if len(parts) != 6:
        raise InstallError("cannot capture the client context")
    client, session, window, pane, width, height = parts
    if not width.isdigit() or not height.isdigit() or pane == "":
        raise InstallError("cannot capture the client context")
    return client, session, window, pane, int(width), int(height)


def _require_bindable_key(socket_path: str, key: str) -> None:
    """Reject a key tmux will not bind. Empty leaves the binding unset.

    ``list-keys`` prints ``invalid key`` when the name cannot be parsed. A
    key that is valid but not bound yet prints ``unknown key`` and is
    accepted. This does not create a session or change a binding, so a bad
    key never schedules the background installer.
    """
    if key == "":
        return
    result = run_tmux(socket_path, ["list-keys", "-T", "prefix", "--", key])
    if "invalid key" in result.stderr:
        raise InstallError("invalid @goto-key")


def _bind_picker(socket_path: str, key: str) -> None:
    command = open_shell_command(sys.executable, str(PICKER_ENTRY))
    result = run_tmux(
        socket_path,
        ["bind-key", "-T", "prefix", key, "run-shell", command],
    )
    if result.returncode != 0:
        err = result.stderr.strip()
        if "unknown key" in err:
            raise InstallError("invalid @goto-key")
        raise InstallError(err or "invalid @goto-key")


def _current_binding(socket_path: str, key: str) -> str | None:
    result = run_tmux(
        socket_path,
        ["list-keys", "-T", "prefix", "-F", "#{key_command}", key],
    )
    if result.returncode != 0:
        return None
    text = result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout
    if text == "":
        return None
    return text


def _is_foreign(socket_path: str, key: str, owned_command: str) -> bool:
    current = _current_binding(socket_path, key)
    return current is not None and current != owned_command


def _release_if_owned(socket_path: str, key: str, owned_command: str) -> None:
    if not _is_owned(socket_path, key, owned_command):
        return
    result = run_tmux(socket_path, ["unbind-key", "-T", "prefix", key])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or "cannot remove the picker binding")


def _is_owned(socket_path: str, key: str, owned_command: str) -> bool:
    return _current_binding(socket_path, key) == owned_command


def _read_ownership(socket_path: str) -> tuple[str | None, str | None]:
    key = _read_server_option(socket_path, RUNTIME_KEY)
    command = _read_server_option(socket_path, RUNTIME_COMMAND)
    if not key or not command:
        return None, None
    return key, command


def _write_ownership(socket_path: str, key: str, command: str) -> None:
    _set_server_option(socket_path, RUNTIME_KEY, key)
    _set_server_option(socket_path, RUNTIME_COMMAND, command)


def _clear_ownership(socket_path: str) -> None:
    for name in (RUNTIME_KEY, RUNTIME_COMMAND):
        result = run_tmux(socket_path, ["set-option", "-suq", name])
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise InstallError(detail or "cannot clear the binding record")


def _read_server_option(socket_path: str, name: str) -> str | None:
    result = run_tmux(socket_path, ["show-options", "-sqv", name])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or f"cannot read {name}")
    if result.stdout == "":
        return None
    if result.stdout.endswith("\n"):
        return result.stdout[:-1]
    return result.stdout


def _set_server_option(socket_path: str, name: str, value: str) -> None:
    result = run_tmux(socket_path, ["set-option", "-s", name, value])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or f"cannot record {name}")
