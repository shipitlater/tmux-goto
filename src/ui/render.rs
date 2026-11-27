//! Build one picker frame from a snapshot, visible rows, and a bell set.
//!
//! Rendering does not change the selection, scroll, or bell set. Input cursor
//! offsets are Unicode scalar indexes. The caller corrects the viewport with
//! [`fit_viewport`] when the screen size changes.

use std::collections::HashSet;

use crate::text::{
    abbreviate_path, char_width, format_title_display, sanitize_text, string_width,
    truncate_to_width, truncate_with_ellipsis,
};
use crate::tree::{full_tree_rows, Node, NodeKey, NodeKind, VisibleRow};

pub const MIN_COLUMNS: i32 = 40;
pub const MIN_ROWS: i32 = 10;

const NORMAL_GUIDE: &str = "j/k: row | J/K: window | m: hooks | h/l: session | r: rename | /: search | Enter: move | q/Esc: quit";
const RENAME_GUIDE: &str = "Enter: save | Esc: cancel | Left/Right: edit | Ctrl+U: clear";
const SEARCH_GUIDE: &str =
    "Up/Down: move | Left/Right: edit | Ctrl+U/K: delete | Enter: move | Esc: cancel";
const SEARCH_PROMPT: &str = "/ search windows and panes";
const EMPTY_MATCHES: &str = "  No matches";
const BELL_MARK: &str = "[!]";
const BELL_DETAIL: &str = "Bell: pending";
const PATH_GAP: usize = 5;

/// One live name-storage location. The renderer reads `label` only.
///
/// Looking up and saving the option are separate steps.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RenameTarget {
    pub scope: String,
    pub target_id: String,
    pub option: String,
    pub label: String,
    pub value: String,
}

/// Exclusive picker mode. Rendering draws the variant it is given.
///
/// `Search.saved_key` and `Search.saved_scroll` are kept for the event loop.
/// This module does not read them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Mode {
    Normal,
    Search {
        query: String,
        cursor_chars: usize,
        saved_key: Option<NodeKey>,
        saved_scroll: usize,
    },
    Rename {
        target: RenameTarget,
        text: String,
        cursor_chars: usize,
        selected: bool,
    },
    HookMenu {
        index: usize,
        message: String,
    },
}

/// True when the tty is large enough to draw the picker.
pub fn screen_is_usable(columns: i32, rows: i32) -> bool {
    columns >= MIN_COLUMNS && rows >= MIN_ROWS
}

/// Tree rows left after the header, two detail rows, and the key guide.
pub fn list_height(rows: i32) -> i32 {
    if rows <= 4 {
        1
    } else {
        rows - 4
    }
}

/// Clamp the selection and scroll it into the visible list.
///
/// Returns `(-1, 0)` when there are no rows. Growing the screen does not pull
/// the scroll offset back while the selection is already visible.
pub fn fit_viewport(
    node_count: usize,
    current_index: isize,
    scroll_offset: usize,
    rows: i32,
) -> (isize, usize) {
    if node_count == 0 {
        return (-1, 0);
    }
    let height = list_height(rows) as usize;
    let last = (node_count - 1) as isize;
    let current = current_index.clamp(0, last);
    let current_index = current as usize;
    let scroll_offset = if current_index < scroll_offset {
        current_index
    } else if current_index >= scroll_offset.saturating_add(height) {
        current_index + 1 - height
    } else {
        scroll_offset
    };
    (current, scroll_offset)
}

/// Borrowed inputs for one frame.
///
/// `nodes` is the snapshot node slice. `rows` is the list to draw, and each
/// row's `node_index` refers to `nodes`. `current_index` and `scroll_offset`
/// refer to `rows`. Label width uses the full-tree connectors of `nodes`.
/// A drawn row whose node that walk omitted is measured with its own
/// connector. A pane row shows `[!]` and `Bell: pending` only when its pane
/// id is in `pending_bells`.
#[derive(Clone, Copy, Debug)]
pub struct RenderInput<'a> {
    pub nodes: &'a [Node],
    pub rows: &'a [VisibleRow],
    pub pending_bells: &'a HashSet<String>,
    pub mode: &'a Mode,
    pub current_index: isize,
    pub scroll_offset: usize,
    /// Replaces the selection summary when it is not empty.
    pub status_message: &'a str,
}

/// Return the full frame, including cursor control.
pub fn render_screen(input: &RenderInput<'_>, columns: i32, screen_rows: i32) -> String {
    let RenderInput {
        nodes,
        rows,
        pending_bells,
        mode,
        current_index,
        scroll_offset,
        status_message,
    } = *input;
    if !screen_is_usable(columns, screen_rows) {
        let message = truncate_to_width(
            &format!("Need at least {MIN_COLUMNS}x{MIN_ROWS} (current {columns}x{screen_rows})"),
            columns,
        );
        return format!("\u{1b}[H\u{1b}[2J{message}");
    }

    if let Mode::HookMenu { index, message } = mode {
        return hook_menu(*index, message, columns, screen_rows);
    }

    let columns_u = columns as usize;
    let height = list_height(screen_rows) as usize;
    let mut buffer = String::from("\u{1b}[?25l\u{1b}[H");
    let (heading, cursor_column) = header(rows, mode, columns);
    buffer.push_str(&heading);

    let show_flags = columns > 60;
    let show_process = columns > 45;
    let max_label_width = max_label_width(nodes, rows, show_process, show_flags);
    let (label_width, path_width) = layout_widths(columns_u, max_label_width);

    if rows.is_empty() {
        let line = truncate_to_width(EMPTY_MATCHES, columns);
        buffer.push_str(&format!("\u{1b}[33m{line}\u{1b}[0m\u{1b}[K\r\n"));
        for _ in 0..(height - 1) {
            buffer.push_str("\u{1b}[K\r\n");
        }
    } else {
        for row_index in 0..height {
            let node_index = scroll_offset + row_index;
            if node_index < rows.len() {
                let selected = current_index >= 0 && node_index == current_index as usize;
                buffer.push_str(&node_line(
                    nodes,
                    &rows[node_index],
                    mode,
                    pending_bells,
                    selected,
                    LineLayout {
                        show_process,
                        show_flags,
                        label_width,
                        path_width,
                        columns: columns_u,
                    },
                ));
            } else {
                buffer.push_str("\u{1b}[K\r\n");
            }
        }
    }

    let (detail_status, detail_path) = detail(nodes, rows, pending_bells, current_index, columns);
    let status_text = if status_message.is_empty() {
        detail_status
    } else {
        truncate_with_ellipsis(&sanitize_text(status_message), columns)
    };
    let path_text = abbreviate_path(&sanitize_text(&detail_path), columns);
    buffer.push_str(&format!("\u{1b}[34m{status_text}\u{1b}[0m\u{1b}[K\r\n"));
    buffer.push_str(&format!("\u{1b}[90m{path_text}\u{1b}[0m\u{1b}[K\r\n"));

    let guide = match mode {
        Mode::Rename { .. } => RENAME_GUIDE,
        Mode::Search { .. } => SEARCH_GUIDE,
        Mode::Normal | Mode::HookMenu { .. } => NORMAL_GUIDE,
    };
    let guide = truncate_to_width(guide, columns);
    buffer.push_str(&format!("\u{1b}[90m{guide}\u{1b}[0m\u{1b}[K"));
    if let Some(cursor_column) = cursor_column {
        buffer.push_str(&format!("\u{1b}[1;{cursor_column}H\u{1b}[?25h"));
    } else {
        buffer.push_str("\u{1b}[?25l");
    }
    buffer
}

