"""Socket-fixed tmux commands for the picker.

Each command passes the socket it was given as `-S`. This module does not
run caller-supplied shell strings.
"""

from __future__ import annotations

import shlex
import subprocess

from tmux_goto.tree import RawPaneRecord

# Hardcoded until name options are configurable. O/w and O/p read only the
# local window and pane tables, so global and parent-scope values are not used.
LIST_PANES_FORMAT = (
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
    "''#{O/w:#{?#{==:#{option_name},@window_name},#{q/s:option_value},}} "
    "''#{O/p:#{?#{==:#{option_name},@pane_name},#{q/s:option_value},}} "
    "#{q/s:pane_zoomed_flag} "
    "#{q/s:pane_synchronized}"
)
TOTAL_FIELDS = 19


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


def read_list_panes(socket_path: str) -> str:
    """Return `list-panes -a` output for this picker's format."""
    result = subprocess.run(
        [
            "tmux",
            "-S",
            socket_path,
            "list-panes",
            "-a",
            "-F",
            LIST_PANES_FORMAT,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"tmux list-panes 실패 (code {result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout


def parse_raw_records(
    stdout: str, picker_pane_id: str, orig_window_id: str, orig_pane_id: str
) -> list[RawPaneRecord]:
    """Parse list-panes output into raw pane records."""
    tokens = shlex.split(stdout, comments=False, posix=True)
    if len(tokens) % TOTAL_FIELDS != 0:
        raise ValueError(
            f"출력 토큰 수({len(tokens)})가 기대 필드 수({TOTAL_FIELDS})의 배수가 아닙니다."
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
    """Read pane metadata and local @window_name / @pane_name values."""
    return parse_raw_records(
        read_list_panes(socket_path),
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
) -> None:
    """Queue picker removal and a client switch as one fixed handoff."""
    kill_cmd = shlex.join(
        ["tmux", "-S", socket_path, "kill-pane", "-t", picker_pane_id]
    )
    switch_cmd = shlex.join(
        [
            "tmux",
            "-S",
            socket_path,
            "switch-client",
            "-Z",
            "-c",
            client_tty,
            "-t",
            target,
        ]
    )
    handoff_script = f"{kill_cmd} 2>/dev/null; {switch_cmd}"
    subprocess.run(
        ["tmux", "-S", socket_path, "run-shell", "-b", handoff_script],
        check=False,
    )
