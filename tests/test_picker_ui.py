"""Input sequences, search state, rendering, and terminal restore.

Terminal checks use a pty owned by the test. They do not open the user's
tmux server. ``TMUX`` and ``TMUX_PANE`` are removed from child environments.
"""

from __future__ import annotations

import io
import json
import os
import pty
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
from tmux_goto.tmux import parse_raw_records
from tmux_goto.tree import Node, filter_tree_nodes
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
    }
    state.update(overrides)
    return SimpleNamespace(**state)


def load_fixture():
    raw = (FIXTURES / "list-panes.txt").read_text(encoding="utf-8")
    expected = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    caller = expected["caller"]
    records = parse_raw_records(
        raw, expected["picker_pane_id"], caller["window_id"], caller["pane_id"]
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


class TerminalRestoreTest(unittest.TestCase):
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
        previous_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        master, slave = pty.openpty()
        text = None
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            before = termios.tcgetattr(slave)
            os.close(master)
            text = io.TextIOWrapper(
                os.fdopen(slave, "r+b", buffering=0),
                encoding="utf-8",
                newline="\n",
                write_through=True,
            )
            app = PickerApp("unused", "unused", "$0", "@0", "%0")
            code = app.event_loop(Terminal(stdin=text, stdout=text))
            self.assertEqual(code, 0)
            self.assertEqual(termios.tcgetattr(text.fileno()), before)
        finally:
            signal.signal(signal.SIGHUP, previous_hup)
            if text is not None:
                text.close()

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
records = parse_raw_records(raw, expected["picker_pane_id"], caller["window_id"], caller["pane_id"])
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
                self.assertEqual(main(["uninstall"]), 1)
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
