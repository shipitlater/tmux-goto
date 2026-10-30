"""Build the picker frame from a screen size and selection state.

This module does not start processes or read tmux options. The caller keeps
the selection inside the list; rendering does not change that state.
"""

from __future__ import annotations

from tmux_goto.text import (
    abbreviate_path,
    format_title_display,
    sanitize_text,
    string_width,
    truncate_to_width,
    truncate_with_ellipsis,
)
from tmux_goto.tree import Node


MIN_COLUMNS = 40
MIN_ROWS = 10
NORMAL_GUIDE = "j/k: row | J/K: window | h/l: session | r: rename | /: search | m: hooks | Enter: move | q/Esc: quit"
RENAME_GUIDE = "Enter: save | Esc: cancel | Left/Right: edit | Ctrl+U: clear"
SEARCH_GUIDE = "Up/Down: move | Backspace: delete | Enter: move | Esc: cancel | Ctrl+C: quit"
SEARCH_PROMPT = "/ search windows and panes | m: hooks"
EMPTY_MATCHES = "  No matches"
BELL_MARK = "[!]"
BELL_DETAIL = "Bell: pending"
# Every row keeps this gutter, so a mark does not shift the index or the path.
GUTTER_WIDTH = string_width(BELL_MARK)


def screen_is_usable(columns: int, rows: int) -> bool:
    """True when the tty is large enough to draw the picker."""
    return columns >= MIN_COLUMNS and rows >= MIN_ROWS


def list_height(rows: int) -> int:
    """Tree rows left after the header, two detail rows, and the key guide."""
    return max(1, rows - 4)


def fit_viewport(
    node_count: int, current_index: int, scroll_offset: int, rows: int
) -> tuple[int, int]:
    """Clamp the selection and scroll it into the visible list."""
    if node_count <= 0:
        return -1, 0
    height = list_height(rows)
    current_index = max(0, min(node_count - 1, current_index))
    if current_index < scroll_offset:
        scroll_offset = current_index
    elif current_index >= scroll_offset + height:
        scroll_offset = current_index - height + 1
    return current_index, scroll_offset


def format_node_label(node: Node, show_process: bool, show_flags: bool) -> tuple[str, str]:
    """Return the tree label and the inline auxiliary text."""
    main = f"{node.tree_index} {node.main_name}"
    if node.node_type == "window" and node.is_active_window:
        main += " *"

    if node.node_type in ("session", "window"):
        auxiliary = f" · {node.count_or_path}"
    else:
        auxiliary = ""
        if show_flags:
            flags = ("Z" if node.is_zoomed else "") + ("S" if node.is_sync else "")
            if flags:
                auxiliary += f" [{flags}]"
        if show_process and node.show_process:
            auxiliary += f" · {truncate_with_ellipsis(node.show_process, 15)}"
    return main, auxiliary


def render_screen(state, columns: int, rows: int) -> str:
    """Return the full frame for ``state`` at this size, including cursor control."""
    if not screen_is_usable(columns, rows):
        message = truncate_to_width(
            f"Need at least {MIN_COLUMNS}x{MIN_ROWS} (current {columns}x{rows})",
            columns,
        )
        return "\x1b[H\x1b[2J" + message

    if state.menu_open:
        return _hook_menu(state, columns, rows)

    height = list_height(rows)
    buffer: list[str] = ["\x1b[?25l\x1b[H"]
    buffer.append(_header(state, columns))

    show_flags = columns > 60
    show_process = columns > 45
    labels = [format_node_label(node, show_process, show_flags) for node in state.all_nodes]
    max_label_width = max((string_width(main + aux) for main, aux in labels), default=16)
    path_gap = 5
    min_path_width = 24 if columns >= 80 else 12
    available_extra = max(0, columns - GUTTER_WIDTH - max_label_width - path_gap - min_path_width)
    shift = int(available_extra * 0.30)
    target_label_width = max_label_width + shift
    label_width = min(target_label_width, 52, columns - GUTTER_WIDTH - path_gap - min_path_width)
    path_width = min(68, columns - label_width - GUTTER_WIDTH - path_gap)

    if not state.visible_nodes:
        buffer.append(f"\x1b[33m{truncate_to_width(EMPTY_MATCHES, columns)}\x1b[0m\x1b[K\r\n")
        for _ in range(height - 1):
            buffer.append("\x1b[K\r\n")
    else:
        for row_index in range(height):
            node_index = state.scroll_offset + row_index
            if node_index < len(state.visible_nodes):
                buffer.append(
                    _node_line(
                        state,
                        state.visible_nodes[node_index],
                        node_index == state.current_index,
                        show_process,
                        show_flags,
                        label_width,
                        path_width,
                        path_gap,
                        columns,
                    )
                )
            else:
                buffer.append("\x1b[K\r\n")

    status_text, path_text = _detail(state)
    status_text = getattr(state, "status_message", "") or status_text
    status_text = truncate_with_ellipsis(sanitize_text(status_text), columns)
    path_text = abbreviate_path(sanitize_text(path_text), columns)
    buffer.append(f"\x1b[34m{status_text}\x1b[0m\x1b[K\r\n")
    buffer.append(f"\x1b[90m{path_text}\x1b[0m\x1b[K\r\n")

    renaming = getattr(state, "rename_target", None) is not None
    guide = RENAME_GUIDE if renaming else SEARCH_GUIDE if state.is_search_mode else NORMAL_GUIDE
    buffer.append(f"\x1b[90m{truncate_to_width(guide, columns)}\x1b[0m\x1b[K")
    if renaming:
        _, cursor_column = _rename_header(state, columns)
        buffer.append(f"\x1b[1;{cursor_column}H\x1b[?25h")
    elif state.is_search_mode:
        cursor_column = min(columns, max(1, 1 + string_width(f"/ {state.search_query}")))
        buffer.append(f"\x1b[1;{cursor_column}H\x1b[?25h")
    else:
        buffer.append("\x1b[?25l")
    return "".join(buffer)


