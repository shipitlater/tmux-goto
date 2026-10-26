"""Regression baseline for the migrated picker.

Expected results were captured by executing the original picker
(SHA-256 a6c806ec7c89e44b2e3b058eb8e5b8b277094674009ab6e647720cb3faef4a5e)
against tests/fixtures/list-panes.txt. That file is real `list-panes -F`
output from an isolated tmux 3.8 server. Its lines are reversed from tmux's
emission order so tree sorting is visible. The snapshot includes the calling
pane, the modal picker pane, another modal pane, three sessions, a linked
window, a zoomed pane, and synchronized panes. Global `@window_name` and
`@pane_name` values were set on that server and must not be inherited.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.text import (
    abbreviate_path,
    format_title_display,
    sanitize_text,
    string_width,
)
from tmux_goto.tmux import parse_raw_records
from tmux_goto.tree import (
    build_tree_nodes,
    filter_tree_nodes,
    jump_session_next,
    jump_session_prev,
    jump_window_next,
    jump_window_prev,
)
from tmux_goto.ui.app import PickerApp


FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCRIPT = ROOT / "tmux-goto.py"
PICKER = SimpleNamespace(
    parse_raw_records=parse_raw_records,
    build_tree_nodes=build_tree_nodes,
    filter_tree_nodes=filter_tree_nodes,
    jump_window_next=jump_window_next,
    jump_window_prev=jump_window_prev,
    jump_session_next=jump_session_next,
    jump_session_prev=jump_session_prev,
    string_width=string_width,
    abbreviate_path=abbreviate_path,
    sanitize_text=sanitize_text,
    format_title_display=format_title_display,
    TmuxGotoPicker=PickerApp,
)


def node_payload(node):
    payload = dataclasses.asdict(node)
    payload["key"] = list(node.key)
    # Bell marks are applied by the picker after the tree is built.
    payload.pop("has_bell")
    return payload


def search_view(nodes):
    return [
        {
            "key": list(node.key),
            "node_type": node.node_type,
            "is_direct_match": node.is_direct_match,
            "tree_index": node.tree_index,
            "prefix": node.prefix,
            "display_name": node.display_name,
            "main_name": node.main_name,
            "target": node.target,
        }
        for node in nodes
    ]


class PickerBaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (FIXTURES / "list-panes.txt").read_text(encoding="utf-8")
        cls.expected = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
        caller = cls.expected["caller"]
        cls.records = PICKER.parse_raw_records(
            cls.raw,
            cls.expected["picker_pane_id"],
            caller["session_id"],
            caller["window_id"],
            caller["pane_id"],
        )
        cls.nodes = PICKER.build_tree_nodes(
            cls.records,
            caller["session_id"],
            caller["window_id"],
            caller["pane_id"],
        )
        cls.raw_map = {record.pane_id: record for record in cls.records}

    def test_cli_requires_the_five_arguments(self):
        env = os_env_without_live_tmux()
        help_run = subprocess.run(
            [sys.executable, str(SCRIPT), "-h"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        for flag in ("--socket", "--client", "--session", "--window", "--pane"):
            self.assertIn(flag, help_run.stdout)
        self.assertIn("tmux socket path", help_run.stdout)
        self.assertIn("original pane ID", help_run.stdout)

        missing = subprocess.run(
            [sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--socket", missing.stderr)

    def test_parser_excludes_picker_and_keeps_other_modal(self):
        self.assertIn("'''caller' '0' '%1'", self.raw)
        self.assertIn("'%10'", self.raw)
        pane_ids = [record.pane_id for record in self.records]
        self.assertNotIn("%10", pane_ids)
        self.assertIn("%9", pane_ids)
        self.assertEqual(len(self.records), 12)
        modal = [record for record in self.records if record.pane_modal_flag == 1]
        self.assertEqual([record.pane_id for record in modal], ["%9"])

        caller_panes = [record for record in self.records if record.window_id == "@1"]
        self.assertEqual({record.pane_id for record in caller_panes}, {"%1", "%3"})
        self.assertTrue(all(record.window_active == 1 for record in caller_panes))
        self.assertEqual(
            [record.pane_id for record in caller_panes if record.pane_active == 1],
            ["%1"],
        )
        self.assertEqual([dataclasses.asdict(record) for record in self.records], self.expected["records"])

    def test_linked_caller_window_keeps_the_other_sessions_active_window(self):
        def row(session, windows, window, windex, wactive, pane, pindex, pactive):
            fields = [
                session, "name", str(windows), window, str(windex), "win", str(wactive),
                pane, str(pindex), "title", "sleep", "/tmp", str(pactive),
                "0", "", "", "", "0", "0",
            ]
            return " ".join(shlex.quote(field) for field in fields)

        stdout = "\n".join([
            row("$1", 2, "@1", 1, 0, "%1", 0, 0),
            row("$1", 2, "@1", 1, 0, "%3", 1, 1),
            row("$1", 2, "@8", 2, 1, "%8", 0, 1),
            row("$2", 2, "@1", 0, 0, "%1", 0, 0),
            row("$2", 2, "@1", 0, 0, "%3", 1, 1),
            row("$2", 2, "@2", 1, 1, "%2", 0, 1),
        ]) + "\n"
        records = PICKER.parse_raw_records(stdout, "", "$1", "@1", "%1")
        nodes = PICKER.build_tree_nodes(records, "$1", "@1", "%1")
        by_key = {node.key: node for node in nodes}

        self.assertEqual(by_key[("session", "$1")].target, "$1:@1.%1")
        self.assertTrue(by_key[("window", "$1", "@1")].is_active_window)
        self.assertEqual(by_key[("window", "$2", "@1")].target, "$2:@1.%1")
        self.assertTrue(by_key[("pane", "$2", "@1", "%1")].is_active_pane)
        self.assertFalse(by_key[("pane", "$2", "@1", "%3")].is_active_pane)
        self.assertEqual(by_key[("session", "$2")].target, "$2:@2.%2")
        self.assertFalse(by_key[("window", "$2", "@1")].is_active_window)
        self.assertTrue(by_key[("window", "$2", "@2")].is_active_window)

    def test_tree_sort_targets_names_and_flags(self):
        self.assertEqual(self.records[0].pane_id, "%7")
        self.assertEqual(self.records[0].session_name, "zeta")
        self.assertEqual(
            [node.session_name for node in self.nodes if node.node_type == "session"],
            ["alpha", "mid", "zeta"],
        )
        self.assertTrue(all(node.has_bell is False for node in self.nodes))
        self.assertEqual([node_payload(node) for node in self.nodes], self.expected["nodes"])

        by_key = {node.key: node for node in self.nodes}
        self.assertEqual(by_key[("session", "$1")].target, "$1:@1.%1")
        self.assertEqual(by_key[("window", "$1", "@1")].target, "$1:@1.%1")
        self.assertEqual(by_key[("session", "$0")].target, "$0:@4.%6")
        self.assertEqual(by_key[("window", "$0", "@0")].target, "$0:@0.%9")
        self.assertEqual(by_key[("session", "$2")].target, "$2:@2.%2")

        caller_window = by_key[("window", "$1", "@1")]
        self.assertEqual(caller_window.display_name, "  spaced  name  ")
        self.assertEqual(caller_window.main_name, "@  spaced  name  ")
        notes = by_key[("window", "$1", "@3")]
        self.assertEqual(notes.display_name, "notes")
        self.assertEqual(notes.main_name, "notes")
        self.assertEqual(notes.custom_name, "")
        mid = by_key[("window", "$2", "@2")]
        self.assertEqual(mid.display_name, "   ")
        self.assertEqual(mid.main_name, "@   ")
        plain = by_key[("window", "$0", "@0")]
        self.assertEqual(plain.display_name, "a\x01b\t c\x7f")
        self.assertEqual(plain.main_name, "@ab  c")

        custom_pane = by_key[("pane", "$1", "@1", "%3")]
        self.assertEqual(custom_pane.main_name, "@custom pane")
        self.assertEqual(custom_pane.show_process, "sleep")
        same_name = by_key[("pane", "$1", "@3", "%5")]
        self.assertEqual(same_name.main_name, "@sleep")
        self.assertEqual(same_name.show_process, "")
        spaced_pane = by_key[("pane", "$0", "@0", "%0")]
        self.assertEqual(spaced_pane.display_name, "  keep spaces  ")
        self.assertEqual(spaced_pane.main_name, "@  keep spaces  ")
        self.assertEqual(spaced_pane.show_process, "sleep")
        empty_pane = by_key[("pane", "$2", "@2", "%2")]
        self.assertEqual(empty_pane.custom_name, "")
        self.assertEqual(empty_pane.main_name, "sleep")

        for node in self.nodes:
            for value in (
                node.display_name,
                node.main_name,
                node.original_name,
                node.custom_name,
                node.process,
            ):
                self.assertNotIn("GLOBAL_", value)

        self.assertEqual(
            [node.pane_id for node in self.nodes if node.is_zoomed],
            ["%4"],
        )
        self.assertEqual(
            [node.pane_id for node in self.nodes if node.is_sync],
            ["%2", "%8"],
        )
        self.assertEqual(
            [node.key for node in self.nodes if node.is_current_location],
            [("pane", "$1", "@1", "%1")],
        )
        linked = [
            (node.session_id, node.window_index, node.pane_id)
            for node in self.nodes
            if node.node_type == "pane" and node.window_id == "@4"
        ]
        self.assertEqual(
            linked,
            [
                ("$1", 2, "%6"),
                ("$1", 2, "%7"),
                ("$0", 1, "%6"),
                ("$0", 1, "%7"),
            ],
        )
        caller = self.expected["caller"]
        initial = next(
            index
            for index, node in enumerate(self.nodes)
            if node.key == ("pane", caller["session_id"], caller["window_id"], caller["pane_id"])
        )
        self.assertEqual(initial, 2)
        self.assertEqual(initial, self.expected["initial_index"])

    def test_search_keeps_ancestors_not_every_child(self):
        spaced = PICKER.filter_tree_nodes(self.nodes, self.raw_map, "spaced")
        self.assertEqual(
            [(node.node_type, node.is_direct_match, node.key) for node in spaced],
            [
                ("session", False, ("session", "$1")),
                ("window", True, ("window", "$1", "@1")),
            ],
        )
        self.assertEqual(spaced[1].tree_index, "  └─ 0:")
        self.assertEqual(
            search_view(spaced),
            search_view(PICKER.filter_tree_nodes(self.nodes, self.raw_map, "SPACED")),
        )

        quotes = PICKER.filter_tree_nodes(self.nodes, self.raw_map, "quotes")
        self.assertEqual(
            [(node.is_direct_match, node.key, node.tree_index) for node in quotes],
            [
                (False, ("session", "$1"), "●"),
                (False, ("window", "$1", "@1"), "  └─ 0:"),
                (True, ("pane", "$1", "@1", "%3"), "     └─ 0.1:"),
            ],
        )

        shared = PICKER.filter_tree_nodes(self.nodes, self.raw_map, "shared")
        shared_panes = [node for node in shared if node.node_type == "pane"]
        self.assertEqual([node.pane_id for node in shared_panes], ["%6", "%6"])
        self.assertEqual(
            [(node.session_id, node.is_direct_match, node.tree_index) for node in shared_panes],
            [("$1", True, "     └─ 2.0:"), ("$0", True, "     └─ 1.0:")],
        )
        self.assertNotIn("%7", [node.pane_id for node in shared])

        self.assertEqual(
            PICKER.filter_tree_nodes(self.nodes, self.raw_map, "GLOBAL_SHOULD_NOT_APPLY"),
            [],
        )
        for query, expected_rows in self.expected["searches"].items():
            self.assertEqual(
                search_view(PICKER.filter_tree_nodes(self.nodes, self.raw_map, query)),
                expected_rows,
                query,
            )

        dropped = self._search_from(("pane", "$1", "@4", "%7"), "spaced")
        self.assertEqual(
            [node.key for node in dropped.visible_nodes],
            [("session", "$1"), ("window", "$1", "@1")],
        )
        self.assertEqual(dropped.visible_nodes[dropped.current_index].key, ("window", "$1", "@1"))

        moved = self._search_from(("window", "$1", "@3"), "shared")
        self.assertEqual(moved.visible_nodes[moved.current_index].key, ("window", "$1", "@4"))

        kept = self._search_from(("window", "$1", "@4"), "shared")
        self.assertEqual(kept.visible_nodes[kept.current_index].key, ("window", "$1", "@4"))

    def test_navigation_jumps(self):
        jumps = {
            "jump_window_next": PICKER.jump_window_next,
            "jump_window_prev": PICKER.jump_window_prev,
            "jump_session_next": PICKER.jump_session_next,
            "jump_session_prev": PICKER.jump_session_prev,
        }
        labels = self._jump_indexes()
        actual = []
        for name, function in jumps.items():
            for label, index in labels.items():
                result = function(self.nodes, index)
                actual.append(
                    {
                        "fn": name,
                        "from_label": label,
                        "from_index": index,
                        "from_key": list(self.nodes[index].key),
                        "result_index": result,
                        "result_key": list(self.nodes[result].key),
                    }
                )
        self.assertEqual(actual, self.expected["navigation"])
        self.assertEqual(PICKER.jump_window_next(self.nodes, labels["alpha_session"]), 1)
        self.assertEqual(self.nodes[1].key, ("window", "$1", "@1"))
        self.assertEqual(PICKER.jump_window_next(self.nodes, labels["caller_pane"]), 4)
        self.assertEqual(self.nodes[4].key, ("window", "$1", "@3"))
        self.assertEqual(PICKER.jump_window_prev(self.nodes, labels["caller_pane"]), labels["caller_pane"])
        self.assertEqual(PICKER.jump_window_prev(self.nodes, labels["mid_session"]), 7)
        self.assertEqual(self.nodes[7].key, ("window", "$1", "@4"))
        self.assertEqual(PICKER.jump_session_next(self.nodes, labels["caller_pane"]), labels["mid_session"])
        self.assertEqual(PICKER.jump_session_prev(self.nodes, labels["zeta_session"]), labels["mid_session"])
        self.assertEqual(PICKER.jump_session_next(self.nodes, labels["last_node"]), labels["last_node"])

    def test_display_width_hangul_combining_ansi_and_paths(self):
        self.assertEqual(PICKER.string_width("abc"), 3)
        self.assertEqual(PICKER.string_width("한글"), 4)
        self.assertEqual(PICKER.string_width("e\u0301"), 1)
        self.assertEqual(PICKER.string_width("\u0301"), 0)
        self.assertEqual(PICKER.string_width("가\u0308"), 2)
        self.assertEqual(PICKER.string_width("Ａ"), 2)
        self.assertEqual(PICKER.string_width("\x1b[31mred\x1b[0m"), 3)
        self.assertEqual(PICKER.string_width("\x1b[1;34m●\x1b[0m"), 1)
        self.assertEqual(PICKER.string_width("\x1b[32m한글\x1b[0m"), 4)
        self.assertEqual(PICKER.string_width("\x1b[0m"), 0)
        self.assertEqual(PICKER.abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 16), "…/macOS/Setup")
        self.assertEqual(PICKER.abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 8), "…/Setup")
        self.assertEqual(PICKER.abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 4), "…/Se")
        self.assertEqual(PICKER.abbreviate_path("한글/경로/마지막", 8), "…/마지막")
        self.assertEqual(PICKER.abbreviate_path("/tmp/short", 20), "/tmp/short")
        self.assertEqual(PICKER.abbreviate_path("", 10), "")
        self.assertEqual(PICKER.sanitize_text("  a  b  "), "  a  b  ")
        self.assertEqual(PICKER.sanitize_text("a\nb\tc"), "a b c")
        self.assertEqual(PICKER.sanitize_text("a\x01b\t c\x7f"), "ab  c")
        self.assertEqual(PICKER.sanitize_text("   "), "   ")
        self.assertEqual(PICKER.format_title_display("custom", "orig"), "@custom (orig)")
        self.assertEqual(PICKER.format_title_display("same", "same"), "@same")
        self.assertEqual(PICKER.format_title_display("", "orig"), "orig")
        self.assertEqual(PICKER.format_title_display("  x  ", "  x  "), "@x")

        for row in self.expected["display"]["string_width"]:
            self.assertEqual(PICKER.string_width(row["text"]), row["width"], row["text"])
        for row in self.expected["display"]["abbreviate_path"]:
            self.assertEqual(
                PICKER.abbreviate_path(row["path"], row["max_width"]),
                row["result"],
                row,
            )
        for row in self.expected["display"]["sanitize_text"]:
            self.assertEqual(PICKER.sanitize_text(row["text"]), row["result"], row["text"])
        for row in self.expected["display"]["format_title_display"]:
            self.assertEqual(
                PICKER.format_title_display(row["custom_name"], row["orig_title"]),
                row["result"],
                row,
            )

    def _search_from(self, key, query):
        picker = PICKER.TmuxGotoPicker("unused-socket", "unused-tty", "$1", "@1", "%1")
        picker.all_nodes = self.nodes
        picker.raw_records_map = self.raw_map
        picker.visible_nodes = list(self.nodes)
        picker.current_index = next(index for index, node in enumerate(self.nodes) if node.key == key)
        picker.search_query = query
        picker.update_search()
        return picker

    def _jump_indexes(self):
        def find(predicate):
            return next(index for index, node in enumerate(self.nodes) if predicate(node))

        caller = self.expected["caller"]
        return {
            "alpha_session": find(lambda node: node.node_type == "session" and node.session_name == "alpha"),
            "mid_session": find(lambda node: node.node_type == "session" and node.session_name == "mid"),
            "zeta_session": find(lambda node: node.node_type == "session" and node.session_name == "zeta"),
            "caller_pane": find(
                lambda node: node.key
                == ("pane", caller["session_id"], caller["window_id"], caller["pane_id"])
            ),
            "notes_window": find(
                lambda node: node.node_type == "window"
                and node.session_name == "alpha"
                and node.original_name == "notes"
            ),
            "alpha_shared_pane": find(
                lambda node: node.node_type == "pane"
                and node.session_name == "alpha"
                and node.window_index == 2
                and node.pane_index == 1
            ),
            "zeta_plain_window": find(
                lambda node: node.node_type == "window"
                and node.session_name == "zeta"
                and node.original_name == "plain"
            ),
            "last_node": len(self.nodes) - 1,
        }


def os_env_without_live_tmux():
    env = os.environ.copy()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    return env


if __name__ == "__main__":
    unittest.main()
