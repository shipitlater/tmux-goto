"""Picker state, event transitions, data load, and move requests.

The app orders terminal setup, event reads, state changes, rendering, and
handoff. It does not choose audio players, hook strings, or tmux option scope.
"""

from __future__ import annotations

import os
import select
import time

from tmux_goto.bell import cleanup_orphan_bells, read_pending_bells
from tmux_goto.config import NameSettings, load_name_settings
from tmux_goto.hooks import run_hook_script
from tmux_goto.tmux import (
    guard_worker_server,
    load_pane_records,
    read_rename_target,
    save_rename,
    TmuxError,
    queue_picker_handoff,
    set_picker_border,
    read_server_pid,
    server_identity_from_environ,
)
from tmux_goto.tree import (
    RawPaneRecord,
    build_tree_nodes,
    filter_tree_nodes,
    jump_session_next,
    jump_session_prev,
    jump_window_next,
    jump_window_prev,
)
from tmux_goto.ui.input import InputDecoder, Key, Mouse
from tmux_goto.ui.render import fit_viewport, list_height, render_screen, screen_is_usable
from tmux_goto.ui.terminal import Terminal


_POLL_SECONDS = 0.05
_BELL_INTERVAL = 0.25


class PickerApp:
    """Interactive session, window, and pane picker."""

    def __init__(
        self,
        socket_path: str,
        client_tty: str,
        orig_session_id: str,
        orig_window_id: str,
        orig_pane_id: str,
    ):
        self.socket_path = socket_path
        self.client_tty = client_tty
        self.orig_session_id = orig_session_id
        self.orig_window_id = orig_window_id
        self.orig_pane_id = orig_pane_id
        self.picker_pane_id = os.environ.get("TMUX_PANE", "")
        self.server_pid: str | None = None

        self.all_nodes = []
        self.visible_nodes = []
        self.raw_records_map: dict[str, RawPaneRecord] = {}
        self.current_index = 0
        self.scroll_offset = 0
        self.is_search_mode = False
        self.search_query = ""
        self.menu_open = False
        self.menu_index = 0
        self.menu_message = ""
        self.name_settings = NameSettings("", "")
        self.rename_target = None
        self.rename_text = ""
        self.rename_cursor = 0
        self.rename_selected = False
        self.status_message = ""
        self.saved_key_before_search = None
        self.saved_scroll_before_search = 0
        self._terminal: Terminal | None = None
        self._bell_read_at = time.monotonic()

    def run(self) -> int:
        """Load tmux metadata, then run the event loop. Return a process exit code."""
        if os.environ.get("TMUX"):
            socket_path, server_pid = server_identity_from_environ()
            if socket_path == self.socket_path:
                self.server_pid = server_pid
        if self.server_pid is None:
            self.server_pid = read_server_pid(self.socket_path)
        with guard_worker_server(self.socket_path, self.server_pid):
            self.fetch_data()
            return self.event_loop()

    def fetch_data(self) -> None:
        """Read pane metadata once and place the cursor on the original pane.

        Orphan bell options are cleaned before that read. Unacknowledged bells
        are then read in one server-option pass and stored on pane rows.
        Later refreshes apply pane ids to these nodes and do not read pane
        topology again, and they do not repeat this cursor placement. Local
        name options are fixed by this load. Later option edits apply to the
        next picker, not to this one.
        """
        cleanup_orphan_bells(self.socket_path)
        if self.picker_pane_id:
            set_picker_border(self.socket_path, self.picker_pane_id)
        self.name_settings = load_name_settings(self.socket_path)
        self.load_records(
            load_pane_records(
                self.socket_path,
                self.picker_pane_id,
                self.orig_session_id,
                self.orig_window_id,
                self.orig_pane_id,
                name_settings=self.name_settings,
            )
        )
        self.apply_bell_state(read_pending_bells(self.socket_path))
        self._bell_read_at = time.monotonic()

    def load_records(self, records: list[RawPaneRecord]) -> None:
        """Build the tree from records already parsed for this picker."""
        self.raw_records_map = {record.pane_id: record for record in records}
        self.all_nodes = build_tree_nodes(
            records, self.orig_session_id, self.orig_window_id, self.orig_pane_id
        )
        self.visible_nodes = list(self.all_nodes)
        self.is_search_mode = False
        self.search_query = ""
        self.scroll_offset = 0
        self._select_original_pane()

    def event_loop(self, terminal: Terminal | None = None) -> int:
        """Setup the tty, apply events, and restore on every exit path."""
        self._terminal = terminal or Terminal()
        decoder = InputDecoder()
        descriptor = self._terminal.stdin.fileno()
        try:
            self._terminal.setup()
            self._paint()
            while True:
                if self._terminal.resized:
                    self._terminal.resized = False
                    self._paint()
                self._refresh_bells()
                try:
                    ready, _, _ = select.select(
                        [self._terminal.stdin], [], [], self._input_timeout()
                    )
                except (InterruptedError, ValueError):
                    continue
                if not ready:
                    continue
                try:
                    chunk = os.read(descriptor, 1024)
                except OSError:
                    break
                if not chunk:
                    break
                code = self._read_chunk(decoder, descriptor, chunk)
                if code is not None:
                    return code
        finally:
            self._terminal.restore()
        return 0

    def begin_search(self) -> None:
        """Enter search and remember the selection and scroll to restore on Esc."""
        self.is_search_mode = True
        self.search_query = ""
        if self.visible_nodes and 0 <= self.current_index < len(self.visible_nodes):
            self.saved_key_before_search = self.visible_nodes[self.current_index].key
        else:
            self.saved_key_before_search = None
        self.saved_scroll_before_search = self.scroll_offset

    def cancel_search(self) -> None:
        """Leave search and restore the selection and scroll from before it started."""
        self.is_search_mode = False
        self.search_query = ""
        self.visible_nodes = list(self.all_nodes)
        if self.saved_key_before_search is not None:
            for index, node in enumerate(self.visible_nodes):
                if node.key == self.saved_key_before_search:
                    self.current_index = index
                    break
        self.scroll_offset = self.saved_scroll_before_search

    def update_search(self) -> None:
        """Rebuild the visible tree and keep the selection, or take the first direct match."""
        previous_key = None
        if self.visible_nodes and 0 <= self.current_index < len(self.visible_nodes):
            previous_key = self.visible_nodes[self.current_index].key

        self.visible_nodes = filter_tree_nodes(
            self.all_nodes, self.raw_records_map, self.search_query
        )
        if not self.visible_nodes:
            self.current_index = -1
            self.scroll_offset = 0
            return

        found = -1
        if previous_key is not None:
            for index, node in enumerate(self.visible_nodes):
                if node.key == previous_key:
                    found = index
                    break
        if found >= 0:
            self.current_index = found
            return

        direct = -1
        for index, node in enumerate(self.visible_nodes):
            if node.is_direct_match:
                direct = index
                break
        self.current_index = max(direct, 0)

    def apply_key(self, key: Key) -> int | None:
        """Apply one logical key. Return an exit code when the picker should stop."""
        name = key.name
        if name == "ctrl-c":
            return 0
        if self.rename_target is not None:
            self._apply_rename_key(name)
            self._paint()
            return None
        self.status_message = ""
        if self.menu_open:
            self._apply_menu_key(name)
            self._paint()
            return None
        if name == "up":
            self._move_row(-1)
            self._paint()
            return None
        if name == "down":
            self._move_row(1)
            self._paint()
            return None
        if name == "esc":
            if self.is_search_mode:
                self.cancel_search()
                self._paint()
                return None
            return 0
        if name == "enter":
            return self._activate_current()
        if self.is_search_mode:
            if name == "backspace":
                if self.search_query:
                    self.search_query = self.search_query[:-1]
                    self.update_search()
                    self._paint()
                return None
            if len(name) == 1 and ord(name) >= 32:
                self.search_query += name
                self.update_search()
                self._paint()
            return None
        if name == "q":
            return 0
        if name == "r":
            self.begin_rename()
            self._paint()
            return None
        if name == "m":
            self.menu_open = True
            self.menu_index = 0
            self.menu_message = ""
            self._paint()
            return None
        if name == "/":
            self.begin_search()
            self._paint()
            return None
        if name == "j":
            self._move_row(1)
            self._paint()
            return None
        if name == "k":
            self._move_row(-1)
            self._paint()
            return None
        if name == "J":
            self.current_index = jump_window_next(self.visible_nodes, self.current_index)
            self._paint()
            return None
        if name == "K":
            self.current_index = jump_window_prev(self.visible_nodes, self.current_index)
            self._paint()
            return None
        if name == "l":
            self.current_index = jump_session_next(self.visible_nodes, self.current_index)
            self._paint()
            return None
        if name == "h":
            self.current_index = jump_session_prev(self.visible_nodes, self.current_index)
            self._paint()
            return None
        return None

    def apply_mouse(self, mouse: Mouse) -> int | None:
        """Apply one mouse event. Releases are ignored. A second click moves."""
        if mouse.released:
            return None
        if self.rename_target is not None:
            return None
        if self.menu_open:
            if not screen_is_usable(*self._screen_size()):
                return None
            if mouse.button in (64, 65):
                self.menu_index = 0 if mouse.button == 64 else 1
            elif mouse.button == 0 and mouse.row in (4, 5):
                self.menu_index = mouse.row - 4
                self._run_menu_action()
            self._paint()
            return None
        if mouse.button in (64, 65):
            if self.visible_nodes:
                self._move_row(-1 if mouse.button == 64 else 1)
                self._paint()
            return None
        if mouse.button != 0:
            return None

        columns, rows = self._screen_size()
        if not screen_is_usable(columns, rows):
            return None
        height = list_height(rows)
        if not (2 <= mouse.row <= height + 1):
            return None
        clicked = self.scroll_offset + (mouse.row - 2)
        if not (0 <= clicked < len(self.visible_nodes)):
            return None
        if self.current_index != clicked:
            self.current_index = clicked
            self._paint()
            return None
        return self._handoff(self.visible_nodes[clicked])

    def begin_rename(self) -> None:
        """Open a selected input containing the current storage value."""
        if not self.visible_nodes or not (0 <= self.current_index < len(self.visible_nodes)):
            return
        try:
            target = read_rename_target(
                self.socket_path, self.visible_nodes[self.current_index], self.name_settings
            )
        except (OSError, TmuxError) as exc:
            self.status_message = str(exc)
            return
        self.rename_target = target
        self.rename_text = target.value
        self.rename_cursor = len(target.value)
        self.rename_selected = True
        self.status_message = ""

    def _apply_rename_key(self, name: str) -> None:
        if name == "esc":
            self.rename_target = None
            self.status_message = ""
        elif name == "enter":
            self._save_rename()
        elif name in ("home", "\x01", "end", "\x05", "left", "right"):
            if name in ("home", "\x01"):
                self.rename_cursor = 0
            elif name in ("end", "\x05"):
                self.rename_cursor = len(self.rename_text)
            elif self.rename_selected:
                self.rename_cursor = 0 if name == "left" else len(self.rename_text)
            else:
                self.rename_cursor = max(0, min(len(self.rename_text), self.rename_cursor + (-1 if name == "left" else 1)))
            self.rename_selected = False
        elif name == "\x15":
            self.rename_text = ""
            self.rename_cursor = 0
            self.rename_selected = False
        elif name in ("backspace", "delete") or (len(name) == 1 and name.isprintable()):
            self.status_message = ""
            if self.rename_selected:
                self.rename_text = ""
                self.rename_cursor = 0
            if name == "backspace":
                if self.rename_cursor:
                    self.rename_text = self.rename_text[:self.rename_cursor - 1] + self.rename_text[self.rename_cursor:]
                    self.rename_cursor -= 1
            elif name == "delete":
                self.rename_text = self.rename_text[:self.rename_cursor] + self.rename_text[self.rename_cursor + 1:]
            else:
                self.rename_text = self.rename_text[:self.rename_cursor] + name + self.rename_text[self.rename_cursor:]
                self.rename_cursor += 1
            self.rename_selected = False

    def _save_rename(self) -> None:
        try:
            save_rename(self.socket_path, self.rename_target, self.rename_text)
        except (OSError, TmuxError) as exc:
            self.status_message = str(exc)
            return
        self.rename_target = None
        self.status_message = ""
        try:
            records = load_pane_records(
                self.socket_path, self.picker_pane_id, self.orig_session_id,
                self.orig_window_id, self.orig_pane_id, name_settings=self.name_settings,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self.status_message = f"Name saved; could not refresh: {exc}"
            return
        pending = {node.pane_id for node in self.all_nodes if node.has_bell}
        self.raw_records_map = {record.pane_id: record for record in records}
        self.all_nodes = build_tree_nodes(
            records, self.orig_session_id, self.orig_window_id, self.orig_pane_id
        )
        self.update_search()
        self.apply_bell_state(pending)

    def _apply_menu_key(self, name: str) -> None:
        if name in ("esc", "q", "m"):
            self.menu_open = False
        elif name in ("up", "k"):
            self.menu_index = 0
        elif name in ("down", "j"):
            self.menu_index = 1
        elif name in ("i", "r", "enter"):
            if name != "enter":
                self.menu_index = 0 if name == "i" else 1
            self._run_menu_action()

    def _run_menu_action(self) -> None:
        action = "install" if self.menu_index == 0 else "remove"
        try:
            self.menu_message = run_hook_script(self.socket_path, action, self.server_pid)
        except (OSError, RuntimeError) as exc:
            self.menu_message = f"Failed: {exc}"

    def _read_chunk(self, decoder: InputDecoder, descriptor: int, chunk: bytes) -> int | None:
        pending = chunk
        while True:
            idle_at = time.monotonic() + _POLL_SECONDS
            code = self._dispatch(decoder.feed(pending))
            if code is not None:
                return code
            if not decoder.needs_more():
                return None
            while True:
                self._refresh_bells()
                remaining = max(0.0, idle_at - time.monotonic())
                try:
                    ready, _, _ = select.select(
                        [self._terminal.stdin], [], [], min(remaining, self._input_timeout())
                    )
                except (InterruptedError, ValueError):
                    continue
                # Read queued bytes before resolving idle after a bell read.
                if ready:
                    break
                if time.monotonic() >= idle_at:
                    return self._dispatch(decoder.resolve_idle())
            try:
                pending = os.read(descriptor, 1024)
            except OSError:
                return self._dispatch(decoder.resolve_idle())
            if not pending:
                code = self._dispatch(decoder.resolve_idle())
                if code is not None:
                    return code
                return 0

    def _dispatch(self, events: list[Key | Mouse]) -> int | None:
        for event in events:
            if isinstance(event, Mouse):
                code = self.apply_mouse(event)
            else:
                code = self.apply_key(event)
            if code is not None:
                return code
        return None

    def _select_original_pane(self) -> None:
        target_key = (
            "pane",
            self.orig_session_id,
            self.orig_window_id,
            self.orig_pane_id,
        )
        found = -1
        for index, node in enumerate(self.visible_nodes):
            if node.key == target_key:
                found = index
                break
        self.current_index = max(found, 0)

    def _move_row(self, delta: int) -> None:
        if not self.visible_nodes:
            return
        if delta < 0:
            self.current_index = max(0, self.current_index - 1)
        else:
            self.current_index = min(len(self.visible_nodes) - 1, self.current_index + 1)

    def _activate_current(self) -> int | None:
        if not self.visible_nodes or not (0 <= self.current_index < len(self.visible_nodes)):
            return None
        return self._handoff(self.visible_nodes[self.current_index])

    def _handoff(self, node) -> int:
        """Restore the tty, then switch the client or report a vanished target."""
        if self._terminal is not None:
            self._terminal.restore()
        return queue_picker_handoff(
            self.socket_path,
            self.picker_pane_id,
            self.client_tty,
            node.target,
            node.target_pane_id,
            server_pid=self.server_pid,
        )

    def apply_bell_state(self, pending: set[str]) -> bool:
        """Set ``has_bell`` on pane rows from pane ids. Return whether any changed.

        Session and window rows stay unmarked. The same pane id is applied to
        every pane row, including search copies and each linked-window
        location. Search text, the selection, and scroll are left as they are.
        """
        changed = False
        seen: set[int] = set()
        for node in (*self.all_nodes, *self.visible_nodes):
            identity = id(node)
            if identity in seen or node.node_type != "pane":
                continue
            seen.add(identity)
            has_bell = node.pane_id in pending
            if node.has_bell != has_bell:
                node.has_bell = has_bell
                changed = True
        return changed

    def _refresh_bells(self) -> None:
        """Read bell state once per interval and paint only when it changed."""
        now = time.monotonic()
        if now - self._bell_read_at < _BELL_INTERVAL:
            return
        self._bell_read_at = now
        try:
            pending = read_pending_bells(self.socket_path)
        except (OSError, RuntimeError):
            return
        if self.apply_bell_state(pending):
            self._paint()

    def _input_timeout(self) -> float:
        """Wake for the next bell read even when stdin is idle."""
        remaining = _BELL_INTERVAL - (time.monotonic() - self._bell_read_at)
        if remaining <= 0:
            return 0.0
        return min(_POLL_SECONDS, remaining)

    def _paint(self) -> None:
        columns, rows = self._screen_size()
        if screen_is_usable(columns, rows):
            self.current_index, self.scroll_offset = fit_viewport(
                len(self.visible_nodes),
                self.current_index,
                self.scroll_offset,
                rows,
            )
        frame = render_screen(self, columns, rows)
        if self._terminal is not None:
            self._terminal.write(frame)

    def _screen_size(self) -> tuple[int, int]:
        if self._terminal is None:
            return 80, 24
        return self._terminal.size()
