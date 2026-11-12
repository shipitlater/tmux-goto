"""Input sequences, search state, rendering, and terminal restore.

Terminal checks use a pty owned by the test. They do not open the user's
tmux server. ``TMUX`` and ``TMUX_PANE`` are removed from child environments.
"""

from __future__ import annotations

import errno
import io
import json
import os
import pty
import re
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fcntl


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.cli import main
from tmux_goto.text import string_width
from tmux_goto.tmux import RenameTarget, parse_raw_records
from tmux_goto.tree import Node, RawPaneRecord, filter_tree_nodes
from tmux_goto.ui.app import PickerApp
from tmux_goto.ui.input import InputDecoder, Key, Mouse
from tmux_goto.ui.render import (
    fit_viewport,
    render_screen,
    screen_is_usable,
)
from tmux_goto.ui.terminal import Terminal


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def make_node(**overrides) -> Node:
    values = {
        "node_type": "pane",
        "key": ("pane", "$1", "@1", "%1"),
        "session_id": "$1",
        "session_name": "alpha",
        "window_id": "@1",
        "window_index": 0,
        "pane_id": "%1",
        "pane_index": 0,
        "target": "$1:@1.%1",
        "target_pane_id": "%1",
        "display_name": "sleep",
        "original_name": "title",
        "process": "sleep",
        "path": "/tmp/short",
        "location": "alpha:0.0",
        "is_active_window": True,
        "is_active_pane": True,
        "is_direct_match": True,
        "tree_index": "0.0:",
        "main_name": "sleep",
        "count_or_path": "/tmp/short",
    }
    values.update(overrides)
    return Node(**values)


def view(nodes, **overrides):
    state = {
        "all_nodes": nodes,
        "visible_nodes": nodes,
        "current_index": 0,
        "scroll_offset": 0,
        "is_search_mode": False,
        "search_query": "",
        "menu_open": False,
    }
    state.update(overrides)
    return SimpleNamespace(**state)


def load_fixture():
    raw = (FIXTURES / "list-panes.txt").read_text(encoding="utf-8")
    expected = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    caller = expected["caller"]
    records = parse_raw_records(
        raw,
        expected["picker_pane_id"],
        caller["session_id"],
        caller["window_id"],
        caller["pane_id"],
    )
    return expected, records


def app_from_fixture() -> PickerApp:
    expected, records = load_fixture()
    caller = expected["caller"]
    app = PickerApp(
        "unused-socket",
        "unused-tty",
        caller["session_id"],
        caller["window_id"],
        caller["pane_id"],
    )
    app.load_records(records)
    return app


def _record(**overrides) -> RawPaneRecord:
    values = {
        "session_id": "$1",
        "session_name": "alpha",
        "session_windows": 1,
        "window_id": "@1",
        "window_index": 0,
        "window_name": "shell",
        "window_active": 1,
        "pane_id": "%1",
        "pane_index": 0,
        "pane_title": "title",
        "pane_current_command": "sleep",
        "pane_current_path": "/tmp/short",
        "pane_active": 1,
        "pane_modal_flag": 0,
        "window_modal_pane": "",
        "window_custom_name": "",
        "pane_custom_name": "",
    }
    values.update(overrides)
    return RawPaneRecord(**values)


def _strip_controls(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z~]", "", text)


def _plain_lines(frame: str) -> list[str]:
    return [line for line in _strip_controls(frame).split("\r\n") if line]


class _PipeStdin:
    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd


class _LoopTerminal:
    def __init__(self, stdin):
        self.stdin = stdin
        self.frames: list[str] = []
        self.resized = False

    def setup(self) -> None:
        return None

    def restore(self) -> None:
        return None

    def size(self) -> tuple[int, int]:
        return 80, 24

    def write(self, text: str) -> None:
        self.frames.append(text)


class _Screen:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows
        self.frames = []
        self.resized = False

    def size(self):
        return self.columns, self.rows

    def write(self, text):
        self.frames.append(text)


class _MasterDrain:
    """Read a pty master so TCSAFLUSH in restore can finish."""

    def __init__(self, master: int):
        self.master = master
        self.data = b""
        self._buffer = bytearray()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self._stop.set()
        self._thread.join(timeout=1)
        self._buffer.extend(_read_available(self.master))
        self.data = bytes(self._buffer)
        return False

    def _run(self):
        while not self._stop.is_set():
            self._buffer.extend(_read_available(self.master))
            time.sleep(0.005)


def _read_available(master: int) -> bytes:
    chunks = []
    while True:
        try:
            chunk = os.read(master, 65536)
        except BlockingIOError:
            break
        except OSError as err:
            if err.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _open_pty(rows=24, cols=80):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    flags = fcntl.fcntl(master, fcntl.F_GETFL)
    fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    text = io.TextIOWrapper(
        os.fdopen(slave, "r+b", buffering=0),
        encoding="utf-8",
        newline="\n",
        write_through=True,
    )
    return master, text


