"""Pane bell state stored in tmux server options.

Unacknowledged bells are ``@goto-bell-<pane id>`` set to ``1``. Ack and pane
exit unset that option. Nothing in this module copies the state into a pane
option, a window option, or a file.

Visit hooks run inside tmux. They ack only the pane an attached client is
actually showing, and they skip the temporary activation that picker
removal creates. BEGIN and END events delimit that removal on the global
hook queue.
"""

from __future__ import annotations

import re
import shlex

BELL_PREFIX = "@goto-bell-"
CLOSE_REQUEST = "tmux-goto-picker-close"
CLOSE_HOOK_NAME = "after-set-hook[tmux-goto]"
BEGIN_HOOK_NAME = "@goto-runtime-close-begin"
END_HOOK_NAME = "@goto-runtime-close-end"
BEGIN_OWNER_OPTION = BEGIN_HOOK_NAME + "-command"
END_OWNER_OPTION = END_HOOK_NAME + "-command"
CLOSING_OPTION = "@goto-runtime-closing"

MARK_HOOK_NAME = "pane-bell[tmux-goto]"
MARK_HOOK_BODY = 'set-option -s "@goto-bell-#{hook_pane}" 1'

EXIT_HOOK_NAME = "pane-exited[tmux-goto]"
EXIT_HOOK_BODY = 'set-option -u -s "@goto-bell-#{hook_pane}"'

# Pane and client visits identify the pane with hook_pane. A window change
# leaves hook_pane empty, so that hook uses the window's current pane.
_PANE_VISIT_HOOKS = (
    "window-pane-changed[tmux-goto]",
    "client-session-changed[tmux-goto]",
    "client-attached[tmux-goto]",
)
_WINDOW_VISIT_HOOK = "session-window-changed[tmux-goto]"

_BELL_NAME = re.compile("^" + re.escape(BELL_PREFIX) + r"(%\d+)$")

_VISITS_INSTALLED = "#{O/v:#{?#{==:#{option_name},@goto-runtime-hook-g-window-pane-changed},1,}}"
_CLOSING_PANE = "#{O/v:#{?#{==:#{option_name}," + CLOSING_OPTION + "},#{option_value},}}"
_NOT_CLOSING = "#{==:" + _CLOSING_PANE + ",}"
# session_attached rejects a detached session whose window is also linked
# into an attached session. window_active_clients is then non-zero even
# though this session change is not the attached client's visit.
# pane_active is the event pane. A later command in the same tmux list has
# already left that pane, so an intermediate hook must not ack it.
_ACK_WHEN = (
    "#{&&:"
    f"{_VISITS_INSTALLED},"
    f"{_NOT_CLOSING},"
    "#{!=:#{pane_modal_flag},1},"
    "#{>:#{window_active_clients},0},"
    "#{>:#{session_attached},0},"
    "#{pane_active}"
    "}"
)
# A last-pane removal emits a window or session visit. It belongs to the
# same BEGIN/END range as a pane visit. Other window visits remain normal.
_WINDOW_ACK_WHEN = (
    "#{&&:"
    f"{_VISITS_INSTALLED},"
    f"{_NOT_CLOSING},"
    "#{!=:#{pane_modal_flag},1},"
    "#{>:#{window_active_clients},0},"
    "#{>:#{session_attached},0},"
    "#{==:#{hook_window},#{window_id}},"
    "#{!=:#{pane_id},}"
    "}"
)


def pane_visit_hook_body() -> str:
    """Ack a displayed pane visit outside the picker close event range."""
    ack = 'set-option -u -s "@goto-bell-#{hook_pane}"'
    return f"if-shell -F '{_ACK_WHEN}' '{ack}'"


def window_visit_hook_body() -> str:
    """Ack the active pane of a window change that is still on screen.

    This hook shares the close range with pane and client visits.
    """
    ack = 'set-option -u -s "@goto-bell-#{pane_id}"'
    return f"if-shell -F '{_WINDOW_ACK_WHEN}' '{ack}'"


def state_hooks() -> tuple[tuple[str, str], ...]:
    """Hook name and body pairs. The installer registers these once, not here."""
    pane_body = pane_visit_hook_body()
    window_body = window_visit_hook_body()
    hooks = [
        (MARK_HOOK_NAME, MARK_HOOK_BODY),
        (EXIT_HOOK_NAME, EXIT_HOOK_BODY),
    ]
    hooks.extend((name, pane_body) for name in _PANE_VISIT_HOOKS)
    hooks.append((_WINDOW_VISIT_HOOK, window_body))
    hooks.append((CLOSE_HOOK_NAME, picker_close_hook_body()))
    return tuple(hooks)


_PANE_ID = re.compile(r"^%\d+$")


def bell_pane_ids(show_options_text: str) -> tuple[str, ...]:
    """Return ``@goto-bell-%<digits>`` pane ids in numeric order.

    These ids are deletion candidates, not permission to delete. The option
    value is ignored. ``@goto-bell-sound`` and runtime options are not pane
    state.
    """
    found: list[str] = []
    seen: set[str] = set()
    for raw in show_options_text.splitlines():
        try:
            parts = shlex.split(raw, posix=True)
        except ValueError:
            continue
        if not parts:
            continue
        match = _BELL_NAME.fullmatch(parts[0])
        if match is None:
            continue
        pane_id = match.group(1)
        if pane_id in seen:
            continue
        seen.add(pane_id)
        found.append(pane_id)
    found.sort(key=lambda pane_id: int(pane_id[1:]))
    return tuple(found)


