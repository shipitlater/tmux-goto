//! Read-only session, window, and pane snapshot.
//!
//! Records become one [`Vec`] of [`Node`]. Lines on screen are [`VisibleRow`]
//! values that store a node index, the connector text, and whether the row
//! matched a search directly. Search builds a new row list and leaves the
//! snapshot unchanged.

use std::collections::{HashMap, HashSet};

use crate::text::{casefold, sanitize_text};

const SESSION_MARK: &str = "●";
const WINDOW_LAST: &str = "  └─ ";
const WINDOW_MID: &str = "  ├─ ";
const PANE_INDENT_LAST: &str = "     ";
const PANE_INDENT_MID: &str = "  │  ";
const PANE_LAST: &str = "└─ ";
const PANE_MID: &str = "├─ ";

/// One parsed `list-panes` row.
///
/// The same pane linked into another session or window is a separate record.
/// Active flags are stored as the parser left them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RawPaneRecord {
    pub session_id: String,
    pub session_name: String,
    pub session_windows: i32,
    pub window_id: String,
    pub window_index: i32,
    pub window_name: String,
    pub window_active: i32,
    pub pane_id: String,
    pub pane_index: i32,
    pub pane_title: String,
    pub pane_current_command: String,
    pub pane_current_path: String,
    pub pane_active: i32,
    pub pane_modal_flag: i32,
    pub window_modal_pane: String,
    pub window_custom_name: String,
    pub pane_custom_name: String,
    pub pane_zoomed_flag: i32,
    pub pane_synchronized: i32,
}

/// Session, window, or pane.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum NodeKind {
    Session,
    Window,
    Pane,
}

/// Position of a session, window, or pane.
///
/// A pane linked into another session or window has a different key. The key
/// is what a caller stores across a snapshot replacement; row indexes are not.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum NodeKey {
    Session {
        session_id: String,
    },
    Window {
        session_id: String,
        window_id: String,
    },
    Pane {
        session_id: String,
        window_id: String,
        pane_id: String,
    },
}

impl NodeKey {
    pub fn kind(&self) -> NodeKind {
        match self {
            NodeKey::Session { .. } => NodeKind::Session,
            NodeKey::Window { .. } => NodeKind::Window,
            NodeKey::Pane { .. } => NodeKind::Pane,
        }
    }
}

/// One session, window, or pane in a snapshot.
///
/// Connector text and direct-match flags live on [`VisibleRow`]. Bell state is
/// not stored on the node.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Node {
    pub key: NodeKey,
    pub session_id: String,
    pub session_name: String,
    pub window_id: String,
    pub window_index: i32,
    pub pane_id: String,
    pub pane_index: i32,
    /// tmux target `session_id:window_id.pane_id` for the representative pane.
    pub target: String,
    pub target_pane_id: String,
    /// Custom name when one is set, otherwise the session, window, or command.
    pub display_name: String,
    /// Unsanitized session name, window name, or pane title.
    pub original_name: String,
    pub process: String,
    pub path: String,
    pub location: String,
    pub is_active_window: bool,
    pub is_active_pane: bool,
    /// Sanitized list name. A custom name is prefixed with `@`.
    pub main_name: String,
    pub is_current_location: bool,
    pub is_zoomed: bool,
    pub is_sync: bool,
    /// Sanitized command when a custom pane name differs from it.
    pub show_process: String,
    /// Window or pane count label, or the sanitized pane path.
    pub count_or_path: String,
    pub custom_name: String,
}

/// One line to draw from the current snapshot.
///
/// `node_index` refers to [`Snapshot::nodes`]. `tree_index` is the connector
/// and index text for this visible set.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct VisibleRow {
    pub node_index: usize,
    pub tree_index: String,
    pub is_direct_match: bool,
}

/// Read-only tree built from pane records.
///
/// Replace the snapshot by building another one. Find the stored [`NodeKey`]
/// in the new snapshot and rebuild visible rows. Indexes from the previous
/// snapshot are not reused.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Snapshot {
    nodes: Vec<Node>,
}

struct SessionDraft {
    id: String,
    name: String,
    windows: Vec<Vec<RawPaneRecord>>,
    window_at: HashMap<String, usize>,
}

struct WindowGroup {
    index: usize,
    direct: bool,
    panes: Vec<(usize, bool)>,
}

struct SessionGroup {
    index: usize,
    direct: bool,
    windows: Vec<WindowGroup>,
}