class InputDecoderTest(unittest.TestCase):
    def test_split_rename_editing_keys(self):
        for sequence, name in (
            (b"\x1b[D", "left"), (b"\x1bOC", "right"),
            (b"\x1b[1~", "home"), (b"\x1b[4~", "end"), (b"\x1b[3~", "delete"),
        ):
            for split in range(1, len(sequence)):
                with self.subTest(sequence=sequence, split=split):
                    decoder = InputDecoder()
                    self.assertEqual(decoder.feed(sequence[:split]), [])
                    self.assertTrue(decoder.needs_more())
                    self.assertEqual(decoder.feed(sequence[split:]), [Key(name)])

    def test_split_utf8_csi_ss3_and_mouse_sequences(self):
        hangul = "한".encode()
        decoder = InputDecoder()
        self.assertEqual(decoder.feed(hangul[:2]), [])
        self.assertFalse(decoder.needs_more())
        self.assertEqual(decoder.feed(hangul[2:]), [Key("한")])

        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b"), [])
        self.assertTrue(decoder.needs_more())
        self.assertEqual(decoder.feed(b"["), [])
        self.assertEqual(decoder.feed(b"A"), [Key("up")])

        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b"), [])
        self.assertEqual(decoder.feed(b"O"), [])
        self.assertEqual(decoder.feed(b"B"), [Key("down")])

        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b[<"), [])
        self.assertTrue(decoder.needs_more())
        self.assertEqual(decoder.resolve_idle(), [])
        self.assertFalse(decoder.needs_more())
        self.assertEqual(decoder.feed(b"0;4;5"), [])
        self.assertEqual(
            decoder.feed(b"M"),
            [Mouse(button=0, column=4, row=5, released=False)],
        )
        self.assertEqual(
            decoder.feed(b"\x1b[<65;1;2m"),
            [Mouse(button=65, column=1, row=2, released=True)],
        )

    def test_lone_escape_fast_input_and_ctrl_c(self):
        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b"), [])
        self.assertEqual(decoder.resolve_idle(), [Key("esc")])
        self.assertEqual(decoder.feed(b"q"), [Key("q")])

        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b"), [])
        self.assertEqual(decoder.feed(b"q"), [])
        self.assertFalse(decoder.needs_more())

        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"\x1b["), [])
        self.assertEqual(decoder.resolve_idle(), [])
        self.assertEqual(decoder.feed(b"A"), [Key("A")])

        self.assertEqual(
            decoder.feed("j\x1b[Ak\x1bOB한".encode()),
            [Key("j"), Key("up"), Key("k"), Key("down"), Key("한")],
        )
        self.assertEqual(decoder.feed(b"\r\n\x7f\x08"), [
            Key("enter"),
            Key("enter"),
            Key("backspace"),
            Key("backspace"),
        ])
        self.assertEqual(decoder.feed(b"j\x03k"), [Key("ctrl-c")])
        self.assertEqual(decoder.feed(b"q"), [Key("q")])
        self.assertEqual(decoder.feed(b"\x1b[Zj"), [Key("j")])
        self.assertEqual(decoder.feed(b"\x1b[<;Mj"), [Key("j")])

    def test_mouse_prefix_keeps_earlier_keys(self):
        decoder = InputDecoder()
        self.assertEqual(decoder.feed(b"j\x1b[<0;1;2"), [Key("j")])
        self.assertTrue(decoder.needs_more())
        self.assertEqual(decoder.resolve_idle(), [])
        self.assertEqual(
            decoder.feed(b"M"),
            [Mouse(button=0, column=1, row=2, released=False)],
        )


class SearchStateTest(unittest.TestCase):
    def test_initial_selection_is_the_original_pane(self):
        expected, records = load_fixture()
        caller = expected["caller"]
        app = app_from_fixture()
        self.assertEqual(app.current_index, expected["initial_index"])
        self.assertEqual(
            app.visible_nodes[app.current_index].key,
            ("pane", caller["session_id"], caller["window_id"], caller["pane_id"]),
        )

        missing = PickerApp("unused", "unused", caller["session_id"], caller["window_id"], "%missing")
        missing.load_records(records)
        self.assertEqual(missing.current_index, 0)

    def test_casefold_search_direct_match_backspace_and_escape(self):
        app = app_from_fixture()
        start = app.current_index
        app.apply_key(Key("/"))
        for character in "SPACED":
            app.apply_key(Key(character))
        self.assertEqual(app.search_query, "SPACED")
        self.assertEqual(
            [(node.node_type, node.is_direct_match, node.key) for node in app.visible_nodes],
            [
                ("session", False, ("session", "$1")),
                ("window", True, ("window", "$1", "@1")),
            ],
        )
        self.assertEqual(app.visible_nodes[1].tree_index, "  └─ 0:")
        directs = [index for index, node in enumerate(app.visible_nodes) if node.is_direct_match]
        self.assertEqual(app.current_index, directs[0])
        self.assertTrue(app.visible_nodes[app.current_index].is_direct_match)

        app.apply_key(Key("X"))
        self.assertEqual(app.visible_nodes, [])
        self.assertEqual(app.current_index, -1)
        app.apply_key(Key("backspace"))
        self.assertEqual(app.visible_nodes[app.current_index].key, ("window", "$1", "@1"))

        app.apply_key(Key("한"))
        app.apply_key(Key("가"))
        self.assertEqual(app.search_query, "SPACED한가")
        app.apply_key(Key("backspace"))
        self.assertEqual(app.search_query, "SPACED한")
        while app.search_query != "SPACED":
            app.apply_key(Key("backspace"))

        app.scroll_offset = 3
        app.apply_key(Key("esc"))
        self.assertFalse(app.is_search_mode)
        self.assertEqual(app.search_query, "")
        self.assertEqual(app.current_index, start)
        self.assertEqual(app.scroll_offset, 0)
        self.assertEqual(len(app.visible_nodes), len(app.all_nodes))

    def test_escape_restores_scrolled_selection(self):
        app = app_from_fixture()
        app._terminal = _Screen(40, 10)
        while app.current_index < len(app.visible_nodes) - 1:
            app.apply_key(Key("j"))
        end_key = app.visible_nodes[app.current_index].key
        end_scroll = app.scroll_offset
        self.assertGreater(end_scroll, 0)

        app.apply_key(Key("/"))
        for character in "spaced":
            app.apply_key(Key(character))
        self.assertNotEqual(app.visible_nodes[app.current_index].key, end_key)
        self.assertNotEqual(app.scroll_offset, end_scroll)

        app.apply_key(Key("esc"))
        self.assertEqual(app.visible_nodes[app.current_index].key, end_key)
        self.assertEqual(app.scroll_offset, end_scroll)
        self.assertFalse(app.is_search_mode)

    def test_down_scrolls_the_selection_into_view(self):
        nodes = [
            make_node(key=("pane", "$1", "@1", f"%{index}"), pane_id=f"%{index}", pane_index=index)
            for index in range(10)
        ]
        app = PickerApp("unused", "unused", "$1", "@1", "%0")
        app.all_nodes = nodes
        app.visible_nodes = list(nodes)
        app.current_index = 0
        app._terminal = _Screen(40, 10)
        for _ in range(9):
            self.assertIsNone(app.apply_key(Key("j")))
        self.assertEqual(app.current_index, 9)
        self.assertEqual(app.scroll_offset, 4)

    def test_mouse_wheel_click_and_release(self):
        nodes = [
            make_node(
                key=("pane", "$1", "@1", f"%{index}"),
                pane_id=f"%{index}",
                pane_index=index,
                main_name=f"n{index}",
            )
            for index in range(4)
        ]
        app = PickerApp("unused", "unused", "$1", "@1", "%0")
        app.all_nodes = nodes
        app.visible_nodes = list(nodes)
        app.current_index = 0

        app.apply_mouse(Mouse(65, 1, 1, False))
        self.assertEqual(app.current_index, 1)
        app.apply_mouse(Mouse(64, 1, 1, False))
        self.assertEqual(app.current_index, 0)
        app.apply_mouse(Mouse(64, 1, 1, False))
        self.assertEqual(app.current_index, 0)

        app.current_index = 3
        app.apply_mouse(Mouse(65, 1, 1, False))
        self.assertEqual(app.current_index, 3)

        app.apply_mouse(Mouse(0, 2, 4, False))
        self.assertEqual(app.current_index, 2)
        app.apply_mouse(Mouse(0, 2, 4, True))
        self.assertEqual(app.current_index, 2)
        app.apply_mouse(Mouse(0, 2, 1, False))
        self.assertEqual(app.current_index, 2)

        app._terminal = _Screen(20, 5)
        app.apply_mouse(Mouse(0, 2, 3, False))
        self.assertEqual(app.current_index, 2)
        self.assertEqual(app.apply_key(Key("q")), 0)
        self.assertEqual(app.apply_key(Key("ctrl-c")), 0)

    def test_decoder_events_drive_row_movement(self):
        app = app_from_fixture()
        start = app.current_index
        for event in InputDecoder().feed(b"jjk"):
            app.apply_key(event)
        self.assertEqual(app.current_index, start + 1)