def _hook_menu(state, columns: int, rows: int) -> str:
    lines = ["Goto Hooks (this server)", "", "Applies to every pane on this server."]
    for index, label in enumerate(("Install Goto Hooks [i]", "Remove Goto Hooks [r]")):
        text = truncate_to_width("  " + label, columns)
        if index == state.menu_index:
            text = "\x1b[7m" + text + "\x1b[0m"
        lines.append(text)
    lines.extend([
        "", sanitize_text(state.menu_message),
        "Reload or picker use may register hooks again.",
        "Up/Down: select | Enter: run | Esc: back",
    ])
    lines.extend([""] * (rows - len(lines)))
    return "\x1b[?25l\x1b[H\x1b[2J" + "\r\n".join(
        truncate_to_width(line, columns) + "\x1b[K" for line in lines
    )


def _header(state, columns: int) -> str:
    if getattr(state, "rename_target", None) is not None:
        header, _ = _rename_header(state, columns)
    elif state.is_search_mode:
        left = f"/ {state.search_query}"
        direct_count = sum(1 for node in state.visible_nodes if node.is_direct_match)
        if state.search_query:
            count_word = "match" if direct_count == 1 else "matches"
            right = f"{direct_count} {count_word}"
        else:
            right = ""
        left_width = string_width(left)
        right_width = string_width(right)
        if right and left_width + 1 + right_width <= columns:
            header = f"{left}{' ' * (columns - left_width - right_width)}{right}"
        else:
            header = truncate_to_width(left, columns)
    else:
        header = truncate_to_width(SEARCH_PROMPT, columns)
    return f"\x1b[90m{header}\x1b[0m\x1b[K\r\n"


def _rename_header(state, columns: int) -> tuple[str, int]:
    prompt = truncate_with_ellipsis(state.rename_target.label, columns // 2) + ": "
    available = columns - string_width(prompt) - 1
    before = sanitize_text(state.rename_text[:state.rename_cursor])
    after = sanitize_text(state.rename_text[state.rename_cursor:])
    while string_width(before) > available:
        before = before[1:]
    value = truncate_to_width(before + after, available)
    if state.rename_selected:
        value = "\x1b[7m" + value + "\x1b[27m"
    return prompt + value, string_width(prompt + before) + 1


def _detail(state) -> tuple[str, str]:
    nodes = state.visible_nodes
    if nodes and 0 <= state.current_index < len(nodes):
        current = nodes[state.current_index]
        status = f"Location: {current.location} | Process: {current.process}"
        if current.node_type == "pane" and current.has_bell:
            status += f" | {BELL_DETAIL}"
        if current.node_type in ("window", "pane"):
            title = format_title_display(current.custom_name, current.original_name)
            if title:
                status += f" | Name/title: {title}"
        return status, current.path
    return "", ""


def _node_line(
    state,
    node: Node,
    is_selected: bool,
    show_process: bool,
    show_flags: bool,
    label_width: int,
    path_width: int,
    path_gap: int,
    columns: int,
) -> str:
    main, auxiliary = format_node_label(node, show_process, show_flags)
    if node.node_type == "window" and node.is_active_window:
        main = truncate_with_ellipsis(main.removesuffix(" *"), label_width - 2) + " *"
    else:
        main = truncate_with_ellipsis(main, label_width)
    auxiliary_width = label_width - string_width(main)
    auxiliary = truncate_with_ellipsis(auxiliary, auxiliary_width) if auxiliary_width >= 5 else ""
    gutter = _gutter(node)
    path = abbreviate_path(node.count_or_path, path_width) if node.node_type == "pane" else ""
    padding = " " * (label_width - string_width(main + auxiliary) + path_gap) if path else ""
    plain_line = f"{gutter}{main}{auxiliary}{padding}{path}"

    if is_selected:
        is_bold = (
            node.node_type == "session"
            or (node.node_type == "pane" and node.is_active_window and node.is_active_pane)
            or (state.is_search_mode and node.is_direct_match)
        )
        main_part = f"\x1b[1m{main}\x1b[22m" if is_bold else main
        trailing_spaces = " " * (columns - string_width(plain_line))
        line = f"\x1b[7m{gutter}{main_part}{auxiliary}{padding}{path}{trailing_spaces}\x1b[0m"
    else:
        if state.is_search_mode and not node.is_direct_match:
            main_style = "\x1b[2m"
        elif node.node_type == "session":
            main_style = "\x1b[1;34m"
        elif node.node_type == "window":
            main_style = "\x1b[36m"
        elif state.is_search_mode or (
            node.node_type == "pane" and node.is_active_window and node.is_active_pane
        ):
            main_style = "\x1b[1m"
        else:
            main_style = ""
        line = (
            f"{gutter}{main_style}{main}\x1b[0m"
            f"\x1b[90m{auxiliary}\x1b[0m"
            f"{padding}\x1b[90m{path}\x1b[0m"
        )
    return f"{line}\x1b[K\r\n"


def _gutter(node: Node) -> str:
    """Fixed prefix. Only a pane row with an unacknowledged bell is marked."""
    if node.node_type == "pane" and node.has_bell:
        return BELL_MARK
    return " " * GUTTER_WIDTH
