"""Pane bell marks, visits, and handoff acks on an isolated tmux server.

Every server uses a temporary socket and ``-f /dev/null``. Commands pass
``-S``. ``TMUX`` and ``TMUX_PANE`` are removed so the user's server is never
used. Cleanup is ``kill-server`` with that socket.
"""

from __future__ import annotations

import fcntl
import os
import pty
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tmux_goto.bell import (
    EXIT_HOOK_BODY,
    EXIT_HOOK_NAME,
    MARK_HOOK_BODY,
    MARK_HOOK_NAME,
    CLOSE_HOOK_NAME,
    CLOSE_REQUEST,
    BEGIN_HOOK_NAME,
    END_HOOK_NAME,
    BEGIN_OWNER_OPTION,
    END_OWNER_OPTION,
    CLOSING_OPTION,
    bell_pane_ids,
    orphan_cleanup_argv,
    parse_pending_bells,
    read_pending_bells,
    state_hooks,
)
from tmux_goto.tmux import MISSING_TARGET_MESSAGE, SWITCH_FAILED_MESSAGE, queue_picker_handoff


SCRIPT = ROOT / "tmux-goto.py"
_ENV_KEYS = ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")


@dataclass(frozen=True)
class Handoff:
    client: str
    origin: str
    session: str
    window: str
    target: str
    picker: str


