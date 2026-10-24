"""tmux 3.8 모달 페인 기반 Herdr 스타일 Goto 트리 피커."""

from __future__ import annotations

import argparse
import codecs
import contextlib
import dataclasses
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import termios
import tty
import unicodedata

MOUSE_REGEX = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")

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


def format_title_display(custom_name: str, orig_title: str) -> str:
    """options 설정 이름과 tmux 타이틀을 목록처럼 '@custom (orig)' 형태로 결합한다."""
    clean_custom = sanitize_text(custom_name).strip()
    clean_orig = sanitize_text(orig_title).strip()
    if clean_custom:
        if clean_orig and clean_orig != clean_custom:
            return f"@{clean_custom} ({clean_orig})"
        return f"@{clean_custom}"
    return clean_orig


def sanitize_text(text: str) -> str:
    """제어 문자를 공백으로 치환하거나 제거하여 터미널 출력을 정제한다."""
    cleaned = []
    for ch in text:
        if ch in "\r\n\t":
            cleaned.append(" ")
        elif ord(ch) < 32 or ord(ch) == 127:
            continue
        else:
            cleaned.append(ch)
    return "".join(cleaned)


def char_width(ch: str) -> int:
    """단일 문자의 표시 폭(열 수)을 계산한다."""
    if unicodedata.combining(ch) > 0 or unicodedata.category(ch).startswith("M"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def string_width(s: str) -> int:
    """문자열의 표시 폭(열 수)을 계산한다. ANSI escape sequence는 제외한다."""
    total = 0
    in_escape = False
    for ch in s:
        if ch == "\x1b":
            in_escape = True
            continue
        if in_escape:
            if ch.isalpha() or ch == "~":
                in_escape = False
            continue
        total += char_width(ch)
    return total


def truncate_to_width(s: str, max_width: int) -> str:
    """지정한 최대 표시 폭을 넘지 않도록 문자열을 자른다."""
    if max_width <= 0:
        return ""
    cur_width = 0
    result = []
    in_escape = False
    for ch in s:
        if ch == "\x1b":
            in_escape = True
            result.append(ch)
            continue
        if in_escape:
            result.append(ch)
            if ch.isalpha() or ch == "~":
                in_escape = False
            continue
        w = char_width(ch)
        if cur_width + w > max_width:
            break
        cur_width += w
        result.append(ch)
    return "".join(result)


def truncate_with_ellipsis(s: str, max_width: int) -> str:
    """지정한 최대 표시 폭을 넘지 않도록 자르고 필요하면 말줄임표(…)를 붙인다."""
    if max_width <= 0:
        return ""
    if string_width(s) <= max_width:
        return s
    ellipsis_w = char_width("…")
    if max_width <= ellipsis_w:
        return truncate_to_width("…", max_width)
    return truncate_to_width(s, max_width - ellipsis_w) + "…"


def abbreviate_path(path: str, max_width: int) -> str:
    """말단 디렉터리를 우선 보존하여 '…/macOS/Setup'처럼 축약한다."""
    if not path or max_width <= 0:
        return ""
    if string_width(path) <= max_width:
        return path
    parts = [p for p in path.split("/") if p]
    if not parts:
        return truncate_to_width(path, max_width)

    cur = ""
    for p in reversed(parts):
        candidate = f"…/{p}{cur}" if cur else f"…/{p}"
        if string_width(candidate) <= max_width:
            cur = f"/{p}{cur}" if cur else f"/{p}"
        else:
            break
    if cur:
        return f"…{cur}"
    return truncate_to_width(f"…/{parts[-1]}", max_width)


def format_node_label(node: Node, show_process: bool, show_zs: bool) -> tuple[str, str]:
    """트리·이름과 인라인 보조 정보를 분리한다."""
    main = f"{node.tree_index} {node.main_name}"
    if node.node_type == "window" and node.is_active_window:
        main += " *"

    if node.node_type in ("session", "window"):
        auxiliary = f" · {node.count_or_path}"
    else:
        auxiliary = ""
        if show_zs:
            flags = ("Z" if node.is_zoomed else "") + ("S" if node.is_sync else "")
            if flags:
                auxiliary += f" [{flags}]"
        if show_process and node.show_process:
            auxiliary += f" · {truncate_with_ellipsis(node.show_process, 15)}"
    return main, auxiliary


def parse_raw_records(
    stdout: str, picker_pane_id: str, orig_window_id: str, orig_pane_id: str
) -> list[RawPaneRecord]:
    """list-panes 출력을 파싱하여 RawPaneRecord 목록을 반환한다."""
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

        # 피커 자신 페인은 제외
        if picker_pane_id and pane_id == picker_pane_id:
            continue

        # 호출한 윈도우에서는 원래 페인을 활성 페인으로 취급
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


def build_tree_nodes(
    records: list[RawPaneRecord],
    orig_session_id: str = "",
    orig_window_id: str = "",
    orig_pane_id: str = "",
) -> list[Node]:
    """파싱된 레코드를 기반으로 Session-Window-Pane 계층 구조 노드 목록을 생성한다."""
    # 세션별 그룹화
    # sessions[session_id] = { 'name': session_name, 'windows': { (session_id, window_id): [pane_record, ...] } }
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

    # 세션 정렬: 세션 이름순, 동률 시 세션 ID순
    sorted_sessions = sorted(sessions_order, key=lambda sid: (session_names[sid], sid))

    nodes: list[Node] = []

    for sid in sorted_sessions:
        s_name = session_names[sid]
        w_items = list(windows_map[sid].items())
        # 윈도우 정렬: window_index순, 동률 시 window_id순
        sorted_windows = sorted(
            w_items, key=lambda item: (item[1][0].window_index, item[1][0].window_id)
        )

        # 세션의 대표 활성 윈도우 및 대표 페인 찾기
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

        # 윈도우 및 페인 노드 생성
        for w_idx, ((_, wid), panes) in enumerate(sorted_windows):
            is_last_window = w_idx == len(sorted_windows) - 1
            w_prefix = "  └─ " if is_last_window else "  ├─ "
            pane_base_indent = "     " if is_last_window else "  │  "

            # 윈도우 표시 이름 계산: local custom name 우선 (빈 문자열이 아니면 공백 포함 보존)
            raw_w = panes[0]
            w_display = (
                raw_w.window_custom_name if raw_w.window_custom_name != "" else raw_w.window_name
            )

            # 페인 정렬: pane_index순, 동률 시 pane_id순
            sorted_panes = sorted(panes, key=lambda p: (p.pane_index, p.pane_id))

            # 윈도우 대표 활성 페인 찾기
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

                # 목록 이름에 이미 같은 프로세스가 있으면 생략한다. Title은 선택 상세에 표시한다.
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
    """검색어에 따라 일치하는 노드와 조상 컨텍스트 노드만 추출하고 트리 기호를 재계산한다."""
    if not query:
        # 빈 검색어는 전체 노드 그대로 반환
        return all_nodes

    q = query.casefold()

    # 노드별 직접 매칭 여부 판정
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

    # 포함할 노드 키와 그 조상 키 식별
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

    # 포함된 노드 필터링
    filtered: list[Node] = []
    for n in all_nodes:
        if n.key in included_keys:
            # 복사하여 is_direct_match 설정
            new_node = dataclasses.replace(
                n,
                is_direct_match=(n.key in direct_match_keys),
            )
            filtered.append(new_node)

    # 트리 연결 기호 재계산: 결과 목록에 남은 자식 기준으로 다시 계산
    # 구조: sessions -> windows -> panes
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


# =============================================================================
# 탐색 점프 함수
# =============================================================================


def jump_window_next(nodes: list[Node], current_index: int) -> int:
    """소속 윈도우의 다음 윈도우 헤더로 이동한다."""
    if not nodes or current_index < 0:
        return current_index
    cur_node = nodes[current_index]

    if cur_node.node_type == "session":
        # 세션 헤더: 해당 세션의 첫 윈도우 헤더로 이동
        for i in range(current_index + 1, len(nodes)):
            n = nodes[i]
            if n.session_id != cur_node.session_id:
                break
            if n.node_type == "window":
                return i
        return current_index

    # 윈도우 또는 페인 행: 소속 윈도우의 다음 윈도우 헤더
    # 전체 윈도우 헤더 중 현재 소속 윈도우보다 뒤에 위치한 첫 윈도우 헤더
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
    """소속 윈도우의 이전 윈도우 헤더로 이동한다."""
    if not nodes or current_index < 0:
        return current_index
    cur_node = nodes[current_index]

    if cur_node.node_type == "session":
        # 세션 헤더: 이전 세션의 마지막 윈도우 헤더로 이동
        last_prev_win = None
        for i in range(current_index - 1, -1, -1):
            n = nodes[i]
            if n.session_id != cur_node.session_id and n.node_type == "window":
                last_prev_win = i
                break
        return last_prev_win if last_prev_win is not None else current_index

    # 윈도우 또는 페인 행: 소속 윈도우의 이전 윈도우 헤더
    cur_win_key = (cur_node.session_id, cur_node.window_id)
    prev_win_index = None
    for i, n in enumerate(nodes):
        if n.node_type == "window":
            if (n.session_id, n.window_id) == cur_win_key:
                break
            prev_win_index = i
    return prev_win_index if prev_win_index is not None else current_index


def jump_session_next(nodes: list[Node], current_index: int) -> int:
    """소속 세션의 다음 세션 헤더로 이동한다."""
    if not nodes or current_index < 0:
        return current_index
    cur_sid = nodes[current_index].session_id
    for i in range(current_index + 1, len(nodes)):
        if nodes[i].node_type == "session" and nodes[i].session_id != cur_sid:
            return i
    return current_index


def jump_session_prev(nodes: list[Node], current_index: int) -> int:
    """소속 세션의 이전 세션 헤더로 이동한다."""
    if not nodes or current_index < 0:
        return current_index
    cur_sid = nodes[current_index].session_id
    last_prev_session = None
    for i in range(current_index - 1, -1, -1):
        if nodes[i].node_type == "session" and nodes[i].session_id != cur_sid:
            last_prev_session = i
            break
    return last_prev_session if last_prev_session is not None else current_index


# =============================================================================
# TUI 앱 클래스
# =============================================================================


class TmuxGotoPicker:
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

        self.all_nodes: list[Node] = []
        self.visible_nodes: list[Node] = []
        self.raw_records_map: dict[str, RawPaneRecord] = {}

        self.current_index: int = 0
        self.scroll_offset: int = 0
        self.is_search_mode: bool = False
        self.search_query: str = ""

        self.saved_key_before_search: tuple | None = None
        self.saved_scroll_before_search: int = 0

        self.resized: bool = False
        self.old_termios: list | None = None

    def fetch_data(self) -> None:
        """tmux 서버에서 list-panes 메타데이터를 수집하고 모델을 구성한다."""
        if self.picker_pane_id:
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    self.socket_path,
                    "set-option",
                    "-p",
                    "-t",
                    self.picker_pane_id,
                    "pane-border-format",
                    "tmux Go to",
                ],
                check=False,
            )

        cmd = [
            "tmux",
            "-S",
            self.socket_path,
            "list-panes",
            "-a",
            "-F",
            LIST_PANES_FORMAT,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise RuntimeError(
                f"tmux list-panes 실패 (code {result.returncode}): {result.stderr.strip()}"
            )

        records = parse_raw_records(
            result.stdout,
            self.picker_pane_id,
            self.orig_window_id,
            self.orig_pane_id,
        )
        self.raw_records_map = {r.pane_id: r for r in records}
        self.all_nodes = build_tree_nodes(
            records, self.orig_session_id, self.orig_window_id, self.orig_pane_id
        )
        self.visible_nodes = list(self.all_nodes)

        # 초기 커서: 원래 페인 찾기
        target_key = (
            "pane",
            self.orig_session_id,
            self.orig_window_id,
            self.orig_pane_id,
        )
        found_idx = -1
        for i, n in enumerate(self.visible_nodes):
            if n.key == target_key:
                found_idx = i
                break
        self.current_index = max(found_idx, 0)

    def get_term_size(self) -> tuple[int, int]:
        """현재 터미널 창의 너비와 높이를 조회한다."""
        try:
            sz = os.get_terminal_size(sys.stdout.fileno())
            return sz.columns, sz.lines
        except OSError:
            return 80, 24

    def render(self) -> None:
        """터미널 화면을 전체 렌더링한다."""
        cols, rows = self.get_term_size()

        # 최소 크기 확인: 너비 40열, 높이 10행
        if cols < 40 or rows < 10:
            msg = truncate_to_width(f"화면 크기 부족: 40x10 이상 필요 (현재 {cols}x{rows})", cols)
            out = "\x1b[H\x1b[2J" + msg
            sys.stdout.write(out)
            sys.stdout.flush()
            return

        # 검색 1행, 선택 상세 2행, 키 가이드 1행을 제외한 목록 높이
        list_height = max(1, rows - 4)

        # 스크롤 보정
        if self.visible_nodes:
            self.current_index = max(0, min(len(self.visible_nodes) - 1, self.current_index))
            if self.current_index < self.scroll_offset:
                self.scroll_offset = self.current_index
            elif self.current_index >= self.scroll_offset + list_height:
                self.scroll_offset = self.current_index - list_height + 1
        else:
            self.current_index = -1
            self.scroll_offset = 0

        buffer: list[str] = ["\x1b[?25l\x1b[H"]  # 커서 숨김 및 홈 위치

        # 1. 헤더 행 (검색 영역)
        if self.is_search_mode:
            left = f"/ {self.search_query}"
            direct_count = sum(1 for n in self.visible_nodes if n.is_direct_match)
            if self.search_query:
                count_word = "match" if direct_count == 1 else "matches"
                right = f"{direct_count} {count_word}"
            else:
                right = ""

            left_w = string_width(left)
            right_w = string_width(right)

            if right and left_w + 1 + right_w <= cols:
                padding_w = cols - left_w - right_w
                header_text = f"{left}{' ' * padding_w}{right}"
            else:
                header_text = truncate_to_width(left, cols)
        else:
            header_text = truncate_to_width("/ search windows and panes", cols)

        buffer.append(f"\x1b[90m{header_text}\x1b[0m\x1b[K\r\n")

        # 경로 시작 위치는 창 크기에 비례하여 상대적으로 조절되고, 여유 공간에 따라 오른쪽으로 유연하게 배치된다.
        show_zs = cols > 60
        show_proc = cols > 45
        labels = [format_node_label(n, show_proc, show_zs) for n in self.all_nodes]
        max_label_w = max((string_width(main + aux) for main, aux in labels), default=16)
        path_gap = 5
        gutter_w = 2
        min_path_w = 24 if cols >= 80 else 12
        available_extra = max(0, cols - gutter_w - max_label_w - path_gap - min_path_w)
        shift = int(available_extra * 0.30)
        target_label_w = max_label_w + shift
        label_w = min(target_label_w, 52, cols - gutter_w - path_gap - min_path_w)
        path_w = min(68, cols - label_w - gutter_w - path_gap)

        # 2. 목록 영역
        if not self.visible_nodes:
            # 검색 결과 없음
            empty_msg = truncate_to_width("  검색 결과 없음", cols)
            buffer.append(f"\x1b[33m{empty_msg}\x1b[0m\x1b[K\r\n")
            for _ in range(list_height - 1):
                buffer.append("\x1b[K\r\n")
        else:
            for row_i in range(list_height):
                node_idx = self.scroll_offset + row_i
                if node_idx < len(self.visible_nodes):
                    node = self.visible_nodes[node_idx]
                    is_selected = node_idx == self.current_index

                    main, auxiliary = format_node_label(node, show_proc, show_zs)
                    if node.node_type == "window" and node.is_active_window:
                        main = truncate_with_ellipsis(main.removesuffix(" *"), label_w - 2) + " *"
                    else:
                        main = truncate_with_ellipsis(main, label_w)
                    auxiliary_w = label_w - string_width(main)
                    auxiliary = (
                        truncate_with_ellipsis(auxiliary, auxiliary_w) if auxiliary_w >= 5 else ""
                    )
                    gutter = "  "
                    path = (
                        abbreviate_path(node.count_or_path, path_w)
                        if node.node_type == "pane"
                        else ""
                    )
                    padding = (
                        " " * (label_w - string_width(main + auxiliary) + path_gap) if path else ""
                    )
                    plain_line = f"{gutter}{main}{auxiliary}{padding}{path}"

                    if is_selected:
                        # 반전 중에는 foreground 색상을 제거해 선택 배경을 통일하되,
                        # 활성 페인/세션 등 볼드 노드는 볼드 스타일을 유지한다.
                        is_bold = (
                            (node.node_type == "session")
                            or (
                                node.node_type == "pane"
                                and node.is_active_window
                                and node.is_active_pane
                            )
                            or (self.is_search_mode and node.is_direct_match)
                        )
                        main_part = f"\x1b[1m{main}\x1b[22m" if is_bold else main
                        trailing_spaces = " " * (cols - string_width(plain_line))
                        line_str = f"\x1b[7m{gutter}{main_part}{auxiliary}{padding}{path}{trailing_spaces}\x1b[0m"
                    else:
                        if self.is_search_mode and not node.is_direct_match:
                            main_style = "\x1b[2m"
                        elif node.node_type == "session":
                            main_style = "\x1b[1;34m"
                        elif node.node_type == "window":
                            main_style = "\x1b[36m"
                        elif self.is_search_mode or (
                            node.node_type == "pane"
                            and node.is_active_window
                            and node.is_active_pane
                        ):
                            main_style = "\x1b[1m"
                        else:
                            main_style = ""

                        raw_line = (
                            f"{gutter}{main_style}{main}\x1b[0m"
                            f"\x1b[90m{auxiliary}\x1b[0m"
                            f"{padding}\x1b[90m{path}\x1b[0m"
                        )
                        line_str = f"{raw_line}"

                    buffer.append(f"{line_str}\x1b[K\r\n")
                else:
                    buffer.append("\x1b[K\r\n")

        # 3. 선택 상세: 위치·프로세스·이름/타이틀과 경로를 분리한다.
        if self.visible_nodes and 0 <= self.current_index < len(self.visible_nodes):
            cur = self.visible_nodes[self.current_index]
            status_text = f"위치: {cur.location} | 프로세스: {cur.process}"
            if cur.node_type in ("window", "pane"):
                title_display = format_title_display(cur.custom_name, cur.original_name)
                if title_display:
                    status_text += f" | 이름/타이틀: {title_display}"
            path_text = cur.path
        else:
            status_text = ""
            path_text = ""
        status_text = truncate_with_ellipsis(sanitize_text(status_text), cols)
        path_text = abbreviate_path(sanitize_text(path_text), cols)
        buffer.append(f"\x1b[34m{status_text}\x1b[0m\x1b[K\r\n")
        buffer.append(f"\x1b[90m{path_text}\x1b[0m\x1b[K\r\n")

        # 4. 키 가이드 행
        if self.is_search_mode:
            guide_text = "Up/Down: 이동 | Backspace: 삭제 | Enter: 이동 | Esc: 취소 | Ctrl+C: 종료"
        else:
            guide_text = "j/k: 행 | J/K: 윈도우 | h/l: 세션 | /: 검색 | Enter: 이동 | q/Esc: 종료"
        guide_text = truncate_to_width(guide_text, cols)
        buffer.append(f"\x1b[90m{guide_text}\x1b[0m\x1b[K")

        # 검색 모드일 때 터미널 커서를 검색어 바로 뒤로 이동하고 표시하여 IME 한글 조합 위치를 맞춘다.
        if self.is_search_mode:
            cursor_col = min(cols, max(1, 1 + string_width(f"/ {self.search_query}")))
            buffer.append(f"\x1b[1;{cursor_col}H\x1b[?25h")
        else:
            buffer.append("\x1b[?25l")

        sys.stdout.write("".join(buffer))
        sys.stdout.flush()

    def update_search(self) -> None:
        """검색어 변경 시 결과 목록을 갱신하고 선택 커서를 유지하거나 재설정한다."""
        prev_selected_key = None
        if self.visible_nodes and 0 <= self.current_index < len(self.visible_nodes):
            prev_selected_key = self.visible_nodes[self.current_index].key

        self.visible_nodes = filter_tree_nodes(
            self.all_nodes, self.raw_records_map, self.search_query
        )

        if not self.visible_nodes:
            self.current_index = -1
            self.scroll_offset = 0
            return

        # 기존 선택 유지 확인
        found_idx = -1
        if prev_selected_key is not None:
            for i, n in enumerate(self.visible_nodes):
                if n.key == prev_selected_key:
                    found_idx = i
                    break

        if found_idx >= 0:
            self.current_index = found_idx
        else:
            # 첫 직접 매칭 행 선택
            direct_idx = -1
            for i, n in enumerate(self.visible_nodes):
                if n.is_direct_match:
                    direct_idx = i
                    break
            self.current_index = max(direct_idx, 0)

    def restore_terminal(self) -> None:
        """터미널 모드와 화면 상태를 복원한다."""
        with contextlib.suppress(OSError):
            sys.stdout.write("\x1b[?1006l\x1b[?1000l\x1b[?1049l\x1b[?25h")
            sys.stdout.flush()
        if self.old_termios is not None:
            with contextlib.suppress(termios.error):
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, self.old_termios)

    def handle_mouse(self, button: int, col: int, row: int, action: str) -> None:
        """xterm SGR 1006 마우스 이벤트를 처리한다."""
        # Release('m') 이벤트는 무시하여 중복 실행 방지
        if action == "m":
            return

        # 휠 스크롤: 64(Wheel Up), 65(Wheel Down)
        if button == 64:
            if self.visible_nodes:
                self.current_index = max(0, self.current_index - 1)
                self.render()
            return
        elif button == 65:
            if self.visible_nodes:
                self.current_index = min(len(self.visible_nodes) - 1, self.current_index + 1)
                self.render()
            return

        # 왼쪽 버튼 누름(button == 0, action == "M")
        if button == 0:
            cols, rows = self.get_term_size()
            if cols < 40 or rows < 10:
                return

            list_height = max(1, rows - 4)

            # 행 1: 검색 헤더
            # 행 2 - list_height + 1: 목록 영역
            if 2 <= row <= list_height + 1:
                clicked_index = self.scroll_offset + (row - 2)
                if 0 <= clicked_index < len(self.visible_nodes):
                    if self.current_index != clicked_index:
                        # 미포커스 항목 클릭 시 포커스 이동
                        self.current_index = clicked_index
                        self.render()
                    else:
                        # 포커스된 항목 클릭 시 화면 전환
                        target_node = self.visible_nodes[clicked_index]
                        self.perform_handoff(target_node)

    def perform_handoff(self, target_node: Node) -> None:
        """선택된 노드로 tmux handoff(피커 제거 후 전환)를 수행한다."""
        # 1. 대상 존재 여부 확인
        check_cmd = [
            "tmux",
            "-S",
            self.socket_path,
            "display-message",
            "-p",
            "-t",
            target_node.target,
            "#{pane_id}",
        ]
        check_res = subprocess.run(check_cmd, capture_output=True, text=True, check=False)
        if check_res.returncode != 0 or not check_res.stdout.strip():
            # 대상 검증 실패
            self.restore_terminal()
            subprocess.run(
                [
                    "tmux",
                    "-S",
                    self.socket_path,
                    "display-message",
                    "-c",
                    self.client_tty,
                    "이동 대상이 존재하지 않습니다.",
                ],
                check=False,
            )
            sys.exit(1)

        # 2. 터미널 복원
        self.restore_terminal()

        # 3. 비동기 handoff 등록
        kill_cmd = shlex.join(
            ["tmux", "-S", self.socket_path, "kill-pane", "-t", self.picker_pane_id]
        )
        switch_cmd = shlex.join(
            [
                "tmux",
                "-S",
                self.socket_path,
                "switch-client",
                "-Z",
                "-c",
                self.client_tty,
                "-t",
                target_node.target,
            ]
        )
        handoff_script = f"{kill_cmd} 2>/dev/null; {switch_cmd}"

        subprocess.run(
            ["tmux", "-S", self.socket_path, "run-shell", "-b", handoff_script],
            check=False,
        )
        sys.exit(0)

    def run(self) -> int:
        """TUI 메인 루프를 실행한다."""
        self.fetch_data()

        fd = sys.stdin.fileno()
        self.old_termios = termios.tcgetattr(fd)

        def sig_handler(_signo, _frame):
            self.restore_terminal()
            sys.exit(0)

        def resize_handler(_signo, _frame):
            self.resized = True

        signal.signal(signal.SIGINT, sig_handler)
        signal.signal(signal.SIGTERM, sig_handler)
        signal.signal(signal.SIGHUP, sig_handler)
        signal.signal(signal.SIGWINCH, resize_handler)

        try:
            tty.setraw(fd)
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h")
            sys.stdout.flush()

            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            input_buf = ""

            self.render()

            while True:
                if self.resized:
                    self.resized = False
                    self.render()

                rlist, _, _ = select.select([sys.stdin], [], [], 0.05)
                if not rlist:
                    # 타임아웃
                    continue

                try:
                    chunk = os.read(fd, 1024)
                except OSError:
                    break
                if not chunk:
                    break

                # Ctrl+C 직접 처리 (raw mode)
                if b"\x03" in chunk:
                    self.restore_terminal()
                    return 0

                chars = decoder.decode(chunk, final=False)
                input_buf += chars

                # 키 및 마우스 이벤트 처리
                while input_buf:
                    if input_buf.startswith("\x1b"):
                        if input_buf.startswith("\x1b[<"):
                            m = MOUSE_REGEX.match(input_buf)
                            if m:
                                seq_len = m.end()
                                button_val = int(m.group(1))
                                col_val = int(m.group(2))
                                row_val = int(m.group(3))
                                action_val = m.group(4)
                                input_buf = input_buf[seq_len:]
                                self.handle_mouse(button_val, col_val, row_val, action_val)
                                continue

                            # 'M'이나 'm'이 아직 없으면 미완성 시퀀스 -> 추가 바이트 대기
                            if not any(c in input_buf for c in ("M", "m")):
                                r_more, _, _ = select.select([sys.stdin], [], [], 0.05)
                                if r_more:
                                    try:
                                        more_chunk = os.read(fd, 1024)
                                        if b"\x03" in more_chunk:
                                            self.restore_terminal()
                                            return 0
                                        input_buf += decoder.decode(more_chunk, final=False)
                                        continue
                                    except OSError:
                                        pass
                                # 추가 입력이 아직 안 들어왔으면 다음 외부 select로 대기
                                break
                            else:
                                # 'M'이나 'm'이 있는데도 정규식에 안 맞으면 유효하지 않은 시퀀스이므로 해당 문자까지 소비
                                end_idx = min(
                                    input_buf.find("M") if "M" in input_buf else len(input_buf),
                                    input_buf.find("m") if "m" in input_buf else len(input_buf),
                                )
                                input_buf = input_buf[end_idx + 1 :]
                                continue

                        # escape sequence 판별
                        if input_buf in ("\x1b[", "\x1bO", "\x1b"):
                            # 더 많은 바이트 필요 여부 확인 (최대 50ms 대기)
                            r_more, _, _ = select.select([sys.stdin], [], [], 0.05)
                            if r_more:
                                try:
                                    more_chunk = os.read(fd, 1024)
                                    if b"\x03" in more_chunk:
                                        self.restore_terminal()
                                        return 0
                                    input_buf += decoder.decode(more_chunk, final=False)
                                    continue
                                except OSError:
                                    pass

                            # 추가 입력이 없으면 단독 Esc
                            if input_buf == "\x1b":
                                input_buf = ""
                                if self.is_search_mode:
                                    # Esc: 검색 취소 및 복귀
                                    self.is_search_mode = False
                                    self.search_query = ""
                                    self.visible_nodes = list(self.all_nodes)
                                    # 진입 전 선택 및 스크롤 복원
                                    if self.saved_key_before_search:
                                        for i, n in enumerate(self.visible_nodes):
                                            if n.key == self.saved_key_before_search:
                                                self.current_index = i
                                                break
                                    self.scroll_offset = self.saved_scroll_before_search
                                    self.render()
                                else:
                                    # Esc: 일반 모드 종료
                                    self.restore_terminal()
                                    return 0
                                continue
                            else:
                                # 불완전 sequence 무시
                                input_buf = ""
                                continue

                        # 완성된 CSI / SS3 파싱
                        if input_buf.startswith(("\x1b[A", "\x1bOA")):
                            # Up
                            seq_len = 3
                            input_buf = input_buf[seq_len:]
                            if self.visible_nodes:
                                self.current_index = max(0, self.current_index - 1)
                            self.render()
                            continue
                        elif input_buf.startswith(("\x1b[B", "\x1bOB")):
                            # Down
                            seq_len = 3
                            input_buf = input_buf[seq_len:]
                            if self.visible_nodes:
                                self.current_index = min(
                                    len(self.visible_nodes) - 1,
                                    self.current_index + 1,
                                )
                            self.render()
                            continue
                        else:
                            # 기타 미지원 escape sequence 소진
                            idx = 1
                            while idx < len(input_buf):
                                ch_sub = input_buf[idx]
                                if ch_sub.isalpha() or ch_sub == "~":
                                    idx += 1
                                    break
                                idx += 1
                            input_buf = input_buf[idx:]
                            continue

                    # 단일 문자 처리
                    ch = input_buf[0]
                    input_buf = input_buf[1:]

                    if ch in ("\r", "\n"):
                        # Enter: 이동 대상 확정
                        if self.visible_nodes and 0 <= self.current_index < len(self.visible_nodes):
                            target_node = self.visible_nodes[self.current_index]
                            self.perform_handoff(target_node)
                            return 0
                        else:
                            # 선택 대상 없음 (검색 결과 없음 등)
                            continue

                    if self.is_search_mode:
                        # 검색 모드 키 처리
                        if ch in ("\x7f", "\x08"):
                            # Backspace: 마지막 문자 삭제
                            if self.search_query:
                                self.search_query = self.search_query[:-1]
                                self.update_search()
                                self.render()
                        elif ord(ch) >= 32:
                            # 일반 문자 검색어에 추가
                            self.search_query += ch
                            self.update_search()
                            self.render()
                    else:
                        # 일반 모드 키 처리
                        if ch in ("q",):
                            self.restore_terminal()
                            return 0
                        elif ch == "/":
                            # 검색 모드 진입
                            self.is_search_mode = True
                            self.search_query = ""
                            if self.visible_nodes and 0 <= self.current_index < len(
                                self.visible_nodes
                            ):
                                self.saved_key_before_search = self.visible_nodes[
                                    self.current_index
                                ].key
                            else:
                                self.saved_key_before_search = None
                            self.saved_scroll_before_search = self.scroll_offset
                            self.render()
                        elif ch == "j":
                            if self.visible_nodes:
                                self.current_index = min(
                                    len(self.visible_nodes) - 1,
                                    self.current_index + 1,
                                )
                            self.render()
                        elif ch == "k":
                            if self.visible_nodes:
                                self.current_index = max(0, self.current_index - 1)
                            self.render()
                        elif ch == "J":
                            self.current_index = jump_window_next(
                                self.visible_nodes, self.current_index
                            )
                            self.render()
                        elif ch == "K":
                            self.current_index = jump_window_prev(
                                self.visible_nodes, self.current_index
                            )
                            self.render()
                        elif ch == "l":
                            self.current_index = jump_session_next(
                                self.visible_nodes, self.current_index
                            )
                            self.render()
                        elif ch == "h":
                            self.current_index = jump_session_prev(
                                self.visible_nodes, self.current_index
                            )
                            self.render()

        finally:
            self.restore_terminal()

        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="tmux Goto 트리 피커")
    parser.add_argument("--socket", required=True, help="tmux 소켓 경로")
    parser.add_argument("--client", required=True, help="클라이언트 tty")
    parser.add_argument("--session", required=True, help="원래 세션 ID")
    parser.add_argument("--window", required=True, help="원래 윈도우 ID")
    parser.add_argument("--pane", required=True, help="원래 페인 ID")
    args = parser.parse_args()

    picker = TmuxGotoPicker(
        socket_path=args.socket,
        client_tty=args.client,
        orig_session_id=args.session,
        orig_window_id=args.window,
        orig_pane_id=args.pane,
    )
    return picker.run()


if __name__ == "__main__":
    sys.exit(main())
