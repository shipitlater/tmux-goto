"""Install and remove the picker binding and the bell hooks.

Feature checks and option validation finish before any prefix binding or
hook is added or removed. A binding or hook body this plugin installed, and
the user later replaced, is left in place. A ``[tmux-goto]`` key that has no
ownership record blocks install before any of those changes.
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from tmux_goto.bell import (
    CLOSE_HOOK_NAME, CLOSING_OPTION, cleanup_orphan_bells,
    close_boundary_hooks, state_hooks,
)
from tmux_goto.config import load_key_setting, load_name_settings
from tmux_goto.tmux import _tmux_quote, guard_worker_server, run_tmux


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PICKER_ENTRY = PLUGIN_ROOT / "tmux-goto.py"
RUNTIME_KEY = "@goto-runtime-key"
RUNTIME_COMMAND = "@goto-runtime-command"
RUNTIME_HOOK_PREFIX = "@goto-runtime-hook-"
_PROBE_OPTION = "@goto-feature-probe"
_FIELD = "\x1f"
_WINDOW_HOOKS = ("pane-bell", "pane-exited", "window-pane-changed")
_PANE_HOOKS = ("pane-bell", "pane-exited")
_SESSION_HOOKS = (
    "session-window-changed",
    "client-session-changed",
    "client-attached",
    "after-set-hook",
)
_HOOK_ORDER = _WINDOW_HOOKS + _SESSION_HOOKS
_OWNED_GLOBAL = re.compile(r"^@goto-runtime-hook-g-([a-z0-9-]+)$")
_OWNED_LOCAL = re.compile(r"^@goto-runtime-hook-([wps])-(\d+)-([a-z0-9-]+)$")
_SCOPE_SIGIL = {"window": "@", "pane": "%", "session": "$"}
_CODE_SCOPE = {"w": "window", "p": "pane", "s": "session"}


class InstallError(Exception):
    """Install stopped before changing an unowned binding or hook."""


@dataclass(frozen=True)
class HookTarget:
    """One hook array the installer may merge ``[tmux-goto]`` into.

    ``plugin_body`` is the normalized command currently stored at that key.
    ``None`` means the array exists and the key does not. Global targets are
    always present. A local target is present only when that scope has its
    own array, including an array with no entries.
    """

    scope: str
    target: str
    hook: str
    plugin_body: str | None

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.scope, self.target, self.hook)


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


def server_identity_from_environ() -> tuple[str, str]:
    """Capture the socket and server PID supplied by the invoking tmux server."""
    tmux_env = os.environ.get("TMUX", "")
    socket_path = socket_from_environ(tmux_env)
    server_pid = tmux_env.rsplit(",", 2)[1]
    if not server_pid.isdigit():
        raise InstallError("cannot parse the tmux server PID from TMUX")
    return socket_path, server_pid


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


def run_lifecycle(command: str, context: tuple[str, str, str, str] | None = None) -> None:
    """Run a lifecycle command only on the server that invoked it.

    Pin socket and PID once, before any feature probe or query. Every tmux
    command checks that PID in the same queue as its reads and mutations,
    so a delayed install, reload, open, or uninstall cannot reach a new
    server that reuses the socket and pane IDs.
    """
    try:
        socket_path, server_pid = server_identity_from_environ()
        with guard_worker_server(socket_path, server_pid):
            if command == "install":
                _install_plugin(socket_path)
            elif command == "finish-install":
                _finish_install(socket_path)
            elif command == "uninstall":
                _uninstall_plugin(socket_path)
            else:
                _open_picker(socket_path, context)
    except FileNotFoundError as exc:
        raise InstallError("tmux is required") from exc


def _install_plugin(socket_path: str) -> None:
    """Validate the server and options, then install the binding and hooks.

    Modal panes and ``pane-bell`` are checked immediately. The key and the
    name options are validated before any binding or hook change and before a
    background job is scheduled. An unowned ``[tmux-goto]`` key is rejected
    at the same point. Option iteration, the binding, and hook merge run
    only against a window the user already has. When startup has not created
    one yet, a background job does that work after it appears.
    """
    require_server_features(socket_path)
    key = load_key_setting(socket_path)
    _require_bindable_key(socket_path, key)
    load_name_settings(socket_path)
    if _existing_window(socket_path) is None:
        _raise_if_unowned(socket_path, collect_hook_targets(socket_path))
        _check_boundary_hooks(socket_path)
        _schedule_window_install(socket_path)
        return
    _install_on_existing_window(socket_path, key)


def _finish_install(socket_path: str) -> None:
    """Probe option iteration and bind once the user's window exists.

    Scheduled only after modal panes, pane-bell, the key, and the name
    options have been accepted. This does not create a session or schedule
    another job. A later rejection raises and does not change a binding.
    """
    if _wait_for_user_window(socket_path) is None:
        return
    key = load_key_setting(socket_path)
    _require_bindable_key(socket_path, key)
    load_name_settings(socket_path)
    _install_on_existing_window(socket_path, key)


def _install_on_existing_window(socket_path: str, key: str) -> None:
    targets = collect_hook_targets(socket_path)
    _raise_if_unowned(socket_path, targets)
    changed = _check_boundary_hooks(socket_path)
    _require_option_iteration(socket_path)
    apply_binding(socket_path, key)
    merge_hook_targets(socket_path, targets)
    _install_boundary_hooks(socket_path, changed)
    try:
        cleanup_orphan_bells(socket_path)
    except RuntimeError as exc:
        raise InstallError(str(exc)) from exc


def ensure_picker_close_hook(socket_path: str) -> None:
    """Install only the close executor for a direct picker without an installer.

    Reuse native hook merging and normalized ownership. Other hooks and the
    binding are not installed here. An executor the user changed is preserved
    and rejected before a close request can run it.
    """
    hook = CLOSE_HOOK_NAME.partition("[")[0]
    targets = collect_hook_targets(socket_path, (hook,))
    _raise_if_unowned(socket_path, targets)
    owned = _read_hook_ownership(socket_path)
    for target in targets:
        if target.plugin_body is not None and target.plugin_body != owned[target.identity][0]:
            raise InstallError(f"{CLOSE_HOOK_NAME}{_target_label(target)} was changed")
    changed = _check_boundary_hooks(socket_path)
    if changed:
        raise InstallError(f"{next(iter(changed))} was changed")
    merge_hook_targets(socket_path, targets)
    _install_boundary_hooks(socket_path, changed)


def _read_boundary_hook(socket_path: str, name: str) -> str | None:
    result = _tmux_ok(socket_path, ["show-options", "-gqv", name], f"cannot read {name}")
    return None if result.stdout == "" else result.stdout.removesuffix("\n")


def _check_boundary_hooks(socket_path: str) -> set[str]:
    """Reject an unowned scalar hook or a local option that shadows its code."""
    changed = set()
    hooks = close_boundary_hooks()
    for name, owner, _body in hooks:
        live = _read_boundary_hook(socket_path, name)
        owned = _read_server_option(socket_path, owner)
        if live is not None and owned is None:
            raise InstallError(f"{name} is already in use")
        if live is not None and live != owned:
            changed.add(name)
    local = "".join("#{?#{==:#{option_name}," + name + "},1,}" for name, _owner, _body in hooks)
    for args in (
        ["list-sessions", "-F", "#{O/s:" + local + "}"],
        ["list-panes", "-a", "-F", "#{O/w:" + local + "}#{O/p:" + local + "}"],
    ):
        result = run_tmux(socket_path, args)
        if result.returncode == 0 and result.stdout.strip():
            raise InstallError("a picker close hook is already in use on a local scope")
    return changed


def _install_boundary_hooks(socket_path: str, changed: set[str]) -> None:
    for name, owner, body in close_boundary_hooks():
        if name in changed:
            continue
        _tmux_ok(socket_path, ["set-hook", "-g", name, body], f"cannot install {name}")
        normalized = _read_boundary_hook(socket_path, name)
        if normalized is None:
            raise InstallError(f"cannot read the installed {name}")
        _set_server_option(socket_path, owner, normalized)


def _remove_boundary_hooks(socket_path: str) -> None:
    for name, owner, _body in close_boundary_hooks():
        owned = _read_server_option(socket_path, owner)
        if owned is not None and _read_boundary_hook(socket_path, name) == owned:
            _tmux_ok(socket_path, ["set-hook", "-gu", name], f"cannot remove {name}")
        _unset_server_option(socket_path, owner)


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
        raise InstallError(detail or "cannot schedule the picker install")


def _uninstall_plugin(socket_path: str) -> None:
    """Remove owned hooks and the owned picker binding.

    A ``[tmux-goto]`` body that no longer matches the ownership record stays.
    Explicit empty local arrays and other keys stay as well. Runtime records
    are cleared after the owned entries are unset, including records whose
    scope has already disappeared.
    """
    _remove_owned_hooks(socket_path)
    _remove_boundary_hooks(socket_path)
    owned_key, owned_command = _read_ownership(socket_path)
    if owned_key is not None and owned_command is not None:
        _release_if_owned(socket_path, owned_key, owned_command)
    _clear_ownership(socket_path)
    _unset_server_option(socket_path, CLOSING_OPTION)


def _open_picker(socket_path: str, context: tuple[str, str, str, str] | None) -> None:
    """Capture the caller's context, then open the modal picker pane."""
    client, session, window, pane, width, height = _capture_context(socket_path, context)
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