class ParsePendingBellsTest(unittest.TestCase):
    def test_handoff_restores_the_hup_handler_when_setup_raises(self):
        previous = signal.getsignal(signal.SIGHUP)
        with patch("tmux_goto.install.ensure_picker_close_hook", side_effect=RuntimeError("fixture failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                queue_picker_handoff("/unused-owned-socket", "%1", "/unused-owned-tty", "%2", server_pid="1")
        self.assertIs(signal.getsignal(signal.SIGHUP), previous)

    def test_hook_bodies_are_tmux_commands_without_audio_or_delay(self):
        self.assertIn((MARK_HOOK_NAME, MARK_HOOK_BODY), state_hooks())
        self.assertEqual(MARK_HOOK_BODY, 'set-option -s "@goto-bell-#{hook_pane}" 1')
        self.assertEqual(EXIT_HOOK_BODY, 'set-option -u -s "@goto-bell-#{hook_pane}"')
        self.assertIn((EXIT_HOOK_NAME, EXIT_HOOK_BODY), state_hooks())
        for name, body in state_hooks():
            if name == CLOSE_HOOK_NAME:
                self.assertIn("run-shell -C", body)
                self.assertNotIn("run-shell -b", body)
            else:
                self.assertNotIn("run-shell", body)
            self.assertNotIn("sleep", body)
            self.assertNotIn("afplay", body)
            self.assertNotIn("paplay", body)

    def test_server_table_keeps_only_unacknowledged_pane_ids(self):
        text = "\n".join(
            [
                "@goto-bell-%1 1",
                '@goto-bell-%2 "1"',
                "@goto-bell-%3 0",
                "@goto-bell-sound off",
                '@goto-runtime-closing "%99"',
                "monitor-bell off",
                'dark-theme-black "#{?#{e|>=:#{client_colours},256},gray5,black}"',
            ]
        )
        self.assertEqual(parse_pending_bells(text), {"%1", "%2"})

    def test_orphan_cleanup_checks_each_candidate_in_one_command(self):
        text = "\n".join(
            [
                "@goto-bell-%10 1",
                "@goto-bell-%2 0",
                '@goto-bell-%2 "1"',
                "@goto-bell-sound off",
                "@goto-runtime-closing %99",
                "@goto-bell-%x 1",
                "@goto-bell- 1",
            ]
        )
        self.assertEqual(bell_pane_ids(text), ("%2", "%10"))
        self.assertEqual(
            orphan_cleanup_argv(["%42"]),
            [
                "if-shell",
                "-F",
                "#{S:#{W:#{P:#{?#{==:#{pane_id},%42},1,}}}}",
                "",
                "set-option -suq @goto-bell-%42",
            ],
        )
        two = orphan_cleanup_argv(["%1", "%2"])
        self.assertEqual(two.count(";"), 1)
        self.assertNotIn("run-shell", two)
        self.assertNotIn("-b", two)
        self.assertEqual(two[0], "if-shell")
        self.assertEqual(two[1], "-F")
        self.assertEqual(two[3], "")
        self.assertEqual(two[4], "set-option -suq @goto-bell-%1")
        for pane_id in ("", "42", "%", "%42x", "%42;id", "%%1"):
            with self.assertRaises(ValueError):
                orphan_cleanup_argv([pane_id])


class BellStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmux-goto-bell-")
        self.sock = str(Path(self.tmp.name) / "tmux.sock")
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmp.name
        self.env = os.environ.copy()
        for name in ("ENV", "BASH_ENV", "ZDOTDIR"):
            self.env.pop(name, None)
        self.env["TERM"] = "xterm-256color"
        self.master = None
        self.proc = None
        self.transcript = bytearray()
        self.extra_procs = []
        self.extra_masters = []
        self.addCleanup(self._cleanup)

    def test_concurrent_native_close_ranges_preserve_each_final_visit(self):
        self._assert_concurrent_native_close_ranges(("alpha", "beta"))

    def test_concurrent_native_close_ranges_preserve_reverse_final_visits(self):
        self._assert_concurrent_native_close_ranges(("beta", "alpha"))

    def _assert_concurrent_native_close_ranges(self, order):
        contexts = self._overlapping_fixture()
        ready, release = (Path(self.tmp.name) / name for name in ("concurrent-ready", "concurrent-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        self.tmux("set-hook", "-g", "@test-concurrent-hold", "run-shell " + shlex.quote(script))
        for c in contexts.values():
            closing = "#{O/v:#{?#{==:#{option_name}," + CLOSING_OPTION + "},#{option_value},}}"
            body = "if-shell -F '#{==:#{hook_old_pane}," + c.picker + "}' " + shlex.quote('set-option -saF @concurrent-close-trace "|' + closing + '"')
            self.tmux("set-hook", "-w", "-t", c.window, "window-pane-changed[zz-trace]", body)
        self._install_hooks()
        self.tmux("set-hook", "-E", "-t", contexts["alpha"].origin, "@test-concurrent-hold")
        self._wait_until(ready.exists)
        for name in order:
            self.assertEqual(self._submit_handoff(contexts[name]), 0)
        self.assertEqual(self.tmux("show-options", "-sqv", CLOSING_OPTION).stdout, "")
        release.touch()
        expected_trace = "".join("|" + contexts[name].picker for name in order)
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@concurrent-close-trace").stdout.strip() == expected_trace)
        self._wait_until(lambda: read_pending_bells(self.sock) == {c.origin for c in contexts.values()})
        self._assert_close_finished()

    def test_dead_origin_failed_handoff_keeps_fallback_and_target_bells(self):
        self._assert_origin_handoff(origin_dies=True, switch_fails=True)

    def test_live_origin_successful_handoff_keeps_only_real_visit_acks(self):
        self._assert_origin_handoff(origin_dies=False, switch_fails=False)

    def test_live_origin_failed_handoff_keeps_only_real_visit_acks(self):
        self._assert_origin_handoff(origin_dies=False, switch_fails=True)

    def test_dead_origin_successful_handoff_keeps_only_real_visit_acks(self):
        self._assert_origin_handoff(origin_dies=True, switch_fails=False)

    def test_active_direct_picker_allows_another_clients_visit_before_atomic_close(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        self.tmux("set-hook", "-g", "window-pane-changed[zz-observe]", 'set-option -sF @direct-old-pane "#{hook_old_pane}"')
        visitor = self._attach_client("alpha")
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Atomic direct target")
        for pane in (origin, target):
            self._ring(pane)
        wrapper, ready, release = self._close_barrier()
        picker, status = self._start_direct_picker(tty, origin, session, window, wrapper)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "Atomic direct target")
        self._wait_capture(picker, "Bell: pending")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(ready.exists)
        self.assertEqual(self._client_pane(visitor), picker)
        # The regular picker is still active. This is a real visit whose
        # old_pane is the picker, not its eventual removal event.
        self.tmux("select-pane", "-t", origin)
        self._wait_until(lambda: origin not in read_pending_bells(self.sock))
        self.assertEqual(self.tmux("show-options", "-sqv", "@direct-old-pane").stdout.strip(), picker)
        self._ring(origin)
        release.touch()
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertEqual(status.read_text(), "0")
        self._wait_until(lambda: self._client_pane(tty) == target and target not in read_pending_bells(self.sock))
        self.assertEqual(read_pending_bells(self.sock), {origin})

    def test_direct_picker_validation_failure_closes_atomically_and_keeps_exit_one(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Vanished direct target")
        self._ring(origin)
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "Vanished direct target")
        self._wait_capture(picker, "/ Vanished direct target")
        self.tmux("kill-pane", "-t", target)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertEqual(status.read_text(), "1")
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {origin})
        self._wait_until(lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript)

    def test_sole_window_direct_picker_failure_keeps_origin_bell_and_clears_metadata(self):
        self._assert_sole_window_direct_picker(success=False)

    def test_sole_window_direct_picker_success_acks_only_target_and_clears_metadata(self):
        self._assert_sole_window_direct_picker(success=True)

    def _assert_sole_window_direct_picker(self, *, success):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Sole window target")
        for pane in (origin, target):
            self._ring(pane)
        picker, status = self._start_direct_picker(tty, origin, session, window, sole_window=True)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "Sole window target")
        self._wait_capture(picker, "/ Sole window target")
        self.tmux("set-hook", "-g", "session-window-changed[zz-observed]", "set-option -s @sole-window-closed 1")
        if not success:
            self.tmux("kill-pane", "-t", target)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@sole-window-closed").stdout.strip() == "1")
        self.assertEqual(status.read_text(), "0" if success else "1")
        if success:
            self._wait_until(lambda: self._client_pane(tty) == target and target not in read_pending_bells(self.sock))
        self.assertEqual(read_pending_bells(self.sock) & self._pane_ids(), {origin})
        self._assert_close_finished()

    def test_sole_modal_after_origin_death_keeps_fallback_and_target_bells(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        fallback, target = [self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip() for _ in range(2)]
        for pane in (fallback, target):
            self._ring(pane)
        picker = self.tmux("new-pane", "-O", "-K", "-C", "-x", "80", "-y", "20", "-X", "0", "-Y", "0", "-P", "-F", "#{pane_id}", "-t", origin, "--", "sleep", "600").stdout.strip()
        self.tmux("kill-pane", "-t", origin)
        self.tmux("set-hook", "-g", "session-window-changed[zz-observed]", "set-option -s @sole-window-closed 1")
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.%999999"), 1)
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@sole-window-closed").stdout.strip() == "1")
        self.assertEqual(read_pending_bells(self.sock), {fallback, target})
        self._assert_close_finished()

    def test_sole_linked_window_removal_keeps_both_sessions_fallback_bells(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        fallback = self.tmux("new-session", "-d", "-s", "beta", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        visitor = self._attach_client("beta")
        picker = self.tmux("new-window", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        source = self.tmux("display-message", "-p", "-t", picker, "#{window_id}").stdout.strip()
        self.tmux("link-window", "-s", source, "-t", "beta:")
        self.tmux("switch-client", "-c", visitor, "-t", "beta:" + source)
        for pane in (origin, fallback):
            self._ring(pane)
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.%999999"), 1)
        self._wait_until(lambda: picker not in self._pane_ids())
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {origin, fallback})

    def test_last_window_session_removal_keeps_automatic_session_visit_bells(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        for pane in (origin, target):
            self._ring(pane)
        self.tmux("set-option", "-g", "detach-on-destroy", "off")
        picker = self.tmux("new-session", "-d", "-s", "beta", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        self.tmux("switch-client", "-c", tty, "-t", "beta")
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.%999999"), 1)
        self._wait_until(lambda: self._client_pane(tty) in {origin, target})
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {origin, target})

    def _assert_close_finished(self):
        self._wait_until(lambda: self.tmux("show-options", "-sqv", CLOSING_OPTION).stdout == "")

    def test_direct_picker_cancel_acks_the_returned_pane(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        self._ring(origin)
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids() and origin not in read_pending_bells(self.sock))
        self.assertEqual(status.read_text(), "0")

    def test_direct_picker_without_install_adds_only_the_close_executor(self):
        tty, origin, session, window = self._start_client()
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertEqual(status.read_text(), "0")
        self.assertEqual(self._client_pane(tty), origin)
        self.assertNotIn("tmux-goto.py", self.tmux("list-keys", "-T", "prefix").stdout)
        self.assertEqual(self.tmux("show-hooks", "-g", "pane-bell").stdout, "pane-bell\n")
        records = self.tmux("show-options", "-s", "-F", "#{option_name}").stdout.splitlines()
        self.assertEqual(set(name for name in records if name.startswith("@goto-runtime-")), {
            "@goto-runtime-hook-g-after-set-hook",
            BEGIN_OWNER_OPTION, END_OWNER_OPTION,
        })

    def test_delayed_prior_visits_and_bel_are_processed_before_close(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        visitor = self._attach_client("alpha")
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        ready, release = (Path(self.tmp.name) / name for name in ("prior-ready", "prior-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_old_pane}," + picker + "}' "
        body += shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "window-pane-changed[00-block]", body)
        self.tmux("set-hook", "-g", "window-pane-changed[zz-trace]", 'set-option -saF @prior-trace "|#{hook_old_pane}>#{hook_pane}"')
        self.tmux("select-pane", "-t", origin)
        self._wait_until(ready.exists)
        self.tmux("select-pane", "-t", picker)
        # The printed marker contains no BEL text in the typed command, so
        # capture proves the pane output, including BEL, was processed.
        self.tmux("send-keys", "-t", origin, "printf '\\007\\102\\105\\114\\055\\102\\105\\106\\117\\122\\105\\055\\103\\114\\117\\123\\105\\012'", "Enter")
        self._wait_capture(origin, "BEL-BEFORE-CLOSE")
        self.tmux("detach-client", "-t", tty)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertEqual(status.read_text(), "0")
        self.assertEqual(self._client_pane(visitor), origin)
        release.touch()
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@prior-trace").stdout.count(picker + ">" + origin) == 2)
        self.assertEqual(read_pending_bells(self.sock), {origin})
        other = self.tmux("split-window", "-d", "-t", origin, "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("select-pane", "-t", other)
        self.tmux("select-pane", "-t", origin)
        self._wait_until(lambda: origin not in read_pending_bells(self.sock))
        self._ring(origin)
        self.tmux("select-pane", "-t", other)
        self.assertIn(origin, read_pending_bells(self.sock))
        self.tmux("select-pane", "-t", origin)
        self._wait_until(lambda: not read_pending_bells(self.sock))

    def test_reload_preserves_close_events_already_queued_before_removal(self):
        self._assert_global_close_lifecycle(uninstall=False)

    def test_uninstall_disables_close_and_visit_handlers_already_queued_before_removal(self):
        self._assert_global_close_lifecycle(uninstall=True)

    def test_uninstall_during_close_keeps_old_captured_visits_disabled(self):
        self._assert_lifecycle_during_close("uninstall")

    def test_reload_during_close_preserves_the_event_range(self):
        self._assert_lifecycle_during_close("reload")

    def _assert_lifecycle_during_close(self, action):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        self._ring(origin)
        picker = self.tmux("new-window", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        ready, release = (Path(self.tmp.name) / name for name in ("reinstall-ready", "reinstall-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        self.tmux("set-hook", "-g", "session-window-changed[00-hold]", "run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "session-window-changed[zz-done]", "set-option -s @reinstall-visit-done 1")
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.%999999"), 1)
        self._wait_until(ready.exists)
        self.assertEqual(self.tmux("show-options", "-sqv", CLOSING_OPTION).stdout.strip(), picker)
        env = self.env.copy()
        env["TMUX"] = f"{self.sock},{self.tmux('display-message', '-p', '#{pid}').stdout.strip()},0"
        if action != "reload":
            result = subprocess.run([str(ROOT / "goto.tmux"), "uninstall"], capture_output=True, text=True, env=env)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        if action != "uninstall":
            self._install_hooks()
        release.touch()
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@reinstall-visit-done").stdout.strip() == "1")
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {origin})

    def test_normal_visits_queued_during_close_run_after_end_and_new_bell_survives(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        visitor = self._attach_client("alpha")
        picker = self.tmux("new-window", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sleep", "600").stdout.strip()
        source = self.tmux("display-message", "-p", "-t", picker, "#{window_id}").stdout.strip()
        self._ring(origin)
        ready, release = (Path(self.tmp.name) / name for name in ("visit-ready", "visit-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_old_window}," + source + "}' " + shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "session-window-changed[00-hold]", body)
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.%999999"), 1)
        self._wait_until(ready.exists)
        self.assertEqual(self.tmux("show-options", "-sqv", CLOSING_OPTION).stdout.strip(), picker)
        self.tmux("switch-client", "-c", visitor, "-t", target)
        self.tmux("switch-client", "-c", visitor, "-t", origin)
        self.assertIn(origin, read_pending_bells(self.sock))
        release.touch()
        self._wait_until(lambda: origin not in read_pending_bells(self.sock))
        self._assert_close_finished()
        self._ring(origin)
        self.assertIn(origin, read_pending_bells(self.sock))

    def _assert_global_close_lifecycle(self, *, uninstall):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        self._attach_client("alpha")
        self._ring(origin)
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        ready, release = (Path(self.tmp.name) / name for name in ("arm-ready", "arm-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        self.tmux("set-hook", "-g", "@test-hold-global", "run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "window-pane-changed[zz-done]", "if-shell -F '#{==:#{hook_old_pane}," + picker + "}' 'set-option -s @arm-removal-done 1'")
        self.tmux("set-hook", "-E", "-t", origin, "@test-hold-global")
        self._wait_until(ready.exists)
        self.tmux("detach-client", "-t", tty)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        env = self.env.copy()
        env["TMUX"] = f"{self.sock},{pid},0"
        result = subprocess.run([str(ROOT / "goto.tmux"), *(["uninstall"] if uninstall else [])], capture_output=True, text=True, env=env)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        release.touch()
        self._wait_until(lambda: self.tmux("show-options", "-sqv", "@arm-removal-done").stdout.strip() == "1")
        self.assertEqual(read_pending_bells(self.sock), {origin})
        self._assert_close_finished()
        if uninstall:
            self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)

    def test_close_executor_skips_blocking_after_set_option_and_keeps_removal_hooks(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        self._ring(origin)
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        ready, release = (Path(self.tmp.name) / name for name in ("option-ready", "option-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_argument_0}," + CLOSING_OPTION + "}' "
        body += shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "after-set-option[user]", body)
        self.tmux("set-hook", "-g", "window-pane-changed[zz-observe]", 'set-option -sF @direct-old-pane "#{hook_old_pane}"')
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertFalse(ready.exists())
        self.assertEqual(status.read_text(), "0")
        self.assertEqual(self.tmux("show-options", "-sqv", "@direct-old-pane").stdout.strip(), picker)
        self._wait_until(lambda: origin not in read_pending_bells(self.sock))

    def test_delayed_close_executor_does_not_close_a_fallback_for_a_removed_picker(self):
        self._assert_delayed_close_executor(uninstall=False)

    def test_uninstall_during_a_delayed_close_does_not_recreate_runtime_records(self):
        self._assert_delayed_close_executor(uninstall=True)

    def _assert_delayed_close_executor(self, *, uninstall):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Delayed direct target")
        picker, status = self._start_direct_picker(tty, origin, session, window)
        self._wait_capture(picker, "j/k: row")
        ready, release = (Path(self.tmp.name) / name for name in ("executor-ready", "executor-release"))
        self.addCleanup(release.touch)
        script = f"touch {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_argument_0}," + CLOSE_REQUEST + "}' "
        body += shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-g", "after-set-hook[00-delay]", body)
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "Delayed direct target")
        self._wait_capture(picker, "/ Delayed direct target")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(ready.exists)
        if uninstall:
            pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
            env = self.env.copy()
            env["TMUX"] = f"{self.sock},{pid},0"
            result = subprocess.run([str(ROOT / "goto.tmux"), "uninstall"], capture_output=True, text=True, env=env)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
        else:
            self.tmux("kill-pane", "-t", picker)
        release.touch()
        self._wait_until(lambda: status.exists() and picker not in self._pane_ids())
        self.assertEqual(status.read_text(), "0")
        self.assertIn(origin, self._pane_ids())
        self.assertEqual(self._client_pane(tty), target)
        if uninstall:
            self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)

    def test_direct_handoff_rechecks_server_at_atomic_close_after_crash(self):
        self._assert_direct_handoff_restarts("close")

    def test_direct_handoff_rechecks_server_after_close_before_switch(self):
        self._assert_direct_handoff_restarts("switch-client")

    def test_failed_handoff_does_not_restore_zoom_on_the_unreached_window(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("split-window", "-d", "-t", origin, "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("resize-pane", "-Z", "-t", origin)
        picker = self.tmux("new-pane", "-O", "-K", "-C", "-x", "80", "-y", "20", "-X", "0", "-Y", "0",
                           "-P", "-F", "#{pane_id}", "-t", origin, "--", "sleep", "30").stdout.strip()
        unzoom = "if-shell -F -t " + origin + " '#{window_zoomed_flag}' " + shlex.quote("resize-pane -Z -t " + origin)
        body = "if-shell -F '#{==:#{hook_old_pane}," + picker + "}' "
        body += shlex.quote(unzoom + " ; detach-client -t " + tty)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)
        queue_picker_handoff(self.sock, picker, tty, f"{session}:{window}.{target}")
        self._wait_until(lambda: tty not in self._client_ttys() and picker not in self._pane_ids())
        self.assertEqual(self.tmux("display-message", "-p", "-t", origin, "#{window_zoomed_flag}").stdout.strip(), "0")

    def test_zoom_restore_does_not_follow_a_target_that_dies_after_switch(self):
        tty, origin, session, _window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        fallback = self.tmux("split-window", "-d", "-t", target, "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        target_window = self.tmux("display-message", "-p", "-t", target, "#{window_id}").stdout.strip()
        self.tmux("resize-pane", "-Z", "-t", target)
        picker = self.tmux("new-pane", "-O", "-K", "-C", "-x", "80", "-y", "20", "-X", "0", "-Y", "0",
                           "-P", "-F", "#{pane_id}", "-t", origin, "--", "sleep", "30").stdout.strip()
        body = "if-shell -F '#{==:#{hook_pane}," + target + "}' " + shlex.quote("kill-pane -t " + target)
        self.tmux("set-hook", "-g", "client-session-changed[zz-kill]", body)
        queue_picker_handoff(self.sock, picker, tty, f"{session}:{target_window}.{target}")
        self._wait_until(lambda: target not in self._pane_ids() and self._client_pane(tty) == fallback)
        self.assertEqual(self.tmux("display-message", "-p", "-t", fallback, "#{window_zoomed_flag}").stdout.strip(), "0")

    def _assert_direct_handoff_restarts(self, pause):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self.tmux("set-option", "-p", "-t", target, "@pane_name", "Restart direct target")
        wrapper, ready, release = self._close_barrier(pause)
        picker, status = self._start_direct_picker(tty, origin, session, window, wrapper)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "Restart direct target")
        self._wait_capture(picker, "/ Restart direct target")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(ready.exists)
        old_pid = int(self.tmux("display-message", "-p", "#{pid}").stdout.strip())
        os.kill(old_pid, signal.SIGKILL)

        def exited():
            state = subprocess.run(["ps", "-p", str(old_pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
            return not state or state.startswith("Z")

        self._wait_until(exited)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.assertNotEqual(int(self.tmux("display-message", "-p", "#{pid}").stdout.strip()), old_pid)
        for _ in range(int(picker[1:])):
            self.tmux("split-window", "-d", "-t", "alpha:0", "--", "sleep", "600")
        new_tty, _pane, _session, _window = self._reattach()
        self.assertEqual(new_tty, tty, "the replacement client must reuse the old tty")
        self.tmux("set-option", "-s", "@restart-picker-state", "replacement-kept")
        snapshots = (("show-options", "-s"), ("list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}"),
                     ("list-clients", "-F", "#{client_tty} #{pane_id}"))
        before = [self.tmux(*args).stdout for args in snapshots]
        release.touch()
        self._wait_until(status.exists)
        self.assertEqual(status.read_text(), "1" if pause == "close" else "0")
        self.assertEqual([self.tmux(*args).stdout for args in snapshots], before)

    def _close_barrier(self, pause="close"):
        from test_install import REAL_TMUX

        directory = Path(self.tmp.name) / "close-bin"
        directory.mkdir()
        ready, release = (Path(self.tmp.name) / name for name in ("close-ready", "close-release"))
        self.addCleanup(release.touch)
        wrapper = directory / "tmux"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os,pathlib,sys,time\n"
            f"assert sys.argv[1:3] == ['-S', {self.sock!r}]\n"
            f"if any(('\\\"set-hook\\\" \\\"-R\\\"' in arg) if {pause!r} == 'close' else {pause!r} in arg for arg in sys.argv[3:]):\n"
            f"    pathlib.Path({str(ready)!r}).touch()\n"
            f"    while not pathlib.Path({str(release)!r}).exists(): time.sleep(0.01)\n"
            f"os.execv({REAL_TMUX!r}, [{REAL_TMUX!r}, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o755)
        return directory, ready, release

    def _start_direct_picker(self, tty, origin, session, window, wrapper=None, *, sole_window=False):
        supervisor, status = (Path(self.tmp.name) / name for name in ("direct-supervisor.py", "direct-status"))
        argv = [sys.executable, "-B", str(SCRIPT), "--socket", self.sock, "--client", tty,
                "--session", session, "--window", window, "--pane", origin]
        supervisor.write_text(
            "import os,pathlib,signal,subprocess\n"
            "signal.signal(signal.SIGHUP,signal.SIG_IGN)\n"
            "def reset_hup(): signal.signal(signal.SIGHUP,signal.SIG_DFL)\n"
            f"child=subprocess.Popen({argv!r}, preexec_fn=reset_hup)\n"
            f"pathlib.Path({str(status)!r}).write_text(str(child.wait()))\n"
        )
        command = [sys.executable, "-B", str(supervisor)]
        if wrapper:
            command = ["env", "PATH=" + str(wrapper) + os.pathsep + self.env["PATH"], *command]
        create = ["new-window", "-t", "alpha:"] if sole_window else ["split-window", "-t", origin, "-l", "20"]
        picker = self.tmux(*create, "-P", "-F", "#{pane_id}", "--", *command).stdout.strip()
        pid = int(self.tmux("display-message", "-p", "-t", picker, "#{pane_pid}").stdout.strip())

        def stop_supervisor():
            args = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if str(supervisor) in args and os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)

        self.addCleanup(stop_supervisor)
        return picker, status

    def _assert_origin_handoff(self, *, origin_dies, switch_fails):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        fallback = self.tmux("split-window", "-d", "-t", origin, "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        target = self.tmux("new-window", "-d", "-t", "alpha:", "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        target_window = self.tmux("display-message", "-p", "-t", target, "#{window_id}").stdout.strip()
        for pane in (origin, fallback, target):
            self._ring(pane)
        picker = self.tmux(
            "new-pane", "-O", "-K", "-C", "-x", "80", "-y", "20", "-X", "0", "-Y", "0",
            "-P", "-F", "#{pane_id}", "-t", origin, "--", "sleep", "30",
        ).stdout.strip()
        if origin_dies:
            self.tmux("kill-pane", "-t", origin)
            self.assertEqual(self._client_pane(tty), picker)
        # A second attached client makes an accidental fallback ack observable
        # even after the caller disconnects and switch-client fails.
        visitor = self._attach_client("alpha")
        if switch_fails:
            self._install_disconnect_hook(tty)
            self._install_hooks()
        queue_picker_handoff(self.sock, picker, tty, f"{session}:{target_window}.{target}")
        self._wait_until(lambda: picker not in self._pane_ids())
        if switch_fails:
            self._wait_until(lambda: tty not in self._client_ttys())
        else:
            self._wait_until(lambda: self._client_pane(tty) == target)
        expected = {fallback, target} if origin_dies else {origin, fallback, target}
        if not switch_fails:
            expected.remove(target)
        self.assertEqual(read_pending_bells(self.sock) & {fallback, target}, expected & {fallback, target})
        self._assert_close_finished()
        # The ordinary orphan pass owns cleanup of a pane killed without an
        # exit notification; return-event handling does not infer pane death.
        self._install_hooks()
        if origin_dies:
            expected.discard(origin)
        self.assertEqual(read_pending_bells(self.sock), expected)
        self._remove_hook("window-pane-changed[00-fail]")
        self.tmux("switch-client", "-c", visitor, "-t", target)
        self._wait_until(lambda: target not in read_pending_bells(self.sock))
        self.assertIn(fallback, read_pending_bells(self.sock))
        self._ring(target)
        self.tmux("switch-client", "-c", visitor, "-t", fallback)
        self._wait_until(lambda: fallback not in read_pending_bells(self.sock))
        self.assertIn(target, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", visitor, "-t", target)
        self._wait_until(lambda: target not in read_pending_bells(self.sock))

    def test_failed_handoff_keeps_bells_while_another_client_succeeds(self):
        self._assert_overlapping_handoffs(("alpha", "beta"), failed="alpha")

    def test_failed_handoff_keeps_bells_in_reverse_submission_order(self):
        self._assert_overlapping_handoffs(("beta", "alpha"), failed="beta")

    def _overlapping_fixture(self):
        tty, origin, session, window = self._start_client()
        self._install_hooks()
        clients = {"alpha": (tty, origin, session, window)}
        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        tty_b = self._attach_client("beta")
        clients["beta"] = (tty_b, *self.tmux(
            "display-message", "-p", "-c", tty_b, "#{pane_id} #{session_id} #{window_id}",
        ).stdout.split())
        contexts = {}
        for name, (tty, origin, session, window) in clients.items():
            target = self.tmux(
                "split-window", "-d", "-t", origin, "-P", "-F", "#{pane_id}", "--", "sh",
            ).stdout.strip()
            for pane in (origin, target):
                self._ring(pane)
            picker = self.tmux(
                "new-pane", "-O", "-K", "-C", "-x", "80", "-y", "20", "-X", "0", "-Y", "0",
                "-P", "-F", "#{pane_id}", "-t", origin, "--", "sleep", "30",
            ).stdout.strip()
            contexts[name] = Handoff(tty, origin, session, window, target, picker)
        return contexts

    def _submit_handoff(self, c):
        return queue_picker_handoff(self.sock, c.picker, c.client, f"{c.session}:{c.window}.{c.target}")

    def _assert_overlapping_handoffs(self, order, failed):
        contexts = self._overlapping_fixture()
        c = contexts[failed]
        body = "if-shell -F '#{==:#{hook_old_pane}," + c.picker + "}' "
        body += shlex.quote("detach-client -t " + shlex.quote(c.client))
        self.tmux("set-hook", "-w", "-t", c.window, "window-pane-changed[00-fail]", body)
        self._install_hooks()
        pending = {pane for c in contexts.values() for pane in (c.origin, c.target)}
        self.assertEqual(read_pending_bells(self.sock), pending)
        actual, expected = [], []
        for name in order:
            c = contexts[name]
            self._submit_handoff(c)
            self._wait_until(lambda: c.picker not in self._pane_ids())
            if name == failed:
                self._wait_until(lambda: c.client not in self._client_ttys())
            else:
                self._wait_until(lambda: self._client_pane(c.client) == c.target)
                pending.remove(c.target)
            self._assert_close_finished()
            self._wait_until(lambda: read_pending_bells(self.sock) == pending)
            actual.append(read_pending_bells(self.sock))
            expected.append(set(pending))
        self.assertEqual(actual, expected)
        c = contexts[failed]
        visitor = contexts[next(name for name in contexts if name != failed)].client
        self.tmux("set-hook", "-uw", "-t", c.window, "window-pane-changed[00-fail]")
        self.tmux("switch-client", "-c", visitor, "-t", c.target)
        self._wait_until(lambda: c.target not in read_pending_bells(self.sock))
        self.assertIn(c.origin, read_pending_bells(self.sock))
        self._ring(c.target)
        self.tmux("switch-client", "-c", visitor, "-t", c.origin)
        self._wait_until(lambda: c.origin not in read_pending_bells(self.sock))
        self.assertIn(c.target, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", visitor, "-t", c.target)
        self._wait_until(lambda: c.target not in read_pending_bells(self.sock))

    def test_delayed_close_preserves_both_origins(self):
        contexts = self._overlapping_fixture()
        a, b = contexts["alpha"], contexts["beta"]
        ready = Path(self.tmp.name) / "return-ready"
        release = Path(self.tmp.name) / "return-release"
        self.addCleanup(release.touch)
        script = f"printf ready > {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_old_pane}," + a.picker + "}' "
        body += shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-w", "-t", a.window, "window-pane-changed[00-delay]", body)
        self._install_hooks()
        self._submit_handoff(a)
        self._wait_until(ready.exists)
        self._submit_handoff(b)
        self._wait_until(lambda: b.picker not in self._pane_ids() and self._client_pane(b.client) == b.target)
        # A's synchronous handler delays the shared hook queue, including B.
        self.assertTrue({a.origin, b.origin}.issubset(read_pending_bells(self.sock)))
        release.touch()
        self._wait_until(lambda: read_pending_bells(self.sock) == {a.origin, b.origin})
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {a.origin, b.origin})
        self.tmux("switch-client", "-c", b.client, "-t", a.origin)
        self._wait_until(lambda: a.origin not in read_pending_bells(self.sock))
        self._ring(a.origin)
        self.tmux("switch-client", "-c", b.client, "-t", a.target)
        self.assertIn(a.origin, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", b.client, "-t", a.origin)
        self._wait_until(lambda: read_pending_bells(self.sock) == {b.origin})

    def test_dead_origin_delayed_close_preserves_fallback_and_concurrent_bells(self):
        contexts = self._overlapping_fixture()
        a, b = contexts["alpha"], contexts["beta"]
        fallback = self.tmux("split-window", "-d", "-t", a.origin, "-P", "-F", "#{pane_id}", "--", "sh").stdout.strip()
        self._ring(fallback)
        self.tmux("kill-pane", "-t", a.origin)
        ready, release = (Path(self.tmp.name) / name for name in ("fallback-ready", "fallback-release"))
        self.addCleanup(release.touch)
        script = f"printf ready > {shlex.quote(str(ready))}; while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.01; done"
        body = "if-shell -F '#{==:#{hook_old_pane}," + a.picker + "}' "
        body += shlex.quote("run-shell " + shlex.quote(script))
        self.tmux("set-hook", "-w", "-t", a.window, "window-pane-changed[00-delay]", body)
        self._install_hooks()
        self._submit_handoff(a)
        self._wait_until(ready.exists)
        self._submit_handoff(b)
        self._wait_until(lambda: b.picker not in self._pane_ids() and self._client_pane(b.client) == b.target)
        self.assertIn(fallback, read_pending_bells(self.sock))
        release.touch()
        self._wait_until(lambda: read_pending_bells(self.sock) == {fallback, b.origin})
        self._assert_close_finished()
        self.assertEqual(read_pending_bells(self.sock), {fallback, b.origin})
        self.tmux("switch-client", "-c", b.client, "-t", fallback)
        self._wait_until(lambda: fallback not in read_pending_bells(self.sock))
        self._ring(fallback)
        self.tmux("switch-client", "-c", b.client, "-t", a.target)
        self.assertIn(fallback, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", b.client, "-t", fallback)
        self._wait_until(lambda: read_pending_bells(self.sock) == {b.origin})

    def _install_open_barrier(self):
        from test_install import copy_plugin

        base = Path(self.tmp.name)
        plugin, ready, release = (base / name for name in ("plugin", "open-ready", "open-release"))
        copy_plugin(plugin)
        self.addCleanup(release.touch)
        entry = plugin / "tmux-goto.py"
        barrier = (
            "import pathlib, time\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'open':\n"
            f"    pathlib.Path({str(ready)!r}).write_text(str(os.getpid()))\n"
            f"    while not pathlib.Path({str(release)!r}).exists(): time.sleep(0.01)\n"
        )
        entry.write_text(entry.read_text().replace("from tmux_goto.cli import main", "from tmux_goto.cli import main\n" + barrier))
        env = self.env.copy()
        env["TMUX"] = f"{self.sock},{self.tmux('display-message', '-p', '#{pid}').stdout.strip()},0"
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        installed = subprocess.run([str(plugin / "goto.tmux")], capture_output=True, text=True, env=env)
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        return ready, release

    def test_prefix_open_keeps_its_caller_when_another_client_becomes_recent(self):
        tty_a, pane_a, _session, _window = self._start_client()
        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        tty_b = self._attach_client("beta")
        pane_b = self._client_pane(tty_b)
        ready, release = self._install_open_barrier()

        for caller, pane, master, other, other_pane, other_master in (
            (tty_a, pane_a, self.master, tty_b, pane_b, self.extra_masters[0]),
            (tty_b, pane_b, self.extra_masters[0], tty_a, pane_a, self.master),
        ):
            self._ring(pane)
            self._ring(other_pane)
            os.write(master, b"\x02\t")
            self._wait_until(ready.exists)
            os.write(other_master, b" ")
            self._wait_until(lambda: self.tmux("display-message", "-p", "#{client_tty}").stdout.strip() == other)
            release.touch()
            self._wait_until(lambda: self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}").stdout.count(" 1\n") == 1)
            modal = next(line.split()[0] for line in self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}").stdout.splitlines() if line.endswith(" 1"))
            self.assertEqual(self.tmux("display-message", "-p", "-t", modal, "#{window_id}").stdout.strip(), self.tmux("display-message", "-p", "-t", pane, "#{window_id}").stdout.strip())
            self._wait_capture(modal, "j/k: row")
            self.assertEqual(self._client_pane(caller), modal)
            self.assertEqual(self._client_pane(other), other_pane)
            self.tmux("send-keys", "-t", modal, "q")
            self._wait_until(lambda: modal not in self._pane_ids() and pane not in read_pending_bells(self.sock))
            self.assertEqual(self._client_pane(caller), pane)
            self.assertIn(other_pane, read_pending_bells(self.sock))
            ready.unlink()
            release.unlink()

    def test_old_open_job_cannot_create_a_modal_after_server_crash(self):
        self._start_client()
        ready, release = self._install_open_barrier()
        old_pid = int(self.tmux("display-message", "-p", "#{pid}").stdout.strip())
        os.write(self.master, b"\x02\t")
        self._wait_until(lambda: ready.exists() and ready.stat().st_size > 0)
        worker_pid = int(ready.read_text())

        def stop_worker():
            try:
                os.kill(worker_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.addCleanup(stop_worker)
        self.assertEqual(int(self.tmux("display-message", "-p", "#{pid}").stdout.strip()), old_pid)
        os.kill(old_pid, signal.SIGKILL)

        def exited(pid):
            state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
            return not state or state.startswith("Z")

        self._wait_until(lambda: exited(old_pid))
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "alpha", "--", "sleep", "600")
        self.assertNotEqual(int(self.tmux("display-message", "-p", "#{pid}").stdout.strip()), old_pid)
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{session_id} #{window_id} #{pane_id}").stdout, "$0 @0 %0\n")
        release.touch()
        self._wait_until(lambda: exited(worker_pid))
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}").stdout, "%0 0\n")
        self.assertNotIn("@goto-runtime-", self.tmux("show-options", "-s").stdout)
        self.assertFalse(read_pending_bells(self.sock))

    def test_real_bells_mark_repeat_and_share_a_linked_pane(self):
        tty, caller, _session, _window = self._start_client()
        self._install_hooks()
        native = self._native_bell_settings()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._ring(caller)
        self._ring(other)
        pending = read_pending_bells(self.sock)
        self.assertEqual(pending, {caller, other})
        self.assertEqual(self._bell_value(caller), "1")
        self.assertNotIn("@goto-bell-", self.tmux("show-options", "-p", "-t", caller).stdout)
        self.assertNotIn("@goto-bell-", self.tmux("show-options", "-w", "-t", caller).stdout)

        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.split()
        self.assertGreaterEqual(listed.count(caller), 2)
        self.assertEqual(read_pending_bells(self.sock), {caller, other})

        # new-session leaves the detached session newer than alpha, so the
        # pane hook would treat the next select as detached. A key on the
        # attached client makes alpha current again without changing panes.
        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("select-pane", "-t", other)
        self._wait_until(lambda: read_pending_bells(self.sock) == {caller})
        self.assertEqual(self.tmux("show-options", "-gv", "focus-events").stdout.strip(), "off")
        self.assertEqual(self.tmux("show-options", "-gv", "monitor-bell").stdout.strip(), "off")
        self.assertEqual(self._native_bell_settings(), native)

        self.tmux("new-session", "-d", "-s", "gamma", "--", "sh")
        self.tmux("split-window", "-d", "-t", "gamma:0", "--", "sh")
        detached = self.tmux("list-panes", "-s", "-t", "gamma", "-F", "#{pane_id}").stdout.split()
        for pane_id in detached:
            self._ring(pane_id)
        self.tmux("select-pane", "-t", detached[1])
        self._wait_until(lambda: set(detached).issubset(read_pending_bells(self.sock)))

        self._ring(other)
        self.tmux("select-window", "-t", "alpha:0")
        current = self.tmux("display-message", "-p", "-c", tty, "#{pane_id}").stdout.strip()
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sh")
        created = self.tmux("display-message", "-p", "-t", "alpha:1", "#{pane_id}").stdout.strip()
        self._ring(created)
        self.tmux("select-window", "-t", "alpha:1")
        self._wait_until(lambda: created not in read_pending_bells(self.sock))
        self.assertIn(current, read_pending_bells(self.sock))

        self.tmux("respawn-pane", "-k", "-t", other, "sh", "-c", "exit 0")
        self._wait_until(lambda: other not in self._pane_ids())
        self.assertNotIn(other, read_pending_bells(self.sock))

    def test_detached_link_does_not_ack_until_an_attached_visit(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        self.tmux("link-window", "-s", "alpha:0", "-t", "beta:1")
        self._ring(caller)
        self._ring(other)

        # The attached client is showing this window. The select targets the
        # detached session that links it.
        self.tmux("select-pane", "-t", f"beta:1.{other}")
        self.assertEqual(self._client_pane(tty), other)
        self.assertEqual(read_pending_bells(self.sock), {caller, other})

        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self._ring(caller)
        self.tmux("switch-client", "-c", tty, "-t", other)
        self._wait_until(lambda: other not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

        self._ring(other)
        self.tmux("select-pane", "-t", caller)
        self._ring(caller)
        picker = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-x",
            "80",
            "-y",
            "20",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            caller,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        self.assertEqual(queue_picker_handoff(self.sock, picker, tty, "%999999"), 1)
        self._assert_close_finished()
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        os.write(self.master, b" ")
        time.sleep(0.2)
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_visits_ack_the_displayed_pane_and_picker_dismissal(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "mouse", "on")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)

        self.tmux("new-session", "-d", "-s", "beta", "--", "sh")
        other_tty = self._attach_client("beta")
        second = self._client_pane(other_tty)
        self._ring(second)
        self.tmux("switch-client", "-c", tty, "-t", second)
        self._wait_until(lambda: second not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.tmux("switch-client", "-c", tty, "-t", "alpha")

        self.tmux("detach-client", "-t", tty)
        self._ring(target)
        self.assertIn(target, read_pending_bells(self.sock))
        tty, _pane, session_id, window_id = self._reattach()
        landed = self._client_pane(tty)
        self._wait_until(lambda: landed not in read_pending_bells(self.sock))

        self._ring(caller)
        self._ring(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, self._location_line(target))
        self.tmux("send-keys", "-t", picker, "/")
        self._send_literal(picker, "a")
        self.assertIn(target, read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.tmux("send-keys", "-t", picker, "Escape")
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "q")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(target, read_pending_bells(self.sock))

        self._ring(caller)
        self._wait_until(
            lambda: b"\x1b[?1000h" in self.transcript
            or b"\x1b[?1002h" in self.transcript
            or b"\x1b[?1003h" in self.transcript
            or b"\x1b[?1006h" in self.transcript
        )
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.assertIn(caller, read_pending_bells(self.sock))
        os.write(self.master, b"\x1b[<0;110;35M\x1b[<0;110;35m")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(target, read_pending_bells(self.sock))

    def test_successful_handoff_acks_only_the_reached_pane(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: self._client_pane(tty) == target and picker not in self._pane_ids())
        self._wait_until(lambda: target not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self._ring(target)
        self.assertIn(target, read_pending_bells(self.sock))

        # The picker opens on the pane that is current, so that pane is both
        # the return event and the window's representative.
        self._ring(caller)
        picker = self._start_modal(target, tty, session_id, window_id, target)
        self._wait_capture(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "k", "k", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and self._client_pane(tty) == target)
        self._wait_until(lambda: target not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

    def test_one_command_acks_only_the_final_pane(self):
        tty, caller, _session_id, _window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._ring(other)
        self.tmux("select-pane", "-t", other, ";", "select-pane", "-t", caller)
        self.assertEqual(self._client_pane(tty), caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_visit_hook_acks_each_successful_handoff_target(self):
        tty, caller, session_id, caller_window = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self.tmux("new-window", "-d", "-t", "alpha:", "--", "sh")
        foreign = self.tmux("display-message", "-p", "-t", "alpha:1", "#{pane_id}").stdout.strip()
        foreign_window = self.tmux("display-message", "-p", "-t", "alpha:1", "#{window_id}").stdout.strip()
        self._ring(caller)
        self._ring(other)
        self._ring(foreign)

        self._queue_sleep_handoff(tty, caller, other, session_id, caller_window)
        self._wait_until(lambda: other not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(foreign, read_pending_bells(self.sock))

        self._ring(other)
        self._queue_sleep_handoff(tty, other, caller, session_id, caller_window)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertIn(foreign, read_pending_bells(self.sock))

        self._ring(caller)
        self._queue_sleep_handoff(tty, caller, foreign, session_id, foreign_window)
        self._wait_until(lambda: foreign not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(other, read_pending_bells(self.sock))

    def test_bell_marked_after_the_visit_hook_survives_handoff(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux(
            "set-hook",
            "-g",
            "client-session-changed[zz-mark]",
            'set-option -s "@goto-bell-#{hook_pane}" 1',
        )
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        other = self._other_pane(caller)
        self._ring(caller)
        self._queue_sleep_handoff(tty, caller, other, session_id, window_id)
        self.assertEqual(self._client_pane(tty), other)
        self.assertIn(other, read_pending_bells(self.sock))
        self.assertEqual(self._bell_value(other), "1")
        self.assertIn(caller, read_pending_bells(self.sock))
        self._remove_hook("client-session-changed[zz-mark]")

    def test_failed_moves_keep_bells_until_a_later_visit(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "display-time", "5000")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)

        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", target, "exit", "Enter")
        self._wait_until(lambda: target not in self._pane_ids())
        self.assertNotIn(target, read_pending_bells(self.sock))
        self.tmux("send-keys", "-t", picker, "j", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript)
        self.assertIn(caller, read_pending_bells(self.sock))
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        replacement = self._other_pane(caller)
        self.tmux("select-pane", "-t", replacement)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))

        self._ring(caller)
        self._ring(replacement)
        self._install_death_hook(replacement)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, replacement_index = self._pane_indexes(caller, replacement)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, f"Location: alpha:0.{replacement_index}")
        message_at = len(self.transcript)
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and replacement not in self._pane_ids())
        self._wait_until(
            lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript[message_at:]
        )
        self.assertNotIn(SWITCH_FAILED_MESSAGE.encode(), self.transcript[message_at:])
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(replacement, read_pending_bells(self.sock))
        self._remove_hook("window-pane-changed[00-fail]")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        alive = self._other_pane(caller)
        self._ring(alive)
        self.tmux("select-pane", "-t", alive)
        self._wait_until(lambda: alive not in read_pending_bells(self.sock))
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))

        other_tty = self._attach_client("alpha")
        self._ring(caller)
        self._ring(alive)
        self._install_disconnect_hook(tty)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        self._wait_capture(picker, "j/k: row")
        self.tmux("send-keys", "-t", picker, "j", "Enter")
        self._wait_until(lambda: picker not in self._pane_ids())
        self._wait_until(lambda: tty not in self._client_ttys())
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertIn(alive, read_pending_bells(self.sock))
        # display-message -c cannot reach a client that has already detached.
        self._remove_hook("window-pane-changed[00-fail]")
        self.tmux("switch-client", "-c", other_tty, "-t", alive)
        self._wait_until(lambda: alive not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))

    def test_close_end_cleans_state_when_the_pane_visit_hook_is_missing(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks(visit=False)
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        # select-pane does not move an attached client onto another window.
        self.tmux("split-window", "-t", caller, "-d", "-v", "--", "sh")
        third = next(
            pane_id
            for pane_id in self.tmux("list-panes", "-t", "alpha:0", "-F", "#{pane_id}").stdout.split()
            if pane_id not in {caller, target}
        )
        self._ring(caller)
        self._ring(target)
        self._ring(third)
        self._install_death_hook(target)
        picker = self._start_modal(caller, tty, session_id, window_id, caller)
        caller_index, target_index = self._pane_indexes(caller, target)
        self._wait_capture(picker, f"Location: alpha:0.{caller_index}")
        self._move_to_location(picker, f"Location: alpha:0.{target_index}")
        self.tmux("send-keys", "-t", picker, "Enter")
        self._wait_until(lambda: picker not in self._pane_ids() and target not in self._pane_ids())
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(target, read_pending_bells(self.sock))
        self._assert_close_finished()
        self._remove_hook("window-pane-changed[00-fail]")

        self._install_hooks()
        self.tmux("select-pane", "-t", third)
        self._wait_until(lambda: third not in read_pending_bells(self.sock))
        self.assertIn(caller, read_pending_bells(self.sock))
        # The picker is already gone, so this select is a real visit. It acks
        # and remains a normal visit after END cleared the close state.
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))
        self._ring(caller)
        self.tmux("select-pane", "-t", third)
        self.tmux("select-pane", "-t", caller)
        self._wait_until(lambda: caller not in read_pending_bells(self.sock))

    def test_queue_reports_a_vanished_target_as_missing(self):
        tty, caller, session_id, window_id = self._start_client()
        self._install_hooks()
        self.tmux("set-option", "-g", "monitor-bell", "off")
        self.tmux("set-option", "-g", "focus-events", "off")
        self.tmux("set-option", "-g", "display-time", "5000")
        self.tmux("split-window", "-t", caller, "-d", "-h", "--", "sh")
        target = self._other_pane(caller)
        self._ring(caller)
        self._ring(target)
        self._install_death_hook(target)
        picker = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-x",
            "80",
            "-y",
            "20",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            caller,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        message_at = len(self.transcript)
        # The picker hands this compound target to switch-client. After the
        # pane dies, display-message -t still exits 0 and names another pane.
        queue_picker_handoff(
            self.sock,
            picker,
            tty,
            f"{session_id}:{window_id}.{target}",
        )
        self._wait_until(lambda: picker not in self._pane_ids() and target not in self._pane_ids())
        self._wait_until(lambda: MISSING_TARGET_MESSAGE.encode() in self.transcript[message_at:])
        self.assertNotIn(SWITCH_FAILED_MESSAGE.encode(), self.transcript[message_at:])
        self.assertIn(caller, read_pending_bells(self.sock))
        self.assertNotIn(target, read_pending_bells(self.sock))
        self._remove_hook("window-pane-changed[00-fail]")

    def _start_client(self):
        self._start_attached_client()
        return self._wait_client()

    def _install_hooks(self, visit=True):
        self.tmux("set-option", "-g", "@goto-bell-sound", "off")
        pid = self.tmux("display-message", "-p", "#{pid}").stdout.strip()
        env = self.env.copy()
        env["TMUX"] = f"{self.sock},{pid},0"
        installed = subprocess.run(
            [str(ROOT / "goto.tmux")], capture_output=True, text=True, env=env,
        )
        self.assertEqual((installed.returncode, installed.stderr), (0, ""))
        if not visit:
            # Delay only visit handling; mark and audio use the real installer.
            for name, _body in state_hooks():
                if name not in {MARK_HOOK_NAME, EXIT_HOOK_NAME}:
                    self.tmux("set-hook", "-gu", name)

    def _install_death_hook(self, pane_id):
        command = "respawn-pane -k -t " + shlex.quote(pane_id) + " sh -c 'exit 0'"
        body = "if-shell -F '" + self._close_event_format() + "' " + shlex.quote(command)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)

    def _install_disconnect_hook(self, tty):
        # kill-client inside a hook does not drop the client on tmux 3.8.
        # detach-client does, and it runs before switch-client in the queue.
        command = "detach-client -t " + shlex.quote(tty)
        body = "if-shell -F '" + self._close_event_format() + "' " + shlex.quote(command)
        self.tmux("set-hook", "-g", "window-pane-changed[00-fail]", body)

    def _close_event_format(self):
        return "#{||:#{O/v:#{?#{==:#{option_name},@goto-runtime-return-#{hook_old_pane}},1,}},#{==:#{hook_old_pane},#{O/v:#{?#{==:#{option_name}," + CLOSING_OPTION + "},#{option_value},}}}}"

    def _remove_hook(self, name):
        self.tmux("set-hook", "-gu", name)

    def _native_bell_settings(self):
        return (
            self.tmux("show-options", "-gv", "bell-action").stdout.strip(),
            self.tmux("show-options", "-gv", "visual-bell").stdout.strip(),
        )

    def _ring(self, pane_id):
        self.tmux("send-keys", "-t", pane_id, "printf '\\a'", "Enter")
        self._wait_until(lambda: pane_id in read_pending_bells(self.sock))

    def _bell_value(self, pane_id):
        result = self.tmux("show-options", "-s", "-v", f"@goto-bell-{pane_id}", check=False)
        return result.stdout.strip()

    def _queue_sleep_handoff(self, tty, origin, target, session_id, window_id):
        picker = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-x",
            "80",
            "-y",
            "20",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            origin,
            "--",
            "sleep",
            "30",
        ).stdout.strip()
        queue_picker_handoff(
            self.sock,
            picker,
            tty,
            f"{session_id}:{window_id}.{target}",
        )
        self._wait_until(
            lambda: picker not in self._pane_ids() and self._client_pane(tty) == target
        )

    def _bell_value(self, pane_id):
        result = self.tmux("show-options", "-s", "-v", f"@goto-bell-{pane_id}", check=False)
        return result.stdout.strip()

    def _start_attached_client(self):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.master = master
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.proc = subprocess.Popen(
            [
                "tmux",
                "-S",
                self.sock,
                "-f",
                "/dev/null",
                "new-session",
                "-s",
                "alpha",
                "-x",
                "120",
                "-y",
                "40",
                "--",
                "sh",
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)

    def _attach_client(self, session):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        proc = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", session],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)
        self.extra_masters.append(master)
        self.extra_procs.append(proc)
        found = {}

        def ready():
            rows = self.tmux("list-clients", "-F", "#{client_tty}\t#{session_name}", check=False)
            for line in rows.stdout.splitlines():
                tty, name = line.split("\t")
                if name == session and tty != self._primary_tty():
                    found["tty"] = tty
                    return True
            return False

        self._wait_until(ready)
        return found["tty"]

    def _primary_tty(self):
        if self.proc is None:
            return ""
        rows = self.tmux("list-clients", "-F", "#{client_tty}\t#{client_pid}", check=False)
        for line in rows.stdout.splitlines():
            tty, pid = line.split("\t")
            if pid == str(self.proc.pid):
                return tty
        return ""

    def _reattach(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=2)
        if self.master is not None:
            os.close(self.master)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        proc = subprocess.Popen(
            ["tmux", "-S", self.sock, "attach", "-t", "alpha"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=self.env,
            start_new_session=True,
        )
        os.close(slave)
        self.master = master
        self.proc = proc
        self.transcript = bytearray()
        return self._wait_client()

    def _start_modal(self, target_pane, tty, session_id, window_id, caller):
        created = self.tmux(
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-x",
            "80",
            "-y",
            "20",
            "-X",
            "0",
            "-Y",
            "0",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            target_pane,
            "--",
            self._picker_command(tty, session_id, window_id, caller),
        )
        pane_id = created.stdout.strip().splitlines()[-1]
        self.assertTrue(pane_id.startswith("%"), created.stdout)
        return pane_id

    def _picker_command(self, tty, session_id, window_id, caller):
        return " ".join(
            [
                "exec",
                sys.executable,
                "-B",
                shlex.quote(str(SCRIPT)),
                "--socket",
                shlex.quote(self.sock),
                "--client",
                shlex.quote(tty),
                "--session",
                shlex.quote(session_id),
                "--window",
                shlex.quote(window_id),
                "--pane",
                shlex.quote(caller),
            ]
        )

    def _wait_client(self):
        found = {}
        pid = str(self.proc.pid)

        def ready():
            result = self.tmux(
                "list-clients",
                "-F",
                "#{client_tty}\t#{pane_id}\t#{session_id}\t#{window_id}\t#{client_pid}",
                check=False,
            )
            for line in result.stdout.splitlines():
                tty, pane_id, session_id, window_id, client_pid = line.split("\t")
                if client_pid == pid:
                    found["row"] = (tty, pane_id, session_id, window_id)
                    return True
            return False

        self._wait_until(ready)
        return found["row"]

    def _other_pane(self, caller):
        listed = self.tmux("list-panes", "-t", "alpha:0", "-F", "#{pane_id}").stdout.split()
        others = [pane_id for pane_id in listed if pane_id != caller]
        self.assertGreaterEqual(len(others), 1)
        return others[-1]

    def _pane_indexes(self, caller, target):
        listed = self.tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_index}").stdout.splitlines()
        indexes = {}
        for line in listed:
            pane_id, index = line.split("\t")
            indexes[pane_id] = int(index)
        return indexes[caller], indexes[target]

    def _location_line(self, pane_id):
        index = self.tmux("display-message", "-p", "-t", pane_id, "#{window_index}.#{pane_index}")
        session = self.tmux("display-message", "-p", "-t", pane_id, "#{session_name}").stdout.strip()
        return f"Location: {session}:{index.stdout.strip()}"

    def _pane_ids(self):
        result = self.tmux("list-panes", "-a", "-F", "#{pane_id}", check=False)
        return set(result.stdout.split())

    def _client_pane(self, tty):
        result = self.tmux("list-clients", "-F", "#{client_tty}\t#{pane_id}", check=False)
        for line in result.stdout.splitlines():
            client, pane = line.split("\t")
            if client == tty:
                return pane
        return ""

    def _client_ttys(self):
        result = self.tmux("list-clients", "-F", "#{client_tty}", check=False)
        return set(result.stdout.split())

    def _move_to_location(self, picker, text):
        for _ in range(8):
            captured = self.tmux("capture-pane", "-p", "-t", picker, check=False).stdout
            if text in captured:
                return
            self.tmux("send-keys", "-t", picker, "j")
        self._wait_capture(picker, text)

    def _wait_capture(self, pane_id, text):
        found = {}

        def ready():
            result = self.tmux("capture-pane", "-p", "-t", pane_id, check=False)
            found["text"] = result.stdout
            return text in result.stdout

        self._wait_until(ready, message=lambda: found.get("text", ""))
        return found["text"]

    def _wait_until(self, predicate, timeout=5, message=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._drain()
            if predicate():
                return
            time.sleep(0.05)
        detail = message() if message else ""
        bells = ""
        try:
            bells = "\n".join(
                line
                for line in self.tmux("show-options", "-s", check=False).stdout.splitlines()
                if line.startswith("@goto")
            )
        except Exception:
            pass
        self.fail(f"timed out waiting for isolated tmux state\n{detail}\n{bells}")

    def _send_literal(self, pane_id, text):
        self.tmux("send-keys", "-t", pane_id, "-l", text)

    def _drain(self):
        for master in [self.master, *self.extra_masters]:
            if master is None:
                continue
            while True:
                try:
                    chunk = os.read(master, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                if master is self.master:
                    self.transcript.extend(chunk)

    def tmux(self, *args, check=True):
        command = ["tmux", "-S", self.sock, *args]
        result = subprocess.run(command, capture_output=True, text=True, env=self.env, check=False)
        if check and result.returncode != 0:
            self.fail(f"{command}\nstdout={result.stdout!r}\nstderr={result.stderr!r}")
        return result

    def _cleanup(self):
        if self.sock:
            subprocess.run(
                ["tmux", "-S", self.sock, "kill-server"],
                capture_output=True,
                env=self.env,
                check=False,
            )
        for proc in [self.proc, *self.extra_procs]:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        for master in [self.master, *self.extra_masters]:
            if master is not None:
                os.close(master)
        self.master = None
        if self.tmp is not None:
            self.tmp.cleanup()
            self.tmp = None
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
