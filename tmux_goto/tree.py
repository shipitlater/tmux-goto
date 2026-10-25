"""Session, window, and pane tree transforms. No process or tmux I/O."""

from __future__ import annotations

import dataclasses

from tmux_goto.text import sanitize_text


@dataclasses.dataclass(slots=True)
class RawPaneRecord:
    session_id: str
    session_name: str
    session_windows: int
    window_id: str
    window_index: int
    window_name: str
    window_active: int
    pane_id: str
    pane_index: int
    pane_title: str
    pane_current_command: str
    pane_current_path: str
    pane_active: int
    pane_modal_flag: int
    window_modal_pane: str
    window_custom_name: str
    pane_custom_name: str
    pane_zoomed_flag: int = 0
    pane_synchronized: int = 0


@dataclasses.dataclass(slots=True)
class Node:
    node_type: str  # 'session' | 'window' | 'pane'
    key: tuple
    session_id: str
    session_name: str
    window_id: str
    window_index: int
    pane_id: str
    pane_index: int
    target: str
    target_pane_id: str
    display_name: str
    original_name: str
    process: str
    path: str
    location: str
    is_active_window: bool = False
    is_active_pane: bool = False
    is_direct_match: bool = True
    prefix: str = ""
    label: str = ""
    tree_index: str = ""
    main_name: str = ""
    is_current_location: bool = False
    is_zoomed: bool = False
    is_sync: bool = False
    show_process: str = ""
    count_or_path: str = ""
    custom_name: str = ""
    has_bell: bool = False