def _capture_context(
    socket_path: str, context: tuple[str, str, str, str] | None = None
) -> tuple[str, str, str, str, int, int]:
    """Read the client and the original pane before a modal pane exists."""
    args = ["display-message", "-p"]
    if context is not None:
        _client, session, window, pane = context
        args.extend(["-t", f"{session}:{window}.{pane}"])
    args.append("#{client_tty}\x1f#{session_id}\x1f#{window_id}\x1f#{pane_id}\x1f#{window_width}\x1f#{window_height}")
    result = run_tmux(
        socket_path,
        args,
    )
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or "cannot capture the client context")
    text = result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout
    parts = text.split("\x1f")
    if len(parts) != 6:
        raise InstallError("cannot capture the client context")
    client, session, window, pane, width, height = parts
    if context is not None:
        if (session, window, pane) != context[1:]:
            raise InstallError("the picker caller's pane no longer exists")
        client = context[0]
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


def collect_hook_targets(socket_path: str, hook_names: tuple[str, ...] = _HOOK_ORDER) -> tuple[HookTarget, ...]:
    """Read global hook tables and explicit local arrays.

    Inherited hooks are not copied into this list. An explicit empty local
    array is included. Linked windows and panes are visited once, by id.
    """
    targets: list[HookTarget] = []
    window_hooks = tuple(hook for hook in _WINDOW_HOOKS if hook in hook_names)
    pane_hooks = tuple(hook for hook in _PANE_HOOKS if hook in hook_names)
    session_hooks = tuple(hook for hook in _SESSION_HOOKS if hook in hook_names)
    for hook in window_hooks:
        targets.append(_global_target(socket_path, hook, ("show-options", "-gHw")))
    for hook in session_hooks:
        targets.append(_global_target(socket_path, hook, ("show-options", "-gH")))
    windows = _listed_ids(socket_path, ["list-windows", "-a", "-F", "#{window_id}"], "@") if window_hooks else ()
    for window_id in windows:
        for hook in window_hooks:
            found = _read_hook_array(
                socket_path,
                ["show-options", "-Hw", "-t", window_id],
                "window",
                window_id,
                hook,
                required=False,
            )
            if found is not None:
                targets.append(found)
    panes = _listed_ids(socket_path, ["list-panes", "-a", "-F", "#{pane_id}"], "%") if pane_hooks else ()
    for pane_id in panes:
        for hook in pane_hooks:
            found = _read_hook_array(
                socket_path,
                ["show-options", "-Hp", "-t", pane_id],
                "pane",
                pane_id,
                hook,
                required=False,
            )
            if found is not None:
                targets.append(found)
    sessions = _listed_ids(socket_path, ["list-sessions", "-F", "#{session_id}"], "$") if session_hooks else ()
    for session_id in sessions:
        for hook in session_hooks:
            found = _read_hook_array(
                socket_path,
                ["show-options", "-H", "-t", session_id],
                "session",
                session_id,
                hook,
                required=False,
            )
            if found is not None:
                targets.append(found)
    return tuple(targets)


