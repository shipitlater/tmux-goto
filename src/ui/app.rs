//! Picker event loop: one snapshot, one visible-row list, and one bell set.
//!
//! Bell ids are not stored on nodes. Search rows and linked windows read the
//! same set. A bell read runs only while no tmux command is in flight. If the
//! 250ms deadline passes during a read, one catch-up follows the state update
//! and any input queued during that read. The terminal keeps the 50ms idle
//! rule; a bell wake does not resolve Esc early.

use std::collections::HashSet;
use std::env;
use std::io;
use std::time::{Duration, Instant};

use crate::bell;
use crate::config::{self, NameSettings};
use crate::tmux::{self, Error as TmuxError};
use crate::tree::{
    build_snapshot, jump_session_next, jump_session_prev, jump_window_next, jump_window_prev,
    NodeKey, NodeKind, RawPaneRecord, Snapshot, VisibleRow,
};
use crate::ui::input::{Event, Key, Mouse};
use crate::ui::render::{self, fit_viewport, list_height, screen_is_usable, Mode, RenderInput};
use crate::ui::terminal::{Poll, Terminal, IDLE_WAIT};

/// How often an idle picker reads `@goto-bell-*` options.
const BELL_INTERVAL: Duration = Duration::from_millis(250);

/// Arguments for `tmux-goto --socket ... --client ... --session ... --window ... --pane ...`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PickerArgs {
    pub socket: String,
    pub client: String,
    pub session: String,
    pub window: String,
    pub pane: String,
}

/// Load the tree and run the picker. Returns the process exit code.
pub fn run(args: PickerArgs) -> i32 {
    let mut app = PickerApp::from_args(args);
    let server_pid = match app.server_pid() {
        Ok(pid) => pid,
        Err(err) => {
            eprintln!("tmux-goto: {err}");
            return 1;
        }
    };
    app.server_pid = server_pid.clone();
    let _guard = tmux::guard_worker_server(&app.socket, &server_pid);
    if let Err(err) = app.fetch() {
        eprintln!("tmux-goto: {err}");
        return 1;
    }
    let mut terminal = Terminal::new();
    app.event_loop(&mut terminal)
}

enum Step {
    Continue,
    Exit(i32),
    Handoff,
}

struct PickerApp {
    socket: String,
    client: String,
    session: String,
    window: String,
    pane: String,
    picker_pane_id: String,
    server_pid: String,
    names: NameSettings,
    snapshot: Snapshot,
    visible_rows: Vec<VisibleRow>,
    pending_bells: HashSet<String>,
    current_index: isize,
    scroll_offset: usize,
    mode: Mode,
    status_message: String,
    columns: i32,
    rows: i32,
    bell_read_at: Instant,
    /// True while the single catch-up read after an overrun is the next read.
    bell_catchup: bool,
}

impl PickerApp {
    fn from_args(args: PickerArgs) -> Self {
        Self {
            socket: args.socket,
            client: args.client,
            session: args.session,
            window: args.window,
            pane: args.pane,
            picker_pane_id: env::var("TMUX_PANE").unwrap_or_default(),
            server_pid: String::new(),
            names: NameSettings {
                window_option: String::new(),
                pane_option: String::new(),
            },
            snapshot: build_snapshot(&[], "", "", ""),
            visible_rows: Vec::new(),
            pending_bells: HashSet::new(),
            current_index: 0,
            scroll_offset: 0,
            mode: Mode::Normal,
            status_message: String::new(),
            columns: 80,
            rows: 24,
            bell_read_at: Instant::now(),
            bell_catchup: false,
        }
    }

    fn server_pid(&self) -> Result<String, TmuxError> {
        if env::var_os("TMUX").is_some() {
            let (socket, pid) = tmux::server_identity_from_environ()?;
            if socket == self.socket {
                return Ok(pid);
            }
        }
        tmux::read_server_pid(&self.socket)
    }

    /// Read name options once, clean orphan bells from that read, and select
    /// the original pane. Later bell reads do not rebuild the snapshot.
    fn fetch(&mut self) -> Result<(), TmuxError> {
        let shown = tmux::run(&self.socket, ["show-options", "-s"])?;
        if !shown.success() {
            return Err(TmuxError::failed(command_detail(
                &shown.stderr,
                "cannot read bell options",
            )));
        }
        let ids = bell::bell_pane_ids(&shown.stdout);
        let refs: Vec<&str> = ids.iter().map(String::as_str).collect();
        bell::cleanup_orphan_bells(&self.socket, Some(&refs))?;
        if !self.picker_pane_id.is_empty() {
            tmux::set_picker_border(&self.socket, &self.picker_pane_id)?;
        }
        self.names = config::load_name_settings(&self.socket)?;
        let records = tmux::load_pane_records(
            &self.socket,
            &self.picker_pane_id,
            &self.session,
            &self.window,
            &self.pane,
            Some(&self.names),
        )?;
        self.load_records(records);
        self.replace_bells(bell::read_pending_bells(&self.socket)?);
        self.bell_read_at = Instant::now();
        self.bell_catchup = false;
        Ok(())
    }

    fn load_records(&mut self, records: Vec<RawPaneRecord>) {
        self.snapshot = build_snapshot(&records, &self.session, &self.window, &self.pane);
        self.visible_rows = self.snapshot.visible_rows();
        self.mode = Mode::Normal;
        self.scroll_offset = 0;
        self.current_index = 0;
        self.select_original();
    }

    fn select_original(&mut self) {
        let key = NodeKey::Pane {
            session_id: self.session.clone(),
            window_id: self.window.clone(),
            pane_id: self.pane.clone(),
        };
        self.current_index = self
            .row_for_key(&key)
            .map(|index| index as isize)
            .unwrap_or(0);
    }

    fn event_loop(&mut self, terminal: &mut Terminal) -> i32 {
        let code = self.run_loop(terminal);
        terminal.restore();
        code
    }

    fn run_loop(&mut self, terminal: &mut Terminal) -> i32 {
        if let Err(err) = terminal.setup() {
            eprintln!("tmux-goto: {err}");
            return 1;
        }
        self.sync_size(terminal);
        self.paint(terminal);
        loop {
            if terminal.take_redraw() {
                self.sync_size(terminal);
                self.paint(terminal);
            }
            if self.bell_due() {
                if let Step::Exit(code) = self.refresh_bells(terminal) {
                    return code;
                }
            }
            let poll = match self.wait_input(terminal) {
                Ok(poll) => poll,
                Err(err) => {
                    eprintln!("tmux-goto: {err}");
                    return 1;
                }
            };
            if poll.redraw || terminal.take_redraw() {
                self.sync_size(terminal);
                self.paint(terminal);
            }
            if poll.quit.is_some() {
                return 0;
            }
            for event in poll.events {
                match self.apply_event(&event, terminal) {
                    Step::Continue => {}
                    Step::Exit(code) => return code,
                    Step::Handoff => return self.handoff(terminal),
                }
            }
        }
    }

    /// Wake for a bell that is due inside the current idle window.
    ///
    /// A pure timeout is not an idle resolution. [`Terminal::poll_input`]
    /// still owns the 50ms clock when the bell is further away than that,
    /// and when stdin or the signal pipe is already ready.
    fn wait_input(&mut self, terminal: &mut Terminal) -> io::Result<Poll> {
        if self.bell_due() {
            return Ok(empty_poll());
        }
        let remaining = self.bell_remaining();
        if remaining >= IDLE_WAIT {
            return terminal.poll_input(&[]);
        }
        let ready = terminal.wait(&[], remaining)?;
        if ready.stdin || ready.signal {
            return terminal.poll_input(&[]);
        }
        Ok(empty_poll())
    }

