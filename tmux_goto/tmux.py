"""Socket-fixed tmux commands for the picker.

Each command passes the socket it was given as `-S`. This module does not
run caller-supplied shell strings.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tmux_goto.tree import Node, RawPaneRecord

if TYPE_CHECKING:
    from tmux_goto.config import NameSettings

TOTAL_FIELDS = 19
_WORKER_SERVER: ContextVar[tuple[str, str] | None] = ContextVar("worker_server", default=None)
_SERVER_ACCEPTED = "tmux-goto: worker server accepted"


class TmuxError(RuntimeError):
    """A tmux command or connection context could not be used."""


def shell_quote(value: str) -> str:
    """Quote one string for a POSIX shell single-quoted word."""
    return "'" + value.replace("'", "'\\''") + "'"


def socket_from_environ(tmux_env: str) -> str:
    """Return the socket from ``TMUX`` by removing the trailing pid and index.

    The socket itself may contain commas, spaces, and quotes. Only the last
    two comma-separated fields are removed.
    """
    if tmux_env == "":
        raise TmuxError("TMUX is not set; run this inside tmux")
    if tmux_env.count(",") < 2:
        raise TmuxError("cannot parse the tmux socket from TMUX")
    rest, index = tmux_env.rsplit(",", 1)
    socket_path, pid = rest.rsplit(",", 1)
    if socket_path == "" or pid == "" or index == "":
        raise TmuxError("cannot parse the tmux socket from TMUX")
    return socket_path


def server_identity_from_environ() -> tuple[str, str]:
    """Capture the socket and server PID supplied by the invoking tmux server."""
    tmux_env = os.environ.get("TMUX", "")
    socket_path = socket_from_environ(tmux_env)
    server_pid = tmux_env.rsplit(",", 2)[1]
    if not server_pid.isdigit():
        raise TmuxError("cannot parse the tmux server PID from TMUX")
    return socket_path, server_pid


def _tmux_quote(value: str) -> str:
    """Quote one argument for tmux's command parser, not for a shell."""
    # Double quotes still expand $ and a leading ~. A raw newline also
    # consumes following whitespace/comments, so encode it as an escape.
    escaped = value.translate(str.maketrans({"\\": "\\\\", '"': '\\"', "$": "\\$", "~": "\\~", "\n": "\\n"}))
    return '"' + escaped + '"'


@contextmanager
def guard_worker_server(socket_path: str, server_pid: str):
    """Keep a delayed plugin job on the server that created it."""
    token = _WORKER_SERVER.set((socket_path, server_pid))
    try:
        yield
    finally:
        _WORKER_SERVER.reset(token)