def merge_hook_targets(socket_path: str, targets: tuple[HookTarget, ...] | list[HookTarget]) -> None:
    """Merge ``[tmux-goto]`` into a previously read target list.

    Each local write is guarded in the same tmux command by a fresh check
    that the scope and its local array still exist. A target that disappeared
    after ``targets`` was read is skipped, so an inherited hook is not copied
    into a new local array. A body that differs from the ownership record is
    left unchanged. The same named key is set again on reload, not appended.
    """
    owned = _read_hook_ownership(socket_path)
    bodies = _plugin_bodies(socket_path)
    for target in targets:
        if target.hook not in bodies:
            continue
        if target.plugin_body is not None and target.identity not in owned:
            where = _target_label(target)
            raise InstallError(f"{target.hook}[tmux-goto]{where} is already in use")
    commands: list[str] = []
    planned: list[HookTarget] = []
    for target in targets:
        if target.hook not in bodies:
            continue
        recorded = owned.get(target.identity)
        if (
            target.plugin_body is not None
            and recorded is not None
            and target.plugin_body != recorded[0]
        ):
            continue
        planned.append(target)
        if target.scope == "global":
            commands.extend(
                ["set-hook", "-g", f"{target.hook}[tmux-goto]", bodies[target.hook], ";"]
            )
            continue
        commands.extend(
            [
                "if-shell",
                "-F",
                _array_exists_format(target),
                _set_hook_command(target, bodies[target.hook]),
                "",
                ";",
            ]
        )
    if commands:
        commands.pop()
        _tmux_ok(socket_path, commands, "cannot install hooks")
    _sync_hook_ownership(socket_path, owned, planned, {target.hook for target in targets})