/// Build a read-only snapshot.
///
/// The caller pane is the current location when all three ids are non-empty
/// and that pane is present. Sessions sort by name, then id. Windows sort by
/// index, then id. Panes sort by index, then id.
pub fn build_snapshot(
    records: &[RawPaneRecord],
    caller_session_id: &str,
    caller_window_id: &str,
    caller_pane_id: &str,
) -> Snapshot {
    let mut sessions = Vec::new();
    let mut session_at = HashMap::new();
    for record in records {
        let session_index = if let Some(&index) = session_at.get(&record.session_id) {
            index
        } else {
            let index = sessions.len();
            session_at.insert(record.session_id.clone(), index);
            sessions.push(SessionDraft {
                id: record.session_id.clone(),
                name: record.session_name.clone(),
                windows: Vec::new(),
                window_at: HashMap::new(),
            });
            index
        };
        let session = &mut sessions[session_index];
        if let Some(&window_index) = session.window_at.get(&record.window_id) {
            session.windows[window_index].push(record.clone());
        } else {
            let window_index = session.windows.len();
            session
                .window_at
                .insert(record.window_id.clone(), window_index);
            session.windows.push(vec![record.clone()]);
        }
    }

    sessions.sort_by(|left, right| {
        left.name
            .cmp(&right.name)
            .then_with(|| left.id.cmp(&right.id))
    });

    let mut nodes = Vec::new();
    for session in &mut sessions {
        session.windows.sort_by(|left, right| {
            left[0]
                .window_index
                .cmp(&right[0].window_index)
                .then_with(|| left[0].window_id.cmp(&right[0].window_id))
        });
        let window_count = session.windows.len();
        // The session representative follows insertion order. Each window
        // picks its representative after that window's panes are sorted.
        let session_rep = {
            let active_index = session
                .windows
                .iter()
                .position(|panes| panes[0].window_active != 0)
                .unwrap_or(0);
            representative(&session.windows[active_index]).clone()
        };
        let win_word = count_word(window_count, "window", "windows");
        nodes.push(Node {
            key: NodeKey::Session {
                session_id: session.id.clone(),
            },
            session_id: session.id.clone(),
            session_name: session.name.clone(),
            window_id: session_rep.window_id.clone(),
            window_index: session_rep.window_index,
            pane_id: session_rep.pane_id.clone(),
            pane_index: session_rep.pane_index,
            target: tmux_target(&session.id, &session_rep.window_id, &session_rep.pane_id),
            target_pane_id: session_rep.pane_id.clone(),
            display_name: session.name.clone(),
            original_name: session.name.clone(),
            process: session_rep.pane_current_command.clone(),
            path: session_rep.pane_current_path.clone(),
            location: row_location(
                &session.name,
                session_rep.window_index,
                session_rep.pane_index,
            ),
            is_active_window: false,
            is_active_pane: false,
            main_name: sanitize_text(&session.name),
            is_current_location: false,
            is_zoomed: false,
            is_sync: false,
            show_process: String::new(),
            count_or_path: format!("{window_count} {win_word}"),
            custom_name: String::new(),
        });

        let session_id = session.id.clone();
        let session_name = session.name.clone();
        for panes in &mut session.windows {
            let first = panes[0].clone();
            panes.sort_by(|left, right| {
                left.pane_index
                    .cmp(&right.pane_index)
                    .then_with(|| left.pane_id.cmp(&right.pane_id))
            });
            let window_rep = representative(panes).clone();
            let pane_count = panes.len();
            let pane_word = count_word(pane_count, "pane", "panes");
            let has_custom = !first.window_custom_name.is_empty();
            let display_name = if has_custom {
                first.window_custom_name.clone()
            } else {
                first.window_name.clone()
            };
            let main_name = if has_custom {
                format!("@{}", sanitize_text(&first.window_custom_name))
            } else {
                sanitize_text(&first.window_name)
            };
            let window_active = first.window_active != 0;
            nodes.push(Node {
                key: NodeKey::Window {
                    session_id: session_id.clone(),
                    window_id: first.window_id.clone(),
                },
                session_id: session_id.clone(),
                session_name: session_name.clone(),
                window_id: first.window_id.clone(),
                window_index: first.window_index,
                pane_id: window_rep.pane_id.clone(),
                pane_index: window_rep.pane_index,
                target: tmux_target(&session_id, &first.window_id, &window_rep.pane_id),
                target_pane_id: window_rep.pane_id.clone(),
                display_name,
                original_name: first.window_name.clone(),
                process: window_rep.pane_current_command.clone(),
                path: window_rep.pane_current_path.clone(),
                location: row_location(&session_name, first.window_index, window_rep.pane_index),
                is_active_window: window_active,
                is_active_pane: false,
                main_name,
                is_current_location: false,
                is_zoomed: false,
                is_sync: false,
                show_process: String::new(),
                count_or_path: format!("{pane_count} {pane_word}"),
                custom_name: first.window_custom_name.clone(),
            });

            for pane in panes.iter() {
                let has_custom = !pane.pane_custom_name.is_empty();
                let display_name = if has_custom {
                    pane.pane_custom_name.clone()
                } else {
                    pane.pane_current_command.clone()
                };
                let process = sanitize_text(&pane.pane_current_command);
                let (main_name, show_process) = if has_custom {
                    let clean_custom = sanitize_text(&pane.pane_custom_name);
                    let show_process = if process == clean_custom {
                        String::new()
                    } else {
                        process.clone()
                    };
                    (format!("@{clean_custom}"), show_process)
                } else {
                    (process.clone(), String::new())
                };
                nodes.push(Node {
                    key: NodeKey::Pane {
                        session_id: session_id.clone(),
                        window_id: first.window_id.clone(),
                        pane_id: pane.pane_id.clone(),
                    },
                    session_id: session_id.clone(),
                    session_name: session_name.clone(),
                    window_id: first.window_id.clone(),
                    window_index: first.window_index,
                    pane_id: pane.pane_id.clone(),
                    pane_index: pane.pane_index,
                    target: tmux_target(&session_id, &first.window_id, &pane.pane_id),
                    target_pane_id: pane.pane_id.clone(),
                    display_name,
                    original_name: pane.pane_title.clone(),
                    process,
                    path: pane.pane_current_path.clone(),
                    location: row_location(&session_name, first.window_index, pane.pane_index),
                    is_active_window: window_active,
                    is_active_pane: pane.pane_active != 0,
                    main_name,
                    is_current_location: is_caller_pane(
                        &session_id,
                        &first.window_id,
                        &pane.pane_id,
                        caller_session_id,
                        caller_window_id,
                        caller_pane_id,
                    ),
                    is_zoomed: pane.pane_zoomed_flag != 0,
                    is_sync: pane.pane_synchronized != 0,
                    show_process,
                    count_or_path: sanitize_text(&pane.pane_current_path),
                    custom_name: pane.pane_custom_name.clone(),
                });
            }
        }
    }

    Snapshot { nodes }
}

impl Snapshot {
    pub fn nodes(&self) -> &[Node] {
        &self.nodes
    }

    /// Index of `key` in this snapshot, if that position is present.
    pub fn find(&self, key: &NodeKey) -> Option<usize> {
        self.nodes.iter().position(|node| &node.key == key)
    }

    /// Every node, in tree order, with connectors for the full tree.
    ///
    /// Each row is a direct match. This is the row list for an empty query.
    pub fn visible_rows(&self) -> Vec<VisibleRow> {
        full_tree_rows(&self.nodes)
    }

    /// Matching rows and their ancestors.
    ///
    /// An empty query returns [`Snapshot::visible_rows`]. Matching uses
    /// Unicode full case folding and does not normalize. The snapshot is not
    /// modified. A matching session or window does not pull in its children.
    pub fn search(&self, query: &str) -> Vec<VisibleRow> {
        if query.is_empty() {
            return self.visible_rows();
        }
        let folded = casefold(query);
        let mut direct = HashSet::new();
        for node in &self.nodes {
            if matches_query(node, &folded) {
                direct.insert(node.key.clone());
            }
        }
        let mut included = HashSet::new();
        for key in &direct {
            include_with_ancestors(key, &mut included);
        }
        let selected = self
            .nodes
            .iter()
            .enumerate()
            .filter_map(|(index, node)| {
                included
                    .contains(&node.key)
                    .then_some((index, direct.contains(&node.key)))
            })
            .collect::<Vec<_>>();
        connector_rows(&self.nodes, &selected)
    }
}

