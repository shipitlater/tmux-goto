"""Observe terminal focus reports and conservatively suppress plugin audio."""

from __future__ import annotations

import re

from tmux_goto.tmux import TmuxError, run_tmux


FOCUS_PREFIX = "@goto-runtime-focus-"
_FOCUS_OPTION = re.compile(re.escape(FOCUS_PREFIX) + r"/dev/[A-Za-z0-9_/.-]+$")


def focus_hooks() -> tuple[tuple[str, str], ...]:
    """Record only real client focus reports, scoped to one attachment."""
    clear = 'set-option -suq "' + FOCUS_PREFIX + '#{hook_client}"'
    hooks = []
    for event in ("in", "out"):
        identity = "#{L:#{?#{==:#{client_name},#{hook_client}},#{client_pid}:#{client_created}:" + event + ",}}"
        record = 'set-option -sF "' + FOCUS_PREFIX + '#{hook_client}" "' + identity + '"'
        hooks.append(("client-focus-" + event + "[tmux-goto]", record))
    hooks.extend((name + "[tmux-goto]", clear) for name in ("client-attached", "client-detached"))
    return tuple(hooks)


def clear_focus_state(socket_path: str) -> None:
    """Drop this plugin's focus evidence when its hooks are removed."""
    result = run_tmux(socket_path, ["show-options", "-s", "-F", "#{option_name}"])
    if result.returncode != 0:
        raise TmuxError(result.stderr.strip() or "cannot read focus state")
    commands = []
    for name in result.stdout.splitlines():
        if _FOCUS_OPTION.fullmatch(name):
            if commands:
                commands.append(";")
            commands.extend(["set-option", "-suq", name])
    if commands:
        result = run_tmux(socket_path, commands)
        if result.returncode != 0:
            raise TmuxError(result.stderr.strip() or "cannot clear focus state")


def pane_has_focused_client(socket_path: str, pane_id: str) -> bool:
    """True only after a real focus-in report from a client on this pane.

    list-clients supplies each client's current window and input pane. A
    modal, copy mode, prefix table, read-only or suspended client cannot
    count as input to the underlying program. Query failures keep audio.
    """
    if not pane_id:
        return False
    evidence = (
        "#{O/v:#{?#{==:#{option_name}," + FOCUS_PREFIX
        + "#{client_tty}},#{option_value},}}"
    )
    fmt = "\t".join((
        "#{client_flags}", "#{client_pid}:#{client_created}", evidence,
        "#{pane_id}", "#{window_id}", "#{window_modal_pane}",
        "#{pane_in_mode}", "#{==:#{client_key_table},root}",
    ))
    try:
        enabled = run_tmux(socket_path, ["show-options", "-sv", "focus-events"])
        if enabled.returncode != 0 or enabled.stdout.strip() != "on":
            return False
        result = run_tmux(socket_path, ["list-clients", "-F", fmt])
    except OSError:
        return False
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 8:
            continue
        flags, identity, observed, pane, window, modal, in_mode, root_table = fields
        flags = set(flags.split(","))
        if (
            {"attached", "focused"} <= flags
            and not flags.intersection(("control-mode", "read-only", "suspended"))
            and re.fullmatch(r"[0-9]+:[0-9]+", identity) is not None
            and observed == identity + ":in"
            and pane == pane_id and window.startswith("@")
            and modal == "" and in_mode == "0" and root_table == "1"
        ):
            return True
    return False