def _global_target(socket_path: str, hook: str, show_args: tuple[str, ...]) -> HookTarget:
    found = _read_hook_array(
        socket_path, list(show_args), "global", "", hook, required=True
    )
    plugin_body = None if found is None else found.plugin_body
    return HookTarget("global", "", hook, plugin_body)


def _raise_if_unowned(socket_path: str, targets: tuple[HookTarget, ...] | list[HookTarget]) -> None:
    owned = _read_hook_ownership(socket_path)
    for target in targets:
        if target.plugin_body is None or target.identity in owned:
            continue
        where = _target_label(target)
        raise InstallError(f"{target.hook}[tmux-goto]{where} is already in use")


def _target_label(target: HookTarget) -> str:
    if target.scope == "global":
        return ""
    return f" on {target.scope} {target.target}"


def _plugin_bodies(socket_path: str) -> dict[str, str]:
    bodies: dict[str, str] = {}
    for name, body in state_hooks():
        hook, _bracket, key = name.partition("[")
        if key != "tmux-goto]" or hook not in _HOOK_ORDER:
            raise InstallError(f"unexpected hook name {name}")
        bodies[hook] = body
    pid = _tmux_ok(socket_path, ["display-message", "-p", "#{pid}"], "cannot read the server PID").stdout.strip()
    if not pid.isdigit():
        raise InstallError("cannot read the server PID")
    # Keep literal paths separate from tmux formats. run-shell expands once
    # when the hook runs; socket and PID belong to this installed server.
    command = (
        f"{shell_quote(sys.executable)} -B {shell_quote(str(PICKER_ENTRY))}"
        f" sound --socket {shell_quote(socket_path)} --server-pid {pid}"
        " >/dev/null 2>&1; :"
    ).replace("#", "##")
    bodies["pane-bell"] += "; run-shell -b " + _tmux_quote(command)
    return bodies


