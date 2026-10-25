"""Socket-fixed tmux commands for the picker.

Each command passes the socket it was given as `-S`. This module does not
run caller-supplied shell strings.
"""

from __future__ import annotations

import shlex
import subprocess

from tmux_goto.tree import RawPaneRecord

TOTAL_FIELDS = 19


def run_tmux(socket_path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run one tmux argv command with ``-S socket_path``.

    This does not start a shell and does not accept a shell command string.
    """
    return subprocess.run(
        ["tmux", "-S", socket_path, *args],
        capture_output=True,
        text=True,
        check=False,
    )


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
    subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "set-option",
            "-p",
            "-t",
            pane_id,
            "pane-border-format",
            "tmux Go to",
        ],
        check=False,
    )


def read_list_panes(socket_path: str, pane_format: str) -> str:
    """Return `list-panes -a` output for this picker's format."""
    result = subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "list-panes",
            "-a",
            "-F",
            pane_format,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"tmux list-panes failed (code {result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


def parse_raw_records(
    stdout: str, picker_pane_id: str, orig_window_id: str, orig_pane_id: str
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

        # In the calling window, treat the original pane as the active pane.
        if orig_window_id and window_id == orig_window_id:
            pane_active = 1 if pane_id == orig_pane_id else 0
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
    orig_window_id: str,
    orig_pane_id: str,
) -> list[RawPaneRecord]:
    """Read pane metadata and the local names configured for this picker start.

    Name options are read once here. The picker does not read them again while
    it is open.
    """
    from tmux_goto.config import load_name_settings

    names = load_name_settings(socket_path)
    pane_format = list_panes_format(names.window_option, names.pane_option)
    return parse_raw_records(
        read_list_panes(socket_path, pane_format),
        picker_pane_id,
        orig_window_id,
        orig_pane_id,
    )


def target_pane_id(socket_path: str, target: str) -> str:
    """Return the live pane id for target, or empty when tmux rejects it."""
    result = subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "display-message",
            "-p",
            "-t",
            target,
            "#{pane_id}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


MISSING_TARGET_MESSAGE = "The move target no longer exists."
SWITCH_FAILED_MESSAGE = "Could not move to the selected pane."


def display_client_message(socket_path: str, client_tty: str, message: str) -> None:
    """Show one message on a client. The text is an argument, not a shell command."""
    subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "display-message",
            "-c",
            client_tty,
            message,
        ],
        check=False,
    )


def queue_picker_handoff(
    socket_path: str,
    picker_pane_id: str,
    client_tty: str,
    target: str,
    orig_pane_id: str,
) -> None:
    """Queue picker removal and ``switch-client -Z``.

    The return identity is recorded before this function schedules the queue
    and before the picker process can exit. The visit hook clears it. This
    queue does not. A successful switch acks through the visit hook that runs
    inside ``switch-client``. This script does not unset a bell: a mark that
    lands after that hook must stay.

    Closing the picker pane clears zoom before a background shell can read it,
    so the zoom bit is sampled here. ``-Z`` keeps zoom when the pane close did
    not clear it. Otherwise the script zooms the target again after the switch.
    A failed switch does not ack any bell. A missing pane and a living pane
    whose switch fails are reported separately.
    """
    from tmux_goto.bell import arm_return_event

    # Arm before this function returns. The picker process then exits and
    # tmux activates the original pane. An asynchronous arm inside the
    # handoff script can lose that race and let the visit hook ack it.
    arm_return_event(socket_path, client_tty, orig_pane_id, picker_pane_id)

    def tmux_cmd(*args: str) -> str:
        return shlex.join(["tmux", "-S", socket_path, *args])

    probed = subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "display-message",
            "-p",
            "-t",
            target,
            "#{window_zoomed_flag}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    was_zoomed = probed.returncode == 0 and probed.stdout.strip() == "1"
    kill_cmd = tmux_cmd("kill-pane", "-t", picker_pane_id)
    switch_cmd = tmux_cmd(
        "switch-client",
        "-Z",
        "-c",
        client_tty,
        "-t",
        target,
    )
    # run-shell expands formats before the shell starts. ## keeps this format
    # for the tmux that runs after the pane close.
    # A killed pane id prints an empty line and still exits 0. A target such
    # as "$0:@0.%1" is worse: after that pane is gone it resolves to whatever
    # pane is now current and prints that id. Only the named pane counts.
    named_pane = target.rsplit(".", 1)[-1]
    if not (named_pane.startswith("%") and named_pane[1:].isdigit()):
        named_pane = ""
    named = shlex.quote(named_pane)
    still_there = tmux_cmd("display-message", "-p", "-t", target, "##{pane_id}")
    missing = tmux_cmd("display-message", "-c", client_tty, MISSING_TARGET_MESSAGE)
    failed = tmux_cmd("display-message", "-c", client_tty, SWITCH_FAILED_MESSAGE)
    report = (
        f'if pane_id="$({still_there} 2>/dev/null)" && [ -n "$pane_id" ] '
        f'&& {{ [ -z {named} ] || [ "$pane_id" = {named} ]; }}; '
        f"then {failed} || true; else {missing} || true; fi"
    )
    handoff = f"if {switch_cmd}; then :; else {report}; fi"
    current = tmux_cmd("display-message", "-p", "-t", target, "##{window_zoomed_flag}")
    restore_zoom = tmux_cmd("resize-pane", "-Z", "-t", target)
    commands = [f"{kill_cmd} 2>/dev/null", handoff]
    if was_zoomed:
        commands.append(f'if [ "$({current})" != 1 ]; then {restore_zoom}; fi')
    subprocess.run(
        ["tmux", "-S", socket_path, "run-shell", "-b", "; ".join(commands)],
        check=False,
    )
