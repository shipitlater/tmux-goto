"""tmux 3.8 모달 페인 기반 Herdr 스타일 Goto 트리 피커."""

from __future__ import annotations

import argparse
import codecs
import contextlib
import os
import re
import select
import signal
import sys
import termios
import tty

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from tmux_goto.text import (
    abbreviate_path,
    format_title_display,
    sanitize_text,
    string_width,
    truncate_to_width,
    truncate_with_ellipsis,
)
from tmux_goto.tree import (
    Node,
    RawPaneRecord,
    build_tree_nodes,
    filter_tree_nodes,
    jump_session_next,
    jump_session_prev,
    jump_window_next,
    jump_window_prev,
)
from tmux_goto.tmux import (
    display_client_message,
    load_pane_records,
    parse_raw_records,
    queue_picker_handoff,
    set_picker_border,
    target_pane_id,
)

MOUSE_REGEX = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")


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
            set_picker_border(self.socket_path, self.picker_pane_id)

        records = load_pane_records(
            self.socket_path,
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
        if not target_pane_id(self.socket_path, target_node.target):
            # 대상 검증 실패
            self.restore_terminal()
            display_client_message(
                self.socket_path,
                self.client_tty,
                "이동 대상이 존재하지 않습니다.",
            )
            sys.exit(1)

        # 2. 터미널 복원
        self.restore_terminal()

        # 3. 비동기 handoff 등록
        queue_picker_handoff(
            self.socket_path,
            self.picker_pane_id,
            self.client_tty,
            target_node.target,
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