def build_tree_nodes(
    records: list[RawPaneRecord],
    orig_session_id: str = "",
    orig_window_id: str = "",
    orig_pane_id: str = "",
) -> list[Node]:
    """Build session, window, and pane nodes from parsed records."""
    sessions_order: list[str] = []
    session_names: dict[str, str] = {}
    windows_map: dict[str, dict[tuple[str, str], list[RawPaneRecord]]] = {}

    for r in records:
        if r.session_id not in session_names:
            sessions_order.append(r.session_id)
            session_names[r.session_id] = r.session_name
            windows_map[r.session_id] = {}
        w_key = (r.session_id, r.window_id)
        if w_key not in windows_map[r.session_id]:
            windows_map[r.session_id][w_key] = []
        windows_map[r.session_id][w_key].append(r)

    # Sort sessions by name, then session id.
    sorted_sessions = sorted(sessions_order, key=lambda sid: (session_names[sid], sid))

    nodes: list[Node] = []

    for sid in sorted_sessions:
        s_name = session_names[sid]
        w_items = list(windows_map[sid].items())
        # Sort windows by index, then window id.
        sorted_windows = sorted(
            w_items, key=lambda item: (item[1][0].window_index, item[1][0].window_id)
        )

        # Choose the session's active window and its representative pane.
        session_active_window = None
        for _, panes in sorted_windows:
            if panes[0].window_active:
                session_active_window = panes
                break
        if session_active_window is None and sorted_windows:
            session_active_window = sorted_windows[0][1]

        session_rep_pane: RawPaneRecord | None = None
        if session_active_window:
            for p in session_active_window:
                if p.pane_active:
                    session_rep_pane = p
                    break
            if session_rep_pane is None and session_active_window:
                session_rep_pane = session_active_window[0]

        session_target = (
            f"{sid}:{session_rep_pane.window_id}.{session_rep_pane.pane_id}"
            if session_rep_pane
            else f"{sid}:0.0"
        )
        session_target_pane = session_rep_pane.pane_id if session_rep_pane else ""
        session_proc = session_rep_pane.pane_current_command if session_rep_pane else ""
        session_path = session_rep_pane.pane_current_path if session_rep_pane else ""
        session_loc = (
            f"{s_name}:{session_rep_pane.window_index}.{session_rep_pane.pane_index}"
            if session_rep_pane
            else f"{s_name}:0.0"
        )

        num_windows = len(sorted_windows)
        win_word = "window" if num_windows == 1 else "windows"
        session_label = f"● {sanitize_text(s_name)} [{num_windows} {win_word}]"

        session_node = Node(
            node_type="session",
            key=("session", sid),
            session_id=sid,
            session_name=s_name,
            window_id=session_rep_pane.window_id if session_rep_pane else "",
            window_index=session_rep_pane.window_index if session_rep_pane else 0,
            pane_id=session_rep_pane.pane_id if session_rep_pane else "",
            pane_index=session_rep_pane.pane_index if session_rep_pane else 0,
            target=session_target,
            target_pane_id=session_target_pane,
            display_name=s_name,
            original_name=s_name,
            process=session_proc,
            path=session_path,
            location=session_loc,
            label=session_label,
            prefix="",
            tree_index="●",
            main_name=sanitize_text(s_name),
            is_current_location=False,
            is_zoomed=False,
            is_sync=False,
            show_process="",
            count_or_path=f"{num_windows} {win_word}",
        )
        nodes.append(session_node)

        for w_idx, ((_, wid), panes) in enumerate(sorted_windows):
            is_last_window = w_idx == len(sorted_windows) - 1
            w_prefix = "  └─ " if is_last_window else "  ├─ "
            pane_base_indent = "     " if is_last_window else "  │  "

            # Prefer a non-empty local custom name, including whitespace.
            raw_w = panes[0]
            w_display = (
                raw_w.window_custom_name if raw_w.window_custom_name != "" else raw_w.window_name
            )

            # Sort panes by index, then pane id.
            sorted_panes = sorted(panes, key=lambda p: (p.pane_index, p.pane_id))

            # Choose the window's active pane.
            win_rep_pane = None
            for p in sorted_panes:
                if p.pane_active:
                    win_rep_pane = p
                    break
            if win_rep_pane is None and sorted_panes:
                win_rep_pane = sorted_panes[0]

            win_target = f"{sid}:{wid}.{win_rep_pane.pane_id}" if win_rep_pane else f"{sid}:{wid}.0"
            win_target_pane = win_rep_pane.pane_id if win_rep_pane else ""
            win_proc = win_rep_pane.pane_current_command if win_rep_pane else ""
            win_path = win_rep_pane.pane_current_path if win_rep_pane else ""
            win_loc = (
                f"{s_name}:{raw_w.window_index}.{win_rep_pane.pane_index}"
                if win_rep_pane
                else f"{s_name}:{raw_w.window_index}.0"
            )

            active_mark = "*" if raw_w.window_active else ""
            win_label = f"{raw_w.window_index}: {sanitize_text(w_display)}{active_mark}"

            has_custom_w = raw_w.window_custom_name != ""
            clean_orig_w = sanitize_text(raw_w.window_name)
            if has_custom_w:
                w_main = f"@{sanitize_text(raw_w.window_custom_name)}"
            else:
                w_main = clean_orig_w

            num_panes = len(sorted_panes)
            pane_word = "pane" if num_panes == 1 else "panes"

            win_node = Node(
                node_type="window",
                key=("window", sid, wid),
                session_id=sid,
                session_name=s_name,
                window_id=wid,
                window_index=raw_w.window_index,
                pane_id=win_rep_pane.pane_id if win_rep_pane else "",
                pane_index=win_rep_pane.pane_index if win_rep_pane else 0,
                target=win_target,
                target_pane_id=win_target_pane,
                display_name=w_display,
                original_name=raw_w.window_name,
                process=win_proc,
                path=win_path,
                location=win_loc,
                is_active_window=bool(raw_w.window_active),
                prefix=w_prefix,
                label=win_label,
                tree_index=f"{w_prefix}{raw_w.window_index}:",
                main_name=w_main,
                is_current_location=False,
                is_zoomed=False,
                is_sync=False,
                show_process="",
                count_or_path=f"{num_panes} {pane_word}",
                custom_name=raw_w.window_custom_name,
            )
            nodes.append(win_node)

            for p_idx, p in enumerate(sorted_panes):
                is_last_pane = p_idx == len(sorted_panes) - 1
                p_prefix = f"{pane_base_indent}└─ " if is_last_pane else f"{pane_base_indent}├─ "

                p_display = (
                    p.pane_custom_name if p.pane_custom_name != "" else p.pane_current_command
                )
                p_label = f"{raw_w.window_index}.{p.pane_index}: {sanitize_text(p_display)}"
                p_target = f"{sid}:{wid}.{p.pane_id}"
                p_loc = f"{s_name}:{raw_w.window_index}.{p.pane_index}"

                clean_cmd = sanitize_text(p.pane_current_command)
                has_custom_p = p.pane_custom_name != ""
                clean_custom_p = sanitize_text(p.pane_custom_name) if has_custom_p else ""

                if has_custom_p:
                    p_main = f"@{clean_custom_p}"
                else:
                    p_main = clean_cmd

                # Omit the process when the list name already shows it.
                # The title stays in the selection detail.
                if not has_custom_p or clean_cmd == clean_custom_p:
                    show_proc = ""
                else:
                    show_proc = clean_cmd

                is_curr_loc = bool(
                    orig_session_id
                    and orig_window_id
                    and orig_pane_id
                    and sid == orig_session_id
                    and wid == orig_window_id
                    and p.pane_id == orig_pane_id
                )

                pane_node = Node(
                    node_type="pane",
                    key=("pane", sid, wid, p.pane_id),
                    session_id=sid,
                    session_name=s_name,
                    window_id=wid,
                    window_index=raw_w.window_index,
                    pane_id=p.pane_id,
                    pane_index=p.pane_index,
                    target=p_target,
                    target_pane_id=p.pane_id,
                    display_name=p_display,
                    original_name=p.pane_title,
                    process=clean_cmd,
                    path=p.pane_current_path,
                    location=p_loc,
                    prefix=p_prefix,
                    label=p_label,
                    tree_index=f"{p_prefix}{raw_w.window_index}.{p.pane_index}:",
                    main_name=p_main,
                    is_active_window=bool(raw_w.window_active),
                    is_current_location=is_curr_loc,
                    is_active_pane=bool(p.pane_active),
                    is_zoomed=bool(p.pane_zoomed_flag),
                    is_sync=bool(p.pane_synchronized),
                    show_process=show_proc,
                    count_or_path=sanitize_text(p.pane_current_path),
                    custom_name=p.pane_custom_name,
                )
                nodes.append(pane_node)

    return nodes