fn gutter_width() -> usize {
    string_width(BELL_MARK)
}

/// Widest tree label. Full-tree connectors win for nodes the walk includes.
/// A drawn row whose node was omitted, such as a one-pane slice, is measured
/// with that row's connector.
fn max_label_width(
    nodes: &[Node],
    rows: &[VisibleRow],
    show_process: bool,
    show_flags: bool,
) -> usize {
    let mut covered = HashSet::new();
    let mut widths = Vec::new();
    for row in full_tree_rows(nodes) {
        covered.insert(row.node_index);
        widths.push(label_span(
            &nodes[row.node_index],
            &row.tree_index,
            show_process,
            show_flags,
        ));
    }
    for row in rows {
        if covered.contains(&row.node_index) {
            continue;
        }
        widths.push(label_span(
            &nodes[row.node_index],
            &row.tree_index,
            show_process,
            show_flags,
        ));
    }
    widths.into_iter().max().unwrap_or(16)
}

fn label_span(node: &Node, tree_index: &str, show_process: bool, show_flags: bool) -> usize {
    let (main, auxiliary) = format_node_label(node, tree_index, show_process, show_flags);
    string_width(&format!("{main}{auxiliary}"))
}

fn layout_widths(columns: usize, max_label_width: usize) -> (usize, usize) {
    let min_path_width = if columns >= 80 { 24 } else { 12 };
    let gutter = gutter_width();
    let available_extra =
        columns.saturating_sub(gutter + max_label_width + PATH_GAP + min_path_width);
    // Same 30% split as the Python renderer. Column counts stay inside f64's exact integers.
    let shift = (available_extra as f64 * 0.30) as usize;
    let target_label_width = max_label_width + shift;
    let label_cap = columns.saturating_sub(gutter + PATH_GAP + min_path_width);
    let label_width = target_label_width.min(52).min(label_cap);
    let path_width = 68.min(columns.saturating_sub(label_width + gutter + PATH_GAP));
    (label_width, path_width)
}

fn format_node_label(
    node: &Node,
    tree_index: &str,
    show_process: bool,
    show_flags: bool,
) -> (String, String) {
    let mut main = format!("{tree_index} {name}", name = node.main_name);
    if node.key.kind() == NodeKind::Window && node.is_active_window {
        main.push_str(" *");
    }
    let auxiliary = if matches!(node.key.kind(), NodeKind::Session | NodeKind::Window) {
        format!(" · {}", node.count_or_path)
    } else {
        let mut auxiliary = String::new();
        if show_flags {
            let mut flags = String::new();
            if node.is_zoomed {
                flags.push('Z');
            }
            if node.is_sync {
                flags.push('S');
            }
            if !flags.is_empty() {
                auxiliary.push_str(&format!(" [{flags}]"));
            }
        }
        if show_process && !node.show_process.is_empty() {
            auxiliary.push_str(&format!(
                " · {}",
                truncate_with_ellipsis(&node.show_process, 15)
            ));
        }
        auxiliary
    };
    (main, auxiliary)
}

fn header(rows: &[VisibleRow], mode: &Mode, columns: i32) -> (String, Option<usize>) {
    let (text, cursor) = match mode {
        Mode::Rename {
            target,
            text,
            cursor_chars,
            selected,
        } => {
            let prompt = format!("{}: ", truncate_with_ellipsis(&target.label, columns / 2));
            let (text, cursor) = input_header(&prompt, text, *cursor_chars, *selected, columns);
            (text, Some(cursor))
        }
        Mode::Search {
            query,
            cursor_chars,
            ..
        } => {
            let (text, cursor) = search_header(rows, query, *cursor_chars, columns);
            (text, Some(cursor))
        }
        Mode::Normal | Mode::HookMenu { .. } => (truncate_to_width(SEARCH_PROMPT, columns), None),
    };
    (format!("\u{1b}[90m{text}\u{1b}[0m\u{1b}[K\r\n"), cursor)
}

fn search_header(
    rows: &[VisibleRow],
    query: &str,
    cursor_chars: usize,
    columns: i32,
) -> (String, usize) {
    let (mut left, cursor) = input_header("/ ", query, cursor_chars, false, columns);
    if query.is_empty() {
        return (left, cursor);
    }
    let direct_count = rows.iter().filter(|row| row.is_direct_match).count();
    let right = if direct_count == 1 {
        format!("{direct_count} match")
    } else {
        format!("{direct_count} matches")
    };
    let left_width = string_width(&left);
    let right_width = string_width(&right);
    if left_width + 1 + right_width <= columns as usize {
        left.push_str(&" ".repeat(columns as usize - left_width - right_width));
        left.push_str(&right);
    }
    (left, cursor)
}