/// Next window header in `rows`, or `current` at the end.
///
/// `current` is an index into `rows`. From a session header the walk stays in
/// that session. From a window or pane, the next window may be in a later
/// session. The destination node is `nodes[rows[result].node_index]`.
pub fn jump_window_next(nodes: &[Node], rows: &[VisibleRow], current: usize) -> usize {
    if rows.is_empty() || current >= rows.len() {
        return current;
    }
    let current_session = row_node(nodes, rows, current).session_id.clone();
    if row_node(nodes, rows, current).key.kind() == NodeKind::Session {
        for index in (current + 1)..rows.len() {
            let node = row_node(nodes, rows, index);
            if node.session_id != current_session {
                break;
            }
            if node.key.kind() == NodeKind::Window {
                return index;
            }
        }
        return current;
    }
    let current_window = window_identity(row_node(nodes, rows, current));
    let mut passed_current = false;
    for index in 0..rows.len() {
        let node = row_node(nodes, rows, index);
        if node.key.kind() != NodeKind::Window {
            continue;
        }
        if window_identity(node) == current_window {
            passed_current = true;
        } else if passed_current {
            return index;
        }
    }
    current
}

/// Previous window header in `rows`, or `current` at the start.
///
/// From a session header this is the nearest window of an earlier session.
pub fn jump_window_prev(nodes: &[Node], rows: &[VisibleRow], current: usize) -> usize {
    if rows.is_empty() || current >= rows.len() {
        return current;
    }
    let current_session = row_node(nodes, rows, current).session_id.clone();
    if row_node(nodes, rows, current).key.kind() == NodeKind::Session {
        for index in (0..current).rev() {
            let node = row_node(nodes, rows, index);
            if node.session_id != current_session && node.key.kind() == NodeKind::Window {
                return index;
            }
        }
        return current;
    }
    let current_window = window_identity(row_node(nodes, rows, current));
    let mut previous = None;
    for index in 0..rows.len() {
        let node = row_node(nodes, rows, index);
        if node.key.kind() != NodeKind::Window {
            continue;
        }
        if window_identity(node) == current_window {
            break;
        }
        previous = Some(index);
    }
    previous.unwrap_or(current)
}

/// Next session header in `rows`, or `current` at the last session.
pub fn jump_session_next(nodes: &[Node], rows: &[VisibleRow], current: usize) -> usize {
    if rows.is_empty() || current >= rows.len() {
        return current;
    }
    let current_session = row_node(nodes, rows, current).session_id.clone();
    for index in (current + 1)..rows.len() {
        let node = row_node(nodes, rows, index);
        if node.key.kind() == NodeKind::Session && node.session_id != current_session {
            return index;
        }
    }
    current
}

/// Previous session header in `rows`, or `current` at the first session.
pub fn jump_session_prev(nodes: &[Node], rows: &[VisibleRow], current: usize) -> usize {
    if rows.is_empty() || current >= rows.len() {
        return current;
    }
    let current_session = row_node(nodes, rows, current).session_id.clone();
    for index in (0..current).rev() {
        let node = row_node(nodes, rows, index);
        if node.key.kind() == NodeKind::Session && node.session_id != current_session {
            return index;
        }
    }
    current
}

fn representative(panes: &[RawPaneRecord]) -> &RawPaneRecord {
    panes
        .iter()
        .find(|pane| pane.pane_active != 0)
        .unwrap_or(&panes[0])
}

fn count_word<'a>(count: usize, singular: &'a str, plural: &'a str) -> &'a str {
    if count == 1 {
        singular
    } else {
        plural
    }
}

fn tmux_target(session_id: &str, window_id: &str, pane_id: &str) -> String {
    format!("{session_id}:{window_id}.{pane_id}")
}

fn row_location(session_name: &str, window_index: i32, pane_index: i32) -> String {
    format!("{session_name}:{window_index}.{pane_index}")
}

fn is_caller_pane(
    session_id: &str,
    window_id: &str,
    pane_id: &str,
    caller_session_id: &str,
    caller_window_id: &str,
    caller_pane_id: &str,
) -> bool {
    !caller_session_id.is_empty()
        && !caller_window_id.is_empty()
        && !caller_pane_id.is_empty()
        && session_id == caller_session_id
        && window_id == caller_window_id
        && pane_id == caller_pane_id
}

fn matches_query(node: &Node, folded_query: &str) -> bool {
    let hit = |text: &str| casefold(text).contains(folded_query);
    match node.key.kind() {
        NodeKind::Session => hit(&node.session_name),
        NodeKind::Window => hit(&node.display_name) || hit(&node.original_name),
        NodeKind::Pane => {
            hit(&node.display_name)
                || hit(&node.original_name)
                || hit(&node.process)
                || hit(&node.path)
        }
    }
}

fn include_with_ancestors(key: &NodeKey, included: &mut HashSet<NodeKey>) {
    included.insert(key.clone());
    match key {
        NodeKey::Pane {
            session_id,
            window_id,
            ..
        } => {
            included.insert(NodeKey::Window {
                session_id: session_id.clone(),
                window_id: window_id.clone(),
            });
            included.insert(NodeKey::Session {
                session_id: session_id.clone(),
            });
        }
        NodeKey::Window { session_id, .. } => {
            included.insert(NodeKey::Session {
                session_id: session_id.clone(),
            });
        }
        NodeKey::Session { .. } => {}
    }
}

/// Full-tree connectors for `nodes`, using the same walk as [`Snapshot::visible_rows`].
///
/// A session, window, or pane that is not nested under its parent in this slice
/// is omitted.
pub(crate) fn full_tree_rows(nodes: &[Node]) -> Vec<VisibleRow> {
    let included = (0..nodes.len())
        .map(|index| (index, true))
        .collect::<Vec<_>>();
    connector_rows(nodes, &included)
}

fn connector_rows(nodes: &[Node], included: &[(usize, bool)]) -> Vec<VisibleRow> {
    let mut groups = Vec::new();
    for &(index, direct) in included {
        match nodes[index].key.kind() {
            NodeKind::Session => groups.push(SessionGroup {
                index,
                direct,
                windows: Vec::new(),
            }),
            NodeKind::Window => {
                if last_session_is_parent(nodes, &groups, index) {
                    groups.last_mut().unwrap().windows.push(WindowGroup {
                        index,
                        direct,
                        panes: Vec::new(),
                    });
                }
            }
            NodeKind::Pane => {
                if last_window_is_parent(nodes, &groups, index) {
                    groups
                        .last_mut()
                        .unwrap()
                        .windows
                        .last_mut()
                        .unwrap()
                        .panes
                        .push((index, direct));
                }
            }
        }
    }

    let mut rows = Vec::with_capacity(included.len());
    for session in &groups {
        rows.push(VisibleRow {
            node_index: session.index,
            tree_index: SESSION_MARK.to_string(),
            is_direct_match: session.direct,
        });
        let window_count = session.windows.len();
        for (offset, window) in session.windows.iter().enumerate() {
            let window_node = &nodes[window.index];
            let last_window = offset + 1 == window_count;
            let prefix = if last_window { WINDOW_LAST } else { WINDOW_MID };
            rows.push(VisibleRow {
                node_index: window.index,
                tree_index: format!("{prefix}{}:", window_node.window_index),
                is_direct_match: window.direct,
            });
            let indent = if last_window {
                PANE_INDENT_LAST
            } else {
                PANE_INDENT_MID
            };
            let pane_count = window.panes.len();
            for (pane_offset, (pane_index, direct)) in window.panes.iter().enumerate() {
                let pane_node = &nodes[*pane_index];
                let branch = if pane_offset + 1 == pane_count {
                    PANE_LAST
                } else {
                    PANE_MID
                };
                rows.push(VisibleRow {
                    node_index: *pane_index,
                    tree_index: format!(
                        "{indent}{branch}{}.{}:",
                        window_node.window_index, pane_node.pane_index
                    ),
                    is_direct_match: *direct,
                });
            }
        }
    }
    rows
}

