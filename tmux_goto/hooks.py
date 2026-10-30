"""Register or remove the reserved Goto hook names on one server.

Only explicit local hook arrays are extended; inherited hooks stay inherited.
No previous binding, hook body, or ownership history is stored.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass

from tmux_goto.bell import (
    CLOSE_OPTION, CLOSING_OPTION, VISITS_OPTION,
    close_boundary_hooks, state_hooks,
)
from tmux_goto.config import PLUGIN_ROOT
from tmux_goto.focus import clear_focus_state, focus_hooks
from tmux_goto.tmux import TmuxError, _tmux_quote, read_server_pid, run_tmux, shell_quote

HOOK_ENTRY = PLUGIN_ROOT / "goto-hooks.py"
_WINDOW_HOOKS = ("pane-bell", "pane-exited", "window-pane-changed")
_PANE_HOOKS = ("pane-bell", "pane-exited")
_SESSION_HOOKS = ("session-window-changed", "client-session-changed", "client-attached", "after-set-hook",
                  "client-focus-in", "client-focus-out", "client-detached")
_HOOK_ORDER = _WINDOW_HOOKS + _SESSION_HOOKS


@dataclass(frozen=True)
class HookTarget:
    """A global hook or an existing explicit local hook array."""
    scope: str
    target: str
    hook: str


def run_hook_script(socket_path: str, action: str, server_pid: str | None = None) -> str:
    """Run the independent hook entry point from any pane working directory."""
    if server_pid is None:
        server_pid = read_server_pid(socket_path)
    result = subprocess.run(
        [sys.executable, "-B", str(HOOK_ENTRY), action, "--socket", socket_path,
         "--server-pid", server_pid], capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise TmuxError(result.stderr.strip() or "could not manage Goto hooks")
    return result.stdout.strip()


def install_hooks(socket_path: str) -> None:
    """Register named hooks without retaining their previous contents."""
    merge_hook_targets(socket_path, collect_hook_targets(socket_path))
    _install_close_boundaries(socket_path)
    _tmux_ok(socket_path, ["set-option", "-s", VISITS_OPTION, "1"], "cannot enable visit hooks")


def remove_hooks(socket_path: str) -> None:
    """Remove only reserved Goto entries from currently existing hook tables."""
    commands = []
    for target in collect_hook_targets(socket_path):
        if commands:
            commands.append(";")
        if target.scope == "global":
            commands.extend(["set-hook", "-gu", f"{target.hook}[tmux-goto]"])
        else:
            commands.extend(["if-shell", "-F", _array_exists_format(target),
                             _unset_hook_command(target.scope, target.target, target.hook), ""])
    for name, _body in close_boundary_hooks():
        commands.extend([";", "set-hook", "-gu", name])
    for name in (VISITS_OPTION, CLOSE_OPTION, CLOSING_OPTION):
        commands.extend([";", "set-option", "-suq", name])
    _tmux_ok(socket_path, commands, "cannot remove Goto hooks")
    clear_focus_state(socket_path)


def ensure_picker_close_hook(socket_path: str) -> None:
    """Prepare only the executor needed to close a direct picker."""
    merge_hook_targets(socket_path, collect_hook_targets(socket_path, ("after-set-hook",)))
    _install_close_boundaries(socket_path)


def _install_close_boundaries(socket_path: str) -> None:
    for name, body in close_boundary_hooks():
        _tmux_ok(socket_path, ["set-hook", "-g", name, body], f"cannot register {name}")
    _tmux_ok(socket_path, ["set-option", "-s", CLOSE_OPTION, "1"], "cannot enable picker close")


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
    """Set one reserved key, keeping unrelated keys and local inheritance."""
    bodies = {name.partition("[")[0]: body for name, body in state_hooks()}
    for name, body in focus_hooks():
        hook = name.partition("[")[0]
        bodies[hook] = bodies[hook] + " ; " + body if hook in bodies else body
    if any(target.hook == "pane-bell" for target in targets):
        pid = read_server_pid(socket_path)
        command = (
            f"{shell_quote(sys.executable)} -B {shell_quote(str(PLUGIN_ROOT / 'tmux-goto.py'))}"
            f" sound --socket {shell_quote(socket_path)} --server-pid {pid}"
        ).replace("#", "##") + " --pane '#{hook_pane}' >/dev/null 2>&1; :"
        bodies["pane-bell"] += "; run-shell -b " + _tmux_quote(command)
    commands = []
    for target in targets:
        if commands:
            commands.append(";")
        if target.scope == "global":
            commands.extend(["set-hook", "-g", f"{target.hook}[tmux-goto]", bodies[target.hook]])
        else:
            commands.extend(["if-shell", "-F", _array_exists_format(target),
                             _set_hook_command(target, bodies[target.hook]), ""])
    if commands:
        _tmux_ok(socket_path, commands, "cannot register Goto hooks")


def _global_target(socket_path: str, hook: str, show_args: tuple[str, ...]) -> HookTarget:
    _read_hook_array(socket_path, list(show_args), "global", "", hook, required=True)
    return HookTarget("global", "", hook)


def _read_hook_array(socket_path: str, show_args: list[str], scope: str,
                     target: str, hook: str, *, required: bool) -> HookTarget | None:
    result = run_tmux(socket_path, [*show_args, "-F", "#{option_name}", hook])
    if result.returncode != 0:
        if required:
            raise TmuxError(result.stderr.strip() or f"cannot read {hook}")
        return None
    return HookTarget(scope, target, hook) if result.stdout else None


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
    raise TmuxError(f"cannot guard {target.scope} hook {hook}")


def _set_hook_command(target: HookTarget, body: str) -> str:
    name = _tmux_quote(f"{target.hook}[tmux-goto]")
    quoted = _tmux_quote(body)
    if target.scope == "window":
        return f"set-hook -w -t {target.target} {name} {quoted}"
    if target.scope == "pane":
        return f"set-hook -p -t {target.target} {name} {quoted}"
    if target.scope == "session":
        return f"set-hook -t {target.target} {name} {quoted}"
    raise TmuxError(f"cannot set {target.scope} hook {target.hook}")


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
    raise TmuxError(f"cannot unset {scope} hook {hook}")


def _tmux_ok(socket_path: str, args: list[str], message: str):
    result = run_tmux(socket_path, args)
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise TmuxError(detail or message)
    return result