def filter_tree_nodes(
    all_nodes: list[Node], raw_records_map: dict[str, RawPaneRecord], query: str
) -> list[Node]:
    """Keep matching nodes and their ancestors, then rebuild tree glyphs."""
    if not query:
        return all_nodes

    q = query.casefold()

    direct_match_keys = set()
    for n in all_nodes:
        matched = False
        if n.node_type == "session":
            matched = q in n.session_name.casefold()
        elif n.node_type == "window":
            matched = q in n.display_name.casefold() or q in n.original_name.casefold()
        elif n.node_type == "pane":
            rec = raw_records_map.get(n.pane_id)
            pane_title = rec.pane_title if rec else ""
            matched = (
                q in n.display_name.casefold()
                or q in pane_title.casefold()
                or q in n.process.casefold()
                or q in n.path.casefold()
            )
        if matched:
            direct_match_keys.add(n.key)

    included_keys = set()
    for key in direct_match_keys:
        included_keys.add(key)
        k_type = key[0]
        if k_type == "pane":
            _, sid, wid, _ = key
            included_keys.add(("window", sid, wid))
            included_keys.add(("session", sid))
        elif k_type == "window":
            _, sid, _ = key
            included_keys.add(("session", sid))

    filtered: list[Node] = []
    for n in all_nodes:
        if n.key in included_keys:
            new_node = dataclasses.replace(
                n,
                is_direct_match=(n.key in direct_match_keys),
            )
            filtered.append(new_node)

    # Rebuild connectors from the children that remain.
    res_sessions: dict[str, list[Node]] = {}
    res_windows: dict[tuple[str, str], list[Node]] = {}
    session_nodes_map: dict[str, Node] = {}
    window_nodes_map: dict[tuple[str, str], Node] = {}

    for n in filtered:
        if n.node_type == "session":
            res_sessions[n.session_id] = []
            session_nodes_map[n.session_id] = n
        elif n.node_type == "window":
            w_k = (n.session_id, n.window_id)
            if n.session_id in res_sessions:
                res_sessions[n.session_id].append(n)
            res_windows[w_k] = []
            window_nodes_map[w_k] = n
        elif n.node_type == "pane":
            w_k = (n.session_id, n.window_id)
            if w_k in res_windows:
                res_windows[w_k].append(n)

    result_nodes: list[Node] = []
    for sid, w_nodes in res_sessions.items():
        s_node = session_nodes_map[sid]
        result_nodes.append(dataclasses.replace(s_node, prefix="", tree_index="●"))
        for w_idx, w_node in enumerate(w_nodes):
            is_last_w = w_idx == len(w_nodes) - 1
            w_prefix = "  └─ " if is_last_w else "  ├─ "
            pane_indent = "     " if is_last_w else "  │  "
            result_nodes.append(
                dataclasses.replace(
                    w_node,
                    prefix=w_prefix,
                    tree_index=f"{w_prefix}{w_node.window_index}:",
                )
            )

            w_k = (w_node.session_id, w_node.window_id)
            p_nodes = res_windows.get(w_k, [])
            for p_idx, p_node in enumerate(p_nodes):
                is_last_p = p_idx == len(p_nodes) - 1
                p_prefix = f"{pane_indent}└─ " if is_last_p else f"{pane_indent}├─ "
                result_nodes.append(
                    dataclasses.replace(
                        p_node,
                        prefix=p_prefix,
                        tree_index=f"{p_prefix}{w_node.window_index}.{p_node.pane_index}:",
                    )
                )

    return result_nodes