fn last_session_is_parent(nodes: &[Node], groups: &[SessionGroup], index: usize) -> bool {
    groups
        .last()
        .is_some_and(|session| nodes[session.index].session_id == nodes[index].session_id)
}

fn last_window_is_parent(nodes: &[Node], groups: &[SessionGroup], index: usize) -> bool {
    let Some(session) = groups.last() else {
        return false;
    };
    let Some(window) = session.windows.last() else {
        return false;
    };
    nodes[window.index].session_id == nodes[index].session_id
        && nodes[window.index].window_id == nodes[index].window_id
}

fn row_node<'a>(nodes: &'a [Node], rows: &[VisibleRow], index: usize) -> &'a Node {
    &nodes[rows[index].node_index]
}

fn window_identity(node: &Node) -> (String, String) {
    (node.session_id.clone(), node.window_id.clone())
}

#[cfg(test)]
mod tests {
    use super::{
        build_snapshot, jump_session_next, jump_session_prev, jump_window_next, jump_window_prev,
        Node, NodeKey, NodeKind, RawPaneRecord, Snapshot, VisibleRow,
    };

    const CALLER_SESSION: &str = "$1";
    const CALLER_WINDOW: &str = "@1";
    const CALLER_PANE: &str = "%1";
    const HOST: &str = "Hyogeun-Mac-mini.local";
    const PATH_ROOT: &str =
        "/private/var/folders/yy/gyqdfvb11qq2pc5dcwq038dm0000gn/T/tmux-goto-baseline-bhvqfpv5/paths";
    const PLAIN_CUSTOM: &str = "a\u{1}b\t c\u{7f}";

    macro_rules! key {
        (session $id:literal) => {
            NodeKey::Session {
                session_id: $id.to_string(),
            }
        };
        (window $session:literal, $window:literal) => {
            NodeKey::Window {
                session_id: $session.to_string(),
                window_id: $window.to_string(),
            }
        };
        (pane $session:literal, $window:literal, $pane:literal) => {
            NodeKey::Pane {
                session_id: $session.to_string(),
                window_id: $window.to_string(),
                pane_id: $pane.to_string(),
            }
        };
    }

    fn path(suffix: &str) -> String {
        format!("{PATH_ROOT}/{suffix}")
    }

    fn rec(
        session_id: &str,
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
        pane_synchronized: i32,
    ) -> RawPaneRecord {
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
    }