class RenderTest(unittest.TestCase):
    def test_rename_scrolls_unicode_input_and_keeps_cursor_within_resized_screen(self):
        app = app_from_fixture()
        app.rename_target = RenameTarget("pane", "%1", "@label", "Pane option @label", "")
        app.rename_text = "한글 이름 " * 30 + "\x1b[31m\n"
        app.rename_selected = True
        for columns in (40, 80, 120):
            for cursor in (0, 5, len(app.rename_text)):
                with self.subTest(columns=columns, cursor=cursor):
                    app.rename_cursor = cursor
                    frame = render_screen(app, columns, 24)
                    self.assertTrue(all(string_width(line) <= columns for line in _plain_lines(frame)))
                    positions = re.findall(r"\x1b\[1;(\d+)H\x1b\[\?25h", frame)
                    self.assertTrue(positions)
                    self.assertTrue(1 <= int(positions[-1]) <= columns)
                    self.assertNotIn("\x1b[31m", frame)

    def test_size_boundary_narrow_layout_hangul_and_cursor(self):
        node = make_node()
        tiny = render_screen(view([node]), 39, 10)
        self.assertIn("Need at least 40x10 (current 39x10)", tiny)
        self.assertNotIn("j/k: row", tiny)
        short = render_screen(view([node]), 40, 9)
        self.assertIn("Need at least 40x10 (current 40x9)", short)

        bounded = render_screen(view([node]), 40, 10)
        self.assertIn("j/k: row", bounded)
        self.assertIn("Location: alpha:0.0", bounded)
        self.assertIn("Process: sleep", bounded)
        self.assertNotIn("Need at least", bounded)
        self.assertNotIn("위치", bounded)
        self.assertTrue(bounded.endswith("\x1b[?25l"))
        detailed = render_screen(view([node]), 80, 12)
        self.assertIn("Name/title: title", detailed)

        flags = make_node(show_process="nginx", is_zoomed=True, is_sync=True, process="sleep")
        narrow = render_screen(view([flags]), 40, 12)
        self.assertNotIn("nginx", narrow)
        self.assertNotIn("[ZS]", narrow)
        self.assertIn("Process: sleep", narrow)
        medium = render_screen(view([flags]), 50, 12)
        self.assertIn("nginx", medium)
        self.assertNotIn("[ZS]", medium)
        wide = render_screen(view([flags]), 80, 12)
        self.assertIn("nginx", wide)
        self.assertIn("[ZS]", wide)
        self.assertIn("\x1b[7m", wide)

        hangul = "가나다라마바사아자차카타파하"
        long_path = "/Users/hyogeun/Library/macOS/" + ("dir/" * 8) + "Setup"
        wide_name = make_node(
            main_name=hangul,
            display_name=hangul,
            count_or_path=long_path,
            path=long_path,
        )
        fitted = render_screen(view([wide_name]), 40, 12)
        self.assertNotIn(hangul, fitted)
        self.assertIn("…", fitted)
        self.assertIn("Setup", fitted)
        self.assertNotIn(long_path, fitted)
        tree_line = next(line for line in fitted.split("\r\n") if "가나다" in line)
        self.assertIn("…/", tree_line)
        short_name = make_node(main_name="한글", display_name="한글")
        self.assertIn("한글", render_screen(view([short_name]), 80, 12))

        searching = view([node], is_search_mode=True, search_query="한")
        frame = render_screen(searching, 80, 24)
        column = 1 + string_width("/ 한")
        self.assertTrue(frame.endswith(f"\x1b[1;{column}H\x1b[?25h"))
        long_query = view([node], is_search_mode=True, search_query="한" * 80)
        clamped = render_screen(long_query, 40, 12)
        self.assertTrue(clamped.endswith("\x1b[1;40H\x1b[?25h"))

        unchanged = view([node, make_node(pane_id="%2", key=("pane", "$1", "@1", "%2"))])
        unchanged.current_index = 9
        render_screen(unchanged, 40, 10)
        self.assertEqual(unchanged.current_index, 9)
        self.assertEqual(unchanged.scroll_offset, 0)

    def test_search_count_ancestors_and_reverse_selection(self):
        app = app_from_fixture()
        visible = filter_tree_nodes(app.all_nodes, app.raw_records_map, "spaced")
        frame = render_screen(
            view(
                visible,
                all_nodes=app.all_nodes,
                current_index=1,
                is_search_mode=True,
                search_query="spaced",
            ),
            80,
            24,
        )
        self.assertIn("1 match", frame)
        self.assertIn("  └─ 0:", frame)
        lines = frame.split("\r\n")
        session_line = next(line for line in lines if "●" in line)
        self.assertIn("\x1b[2m", session_line)
        self.assertNotIn("\x1b[7m", session_line)
        self.assertTrue(any("\x1b[7m" in line and "spaced" in line for line in lines))

        empty = render_screen(
            view([], all_nodes=app.all_nodes, current_index=-1, is_search_mode=True, search_query="zzz"),
            80,
            24,
        )
        self.assertIn("0 matches", empty)
        self.assertIn("No matches", empty)
        self.assertIn("Up/Down: move", empty)

    def test_viewport_follows_the_selection(self):
        self.assertFalse(screen_is_usable(39, 10))
        self.assertFalse(screen_is_usable(40, 9))
        self.assertTrue(screen_is_usable(40, 10))
        self.assertEqual(fit_viewport(0, 3, 1, 10), (-1, 0))
        self.assertEqual(fit_viewport(11, 0, 0, 10), (0, 0))
        self.assertEqual(fit_viewport(11, 10, 0, 10), (10, 5))
        self.assertEqual(fit_viewport(11, 4, 5, 10), (4, 4))
        self.assertEqual(fit_viewport(11, 5, 5, 10), (5, 5))

    def test_bell_gutter_keeps_index_path_and_flags(self):
        long_path = "/Users/hyogeun/Library/macOS/" + ("dir/" * 8) + "Setup"
        pane = make_node(
            has_bell=True,
            main_name="한글",
            display_name="한글",
            is_zoomed=True,
            is_sync=True,
            show_process="nginx",
            tree_index="0.0:",
            count_or_path=long_path,
            path=long_path,
        )
        quiet = make_node(
            pane_id="%2",
            key=("pane", "$1", "@1", "%2"),
            pane_index=1,
            tree_index="0.1:",
            main_name="sleep",
            has_bell=False,
        )
        session = make_node(
            node_type="session",
            key=("session", "$1"),
            pane_id="%1",
            tree_index="●",
            main_name="alpha",
            has_bell=True,
        )
        window = make_node(
            node_type="window",
            key=("window", "$1", "@1"),
            pane_id="%1",
            tree_index="0:",
            main_name="shell",
            is_active_window=True,
            has_bell=True,
        )
        nodes = [session, window, pane, quiet]
        wide = render_screen(view(nodes, current_index=2), 80, 16)
        self.assertIn("Bell: pending", wide)
        self.assertIn("\x1b[7m", wide)
        marked = _plain_lines(wide)
        bell_line = next(line for line in marked if "[!]" in line and "0.0:" in line)
        quiet_line = next(line for line in marked if "0.1:" in line)
        gutter = string_width("[!]")
        self.assertEqual(bell_line.index("0.0:"), gutter)
        self.assertEqual(quiet_line.index("0.1:"), gutter)
        self.assertNotIn("[!]", quiet_line)
        self.assertIn("한글", bell_line)
        self.assertIn("[ZS]", bell_line)
        self.assertIn("nginx", bell_line)
        self.assertIn("Setup", bell_line)
        for line in marked:
            if line.startswith("●") or "●" in line:
                self.assertNotIn("[!]", line)
            if "shell" in line and "0:" in line:
                self.assertNotIn("[!]", line)
        self.assertTrue(all(string_width(line) <= 80 for line in marked))
        selected = next(line for line in wide.split("\r\n") if "[!]" in line and "0.0:" in line)
        self.assertLess(selected.index("\x1b[7m"), selected.index("[!]"))
        plain_selected = _strip_controls(selected)
        self.assertIn("[!]", plain_selected)
        self.assertIn("0.0:", plain_selected)
        self.assertIn("[ZS]", plain_selected)
        self.assertIn("Setup", plain_selected)
        self.assertEqual(string_width(plain_selected), 80)

        narrow_nodes = [pane, quiet]
        narrow = render_screen(view(narrow_nodes, current_index=0), 40, 12)
        narrow_lines = _plain_lines(narrow)
        narrow_bell = next(line for line in narrow_lines if "0.0:" in line)
        narrow_quiet = next(line for line in narrow_lines if "0.1:" in line)
        self.assertTrue(narrow_bell.startswith("[!]"))
        self.assertEqual(narrow_bell.index("0.0:"), gutter)
        self.assertEqual(narrow_quiet.index("0.1:"), gutter)
        self.assertIn("Setup", narrow_bell)
        self.assertNotIn("[ZS]", narrow_bell)
        self.assertTrue(all(string_width(line) <= 40 for line in narrow_lines))
        self.assertIn("[!]", _strip_controls(narrow))

        flags = render_screen(view([pane], current_index=0), 61, 12)
        flag_line = next(line for line in _plain_lines(flags) if "[!]" in line)
        self.assertIn("0.0:", flag_line)
        self.assertIn("[ZS]", flag_line)
        self.assertIn("Setup", flag_line)
        self.assertLessEqual(string_width(flag_line), 61)

        session_only = render_screen(view([session], current_index=0), 80, 12)
        self.assertNotIn("[!]", session_only)
        self.assertNotIn("Bell: pending", session_only)
        window_only = render_screen(view([window], current_index=0), 80, 12)
        self.assertNotIn("[!]", window_only)
        self.assertNotIn("Bell: pending", window_only)
        clear = render_screen(view([quiet], current_index=0), 80, 12)
        self.assertNotIn("[!]", clear)
        self.assertNotIn("Bell: pending", clear)


