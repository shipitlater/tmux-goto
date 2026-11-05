//! Picker input decoding, frame rendering, terminal control, and the event loop.
//!
//! [`input`] and [`render`] do not change the terminal or wait for events.
//! [`terminal`] owns raw mode, signal wakeups, and the shared idle wait.
//! [`app`] owns the snapshot, visible rows, bell set, and mode transitions.

pub mod app;
pub mod input;
pub mod render;
pub mod terminal;