    fn baseline_records() -> Vec<RawPaneRecord> {
        vec![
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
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
                HOST,
                path("short"),
                1,
                0,
                "%10",
                "  spaced  name  ",
                "",
                0,
                0,
            ),
        ]
    }

    fn baseline() -> Snapshot {
        build_snapshot(
            &baseline_records(),
            CALLER_SESSION,
            CALLER_WINDOW,
            CALLER_PANE,
        )
    }

    fn node<'a>(snapshot: &'a Snapshot, key: &NodeKey) -> &'a Node {
        let index = snapshot
            .find(key)
            .unwrap_or_else(|| panic!("missing {key:?}"));
        &snapshot.nodes()[index]
    }

    fn row_identity(snapshot: &Snapshot, rows: &[VisibleRow]) -> Vec<(NodeKey, bool, String)> {
        rows.iter()
            .map(|row| {
                (
                    snapshot.nodes()[row.node_index].key.clone(),
                    row.is_direct_match,
                    row.tree_index.clone(),
                )
            })
            .collect()
    }

    struct ExpectedRow {
        key: NodeKey,
        tree_index: &'static str,
        display_name: &'static str,
        main_name: &'static str,
        target: &'static str,
    }

    fn expect(
        key: NodeKey,
        tree_index: &'static str,
        display_name: &'static str,
        main_name: &'static str,
        target: &'static str,
    ) -> ExpectedRow {
        ExpectedRow {
            key,
            tree_index,
            display_name,
            main_name,
            target,
        }
    }

    #[test]
    fn linked_caller_window_keeps_the_other_sessions_active_window() {
        // Records as `parse_raw_records` emits them for caller `$1:@1.%1`:
        // that pane is active in every link of the window, and the window is
        // active only in the caller session.
        let records = vec![
            rec(
                "$1",
                "name",
                2,
                "@1",
                1,
                "win",
                1,
                "%1",
                0,
                "title",
                "/tmp".to_string(),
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
                "name",
                2,
                "@1",
                1,
                "win",
                1,
                "%3",
                1,
                "title",
                "/tmp".to_string(),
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
                "name",
                2,
                "@8",
                2,
                "win",
                1,
                "%8",
                0,
                "title",
                "/tmp".to_string(),
                1,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$2",
                "name",
                2,
                "@1",
                0,
                "win",
                0,
                "%1",
                0,
                "title",
                "/tmp".to_string(),
                1,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$2",
                "name",
                2,
                "@1",
                0,
                "win",
                0,
                "%3",
                1,
                "title",
                "/tmp".to_string(),
                0,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
            rec(
                "$2",
                "name",
                2,
                "@2",
                1,
                "win",
                1,
                "%2",
                0,
                "title",
                "/tmp".to_string(),
                1,
                0,
                "",
                "",
                "",
                0,
                0,
            ),
        ];
        let snapshot = build_snapshot(&records, "$1", "@1", "%1");

        assert_eq!(node(&snapshot, &key!(session "$1")).target, "$1:@1.%1");
        assert!(node(&snapshot, &key!(window "$1", "@1")).is_active_window);
        assert!(node(&snapshot, &key!(window "$1", "@8")).is_active_window);
        assert_eq!(node(&snapshot, &key!(window "$2", "@1")).target, "$2:@1.%1");
        assert!(node(&snapshot, &key!(pane "$2", "@1", "%1")).is_active_pane);
        assert!(!node(&snapshot, &key!(pane "$2", "@1", "%3")).is_active_pane);
        assert_eq!(node(&snapshot, &key!(session "$2")).target, "$2:@2.%2");
        assert!(!node(&snapshot, &key!(window "$2", "@1")).is_active_window);
        assert!(node(&snapshot, &key!(window "$2", "@2")).is_active_window);

        let caller = snapshot.find(&key!(pane "$1", "@1", "%1")).unwrap();
        let linked = snapshot.find(&key!(pane "$2", "@1", "%1")).unwrap();
        assert_ne!(caller, linked);
        assert!(snapshot.nodes()[caller].is_current_location);
        assert!(!snapshot.nodes()[linked].is_current_location);
        assert_eq!(
            node(&snapshot, &key!(window "$1", "@1")).count_or_path,
            "2 panes"
        );
        assert_eq!(
            node(&snapshot, &key!(window "$2", "@2")).count_or_path,
            "1 pane"
        );
        assert_eq!(
            node(&snapshot, &key!(session "$1")).count_or_path,
            "2 windows"
        );
    }

    #[test]
    fn tree_sort_targets_names_and_flags() {
        let records = baseline_records();
        assert_eq!(records[0].pane_id, "%7");
        assert_eq!(records[0].session_name, "zeta");
        let snapshot = build_snapshot(&records, CALLER_SESSION, CALLER_WINDOW, CALLER_PANE);
        let rows = snapshot.visible_rows();

        let sessions: Vec<_> = snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Session)
            .map(|node| node.session_name.as_str())
            .collect();
        assert_eq!(sessions, ["alpha", "mid", "zeta"]);

        let expected = [
            expect(key!(session "$1"), "●", "alpha", "alpha", "$1:@1.%1"),
            expect(
                key!(window "$1", "@1"),
                "  ├─ 0:",
                "  spaced  name  ",
                "@  spaced  name  ",
                "$1:@1.%1",
            ),
            expect(
                key!(pane "$1", "@1", "%1"),
                "  │  ├─ 0.0:",
                "sleep",
                "sleep",
                "$1:@1.%1",
            ),
            expect(
                key!(pane "$1", "@1", "%3"),
                "  │  └─ 0.1:",
                "custom pane",
                "@custom pane",
                "$1:@1.%3",
            ),
            expect(
                key!(window "$1", "@3"),
                "  ├─ 1:",
                "notes",
                "notes",
                "$1:@3.%4",
            ),
            expect(
                key!(pane "$1", "@3", "%4"),
                "  │  ├─ 1.0:",
                "sleep",
                "sleep",
                "$1:@3.%4",
            ),
            expect(
                key!(pane "$1", "@3", "%5"),
                "  │  └─ 1.1:",
                "sleep",
                "@sleep",
                "$1:@3.%5",
            ),
            expect(
                key!(window "$1", "@4"),
                "  └─ 2:",
                "shared",
                "shared",
                "$1:@4.%6",
            ),
            expect(
                key!(pane "$1", "@4", "%6"),
                "     ├─ 2.0:",
                "sleep",
                "sleep",
                "$1:@4.%6",
            ),
            expect(
                key!(pane "$1", "@4", "%7"),
                "     └─ 2.1:",
                "sleep",
                "sleep",
                "$1:@4.%7",
            ),
            expect(key!(session "$2"), "●", "mid", "mid", "$2:@2.%2"),
            expect(
                key!(window "$2", "@2"),
                "  └─ 0:",
                "   ",
                "@   ",
                "$2:@2.%2",
            ),
            expect(
                key!(pane "$2", "@2", "%2"),
                "     ├─ 0.0:",
                "sleep",
                "sleep",
                "$2:@2.%2",
            ),
            expect(
                key!(pane "$2", "@2", "%8"),
                "     └─ 0.1:",
                "sleep",
                "sleep",
                "$2:@2.%8",
            ),
            expect(key!(session "$0"), "●", "zeta", "zeta", "$0:@4.%6"),
            expect(
                key!(window "$0", "@0"),
                "  ├─ 0:",
                PLAIN_CUSTOM,
                "@ab  c",
                "$0:@0.%9",
            ),
            expect(
                key!(pane "$0", "@0", "%0"),
                "  │  ├─ 0.0:",
                "  keep spaces  ",
                "@  keep spaces  ",
                "$0:@0.%0",
            ),
            expect(
                key!(pane "$0", "@0", "%9"),
                "  │  └─ 0.1:",
                "sleep",
                "sleep",
                "$0:@0.%9",
            ),
            expect(
                key!(window "$0", "@4"),
                "  └─ 1:",
                "shared",
                "shared",
                "$0:@4.%6",
            ),
            expect(
                key!(pane "$0", "@4", "%6"),
                "     ├─ 1.0:",
                "sleep",
                "sleep",
                "$0:@4.%6",
            ),
            expect(
                key!(pane "$0", "@4", "%7"),
                "     └─ 1.1:",
                "sleep",
                "sleep",
                "$0:@4.%7",
            ),
        ];
        assert_eq!(snapshot.nodes().len(), expected.len());
        assert_eq!(rows.len(), expected.len());
        for (index, expected) in expected.iter().enumerate() {
            let node = &snapshot.nodes()[index];
            let row = &rows[index];
            assert_eq!(node.key, expected.key, "row {index}");
            assert_eq!(row.node_index, index, "row {index}");
            assert_eq!(row.tree_index, expected.tree_index, "row {index}");
            assert!(row.is_direct_match, "row {index}");
            assert_eq!(node.display_name, expected.display_name, "row {index}");
            assert_eq!(node.main_name, expected.main_name, "row {index}");
            assert_eq!(node.target, expected.target, "row {index}");
        }

        assert_eq!(node(&snapshot, &key!(session "$1")).target, "$1:@1.%1");
        assert_eq!(node(&snapshot, &key!(window "$1", "@1")).target, "$1:@1.%1");
        assert_eq!(node(&snapshot, &key!(session "$0")).target, "$0:@4.%6");
        assert_eq!(node(&snapshot, &key!(session "$0")).location, "zeta:1.0");
        assert_eq!(node(&snapshot, &key!(window "$0", "@0")).target, "$0:@0.%9");
        assert_eq!(
            node(&snapshot, &key!(window "$0", "@0")).location,
            "zeta:0.1"
        );
        assert_eq!(node(&snapshot, &key!(session "$2")).target, "$2:@2.%2");
        assert_eq!(
            node(&snapshot, &key!(session "$1")).count_or_path,
            "3 windows"
        );
        assert_eq!(
            node(&snapshot, &key!(session "$2")).count_or_path,
            "1 window"
        );
        assert_eq!(
            node(&snapshot, &key!(session "$0")).count_or_path,
            "2 windows"
        );

        let caller_window = node(&snapshot, &key!(window "$1", "@1"));
        assert_eq!(caller_window.display_name, "  spaced  name  ");
        assert_eq!(caller_window.main_name, "@  spaced  name  ");
        assert_eq!(caller_window.custom_name, "  spaced  name  ");
        let notes = node(&snapshot, &key!(window "$1", "@3"));
        assert_eq!(notes.display_name, "notes");
        assert_eq!(notes.main_name, "notes");
        assert_eq!(notes.custom_name, "");
        let mid = node(&snapshot, &key!(window "$2", "@2"));
        assert_eq!(mid.display_name, "   ");
        assert_eq!(mid.main_name, "@   ");
        let plain = node(&snapshot, &key!(window "$0", "@0"));
        assert_eq!(plain.display_name, PLAIN_CUSTOM);
        assert_eq!(plain.main_name, "@ab  c");
        assert_eq!(plain.original_name, "plain");
        assert_eq!(plain.custom_name, PLAIN_CUSTOM);

        let custom_pane = node(&snapshot, &key!(pane "$1", "@1", "%3"));
        assert_eq!(custom_pane.main_name, "@custom pane");
        assert_eq!(custom_pane.show_process, "sleep");
        let same_name = node(&snapshot, &key!(pane "$1", "@3", "%5"));
        assert_eq!(same_name.main_name, "@sleep");
        assert_eq!(same_name.show_process, "");
        let spaced_pane = node(&snapshot, &key!(pane "$0", "@0", "%0"));
        assert_eq!(spaced_pane.display_name, "  keep spaces  ");
        assert_eq!(spaced_pane.main_name, "@  keep spaces  ");
        assert_eq!(spaced_pane.show_process, "sleep");
        let empty_pane = node(&snapshot, &key!(pane "$2", "@2", "%2"));
        assert_eq!(empty_pane.custom_name, "");
        assert_eq!(empty_pane.main_name, "sleep");

        for node in snapshot.nodes() {
            for value in [
                &node.display_name,
                &node.main_name,
                &node.original_name,
                &node.custom_name,
                &node.process,
            ] {
                assert!(!value.contains("GLOBAL_"), "{value}");
            }
            match node.key.kind() {
                NodeKind::Session => {
                    assert!(!node.is_active_window);
                    assert!(!node.is_active_pane);
                    assert!(!node.is_zoomed);
                    assert!(!node.is_sync);
                    assert!(!node.is_current_location);
                }
                NodeKind::Window => {
                    assert!(!node.is_active_pane);
                    assert!(!node.is_zoomed);
                    assert!(!node.is_sync);
                    assert!(!node.is_current_location);
                }
                NodeKind::Pane => {}
            }
        }

        let active_windows = [
            (key!(window "$1", "@1"), true),
            (key!(window "$1", "@3"), false),
            (key!(window "$1", "@4"), true),
            (key!(window "$2", "@2"), true),
            (key!(window "$0", "@0"), false),
            (key!(window "$0", "@4"), true),
        ];
        for (key, active) in active_windows {
            assert_eq!(node(&snapshot, &key).is_active_window, active, "{key:?}");
        }

        let zoomed: Vec<_> = snapshot
            .nodes()
            .iter()
            .filter(|node| node.is_zoomed)
            .map(|node| node.pane_id.as_str())
            .collect();
        assert_eq!(zoomed, ["%4"]);
        let synced: Vec<_> = snapshot
            .nodes()
            .iter()
            .filter(|node| node.is_sync)
            .map(|node| node.pane_id.as_str())
            .collect();
        assert_eq!(synced, ["%2", "%8"]);
        let current: Vec<_> = snapshot
            .nodes()
            .iter()
            .filter(|node| node.is_current_location)
            .map(|node| node.key.clone())
            .collect();
        assert_eq!(current, vec![key!(pane "$1", "@1", "%1")]);

        let linked: Vec<_> = snapshot
            .nodes()
            .iter()
            .filter(|node| node.key.kind() == NodeKind::Pane && node.window_id == "@4")
            .map(|node| {
                (
                    node.session_id.as_str(),
                    node.window_index,
                    node.pane_id.as_str(),
                )
            })
            .collect();
        assert_eq!(
            linked,
            [
                ("$1", 2, "%6"),
                ("$1", 2, "%7"),
                ("$0", 1, "%6"),
                ("$0", 1, "%7"),
            ]
        );

        let caller = key!(pane "$1", "@1", "%1");
        let selected = snapshot.find(&caller).unwrap();
        assert_eq!(selected, 2);
        assert_eq!(snapshot.nodes()[selected].key, caller);
        assert!(snapshot.nodes()[selected].is_current_location);

        let missing = build_snapshot(&records, "$1", "@1", "%missing");
        assert!(missing.find(&key!(pane "$1", "@1", "%missing")).is_none());
        assert!(missing.nodes().iter().all(|node| !node.is_current_location));
        let blank = build_snapshot(&records, "", "@1", "%1");
        assert!(blank.nodes().iter().all(|node| !node.is_current_location));
    }

    #[test]
    fn search_keeps_ancestors_not_every_child() {
        let snapshot = baseline();
        let before = snapshot.nodes().to_vec();

        assert_eq!(
            row_identity(&snapshot, &snapshot.search("spaced")),
            vec![
                (key!(session "$1"), false, "●".to_string()),
                (key!(window "$1", "@1"), true, "  └─ 0:".to_string()),
            ]
        );
        assert_eq!(
            row_identity(&snapshot, &snapshot.search("spaced")),
            row_identity(&snapshot, &snapshot.search("SPACED"))
        );
        let spaced = snapshot.search("spaced");
        assert_eq!(
            snapshot.nodes()[spaced[1].node_index].display_name,
            "  spaced  name  "
        );
        assert_eq!(
            snapshot.nodes()[spaced[1].node_index].main_name,
            "@  spaced  name  "
        );
        assert_eq!(snapshot.nodes()[spaced[1].node_index].target, "$1:@1.%1");

        let quotes = snapshot.search("quotes");
        assert_eq!(
            row_identity(&snapshot, &quotes),
            vec![
                (key!(session "$1"), false, "●".to_string()),
                (key!(window "$1", "@1"), false, "  └─ 0:".to_string()),
                (
                    key!(pane "$1", "@1", "%3"),
                    true,
                    "     └─ 0.1:".to_string()
                ),
            ]
        );
        assert_eq!(
            quotes[2].node_index,
            snapshot.find(&key!(pane "$1", "@1", "%3")).unwrap()
        );
        assert_ne!(quotes[2].node_index, 2);

        let shared = snapshot.search("shared");
        let shared_panes: Vec<_> = shared
            .iter()
            .filter(|row| snapshot.nodes()[row.node_index].key.kind() == NodeKind::Pane)
            .map(|row| &snapshot.nodes()[row.node_index])
            .collect();
        assert_eq!(
            shared_panes
                .iter()
                .map(|node| node.pane_id.as_str())
                .collect::<Vec<_>>(),
            ["%6", "%6"]
        );
        assert_eq!(
            shared_panes
                .iter()
                .map(|node| {
                    let row = shared
                        .iter()
                        .find(|row| snapshot.nodes()[row.node_index].key == node.key)
                        .unwrap();
                    (
                        node.session_id.as_str(),
                        row.is_direct_match,
                        row.tree_index.as_str(),
                    )
                })
                .collect::<Vec<_>>(),
            [("$1", true, "     └─ 2.0:"), ("$0", true, "     └─ 1.0:")]
        );
        assert!(shared
            .iter()
            .all(|row| snapshot.nodes()[row.node_index].pane_id != "%7"));
        assert_eq!(
            row_identity(&snapshot, &shared),
            vec![
                (key!(session "$1"), false, "●".to_string()),
                (key!(window "$1", "@4"), true, "  └─ 2:".to_string()),
                (
                    key!(pane "$1", "@4", "%6"),
                    true,
                    "     └─ 2.0:".to_string()
                ),
                (key!(session "$0"), false, "●".to_string()),
                (key!(window "$0", "@4"), true, "  └─ 1:".to_string()),
                (
                    key!(pane "$0", "@4", "%6"),
                    true,
                    "     └─ 1.0:".to_string()
                ),
            ]
        );

        assert_eq!(
            row_identity(&snapshot, &snapshot.search("plain")),
            vec![
                (key!(session "$0"), false, "●".to_string()),
                (key!(window "$0", "@0"), true, "  └─ 0:".to_string()),
            ]
        );
        assert_eq!(
            row_identity(&snapshot, &snapshot.search("alpha")),
            vec![(key!(session "$1"), true, "●".to_string())]
        );
        assert!(snapshot.search("GLOBAL_SHOULD_NOT_APPLY").is_empty());
        assert_eq!(snapshot.search(""), snapshot.visible_rows());
        assert_eq!(snapshot.nodes(), before.as_slice());
    }

    #[derive(Clone, Copy)]
    enum Move {
        WindowNext,
        WindowPrev,
        SessionNext,
        SessionPrev,
    }

    fn jump<'a>(
        snapshot: &'a Snapshot,
        rows: &[VisibleRow],
        movement: Move,
        from: &NodeKey,
    ) -> &'a NodeKey {
        let current = rows
            .iter()
            .position(|row| &snapshot.nodes()[row.node_index].key == from)
            .unwrap_or_else(|| panic!("missing {from:?}"));
        let destination = match movement {
            Move::WindowNext => jump_window_next(snapshot.nodes(), rows, current),
            Move::WindowPrev => jump_window_prev(snapshot.nodes(), rows, current),
            Move::SessionNext => jump_session_next(snapshot.nodes(), rows, current),
            Move::SessionPrev => jump_session_prev(snapshot.nodes(), rows, current),
        };
        &snapshot.nodes()[rows[destination].node_index].key
    }

    #[test]
    fn navigation_jumps() {
        let snapshot = baseline();
        let rows = snapshot.visible_rows();
        let cases = [
            (
                Move::WindowNext,
                key!(session "$1"),
                key!(window "$1", "@1"),
            ),
            (
                Move::WindowNext,
                key!(session "$2"),
                key!(window "$2", "@2"),
            ),
            (
                Move::WindowNext,
                key!(session "$0"),
                key!(window "$0", "@0"),
            ),
            (
                Move::WindowNext,
                key!(pane "$1", "@1", "%1"),
                key!(window "$1", "@3"),
            ),
            (
                Move::WindowNext,
                key!(window "$1", "@3"),
                key!(window "$1", "@4"),
            ),
            (
                Move::WindowNext,
                key!(pane "$1", "@4", "%7"),
                key!(window "$2", "@2"),
            ),
            (
                Move::WindowNext,
                key!(window "$0", "@0"),
                key!(window "$0", "@4"),
            ),
            (
                Move::WindowNext,
                key!(pane "$0", "@4", "%7"),
                key!(pane "$0", "@4", "%7"),
            ),
            (Move::WindowPrev, key!(session "$1"), key!(session "$1")),
            (
                Move::WindowPrev,
                key!(session "$2"),
                key!(window "$1", "@4"),
            ),
            (
                Move::WindowPrev,
                key!(session "$0"),
                key!(window "$2", "@2"),
            ),
            (
                Move::WindowPrev,
                key!(pane "$1", "@1", "%1"),
                key!(pane "$1", "@1", "%1"),
            ),
            (
                Move::WindowPrev,
                key!(window "$1", "@3"),
                key!(window "$1", "@1"),
            ),
            (
                Move::WindowPrev,
                key!(pane "$1", "@4", "%7"),
                key!(window "$1", "@3"),
            ),
            (
                Move::WindowPrev,
                key!(window "$0", "@0"),
                key!(window "$2", "@2"),
            ),
            (
                Move::WindowPrev,
                key!(pane "$0", "@4", "%7"),
                key!(window "$0", "@0"),
            ),
            (Move::SessionNext, key!(session "$1"), key!(session "$2")),
            (Move::SessionNext, key!(session "$2"), key!(session "$0")),
            (Move::SessionNext, key!(session "$0"), key!(session "$0")),
            (
                Move::SessionNext,
                key!(pane "$1", "@1", "%1"),
                key!(session "$2"),
            ),
            (
                Move::SessionNext,
                key!(window "$1", "@3"),
                key!(session "$2"),
            ),
            (
                Move::SessionNext,
                key!(pane "$1", "@4", "%7"),
                key!(session "$2"),
            ),
            (
                Move::SessionNext,
                key!(window "$0", "@0"),
                key!(window "$0", "@0"),
            ),
            (
                Move::SessionNext,
                key!(pane "$0", "@4", "%7"),
                key!(pane "$0", "@4", "%7"),
            ),
            (Move::SessionPrev, key!(session "$1"), key!(session "$1")),
            (Move::SessionPrev, key!(session "$2"), key!(session "$1")),
            (Move::SessionPrev, key!(session "$0"), key!(session "$2")),
            (
                Move::SessionPrev,
                key!(pane "$1", "@1", "%1"),
                key!(pane "$1", "@1", "%1"),
            ),
            (
                Move::SessionPrev,
                key!(window "$1", "@3"),
                key!(window "$1", "@3"),
            ),
            (
                Move::SessionPrev,
                key!(pane "$1", "@4", "%7"),
                key!(pane "$1", "@4", "%7"),
            ),
            (
                Move::SessionPrev,
                key!(window "$0", "@0"),
                key!(session "$2"),
            ),
            (
                Move::SessionPrev,
                key!(pane "$0", "@4", "%7"),
                key!(session "$2"),
            ),
        ];
        for (movement, from, to) in cases {
            assert_eq!(jump(&snapshot, &rows, movement, &from), &to, "{from:?}");
        }

        let filtered = snapshot.search("shared");
        let filtered_cases = [
            (
                Move::WindowNext,
                key!(session "$1"),
                key!(window "$1", "@4"),
            ),
            (
                Move::WindowNext,
                key!(window "$1", "@4"),
                key!(window "$0", "@4"),
            ),
            (
                Move::WindowNext,
                key!(pane "$1", "@4", "%6"),
                key!(window "$0", "@4"),
            ),
            (
                Move::WindowNext,
                key!(window "$0", "@4"),
                key!(window "$0", "@4"),
            ),
            (
                Move::WindowNext,
                key!(pane "$0", "@4", "%6"),
                key!(pane "$0", "@4", "%6"),
            ),
            (
                Move::WindowPrev,
                key!(session "$0"),
                key!(window "$1", "@4"),
            ),
            (Move::WindowPrev, key!(session "$1"), key!(session "$1")),
            (
                Move::SessionNext,
                key!(window "$1", "@4"),
                key!(session "$0"),
            ),
            (
                Move::SessionNext,
                key!(pane "$0", "@4", "%6"),
                key!(pane "$0", "@4", "%6"),
            ),
            (
                Move::SessionPrev,
                key!(window "$0", "@4"),
                key!(session "$1"),
            ),
            (
                Move::SessionPrev,
                key!(pane "$1", "@4", "%6"),
                key!(pane "$1", "@4", "%6"),
            ),
        ];
        for (movement, from, to) in filtered_cases {
            assert_eq!(jump(&snapshot, &filtered, movement, &from), &to, "{from:?}");
        }
    }

    #[test]
    fn casefold_search_matches_sharp_s_and_sigma() {
        let records = vec![rec(
            "$1",
            "Straße",
            1,
            "@1",
            0,
            "notes",
            1,
            "%1",
            0,
            "Σ",
            "/tmp".to_string(),
            1,
            0,
            "",
            "",
            "",
            0,
            0,
        )];
        let snapshot = build_snapshot(&records, "", "", "");
        let session_only = vec![(key!(session "$1"), true, "●".to_string())];
        assert_eq!(
            row_identity(&snapshot, &snapshot.search("STRASSE")),
            session_only
        );
        assert_eq!(
            row_identity(&snapshot, &snapshot.search("strasse")),
            session_only
        );
        assert_eq!(
            row_identity(&snapshot, &snapshot.search("straße")),
            session_only
        );

        let sigma = vec![
            (key!(session "$1"), false, "●".to_string()),
            (key!(window "$1", "@1"), false, "  └─ 0:".to_string()),
            (
                key!(pane "$1", "@1", "%1"),
                true,
                "     └─ 0.0:".to_string(),
            ),
        ];
        assert_eq!(row_identity(&snapshot, &snapshot.search("σ")), sigma);
        assert_eq!(row_identity(&snapshot, &snapshot.search("ς")), sigma);
        assert_eq!(row_identity(&snapshot, &snapshot.search("Σ")), sigma);

        let composed = vec![rec(
            "$1",
            "É",
            1,
            "@1",
            0,
            "notes",
            1,
            "%1",
            0,
            "title",
            "/tmp".to_string(),
            1,
            0,
            "",
            "",
            "",
            0,
            0,
        )];
        let composed = build_snapshot(&composed, "", "", "");
        assert_eq!(
            row_identity(&composed, &composed.search("é")),
            vec![(key!(session "$1"), true, "●".to_string())]
        );
        assert!(composed.search("e\u{301}").is_empty());
        assert_eq!(composed.nodes()[0].session_name, "É");
    }

    #[test]
    fn replaced_snapshot_finds_the_stored_key_and_rebuilds_rows() {
        let mut records = baseline_records();
        let original = build_snapshot(&records, CALLER_SESSION, CALLER_WINDOW, CALLER_PANE);
        let caller = key!(pane "$1", "@1", "%1");
        let stale_index = original.visible_rows()[original.find(&caller).unwrap()].node_index;
        assert_eq!(original.nodes()[stale_index].key, caller);
        let original_nodes = original.nodes().to_vec();

        records.push(rec(
            "$9",
            "aaa",
            1,
            "@9",
            0,
            "ahead",
            1,
            "%90",
            0,
            "ahead",
            "/tmp".to_string(),
            1,
            0,
            "",
            "",
            "",
            0,
            0,
        ));
        let shifted = build_snapshot(&records, CALLER_SESSION, CALLER_WINDOW, CALLER_PANE);
        assert_eq!(original.nodes(), original_nodes.as_slice());
        assert_ne!(shifted.nodes()[stale_index].key, caller);

        let new_index = shifted.find(&caller).unwrap();
        assert_ne!(new_index, stale_index);
        let rebuilt = shifted.visible_rows();
        assert_eq!(rebuilt[new_index].node_index, new_index);
        assert_eq!(shifted.nodes()[rebuilt[new_index].node_index].key, caller);
        assert_eq!(rebuilt[new_index].tree_index, "  │  ├─ 0.0:");
        assert!(rebuilt[new_index].is_direct_match);

        let old_search = original.search("spaced");
        let new_search = shifted.search("spaced");
        assert_ne!(old_search[1].node_index, new_search[1].node_index);
        assert_eq!(
            original.nodes()[old_search[1].node_index].key,
            shifted.nodes()[new_search[1].node_index].key
        );
        assert_eq!(old_search[1].tree_index, new_search[1].tree_index);
        assert_eq!(old_search[1].tree_index, "  └─ 0:");
        assert_eq!(original.nodes(), original_nodes.as_slice());
    }
}