    fn refresh_bells(&mut self, terminal: &mut Terminal) -> Step {
        let started = Instant::now();
        // The read uses the active raw-mode session. Do not touch `terminal`
        // until it returns: queued keys stay in the terminal until then.
        let result = bell::read_pending_bells(&self.socket);
        let mut paint = false;
        match result {
            Ok(pending) => {
                if self.replace_bells(pending) {
                    paint = true;
                }
            }
            Err(TmuxError::Cancelled) => return Step::Exit(0),
            Err(_) => {}
        }
        if terminal.take_redraw() {
            self.sync_size(terminal);
            paint = true;
        }
        if paint {
            self.paint(terminal);
        }
        if let Step::Exit(code) = self.drain_pending(terminal) {
            return Step::Exit(code);
        }
        self.schedule_after_bell(started);
        Step::Continue
    }

    /// One overrun produces one catch-up. The catch-up's own overrun starts a
    /// fresh 250ms deadline so queued keys are not stuck behind more reads.
    fn schedule_after_bell(&mut self, started: Instant) {
        let overran = started.elapsed() >= BELL_INTERVAL;
        if overran && !self.bell_catchup {
            self.bell_catchup = true;
            self.bell_read_at = Instant::now()
                .checked_sub(BELL_INTERVAL)
                .unwrap_or_else(Instant::now);
        } else {
            self.bell_catchup = false;
            self.bell_read_at = Instant::now();
        }
    }

    fn drain_pending(&mut self, terminal: &mut Terminal) -> Step {
        let events = terminal.take_pending();
        for event in events {
            match self.apply_event(&event, terminal) {
                Step::Continue => {}
                Step::Exit(code) => return Step::Exit(code),
                Step::Handoff => return Step::Exit(self.handoff(terminal)),
            }
        }
        Step::Continue
    }

    fn apply_event(&mut self, event: &Event, terminal: &mut Terminal) -> Step {
        match event {
            Event::Key(key) => self.apply_key(key, Some(terminal)),
            Event::Mouse(mouse) => self.apply_mouse(mouse, Some(terminal)),
        }
    }

    fn apply_key(&mut self, key: &Key, terminal: Option<&mut Terminal>) -> Step {
        let name = key.name.as_str();
        if name == "ctrl-c" {
            return Step::Exit(0);
        }
        if name == "up" {
            self.move_row(-1);
            self.show(terminal);
            return Step::Continue;
        }
        if name == "down" {
            self.move_row(1);
            self.show(terminal);
            return Step::Continue;
        }
        if name == "esc" {
            if self.is_search() {
                self.cancel_search();
                self.show(terminal);
                return Step::Continue;
            }
            return Step::Exit(0);
        }
        if name == "enter" {
            return if self.current_row().is_some() {
                Step::Handoff
            } else {
                Step::Continue
            };
        }
        if self.is_search() {
            if name == "backspace" {
                let empty = match &self.mode {
                    Mode::Search { query, .. } => query.is_empty(),
                    _ => true,
                };
                if empty {
                    return Step::Continue;
                }
                if let Mode::Search { query, .. } = &mut self.mode {
                    query.pop();
                }
                self.update_search();
                self.show(terminal);
                return Step::Continue;
            }
            if is_search_char(name) {
                if let Mode::Search { query, .. } = &mut self.mode {
                    query.push_str(name);
                }
                self.update_search();
                self.show(terminal);
            }
            return Step::Continue;
        }
        match name {
            "q" => Step::Exit(0),
            // Rename and the hook menu are task 10. In search mode these
            // bytes are query characters and are handled above.
            "r" | "m" => Step::Continue,
            "/" => {
                self.begin_search();
                self.show(terminal);
                Step::Continue
            }
            "j" => {
                self.move_row(1);
                self.show(terminal);
                Step::Continue
            }
            "k" => {
                self.move_row(-1);
                self.show(terminal);
                Step::Continue
            }
            "J" => {
                self.jump_window(true);
                self.show(terminal);
                Step::Continue
            }
            "K" => {
                self.jump_window(false);
                self.show(terminal);
                Step::Continue
            }
            "l" => {
                self.jump_session(true);
                self.show(terminal);
                Step::Continue
            }
            "h" => {
                self.jump_session(false);
                self.show(terminal);
                Step::Continue
            }
            _ => Step::Continue,
        }
    }

    fn apply_mouse(&mut self, mouse: &Mouse, terminal: Option<&mut Terminal>) -> Step {
        if mouse.released {
            return Step::Continue;
        }
        if mouse.button == 64 || mouse.button == 65 {
            if !self.visible_rows.is_empty() {
                self.move_row(if mouse.button == 64 { -1 } else { 1 });
                self.show(terminal);
            }
            return Step::Continue;
        }
        if mouse.button != 0 {
            return Step::Continue;
        }
        if !screen_is_usable(self.columns, self.rows) {
            return Step::Continue;
        }
        let height = list_height(self.rows);
        let Ok(row) = i32::try_from(mouse.row) else {
            return Step::Continue;
        };
        if !(2..=height + 1).contains(&row) {
            return Step::Continue;
        }
        let clicked = self.scroll_offset as i32 + (row - 2);
        if clicked < 0 || clicked as usize >= self.visible_rows.len() {
            return Step::Continue;
        }
        let clicked = clicked as isize;
        if self.current_index != clicked {
            self.current_index = clicked;
            self.show(terminal);
            return Step::Continue;
        }
        Step::Handoff
    }

    fn begin_search(&mut self) {
        let saved_key = self.selected_key();
        let saved_scroll = self.scroll_offset;
        self.mode = Mode::Search {
            query: String::new(),
            saved_key,
            saved_scroll,
        };
    }

    fn cancel_search(&mut self) {
        let (saved_key, saved_scroll) = match &self.mode {
            Mode::Search {
                saved_key,
                saved_scroll,
                ..
            } => (saved_key.clone(), *saved_scroll),
            _ => return,
        };
        self.mode = Mode::Normal;
        self.visible_rows = self.snapshot.visible_rows();
        if let Some(key) = saved_key {
            if let Some(index) = self.row_for_key(&key) {
                self.current_index = index as isize;
            }
        }
        self.scroll_offset = saved_scroll;
    }

    fn update_search(&mut self) {
        let previous = self.selected_key();
        let query = match &self.mode {
            Mode::Search { query, .. } => query.clone(),
            _ => return,
        };
        self.visible_rows = self.snapshot.search(&query);
        if self.visible_rows.is_empty() {
            self.current_index = -1;
            self.scroll_offset = 0;
            return;
        }
        if let Some(key) = previous.as_ref() {
            if let Some(index) = self.row_for_key(key) {
                self.current_index = index as isize;
                return;
            }
        }
        let direct = self.visible_rows.iter().position(|row| row.is_direct_match);
        self.current_index = direct.unwrap_or(0) as isize;
    }

    fn move_row(&mut self, delta: isize) {
        if self.visible_rows.is_empty() {
            return;
        }
        let last = self.visible_rows.len() as isize - 1;
        if delta < 0 {
            self.current_index = self.current_index.saturating_sub(1).max(0);
        } else {
            self.current_index = (self.current_index + 1).min(last).max(0);
        }
    }

    fn jump_window(&mut self, next: bool) {
        let Some(current) = self.current_row() else {
            return;
        };
        let index = if next {
            jump_window_next(self.snapshot.nodes(), &self.visible_rows, current)
        } else {
            jump_window_prev(self.snapshot.nodes(), &self.visible_rows, current)
        };
        self.current_index = index as isize;
    }

    fn jump_session(&mut self, next: bool) {
        let Some(current) = self.current_row() else {
            return;
        };
        let index = if next {
            jump_session_next(self.snapshot.nodes(), &self.visible_rows, current)
        } else {
            jump_session_prev(self.snapshot.nodes(), &self.visible_rows, current)
        };
        self.current_index = index as isize;
    }