def jump_window_next(nodes: list[Node], current_index: int) -> int:
    """Move to the next window header from the current row."""
    if not nodes or current_index < 0:
        return current_index
    cur_node = nodes[current_index]

    if cur_node.node_type == "session":
        for i in range(current_index + 1, len(nodes)):
            n = nodes[i]
            if n.session_id != cur_node.session_id:
                break
            if n.node_type == "window":
                return i
        return current_index

    cur_win_key = (cur_node.session_id, cur_node.window_id)
    passed_cur_win = False
    for i, n in enumerate(nodes):
        if n.node_type == "window":
            if (n.session_id, n.window_id) == cur_win_key:
                passed_cur_win = True
            elif passed_cur_win:
                return i
    return current_index


def jump_window_prev(nodes: list[Node], current_index: int) -> int:
    """Move to the previous window header from the current row."""
    if not nodes or current_index < 0:
        return current_index
    cur_node = nodes[current_index]

    if cur_node.node_type == "session":
        last_prev_win = None
        for i in range(current_index - 1, -1, -1):
            n = nodes[i]
            if n.session_id != cur_node.session_id and n.node_type == "window":
                last_prev_win = i
                break
        return last_prev_win if last_prev_win is not None else current_index

    cur_win_key = (cur_node.session_id, cur_node.window_id)
    prev_win_index = None
    for i, n in enumerate(nodes):
        if n.node_type == "window":
            if (n.session_id, n.window_id) == cur_win_key:
                break
            prev_win_index = i
    return prev_win_index if prev_win_index is not None else current_index


def jump_session_next(nodes: list[Node], current_index: int) -> int:
    """Move to the next session header from the current row."""
    if not nodes or current_index < 0:
        return current_index
    cur_sid = nodes[current_index].session_id
    for i in range(current_index + 1, len(nodes)):
        if nodes[i].node_type == "session" and nodes[i].session_id != cur_sid:
            return i
    return current_index


def jump_session_prev(nodes: list[Node], current_index: int) -> int:
    """Move to the previous session header from the current row."""
    if not nodes or current_index < 0:
        return current_index
    cur_sid = nodes[current_index].session_id
    last_prev_session = None
    for i in range(current_index - 1, -1, -1):
        if nodes[i].node_type == "session" and nodes[i].session_id != cur_sid:
            last_prev_session = i
            break
    return last_prev_session if last_prev_session is not None else current_index