fn input_header(
    prompt: &str,
    text: &str,
    cursor_chars: usize,
    selected: bool,
    columns: i32,
) -> (String, usize) {
    let prompt_width = string_width(prompt);
    let available = (columns - prompt_width as i32 - 1).max(0);
    let cursor_byte = text
        .char_indices()
        .nth(cursor_chars)
        .map_or(text.len(), |(byte, _)| byte);
    let (before, after) = text.split_at(cursor_byte);
    let before = sanitize_text(before);
    let after = sanitize_text(after);
    let mut before_width = string_width(&before);
    let mut start = 0;
    for ch in before.chars() {
        if before_width <= available as usize {
            break;
        }
        before_width -= char_width(ch);
        start += ch.len_utf8();
    }
    let mut value = truncate_to_width(&format!("{}{after}", &before[start..]), available);
    if selected {
        value = format!("\u{1b}[7m{value}\u{1b}[27m");
    }
    let cursor_column = prompt_width + before_width + 1;
    (format!("{prompt}{value}"), cursor_column)
}

fn detail(
    nodes: &[Node],
    rows: &[VisibleRow],
    pending_bells: &HashSet<String>,
    current_index: isize,
    columns: i32,
) -> (String, String) {
    if current_index < 0 {
        return (String::new(), String::new());
    }
    let Some(row) = rows.get(current_index as usize) else {
        return (String::new(), String::new());
    };
    let current = &nodes[row.node_index];
    let separator = " | ";
    let mut fields = [
        format_title_display(&current.custom_name, &current.original_name),
        sanitize_text(&current.process),
        sanitize_text(&current.location),
    ]
    .into_iter()
    .filter(|field| !field.is_empty())
    .collect::<Vec<_>>();
    let mut remaining = columns as usize - separator.len() * fields.len().saturating_sub(1);
    for (index, field) in fields.iter_mut().enumerate().rev() {
        // Fit the location first, leaving a column for each field to its left.
        let width = remaining - index;
        if string_width(field) > width {
            *field = truncate_with_ellipsis(field, width as i32);
        }
        remaining -= string_width(field);
    }
    let mut status = fields.join(separator);
    if current.key.kind() == NodeKind::Pane
        && pending_bells.contains(&current.pane_id)
        && remaining >= separator.len() + BELL_DETAIL.len()
    {
        status.push_str(separator);
        status.push_str(BELL_DETAIL);
    }
    (status, current.path.clone())
}

struct LineLayout {
    show_process: bool,
    show_flags: bool,
    label_width: usize,
    path_width: usize,
    columns: usize,
}

fn node_line(
    nodes: &[Node],
    row: &VisibleRow,
    mode: &Mode,
    pending_bells: &HashSet<String>,
    is_selected: bool,
    layout: LineLayout,
) -> String {
    let LineLayout {
        show_process,
        show_flags,
        label_width,
        path_width,
        columns,
    } = layout;
    let node = &nodes[row.node_index];
    let kind = node.key.kind();
    let (raw_main, raw_auxiliary) =
        format_node_label(node, &row.tree_index, show_process, show_flags);
    let main = if kind == NodeKind::Window && node.is_active_window {
        let stem = raw_main.strip_suffix(" *").unwrap_or(&raw_main);
        format!("{} *", truncate_with_ellipsis(stem, label_width as i32 - 2))
    } else {
        truncate_with_ellipsis(&raw_main, label_width as i32)
    };
    let auxiliary_width = label_width as i32 - string_width(&main) as i32;
    let auxiliary = if auxiliary_width >= 5 {
        truncate_with_ellipsis(&raw_auxiliary, auxiliary_width)
    } else {
        String::new()
    };
    let gutter = gutter(node, pending_bells);
    let path = if kind == NodeKind::Pane {
        abbreviate_path(&node.count_or_path, path_width as i32)
    } else {
        String::new()
    };
    let padding = if path.is_empty() {
        String::new()
    } else {
        let used = string_width(&format!("{main}{auxiliary}"));
        " ".repeat(label_width + PATH_GAP - used)
    };
    let plain_line = format!("{gutter}{main}{auxiliary}{padding}{path}");
    let is_search = matches!(mode, Mode::Search { .. });
    let is_bold = !is_search
        && (kind == NodeKind::Session
            || (kind == NodeKind::Pane && node.is_active_window && node.is_active_pane));
    let line = if is_selected {
        let main_part = if is_bold {
            format!("\u{1b}[1m{main}\u{1b}[22m")
        } else {
            main
        };
        let trailing = " ".repeat(columns.saturating_sub(string_width(&plain_line)));
        format!("\u{1b}[7m{gutter}{main_part}{auxiliary}{padding}{path}{trailing}\u{1b}[0m")
    } else {
        let main_style = match kind {
            NodeKind::Session if is_bold => "\u{1b}[1;34m",
            NodeKind::Session => "\u{1b}[34m",
            NodeKind::Window => "\u{1b}[36m",
            NodeKind::Pane if is_bold => "\u{1b}[1m",
            NodeKind::Pane => "",
        };
        format!(
            "{gutter}{main_style}{main}\u{1b}[0m\u{1b}[90m{auxiliary}\u{1b}[0m{padding}\u{1b}[90m{path}\u{1b}[0m"
        )
    };
    format!("{line}\u{1b}[K\r\n")
}

fn gutter(node: &Node, pending_bells: &HashSet<String>) -> String {
    if node.key.kind() == NodeKind::Pane && pending_bells.contains(&node.pane_id) {
        BELL_MARK.to_string()
    } else {
        " ".repeat(gutter_width())
    }
}