    fn handoff(&mut self, terminal: &mut Terminal) -> i32 {
        let Some(row) = self.current_row() else {
            return 0;
        };
        let node_index = self.visible_rows[row].node_index;
        let target = self.snapshot.nodes()[node_index].target.clone();
        let expected = self.snapshot.nodes()[node_index].target_pane_id.clone();
        terminal.begin_handoff();
        match tmux::queue_picker_handoff(
            &self.socket,
            &self.picker_pane_id,
            &self.client,
            &target,
            &expected,
            &self.server_pid,
        ) {
            Ok(code) => code,
            Err(err) => {
                if !matches!(err, TmuxError::Cancelled) {
                    eprintln!("tmux-goto: {err}");
                }
                err.exit_code()
            }
        }
    }

    /// Keep pane ids that belong to this snapshot. Returns whether the stored
    /// set changed. Ids outside the snapshot do not change it and do not redraw.
    fn replace_bells(&mut self, pending: HashSet<String>) -> bool {
        let next = self
            .snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Pane && pending.contains(&node.pane_id))
            .map(|node| node.pane_id.clone())
            .collect::<HashSet<_>>();
        if next == self.pending_bells {
            return false;
        }
        self.pending_bells = next;
        true
    }

    fn show(&mut self, terminal: Option<&mut Terminal>) {
        if let Some(terminal) = terminal {
            self.paint(terminal);
        } else {
            self.layout();
        }
    }

    fn paint(&mut self, terminal: &mut Terminal) {
        self.sync_size(terminal);
        self.layout();
        terminal.write(&self.frame_string());
    }

    fn layout(&mut self) {
        if screen_is_usable(self.columns, self.rows) {
            let (index, scroll) = fit_viewport(
                self.visible_rows.len(),
                self.current_index,
                self.scroll_offset,
                self.rows,
            );
            self.current_index = index;
            self.scroll_offset = scroll;
        }
    }

    fn frame_string(&self) -> String {
        render::render_screen(&self.render_input(), self.columns, self.rows)
    }

    #[cfg(test)]
    fn rendered(&mut self) -> String {
        self.layout();
        self.frame_string()
    }

    fn render_input(&self) -> RenderInput<'_> {
        RenderInput {
            nodes: self.snapshot.nodes(),
            rows: &self.visible_rows,
            pending_bells: &self.pending_bells,
            mode: &self.mode,
            current_index: self.current_index,
            scroll_offset: self.scroll_offset,
            status_message: &self.status_message,
        }
    }

    fn sync_size(&mut self, terminal: &Terminal) {
        let (columns, rows) = terminal.size();
        self.columns = i32::from(columns);
        self.rows = i32::from(rows);
    }

    fn bell_due(&self) -> bool {
        self.bell_read_at.elapsed() >= BELL_INTERVAL
    }

    fn bell_remaining(&self) -> Duration {
        BELL_INTERVAL.saturating_sub(self.bell_read_at.elapsed())
    }

    fn is_search(&self) -> bool {
        matches!(self.mode, Mode::Search { .. })
    }

    #[cfg(test)]
    fn search_query(&self) -> &str {
        match &self.mode {
            Mode::Search { query, .. } => query,
            _ => "",
        }
    }

    fn current_row(&self) -> Option<usize> {
        if self.current_index < 0 {
            return None;
        }
        let index = self.current_index as usize;
        (index < self.visible_rows.len()).then_some(index)
    }

    fn selected_key(&self) -> Option<NodeKey> {
        let row = self.current_row()?;
        let node_index = self.visible_rows.get(row)?.node_index;
        Some(self.snapshot.nodes().get(node_index)?.key.clone())
    }

    fn row_for_key(&self, key: &NodeKey) -> Option<usize> {
        self.visible_rows.iter().position(|row| {
            self.snapshot
                .nodes()
                .get(row.node_index)
                .is_some_and(|node| &node.key == key)
        })
    }
}

fn empty_poll() -> Poll {
    Poll {
        events: Vec::new(),
        redraw: false,
        quit: None,
        extra_ready: false,
    }
}

fn is_search_char(name: &str) -> bool {
    let mut chars = name.chars();
    match (chars.next(), chars.next()) {
        (Some(ch), None) => u32::from(ch) >= 32,
        _ => false,
    }
}