def orphan_cleanup_argv(pane_ids: tuple[str, ...] | list[str]) -> list[str]:
    """Tmux argv that drops bell state only when the pane id is gone.

    Every candidate is one ``if-shell -F`` in the same command list. The
    format test and the unset are that command's then/else pair. Nothing is
    inserted between them. An id that is not ``%<digits>`` is rejected so it
    cannot be interpolated into the format.
    """
    commands: list[str] = []
    for pane_id in pane_ids:
        if _PANE_ID.fullmatch(pane_id) is None:
            raise ValueError(f"invalid pane id: {pane_id}")
        if commands:
            commands.append(";")
        commands.extend(
            (
                "if-shell",
                "-F",
                "#{S:#{W:#{P:#{?#{==:#{pane_id}," + pane_id + "},1,}}}}",
                "",
                f"set-option -suq @goto-bell-{pane_id}",
            )
        )
    return commands


def cleanup_orphan_bells(
    socket_path: str, pane_ids: tuple[str, ...] | list[str] | None = None
) -> None:
    """Unset bell options for the given candidates that no longer exist.

    With ``pane_ids`` omitted, candidates are read once from ``show-options
    -s`` and then deleted through :func:`orphan_cleanup_argv`. A caller that
    passes ids keeps that list: panes created after the read are not added.
    A living pane, including one created between the read and this call,
    keeps its option because the format test runs in tmux at delete time.
    """
    from tmux_goto.tmux import run_tmux

    if pane_ids is None:
        result = run_tmux(socket_path, ["show-options", "-s"])
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise RuntimeError(detail or "cannot read bell options")
        pane_ids = bell_pane_ids(result.stdout)
    argv = orphan_cleanup_argv(pane_ids)
    if not argv:
        return
    result = run_tmux(socket_path, argv)
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise RuntimeError(detail or "cannot clean orphan bells")


def parse_pending_bells(show_options_text: str) -> set[str]:
    """Return pane ids whose server option value is ``1``.

    ``@goto-bell-sound`` and runtime options are not bell state.
    """
    pending: set[str] = set()
    for raw in show_options_text.splitlines():
        try:
            parts = shlex.split(raw, posix=True)
        except ValueError:
            continue
        if len(parts) < 2:
            continue
        match = _BELL_NAME.fullmatch(parts[0])
        if match and parts[1] == "1":
            pending.add(match.group(1))
    return pending


def read_pending_bells(socket_path: str) -> set[str]:
    """Read every unacknowledged pane id with one ``show-options -s``."""
    from tmux_goto.tmux import run_tmux

    result = run_tmux(socket_path, ["show-options", "-s"])
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise RuntimeError(
            f"tmux show-options failed (code {result.returncode}): {detail}"
        )
    return parse_pending_bells(result.stdout)


def picker_close_hook_body() -> str:
    """Close a picker in a NOHOOKS queue using an immutable event target.

    BEGIN, removal events, and END are emitted without a wait in the client
    queue. The global queue processes them in that order, after earlier real
    visits and BEL. END clears the close state.

    after-set-hook captures the request's literal -t as hook_flag_t. A prior
    user hook can delay this executor or remove the picker; a default pane
    must never replace that captured ID. run-shell -C expands native tmux
    commands without starting a shell. NOHOOKS prevents after-set-option
    from pausing between event publication and removal. The client queue
    still emits normal pane, window, and session events and user hooks.
    """
    from tmux_goto.tmux import _tmux_quote

    picker_pane_id = "%PICKER%"
    remove = "kill-pane -t " + picker_pane_id
    begin = "set-hook -E -t " + picker_pane_id + " " + BEGIN_HOOK_NAME
    end = "set-hook -E " + END_HOOK_NAME
    close = begin + " ; " + remove + " ; " + end
    installed = "#{O/v:#{?#{==:#{option_name},@goto-runtime-hook-g-after-set-hook},1,}}"
    exists = "#{S:#{W:#{P:#{?#{==:#{pane_id}," + picker_pane_id + "},1,}}}}"
    command = [
        "if-shell", "-F", "#{&&:" + installed + "," + exists + "}",
        close, "",
    ]
    native = " ".join(_tmux_quote(arg) for arg in command)
    native = native.replace("#", "##").replace(picker_pane_id, "#{hook_flag_t}")
    invoke = "run-shell -C " + _tmux_quote(native)
    when = (
        "#{&&:#{==:#{hook_argument_0}," + CLOSE_REQUEST + "},"
        "#{==:#{hook_flag_R},1},#{m/r:^%[0-9]+$,#{hook_flag_t}},"
        + installed + "}"
    )
    return "if-shell -F " + _tmux_quote(when) + " " + _tmux_quote(invoke)


def close_boundary_hooks() -> tuple[tuple[str, str, str], ...]:
    """Static scalar hooks and their normalized server ownership records.

    No request payload is stored in session, window, or pane options.
    """
    from tmux_goto.tmux import _tmux_quote

    owned = "#{O/v:#{?#{==:#{option_name}," + BEGIN_OWNER_OPTION + "},1,}}"
    when = "#{&&:" + _VISITS_INSTALLED + "," + owned + ",#{m/r:^%[0-9]+$,#{hook_pane}}}"
    begin = "if-shell -F " + _tmux_quote(when) + " " + _tmux_quote('set-option -sF ' + CLOSING_OPTION + ' "#{hook_pane}"')
    owned = "#{O/v:#{?#{==:#{option_name}," + END_OWNER_OPTION + "},1,}}"
    when = "#{&&:" + owned + ",#{m/r:^%[0-9]+$," + _CLOSING_PANE + "}}"
    clear = 'set-option -suq ' + CLOSING_OPTION
    end = "if-shell -F " + _tmux_quote(when) + " " + _tmux_quote(clear)
    return (
        (BEGIN_HOOK_NAME, BEGIN_OWNER_OPTION, begin),
        (END_HOOK_NAME, END_OWNER_OPTION, end),
    )
