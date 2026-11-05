//! Picker input decoding, frame rendering, and terminal control.
//!
//! [`input`] and [`render`] do not change the terminal or wait for events.
//! [`terminal`] owns raw mode, signal wakeups, and the shared idle wait.
//! The picker loop owns snapshots, bell sets, and mode transitions.

pub mod input;
pub mod render;
pub mod terminal;