fn command_detail(stderr: &str, fallback: &str) -> String {
    let detail = stderr.trim();
    if detail.is_empty() {
        fallback.to_string()
    } else {
        detail.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::text::string_width;
    use crate::tmux::harness::{self, Server};
    use crate::ui::input::InputDecoder;
    use std::fs;
    use std::io::{Read, Write};
    use std::os::fd::{FromRawFd, OwnedFd};
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::process::{CommandExt, ExitStatusExt};
    use std::path::{Path, PathBuf};
    use std::process::{Command, Stdio};
    use std::sync::{Arc, Mutex};
    use std::thread;
    use std::time::Duration;

    const FIXTURE: &str = include_str!("../../tests/fixtures/list-panes.txt");

    fn pane_key(session: &str, window: &str, pane: &str) -> NodeKey {
        NodeKey::Pane {
            session_id: session.to_string(),
            window_id: window.to_string(),
            pane_id: pane.to_string(),
        }
    }

    fn window_key(session: &str, window: &str) -> NodeKey {
        NodeKey::Window {
            session_id: session.to_string(),
            window_id: window.to_string(),
        }
    }

    fn record(
        session_id: &str,
        session_name: &str,
        window_id: &str,
        pane_id: &str,
        pane_index: i32,
        command: &str,
    ) -> RawPaneRecord {
        RawPaneRecord {
            session_id: session_id.to_string(),
            session_name: session_name.to_string(),
            session_windows: 1,
            window_id: window_id.to_string(),
            window_index: 0,
            window_name: "shell".to_string(),
            window_active: 1,
            pane_id: pane_id.to_string(),
            pane_index,
            pane_title: "title".to_string(),
            pane_current_command: command.to_string(),
            pane_current_path: "/tmp/short".to_string(),
            pane_active: i32::from(pane_index == 0),
            pane_modal_flag: 0,
            window_modal_pane: String::new(),
            window_custom_name: String::new(),
            pane_custom_name: String::new(),
            pane_zoomed_flag: 0,
            pane_synchronized: 0,
        }
    }

    fn app_with(records: Vec<RawPaneRecord>, session: &str, window: &str, pane: &str) -> PickerApp {
        let mut app = PickerApp::from_args(PickerArgs {
            socket: "unused".to_string(),
            client: "unused".to_string(),
            session: session.to_string(),
            window: window.to_string(),
            pane: pane.to_string(),
        });
        app.picker_pane_id.clear();
        app.load_records(records);
        app
    }

    fn fixture_app(pane: &str) -> PickerApp {
        let records = tmux::parse_raw_records(FIXTURE, "%10", "$1", "@1", pane).unwrap();
        app_with(records, "$1", "@1", pane)
    }

    fn key(name: &str) -> Key {
        Key::new(name)
    }

    fn press(app: &mut PickerApp, name: &str) -> Step {
        app.apply_key(&key(name), None)
    }

    #[test]
    fn initial_selection_is_the_original_pane() {
        let app = fixture_app("%1");
        assert_eq!(app.current_index, 2);
        assert_eq!(app.selected_key(), Some(pane_key("$1", "@1", "%1")));

        let missing = fixture_app("%missing");
        assert_eq!(missing.current_index, 0);
    }

    #[test]
    fn search_cancel_restores_selection_and_scroll() {
        let mut app = fixture_app("%1");
        let start = app.current_index;
        press(&mut app, "/");
        for ch in ["S", "P", "A", "C", "E", "D"] {
            press(&mut app, ch);
        }
        assert_eq!(app.search_query(), "SPACED");
        assert!(app.is_search());
        let direct = app
            .visible_rows
            .iter()
            .position(|row| row.is_direct_match)
            .unwrap();
        assert_eq!(app.current_index, direct as isize);
        assert_eq!(app.selected_key(), Some(window_key("$1", "@1")));
        assert_eq!(app.visible_rows[direct].tree_index, "  └─ 0:");

        press(&mut app, "X");
        assert!(app.visible_rows.is_empty());
        assert_eq!(app.current_index, -1);
        press(&mut app, "backspace");
        assert_eq!(app.selected_key(), Some(window_key("$1", "@1")));

        press(&mut app, "한");
        press(&mut app, "가");
        assert_eq!(app.search_query(), "SPACED한가");
        press(&mut app, "backspace");
        assert_eq!(app.search_query(), "SPACED한");
        while app.search_query() != "SPACED" {
            press(&mut app, "backspace");
        }

        app.scroll_offset = 3;
        press(&mut app, "esc");
        assert!(!app.is_search());
        assert_eq!(app.search_query(), "");
        assert_eq!(app.current_index, start);
        assert_eq!(app.scroll_offset, 0);
        assert_eq!(app.visible_rows.len(), app.snapshot.nodes().len());
    }

    #[test]
    fn escape_restores_a_scrolled_selection() {
        let mut app = fixture_app("%1");
        app.columns = 40;
        app.rows = 10;
        while app.current_index < app.visible_rows.len() as isize - 1 {
            press(&mut app, "j");
        }
        let end_key = app.selected_key();
        let end_scroll = app.scroll_offset;
        assert!(end_scroll > 0);

        press(&mut app, "/");
        for ch in ["s", "p", "a", "c", "e", "d"] {
            press(&mut app, ch);
        }
        assert_ne!(app.selected_key(), end_key);
        assert_ne!(app.scroll_offset, end_scroll);

        press(&mut app, "esc");
        assert_eq!(app.selected_key(), end_key);
        assert_eq!(app.scroll_offset, end_scroll);
        assert!(!app.is_search());
    }

    #[test]
    fn down_scrolls_the_selection_into_the_40x10_viewport() {
        let records = (0..8)
            .map(|index| record("$1", "alpha", "@1", &format!("%{index}"), index, "sleep"))
            .collect();
        let mut app = app_with(records, "$1", "@1", "%0");
        assert_eq!(app.visible_rows.len(), 10);
        app.current_index = 0;
        app.scroll_offset = 0;
        app.columns = 40;
        app.rows = 10;
        for _ in 0..9 {
            assert!(matches!(press(&mut app, "j"), Step::Continue));
        }
        assert_eq!(app.current_index, 9);
        assert_eq!(app.scroll_offset, 4);
    }

    #[test]
    fn mouse_wheel_click_release_and_second_click() {
        let records = (0..4)
            .map(|index| record("$1", "alpha", "@1", &format!("%{index}"), index, "sleep"))
            .collect();
        let mut app = app_with(records, "$1", "@1", "%9");
        app.current_index = 0;
        app.scroll_offset = 0;

        app.apply_mouse(
            &Mouse {
                button: 65,
                column: 1,
                row: 1,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, 1);
        app.apply_mouse(
            &Mouse {
                button: 64,
                column: 1,
                row: 1,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, 0);
        app.apply_mouse(
            &Mouse {
                button: 64,
                column: 1,
                row: 1,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, 0);

        app.current_index = app.visible_rows.len() as isize - 1;
        let bottom = app.current_index;
        app.apply_mouse(
            &Mouse {
                button: 65,
                column: 1,
                row: 1,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, bottom);

        let step = app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: false,
            },
            None,
        );
        assert!(matches!(step, Step::Continue));
        assert_eq!(app.current_index, 2);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: true,
            },
            None,
        );
        assert_eq!(app.current_index, 2);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 1,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, 2);

        let again = app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: false,
            },
            None,
        );
        assert!(matches!(again, Step::Handoff));

        app.columns = 20;
        app.rows = 5;
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 3,
                released: false,
            },
            None,
        );
        assert_eq!(app.current_index, 2);
        assert!(matches!(press(&mut app, "q"), Step::Exit(0)));
        assert!(matches!(press(&mut app, "ctrl-c"), Step::Exit(0)));
    }

    #[test]
    fn normal_mode_leaves_rename_and_hook_keys_alone() {
        let mut app = fixture_app("%1");
        press(&mut app, "r");
        press(&mut app, "m");
        assert!(matches!(app.mode, Mode::Normal));
        assert!(app.rendered().contains("j/k: row"));
        press(&mut app, "/");
        press(&mut app, "r");
        press(&mut app, "m");
        assert_eq!(app.search_query(), "rm");
        assert!(app.rendered().contains("/ rm"));
    }

    #[test]
    fn decoder_events_drive_row_movement() {
        let mut app = fixture_app("%1");
        let start = app.current_index;
        for event in InputDecoder::new().feed(b"jjk") {
            if let Event::Key(key) = event {
                app.apply_key(&key, None);
            }
        }
        assert_eq!(app.current_index, start + 1);
    }

    #[test]
    fn search_and_linked_locations_share_one_bell_set() {
        let mut records = Vec::new();
        for (session, name) in [("$1", "alpha"), ("$2", "beta")] {
            records.push(record(session, name, "@1", "%1", 0, "sleep"));
            records.push(record(session, name, "@1", "%2", 1, "vim"));
        }
        let mut app = app_with(records, "$1", "@1", "%1");
        let pane_rows = app
            .snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Pane && node.pane_id == "%2")
            .count();
        assert!(pane_rows >= 2);
        press(&mut app, "/");
        press(&mut app, "v");
        press(&mut app, "i");
        press(&mut app, "m");
        let selected = app.selected_key();
        let nodes_before = app.snapshot.nodes().len();

        assert!(!app.replace_bells(HashSet::new()));
        assert!(app.replace_bells(HashSet::from(["%2".to_string()])));
        assert!(!app.replace_bells(HashSet::from(["%2".to_string()])));
        let frame = app.rendered();
        assert!(frame.matches("[!]").count() >= 2);
        assert!(frame.contains("/ vim"));
        assert!(frame.contains("Bell: pending"));
        assert!(!frame
            .lines()
            .any(|line| line.contains('●') && line.contains("[!]")));
        assert_eq!(app.search_query(), "vim");
        assert_eq!(app.selected_key(), selected);
        assert_eq!(app.scroll_offset, 0);
        assert!(app.is_search());
        assert_eq!(app.snapshot.nodes().len(), nodes_before);

        assert!(!app.replace_bells(HashSet::from(["%2".to_string(), "%99".to_string()])));
        assert_eq!(app.pending_bells, HashSet::from(["%2".to_string()]));
        assert!(app.replace_bells(HashSet::from(["%99".to_string()])));
        assert!(app.pending_bells.is_empty());
        let cleared = app.rendered();
        assert!(!cleared.contains("[!]"));
        assert!(!cleared.contains("Bell: pending"));
    }

    #[test]
    fn bell_refresh_keeps_search_selection_without_rebuilding_rows() {
        let mut app = fixture_app("%1");
        let other = app
            .snapshot
            .nodes()
            .iter()
            .find(|node| node.key.kind() == NodeKind::Pane && node.pane_id != "%1")
            .unwrap()
            .pane_id
            .clone();
        let nodes = app.snapshot.nodes();
        let target = app
            .visible_rows
            .iter()
            .position(|row| {
                nodes
                    .get(row.node_index)
                    .is_some_and(|node| node.key.kind() == NodeKind::Pane && node.pane_id == other)
            })
            .unwrap();
        app.current_index = target as isize;
        app.scroll_offset = target.min(2);
        let query_key = app.selected_key();
        let scroll = app.scroll_offset;
        app.mode = Mode::Search {
            query: "kept".to_string(),
            saved_key: query_key.clone(),
            saved_scroll: scroll,
        };
        let node_indexes: Vec<usize> = app.visible_rows.iter().map(|row| row.node_index).collect();
        let snapshot_len = app.snapshot.nodes().len();

        assert!(app.replace_bells(HashSet::from([other.clone()])));
        assert_eq!(app.snapshot.nodes().len(), snapshot_len);
        assert_eq!(
            app.visible_rows
                .iter()
                .map(|row| row.node_index)
                .collect::<Vec<_>>(),
            node_indexes
        );
        assert_eq!(app.selected_key(), query_key);
        assert_eq!(app.scroll_offset, scroll);
        assert_eq!(app.search_query(), "kept");
        let frame = app.rendered();
        assert!(frame.contains("[!]"));
        assert!(frame.contains("/ kept"));
        assert!(frame.contains("Bell: pending"));

        assert!(!app.replace_bells(HashSet::from([other])));
        assert_eq!(app.selected_key(), query_key);
    }

    fn picker_binary() -> PathBuf {
        let mut path = std::env::current_exe().expect("test executable");
        path.pop();
        if path.file_name().and_then(|name| name.to_str()) == Some("deps") {
            path.pop();
        }
        path.push("tmux-goto");
        assert!(
            path.is_file(),
            "missing picker binary at {}",
            path.display()
        );
        path
    }

    struct OwnedPicker {
        child: std::process::Child,
        master: std::fs::File,
        output: Arc<Mutex<Vec<u8>>>,
        stderr: Arc<Mutex<Vec<u8>>>,
        reader: Option<thread::JoinHandle<()>>,
        err_reader: Option<thread::JoinHandle<()>>,
    }

    impl OwnedPicker {
        fn launch(
            server: &Server,
            client: &str,
            session: &str,
            window: &str,
            pane: &str,
            delay_tmux: Option<&Path>,
        ) -> Self {
            let (master_fd, slave) = open_pty(40, 120);
            let stdin = Stdio::from(slave.try_clone().expect("dup slave"));
            let stdout = Stdio::from(slave);
            let mut command = Command::new(picker_binary());
            command
                .arg("--socket")
                .arg(server.socket())
                .arg("--client")
                .arg(client)
                .arg("--session")
                .arg(session)
                .arg("--window")
                .arg(window)
                .arg("--pane")
                .arg(pane)
                .stdin(stdin)
                .stdout(stdout)
                .stderr(Stdio::piped())
                .env_remove("TMUX")
                .env_remove("TMUX_PANE")
                .env("TMUX_TMPDIR", server.root())
                .env("TERM", "xterm-256color")
                .process_group(0);
            if let Some(dir) = delay_tmux {
                command.env("PATH", dir);
            }
            let mut child = command
                .spawn()
                .unwrap_or_else(|err| panic!("spawn picker: {err}"));
            let stderr = child.stderr.take().expect("stderr");
            let output = Arc::new(Mutex::new(Vec::new()));
            let recorded = Arc::clone(&output);
            let mut reader_fd = unsafe { std::fs::File::from_raw_fd(master_fd) };
            // master_fd was moved into reader_fd. Keep a clone for writes.
            let master = reader_fd.try_clone().expect("dup master");
            let reader = thread::spawn(move || {
                let mut buf = [0u8; 8192];
                loop {
                    match reader_fd.read(&mut buf) {
                        Ok(0) => break,
                        Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                            thread::sleep(Duration::from_millis(10));
                        }
                        Err(_) => break,
                        Ok(n) => {
                            if let Ok(mut saved) = recorded.lock() {
                                saved.extend_from_slice(&buf[..n]);
                            }
                        }
                    }
                }
            });
            let errors = Arc::new(Mutex::new(Vec::new()));
            let err_saved = Arc::clone(&errors);
            let err_reader = thread::spawn(move || {
                let mut stderr = stderr;
                let mut buf = [0u8; 1024];
                loop {
                    match stderr.read(&mut buf) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            if let Ok(mut saved) = err_saved.lock() {
                                saved.extend_from_slice(&buf[..n]);
                            }
                        }
                    }
                }
            });
            Self {
                child,
                master,
                output,
                stderr: errors,
                reader: Some(reader),
                err_reader: Some(err_reader),
            }
        }

        fn text(&self) -> String {
            let bytes = self
                .output
                .lock()
                .unwrap_or_else(|err| err.into_inner())
                .clone();
            String::from_utf8_lossy(&bytes).into_owned()
        }

        fn write(&mut self, bytes: &[u8]) {
            self.master
                .write_all(bytes)
                .unwrap_or_else(|err| panic!("write picker pty: {err}"));
        }

        fn wait_text(&self, needle: &str, timeout: Duration) -> String {
            let deadline = Instant::now() + timeout;
            loop {
                let text = self.text();
                if text.contains(needle) {
                    return text;
                }
                if Instant::now() >= deadline {
                    panic!(
                        "timed out waiting for {needle:?}\n--- picker ---\n{text}\n--- stderr ---\n{}",
                        String::from_utf8_lossy(&self.stderr.lock().unwrap())
                    );
                }
                thread::sleep(Duration::from_millis(20));
            }
        }

        fn try_finished(&mut self) -> Option<std::process::ExitStatus> {
            self.child.try_wait().expect("try_wait")
        }

        fn finish(mut self) -> (i32, String, String) {
            let deadline = Instant::now() + Duration::from_secs(15);
            let status = loop {
                match self.child.try_wait() {
                    Ok(Some(status)) => break status,
                    Ok(None) if Instant::now() >= deadline => {
                        let _ = self.child.kill();
                        panic!(
                            "picker did not exit\n--- picker ---\n{}\n--- stderr ---\n{}",
                            self.text(),
                            String::from_utf8_lossy(&self.stderr.lock().unwrap())
                        );
                    }
                    Ok(None) => thread::sleep(Duration::from_millis(20)),
                    Err(err) => panic!("wait picker: {err}"),
                }
            };
            let code = exit_code(&status);
            let text = self.text();
            let err = String::from_utf8_lossy(&self.stderr.lock().unwrap()).into_owned();
            if let Some(reader) = self.reader.take() {
                let _ = reader.join();
            }
            if let Some(reader) = self.err_reader.take() {
                let _ = reader.join();
            }
            (code, text, err)
        }
    }

    impl Drop for OwnedPicker {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            if let Some(reader) = self.reader.take() {
                let _ = reader.join();
            }
            if let Some(reader) = self.err_reader.take() {
                let _ = reader.join();
            }
        }
    }

    fn exit_code(status: &std::process::ExitStatus) -> i32 {
        if let Some(code) = status.code() {
            return code;
        }
        match status.signal() {
            Some(signal) => -signal,
            None => 1,
        }
    }

    fn open_pty(rows: u16, cols: u16) -> (i32, OwnedFd) {
        let mut master_fd = -1;
        let mut slave_fd = -1;
        let mut size = libc::winsize {
            ws_row: rows,
            ws_col: cols,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        let opened = unsafe {
            openpty(
                &mut master_fd,
                &mut slave_fd,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                (&mut size as *mut libc::winsize).cast(),
            )
        };
        assert_eq!(opened, 0, "openpty: {}", std::io::Error::last_os_error());
        unsafe {
            assert_eq!(libc::ioctl(master_fd, libc::TIOCSWINSZ, &mut size), 0);
            assert_eq!(libc::fcntl(master_fd, libc::F_SETFD, libc::FD_CLOEXEC), 0);
            assert_eq!(libc::fcntl(slave_fd, libc::F_SETFD, libc::FD_CLOEXEC), 0);
            let flags = libc::fcntl(master_fd, libc::F_GETFL, 0);
            assert!(flags >= 0);
            assert_eq!(
                libc::fcntl(master_fd, libc::F_SETFL, flags | libc::O_NONBLOCK),
                0
            );
        }
        (master_fd, unsafe { OwnedFd::from_raw_fd(slave_fd) })
    }

    #[link(name = "util")]
    unsafe extern "C" {
        fn openpty(
            amaster: *mut i32,
            aslave: *mut i32,
            name: *mut i8,
            termp: *mut std::ffi::c_void,
            winp: *mut std::ffi::c_void,
        ) -> i32;
    }

    fn run_cli(args: &[&str]) -> (i32, String, String) {
        let output = Command::new(picker_binary())
            .args(args)
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .output()
            .expect("spawn tmux-goto");
        (
            exit_code(&output.status),
            String::from_utf8_lossy(&output.stdout).into_owned(),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    }

    #[test]
    fn missing_picker_arguments_exit_2() {
        let (code, _, err) = run_cli(&[]);
        assert_eq!(code, 2, "{err}");
        assert!(err.contains("missing --socket"), "{err}");

        let (code, _, err) = run_cli(&["--socket", "/tmp/sock", "--client", "/dev/tty"]);
        assert_eq!(code, 2, "{err}");
        assert!(err.contains("missing --session"), "{err}");

        let (code, _, err) = run_cli(&[
            "--socket",
            "/tmp/sock",
            "--client",
            "/dev/tty",
            "--session",
            "$1",
            "--window",
            "@1",
            "--pane",
            "%1",
            "extra",
        ]);
        assert_eq!(code, 2, "{err}");
        assert!(err.contains("unexpected argument"), "{err}");
    }

    #[test]
    fn a_bad_socket_is_a_runtime_failure() {
        let (code, _, err) = run_cli(&[
            "--socket",
            "/no/such/tmux-goto-picker.sock",
            "--client",
            "/dev/tty",
            "--session",
            "$1",
            "--window",
            "@1",
            "--pane",
            "%1",
        ]);
        assert_eq!(code, 1, "{err}");
        assert!(err.starts_with("tmux-goto:"), "{err}");
    }

    fn attach(server: &Server) -> (harness::PtyClient, String, String, String, String) {
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(server);
        let session = server.display("alpha:", "#{session_id}");
        let window = server.display("alpha:0", "#{window_id}");
        (client, tty, pane, session, window)
    }

    fn other_pane(server: &Server, window: &str, caller: &str) -> String {
        let listed = server.must(&["list-panes", "-t", window, "-F", "#{pane_id}"]);
        listed
            .stdout
            .split_whitespace()
            .find(|pane| *pane != caller)
            .expect("split pane")
            .to_string()
    }

    fn pane_index(server: &Server, pane: &str) -> String {
        server.display(pane, "#{pane_index}")
    }

    fn client_pane(server: &Server, tty: &str) -> String {
        let listed = server.tmux(&["list-clients", "-F", "#{client_tty}\t#{pane_id}"]);
        for line in listed.stdout.lines() {
            let mut parts = line.split('\t');
            if let (Some(client), Some(pane)) = (parts.next(), parts.next()) {
                if client == tty {
                    return pane.to_string();
                }
            }
        }
        String::new()
    }

    fn launch_for(
        server: &Server,
        tty: &str,
        session: &str,
        window: &str,
        pane: &str,
    ) -> OwnedPicker {
        OwnedPicker::launch(server, tty, session, window, pane, None)
    }

    fn last_frame(text: &str) -> &str {
        text.rsplit("\u{1b}[H").next().unwrap_or(text)
    }

    fn contains_bytes(haystack: &[u8], needle: &[u8]) -> bool {
        haystack
            .windows(needle.len())
            .any(|window| window == needle)
    }

    #[test]
    fn pty_picker_shows_searches_and_quits() {
        let server = Server::new();
        server.must(&["set-option", "-s", "@goto-feature-probe", "probe"]);
        server.must(&["set-option", "-s", "@goto-bell-%999", "1"]);
        let (client, tty, pane, session, window) = attach(&server);
        let mut picker = launch_for(&server, &tty, &session, &window, &pane);
        let frame = picker.wait_text("j/k: row", Duration::from_secs(5));
        assert!(frame.contains("/ search windows and panes"), "{frame}");
        assert!(frame.contains("Location:"), "{frame}");
        assert_eq!(
            server
                .tmux(&["show-options", "-v", "-s", "@goto-feature-probe"])
                .stdout
                .trim(),
            "probe"
        );
        let stale = server.tmux(&["show-options", "-v", "-s", "@goto-bell-%999"]);
        assert_ne!(
            stale.code, 0,
            "orphan bell option remained: {}",
            stale.stdout
        );

        picker.write(b"/sleep");
        let searching = picker.wait_text("/ sleep", Duration::from_secs(2));
        assert!(searching.contains("Up/Down: move"), "{searching}");
        picker.write(b"\x1b");
        let restored_deadline = Instant::now() + Duration::from_secs(2);
        let restored = loop {
            let text = picker.text();
            let last = last_frame(&text);
            if last.contains("j/k: row") && !last.contains("Up/Down: move") {
                break text;
            }
            if Instant::now() >= restored_deadline {
                panic!("search did not cancel\n{}", last_frame(&picker.text()));
            }
            thread::sleep(Duration::from_millis(20));
        };
        assert!(last_frame(&restored).contains("Location:"), "{restored}");
        picker.write(b"q");
        let (code, text, err) = picker.finish();
        assert_eq!(code, 0, "{err}\n{text}");
        assert_eq!(text.matches("\u{1b}[?1049h").count(), 1, "{text}");
        assert_eq!(text.matches("\u{1b}[?1049l").count(), 1, "{text}");
        assert!(text.contains("\u{1b}[?1006l"), "{text}");
        assert_eq!(client_pane(&server, &tty), pane);
        drop(client);
    }

    #[test]
    fn pty_picker_moves_the_client() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        server.must(&[
            "split-window",
            "-t",
            &caller,
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let target = other_pane(&server, &window, &caller);
        let mut picker = launch_for(&server, &tty, &session, &window, &caller);
        let caller_index = pane_index(&server, &caller);
        let target_index = pane_index(&server, &target);
        picker.wait_text(
            &format!("Location: alpha:0.{caller_index}"),
            Duration::from_secs(5),
        );
        assert_eq!(client_pane(&server, &tty), caller);
        picker.write(b"j");
        picker.wait_text(
            &format!("Location: alpha:0.{target_index}"),
            Duration::from_secs(2),
        );
        picker.write(b"\r");
        let (code, text, err) = picker.finish();
        assert_eq!(code, 0, "{err}\n{text}");
        harness::wait_until(
            || {},
            || client_pane(&server, &tty) == target,
            || format!("client stayed on {}", client_pane(&server, &tty)),
        );
        drop(client);
    }

    #[test]
    fn pty_picker_reports_a_vanished_target() {
        let server = Server::new();
        server.must(&["set-option", "-g", "display-time", "5000"]);
        let (client, tty, caller, session, window) = attach(&server);
        server.must(&[
            "split-window",
            "-t",
            &caller,
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let target = other_pane(&server, &window, &caller);
        let mut picker = launch_for(&server, &tty, &session, &window, &caller);
        let target_index = pane_index(&server, &target);
        picker.wait_text("j/k: row", Duration::from_secs(5));
        picker.write(b"j");
        picker.wait_text(
            &format!("Location: alpha:0.{target_index}"),
            Duration::from_secs(2),
        );
        server.must(&["kill-pane", "-t", &target]);
        picker.write(b"\r");
        let (code, text, err) = picker.finish();
        assert_eq!(code, 1, "{err}\n{text}");
        assert_eq!(client_pane(&server, &tty), caller);
        harness::wait_until(
            || {},
            || String::from_utf8_lossy(&client.transcript()).contains(tmux::MISSING_TARGET_MESSAGE),
            || {
                format!(
                    "transcript missing the vanished-target message\n{}",
                    String::from_utf8_lossy(&client.transcript())
                )
            },
        );
    }

    fn shell_quote_command(
        bin: &Path,
        socket: &str,
        tty: &str,
        session: &str,
        window: &str,
        pane: &str,
    ) -> String {
        format!(
            "exec {} --socket {} --client {} --session {} --window {} --pane {}",
            tmux::shell_quote(bin.to_str().expect("utf-8 binary")),
            tmux::shell_quote(socket),
            tmux::shell_quote(tty),
            tmux::shell_quote(session),
            tmux::shell_quote(window),
            tmux::shell_quote(pane),
        )
    }

    fn start_picker_pane(
        server: &Server,
        target: &str,
        tty: &str,
        session: &str,
        window: &str,
        caller: &str,
    ) -> String {
        let command = shell_quote_command(
            picker_binary().as_path(),
            server.socket(),
            tty,
            session,
            window,
            caller,
        );
        let created = server.must(&[
            "split-window",
            "-t",
            target,
            "-v",
            "-l",
            "16",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            &command,
        ]);
        created.stdout.trim().to_string()
    }

    fn wait_capture(server: &Server, pane: &str, needle: &str) -> String {
        let mut found = String::new();
        harness::wait_until(
            || {},
            || {
                let text = server.tmux(&["capture-pane", "-p", "-t", pane]).stdout;
                let ready = text.contains(needle);
                if ready {
                    found = text.clone();
                }
                ready
            },
            || server.tmux(&["capture-pane", "-p", "-t", pane]).stdout,
        );
        found
    }

    fn pane_ids(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-panes", "-a", "-F", "#{pane_id}"])
            .stdout
            .split_whitespace()
            .map(str::to_string)
            .collect()
    }

    #[test]
    fn in_tmux_move_closes_the_picker_and_keeps_zoom() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        server.must(&[
            "split-window",
            "-t",
            &caller,
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let target = other_pane(&server, &window, &caller);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        let caller_index = pane_index(&server, &caller);
        let target_index = pane_index(&server, &target);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{caller_index}"),
        );
        server.must(&["resize-pane", "-Z", "-t", &caller]);
        assert_eq!(server.display(&window, "#{window_zoomed_flag}"), "1");
        server.must(&["send-keys", "-t", &picker, "j"]);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{target_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "Enter"]);
        harness::wait_until(
            || {},
            || {
                client_pane(&server, &tty) == target
                    && !pane_ids(&server).iter().any(|pane| pane == &picker)
                    && server.display(&window, "#{window_zoomed_flag}") == "1"
            },
            || {
                format!(
                    "client={} panes={} zoom={}",
                    client_pane(&server, &tty),
                    pane_ids(&server).join(","),
                    server.display(&window, "#{window_zoomed_flag}")
                )
            },
        );
        drop(client);
    }

    #[test]
    fn window_row_moves_to_the_representative_pane() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        server.must(&[
            "split-window",
            "-t",
            &caller,
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let target = other_pane(&server, &window, &caller);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        let caller_index = pane_index(&server, &caller);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{caller_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "j"]);
        server.must(&["send-keys", "-t", &picker, "k"]);
        server.must(&["send-keys", "-t", &picker, "k"]);
        server.must(&["send-keys", "-t", &picker, "Enter"]);
        harness::wait_until(
            || {},
            || !pane_ids(&server).iter().any(|pane| pane == &picker),
            || format!("picker still open: {:?}", pane_ids(&server)),
        );
        assert_eq!(client_pane(&server, &tty), caller);
        assert_ne!(client_pane(&server, &tty), target);
        drop(client);
    }

    #[test]
    fn mouse_release_does_not_move_and_the_second_click_does() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        server.must(&[
            "split-window",
            "-t",
            &caller,
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let target = other_pane(&server, &window, &caller);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        let caller_index = pane_index(&server, &caller);
        let target_index = pane_index(&server, &target);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{caller_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<65;1;1M"]);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{target_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<64;1;1M"]);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{caller_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<0;2;5M"]);
        wait_capture(
            &server,
            &picker,
            &format!("Location: alpha:0.{target_index}"),
        );
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<0;2;5m"]);
        thread::sleep(Duration::from_millis(200));
        assert_eq!(client_pane(&server, &tty), caller);
        assert!(pane_ids(&server).iter().any(|pane| pane == &picker));
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<0;2;5M"]);
        harness::wait_until(
            || {},
            || {
                client_pane(&server, &tty) == target
                    && !pane_ids(&server).iter().any(|pane| pane == &picker)
            },
            || {
                format!(
                    "client={} panes={:?}",
                    client_pane(&server, &tty),
                    pane_ids(&server)
                )
            },
        );
        drop(client);
    }

    #[test]
    fn resize_redraws_below_and_above_the_minimum() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        wait_capture(&server, &picker, "j/k: row");
        client.resize(12, 30);
        server.must(&["refresh-client", "-S", "-t", &tty]);
        wait_capture(&server, &picker, "Need at least 40x10");
        client.resize(40, 120);
        server.must(&["refresh-client", "-S", "-t", &tty]);
        let restored = wait_capture(&server, &picker, "j/k: row");
        assert!(!restored.contains("Need at least 40x10"), "{restored}");
        drop(client);
    }

    #[test]
    fn search_hangul_places_the_cursor() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        wait_capture(&server, &picker, "j/k: row");
        server.must(&["send-keys", "-t", &picker, "/"]);
        wait_capture(&server, &picker, "Up/Down: move");
        server.must(&["send-keys", "-t", &picker, "-l", "한"]);
        wait_capture(&server, &picker, "/ 한");
        let position = server.display(&picker, "#{cursor_x} #{cursor_y}");
        let mut parts = position.split_whitespace();
        let column: i32 = parts.next().unwrap().parse().unwrap();
        let row: i32 = parts.next().unwrap().parse().unwrap();
        assert_eq!(row, 0);
        assert_eq!(column, string_width("/ 한") as i32);
        drop(client);
    }

    #[test]
    fn signals_leave_the_client_on_the_original_pane() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        for signal in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
            let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
            wait_capture(&server, &picker, "j/k: row");
            let pane_pid: i32 = server.display(&picker, "#{pane_pid}").parse().unwrap();
            let server_pid: i32 = server.display("alpha:", "#{pid}").parse().unwrap();
            assert_ne!(pane_pid, server_pid);
            assert_eq!(unsafe { libc::kill(pane_pid, signal) }, 0);
            harness::wait_until(
                || {},
                || !pane_ids(&server).iter().any(|pane| pane == &picker),
                || format!("picker survived signal {signal}: {:?}", pane_ids(&server)),
            );
            assert_eq!(client_pane(&server, &tty), caller);
        }
        drop(client);
    }

    #[test]
    fn bell_updates_during_search_without_new_topology() {
        let server = Server::new();
        server.must(&["set-option", "-g", "@goto-bell-sound", "off"]);
        server.must(&["set-option", "-g", "monitor-bell", "off"]);
        let border = "MARK#{O/v:#{?#{==:#{option_name},@goto-bell-#{pane_id}},[!],}}END";
        server.must(&["set-option", "-g", "pane-border-status", "top"]);
        server.must(&["set-option", "-g", "pane-border-format", border]);
        crate::hooks::install_hooks(server.socket()).unwrap();
        let (client, tty, caller, session, window) = attach(&server);
        let shell = server
            .must(&[
                "new-window",
                "-d",
                "-n",
                "commands",
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "sh",
            ])
            .stdout
            .trim()
            .to_string();
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        wait_capture(&server, &picker, "j/k: row");
        assert_eq!(
            server
                .tmux(&["show-options", "-gv", "pane-border-format"])
                .stdout
                .trim(),
            border
        );
        assert_eq!(
            server
                .tmux(&["show-options", "-pv", "-t", &picker, "pane-border-format"])
                .stdout
                .trim(),
            "tmux Go to"
        );
        server.must(&["new-window", "-d", "-n", "uniqwin", "--", "sleep", "40"]);
        thread::sleep(Duration::from_millis(400));
        let untouched = server.tmux(&["capture-pane", "-p", "-t", &picker]).stdout;
        assert!(!untouched.contains("uniqwin"), "{untouched}");
        assert!(untouched.contains("commands"), "{untouched}");

        server.must(&["send-keys", "-t", &picker, "/", "s", "h"]);
        wait_capture(&server, &picker, "/ sh");
        server.must(&["send-keys", "-t", &shell, "printf '\\a'", "Enter"]);
        let listed = wait_capture(&server, &picker, "[!]");
        assert!(listed.contains("/ sh"), "{listed}");
        assert!(listed.contains("Bell: pending"), "{listed}");
        for line in listed.lines() {
            if line.contains('●') {
                assert!(!line.contains("[!]"), "{line}");
            }
        }
        assert!(listed.lines().any(|line| line.contains("[!]")));
        drop(client);
    }

    #[test]
    fn modal_outside_click_closes_the_picker_without_moving() {
        let server = Server::new();
        let (mut client, tty, caller, session, window) = attach(&server);
        server.must(&["set-option", "-g", "mouse", "on"]);
        harness::wait_until(
            || {},
            || {
                let text = client.transcript();
                contains_bytes(&text, b"\x1b[?1000h")
                    || contains_bytes(&text, b"\x1b[?1002h")
                    || contains_bytes(&text, b"\x1b[?1006h")
            },
            || String::from_utf8_lossy(&client.transcript()).into_owned(),
        );
        let command = shell_quote_command(
            picker_binary().as_path(),
            server.socket(),
            &tty,
            &session,
            &window,
            &caller,
        );
        let created = server.must(&[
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
            &caller,
            "--",
            &command,
        ]);
        let picker = created.stdout.lines().last().unwrap().trim().to_string();
        assert!(picker.starts_with('%'), "{}", created.stdout);
        wait_capture(&server, &picker, "j/k: row");
        client.write_all(b"\x1b[<0;110;35M\x1b[<0;110;35m");
        harness::wait_until(
            || {},
            || !pane_ids(&server).iter().any(|pane| pane == &picker),
            || format!("modal picker still open: {:?}", pane_ids(&server)),
        );
        assert_eq!(client_pane(&server, &tty), caller);
    }

    fn delay_dir(delay: &str) -> (PathBuf, PathBuf) {
        let dir = std::env::temp_dir().join(format!(
            "tmux-goto-delay-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_nanos()
        ));
        fs::create_dir_all(&dir).unwrap();
        let tmux = Command::new("which")
            .arg("tmux")
            .output()
            .expect("which tmux");
        assert!(tmux.status.success());
        let real = String::from_utf8(tmux.stdout).unwrap();
        let real = real.trim();
        let script = format!("#!/bin/sh\nsleep {delay}\nexec {real} \"$@\"\n");
        let path = dir.join("tmux");
        fs::write(&path, script).unwrap();
        let mut permissions = fs::metadata(&path).unwrap().permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(&path, permissions).unwrap();
        (dir, path)
    }

    #[test]
    fn split_escape_survives_a_bell_deadline() {
        let server = Server::new();
        server.must(&[
            "split-window",
            "-t",
            "alpha:0",
            "-d",
            "-h",
            "--",
            "sleep",
            "601",
        ]);
        let (dir, _wrapper) = delay_dir("0.08");
        let (client, tty, caller, session, window) = attach(&server);
        let caller_index = pane_index(&server, &caller);
        let target = other_pane(&server, &window, &caller);
        let target_index = pane_index(&server, &target);
        let mut picker = OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&dir));
        picker.wait_text(
            &format!("Location: alpha:0.{caller_index}"),
            Duration::from_secs(10),
        );
        picker.write(b"j");
        picker.wait_text(
            &format!("Location: alpha:0.{target_index}"),
            Duration::from_secs(2),
        );
        thread::sleep(Duration::from_millis(240));
        let started = Instant::now();
        picker.write(b"\x1b");
        thread::sleep(Duration::from_millis(20));
        assert!(
            picker.try_finished().is_none(),
            "Esc resolved before 50ms, elapsed {:?}",
            started.elapsed()
        );
        picker.write(b"[A");
        let caller_location = format!("Location: alpha:0.{caller_index}");
        let target_location = format!("Location: alpha:0.{target_index}");
        let deadline = Instant::now() + Duration::from_secs(2);
        let text = loop {
            let text = picker.text();
            let last = last_frame(&text);
            if last.contains(&caller_location) && !last.contains(&target_location) {
                break text;
            }
            if Instant::now() >= deadline {
                panic!(
                    "up did not return to the caller\n{}",
                    last_frame(&picker.text())
                );
            }
            thread::sleep(Duration::from_millis(20));
        };
        assert!(
            picker.try_finished().is_none(),
            "split CSI became Esc\n{text}"
        );
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        let _ = fs::remove_dir_all(&dir);
        drop(client);
    }

    #[test]
    fn lone_escape_waits_out_a_bell_read() {
        let server = Server::new();
        let (dir, _) = delay_dir("0.08");
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker = OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&dir));
        picker.wait_text("j/k: row", Duration::from_secs(10));
        thread::sleep(Duration::from_millis(240));
        let started = Instant::now();
        picker.write(b"\x1b");
        let (code, _, err) = picker.finish();
        let elapsed = started.elapsed();
        assert_eq!(code, 0, "{err}");
        assert!(
            elapsed >= Duration::from_millis(45),
            "Esc resolved too early: {elapsed:?}"
        );
        assert!(elapsed < Duration::from_millis(500), "{elapsed:?}");
        let _ = fs::remove_dir_all(&dir);
        drop(client);
    }

    #[test]
    fn queued_quit_during_a_slow_bell_read_is_not_starved() {
        let server = Server::new();
        let (dir, _) = delay_dir("0.30");
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker = OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&dir));
        picker.wait_text("j/k: row", Duration::from_secs(15));
        thread::sleep(Duration::from_millis(260));
        let started = Instant::now();
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        let elapsed = started.elapsed();
        assert_eq!(code, 0, "{err}");
        assert!(
            elapsed < Duration::from_millis(500),
            "quit waited behind another bell read: {elapsed:?}"
        );
        let _ = fs::remove_dir_all(&dir);
        drop(client);
    }

    #[test]
    fn a_failed_bell_read_keeps_the_mark_and_does_not_redraw() {
        let server = Server::new();
        let pane = server.display("alpha:0", "#{pane_id}");
        server.must(&["set-option", "-s", &format!("@goto-bell-{pane}"), "1"]);
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker = launch_for(&server, &tty, &session, &window, &caller);
        picker.wait_text("[!]", Duration::from_secs(5));
        picker.wait_text("Bell: pending", Duration::from_secs(2));
        thread::sleep(Duration::from_millis(600));
        let stable = picker.text().len();
        thread::sleep(Duration::from_millis(400));
        assert_eq!(picker.text().len(), stable, "unchanged bells redrawn");
        server.must(&["set-option", "-s", "@goto-bell-%999", "1"]);
        thread::sleep(Duration::from_millis(400));
        assert_eq!(picker.text().len(), stable, "outside pane id redrawn");
        let _ = server.tmux(&["kill-server"]);
        thread::sleep(Duration::from_millis(500));
        assert!(picker.try_finished().is_none(), "failed bell read exited");
        assert_eq!(picker.text().len(), stable, "failed bell read redrawn");
        assert!(picker.text().contains("[!]"));
        assert!(picker.text().contains("Bell: pending"));
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        drop(client);
    }
}
