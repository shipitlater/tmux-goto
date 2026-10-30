"""Rename storage, picker refresh, and input on owned tmux servers."""

from __future__ import annotations

import os
import unittest
from pathlib import Path

from test_install import ServerCase
from tmux_goto.cli import run_server_command
from tmux_goto.tree import filter_tree_nodes
from tmux_goto.ui.app import PickerApp
from tmux_goto.ui.input import Key, Mouse
from tmux_goto.ui.render import render_screen


class PickerRenameTest(ServerCase):
    def app(self):
        session = self._format("alpha:0", "#{session_id}")
        window = self._format("alpha:0", "#{window_id}")
        pane = self._format("alpha:0", "#{pane_id}")
        app = PickerApp(self.sock, "unused", session, window, pane)
        app.fetch_data()
        return app

    def select(self, app, kind, target=None):
        app.current_index = next(
            i for i, node in enumerate(app.visible_nodes)
            if node.node_type == kind and (target is None or target in node.key)
        )
        return app.visible_nodes[app.current_index].key

    def type(self, app, text):
        for char in text:
            app.apply_key(Key(char))

    def test_native_names_are_literal_and_session_reordering_keeps_selection(self):
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        app = self.app()
        key = self.select(app, "session", app.orig_session_id)
        app.apply_key(Key("r"))
        self.assertEqual(app.rename_text, "alpha")
        name = "zeta 한글 ' \" $HOME #{pid} ##{pid} #(printf x)"
        self.type(app, name)
        app.apply_key(Key("enter"))
        self.assertIsNone(app.rename_target, app.status_message)
        self.assertEqual(self._format(app.orig_session_id + ":", "#{session_name}"), name)
        self.assertEqual(app.visible_nodes[app.current_index].key, key)
        self.assertEqual([n.session_name for n in app.all_nodes if n.node_type == "session"], ["beta", name])
        self.assertIn(name, app.visible_nodes[app.current_index].location)

        key = self.select(app, "window", app.orig_window_id)
        for name in (";", "-leading", "window 한글 ' \" $HOME #{pid} ##{pid} #(printf x)"):
            app.apply_key(Key("r"))
            self.type(app, name)
            app.apply_key(Key("enter"))
            self.assertIsNone(app.rename_target, app.status_message)
            self.assertEqual(self._format(app.orig_window_id, "#{window_name}"), name)
            self.assertEqual(app.visible_nodes[app.current_index].key, key)
        self.assertEqual(self.tmux("show-options", "-wv", "-t", app.orig_window_id, "automatic-rename").stdout, "off\n")

    def test_local_names_create_delete_and_refresh_linked_rows_with_fixed_keys(self):
        self.tmux("set-option", "-g", "@goto-window-name-option", "@label")
        self.tmux("set-option", "-g", "@goto-pane-name-option", "@task")
        self.tmux("set-option", "-wg", "@label", "parent window")
        self.tmux("set-option", "-wg", "@task", "parent pane")
        self.tmux("set-option", "-w", "-t", "alpha:0", "automatic-rename", "on")
        self.tmux("new-session", "-d", "-s", "beta", "--", "sleep", "600")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:")
        app = self.app()
        key = self.select(app, "window", app.orig_window_id)
        app.apply_key(Key("r"))
        self.assertEqual(app.rename_text, "")
        self.assertEqual(app.rename_target.label, "Window option @label")
        self.tmux("set-option", "-g", "@goto-window-name-option", "@changed")
        self.type(app, "linked 한글 #{pid}")
        app.apply_key(Key("enter"))
        self.assertIsNone(app.rename_target, app.status_message)
        self.assertEqual(self.tmux("show-options", "-wv", "-t", app.orig_window_id, "@label").stdout, "linked 한글 #{pid}\n")
        self.assertEqual(app.visible_nodes[app.current_index].key, key)
        linked = [n for n in app.all_nodes if n.node_type == "window" and n.window_id == app.orig_window_id]
        self.assertEqual(len(linked), 2)
        self.assertTrue(all(n.custom_name == "linked 한글 #{pid}" for n in linked))
        self.assertEqual(self.tmux("show-options", "-wv", "-t", app.orig_window_id, "automatic-rename").stdout, "on\n")
        self.assertIn("linked 한글 #{pid}", render_screen(app, 120, 24))
        self.assertTrue(filter_tree_nodes(app.all_nodes, app.raw_records_map, "linked 한글"))
        app.apply_key(Key("r"))
        app.apply_key(Key("backspace"))
        app.apply_key(Key("enter"))
        self.assertIsNone(app.rename_target, app.status_message)
        self.assertEqual(self.tmux("show-options", "-wqv", "-t", app.orig_window_id, "@label").stdout, "")
        self.assertEqual(self.tmux("show-options", "-wgv", "@label").stdout, "parent window\n")
        self.assertFalse(filter_tree_nodes(app.all_nodes, app.raw_records_map, "linked 한글"))

        key = self.select(app, "pane", app.orig_pane_id)
        app.apply_key(Key("r"))
        self.assertEqual(app.rename_text, "")
        sentinel = Path(self.tmp.name) / "injected"
        value = f"pane 한글 ' \" $HOME #{{pid}} ; $(touch {sentinel})"
        self.type(app, value)
        app.apply_key(Key("enter"))
        self.assertIsNone(app.rename_target, app.status_message)
        self.assertEqual(self.tmux("show-options", "-pqv", "-t", app.orig_pane_id, "@task").stdout, value + "\n")
        self.assertFalse(sentinel.exists())
        self.assertEqual(app.visible_nodes[app.current_index].key, key)
        self.assertEqual(len([n for n in app.all_nodes if n.pane_id == app.orig_pane_id and n.node_type == "pane" and n.custom_name == value]), 2)
        app.apply_key(Key("r"))
        app.apply_key(Key("\x15"))
        app.apply_key(Key("enter"))
        self.assertEqual(self.tmux("show-options", "-pqv", "-t", app.orig_pane_id, "@task").stdout, "")

    def test_guidance_cancel_errors_and_search_leave_state_consistent(self):
        app = self.app()
        key = app.visible_nodes[app.current_index].key
        app.apply_key(Key("r"))
        self.assertIsNone(app.rename_target)
        self.assertIn("@goto-pane-name-option", render_screen(app, 80, 24))
        self.assertEqual(app.visible_nodes[app.current_index].key, key)
        self.select(app, "session")
        self.tmux("new-session", "-d", "-s", "duplicate", "--", "sleep", "600")
        app.apply_key(Key("r"))
        self.type(app, "duplicate")
        app.apply_key(Key("enter"))
        self.assertIn("duplicate session", app.status_message)
        self.assertEqual(app.rename_text, "duplicate")
        self.assertIsNotNone(app.rename_target)
        app.apply_key(Key("\x15"))
        app.apply_key(Key("enter"))
        self.assertIn("empty", app.status_message)
        app.apply_mouse(Mouse(0, 5, 5, False))
        self.assertIsNotNone(app.rename_target)
        app.apply_key(Key("esc"))
        self.assertIsNone(app.rename_target)
        self.assertEqual(self._format("alpha:", "#{session_name}"), "alpha")
        app.apply_key(Key("/"))
        app.apply_key(Key("r"))
        self.assertEqual(app.search_query, "r")
        self.assertIsNone(app.rename_target)
        app.apply_key(Key("esc"))

        victim = self.tmux("new-window", "-d", "-P", "-F", "#{window_id}", "--", "sleep", "600").stdout.strip()
        app = self.app()
        key = self.select(app, "window", victim)
        app.apply_key(Key("r"))
        self.type(app, "missing target")
        self.tmux("kill-window", "-t", victim)
        app.apply_key(Key("enter"))
        self.assertIsNotNone(app.rename_target)
        self.assertEqual(app.rename_text, "missing target")
        self.assertTrue(app.status_message)
        self.assertEqual(app.visible_nodes[app.current_index].key, key)

    def test_real_modal_input_save_cancel_and_search(self):
        self.tmux("set-option", "-g", "@goto-pane-name-option", "@task")
        pane = self._format("alpha:0", "#{pane_id}")
        self.tmux("set-option", "-p", "-t", pane, "@task", "initial")
        run_server_command("install")
        self._attach(160, 40)
        os.write(self.master, b"\x02\t")
        modal = self._wait_modal()
        self._wait_capture(modal, "@initial")
        self.tmux("send-keys", "-t", modal, "r")
        self._wait_capture(modal, "Pane option @task: initial")
        os.write(self.master, "이름 #{pid} ' \" ;".encode())
        self._wait_capture(modal, "이름 #{pid} ' \" ;")
        self.tmux("send-keys", "-t", modal, "Left", "BSpace", "Right")
        self._wait_capture(modal, "이름 #{pid} ' \";")
        self.tmux("send-keys", "-t", modal, "Enter")
        self._wait_capture(modal, "@이름 #{pid} ' \";")
        self.assertEqual(self.tmux("show-options", "-pqv", "-t", pane, "@task").stdout, "이름 #{pid} ' \";\n")
        self.tmux("send-keys", "-t", modal, "r")
        self._wait_capture(modal, "Pane option @task:")
        self._send_literal(modal, "cancelled")
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "/")
        self._send_literal(modal, "이름")
        self._wait_capture(modal, "/ 이름")
        self.tmux("send-keys", "-t", modal, "Escape")
        self._wait_capture(modal, "j/k: row")
        self.tmux("send-keys", "-t", modal, "q")
        self._wait_until(lambda: modal not in self._pane_ids())
        self.assertEqual(self.tmux("show-options", "-pqv", "-t", pane, "@task").stdout, "이름 #{pid} ' \";\n")


if __name__ == "__main__":
    unittest.main()