def _listed_ids(socket_path: str, args: list[str], sigil: str) -> tuple[str, ...]:
    result = run_tmux(socket_path, args)
    if result.returncode != 0:
        return ()
    found: list[str] = []
    seen: set[str] = set()
    for line in result.stdout.splitlines():
        if len(line) < 2 or line[0] != sigil or not line[1:].isdigit() or line in seen:
            continue
        seen.add(line)
        found.append(line)
    return tuple(found)


def _read_hook_array(
    socket_path: str,
    show_args: list[str],
    scope: str,
    target: str,
    hook: str,
    *,
    required: bool,
) -> HookTarget | None:
    fmt = _FIELD.join(
        (
            scope,
            target,
            hook,
            "#{option_array_key}",
            "#{option_has_array_key}",
            "#{option_value}",
        )
    )
    result = run_tmux(socket_path, [*show_args, "-F", fmt, hook])
    if result.returncode != 0:
        if required:
            detail = result.stderr.strip()
            raise InstallError(detail or f"cannot read {hook}")
        return None
    plugin_body: str | None = None
    seen = False
    for line in result.stdout.splitlines():
        parts = line.split(_FIELD, 5)
        if len(parts) != 6:
            continue
        seen = True
        if parts[3] == "tmux-goto":
            plugin_body = parts[5]
    if not seen:
        return None
    return HookTarget(scope, target, hook, plugin_body)


def _array_exists_format(target: HookTarget) -> str:
    hook = target.hook
    if target.scope == "window":
        return (
            "#{S:#{W:#{?#{==:#{window_id},"
            + target.target
            + "},#{O/w:#{?#{==:#{option_name},"
            + hook
            + "},1,}},}}}"
        )
    if target.scope == "pane":
        return (
            "#{S:#{W:#{P:#{?#{==:#{pane_id},"
            + target.target
            + "},#{O/p:#{?#{==:#{option_name},"
            + hook
            + "},1,}},}}}}"
        )
    if target.scope == "session":
        return (
            "#{S:#{?#{==:#{session_id},"
            + target.target
            + "},#{O/s:#{?#{==:#{option_name},"
            + hook
            + "},1,}},}}"
        )
    raise InstallError(f"cannot guard {target.scope} hook {hook}")


def _set_hook_command(target: HookTarget, body: str) -> str:
    name = _tmux_quote(f"{target.hook}[tmux-goto]")
    quoted = _tmux_quote(body)
    if target.scope == "window":
        return f"set-hook -w -t {target.target} {name} {quoted}"
    if target.scope == "pane":
        return f"set-hook -p -t {target.target} {name} {quoted}"
    if target.scope == "session":
        return f"set-hook -t {target.target} {name} {quoted}"
    raise InstallError(f"cannot set {target.scope} hook {target.hook}")


def _unset_hook_command(scope: str, target: str, hook: str) -> str:
    name = _tmux_quote(f"{hook}[tmux-goto]")
    if scope == "global":
        return f"set-hook -gu {name}"
    if scope == "window":
        return f"set-hook -uw -t {target} {name}"
    if scope == "pane":
        return f"set-hook -up -t {target} {name}"
    if scope == "session":
        return f"set-hook -u -t {target} {name}"
    raise InstallError(f"cannot unset {scope} hook {hook}")


def _ownership_option(scope: str, target: str, hook: str) -> str:
    if hook not in _HOOK_ORDER:
        raise InstallError(f"unexpected hook {hook}")
    if scope == "global":
        if target != "":
            raise InstallError("invalid global hook target")
        return f"{RUNTIME_HOOK_PREFIX}g-{hook}"
    sigil = _SCOPE_SIGIL.get(scope)
    if sigil is None or len(target) < 2 or target[0] != sigil or not target[1:].isdigit():
        raise InstallError(f"invalid {scope} hook target")
    code = {scope_name: code for code, scope_name in _CODE_SCOPE.items()}[scope]
    return f"{RUNTIME_HOOK_PREFIX}{code}-{target[1:]}-{hook}"