fn hook_menu(index: usize, message: &str, columns: i32, screen_rows: i32) -> String {
    let mut lines = vec![
        "Goto Hooks (this server)".to_string(),
        String::new(),
        "Applies to every pane on this server.".to_string(),
    ];
    for (item, label) in ["Install Goto Hooks [i]", "Remove Goto Hooks [r]"]
        .into_iter()
        .enumerate()
    {
        let mut text = truncate_to_width(&format!("  {label}"), columns);
        if item == index {
            text = format!("\u{1b}[7m{text}\u{1b}[0m");
        }
        lines.push(text);
    }
    lines.extend([
        String::new(),
        sanitize_text(message),
        "Reload or picker use may register hooks again.".to_string(),
        "Up/Down: select | Enter: run | Esc: back".to_string(),
    ]);
    let screen_rows = screen_rows as usize;
    if lines.len() < screen_rows {
        lines.resize(screen_rows, String::new());
    }
    let body = lines
        .into_iter()
        .map(|line| format!("{}\u{1b}[K", truncate_to_width(&line, columns)))
        .collect::<Vec<_>>()
        .join("\r\n");
    format!("\u{1b}[?25l\u{1b}[H\u{1b}[2J{body}")
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use super::{
        fit_viewport, render_screen, screen_is_usable, Mode, RenameTarget, RenderInput,
        MIN_COLUMNS, MIN_ROWS,
    };
    use crate::text::string_width;
    use crate::tree::{build_snapshot, Node, NodeKey, NodeKind, RawPaneRecord, VisibleRow};

    fn base_node() -> Node {
        Node {
            key: NodeKey::Pane {
                session_id: "$1".to_string(),
                window_id: "@1".to_string(),
                pane_id: "%1".to_string(),
            },
            session_id: "$1".to_string(),
            session_name: "alpha".to_string(),
            window_id: "@1".to_string(),
            window_index: 0,
            pane_id: "%1".to_string(),
            pane_index: 0,
            target: "$1:@1.%1".to_string(),
            target_pane_id: "%1".to_string(),
            display_name: "sleep".to_string(),
            original_name: "title".to_string(),
            process: "sleep".to_string(),
            path: "/tmp/short".to_string(),
            location: "alpha:0.0".to_string(),
            is_active_window: true,
            is_active_pane: true,
            main_name: "sleep".to_string(),
            is_current_location: false,
            is_zoomed: false,
            is_sync: false,
            show_process: String::new(),
            count_or_path: "/tmp/short".to_string(),
            custom_name: String::new(),
        }
    }

    fn row(index: usize, tree_index: &str, direct: bool) -> VisibleRow {
        VisibleRow {
            node_index: index,
            tree_index: tree_index.to_string(),
            is_direct_match: direct,
        }
    }

    fn kind(node: &mut Node, kind: NodeKind, pane_id: &str) {
        node.pane_id = pane_id.to_string();
        node.key = match kind {
            NodeKind::Session => NodeKey::Session {
                session_id: node.session_id.clone(),
            },
            NodeKind::Window => NodeKey::Window {
                session_id: node.session_id.clone(),
                window_id: node.window_id.clone(),
            },
            NodeKind::Pane => NodeKey::Pane {
                session_id: node.session_id.clone(),
                window_id: node.window_id.clone(),
                pane_id: pane_id.to_string(),
            },
        };
    }

    fn bells(ids: &[&str]) -> HashSet<String> {
        ids.iter().map(|id| (*id).to_string()).collect()
    }

    #[allow(clippy::too_many_arguments)]
    fn draw(
        nodes: &[Node],
        rows: &[VisibleRow],
        pending: &HashSet<String>,
        mode: &Mode,
        current: isize,
        scroll: usize,
        columns: i32,
        screen_rows: i32,
    ) -> String {
        render_screen(
            &RenderInput {
                nodes,
                rows,
                pending_bells: pending,
                mode,
                current_index: current,
                scroll_offset: scroll,
                status_message: "",
            },
            columns,
            screen_rows,
        )
    }

    fn normal() -> Mode {
        Mode::Normal
    }

    fn searching(query: &str) -> Mode {
        Mode::Search {
            query: query.to_string(),
            cursor_chars: query.chars().count(),
            saved_key: None,
            saved_scroll: 0,
        }
    }

    fn renaming(text: &str, cursor: usize) -> Mode {
        Mode::Rename {
            target: RenameTarget {
                scope: "pane".to_string(),
                target_id: "%1".to_string(),
                option: "@label".to_string(),
                label: "Pane option @label".to_string(),
                value: String::new(),
            },
            text: text.to_string(),
            cursor_chars: cursor,
            selected: true,
        }
    }

    fn plain_lines(frame: &str) -> Vec<String> {
        let mut lines = Vec::new();
        let mut line = String::new();
        let mut chars = frame.chars().peekable();
        while let Some(ch) = chars.next() {
            if ch == '\u{1b}' {
                if chars.peek() == Some(&'[') {
                    chars.next();
                    for next in chars.by_ref() {
                        if next.is_ascii_alphabetic() || next == '~' {
                            break;
                        }
                    }
                }
                continue;
            }
            if ch == '\r' {
                continue;
            }
            if ch == '\n' {
                lines.push(std::mem::take(&mut line));
                continue;
            }
            line.push(ch);
        }
        if !line.is_empty() {
            lines.push(line);
        }
        lines
    }

    fn one_pane() -> (Vec<Node>, Vec<VisibleRow>) {
        (vec![base_node()], vec![row(0, "0.0:", true)])
    }

    #[test]
    fn viewport_follows_the_selection_and_resize() {
        assert!(!screen_is_usable(39, 10));
        assert!(!screen_is_usable(40, 9));
        assert!(screen_is_usable(40, 10));
        assert_eq!(MIN_COLUMNS, 40);
        assert_eq!(MIN_ROWS, 10);
        assert_eq!(fit_viewport(0, 3, 1, 10), (-1, 0));
        assert_eq!(fit_viewport(11, 0, 0, 10), (0, 0));
        assert_eq!(fit_viewport(11, 10, 0, 10), (10, 5));
        assert_eq!(fit_viewport(11, 4, 5, 10), (4, 4));
        assert_eq!(fit_viewport(11, 5, 5, 10), (5, 5));
        // A shorter screen pulls the last row into view. A taller screen
        // leaves an offset that already shows the selection.
        assert_eq!(fit_viewport(11, 10, 0, 24), (10, 0));
        assert_eq!(fit_viewport(11, 5, 5, 24), (5, 5));
    }

    #[test]
    fn size_boundary_narrow_layout_hangul_and_cursor() {
        let (nodes, rows) = one_pane();
        let none = HashSet::new();
        let tiny = draw(&nodes, &rows, &none, &normal(), 0, 0, 39, 10);
        assert_eq!(tiny, include_str!("testdata/tiny_39x10.frame"));
        assert!(tiny.contains("Need at least 40x10 (current 39x10)"));
        assert!(!tiny.contains("j/k: row"));

        let short = draw(&nodes, &rows, &none, &normal(), 0, 0, 40, 9);
        assert_eq!(short, include_str!("testdata/short_40x9.frame"));
        assert!(short.contains("Need at least 40x10 (current 40x9)"));

        let bounded = draw(&nodes, &rows, &none, &normal(), 0, 0, 40, 10);
        assert_eq!(bounded, include_str!("testdata/bounded_40x10.frame"));
        assert!(bounded.contains("j/k: row"));
        assert!(bounded.contains("title | sleep | alpha:0.0"));
        assert!(plain_lines(&bounded).last().unwrap().contains("m: hooks"));
        assert_eq!(bounded.matches("m: hooks").count(), 1);
        assert!(!bounded.contains("Need at least"));
        assert!(bounded.ends_with("\u{1b}[?25l"));

        let detailed = draw(&nodes, &rows, &none, &normal(), 0, 0, 80, 12);
        assert_eq!(detailed, include_str!("testdata/detailed_80x12.frame"));

        let mut flags = base_node();
        flags.show_process = "nginx".to_string();
        flags.is_zoomed = true;
        flags.is_sync = true;
        let flag_nodes = vec![flags];
        let flag_rows = vec![row(0, "0.0:", true)];
        let narrow = draw(&flag_nodes, &flag_rows, &none, &normal(), 0, 0, 40, 12);
        assert_eq!(narrow, include_str!("testdata/flags_40x12.frame"));
        assert!(!narrow.contains("nginx"));
        assert!(!narrow.contains("[ZS]"));
        assert!(narrow.contains("title | sleep | alpha:0.0"));
        let medium = draw(&flag_nodes, &flag_rows, &none, &normal(), 0, 0, 50, 12);
        assert_eq!(medium, include_str!("testdata/flags_50x12.frame"));
        assert!(medium.contains("nginx"));
        assert!(!medium.contains("[ZS]"));
        let wide = draw(&flag_nodes, &flag_rows, &none, &normal(), 0, 0, 80, 12);
        assert_eq!(wide, include_str!("testdata/flags_80x12.frame"));
        assert!(wide.contains("nginx"));
        assert!(wide.contains("[ZS]"));
        assert!(wide.contains("\u{1b}[7m"));

        let hangul = "가나다라마바사아자차카타파하";
        let long_path = format!("/Users/hyogeun/Library/macOS/{}Setup", "dir/".repeat(8));
        let mut wide_name = base_node();
        wide_name.main_name = hangul.to_string();
        wide_name.display_name = hangul.to_string();
        wide_name.original_name = hangul.to_string();
        wide_name.count_or_path = long_path.clone();
        wide_name.path = long_path.clone();
        let wide_nodes = vec![wide_name];
        let wide_rows = vec![row(0, "0.0:", true)];
        let fitted = draw(&wide_nodes, &wide_rows, &none, &normal(), 0, 0, 40, 12);
        assert_eq!(fitted, include_str!("testdata/path_hangul_40x12.frame"));
        assert!(!fitted.contains(hangul));
        assert!(fitted.contains('…'));
        assert!(fitted.contains("Setup"));
        assert!(fitted.contains("… | sleep | alpha:0.0"));
        assert!(!fitted.contains(&long_path));
        let tree_line = fitted
            .split("\r\n")
            .find(|line| line.contains("가나다"))
            .expect("abbreviated hangul label");
        assert!(tree_line.contains("…/"));

        let mut short_name = base_node();
        short_name.main_name = "한글".to_string();
        short_name.display_name = "한글".to_string();
        let short_nodes = vec![short_name];
        let short_rows = vec![row(0, "0.0:", true)];
        let hangul_frame = draw(&short_nodes, &short_rows, &none, &normal(), 0, 0, 80, 12);
        assert_eq!(
            hangul_frame,
            include_str!("testdata/hangul_name_80x12.frame")
        );
        assert!(hangul_frame.contains("한글"));

        let query = searching("한");
        let frame = draw(&nodes, &rows, &none, &query, 0, 0, 80, 24);
        assert_eq!(frame, include_str!("testdata/search_cursor_80x24.frame"));
        let column = 1 + string_width("/ 한");
        assert!(frame.ends_with(&format!("\u{1b}[1;{column}H\u{1b}[?25h")));

        let mut long_query = searching(&format!("start{}끝", "한".repeat(80)));
        let scrolled = draw(&nodes, &rows, &none, &long_query, 0, 0, 40, 12);
        assert_eq!(scrolled, include_str!("testdata/search_cursor_40x12.frame"));
        assert!(scrolled.ends_with("\u{1b}[1;39H\u{1b}[?25h"));

        if let Mode::Search { cursor_chars, .. } = &mut long_query {
            *cursor_chars = 0;
        }
        let at_start = draw(&nodes, &rows, &none, &long_query, 0, 0, 40, 12);
        assert!(plain_lines(&at_start)[0].starts_with("/ start"));
        assert!(at_start.ends_with("\u{1b}[1;3H\u{1b}[?25h"));

        let mut second = base_node();
        kind(&mut second, NodeKind::Pane, "%2");
        let pair = vec![base_node(), second];
        let pair_rows = vec![row(0, "0.0:", true), row(1, "0.0:", true)];
        let unchanged = draw(&pair, &pair_rows, &none, &normal(), 9, 0, 40, 10);
        assert_eq!(unchanged, include_str!("testdata/unselected_40x10.frame"));
        assert!(!unchanged.contains("\u{1b}[7m"));
    }

    #[test]
    fn search_count_ancestors_and_reverse_selection() {
        let mut session = base_node();
        kind(&mut session, NodeKind::Session, "%1");
        session.main_name = "alpha".to_string();
        session.display_name = "alpha".to_string();
        session.count_or_path = "3 windows".to_string();
        session.original_name = "alpha".to_string();
        session.location = "alpha".to_string();
        session.custom_name.clear();
        session.path = "/private/var/folders/yy/gyqdfvb11qq2pc5dcwq038dm0000gn/T/tmux-goto-baseline-bhvqfpv5/paths/short".to_string();

        let mut window = base_node();
        kind(&mut window, NodeKind::Window, "%1");
        window.main_name = "@  spaced  name  ".to_string();
        window.display_name = "  spaced  name  ".to_string();
        window.count_or_path = "2 panes".to_string();
        window.custom_name = "  spaced  name  ".to_string();
        window.original_name = "caller".to_string();
        window.location = "alpha:0".to_string();
        window.is_active_window = true;
        window.is_active_pane = false;
        window.path = session.path.clone();

        let nodes = vec![session, window];
        let rows = vec![row(0, "●", false), row(1, "  └─ 0:", true)];
        let frame = draw(
            &nodes,
            &rows,
            &HashSet::new(),
            &searching("spaced"),
            1,
            0,
            80,
            24,
        );
        assert_eq!(frame, include_str!("testdata/search_spaced_80x24.frame"));
        assert!(frame.contains("1 match"));
        assert!(frame.contains("  └─ 0:"));
        let session_line = frame
            .split("\r\n")
            .find(|line| line.contains('●'))
            .expect("session ancestor");
        assert!(session_line.contains("\u{1b}[34m● alpha"));
        assert!(!session_line.contains("\u{1b}[7m"));
        assert!(frame
            .split("\r\n")
            .any(|line| line.contains("\u{1b}[7m") && line.contains("spaced")));

        let empty = draw(&[], &[], &HashSet::new(), &searching("zzz"), -1, 0, 80, 24);
        assert_eq!(empty, include_str!("testdata/search_empty_80x24.frame"));
        assert!(empty.contains("0 matches"));
        assert!(empty.contains("No matches"));
        assert!(empty.contains("Up/Down: move"));
    }

    #[test]
    fn search_rows_keep_type_colors_and_use_regular_weight() {
        let snapshot = list_panes_snapshot();
        for query in ["", "sleep"] {
            let rows = snapshot.search(query);
            let current = rows
                .iter()
                .position(|row| snapshot.nodes()[row.node_index].is_current_location)
                .expect("current pane in search results");
            let frame = draw(
                snapshot.nodes(),
                &rows,
                &HashSet::new(),
                &searching(query),
                current as isize,
                0,
                80,
                24,
            );
            let list = frame.split("\r\n").skip(1).take(rows.len());
            assert!(list.clone().nth(current).unwrap().starts_with("\u{1b}[7m"));
            assert!(list.clone().any(|line| line.contains("\u{1b}[34m● alpha")));
            assert!(list
                .clone()
                .any(|line| line.contains("\u{1b}[36m") && line.contains("spaced")));
            for line in list {
                assert!(
                    !line.contains("\u{1b}[1m") && !line.contains("\u{1b}[1;"),
                    "unexpected bold with query {query:?}: {line:?}"
                );
            }
        }
    }

    #[test]
    fn bell_gutter_keeps_index_path_and_flags() {
        let long_path = format!("/Users/hyogeun/Library/macOS/{}Setup", "dir/".repeat(8));
        let mut session = base_node();
        kind(&mut session, NodeKind::Session, "%1");
        session.main_name = "alpha".to_string();
        session.original_name = "alpha".to_string();
        session.location = "alpha".to_string();

        let mut window = base_node();
        // These rows carry the short indexes under test. A matching session
        // parent would rebuild longer full-tree connectors and change the width.
        window.session_id = "$9".to_string();
        kind(&mut window, NodeKind::Window, "%1");
        window.main_name = "shell".to_string();
        window.original_name = "shell".to_string();
        window.location = "alpha:0".to_string();
        window.is_active_window = true;

        let mut pane = base_node();
        pane.main_name = "한글".to_string();
        pane.display_name = "한글".to_string();
        pane.is_zoomed = true;
        pane.is_sync = true;
        pane.show_process = "nginx".to_string();
        pane.count_or_path = long_path.clone();
        pane.path = long_path;

        let mut quiet = base_node();
        kind(&mut quiet, NodeKind::Pane, "%2");
        quiet.pane_index = 1;

        let nodes = vec![session.clone(), window.clone(), pane.clone(), quiet.clone()];
        let rows = vec![
            row(0, "●", true),
            row(1, "0:", true),
            row(2, "0.0:", true),
            row(3, "0.1:", true),
        ];
        let pending = bells(&["%1"]);
        let wide = draw(&nodes, &rows, &pending, &normal(), 2, 0, 80, 16);
        assert_eq!(wide, include_str!("testdata/bell_80x16.frame"));
        assert!(wide.contains("Bell: pending"));
        assert!(wide.contains("\u{1b}[7m"));
        let marked = plain_lines(&wide);
        let gutter = string_width("[!]");
        let bell_line = marked
            .iter()
            .find(|line| line.contains("[!]") && line.contains("0.0:"))
            .expect("marked pane");
        let quiet_line = marked
            .iter()
            .find(|line| line.contains("0.1:"))
            .expect("quiet pane");
        assert_eq!(bell_line.find("0.0:"), Some(gutter));
        assert_eq!(quiet_line.find("0.1:"), Some(gutter));
        assert!(!quiet_line.contains("[!]"));
        assert!(bell_line.contains("한글"));
        assert!(bell_line.contains("[ZS]"));
        assert!(bell_line.contains("nginx"));
        assert!(bell_line.contains("Setup"));
        for line in &marked {
            if line.contains('●') || (line.contains("shell") && line.contains("0:")) {
                assert!(!line.contains("[!]"));
            }
        }
        assert!(marked.iter().all(|line| string_width(line) <= 80));
        let selected = wide
            .split("\r\n")
            .find(|line| line.contains("[!]") && line.contains("0.0:"))
            .expect("selected marked line");
        assert!(selected.find("\u{1b}[7m").unwrap() < selected.find("[!]").unwrap());
        let plain_selected = plain_lines(selected).into_iter().next().unwrap();
        assert_eq!(string_width(&plain_selected), 80);

        let narrow_nodes = vec![pane.clone(), quiet.clone()];
        let narrow_rows = vec![row(0, "0.0:", true), row(1, "0.1:", true)];
        let narrow = draw(
            &narrow_nodes,
            &narrow_rows,
            &pending,
            &normal(),
            0,
            0,
            40,
            12,
        );
        assert_eq!(narrow, include_str!("testdata/bell_40x12.frame"));
        let narrow_lines = plain_lines(&narrow);
        let narrow_bell = narrow_lines
            .iter()
            .find(|line| line.contains("0.0:"))
            .unwrap();
        let narrow_quiet = narrow_lines
            .iter()
            .find(|line| line.contains("0.1:"))
            .unwrap();
        assert!(narrow_bell.starts_with("[!]"));
        assert_eq!(narrow_bell.find("0.0:"), Some(gutter));
        assert_eq!(narrow_quiet.find("0.1:"), Some(gutter));
        assert!(narrow_bell.contains("Setup"));
        assert!(!narrow_bell.contains("[ZS]"));
        assert!(narrow_lines.iter().all(|line| string_width(line) <= 40));

        let flags = draw(
            &[pane.clone()],
            &[row(0, "0.0:", true)],
            &pending,
            &normal(),
            0,
            0,
            61,
            12,
        );
        assert_eq!(flags, include_str!("testdata/bell_61x12.frame"));
        let flag_line = plain_lines(&flags)
            .into_iter()
            .find(|line| line.contains("[!]"))
            .unwrap();
        assert!(flag_line.contains("0.0:"));
        assert!(flag_line.contains("[ZS]"));
        assert!(flag_line.contains("Setup"));
        assert!(string_width(&flag_line) <= 61);

        let session_only = draw(
            &[session],
            &[row(0, "●", true)],
            &pending,
            &normal(),
            0,
            0,
            80,
            12,
        );
        assert_eq!(
            session_only,
            include_str!("testdata/bell_session_80x12.frame")
        );
        assert!(!session_only.contains("[!]"));
        assert!(!session_only.contains("Bell: pending"));
        let window_only = draw(
            &[window],
            &[row(0, "0:", true)],
            &pending,
            &normal(),
            0,
            0,
            80,
            12,
        );
        assert_eq!(
            window_only,
            include_str!("testdata/bell_window_80x12.frame")
        );
        assert!(!window_only.contains("[!]"));
        assert!(!window_only.contains("Bell: pending"));
        let clear = draw(
            &[quiet],
            &[row(0, "0.1:", true)],
            &HashSet::new(),
            &normal(),
            0,
            0,
            80,
            12,
        );
        assert_eq!(clear, include_str!("testdata/bell_clear_80x12.frame"));
        assert!(!clear.contains("[!]"));
        assert!(!clear.contains("Bell: pending"));
    }

    #[test]
    fn rename_scrolls_unicode_input_and_keeps_cursor_within_resized_screen() {
        let text = format!("{}{}", "한글 이름 ".repeat(30), "\u{1b}[31m\n");
        assert_eq!(text.chars().count(), 186);
        let (nodes, rows) = one_pane();
        let none = HashSet::new();
        for columns in [40, 80, 120] {
            for cursor in [0, 5, text.chars().count()] {
                let frame = draw(
                    &nodes,
                    &rows,
                    &none,
                    &renaming(&text, cursor),
                    0,
                    0,
                    columns,
                    24,
                );
                let expected = match (columns, cursor) {
                    (40, 0) => include_str!("testdata/rename_40_0.frame"),
                    (40, 5) => include_str!("testdata/rename_40_5.frame"),
                    (40, 186) => include_str!("testdata/rename_40_186.frame"),
                    (80, 0) => include_str!("testdata/rename_80_0.frame"),
                    (80, 5) => include_str!("testdata/rename_80_5.frame"),
                    (80, 186) => include_str!("testdata/rename_80_186.frame"),
                    (120, 0) => include_str!("testdata/rename_120_0.frame"),
                    (120, 5) => include_str!("testdata/rename_120_5.frame"),
                    (120, 186) => include_str!("testdata/rename_120_186.frame"),
                    _ => unreachable!(),
                };
                assert_eq!(frame, expected, "columns {columns} cursor {cursor}");
                assert!(plain_lines(&frame)
                    .iter()
                    .all(|line| string_width(line) <= columns as usize));
                assert!(frame.contains("\u{1b}[?25h"));
                assert!(!frame.contains("\u{1b}[31m"));
                let column = frame
                    .rsplit("\u{1b}[1;")
                    .next()
                    .and_then(|rest| rest.split('H').next())
                    .and_then(|value| value.parse::<i32>().ok())
                    .expect("cursor column");
                assert!((1..=columns).contains(&column));
            }
        }
    }

    #[test]
    fn combining_character_cursor_stays_on_the_base() {
        let text = "e\u{0301}x";
        let (nodes, rows) = one_pane();
        let none = HashSet::new();
        let mut columns = Vec::new();
        for cursor in 0..=3 {
            let frame = draw(&nodes, &rows, &none, &renaming(text, cursor), 0, 0, 40, 10);
            let expected = match cursor {
                0 => include_str!("testdata/combine_0.frame"),
                1 => include_str!("testdata/combine_1.frame"),
                2 => include_str!("testdata/combine_2.frame"),
                3 => include_str!("testdata/combine_3.frame"),
                _ => unreachable!(),
            };
            assert_eq!(frame, expected, "cursor {cursor}");
            let column = frame
                .rsplit("\u{1b}[1;")
                .next()
                .unwrap()
                .split('H')
                .next()
                .unwrap()
                .parse::<usize>()
                .unwrap();
            columns.push(column);
        }
        // The combining mark adds a scalar but no display column.
        assert_eq!(columns[1], columns[2]);
        assert!(columns[2] < columns[3]);
        assert!(columns[0] < columns[1]);
    }

    #[test]
    fn hook_menu_draws_the_result_message() {
        let (nodes, rows) = one_pane();
        let removed = Mode::HookMenu {
            index: 1,
            message: "Goto hooks removed on this server.".to_string(),
        };
        let frame = draw(&nodes, &rows, &HashSet::new(), &removed, 5, 2, 80, 12);
        assert_eq!(frame, include_str!("testdata/hook_removed_80x12.frame"));
        assert!(frame.contains("Goto hooks removed on this server."));
        assert!(frame.contains("\u{1b}[7m"));
        assert!(frame.contains("Remove Goto Hooks"));
        assert!(frame.starts_with("\u{1b}[?25l\u{1b}[H\u{1b}[2J"));

        let failed = Mode::HookMenu {
            index: 0,
            message: "Failed: server unavailable\n\u{1b}[31m".to_string(),
        };
        let failure = draw(&nodes, &rows, &HashSet::new(), &failed, 0, 0, 40, 10);
        assert_eq!(failure, include_str!("testdata/hook_failed_40x10.frame"));
        assert!(failure.contains("Failed: server unavailable"));
        assert!(!failure.contains("\u{1b}[31m"));
    }

    #[test]
    fn search_layout_uses_the_full_tree_label_width() {
        let snapshot = list_panes_snapshot();
        let rows = snapshot.search("notes");
        let frame = draw(
            snapshot.nodes(),
            &rows,
            &HashSet::new(),
            &searching("notes"),
            0,
            0,
            50,
            24,
        );
        let pane_line = plain_lines(&frame)
            .into_iter()
            .find(|line| line.contains("1.0:"))
            .expect("notes pane row");
        assert!(
            pane_line.ends_with("…/notes dir"),
            "pane path should follow the full-tree width: {pane_line}"
        );
        assert!(!pane_line.contains("paths/notes"));
    }

    fn list_panes_snapshot() -> crate::tree::Snapshot {
        const PATH_ROOT: &str = "/private/var/folders/yy/gyqdfvb11qq2pc5dcwq038dm0000gn/T/tmux-goto-baseline-bhvqfpv5/paths";
        const PLAIN_CUSTOM: &str = "a\u{1}b\t c\u{7f}";
        let path = |suffix: &str| format!("{PATH_ROOT}/{suffix}");
        let rec = |session_id: &str,
                   session_name: &str,
                   session_windows: i32,
                   window_id: &str,
                   window_index: i32,
                   window_name: &str,
                   window_active: i32,
                   pane_id: &str,
                   pane_index: i32,
                   pane_title: &str,
                   pane_path: String,
                   pane_active: i32,
                   pane_modal_flag: i32,
                   window_modal_pane: &str,
                   window_custom_name: &str,
                   pane_custom_name: &str,
                   pane_zoomed_flag: i32,
                   pane_synchronized: i32| {
            RawPaneRecord {
                session_id: session_id.to_string(),
                session_name: session_name.to_string(),
                session_windows,
                window_id: window_id.to_string(),
                window_index,
                window_name: window_name.to_string(),
                window_active,
                pane_id: pane_id.to_string(),
                pane_index,
                pane_title: pane_title.to_string(),
                pane_current_command: "sleep".to_string(),
                pane_current_path: pane_path,
                pane_active,
                pane_modal_flag,
                window_modal_pane: window_modal_pane.to_string(),
                window_custom_name: window_custom_name.to_string(),
                pane_custom_name: pane_custom_name.to_string(),
                pane_zoomed_flag,
                pane_synchronized,
            }
        };
        let records = vec![
            rec(
                "$0",
                "zeta",
                2,
                "@4",
                1,
                "shared",
                1,
                "%7",
                1,
                "Hyogeun-Mac-mini.local",
                path("한글경로"),
                0,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$0",
                "zeta",
                2,
                "@4",
                1,
                "shared",
                1,
                "%6",
                0,
                "Hyogeun-Mac-mini.local",
                path("shared"),
                1,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$0",
                "zeta",
                2,
                "@0",
                0,
                "plain",
                0,
                "%9",
                1,
                "Hyogeun-Mac-mini.local",
                path("short"),
                1,
                1,
                "%9",
                PLAIN_CUSTOM,
                "",
                0,
                0,
            ),
            rec(
                "$0",
                "zeta",
                2,
                "@0",
                0,
                "plain",
                0,
                "%0",
                0,
                "Hyogeun-Mac-mini.local",
                path("short"),
                0,
                0,
                "%9",
                PLAIN_CUSTOM,
                "  keep spaces  ",
                0,
                0,
            ),
            rec(
                "$2",
                "mid",
                1,
                "@2",
                0,
                "syncwin",
                1,
                "%8",
                1,
                "Hyogeun-Mac-mini.local",
                path("short"),
                0,
                0,
                "",
                "   ",
                "",
                0,
                1,
            ),
            rec(
                "$2",
                "mid",
                1,
                "@2",
                0,
                "syncwin",
                1,
                "%2",
                0,
                "Hyogeun-Mac-mini.local",
                path("short"),
                1,
                0,
                "",
                "   ",
                "",
                0,
                1,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@4",
                2,
                "shared",
                1,
                "%7",
                1,
                "Hyogeun-Mac-mini.local",
                path("한글경로"),
                0,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@4",
                2,
                "shared",
                1,
                "%6",
                0,
                "Hyogeun-Mac-mini.local",
                path("shared"),
                1,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@3",
                1,
                "notes",
                0,
                "%5",
                1,
                "Hyogeun-Mac-mini.local",
                path("q \"dir\""),
                0,
                0,
                "",
                "",
                "sleep",
                0,
                0,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@3",
                1,
                "notes",
                0,
                "%4",
                0,
                "Hyogeun-Mac-mini.local",
                path("notes dir"),
                1,
                0,
                "",
                "",
                "",
                1,
                0,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@1",
                0,
                "caller",
                1,
                "%3",
                1,
                "title with \"quotes\" and 한글",
                path("Users/hyogeun/Library/macOS/Setup"),
                0,
                0,
                "%10",
                "  spaced  name  ",
                "custom pane",
                0,
                0,
            ),
            rec(
                "$1",
                "alpha",
                3,
                "@1",
                0,
                "caller",
                1,
                "%1",
                0,
                "Hyogeun-Mac-mini.local",
                path("short"),
                1,
                0,
                "%10",
                "  spaced  name  ",
                "",
                0,
                0,
            ),
        ];
        build_snapshot(&records, "$1", "@1", "%1")
    }
}
