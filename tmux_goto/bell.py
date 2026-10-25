"""Pane bell state stored in tmux server options.

Unacknowledged bells are ``@goto-bell-<pane id>`` set to ``1``. Ack and pane
exit unset that option. Nothing in this module copies the state into a pane
option, a window option, or a file.

Visit hooks run inside tmux. They ack only the pane an attached client is
actually showing, and they skip the original-pane activation that picker
removal creates. That identity stays until the visit hook evaluates it.
"""

from __future__ import annotations

import re
import shlex

BELL_PREFIX = "@goto-bell-"
RETURN_PANE_OPTION = "@goto-return-pane"
RETURN_CLIENT_OPTION = "@goto-return-client"
RETURN_PICKER_OPTION = "@goto-return-picker"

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

# Picker removal is the window-pane-changed that leaves the picker. On tmux
# 3.8 that event's hook_old_pane is the picker id even after the pane is gone
# from the pane list. Another client's select-pane onto the armed pane has
# hook_old_pane equal to the pane they left, and hook_client is empty either
# way, so an empty hook_client is not the return.
_IS_RETURN = (
    "#{&&:"
    "#{?#{@goto-return-pane},1,0},"
    "#{?#{@goto-return-picker},1,0},"
    "#{==:#{hook_pane},#{@goto-return-pane}},"
    "#{==:#{hook_old_pane},#{@goto-return-picker}}"
    "}"
)
_NOT_RETURN = "#{==:#{?" + _IS_RETURN + ",1,0},0}"
# session_attached rejects a detached session whose window is also linked
# into an attached session. window_active_clients is then non-zero even
# though this session change is not the attached client's visit.
# pane_active is the event pane. A later command in the same tmux list has
# already left that pane, so an intermediate hook must not ack it.
_ACK_WHEN = (
    "#{&&:"
    f"{_NOT_RETURN},"
    "#{!=:#{pane_modal_flag},1},"
    "#{>:#{window_active_clients},0},"
    "#{>:#{session_attached},0},"
    "#{pane_active}"
    "}"
)
# Picker removal does not fire this hook, so the armed pane is still a
# real visit here. session_attached is required for the same reason as
# the pane visit hook.
_WINDOW_ACK_WHEN = (
    "#{&&:"
    "#{!=:#{pane_modal_flag},1},"
    "#{>:#{window_active_clients},0},"
    "#{>:#{session_attached},0},"
    "#{==:#{hook_window},#{window_id}},"
    "#{!=:#{pane_id},}"
    "}"
)
_CLEAR_RETURN = (
    "set-option -u -s @goto-return-pane; "
    "set-option -u -s @goto-return-client; "
    "set-option -u -s @goto-return-picker"
)


def pane_visit_hook_body() -> str:
    """Ack a pane visit, or clear a handoff return without acking it.

    The two ``if-shell`` commands expand when the hook runs. Clearing the
    return identity is not done by the handoff queue: the visit may run
    before ``switch-client`` or after it, and in both cases the original
    pane can be the current pane. Only the event that leaves the stored
    picker pane is the return. A later ``select-pane`` onto the armed pane
    still acks and leaves the identity in place.
    """
    ack = 'set-option -u -s "@goto-bell-#{hook_pane}"'
    return (
        f"if-shell -F '{_ACK_WHEN}' '{ack}'; "
        f"if-shell -F '{_IS_RETURN}' '{_CLEAR_RETURN}'"
    )


def window_visit_hook_body() -> str:
    """Ack the active pane of a window change that is still on screen.

    This hook does not clear the handoff return identity. Picker removal
    also reports the original pane through ``window-pane-changed``, and
    clearing the identity here would let that later hook ack it.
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
    return tuple(hooks)


def parse_pending_bells(show_options_text: str) -> set[str]:
    """Return pane ids whose server option value is ``1``.

    ``@goto-bell-sound`` and the handoff return options are not bell state.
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


def arm_return_event(
    socket_path: str, client_tty: str, pane_id: str, picker_pane_id: str
) -> None:
    """Remember the pane picker removal will activate.

    Used when a move fails before the handoff queue runs, so the picker's
    exit is not treated as a visit. The visit hook clears these options.
    """
    from tmux_goto.tmux import run_tmux

    values = (
        (RETURN_PANE_OPTION, pane_id),
        (RETURN_CLIENT_OPTION, client_tty),
        (RETURN_PICKER_OPTION, picker_pane_id),
    )
    for name, value in values:
        if value == "":
            continue
        result = run_tmux(socket_path, ["set-option", "-s", name, value])
        if result.returncode != 0:
            detail = result.stderr.strip()
            raise RuntimeError(
                f"tmux set-option failed (code {result.returncode}): {detail}"
            )
