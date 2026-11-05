//! Picker input decoding and frame rendering.
//!
//! These modules do not change the terminal or wait for events. The event
//! loop owns the idle clock, and the caller owns the snapshot and bell set.

pub mod input;
pub mod render;