def run_tmux(socket_path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one tmux argv command with ``-S socket_path``.

    This does not start a shell and does not accept a shell command string.
    """
    guarded = _WORKER_SERVER.get()
    command = args
    if guarded is not None and guarded[0] == socket_path:
        # Check identity and execute in the same queue, including mutations.
        body = "display-message -p " + _tmux_quote(_SERVER_ACCEPTED) + " ; "
        body += " ".join(";" if arg == ";" else _tmux_quote(arg) for arg in args)
        command = [
            "if-shell", "-F", "#{==:#{pid}," + guarded[1] + "}", body, "",
        ]
    result = subprocess.run(
        ["tmux", "-S", socket_path, *command],
        capture_output=True,
        text=True,
        check=False,
    )
    if guarded is not None and guarded[0] == socket_path:
        marker, separator, output = result.stdout.partition("\n")
        if separator and marker == _SERVER_ACCEPTED:
            return subprocess.CompletedProcess(result.args, result.returncode, output, result.stderr)
        if result.returncode == 0:
            return subprocess.CompletedProcess(result.args, 1, "", "no server running: original worker server exited")
    return result


def list_panes_format(window_option: str, pane_option: str) -> str:
    """Build the list-panes format for the name options fixed at picker start.

    ``O/w`` and ``O/p`` read only the local window and pane tables. Option
    values are inserted as literal text, not through ``E:``. An empty option
    leaves the custom-name field empty so that name is not searchable.
    """
    return (
        "#{q/s:session_id} "
        "#{q/s:session_name} "
        "#{q/s:session_windows} "
        "#{q/s:window_id} "
        "#{q/s:window_index} "
        "''#{q/s:window_name} "
        "#{q/s:window_active} "
        "#{q/s:pane_id} "
        "#{q/s:pane_index} "
        "''#{q/s:pane_title} "
        "''#{q/s:pane_current_command} "
        "''#{q/s:pane_current_path} "
        "#{q/s:pane_active} "
        "#{q/s:pane_modal_flag} "
        "''#{q/s:window_modal_pane} "
        f"{_local_name_format('w', window_option)} "
        f"{_local_name_format('p', pane_option)} "
        "#{q/s:pane_zoomed_flag} "
        "#{q/s:pane_synchronized}"
    )


def _local_name_format(scope: str, option: str) -> str:
    from tmux_goto.config import name_token

    if option == "":
        return "''"
    token = name_token("name option", option)
    return (
        "''#{O/"
        + scope
        + ":#{?#{==:#{option_name},"
        + token
        + "},#{q/s:option_value},}}"
    )


def set_picker_border(socket_path: str, pane_id: str) -> None:
    """Set the picker pane border text on the given socket."""
    run_tmux(socket_path, ["set-option", "-p", "-t", pane_id, "pane-border-format", "tmux Go to"])


def read_list_panes(socket_path: str, pane_format: str) -> str:
    """Return `list-panes -a` output for this picker's format."""
    result = run_tmux(socket_path, ["list-panes", "-a", "-F", pane_format])
    if result.returncode != 0:
        raise RuntimeError(
            f"tmux list-panes failed (code {result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


def parse_raw_records(
    stdout: str,
    picker_pane_id: str,
    orig_session_id: str,
    orig_window_id: str,
    orig_pane_id: str,
) -> list[RawPaneRecord]:
    """Parse list-panes output into raw pane records."""
    tokens = shlex.split(stdout, comments=False, posix=True)
    if len(tokens) % TOTAL_FIELDS != 0:
        raise ValueError(
            f"Output token count ({len(tokens)}) is not a multiple of the expected field count ({TOTAL_FIELDS})."
        )

    records: list[RawPaneRecord] = []
    for i in range(0, len(tokens), TOTAL_FIELDS):
        chunk = tokens[i : i + TOTAL_FIELDS]
        session_id = chunk[0]
        session_name = chunk[1]
        session_windows = int(chunk[2])
        window_id = chunk[3]
        window_index = int(chunk[4])
        window_name = chunk[5]
        window_active = int(chunk[6])
        pane_id = chunk[7]
        pane_index = int(chunk[8])
        pane_title = chunk[9]
        pane_current_command = chunk[10]
        pane_current_path = chunk[11]
        pane_active = int(chunk[12])
        pane_modal_flag = int(chunk[13])
        window_modal_pane = chunk[14]
        window_custom_name = chunk[15]
        pane_custom_name = chunk[16]
        pane_zoomed_flag = int(chunk[17])
        pane_synchronized = int(chunk[18])

        # Exclude the picker pane itself.
        if picker_pane_id and pane_id == picker_pane_id:
            continue

        # The original pane stays the active pane of this window everywhere it
        # is linked. Only the calling session treats that window as active.
        if orig_window_id and window_id == orig_window_id:
            pane_active = 1 if pane_id == orig_pane_id else 0
            if session_id == orig_session_id:
                window_active = 1

        records.append(
            RawPaneRecord(
                session_id=session_id,
                session_name=session_name,
                session_windows=session_windows,
                window_id=window_id,
                window_index=window_index,
                window_name=window_name,
                window_active=window_active,
                pane_id=pane_id,
                pane_index=pane_index,
                pane_title=pane_title,
                pane_current_command=pane_current_command,
                pane_current_path=pane_current_path,
                pane_active=pane_active,
                pane_modal_flag=pane_modal_flag,
                window_modal_pane=window_modal_pane,
                window_custom_name=window_custom_name,
                pane_custom_name=pane_custom_name,
                pane_zoomed_flag=pane_zoomed_flag,
                pane_synchronized=pane_synchronized,
            )
        )

    return records


def load_pane_records(
    socket_path: str,
    picker_pane_id: str,
    orig_session_id: str,
    orig_window_id: str,
    orig_pane_id: str,
    *,
    name_settings: NameSettings | None = None,
) -> list[RawPaneRecord]:
    """Read pane metadata and the local names configured for this picker start.

    Read option keys when no snapshot is supplied. The picker supplies its
    startup snapshot again after rename, without reloading configuration.
    """
    from tmux_goto.config import load_name_settings

    names = load_name_settings(socket_path) if name_settings is None else name_settings
    pane_format = list_panes_format(names.window_option, names.pane_option)
    return parse_raw_records(
        read_list_panes(socket_path, pane_format),
        picker_pane_id,
        orig_session_id,
        orig_window_id,
        orig_pane_id,
    )


@dataclass(frozen=True, slots=True)
class RenameTarget:
    """One live storage location and its unformatted current value."""

    scope: str
    target_id: str
    option: str
    label: str
    value: str


def read_rename_target(socket_path: str, node: Node, names: NameSettings) -> RenameTarget:
    """Read the actual name storage, without inheriting a parent option."""
    scope = node.node_type
    if scope == "session":
        target_id, option, label = node.session_id, "", "Session name"
    elif scope == "window":
        target_id, option = node.window_id, names.window_option
        label = f"Window option {option}" if option else "Window name"
    else:
        target_id, option = node.pane_id, names.pane_option
        if not option:
            raise TmuxError("Set @goto-pane-name-option to a user-option key to rename panes.")
        label = f"Pane option {option}"
    if option:
        args = ["show-options", "-wqv" if scope == "window" else "-pqv", "-t", target_id, option]
    else:
        target = target_id + ":" if scope == "session" else target_id
        args = ["display-message", "-p", "-t", target, "#{" + scope + "_name}"]
    result = run_tmux(socket_path, args)
    if result.returncode != 0:
        raise TmuxError(result.stderr.strip() or "The rename target no longer exists.")
    return RenameTarget(scope, target_id, option, label, result.stdout.removesuffix("\n"))


def save_rename(socket_path: str, target: RenameTarget, value: str) -> None:
    """Save one literal name, or remove an empty local custom name."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise TmuxError("Names cannot contain control characters.")
    if target.option:
        args = ["set-option", "-w" if target.scope == "window" else "-p", "-t", target.target_id]
        if value == "":
            args.extend(["-uq", target.option])
        else:
            args.extend(["--", target.option, value])
    else:
        if value == "":
            raise TmuxError("The name cannot be empty.")
        # Both native rename commands expand formats, even with argv input.
        args = ["rename-" + target.scope, "-t", target.target_id, "--", value.replace("#", "##")]
    # Quote through the tmux parser so even a lone semicolon is data.
    command = " ".join(_tmux_quote(arg) for arg in args)
    result = run_tmux(socket_path, ["if-shell", "-F", "1", command, ""])
    if result.returncode != 0:
        raise TmuxError(result.stderr.strip() or "Could not rename the selected target.")


def target_pane_id(socket_path: str, target: str) -> str:
    """Return the live pane id for target, or empty when tmux rejects it."""
    result = run_tmux(socket_path, ["display-message", "-p", "-t", target, "#{pane_id}"])
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


MISSING_TARGET_MESSAGE = "The move target no longer exists."
SWITCH_FAILED_MESSAGE = "Could not move to the selected pane."


def display_client_message(socket_path: str, client_tty: str, message: str) -> None:
    """Show one message on a client. The text is an argument, not a shell command."""
    run_tmux(socket_path, ["display-message", "-c", client_tty, message])


def read_server_pid(socket_path: str) -> str:
    """Pin the server identity when a direct caller has no matching TMUX value."""
    result = run_tmux(socket_path, ["display-message", "-p", "#{pid}"])
    pid = result.stdout.strip()
    if result.returncode != 0 or not pid.isdigit():
        raise RuntimeError(result.stderr.strip() or "cannot read the tmux server PID")
    return pid


def queue_picker_handoff(
    socket_path: str,
    picker_pane_id: str,
    client_tty: str,
    target: str,
    expected_pane_id: str = "",
    *,
    server_pid: str | None = None,
) -> int:
    """Close the picker and move its client on the captured server.

    Restore the terminal before calling this function. Ignore SIGHUP only
    while closing: the picker and its tmux child must finish after their
    pane disappears, including the missing-target exit status. Every child
    is waited for and the previous signal handler is restored in finally.
    """
    from tmux_goto.bell import CLOSE_REQUEST
    from tmux_goto.hooks import ensure_picker_close_hook

    if server_pid is None:
        server_pid = read_server_pid(socket_path)
    previous_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with guard_worker_server(socket_path, server_pid):
            ensure_picker_close_hook(socket_path)
            live_pane = target_pane_id(socket_path, target)
            wanted = expected_pane_id or target.rsplit(".", 1)[-1]
            if not (wanted.startswith("%") and wanted[1:].isdigit()):
                wanted = ""
            valid = bool(live_pane) and (not wanted or live_pane == wanted)
            if not valid:
                display_client_message(socket_path, client_tty, MISSING_TARGET_MESSAGE)
            zoom = run_tmux(socket_path, ["display-message", "-p", "-t", target, "#{window_zoomed_flag}"])
            was_zoomed = zoom.returncode == 0 and zoom.stdout.strip() == "1"
            if picker_pane_id:
                # The static after-set-hook executor uses the request's -t
                # snapshot, so a vanished picker cannot resolve to a fallback.
                closed = run_tmux(socket_path, ["set-hook", "-R", "-t", picker_pane_id, CLOSE_REQUEST])
                if closed.returncode != 0:
                    return 1
            if not valid:
                return 1
            switched = run_tmux(socket_path, ["switch-client", "-Z", "-c", client_tty, "-t", target])
            if switched.returncode != 0:
                live_pane = target_pane_id(socket_path, target)
                message = SWITCH_FAILED_MESSAGE if live_pane and (not wanted or live_pane == wanted) else MISSING_TARGET_MESSAGE
                display_client_message(socket_path, client_tty, message)
                return 0
            if was_zoomed:
                run_tmux(socket_path, [
                    "if-shell", "-F", "-t", target,
                    "#{&&:#{==:#{pane_id}," + live_pane + "},#{pane_active},#{>:#{window_active_clients},0},#{!=:#{window_zoomed_flag},1}}",
                    "resize-pane -Z -t " + _tmux_quote(target),
                ])
            return 0
    finally:
        signal.signal(signal.SIGHUP, previous_hup)