def _read_hook_ownership(socket_path: str) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Map ``(scope, target, hook)`` to ``(normalized body, option name)``."""
    fmt = (
        "#{?#{m:"
        + RUNTIME_HOOK_PREFIX
        + "*,#{option_name}},#{option_name}"
        + _FIELD
        + "#{option_value},}"
    )
    result = _tmux_ok(
        socket_path,
        ["show-options", "-s", "-F", fmt],
        "cannot read hook ownership",
    )
    owned: dict[tuple[str, str, str], tuple[str, str]] = {}
    for line in result.stdout.splitlines():
        if not line.startswith(RUNTIME_HOOK_PREFIX):
            continue
        name, separator, body = line.partition(_FIELD)
        if separator == "":
            continue
        identity = _parse_ownership_name(name)
        if identity is None:
            continue
        owned[identity] = (body, name)
    return owned


def _parse_ownership_name(name: str) -> tuple[str, str, str] | None:
    global_match = _OWNED_GLOBAL.fullmatch(name)
    if global_match is not None:
        hook = global_match.group(1)
        if hook not in _HOOK_ORDER:
            return None
        return ("global", "", hook)
    local_match = _OWNED_LOCAL.fullmatch(name)
    if local_match is None:
        return None
    code, number, hook = local_match.groups()
    if hook not in _HOOK_ORDER:
        return None
    scope = _CODE_SCOPE[code]
    return (scope, f"{_SCOPE_SIGIL[scope]}{number}", hook)


def _sync_hook_ownership(
    socket_path: str,
    previous: dict[tuple[str, str, str], tuple[str, str]],
    planned: list[HookTarget],
    hook_names: set[str],
) -> None:
    live = {target.identity: target for target in collect_hook_targets(socket_path, tuple(hook_names))}
    planned_ids = {target.identity for target in planned}
    for identity, (_body, option) in previous.items():
        if identity[2] not in hook_names:
            continue
        current = live.get(identity)
        if current is None or (identity in planned_ids and current.plugin_body is None):
            _unset_server_option(socket_path, option)
    for identity in planned_ids:
        current = live.get(identity)
        if current is None or current.plugin_body is None:
            continue
        _set_server_option(
            socket_path,
            _ownership_option(*identity),
            current.plugin_body,
        )


def _remove_owned_hooks(socket_path: str) -> None:
    owned = _read_hook_ownership(socket_path)
    live = {target.identity: target for target in collect_hook_targets(socket_path)}
    commands: list[str] = []
    for identity, (body, _option) in owned.items():
        current = live.get(identity)
        if current is None or current.plugin_body is None or current.plugin_body != body:
            continue
        scope, target_id, hook = identity
        if scope == "global":
            commands.extend(["set-hook", "-gu", f"{hook}[tmux-goto]", ";"])
            continue
        guard = HookTarget(scope, target_id, hook, current.plugin_body)
        commands.extend(
            [
                "if-shell",
                "-F",
                _array_exists_format(guard),
                _unset_hook_command(scope, target_id, hook),
                "",
                ";",
            ]
        )
    if commands:
        commands.pop()
        _tmux_ok(socket_path, commands, "cannot remove hooks")
    for name in _hook_ownership_names(socket_path):
        _unset_server_option(socket_path, name)


def _hook_ownership_names(socket_path: str) -> tuple[str, ...]:
    return tuple(
        option for (_body, option) in _read_hook_ownership(socket_path).values()
    )


def _unset_server_option(socket_path: str, name: str) -> None:
    result = run_tmux(socket_path, ["set-option", "-suq", name])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or f"cannot clear {name}")


def _tmux_ok(socket_path: str, args: list[str], message: str):
    result = run_tmux(socket_path, args)
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise InstallError(detail or message)
    return result