class BellRefreshTest(unittest.TestCase):
    def test_split_escape_sequences_keep_the_input_idle_window(self):
        for search in (False, True):
            for prefix, suffix in ((b"\x1b", b"[A"), (b"\x1b[", b"A"), (b"\x1bO", b"A")):
                with self.subTest(search=search, prefix=prefix):
                    app, events, reads = self._run_timed_input(
                        [(0.24, prefix), (0.27, suffix), (0.31, b"\x03")], search
                    )
                    self.assertEqual([name for _, name in events], ["up", "ctrl-c"])
                    self.assertAlmostEqual(events[0][0], 0.27)
                    self.assertEqual(app.current_index, 0)
                    self.assertEqual(app.is_search_mode, search)
                    self.assertEqual(app.search_query, "keep" if search else "")
                    self.assertEqual(reads, [0.25])
                    self.assertTrue(app.all_nodes[1].has_bell)

    def test_each_split_chunk_restarts_the_input_idle_window(self):
        app, events, reads = self._run_timed_input(
            [(0.24, b"\x1b"), (0.27, b"["), (0.31, b"A"), (0.35, b"\x03")],
            search=True,
        )
        self.assertEqual([name for _, name in events], ["up", "ctrl-c"])
        self.assertAlmostEqual(events[0][0], 0.31)
        self.assertTrue(app.is_search_mode)
        self.assertEqual(app.search_query, "keep")
        self.assertEqual(reads, [0.25])

    def test_split_escape_sequences_survive_a_delayed_bell_read(self):
        for search in (False, True):
            for prefix, suffix in ((b"\x1b", b"[A"), (b"\x1b[", b"A"), (b"\x1bO", b"A")):
                with self.subTest(search=search, prefix=prefix):
                    app, events, reads = self._run_timed_input(
                        [(0.24, prefix), (0.27, suffix), (0.4, b"\x03")],
                        search,
                        bell_read_duration=0.06,
                    )
                    self.assertEqual([name for _, name in events], ["up", "ctrl-c"])
                    self.assertAlmostEqual(events[0][0], 0.31)
                    self.assertEqual(app.current_index, 0)
                    self.assertEqual(app.is_search_mode, search)
                    self.assertEqual(app.search_query, "keep" if search else "")
                    self.assertEqual(reads, [0.25])
                    self.assertTrue(app.all_nodes[1].has_bell)

    def test_lone_escape_expires_after_input_idle_not_the_bell_deadline(self):
        for search in (False, True):
            for duration, expected_at in ((0, 0.29), (0.02, 0.29), (0.06, 0.31)):
                with self.subTest(search=search, bell_read_duration=duration):
                    app, events, reads = self._run_timed_input(
                        [(0.24, b"\x1b"), (0.4, b"\x03")],
                        search,
                        bell_read_duration=duration,
                    )
                    self.assertEqual(events[0][1], "esc")
                    self.assertAlmostEqual(events[0][0], expected_at)
                    self.assertEqual(reads, [0.25])
                    self.assertFalse(app.is_search_mode)

    def _run_timed_input(self, chunks, search, bell_read_duration=0):
        """Run the event loop with a controlled clock and byte arrival times."""
        now = 0.24
        scheduled = list(chunks)
        ready_chunk = []
        events = []
        reads = []
        app = PickerApp("sock", "tty", "$1", "@1", "%1")
        app.all_nodes = [
            make_node(pane_id=f"%{index + 1}", key=("pane", "$1", "@1", f"%{index + 1}"))
            for index in range(3)
        ]
        app.visible_nodes = list(app.all_nodes)
        app.current_index = 1
        app._bell_read_at = 0.0
        if search:
            app.begin_search()
            app.search_query = "keep"
        terminal = _LoopTerminal(_PipeStdin(0))
        apply_key = app.apply_key

        def select_input(stdin, _write, _error, timeout):
            nonlocal now
            self.assertTrue(scheduled, "the event loop did not stop after its last input")
            self.assertGreaterEqual(timeout, 0)
            arrival, chunk = scheduled[0]
            if arrival <= now + timeout:
                now = max(now, arrival)
                ready_chunk.append(chunk)
                scheduled.pop(0)
                return stdin, [], []
            now += timeout
            return [], [], []

        def reader(_socket):
            nonlocal now
            reads.append(now)
            now += bell_read_duration
            return {"%2"}

        def dispatch(key):
            events.append((now, key.name))
            return apply_key(key)

        with (
            patch("tmux_goto.ui.app.time.monotonic", lambda: now),
            patch("tmux_goto.ui.app.select.select", side_effect=select_input),
            patch("tmux_goto.ui.app.os.read", side_effect=lambda *_args: ready_chunk.pop(0)),
            patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader),
            patch.object(app, "apply_key", side_effect=dispatch),
        ):
            self.assertEqual(app.event_loop(terminal), 0)
        return app, events, reads

    def test_snapshot_and_refresh_keep_search_selection_and_topology(self):
        expected, records = load_fixture()
        caller = expected["caller"]
        other = next(record.pane_id for record in records if record.pane_id != caller["pane_id"])
        app = PickerApp("sock", "tty", caller["session_id"], caller["window_id"], caller["pane_id"])
        pending = {other}

        def reader(_socket):
            calls.append(_socket)
            return set(pending)

        calls = []
        with (
            patch("tmux_goto.ui.app.cleanup_orphan_bells"),
            patch("tmux_goto.ui.app.set_picker_border"),
            patch("tmux_goto.ui.app.load_pane_records", return_value=records),
            patch("tmux_goto.ui.app.load_name_settings"),
            patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader),
        ):
            app.fetch_data()
        self.assertEqual(calls, ["sock"])
        selected = app.visible_nodes[app.current_index]
        self.assertEqual(
            selected.key,
            ("pane", caller["session_id"], caller["window_id"], caller["pane_id"]),
        )
        self.assertFalse(selected.has_bell)
        self._assert_pane_bells(app.all_nodes, {other})
        self._assert_pane_bells(app.visible_nodes, {other})

        target = next(
            index
            for index, node in enumerate(app.visible_nodes)
            if node.node_type == "pane" and node.pane_id != caller["pane_id"]
        )
        app.current_index = target
        app.scroll_offset = min(target, 2)
        moved = app.visible_nodes[target].key
        self.assertNotEqual(moved, selected.key)
        app.is_search_mode = True
        app.search_query = "kept"
        node_ids = [id(node) for node in app.all_nodes]
        pending = {app.visible_nodes[target].pane_id}
        screen = _Screen(80, 24)
        app._terminal = screen
        app._bell_read_at = 0
        calls.clear()
        with patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader):
            app._refresh_bells()
        self.assertEqual(calls, ["sock"])
        self.assertEqual([id(node) for node in app.all_nodes], node_ids)
        self.assertEqual(app.visible_nodes[app.current_index].key, moved)
        self.assertEqual(app.scroll_offset, min(target, 2))
        self.assertEqual(app.search_query, "kept")
        self.assertTrue(app.is_search_mode)
        self._assert_pane_bells(app.all_nodes, {app.visible_nodes[target].pane_id})
        self.assertTrue(screen.frames)
        self.assertIn("[!]", screen.frames[-1])
        self.assertIn("/ kept", screen.frames[-1])
        self.assertIn("Bell: pending", screen.frames[-1])

        frames = len(screen.frames)
        calls.clear()
        app._bell_read_at = 0
        with patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader):
            app._refresh_bells()
        self.assertEqual(calls, ["sock"])
        self.assertEqual(len(screen.frames), frames)

    def test_search_copies_and_linked_locations_share_pane_state(self):
        records = [
            _record(session_id="$1", session_name="alpha", pane_id="%1"),
            _record(
                session_id="$1",
                session_name="alpha",
                pane_id="%2",
                pane_index=1,
                pane_active=0,
                pane_current_command="vim",
            ),
            _record(session_id="$2", session_name="beta", pane_id="%1"),
            _record(
                session_id="$2",
                session_name="beta",
                pane_id="%2",
                pane_index=1,
                pane_active=0,
                pane_current_command="vim",
            ),
        ]
        app = PickerApp("sock", "tty", "$1", "@1", "%1")
        app.load_records(records)
        self.assertGreaterEqual(
            sum(1 for node in app.all_nodes if node.node_type == "pane" and node.pane_id == "%2"),
            2,
        )
        app.begin_search()
        app.search_query = "vim"
        app.update_search()
        originals = {id(node) for node in app.all_nodes}
        self.assertTrue(app.visible_nodes)
        self.assertTrue(all(id(node) not in originals for node in app.visible_nodes))
        app.current_index = next(
            index for index, node in enumerate(app.visible_nodes) if node.node_type == "pane"
        )
        app.scroll_offset = 0
        selected = app.visible_nodes[app.current_index].key

        self.assertFalse(app.apply_bell_state(set()))
        self.assertTrue(app.apply_bell_state({"%2"}))
        self.assertFalse(app.apply_bell_state({"%2"}))
        for nodes in (app.all_nodes, app.visible_nodes):
            self._assert_pane_bells(nodes, {"%2"})
        self.assertEqual(app.search_query, "vim")
        self.assertEqual(app.visible_nodes[app.current_index].key, selected)
        self.assertEqual(app.scroll_offset, 0)
        self.assertTrue(app.is_search_mode)

        app.search_query = "vi"
        app.update_search()
        self._assert_pane_bells(app.visible_nodes, {"%2"})
        self.assertTrue(app.apply_bell_state({"%99"}))
        self.assertFalse(any(node.has_bell for node in app.all_nodes))
        self.assertFalse(any(node.has_bell for node in app.visible_nodes))
        self.assertEqual({id(node) for node in app.all_nodes}, originals)
        self.assertEqual(len(app.all_nodes), len(originals))
        app.apply_bell_state({"%2"})

        with patch("tmux_goto.ui.app.read_pending_bells") as reader:
            app.apply_key(Key("down"))
            app.apply_key(Key("up"))
            app.apply_key(Key("x"))
            reader.assert_not_called()
        self._assert_pane_bells(app.all_nodes, {"%2"})
        self.assertEqual(app.search_query, "vix")

    def test_refresh_interval_wakes_while_input_is_idle(self):
        now = {"t": 50.0}
        calls = []

        def reader(_socket):
            calls.append(now["t"])
            return set()

        app = PickerApp("sock", "tty", "$1", "@1", "%1")
        app.all_nodes = [make_node()]
        app.visible_nodes = list(app.all_nodes)
        app._bell_read_at = 50.0
        screen = _Screen(80, 24)
        app._terminal = screen
        with (
            patch("tmux_goto.ui.app.time.monotonic", lambda: now["t"]),
            patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader),
        ):
            app._refresh_bells()
            self.assertEqual(calls, [])
            self.assertEqual(app._input_timeout(), 0.05)
            now["t"] = 50.22
            self.assertAlmostEqual(app._input_timeout(), 0.03)
            now["t"] = 50.25
            self.assertEqual(app._input_timeout(), 0.0)
            app._refresh_bells()
            self.assertEqual(calls, [50.25])
            self.assertEqual(screen.frames, [])
            now["t"] = 50.25
            app._refresh_bells()
            self.assertEqual(calls, [50.25])

        read_fd, write_fd = os.pipe()
        terminal = _LoopTerminal(_PipeStdin(read_fd))
        live = PickerApp("sock", "tty", "$1", "@1", "%1")
        live.all_nodes = [
            make_node(node_type="session", key=("session", "$1"), tree_index="●", main_name="alpha"),
            make_node(pane_id="%1", key=("pane", "$1", "@1", "%1"), tree_index="0.0:", main_name="one"),
            make_node(
                pane_id="%1",
                key=("pane", "$2", "@9", "%1"),
                session_id="$2",
                tree_index="1.0:",
                main_name="linked",
            ),
            make_node(pane_id="%2", key=("pane", "$1", "@1", "%2"), tree_index="0.1:", main_name="two"),
            make_node(pane_id="%3", key=("pane", "$1", "@1", "%3"), tree_index="0.2:", main_name="three"),
        ]
        live.visible_nodes = list(live.all_nodes)
        live.current_index = 1
        live.scroll_offset = 0
        live.is_search_mode = True
        live.search_query = "keep"
        live._bell_read_at = time.monotonic()
        seen = []
        errors = []

        def live_reader(_socket):
            seen.append(time.monotonic())
            if len(seen) >= 2:
                return {"%1"}
            return set()

        def run():
            try:
                live.event_loop(terminal)
            except Exception as exc:
                errors.append(exc)

        started = time.monotonic()
        worker = threading.Thread(target=run, daemon=True)
        try:
            with patch("tmux_goto.ui.app.read_pending_bells", side_effect=live_reader):
                worker.start()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not any(
                    "[!]" in frame for frame in terminal.frames
                ):
                    time.sleep(0.02)
                self.assertFalse(errors)
                self.assertTrue(any("[!]" in frame for frame in list(terminal.frames)))
                marked = next(frame for frame in terminal.frames if "[!]" in frame)
                self.assertGreaterEqual(marked.count("[!]"), 2)
                self.assertIn("/ keep", marked)
                self.assertIn("Bell: pending", marked)
                session_line = next(line for line in _plain_lines(marked) if "●" in line)
                self.assertNotIn("[!]", session_line)
                self.assertEqual(live.search_query, "keep")
                self.assertEqual(live.visible_nodes[live.current_index].key, ("pane", "$1", "@1", "%1"))
                self.assertEqual(live.scroll_offset, 0)
                self.assertTrue(live.is_search_mode)
                count = len(terminal.frames)
                time.sleep(0.6)
                self.assertEqual(len(terminal.frames), count)
                elapsed = time.monotonic() - started
                self.assertGreaterEqual(len(seen), 2)
                self.assertLess(len(seen) / elapsed, 1 / 0.15)
                os.write(write_fd, b"\x03")
                worker.join(timeout=2)
        finally:
            if worker.is_alive():
                os.write(write_fd, b"\x03")
                worker.join(timeout=1)
            os.close(read_fd)
            os.close(write_fd)
        self.assertFalse(errors)
        self.assertFalse(worker.is_alive())

    def test_a_failed_refresh_keeps_the_marks(self):
        app = PickerApp("sock", "tty", "$1", "@1", "%1")
        app.all_nodes = [make_node(has_bell=True)]
        app.visible_nodes = list(app.all_nodes)
        app._bell_read_at = 0

        def reader(_socket):
            raise RuntimeError("down")

        with patch("tmux_goto.ui.app.read_pending_bells", side_effect=reader):
            app._refresh_bells()
        self.assertTrue(app.all_nodes[0].has_bell)

    def test_readme_documents_the_border_fragment(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        fragment = "#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}"
        self.assertIn(fragment, readme)
        self.assertNotIn("O/s:", readme)
        self.assertIn("does not set, save, or restore `pane-border-format`", readme)

    def _assert_pane_bells(self, nodes, pending):
        panes = [node for node in nodes if node.node_type == "pane"]
        self.assertTrue(panes)
        for node in nodes:
            if node.node_type != "pane":
                self.assertFalse(node.has_bell)
            else:
                self.assertEqual(node.has_bell, node.pane_id in pending)


class TerminalRestoreTest(unittest.TestCase):
    def test_ctrl_c_during_rename_restores_termios_and_cursor(self):
        master, text = _open_pty()

        class RenameTerminal(Terminal):
            def setup(self):
                super().setup()
                os.write(master, b"\x03")

        terminal = RenameTerminal(stdin=text, stdout=text)
        before = termios.tcgetattr(text.fileno())
        app = app_from_fixture()
        app.rename_target = RenameTarget("pane", "%1", "@label", "Pane option @label", "old")
        app.rename_text, app.rename_cursor = "old", 3
        try:
            with _MasterDrain(master) as drain:
                self.assertEqual(app.event_loop(terminal), 0)
                self.assertEqual(termios.tcgetattr(text.fileno()), before)
            self.assertEqual(drain.data.count(b"\x1b[?1049l"), 1)
            self.assertIn(b"\x1b[?25h", drain.data)
        finally:
            terminal.restore()
            text.close()
            os.close(master)

    def test_restore_is_idempotent_and_returns_handlers(self):
        master, text = _open_pty()
        previous_int = signal.getsignal(signal.SIGINT)
        before = termios.tcgetattr(text.fileno())
        terminal = Terminal(stdin=text, stdout=text)
        self.assertIsNot(terminal.stdin, sys.stdin)
        try:
            with _MasterDrain(master) as drain:
                terminal.setup()
                self.assertNotEqual(termios.tcgetattr(text.fileno()), before)
                self.assertNotEqual(signal.getsignal(signal.SIGINT), previous_int)
                terminal.restore()
                terminal.restore()
                self.assertEqual(termios.tcgetattr(text.fileno()), before)
                self.assertEqual(signal.getsignal(signal.SIGINT), previous_int)
            data = drain.data
        finally:
            terminal.restore()
            text.close()
            os.close(master)
        self.assertEqual(data.count(b"\x1b[?1049h"), 1)
        self.assertEqual(data.count(b"\x1b[?1049l"), 1)
        for sequence in (
            b"\x1b[?1000h",
            b"\x1b[?1006h",
            b"\x1b[?25l",
            b"\x1b[?1000l",
            b"\x1b[?1006l",
            b"\x1b[?25h",
        ):
            self.assertIn(sequence, data)

    def test_exception_in_the_event_loop_restores(self):
        class Boom(Terminal):
            def size(self):
                raise RuntimeError("boom")

        master, text = _open_pty()
        before = termios.tcgetattr(text.fileno())
        app = PickerApp("unused", "unused", "$0", "@0", "%0")
        terminal = Boom(stdin=text, stdout=text)
        try:
            with _MasterDrain(master) as drain:
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    app.event_loop(terminal)
                self.assertEqual(termios.tcgetattr(text.fileno()), before)
            data = drain.data
        finally:
            terminal.restore()
            text.close()
            os.close(master)
        self.assertEqual(data.count(b"\x1b[?1049h"), 1)
        self.assertEqual(data.count(b"\x1b[?1049l"), 1)

    def test_eof_restores_termios(self):
        master, text = _open_pty()
        before = termios.tcgetattr(text.fileno())
        terminal = Terminal(stdin=text, stdout=text)
        read = os.read
        try:
            app = PickerApp("unused", "unused", "$0", "@0", "%0")
            # Inject EOF after setup while retaining the tty for restoration.
            # Closing its master first makes tcgetattr fail on Linux instead.
            with _MasterDrain(master) as drain, \
                    patch("tmux_goto.ui.app.select.select", return_value=([text], [], [])), \
                    patch("tmux_goto.ui.app.os.read",
                          side_effect=lambda fd, size: b"" if fd == text.fileno() else read(fd, size)):
                self.assertEqual(app.event_loop(terminal), 0)
            self.assertEqual(termios.tcgetattr(text.fileno()), before)
            self.assertEqual(drain.data.count(b"\x1b[?1049l"), 1)
        finally:
            terminal.restore()
            text.close()
            os.close(master)

    def test_signals_restore_once_and_exit(self):
        for signame in ("SIGINT", "SIGTERM", "SIGHUP"):
            with self.subTest(signame=signame):
                code, data, stderr = _run_script(
                    f"""
import os, signal, sys, time
sys.path.insert(0, {str(ROOT)!r})
from tmux_goto.ui.terminal import Terminal
term = Terminal()
term.setup()
os.kill(os.getpid(), signal.{signame})
time.sleep(1)
raise SystemExit(3)
"""
                )
                self.assertEqual(code, 0, stderr)
                self.assertEqual(data.count(b"\x1b[?1049h"), 1, data)
                self.assertEqual(data.count(b"\x1b[?1049l"), 1, data)
                self.assertIn(b"\x1b[?1006l", data)
                self.assertIn(b"\x1b[?25h", data)

    def test_search_escape_and_quit_round_trip(self):
        script = f"""
import json, sys, termios
from pathlib import Path
root = Path({str(ROOT)!r})
sys.path.insert(0, str(root))
from tmux_goto.tmux import parse_raw_records
from tmux_goto.ui.app import PickerApp
fixtures = root / "tests" / "fixtures"
raw = (fixtures / "list-panes.txt").read_text(encoding="utf-8")
expected = json.loads((fixtures / "expected.json").read_text(encoding="utf-8"))
caller = expected["caller"]
records = parse_raw_records(raw, expected["picker_pane_id"], caller["session_id"], caller["window_id"], caller["pane_id"])
app = PickerApp("unused", "unused", caller["session_id"], caller["window_id"], caller["pane_id"])
app.load_records(records)
before = termios.tcgetattr(0)
code = app.event_loop()
after = termios.tcgetattr(0)
sys.stderr.write("termios-ok\\n" if code == 0 and after == before else "termios-bad\\n")
"""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        env = os.environ.copy()
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=slave,
            stdout=slave,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        os.close(slave)
        try:
            data = _wait_until_output(master, proc, lambda blob: b"j/k: row" in blob)
            os.write(master, b"/spaced")
            data = _wait_until_output(master, proc, lambda blob: b"1 match" in blob, data)
            time.sleep(0.08)
            os.write(master, b"\x1b")
            data = _wait_until_output(
                master,
                proc,
                lambda blob: _last_frame(blob).find(b"j/k: row") >= 0
                and b"1 match" not in _last_frame(blob),
                data,
            )
            os.write(master, b"q")
            code, stderr, data = _finish(proc, master, data)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1)
            os.close(master)
        self.assertEqual(code, 0, stderr)
        self.assertIn("termios-ok", stderr)
        self.assertIn(b"\x1b[?1049l", data)
        self.assertIn(b"\x1b[?1006l", data)


