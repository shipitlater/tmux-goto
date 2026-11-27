//! Picker event loop: one snapshot, one visible-row list, one bell set, and
//! one exclusive mode.
//!
//! Rename and the hook menu call the name API and hook functions directly.
//! One tmux command runs at a time. Keys that arrive during it stay queued
//! until that command's state update finishes, and a second mutation does not
//! start while it is in flight. Ctrl+C, EOF, and a termination signal cancel
//! the child, restore the terminal, and exit. Bell ids are not stored on
//! nodes. A bell read runs only while no tmux command is in flight. If the
//! 250ms deadline passes during a command, one catch-up follows the state
//! update and any input queued during that command. The terminal keeps the
//! 50ms idle rule; a bell wake does not resolve Esc early.

use std::collections::HashSet;
use std::env;
use std::io;
use std::time::{Duration, Instant};

use icu_properties::props::{EnumeratedProperty, GeneralCategory};

use crate::bell;
use crate::config::{self, NameSettings};
use crate::hooks::{self, HookAction};
use crate::tmux::{self, Error as TmuxError};
use crate::tree::{
    build_snapshot, jump_session_next, jump_session_prev, jump_window_next, jump_window_prev, Node,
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
            // Keys that arrived during a command in this batch were stored in
            // order. Apply them only after that command has updated state.
            if let Step::Exit(code) = self.drain_pending(terminal) {
                return code;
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
            Err(err) if !terminal.is_raw() => {
                eprintln!("tmux-goto: {err}");
                return Step::Exit(1);
            }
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
        loop {
            let events = terminal.take_pending();
            if events.is_empty() {
                return Step::Continue;
            }
            for event in events {
                match self.apply_event(&event, terminal) {
                    Step::Continue => {}
                    Step::Exit(code) => return Step::Exit(code),
                    Step::Handoff => return Step::Exit(self.handoff(terminal)),
                }
            }
        }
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
        if self.is_rename() {
            return self.apply_rename_key(name, terminal);
        }
        self.status_message.clear();
        if self.is_menu() {
            return self.apply_menu_key(name, terminal);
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
        if let Mode::Search {
            query,
            cursor_chars,
            ..
        } = &mut self.mode
        {
            let changed = match name {
                "home" | "\u{1}" | "end" | "\u{5}" | "left" | "right" => {
                    *cursor_chars = move_input_cursor(query, *cursor_chars, false, name);
                    false
                }
                "backspace" | "delete" | "\u{15}" | "\u{b}" => {
                    edit_input(query, cursor_chars, name)
                }
                other if is_search_char(other) => edit_input(query, cursor_chars, other),
                _ => return Step::Continue,
            };
            if changed {
                self.update_search();
            }
            self.show(terminal);
            return Step::Continue;
        }
        match name {
            "q" => Step::Exit(0),
            // In search mode `r` is a query character and is handled above.
            "r" => {
                let step = self.begin_rename();
                if matches!(step, Step::Continue) {
                    self.show_after_mutation(terminal)
                } else {
                    step
                }
            }
            "m" => {
                self.mode = Mode::HookMenu {
                    index: 0,
                    message: String::new(),
                };
                self.show(terminal);
                Step::Continue
            }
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
        if self.is_rename() {
            return Step::Continue;
        }
        if self.is_menu() {
            return self.apply_menu_mouse(mouse, terminal);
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

    fn apply_rename_key(&mut self, name: &str, terminal: Option<&mut Terminal>) -> Step {
        let step = match name {
            "esc" => {
                self.mode = Mode::Normal;
                self.status_message.clear();
                Step::Continue
            }
            "enter" => self.save_rename(),
            "home" | "\u{1}" | "end" | "\u{5}" | "left" | "right" => {
                self.move_rename_cursor(name);
                Step::Continue
            }
            "\u{15}" => {
                self.clear_rename_text();
                Step::Continue
            }
            "backspace" | "delete" => {
                self.status_message.clear();
                self.edit_rename(name);
                Step::Continue
            }
            other if is_rename_char(other) => {
                self.status_message.clear();
                self.edit_rename(other);
                Step::Continue
            }
            _ => Step::Continue,
        };
        if matches!(step, Step::Continue) {
            self.show_after_mutation(terminal)
        } else {
            step
        }
    }

    fn begin_rename(&mut self) -> Step {
        let Some(node) = self.selected_node().cloned() else {
            return Step::Continue;
        };
        match tmux::read_rename_target(&self.socket, &node, &self.names) {
            Ok(target) => {
                let cursor_chars = target.value.chars().count();
                let text = target.value.clone();
                self.mode = Mode::Rename {
                    target: render_target(target),
                    text,
                    cursor_chars,
                    selected: true,
                };
                self.status_message.clear();
                Step::Continue
            }
            Err(TmuxError::Cancelled) => Step::Exit(0),
            Err(err) => {
                self.status_message = err.to_string();
                Step::Continue
            }
        }
    }

    fn move_rename_cursor(&mut self, name: &str) {
        let Mode::Rename {
            text,
            cursor_chars,
            selected,
            ..
        } = &mut self.mode
        else {
            return;
        };
        *cursor_chars = move_input_cursor(text, *cursor_chars, *selected, name);
        *selected = false;
    }

    fn clear_rename_text(&mut self) {
        if let Mode::Rename {
            text,
            cursor_chars,
            selected,
            ..
        } = &mut self.mode
        {
            text.clear();
            *cursor_chars = 0;
            *selected = false;
        }
    }

    fn edit_rename(&mut self, name: &str) {
        let Mode::Rename {
            text,
            cursor_chars,
            selected,
            ..
        } = &mut self.mode
        else {
            return;
        };
        if *selected {
            text.clear();
            *cursor_chars = 0;
            *selected = false;
        }
        edit_input(text, cursor_chars, name);
    }

    /// Save the current edit. A failed save keeps the edit buffer. A failed
    /// refresh after a successful save keeps the previous snapshot, selection,
    /// scroll, and bells, and shows the diagnostic.
    fn save_rename(&mut self) -> Step {
        let (target, value) = match &self.mode {
            Mode::Rename { target, text, .. } => (storage_target(target), text.clone()),
            _ => return Step::Continue,
        };
        match tmux::save_rename(&self.socket, &target, &value) {
            Ok(()) => {}
            Err(TmuxError::Cancelled) => return Step::Exit(0),
            Err(err) => {
                self.status_message = err.to_string();
                return Step::Continue;
            }
        }
        let previous = self.selected_key();
        let bells = self.pending_bells.clone();
        let scroll = self.scroll_offset;
        self.mode = Mode::Normal;
        self.status_message.clear();
        match tmux::load_pane_records(
            &self.socket,
            &self.picker_pane_id,
            &self.session,
            &self.window,
            &self.pane,
            Some(&self.names),
        ) {
            Ok(records) => {
                self.snapshot = build_snapshot(&records, &self.session, &self.window, &self.pane);
                self.visible_rows = self.snapshot.visible_rows();
                self.scroll_offset = scroll;
                self.restore_selection(previous);
                let _ = self.replace_bells(bells);
            }
            Err(TmuxError::Cancelled) => return Step::Exit(0),
            Err(err) => {
                self.scroll_offset = scroll;
                self.status_message = format!("Name saved; could not refresh: {err}");
            }
        }
        Step::Continue
    }

    fn restore_selection(&mut self, previous: Option<NodeKey>) {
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

    fn apply_menu_key(&mut self, name: &str, terminal: Option<&mut Terminal>) -> Step {
        let step = match name {
            "esc" | "q" | "m" => {
                self.mode = Mode::Normal;
                Step::Continue
            }
            "up" | "k" => {
                self.set_menu_index(0);
                Step::Continue
            }
            "down" | "j" => {
                self.set_menu_index(1);
                Step::Continue
            }
            "i" | "r" | "enter" => {
                if name != "enter" {
                    self.set_menu_index(usize::from(name != "i"));
                }
                self.run_menu()
            }
            _ => Step::Continue,
        };
        if matches!(step, Step::Continue) {
            self.show_after_mutation(terminal)
        } else {
            step
        }
    }

    fn apply_menu_mouse(&mut self, mouse: &Mouse, terminal: Option<&mut Terminal>) -> Step {
        if !screen_is_usable(self.columns, self.rows) {
            return Step::Continue;
        }
        if mouse.button == 64 || mouse.button == 65 {
            self.set_menu_index(usize::from(mouse.button != 64));
            return self.show_after_mutation(terminal);
        }
        if mouse.button == 0 && (mouse.row == 4 || mouse.row == 5) {
            self.set_menu_index((mouse.row as usize) - 4);
            let step = self.run_menu();
            if matches!(step, Step::Continue) {
                return self.show_after_mutation(terminal);
            }
            return step;
        }
        self.show_after_mutation(terminal)
    }

    /// Paint a rename or menu update. A runner failure has already restored
    /// the terminal, so another frame would be written to the main screen and
    /// the next command would block outside the cancellable runner.
    fn show_after_mutation(&mut self, terminal: Option<&mut Terminal>) -> Step {
        if terminal.as_ref().is_some_and(|terminal| !terminal.is_raw()) {
            eprintln!("tmux-goto: {}", self.mutation_diagnostic());
            return Step::Exit(1);
        }
        self.show(terminal);
        Step::Continue
    }

    fn mutation_diagnostic(&self) -> String {
        if let Mode::HookMenu { message, .. } = &self.mode {
            if !message.is_empty() {
                return message.clone();
            }
        }
        self.status_message.clone()
    }

    fn run_menu(&mut self) -> Step {
        let index = match &self.mode {
            Mode::HookMenu { index, .. } => *index,
            _ => return Step::Continue,
        };
        let action = if index == 0 {
            HookAction::Install
        } else {
            HookAction::Remove
        };
        let result = match action {
            HookAction::Install => hooks::install_hooks(&self.socket),
            HookAction::Remove => hooks::remove_hooks(&self.socket),
        };
        match result {
            Ok(()) => self.set_menu_message(hooks::success_message(action)),
            Err(TmuxError::Cancelled) => return Step::Exit(0),
            Err(err) => self.set_menu_message(&format!("Failed: {err}")),
        }
        Step::Continue
    }

    fn set_menu_index(&mut self, index: usize) {
        if let Mode::HookMenu { index: slot, .. } = &mut self.mode {
            *slot = index;
        }
    }

    fn set_menu_message(&mut self, message: &str) {
        if let Mode::HookMenu { message: slot, .. } = &mut self.mode {
            *slot = message.to_string();
        }
    }

    fn begin_search(&mut self) {
        let saved_key = self.selected_key();
        let saved_scroll = self.scroll_offset;
        self.mode = Mode::Search {
            query: String::new(),
            cursor_chars: 0,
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
        let Mode::Search { query, .. } = &self.mode else {
            return;
        };
        self.visible_rows = self.snapshot.search(query);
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
                terminal.restore();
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

    fn is_rename(&self) -> bool {
        matches!(self.mode, Mode::Rename { .. })
    }

    fn is_menu(&self) -> bool {
        matches!(self.mode, Mode::HookMenu { .. })
    }

    fn selected_node(&self) -> Option<&Node> {
        let row = self.current_row()?;
        let node_index = self.visible_rows.get(row)?.node_index;
        self.snapshot.nodes().get(node_index)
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

/// One Unicode scalar, printable the way Python `str.isprintable` is.
fn is_rename_char(name: &str) -> bool {
    let mut chars = name.chars();
    match (chars.next(), chars.next()) {
        (Some(ch), None) => is_printable_char(ch),
        _ => false,
    }
}

fn is_printable_char(ch: char) -> bool {
    if ch == ' ' {
        return true;
    }
    !matches!(
        GeneralCategory::for_char(ch),
        GeneralCategory::Control
            | GeneralCategory::Format
            | GeneralCategory::Surrogate
            | GeneralCategory::PrivateUse
            | GeneralCategory::Unassigned
            | GeneralCategory::SpaceSeparator
            | GeneralCategory::LineSeparator
            | GeneralCategory::ParagraphSeparator
    )
}

fn move_input_cursor(text: &str, cursor: usize, selected: bool, name: &str) -> usize {
    match name {
        "home" | "\u{1}" => 0,
        "end" | "\u{5}" => text.chars().count(),
        "left" if selected => 0,
        "right" if selected => text.chars().count(),
        "left" => cursor.saturating_sub(1),
        "right" => (cursor + 1).min(text.chars().count()),
        _ => cursor,
    }
}

fn edit_input(text: &mut String, cursor: &mut usize, name: &str) -> bool {
    let len = text.chars().count();
    let position = *cursor;
    let (start, end, insert) = match name {
        "backspace" if position > 0 => (position - 1, position, ""),
        "delete" if position < len => (position, position + 1, ""),
        "\u{15}" if position > 0 => (0, position, ""),
        "\u{b}" if position < len => (position, len, ""),
        "backspace" | "delete" | "\u{15}" | "\u{b}" => return false,
        other => (position, position, other),
    };
    let byte_at = |index| {
        text.char_indices()
            .nth(index)
            .map_or(text.len(), |(byte, _)| byte)
    };
    text.replace_range(byte_at(start)..byte_at(end), insert);
    *cursor = start + insert.chars().count();
    true
}

fn render_target(target: tmux::RenameTarget) -> render::RenameTarget {
    render::RenameTarget {
        scope: match target.scope {
            NodeKind::Session => "session",
            NodeKind::Window => "window",
            NodeKind::Pane => "pane",
        }
        .to_string(),
        target_id: target.target_id,
        option: target.option,
        label: target.label,
        value: target.value,
    }
}

fn storage_target(target: &render::RenameTarget) -> tmux::RenameTarget {
    tmux::RenameTarget {
        scope: match target.scope.as_str() {
            "window" => NodeKind::Window,
            "pane" => NodeKind::Pane,
            _ => NodeKind::Session,
        },
        target_id: target.target_id.clone(),
        option: target.option.clone(),
        label: target.label.clone(),
        value: target.value.clone(),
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
    use std::sync::atomic::{AtomicBool, Ordering};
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
    fn search_keeps_rename_and_menu_keys_in_the_query() {
        let mut app = fixture_app("%1");
        let key = app.selected_key();
        press(&mut app, "/");
        press(&mut app, "r");
        press(&mut app, "m");
        assert_eq!(app.search_query(), "rm");
        assert!(matches!(app.mode, Mode::Search { .. }));
        assert!(app.rendered().contains("/ rm"));
        press(&mut app, "esc");
        assert_eq!(app.selected_key(), key);
        press(&mut app, "m");
        assert!(matches!(
            app.mode,
            Mode::HookMenu { index: 0, ref message } if message.is_empty()
        ));
        assert!(app.rendered().contains("Goto Hooks (this server)"));
        assert_eq!(app.selected_key(), key);
    }

    #[test]
    fn search_edits_at_the_cursor_and_updates_matches() {
        let mut app = fixture_app("%1");
        press(&mut app, "/");
        type_chars(&mut app, "한SPACD글");
        assert!(app.visible_rows.is_empty());

        for key in ["\u{1}", "right", "\u{15}"] {
            press(&mut app, key);
        }
        assert_eq!(app.search_query(), "SPACD글");
        for key in ["end", "left", "\u{b}"] {
            press(&mut app, key);
        }
        assert_eq!(app.search_query(), "SPACD");
        press(&mut app, "left");
        press(&mut app, "E");
        assert_eq!(app.search_query(), "SPACED");
        assert_eq!(app.selected_key(), Some(window_key("$1", "@1")));

        for key in ["home", "left", "backspace", "\u{15}"] {
            press(&mut app, key);
        }
        assert_eq!(app.search_query(), "SPACED");
        assert_eq!(app.selected_key(), Some(window_key("$1", "@1")));
        for key in ["\u{5}", "right", "delete", "\u{b}"] {
            press(&mut app, key);
        }
        assert_eq!(app.search_query(), "SPACED");
        for key in ["home", "right", "right", "delete", "backspace"] {
            press(&mut app, key);
        }
        assert_eq!(app.search_query(), "SCED");
        assert!(app.visible_rows.is_empty());
        press(&mut app, "end");
        press(&mut app, "\u{15}");
        assert_eq!(app.search_query(), "");
        assert_eq!(app.visible_rows.len(), app.snapshot.nodes().len());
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
            cursor_chars: 4,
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
        master: Option<std::fs::File>,
        // Keep the PTY output available after the child's last slave closes.
        _slave: OwnedFd,
        output: Arc<Mutex<Vec<u8>>>,
        stderr: Arc<Mutex<Vec<u8>>>,
        reader: Option<thread::JoinHandle<()>>,
        err_reader: Option<thread::JoinHandle<()>>,
        release_master: Arc<AtomicBool>,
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
            let stdout = Stdio::from(slave.try_clone().expect("dup slave"));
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
            let release_master = Arc::new(AtomicBool::new(false));
            let release_reader = Arc::clone(&release_master);
            let reader_fd = unsafe { std::fs::File::from_raw_fd(master_fd) };
            // master_fd was moved into reader_fd. Keep a clone for writes.
            let master = reader_fd.try_clone().expect("dup master");
            let reader = thread::spawn(move || {
                capture_picker_output(reader_fd, &recorded, &release_reader);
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
                master: Some(master),
                _slave: slave,
                output,
                stderr: errors,
                reader: Some(reader),
                err_reader: Some(err_reader),
                release_master,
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
                .as_mut()
                .expect("picker pty is open")
                .write_all(bytes)
                .unwrap_or_else(|err| panic!("write picker pty: {err}"));
        }

        /// Close every PTY master fd so the picker stdin reads EOF.
        fn close_input(&mut self) {
            self.release_master.store(true, Ordering::SeqCst);
            if let Some(reader) = self.reader.take() {
                let _ = reader.join();
            }
            self.master.take();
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

        fn wait_frame(&self, needle: &str, timeout: Duration) -> String {
            let deadline = Instant::now() + timeout;
            loop {
                let text = self.text();
                let frame = last_frame(&text);
                if frame.contains(needle) {
                    return text;
                }
                if Instant::now() >= deadline {
                    panic!(
                        "timed out waiting for {needle:?} in the current frame\n--- frame ---\n{frame}\n--- stderr ---\n{}",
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
            // Stop the reader only after it has attempted another read, so the
            // restore sequence written just before exit is in the capture.
            self.release_master.store(true, Ordering::SeqCst);
            if let Some(reader) = self.reader.take() {
                let _ = reader.join();
            }
            if let Some(reader) = self.err_reader.take() {
                let _ = reader.join();
            }
            let text = self.text();
            let err = String::from_utf8_lossy(&self.stderr.lock().unwrap()).into_owned();
            (code, text, err)
        }
    }

    impl Drop for OwnedPicker {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            self.release_master.store(true, Ordering::SeqCst);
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

    fn capture_picker_output(
        mut reader_fd: std::fs::File,
        recorded: &Mutex<Vec<u8>>,
        release_reader: &AtomicBool,
    ) {
        let mut buf = [0u8; 8192];
        loop {
            // Observe release before reading. An idle read from before the
            // child exited must not discard its final buffered output.
            let released = release_reader.load(Ordering::SeqCst);
            let idle = match reader_fd.read(&mut buf) {
                Ok(0) => true,
                Ok(n) => {
                    recorded.lock().unwrap().extend_from_slice(&buf[..n]);
                    false
                }
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => continue,
                // Linux returns EIO while a PTY slave is closed. Both EOF and
                // EIO can also be transient before the child starts writing.
                Err(err)
                    if err.kind() == std::io::ErrorKind::WouldBlock
                        || err.raw_os_error() == Some(libc::EIO) =>
                {
                    true
                }
                Err(_) => break,
            };
            if idle {
                if released {
                    break;
                }
                thread::sleep(Duration::from_millis(1));
            }
        }
    }

    #[test]
    fn picker_capture_drains_output_after_release() {
        let (master_fd, slave) = open_pty(40, 120);
        let mut writer = std::fs::File::from(slave);
        let expected = b"final frame\x1b[?1049l\x1b[?25h";
        writer.write_all(expected).unwrap();
        let recorded = Mutex::new(Vec::new());
        let released = AtomicBool::new(true);
        let master = unsafe { std::fs::File::from_raw_fd(master_fd) };
        capture_picker_output(master, &recorded, &released);
        assert_eq!(*recorded.lock().unwrap(), expected);
        drop(writer);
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

    /// A lone Esc is resolved only after the idle window. The next key has to
    /// wait, or the decoder treats Esc plus that key as an unknown sequence.
    fn leave_with_escape(picker: &mut OwnedPicker, needle: &str) -> String {
        picker.write(b"\x1b");
        thread::sleep(Duration::from_millis(80));
        picker.wait_frame(needle, Duration::from_secs(2))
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
        let frame = last_frame(&frame);
        assert!(
            frame.starts_with("\u{1b}[90m/ search windows and panes\u{1b}[0m"),
            "{frame}"
        );
        assert!(
            frame.lines().last().unwrap().contains("m: hooks"),
            "{frame}"
        );
        assert_eq!(frame.matches("m: hooks").count(), 1, "{frame}");
        let pane_location = format!(" | alpha:0.{}\u{1b}[0m", pane_index(&server, &pane));
        assert!(frame.contains(&pane_location), "{frame}");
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

        picker.write(b"k");
        picker.wait_frame(" | alpha:0\u{1b}[0m", Duration::from_secs(2));
        picker.write(b"k");
        picker.wait_frame("alpha | sleep | alpha\u{1b}[0m", Duration::from_secs(2));
        picker.write(b"jj");
        picker.wait_frame(&pane_location, Duration::from_secs(2));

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
        assert!(last_frame(&restored).contains(&pane_location), "{restored}");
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
            &format!(" | alpha:0.{caller_index}"),
            Duration::from_secs(5),
        );
        assert_eq!(client_pane(&server, &tty), caller);
        picker.write(b"j");
        picker.wait_text(
            &format!(" | alpha:0.{target_index}"),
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
            &format!(" | alpha:0.{target_index}"),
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
        wait_capture(&server, &picker, &format!(" | alpha:0.{caller_index}"));
        server.must(&["resize-pane", "-Z", "-t", &caller]);
        assert_eq!(server.display(&window, "#{window_zoomed_flag}"), "1");
        server.must(&["send-keys", "-t", &picker, "j"]);
        wait_capture(&server, &picker, &format!(" | alpha:0.{target_index}"));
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
        wait_capture(&server, &picker, &format!(" | alpha:0.{caller_index}"));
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
        wait_capture(&server, &picker, &format!(" | alpha:0.{caller_index}"));
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<65;1;1M"]);
        wait_capture(&server, &picker, &format!(" | alpha:0.{target_index}"));
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<64;1;1M"]);
        wait_capture(&server, &picker, &format!(" | alpha:0.{caller_index}"));
        server.must(&["send-keys", "-t", &picker, "-l", "\u{1b}[<0;2;5M"]);
        wait_capture(&server, &picker, &format!(" | alpha:0.{target_index}"));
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
    fn search_edits_hangul_at_the_display_cursor() {
        let server = Server::new();
        let (client, tty, caller, session, window) = attach(&server);
        let picker = start_picker_pane(&server, &caller, &tty, &session, &window, &caller);
        wait_capture(&server, &picker, "j/k: row");
        server.must(&["send-keys", "-t", &picker, "/"]);
        wait_capture(&server, &picker, "Up/Down: move");
        let wait_cursor = |prefix: &str| {
            let expected = format!("{} 0", string_width(prefix));
            let position = || server.display(&picker, "#{cursor_x} #{cursor_y}");
            harness::wait_until(|| {}, || position() == expected, position);
        };
        server.must(&["send-keys", "-t", &picker, "-l", "한a글"]);
        wait_capture(&server, &picker, "/ 한a글 ");
        wait_cursor("/ 한a글");
        server.must(&["send-keys", "-t", &picker, "Left"]);
        wait_cursor("/ 한a");
        server.must(&["send-keys", "-t", &picker, "Right"]);
        wait_cursor("/ 한a글");
        server.must(&["send-keys", "-t", &picker, "Left", "Left", "C-u"]);
        wait_capture(&server, &picker, "/ a글 ");
        wait_cursor("/ ");
        server.must(&["send-keys", "-t", &picker, "Right", "C-k"]);
        wait_capture(&server, &picker, "/ a ");
        wait_cursor("/ a");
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
        let script = format!("#!/bin/sh\n/bin/sleep {delay}\nexec {real} \"$@\"\n");
        let path = dir.join("tmux");
        fs::write(&path, script).unwrap();
        let mut permissions = fs::metadata(&path).unwrap().permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(&path, permissions).unwrap();
        (dir, path)
    }

    #[test]
    fn delayed_tmux_wrapper_works_with_its_restricted_path() {
        let (dir, wrapper) = delay_dir("0.08");
        let started = Instant::now();
        let output = Command::new(wrapper)
            .env("PATH", &dir)
            .arg("-V")
            .output()
            .unwrap();
        let elapsed = started.elapsed();
        let _ = fs::remove_dir_all(&dir);
        assert!(output.status.success());
        assert!(
            output.stderr.is_empty(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(elapsed >= Duration::from_millis(80), "{elapsed:?}");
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
            &format!(" | alpha:0.{caller_index}"),
            Duration::from_secs(10),
        );
        picker.write(b"j");
        picker.wait_text(
            &format!(" | alpha:0.{target_index}"),
            Duration::from_secs(2),
        );
        thread::sleep(Duration::from_millis(240));
        // Terminal tests control the idle boundary. Keep these writes adjacent
        // so scheduling delays do not turn the intended CSI into a valid Esc.
        let started = Instant::now();
        picker.write(b"\x1b");
        picker.write(b"[A");
        let suffix_delay = started.elapsed();
        let caller_location = format!(" | alpha:0.{caller_index}");
        let target_location = format!(" | alpha:0.{target_index}");
        let deadline = Instant::now() + Duration::from_secs(2);
        let text = loop {
            let text = picker.text();
            let last = last_frame(&text);
            if last.contains(&caller_location) && !last.contains(&target_location) {
                break text;
            }
            if Instant::now() >= deadline {
                panic!(
                    "up did not return to the caller; suffix delay {suffix_delay:?}\n{}",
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

    fn held_bell_dir(server: &Server) -> (TmpDir, PathBuf, PathBuf, PathBuf) {
        let hold = server.root().join("hold-bell");
        let release = server.root().join("release-bell");
        let requests = server.root().join("bell-requests");
        let wrapper = script_dir(&format!(
            r#"#!/bin/sh
case "$*" in
  *show-options*)
    if [ -f "{hold}" ]; then
      echo $$ >> "{requests}"
      while [ -f "{hold}" ] && [ ! -f "{release}" ]; do /bin/sleep 0.01; done
    fi
    ;;
esac
exec "{real}" "$@"
"#,
            hold = hold.display(),
            release = release.display(),
            requests = requests.display(),
            real = real_tmux(),
        ));
        (wrapper, hold, release, requests)
    }

    fn wait_picker_input_consumed(picker: &OwnedPicker) {
        let input_fd = std::os::fd::AsRawFd::as_raw_fd(&picker._slave);
        harness::wait_until(
            || {},
            || {
                let mut unread: libc::c_int = 0;
                assert_eq!(
                    unsafe {
                        libc::ioctl(input_fd, libc::FIONREAD, &mut unread as *mut libc::c_int)
                    },
                    0
                );
                unread == 0
            },
            || picker.text(),
        );
    }

    #[test]
    fn lone_escape_waits_out_a_bell_read() {
        let server = Server::new();
        let (wrapper, hold, release, requests) = held_bell_dir(&server);
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(15));
        fs::write(&hold, "hold").unwrap();
        wait_file(&requests);
        picker.write(b"\x1b");
        wait_picker_input_consumed(&picker);
        thread::sleep(IDLE_WAIT);
        assert!(
            picker.try_finished().is_none(),
            "Esc cancelled the held bell request"
        );
        fs::write(&release, "release").unwrap();
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        assert_eq!(
            fs::read_to_string(&requests).unwrap().lines().count(),
            1,
            "another bell read started before the idle Esc"
        );
        drop(client);
    }

    #[test]
    fn queued_quit_during_a_slow_bell_read_is_not_starved() {
        let server = Server::new();
        let (wrapper, hold, release, requests) = held_bell_dir(&server);
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(15));
        fs::write(&hold, "hold").unwrap();
        wait_file(&requests);
        picker.write(b"q");
        wait_picker_input_consumed(&picker);
        fs::write(&release, "release").unwrap();
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        assert_eq!(
            fs::read_to_string(&requests).unwrap().lines().count(),
            1,
            "another bell read started before the queued quit"
        );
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
        picker.write(b"/alpha\x1b[B");
        picker.wait_frame("/ alpha", Duration::from_secs(2));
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
        let _ = leave_with_escape(&mut picker, "j/k: row");
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        drop(client);
    }

    #[test]
    fn periodic_bell_runner_errors_and_cancellation_restore_once() {
        for kind in ["utf8", "spawn", "cancel"] {
            let server = Server::new();
            let trigger = server.root().join("fail-bell");
            let log = server.root().join("failed-bell-child");
            let wrapper = script_dir(&format!(
                r#"#!/bin/sh
if [ -f "{trigger}" ]; then echo $$ >> "{log}"; fi
case "$*" in
  *show-options*)
    if [ -f "{trigger}" ]; then
      trap '' TERM
      {output}
      while :; do :; done
    fi
    ;;
esac
exec "{real}" "$@"
"#,
                trigger = trigger.display(),
                log = log.display(),
                real = real_tmux(),
                output = if kind == "utf8" {
                    "printf '\\377'"
                } else {
                    ":"
                },
            ));
            let (client, tty, caller, session, window) = attach(&server);
            let mut picker =
                OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
            picker.wait_text("j/k: row", Duration::from_secs(8));
            if kind == "spawn" {
                fs::remove_file(wrapper.0.join("tmux")).unwrap();
            } else {
                fs::write(&trigger, "fail").unwrap();
                if kind == "cancel" {
                    wait_file(&log);
                    picker.write(b"\x03");
                }
            }
            let restored = picker.wait_text("\x1b[?1049l", Duration::from_secs(3));
            assert_eq!(count_bytes(restored.as_bytes(), b"\x1b[?1049l"), 1);
            // The restore sequence is written before tcsetattr. Observe the
            // terminal mode only after the picker has finished restoring it.
            harness::wait_until(
                || {},
                || picker.try_finished().is_some(),
                || restored.clone(),
            );
            let mut attrs = std::mem::MaybeUninit::<libc::termios>::uninit();
            assert_eq!(
                unsafe {
                    libc::tcgetattr(
                        std::os::fd::AsRawFd::as_raw_fd(&picker._slave),
                        attrs.as_mut_ptr(),
                    )
                },
                0
            );
            let attrs = unsafe { attrs.assume_init() };
            assert_ne!(
                attrs.c_lflag & libc::ICANON,
                0,
                "{kind} left raw mode enabled"
            );
            let (code, text, err) = picker.finish();
            assert_eq!(code, i32::from(kind != "cancel"), "{kind}: {err}\n{text}");
            if kind == "cancel" {
                assert!(err.is_empty(), "{err}");
            } else {
                assert!(err.contains("tmux-goto: "), "{kind}: {err}");
            }
            assert_eq!(count_bytes(text.as_bytes(), b"\x1b[?1049l"), 1);
            assert!(!last_frame(&text).contains("not valid UTF-8"));
            if kind != "spawn" {
                if kind == "utf8" {
                    assert!(err.contains("not valid UTF-8"), "{err}");
                }
                let pids = fs::read_to_string(&log).unwrap();
                let pids: Vec<_> = pids.lines().collect();
                assert_eq!(pids.len(), 1, "bell requests continued after failure");
                assert_reaped(pids[0].parse().unwrap());
            }
            drop(client);
        }
    }

    fn guard(server: &Server) -> tmux::WorkerGuard {
        tmux::guard_worker_server(server.socket(), &server.server_pid())
    }

    fn started_app(server: &Server) -> PickerApp {
        let session = server.display("alpha:", "#{session_id}");
        let window = server.display("alpha:0", "#{window_id}");
        let pane = server.display("alpha:0", "#{pane_id}");
        let mut app = PickerApp::from_args(PickerArgs {
            socket: server.socket().to_string(),
            client: "client".to_string(),
            session,
            window,
            pane,
        });
        app.picker_pane_id.clear();
        app.fetch()
            .unwrap_or_else(|err| panic!("fetch picker: {err}"));
        app.columns = 120;
        app.rows = 24;
        let _ = app.rendered();
        app
    }

    fn select_row(app: &mut PickerApp, kind: NodeKind, id: Option<&str>) -> NodeKey {
        let index = app
            .visible_rows
            .iter()
            .position(|row| {
                let node = &app.snapshot.nodes()[row.node_index];
                node.key.kind() == kind
                    && match id {
                        None => true,
                        Some(id) => {
                            node.session_id == id || node.window_id == id || node.pane_id == id
                        }
                    }
            })
            .unwrap_or_else(|| panic!("no {kind:?} row for {id:?}"));
        app.current_index = index as isize;
        app.selected_key().expect("selected row")
    }

    fn type_chars(app: &mut PickerApp, text: &str) {
        for ch in text.chars() {
            press(app, &ch.to_string());
        }
    }

    fn assert_rename(app: &PickerApp, text: &str, cursor: usize, selected: bool) {
        match &app.mode {
            Mode::Rename {
                text: got,
                cursor_chars,
                selected: is_selected,
                ..
            } => {
                assert_eq!(got, text, "rename text");
                assert_eq!(*cursor_chars, cursor, "rename cursor");
                assert_eq!(*is_selected, selected, "rename selection");
            }
            other => panic!("expected rename mode, got {other:?}"),
        }
    }

    fn session_name(server: &Server, session: &str) -> String {
        server.display(&format!("{session}:"), "#{session_name}")
    }

    #[test]
    fn rename_edits_scalars_cancels_and_retries_after_errors() {
        let server = Server::new();
        let _guard = guard(&server);
        let mut app = started_app(&server);
        let session = app.session.clone();
        let pane = app.pane.clone();
        let key = select_row(&mut app, NodeKind::Session, Some(&session));

        press(&mut app, "r");
        assert_rename(&app, "alpha", "alpha".chars().count(), true);
        press(&mut app, "left");
        assert_rename(&app, "alpha", 0, false);
        press(&mut app, "esc");
        assert!(matches!(app.mode, Mode::Normal));
        assert_eq!(session_name(&server, &session), "alpha");
        assert_eq!(app.selected_key(), Some(key.clone()));

        press(&mut app, "r");
        press(&mut app, "right");
        assert_rename(&app, "alpha", "alpha".chars().count(), false);
        press(&mut app, "home");
        press(&mut app, "end");
        press(&mut app, "\u{1}");
        assert_rename(&app, "alpha", 0, false);
        press(&mut app, "\u{5}");
        assert_rename(&app, "alpha", "alpha".chars().count(), false);
        press(&mut app, "esc");

        press(&mut app, "r");
        type_chars(&mut app, "e\u{0301}한");
        assert_rename(&app, "e\u{0301}한", 3, false);
        press(&mut app, "left");
        press(&mut app, "backspace");
        assert_rename(&app, "e한", 1, false);
        press(&mut app, "delete");
        assert_rename(&app, "e", 1, false);
        press(&mut app, "\u{15}");
        assert_rename(&app, "", 0, false);
        press(&mut app, "esc");
        assert_eq!(session_name(&server, &session), "alpha");

        let pane_key = select_row(&mut app, NodeKind::Pane, Some(&pane));
        press(&mut app, "r");
        assert!(matches!(app.mode, Mode::Normal));
        assert!(
            app.status_message.contains("@goto-pane-name-option"),
            "{}",
            app.status_message
        );
        assert!(app.rendered().contains("@goto-pane-name-option"));
        assert_eq!(app.selected_key(), Some(pane_key));

        let root = server.root().to_str().unwrap().to_string();
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "duplicate",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        select_row(&mut app, NodeKind::Session, Some(&session));
        press(&mut app, "r");
        type_chars(&mut app, "duplicate");
        press(&mut app, "enter");
        assert!(
            app.status_message.contains("duplicate"),
            "{}",
            app.status_message
        );
        assert_rename(&app, "duplicate", "duplicate".chars().count(), false);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 5,
                row: 5,
                released: false,
            },
            None,
        );
        assert!(app.is_rename());
        assert!(app.status_message.contains("duplicate"));
        press(&mut app, "\u{15}");
        assert_rename(&app, "", 0, false);
        assert!(
            app.status_message.contains("duplicate"),
            "Ctrl+U keeps the error: {}",
            app.status_message
        );
        press(&mut app, "enter");
        assert!(
            app.status_message.contains("empty"),
            "{}",
            app.status_message
        );
        assert_rename(&app, "", 0, false);
        type_chars(&mut app, "alpha2");
        assert!(app.status_message.is_empty(), "{}", app.status_message);
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(session_name(&server, &session), "alpha2");
        assert_eq!(app.selected_key().as_ref(), Some(&key));

        press(&mut app, "/");
        press(&mut app, "r");
        assert_eq!(app.search_query(), "r");
        assert!(!app.is_rename());
        press(&mut app, "esc");

        let victim = server.must(&[
            "new-window",
            "-d",
            "-P",
            "-F",
            "#{window_id}",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let victim_id = victim.stdout.trim().to_string();
        let mut app = started_app(&server);
        let key = select_row(&mut app, NodeKind::Window, Some(&victim_id));
        press(&mut app, "r");
        type_chars(&mut app, "missing target");
        server.must(&["kill-window", "-t", &victim_id]);
        press(&mut app, "enter");
        assert!(app.is_rename());
        assert_rename(
            &app,
            "missing target",
            "missing target".chars().count(),
            false,
        );
        assert!(!app.status_message.is_empty(), "missing-target status");
        assert_eq!(app.selected_key(), Some(key));
        assert!(matches!(press(&mut app, "ctrl-c"), Step::Exit(0)));
        assert_eq!(session_name(&server, &session), "alpha2");
    }

    #[test]
    fn rename_saves_native_names_and_keeps_the_selected_key() {
        let server = Server::new();
        let _guard = guard(&server);
        let root = server.root().to_str().unwrap().to_string();
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "beta",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let mut app = started_app(&server);
        let session = app.session.clone();
        let window = app.window.clone();
        let key = select_row(&mut app, NodeKind::Session, Some(&session));
        press(&mut app, "r");
        assert_rename(&app, "alpha", "alpha".chars().count(), true);
        let name = "zeta 한글 ' \" $HOME #{pid} ##{pid} #(printf x)";
        type_chars(&mut app, name);
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(session_name(&server, &session), name);
        assert_eq!(app.selected_key(), Some(key));
        let sessions: Vec<_> = app
            .snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Session)
            .map(|node| node.session_name.clone())
            .collect();
        assert_eq!(sessions, vec!["beta".to_string(), name.to_string()]);
        let selected = app.selected_node().expect("session row");
        assert!(selected.location.contains(name), "{}", selected.location);

        let key = select_row(&mut app, NodeKind::Window, Some(&window));
        for name in [
            ";",
            "-leading",
            "window 한글 ' \" $HOME #{pid} ##{pid} #(printf x)",
        ] {
            press(&mut app, "r");
            type_chars(&mut app, name);
            press(&mut app, "enter");
            assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
            assert_eq!(server.display(&window, "#{window_name}"), name);
            assert_eq!(app.selected_key(), Some(key.clone()));
        }
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "automatic-rename",])
                .stdout,
            "off\n"
        );
    }

    #[test]
    fn rename_saves_local_names_on_fixed_option_keys() {
        let server = Server::new();
        let _guard = guard(&server);
        let root = server.root().to_str().unwrap().to_string();
        server.must(&["set-option", "-g", "@goto-window-name-option", "@label"]);
        server.must(&["set-option", "-g", "@goto-pane-name-option", "@task"]);
        server.must(&["set-option", "-wg", "@label", "parent window"]);
        server.must(&["set-option", "-wg", "@task", "parent pane"]);
        server.must(&[
            "set-option",
            "-w",
            "-t",
            "alpha:0",
            "automatic-rename",
            "on",
        ]);
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "beta",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:"]);
        let mut app = started_app(&server);
        let window = app.window.clone();
        let pane = app.pane.clone();
        let key = select_row(&mut app, NodeKind::Window, Some(&window));
        press(&mut app, "r");
        assert_rename(&app, "", 0, true);
        match &app.mode {
            Mode::Rename { target, .. } => assert_eq!(target.label, "Window option @label"),
            other => panic!("expected rename, got {other:?}"),
        }
        server.must(&["set-option", "-g", "@goto-window-name-option", "@changed"]);
        let value = "linked 한글 #{pid}";
        type_chars(&mut app, value);
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "@label"])
                .stdout,
            format!("{value}\n")
        );
        assert_eq!(
            server
                .must(&["show-options", "-wqv", "-t", &window, "@changed"])
                .stdout,
            ""
        );
        assert_eq!(app.selected_key(), Some(key));
        let linked: Vec<_> = app
            .snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Window && node.window_id == window)
            .collect();
        assert_eq!(linked.len(), 2);
        assert!(linked.iter().all(|node| node.custom_name == value));
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "automatic-rename",])
                .stdout,
            "on\n"
        );
        assert!(app.rendered().contains(value));
        assert!(!app.snapshot.search("linked 한글").is_empty());
        press(&mut app, "r");
        press(&mut app, "backspace");
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(
            server
                .must(&["show-options", "-wqv", "-t", &window, "@label"])
                .stdout,
            ""
        );
        assert_eq!(
            server.must(&["show-options", "-wgv", "@label"]).stdout,
            "parent window\n"
        );
        assert!(app.snapshot.search("linked 한글").is_empty());

        let key = select_row(&mut app, NodeKind::Pane, Some(&pane));
        press(&mut app, "r");
        assert_rename(&app, "", 0, true);
        let sentinel = server.root().join("injected");
        let pane_value = format!(
            "pane 한글 ' \" $HOME #{{pid}} ; $(touch {})",
            sentinel.display()
        );
        type_chars(&mut app, &pane_value);
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            format!("{pane_value}\n")
        );
        assert!(!sentinel.exists());
        assert_eq!(app.selected_key(), Some(key));
        assert_eq!(
            app.snapshot
                .nodes()
                .iter()
                .filter(|node| {
                    node.key.kind() == NodeKind::Pane
                        && node.pane_id == pane
                        && node.custom_name == pane_value
                })
                .count(),
            2
        );
        press(&mut app, "r");
        press(&mut app, "\u{15}");
        press(&mut app, "enter");
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            ""
        );
    }

    #[test]
    fn rename_keeps_scroll_selection_and_surviving_bells() {
        let server = Server::new();
        let _guard = guard(&server);
        let root = server.root().to_str().unwrap().to_string();
        for index in 0..12 {
            server.must(&[
                "new-window",
                "-d",
                "-t",
                "alpha:",
                "-n",
                &format!("w{index}"),
                "-c",
                &root,
                "--",
                "sleep",
                "300",
            ]);
        }
        server.must(&[
            "split-window",
            "-t",
            "alpha:0",
            "-d",
            "-h",
            "--",
            "sleep",
            "300",
        ]);
        let mut app = started_app(&server);
        let live = app.pane.clone();
        let windows: Vec<(usize, String)> = app
            .visible_rows
            .iter()
            .enumerate()
            .filter_map(|(index, row)| {
                let node = &app.snapshot.nodes()[row.node_index];
                (node.key.kind() == NodeKind::Window).then_some((index, node.window_id.clone()))
            })
            .collect();
        let (index, _) = windows[windows.len() / 2].clone();
        let host = windows[windows.len() - 2].1.clone();
        let victim = windows[windows.len() - 1].1.clone();
        let dead = app
            .snapshot
            .nodes()
            .iter()
            .find(|node| node.key.kind() == NodeKind::Pane && node.window_id == victim)
            .expect("victim pane")
            .pane_id
            .clone();
        app.rows = 10;
        app.current_index = index as isize;
        let _ = app.rendered();
        let scroll = app.scroll_offset;
        let key = app.selected_key().expect("window");
        assert!(scroll > 0, "scroll {scroll}");
        let created = server.must(&[
            "split-window",
            "-t",
            &host,
            "-d",
            "-h",
            "-P",
            "-F",
            "#{pane_id}",
            "--",
            "sleep",
            "300",
        ]);
        let fresh = created.stdout.trim().to_string();
        server.must(&["set-option", "-s", &format!("@goto-bell-{live}"), "1"]);
        server.must(&["set-option", "-s", &format!("@goto-bell-{fresh}"), "1"]);
        server.must(&["kill-window", "-t", &victim]);
        app.pending_bells.insert(live.clone());
        app.pending_bells.insert(dead.clone());
        press(&mut app, "r");
        type_chars(&mut app, "kept-window");
        press(&mut app, "enter");
        assert!(matches!(app.mode, Mode::Normal), "{}", app.status_message);
        assert_eq!(app.selected_key(), Some(key.clone()));
        assert_eq!(app.scroll_offset, scroll);
        assert!(app.pending_bells.contains(&live));
        assert!(!app.pending_bells.contains(&dead));
        assert!(
            !app.pending_bells.contains(&fresh),
            "new pane bell is not copied onto the saved snapshot"
        );
        let read = bell::read_pending_bells(server.socket()).expect("next bell poll");
        assert!(app.replace_bells(read));
        assert!(app.pending_bells.contains(&live));
        assert!(app.pending_bells.contains(&fresh));
        assert!(!app.pending_bells.contains(&dead));
        let NodeKey::Window { window_id, .. } = key else {
            panic!("selected a window");
        };
        assert_eq!(server.display(&window_id, "#{window_name}"), "kept-window");
    }

    fn menu_message(app: &PickerApp) -> String {
        match &app.mode {
            Mode::HookMenu { message, .. } => message.clone(),
            other => panic!("expected the hook menu, got {other:?}"),
        }
    }

    #[test]
    fn hook_menu_calls_shared_functions_and_a_failure_stays_open() {
        let server = Server::new();
        let _guard = guard(&server);
        hooks::install_hooks(server.socket()).expect("install hooks");
        let mut app = started_app(&server);
        app.current_index = 2;
        app.scroll_offset = 0;
        let _ = app.rendered();
        let key = app.selected_key();
        let scroll = app.scroll_offset;
        press(&mut app, "m");
        press(&mut app, "j");
        press(&mut app, "enter");
        assert_eq!(
            menu_message(&app),
            hooks::success_message(HookAction::Remove)
        );
        assert!(!server
            .must(&["show-hooks", "-gw", "pane-bell"])
            .stdout
            .contains("[tmux-goto]"));
        assert_eq!((app.current_index, app.scroll_offset), (2, scroll));
        assert_eq!(app.selected_key(), key);
        let message = menu_message(&app);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: true,
            },
            None,
        );
        assert_eq!(menu_message(&app), message);
        app.apply_mouse(
            &Mouse {
                button: 65,
                column: 1,
                row: 1,
                released: false,
            },
            None,
        );
        match &app.mode {
            Mode::HookMenu { index, .. } => assert_eq!(*index, 1),
            other => panic!("expected menu, got {other:?}"),
        }
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: false,
            },
            None,
        );
        assert_eq!(
            menu_message(&app),
            hooks::success_message(HookAction::Install)
        );
        assert!(app.is_menu());
        assert_eq!(app.selected_key(), key);
        assert!(matches!(press(&mut app, "esc"), Step::Continue));
        assert!(matches!(app.mode, Mode::Normal));
        assert_eq!((app.current_index, app.scroll_offset), (2, scroll));

        press(&mut app, "/");
        press(&mut app, "m");
        assert_eq!(app.search_query(), "m");
        assert!(!app.is_menu());
        press(&mut app, "esc");

        press(&mut app, "m");
        let _ = server.tmux(&["kill-server"]);
        press(&mut app, "i");
        assert!(app.is_menu());
        assert!(
            menu_message(&app).starts_with("Failed:"),
            "{}",
            menu_message(&app)
        );
        let failed = menu_message(&app);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: true,
            },
            None,
        );
        assert_eq!(menu_message(&app), failed);
        app.apply_mouse(
            &Mouse {
                button: 0,
                column: 2,
                row: 4,
                released: false,
            },
            None,
        );
        assert!(app.is_menu());
        assert!(menu_message(&app).starts_with("Failed:"));
        assert!(matches!(press(&mut app, "esc"), Step::Continue));
        assert!(matches!(press(&mut app, "ctrl-c"), Step::Exit(0)));
    }

    struct TmpDir(PathBuf);

    impl Drop for TmpDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn real_tmux() -> String {
        let tmux = Command::new("which")
            .arg("tmux")
            .output()
            .expect("which tmux");
        assert!(tmux.status.success(), "which tmux");
        String::from_utf8(tmux.stdout).unwrap().trim().to_string()
    }

    fn script_dir(script: &str) -> TmpDir {
        let dir = std::env::temp_dir().join(format!(
            "tmux-goto-wrap-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .as_nanos()
        ));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("tmux");
        fs::write(&path, script).unwrap();
        let mut permissions = fs::metadata(&path).unwrap().permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(&path, permissions).unwrap();
        TmpDir(dir)
    }

    fn count_bytes(haystack: &[u8], needle: &[u8]) -> usize {
        haystack
            .windows(needle.len())
            .filter(|window| *window == needle)
            .count()
    }

    fn assert_reaped(pid: i32) {
        let rc = unsafe { libc::kill(pid, 0) };
        assert_eq!(rc, -1, "child {pid} still running");
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ESRCH)
        );
    }

    fn wait_file(path: &Path) -> String {
        let deadline = Instant::now() + Duration::from_secs(8);
        loop {
            if let Ok(text) = fs::read_to_string(path) {
                if !text.trim().is_empty() {
                    return text.trim().to_string();
                }
            }
            if Instant::now() >= deadline {
                panic!("timed out waiting for {}", path.display());
            }
            thread::sleep(Duration::from_millis(20));
        }
    }

    const WINDOW_HOOKS: [&str; 3] = ["pane-bell", "pane-exited", "window-pane-changed"];
    const SESSION_HOOKS: [&str; 7] = [
        "session-window-changed",
        "client-session-changed",
        "client-attached",
        "after-set-hook",
        "client-focus-in",
        "client-focus-out",
        "client-detached",
    ];

    fn assert_hooks_installed(server: &Server) {
        for hook in WINDOW_HOOKS {
            let text = server.must(&["show-hooks", "-gw", hook]).stdout;
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
        for hook in SESSION_HOOKS {
            let text = server.must(&["show-hooks", "-g", hook]).stdout;
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
    }

    fn assert_hooks_absent(server: &Server) {
        for hook in WINDOW_HOOKS {
            let text = server.must(&["show-hooks", "-gw", hook]).stdout;
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
        for hook in SESSION_HOOKS {
            let text = server.must(&["show-hooks", "-g", hook]).stdout;
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
    }

    #[test]
    fn pty_rename_edits_saves_and_a_failed_save_stays_open() {
        let server = Server::new();
        let pane = server.display("alpha:0", "#{pane_id}");
        server.must(&["set-option", "-g", "@goto-pane-name-option", "@task"]);
        server.must(&["set-option", "-p", "-t", &pane, "@task", "initial"]);
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker = launch_for(&server, &tty, &session, &window, &caller);
        picker.wait_text("j/k: row", Duration::from_secs(5));
        picker.wait_text("@initial", Duration::from_secs(2));
        picker.write(b"kk");
        picker.wait_frame(" | alpha\u{1b}[0m", Duration::from_secs(2));
        picker.write(b"r");
        picker.wait_text("Session name:", Duration::from_secs(2));
        picker.write(b"\x15\r");
        let failed = picker.wait_text("empty", Duration::from_secs(2));
        assert!(picker.try_finished().is_none(), "failed save exited");
        assert!(last_frame(&failed).contains("Session name:"), "{failed}");
        let _ = leave_with_escape(&mut picker, "j/k: row");
        assert_eq!(session_name(&server, &session), "alpha");
        picker.write(b"jjr");
        let opened = picker.wait_frame("Pane option @task:", Duration::from_secs(2));
        assert!(
            last_frame(&opened).contains("initial"),
            "rename did not select the current pane name"
        );
        picker.write("이름 #{pid} ' \" ;".as_bytes());
        picker.wait_text("이름 #{pid} ' \" ;", Duration::from_secs(2));
        picker.write(b"\x1b[D\x7f\x1b[C");
        picker.wait_text("이름 #{pid} ' \";", Duration::from_secs(2));
        picker.write(b"\r");
        picker.wait_frame("j/k: row", Duration::from_secs(5));
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            "이름 #{pid} ' \";\n"
        );
        picker.write(b"r");
        picker.wait_frame("Pane option @task:", Duration::from_secs(2));
        picker.write(b"cancelled");
        let restored = leave_with_escape(&mut picker, "j/k: row");
        assert!(!last_frame(&restored).contains("Pane option @task"));
        picker.write(b"/");
        picker.write("이름".as_bytes());
        picker.wait_text("/ 이름", Duration::from_secs(2));
        let _ = leave_with_escape(&mut picker, "j/k: row");
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        assert!(
            !err.contains("Goto hooks"),
            "picker printed a hook line: {err}"
        );
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            "이름 #{pid} ' \";\n"
        );
        drop(client);
    }

    #[test]
    fn pty_failed_refresh_keeps_the_previous_screen() {
        let server = Server::new();
        let session = server.display("alpha:", "#{session_id}");
        let count = server.root().join("list-count");
        let wrapper = script_dir(&format!(
            r#"#!/bin/sh
PATH="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH
joined="$*"
case "$joined" in
  *list-panes*)
    n=0
    if [ -f "{count}" ]; then
      n=$(cat "{count}")
    fi
    n=$((n + 1))
    echo "$n" > "{count}"
    if [ "$n" -ge 2 ]; then
      echo "refresh failed" >&2
      exit 1
    fi
    ;;
esac
exec "{real}" "$@"
"#,
            count = count.display(),
            real = real_tmux(),
        ));
        let (client, tty, caller, _, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(8));
        let root = server.root().to_str().unwrap().to_string();
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "gamma",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        picker.write(b"kkr");
        picker.wait_text("Session name:", Duration::from_secs(2));
        picker.write(b"zeta\r");
        let failed = picker.wait_text("Name saved; could not refresh:", Duration::from_secs(5));
        assert!(picker.try_finished().is_none(), "failed refresh exited");
        let frame = last_frame(&failed);
        assert!(frame.contains("alpha"), "{frame}");
        assert!(frame.contains("Name saved; could not refresh:"), "{frame}");
        assert!(!frame.contains("gamma"), "{frame}");
        assert!(!frame.contains("zeta"), "{frame}");
        assert_eq!(session_name(&server, &session), "zeta");
        assert!(server
            .must(&["list-sessions", "-F", "#{session_name}"])
            .stdout
            .contains("gamma"));
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        drop(client);
    }

    #[test]
    fn pty_menu_removes_reinstalls_and_keeps_other_hooks() {
        let server = Server::new();
        let pane = server.display("alpha:0", "#{pane_id}");
        hooks::install_hooks(server.socket()).expect("install hooks");
        server.must(&[
            "set-hook",
            "-g",
            "pane-bell[user]",
            "set-option -s @user-bell kept",
        ]);
        server.must(&[
            "set-hook",
            "-p",
            "-t",
            &pane,
            "pane-exited[user]",
            "display-message user-pane",
        ]);
        server.must(&[
            "bind-key",
            "-T",
            "prefix",
            "g",
            "display-message",
            "kept-key",
        ]);
        server.must(&[
            "bind-key",
            "-T",
            "prefix",
            "Tab",
            "display-message",
            "picker-binding",
        ]);
        let keys = server.must(&["list-keys", "-T", "prefix"]).stdout;
        assert!(keys.contains("picker-binding"), "{keys}");
        let (client, tty, caller, session, window) = attach(&server);
        let caller_index = pane_index(&server, &caller);
        let mut picker = launch_for(&server, &tty, &session, &window, &caller);
        picker.wait_text(
            &format!(" | alpha:0.{caller_index}"),
            Duration::from_secs(5),
        );
        picker.write(b"m");
        picker.wait_text("Goto Hooks (this server)", Duration::from_secs(2));
        picker.write(b"r");
        let removed = picker.wait_text(
            "Goto hooks removed on this server.",
            Duration::from_secs(10),
        );
        assert!(picker.try_finished().is_none(), "menu remove exited");
        assert!(
            !removed.contains("\nGoto hooks removed on this server.\n"),
            "success line was printed outside the frame"
        );
        assert_hooks_absent(&server);
        assert!(server
            .must(&["show-hooks", "-g", "pane-bell"])
            .stdout
            .contains("[user]"));
        let local = server
            .must(&["show-hooks", "-p", "-t", &pane, "pane-exited"])
            .stdout;
        assert!(local.contains("user-pane"), "{local}");
        assert!(!local.contains("[tmux-goto]"), "{local}");
        assert_eq!(server.must(&["list-keys", "-T", "prefix"]).stdout, keys);
        let returned = leave_with_escape(&mut picker, "j/k: row");
        let frame = last_frame(&returned);
        assert!(
            frame.contains(&format!(" | alpha:0.{caller_index}")),
            "{frame}"
        );
        assert!(!frame.contains("Goto Hooks"));
        picker.write(b"mi");
        picker.wait_frame(
            "Goto hooks installed on this server.",
            Duration::from_secs(10),
        );
        assert_hooks_installed(&server);
        assert_eq!(server.must(&["list-keys", "-T", "prefix"]).stdout, keys);
        let _ = leave_with_escape(&mut picker, "j/k: row");
        picker.write(b"m");
        picker.wait_frame("Goto Hooks (this server)", Duration::from_secs(2));
        picker.write(b"\x1b[<65;1;1M");
        thread::sleep(Duration::from_millis(200));
        assert_hooks_installed(&server);
        picker.write(b"\x1b[<0;2;5M");
        picker.wait_frame(
            "Goto hooks removed on this server.",
            Duration::from_secs(10),
        );
        assert_hooks_absent(&server);
        picker.write(b"\x1b[<0;2;5m");
        thread::sleep(Duration::from_millis(200));
        assert_hooks_absent(&server);
        assert!(picker.try_finished().is_none(), "mouse release exited");
        let _ = leave_with_escape(&mut picker, "j/k: row");
        picker.write(b"q");
        let (code, text, err) = picker.finish();
        assert_eq!(code, 0, "{err}\n{text}");
        assert!(!err.contains("Goto hooks"), "{err}");
        assert_eq!(server.must(&["list-keys", "-T", "prefix"]).stdout, keys);
        drop(client);
    }

    #[test]
    fn pty_queued_input_follows_a_delayed_save_and_menu() {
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
        let stamp = server.root().join("mutation-started");
        let wrapper = script_dir(&format!(
            r#"#!/bin/sh
PATH="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH
joined="$*"
case "$joined" in
  *rename-session*)
    echo start > "{stamp}"
    sleep 0.7
    ;;
  *set-hook*)
    if [ ! -f "{stamp}" ]; then
      echo start > "{stamp}"
      sleep 0.7
    fi
    ;;
esac
exec "{real}" "$@"
"#,
            stamp = stamp.display(),
            real = real_tmux(),
        ));
        let (client, tty, caller, session, window) = attach(&server);
        let caller_index = pane_index(&server, &caller);
        let other = other_pane(&server, &window, &caller);
        let other_index = pane_index(&server, &other);
        assert_ne!(caller_index, other_index);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text(
            &format!(" | alpha:0.{caller_index}"),
            Duration::from_secs(8),
        );
        let panes = server
            .must(&["list-panes", "-t", &window, "-F", "#{pane_index}"])
            .stdout;
        let mut steps = 1usize;
        let mut found = false;
        for line in panes.lines() {
            steps += 1;
            if line.trim() == other_index {
                found = true;
                break;
            }
        }
        assert!(found, "other pane {other_index} not listed:\n{panes}");
        picker.write(b"kkr");
        picker.wait_text("Session name:", Duration::from_secs(2));
        picker.write(b"queued");
        picker.write(b"\r");
        wait_file(&stamp);
        let mut queued_keys = vec![b'j'; steps];
        queued_keys.push(b'q');
        picker.write(&queued_keys);
        let (code, text, err) = picker.finish();
        assert_eq!(code, 0, "{err}\n{text}");
        assert!(
            text.contains(&format!(" | queued:0.{other_index}")),
            "queued j did not move after the save\n{}",
            last_frame(&text)
        );
        assert_eq!(session_name(&server, &session), "queued");
        drop(client);

        let _ = fs::remove_file(&stamp);
        let mut client = server.pty(&["attach", "-t", &session]);
        let (tty, caller) = client.wait_for_client(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(8));
        picker.write(b"m");
        picker.wait_text("Goto Hooks (this server)", Duration::from_secs(2));
        picker.write(b"i");
        wait_file(&stamp);
        picker.write(b"qm");
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let text = picker.text();
            if let Some(success) = text.find("Goto hooks installed on this server.") {
                let after = &text[success..];
                if let Some(list_at) = after.find("j/k: row") {
                    if after[list_at..].contains("Goto Hooks (this server)")
                        && picker.try_finished().is_none()
                    {
                        break;
                    }
                }
            }
            if Instant::now() >= deadline {
                panic!(
                    "queued menu keys were not applied in order\nfinished={:?}\n{}",
                    picker.try_finished(),
                    last_frame(&picker.text())
                );
            }
            thread::sleep(Duration::from_millis(20));
        }
        assert_hooks_installed(&server);
        let _ = leave_with_escape(&mut picker, "j/k: row");
        picker.write(b"q");
        let (code, _, err) = picker.finish();
        assert_eq!(code, 0, "{err}");
        drop(client);
    }

    #[test]
    fn cancel_during_rename_reaps_the_child_before_exit() {
        for kind in ["ctrl-c", "eof", "signal"] {
            cancel_rename(kind);
        }
    }

    fn cancel_rename(kind: &str) {
        let server = Server::new();
        let pid_file = server.root().join(format!("rename-child-{kind}"));
        let wrapper = script_dir(&format!(
            r#"#!/bin/sh
PATH="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATH
joined="$*"
case "$joined" in
  *rename-session*)
    trap '' TERM
    echo $$ > "{pid}"
    while :; do
      :
    done
    ;;
esac
exec "{real}" "$@"
"#,
            pid = pid_file.display(),
            real = real_tmux(),
        ));
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(8));
        picker.write(b"kkr");
        picker.wait_text("Session name:", Duration::from_secs(2));
        picker.write(b"\r");
        let child_pid: i32 = wait_file(&pid_file).parse().expect("child pid");
        let started = Instant::now();
        match kind {
            "ctrl-c" => picker.write(b"\x03"),
            "eof" => picker.close_input(),
            "signal" => {
                assert_eq!(
                    unsafe { libc::kill(picker.child.id() as i32, libc::SIGTERM) },
                    0
                );
            }
            other => panic!("unknown cancel {other}"),
        }
        let (code, text, err) = picker.finish();
        let elapsed = started.elapsed();
        assert_eq!(code, 0, "{kind}: {err}\n{text}");
        assert!(
            elapsed >= Duration::from_millis(200),
            "{kind} exited before the child was forced: {elapsed:?}"
        );
        assert!(elapsed < Duration::from_secs(5), "{kind} hung: {elapsed:?}");
        assert_reaped(child_pid);
        assert_eq!(session_name(&server, &session), "alpha");
        if kind != "eof" {
            assert_eq!(
                count_bytes(text.as_bytes(), b"\x1b[?1049h"),
                1,
                "{kind} enter sequence\n{text}"
            );
            assert_eq!(
                count_bytes(text.as_bytes(), b"\x1b[?1049l"),
                1,
                "{kind} restore sequence\n{text}"
            );
        }
        drop(client);
    }

    /// A runner failure restores the terminal and must end the picker. A
    /// finished tmux command with a non-zero status stays on screen.
    #[test]
    fn pty_runner_utf8_exits_and_command_failure_stays_open() {
        for kind in ["rename", "menu"] {
            runner_utf8_exits(kind);
        }
        command_failure_stays_open("rename");
        command_failure_stays_open("menu");
    }

    fn mutation_wrapper(pattern: &str, body: &str) -> TmpDir {
        script_dir(&format!(
            r#"#!/bin/sh
joined="$*"
case "$joined" in
  {pattern})
    {body}
    ;;
esac
exec "{real}" "$@"
"#,
            pattern = pattern,
            body = body,
            real = real_tmux(),
        ))
    }

    fn runner_utf8_exits(kind: &str) {
        let server = Server::new();
        let pattern = mutation_pattern(kind);
        let wrapper = mutation_wrapper(&pattern, "printf '\\377'\n    exit 0");
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(8));
        picker.write(mutation_keys(kind));
        let (code, text, err) = picker.finish();
        assert_eq!(code, 1, "{kind}: {err}\n{text}");
        assert!(
            err.contains("tmux-goto: ") && err.contains("not valid UTF-8"),
            "{kind} stderr: {err}"
        );
        assert!(
            !text.contains("not valid UTF-8"),
            "{kind} painted the runner failure\n{text}"
        );
        assert_eq!(
            count_bytes(text.as_bytes(), b"\x1b[?1049h"),
            1,
            "{kind} enter sequence\n{text}"
        );
        assert_eq!(
            count_bytes(text.as_bytes(), b"\x1b[?1049l"),
            1,
            "{kind} restore sequence\n{text}"
        );
        drop(client);
    }

    fn command_failure_stays_open(kind: &str) {
        let server = Server::new();
        let pattern = mutation_pattern(kind);
        let wrapper = mutation_wrapper(&pattern, "echo 'target unavailable' >&2\n    exit 1");
        let (client, tty, caller, session, window) = attach(&server);
        let mut picker =
            OwnedPicker::launch(&server, &tty, &session, &window, &caller, Some(&wrapper.0));
        picker.wait_text("j/k: row", Duration::from_secs(8));
        let keys = mutation_keys(kind);
        picker.write(&keys[..keys.len() - 1]);
        let failed = picker.wait_frame("target unavailable", Duration::from_secs(5));
        assert!(
            picker.try_finished().is_none(),
            "{kind} command failure exited"
        );
        let frame = last_frame(&failed);
        assert!(frame.contains("target unavailable"), "{frame}");
        assert_eq!(
            count_bytes(failed.as_bytes(), b"\x1b[?1049l"),
            0,
            "{failed}"
        );
        match kind {
            "rename" => {
                assert!(frame.contains("j/k: row"), "{frame}");
                assert!(!frame.contains("Session name:"), "{frame}");
                assert!(frame.contains("alpha"), "{frame}");
            }
            "menu" => {
                assert!(frame.contains("Goto Hooks (this server)"), "{frame}");
                assert!(frame.contains("Failed:"), "{frame}");
                let _ = leave_with_escape(&mut picker, "j/k: row");
            }
            other => panic!("unknown mutation {other}"),
        }
        picker.write(b"q");
        let (code, text, err) = picker.finish();
        assert_eq!(code, 0, "{kind}: {err}\n{text}");
        assert_eq!(
            count_bytes(text.as_bytes(), b"\x1b[?1049l"),
            1,
            "{kind} restore sequence\n{text}"
        );
        drop(client);
    }

    fn mutation_pattern(kind: &str) -> String {
        match kind {
            "rename" => "*'#{session_name}'*".to_string(),
            "menu" => "*set-hook*".to_string(),
            other => panic!("unknown mutation {other}"),
        }
    }

    fn mutation_keys(kind: &str) -> &'static [u8] {
        match kind {
            // The trailing q would quit or close a menu if the picker kept reading.
            "rename" => b"kkrq",
            "menu" => b"miq",
            other => panic!("unknown mutation {other}"),
        }
    }
}