class CliExitTest(unittest.TestCase):
    def test_help_missing_args_and_runtime_errors(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["-h"]), 0)
        self.assertIn("--socket", stdout.getvalue())
        self.assertIn("original session ID", stdout.getvalue())

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(main([]), 2)
            self.assertEqual(main(["sound"]), 2)
            self.assertEqual(main(["install", "extra"]), 2)
            self.assertEqual(main(["uninstall", "extra"]), 2)
        self.assertIn("--socket", stderr.getvalue())
        self.assertIn("does not take arguments", stderr.getvalue())

        saved = {key: os.environ.get(key) for key in ("TMUX", "TMUX_PANE")}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        try:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(main(["install"]), 1)
                self.assertEqual(main(["uninstall"]), 2)
            self.assertIn("TMUX is not set", stderr.getvalue())
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        with patch("tmux_goto.cli.PickerApp.run", side_effect=RuntimeError("list-panes failed")):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(
                    ["--socket", "s", "--client", "c", "--session", "$1", "--window", "@1", "--pane", "%1"]
                )
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue().strip(), "tmux-goto: list-panes failed")


def _child_env():
    env = os.environ.copy()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_script(script: str) -> tuple[int, bytes, str]:
    master, slave = pty.openpty()
    flags = fcntl.fcntl(master, fcntl.F_GETFL)
    fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave,
        stdout=slave,
        stderr=subprocess.PIPE,
        env=_child_env(),
        start_new_session=True,
    )
    os.close(slave)
    data = bytearray()
    try:
        deadline = time.monotonic() + 3
        while proc.poll() is None and time.monotonic() < deadline:
            data.extend(_read_available(master))
            time.sleep(0.02)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1)
            raise AssertionError(f"pty script timed out\n{bytes(data)!r}")
        data.extend(_read_available(master))
        stderr = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        return proc.returncode, bytes(data), stderr
    finally:
        os.close(master)


def _wait_until_output(master, proc, predicate, data=b"", timeout=3):
    blob = bytearray(data)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        blob.extend(_read_available(master))
        if predicate(blob):
            return bytes(blob)
        if proc.poll() is not None:
            break
        time.sleep(0.02)
    blob.extend(_read_available(master))
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=1)
    err = proc.stderr.read().decode("utf-8", "replace")
    proc.stderr.close()
    raise AssertionError(f"timed out waiting for picker output\n{bytes(blob)!r}\n{err}")


def _last_frame(blob: bytes) -> bytes:
    parts = blob.split(b"\x1b[H")
    return parts[-1]


def _finish(proc, master, data):
    blob = bytearray(data)
    deadline = time.monotonic() + 3
    while proc.poll() is None and time.monotonic() < deadline:
        blob.extend(_read_available(master))
        time.sleep(0.02)
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=1)
    blob.extend(_read_available(master))
    stderr = proc.stderr.read().decode("utf-8", "replace")
    proc.stderr.close()
    return proc.returncode, stderr, bytes(blob)


if __name__ == "__main__":
    unittest.main()
