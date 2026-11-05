//! Incremental UTF-8, CSI, SS3, and SGR mouse decoding.
//!
//! The decoder returns logical key and mouse events. Incomplete UTF-8, a lone
//! Esc, the CSI/SS3 prefixes `Esc[` and `EscO`, and an SGR sequence that has
//! not yet reached `M` or `m` stay buffered. Call [`InputDecoder::resolve_idle`]
//! after the wait window with no further bytes: a lone Esc becomes Esc, other
//! CSI/SS3 prefixes are dropped, and an unfinished mouse sequence is kept.
//! The caller decides when the wait window has elapsed.

use icu_properties::props::{EnumeratedProperty, GeneralCategory};

/// A decoded key. `name` is a logical key or one Unicode scalar.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Key {
    pub name: String,
}

impl Key {
    pub fn new(name: impl Into<String>) -> Self {
        Self { name: name.into() }
    }
}

/// An SGR 1006 mouse event. Coordinates are 1-based, as in the sequence.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Mouse {
    pub button: u64,
    pub column: u64,
    pub row: u64,
    pub released: bool,
}

/// One completed input event.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Event {
    Key(Key),
    Mouse(Mouse),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Pending {
    None,
    Prefix,
    Mouse,
}

enum Consume {
    Event(Event),
    Waiting,
    Skip,
}

/// Decode a byte stream without blocking for more input.
#[derive(Debug)]
pub struct InputDecoder {
    utf8: Utf8Decoder,
    buffer: String,
    pending: Pending,
}

impl Default for InputDecoder {
    fn default() -> Self {
        Self::new()
    }
}

impl InputDecoder {
    pub fn new() -> Self {
        Self {
            utf8: Utf8Decoder::new(),
            buffer: String::new(),
            pending: Pending::None,
        }
    }

    /// Append bytes and return every event that is now complete.
    ///
    /// A chunk containing Ctrl+C yields only that key. Bytes already held
    /// from an earlier incomplete sequence are discarded with the chunk.
    pub fn feed(&mut self, data: &[u8]) -> Vec<Event> {
        if data.contains(&0x03) {
            self.buffer.clear();
            self.pending = Pending::None;
            self.utf8.reset();
            return vec![Event::Key(Key::new("ctrl-c"))];
        }
        self.buffer.push_str(&self.utf8.decode(data));
        self.drain()
    }

    /// True when the buffer may complete with another byte or an idle timeout.
    ///
    /// Incomplete UTF-8 does not set this. Only a lone Esc, a CSI/SS3 prefix,
    /// or an unfinished mouse sequence does.
    pub fn needs_more(&self) -> bool {
        self.pending != Pending::None
    }

    /// Finish the wait window.
    ///
    /// A lone Esc becomes Esc. Any other CSI/SS3 prefix is dropped. An
    /// unfinished mouse sequence stays in the buffer.
    pub fn resolve_idle(&mut self) -> Vec<Event> {
        if self.pending == Pending::Prefix {
            let lone_escape = self.buffer == "\u{1b}";
            self.buffer.clear();
            self.pending = Pending::None;
            if lone_escape {
                return vec![Event::Key(Key::new("esc"))];
            }
            return Vec::new();
        }
        self.pending = Pending::None;
        Vec::new()
    }

    fn drain(&mut self) -> Vec<Event> {
        let mut events = Vec::new();
        self.pending = Pending::None;
        while !self.buffer.is_empty() {
            if !self.buffer.starts_with('\u{1b}') {
                let ch = self.buffer.chars().next().expect("buffer is not empty");
                self.buffer = skip_chars(&self.buffer, 1).to_string();
                events.push(Event::Key(key_from_char(ch)));
                continue;
            }
            match self.consume_escape() {
                Consume::Waiting => return events,
                Consume::Event(event) => events.push(event),
                Consume::Skip => {}
            }
        }
        events
    }

    fn consume_escape(&mut self) -> Consume {
        let buf = self.buffer.clone();
        if buf.starts_with("\u{1b}[<") {
            if let Some((mouse, end)) = parse_mouse(&buf) {
                self.buffer = buf[end..].to_string();
                return Consume::Event(Event::Mouse(mouse));
            }
            if !buf.contains('M') && !buf.contains('m') {
                self.pending = Pending::Mouse;
                return Consume::Waiting;
            }
            let end = match (buf.find('M'), buf.find('m')) {
                (Some(upper), Some(lower)) => upper.min(lower),
                (Some(upper), None) => upper,
                (None, Some(lower)) => lower,
                (None, None) => unreachable!("M or m was present"),
            };
            self.buffer = buf[end + 1..].to_string();
            return Consume::Skip;
        }

        if buf == "\u{1b}" || buf == "\u{1b}[" || buf == "\u{1b}O" {
            self.pending = Pending::Prefix;
            return Consume::Waiting;
        }

        const SEQUENCES: &[(&str, &str)] = &[
            ("\u{1b}[A", "up"),
            ("\u{1b}OA", "up"),
            ("\u{1b}[B", "down"),
            ("\u{1b}OB", "down"),
            ("\u{1b}[C", "right"),
            ("\u{1b}OC", "right"),
            ("\u{1b}[D", "left"),
            ("\u{1b}OD", "left"),
            ("\u{1b}[H", "home"),
            ("\u{1b}OH", "home"),
            ("\u{1b}[1~", "home"),
            ("\u{1b}[F", "end"),
            ("\u{1b}OF", "end"),
            ("\u{1b}[4~", "end"),
            ("\u{1b}[3~", "delete"),
        ];
        for (sequence, name) in SEQUENCES {
            if let Some(rest) = buf.strip_prefix(sequence) {
                self.buffer = rest.to_string();
                return Consume::Event(Event::Key(Key::new(*name)));
            }
        }
        for sequence in ["\u{1b}[1~", "\u{1b}[3~", "\u{1b}[4~"] {
            if sequence.starts_with(&buf) {
                self.pending = Pending::Prefix;
                return Consume::Waiting;
            }
        }

        let mut end = 0;
        for (index, (byte_index, ch)) in buf.char_indices().enumerate() {
            end = byte_index + ch.len_utf8();
            if index > 0 && (is_python_letter(ch) || ch == '~') {
                break;
            }
        }
        self.buffer = buf[end..].to_string();
        Consume::Skip
    }
}

fn key_from_char(ch: char) -> Key {
    let name = match ch {
        '\r' | '\n' => "enter".to_string(),
        '\u{7f}' | '\u{08}' => "backspace".to_string(),
        other => other.to_string(),
    };
    Key { name }
}

fn skip_chars(text: &str, count: usize) -> &str {
    let mut chars = text.chars();
    for _ in 0..count {
        chars.next();
    }
    chars.as_str()
}

fn parse_mouse(buf: &str) -> Option<(Mouse, usize)> {
    const PREFIX: &str = "\u{1b}[<";
    if !buf.starts_with(PREFIX) {
        return None;
    }
    let bytes = buf.as_bytes();
    let mut index = PREFIX.len();
    let button = read_u64(bytes, &mut index)?;
    if bytes.get(index) != Some(&b';') {
        return None;
    }
    index += 1;
    let column = read_u64(bytes, &mut index)?;
    if bytes.get(index) != Some(&b';') {
        return None;
    }
    index += 1;
    let row = read_u64(bytes, &mut index)?;
    let released = match bytes.get(index)? {
        b'M' => false,
        b'm' => true,
        _ => return None,
    };
    index += 1;
    Some((
        Mouse {
            button,
            column,
            row,
            released,
        },
        index,
    ))
}

fn read_u64(bytes: &[u8], index: &mut usize) -> Option<u64> {
    let start = *index;
    while bytes.get(*index).is_some_and(u8::is_ascii_digit) {
        *index += 1;
    }
    if *index == start {
        return None;
    }
    std::str::from_utf8(&bytes[start..*index])
        .ok()?
        .parse()
        .ok()
}

/// Python `str.isalpha` is general category `L`.
fn is_python_letter(ch: char) -> bool {
    matches!(
        GeneralCategory::for_char(ch),
        GeneralCategory::UppercaseLetter
            | GeneralCategory::LowercaseLetter
            | GeneralCategory::TitlecaseLetter
            | GeneralCategory::ModifierLetter
            | GeneralCategory::OtherLetter
    )
}

/// Incremental UTF-8 with Python's `errors="replace"` rules.
///
/// A valid prefix stays buffered. An ill-formed byte is replaced without
/// waiting. A surrogate prefix (`ED` plus `A0`–`BF`) stays buffered until the
/// third byte arrives, matching CPython's incremental decoder.
#[derive(Debug)]
struct Utf8Decoder {
    pending: Vec<u8>,
}

enum Step {
    Char(char, usize),
    Bad { bytes: usize },
    NeedMore,
}

impl Utf8Decoder {
    fn new() -> Self {
        Self {
            pending: Vec::new(),
        }
    }

    fn reset(&mut self) {
        self.pending.clear();
    }

    fn decode(&mut self, input: &[u8]) -> String {
        let mut data = std::mem::take(&mut self.pending);
        data.extend_from_slice(input);
        let mut out = String::new();
        let mut index = 0;
        while index < data.len() {
            match step(&data[index..]) {
                Step::Char(ch, size) => {
                    out.push(ch);
                    index += size;
                }
                Step::Bad { bytes } => {
                    out.push('\u{FFFD}');
                    index += bytes;
                }
                Step::NeedMore => {
                    self.pending.extend_from_slice(&data[index..]);
                    break;
                }
            }
        }
        out
    }
}

fn step(bytes: &[u8]) -> Step {
    let lead = bytes[0];
    if lead < 0x80 {
        return Step::Char(lead as char, 1);
    }
    let Some(need) = sequence_len(lead) else {
        return Step::Bad { bytes: 1 };
    };
    if bytes.len() == 1 {
        return Step::NeedMore;
    }
    let second = bytes[1];
    if !is_continuation(second) {
        return Step::Bad { bytes: 1 };
    }
    if lead == 0xED && (0xA0..=0xBF).contains(&second) {
        if bytes.len() < 3 {
            return Step::NeedMore;
        }
        return Step::Bad { bytes: 1 };
    }
    if !second_ok(lead, second) {
        return Step::Bad { bytes: 1 };
    }
    let mut got = 2;
    while got < need {
        if bytes.len() == got {
            return Step::NeedMore;
        }
        if !is_continuation(bytes[got]) {
            return Step::Bad { bytes: got };
        }
        got += 1;
    }
    match scalar(bytes, need) {
        Some(ch) => Step::Char(ch, need),
        None => Step::Bad { bytes: 1 },
    }
}

fn sequence_len(lead: u8) -> Option<usize> {
    match lead {
        0xC2..=0xDF => Some(2),
        0xE0..=0xEF => Some(3),
        0xF0..=0xF4 => Some(4),
        _ => None,
    }
}

fn is_continuation(byte: u8) -> bool {
    (0x80..=0xBF).contains(&byte)
}

fn second_ok(lead: u8, second: u8) -> bool {
    match lead {
        0xE0 => (0xA0..=0xBF).contains(&second),
        0xED => (0x80..=0x9F).contains(&second),
        0xF0 => (0x90..=0xBF).contains(&second),
        0xF4 => (0x80..=0x8F).contains(&second),
        0xC2..=0xDF | 0xE1..=0xEC | 0xEE..=0xEF | 0xF1..=0xF3 => is_continuation(second),
        _ => false,
    }
}

fn scalar(bytes: &[u8], need: usize) -> Option<char> {
    let value = match need {
        2 => ((bytes[0] as u32 & 0x1F) << 6) | (bytes[1] as u32 & 0x3F),
        3 => {
            ((bytes[0] as u32 & 0x0F) << 12)
                | ((bytes[1] as u32 & 0x3F) << 6)
                | (bytes[2] as u32 & 0x3F)
        }
        4 => {
            ((bytes[0] as u32 & 0x07) << 18)
                | ((bytes[1] as u32 & 0x3F) << 12)
                | ((bytes[2] as u32 & 0x3F) << 6)
                | (bytes[3] as u32 & 0x3F)
        }
        _ => return None,
    };
    char::from_u32(value)
}

#[cfg(test)]
mod tests {
    use super::{Event, InputDecoder, Key, Mouse};

    fn key(name: &str) -> Event {
        Event::Key(Key::new(name))
    }

    fn mouse(button: u64, column: u64, row: u64, released: bool) -> Event {
        Event::Mouse(Mouse {
            button,
            column,
            row,
            released,
        })
    }

    fn names(events: &[Event]) -> Vec<&str> {
        events
            .iter()
            .map(|event| match event {
                Event::Key(key) => key.name.as_str(),
                Event::Mouse(_) => panic!("expected a key"),
            })
            .collect()
    }

    #[test]
    fn split_rename_editing_keys() {
        let sequences = [
            (&b"\x1b[D"[..], "left"),
            (&b"\x1bOC"[..], "right"),
            (&b"\x1b[1~"[..], "home"),
            (&b"\x1b[4~"[..], "end"),
            (&b"\x1b[3~"[..], "delete"),
        ];
        for (sequence, name) in sequences {
            for split in 1..sequence.len() {
                let mut decoder = InputDecoder::new();
                assert_eq!(
                    decoder.feed(&sequence[..split]),
                    Vec::new(),
                    "{name} at {split}"
                );
                assert!(decoder.needs_more(), "{name} at {split}");
                assert_eq!(
                    decoder.feed(&sequence[split..]),
                    vec![key(name)],
                    "{name} at {split}"
                );
            }
        }
    }

    #[test]
    fn split_utf8_csi_ss3_and_mouse_sequences() {
        let hangul = "한".as_bytes();
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(&hangul[..2]), Vec::new());
        assert!(!decoder.needs_more());
        assert_eq!(decoder.feed(&hangul[2..]), vec![key("한")]);

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert!(decoder.needs_more());
        assert_eq!(decoder.feed(b"["), Vec::new());
        assert_eq!(decoder.feed(b"A"), vec![key("up")]);

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert_eq!(decoder.feed(b"O"), Vec::new());
        assert_eq!(decoder.feed(b"B"), vec![key("down")]);

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b[<"), Vec::new());
        assert!(decoder.needs_more());
        assert_eq!(decoder.resolve_idle(), Vec::new());
        assert!(!decoder.needs_more());
        assert_eq!(decoder.feed(b"0;4;5"), Vec::new());
        assert_eq!(decoder.feed(b"M"), vec![mouse(0, 4, 5, false)]);
        assert_eq!(decoder.feed(b"\x1b[<65;1;2m"), vec![mouse(65, 1, 2, true)]);
    }

    #[test]
    fn lone_escape_fast_input_and_ctrl_c() {
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert_eq!(decoder.resolve_idle(), vec![key("esc")]);
        assert_eq!(decoder.feed(b"q"), vec![key("q")]);

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert_eq!(decoder.feed(b"q"), Vec::new());
        assert!(!decoder.needs_more());

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b["), Vec::new());
        assert_eq!(decoder.resolve_idle(), Vec::new());
        assert_eq!(decoder.feed(b"A"), vec![key("A")]);

        assert_eq!(
            names(&decoder.feed("j\u{1b}[Ak\u{1b}OB한".as_bytes())),
            ["j", "up", "k", "down", "한"]
        );
        assert_eq!(
            names(&decoder.feed(b"\r\n\x7f\x08")),
            ["enter", "enter", "backspace", "backspace"]
        );
        assert_eq!(decoder.feed(b"j\x03k"), vec![key("ctrl-c")]);
        assert_eq!(decoder.feed(b"q"), vec![key("q")]);
        assert_eq!(decoder.feed(b"\x1b[Zj"), vec![key("j")]);
        assert_eq!(decoder.feed(b"\x1b[<;Mj"), vec![key("j")]);
    }

    #[test]
    fn mouse_prefix_keeps_earlier_keys() {
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"j\x1b[<0;1;2"), vec![key("j")]);
        assert!(decoder.needs_more());
        assert_eq!(decoder.resolve_idle(), Vec::new());
        assert_eq!(decoder.feed(b"M"), vec![mouse(0, 1, 2, false)]);
    }

    #[test]
    fn decoded_jjk_is_three_row_keys() {
        // Row movement belongs to the event loop. This only checks the events.
        let mut decoder = InputDecoder::new();
        assert_eq!(names(&decoder.feed(b"jjk")), ["j", "j", "k"]);
    }

    #[test]
    fn unfinished_escape_waits_for_bytes_or_resolve_idle() {
        for (prefix, suffix) in [
            (b"\x1b".as_slice(), b"[A".as_slice()),
            (b"\x1b[", b"A"),
            (b"\x1bO", b"A"),
        ] {
            let mut decoder = InputDecoder::new();
            assert_eq!(decoder.feed(prefix), Vec::new());
            assert!(decoder.needs_more());
            assert_eq!(decoder.feed(suffix), vec![key("up")]);
            assert!(!decoder.needs_more());
        }

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert_eq!(decoder.resolve_idle(), vec![key("esc")]);

        for prefix in [b"\x1b[".as_slice(), b"\x1bO".as_slice()] {
            let mut decoder = InputDecoder::new();
            assert_eq!(decoder.feed(prefix), Vec::new());
            assert_eq!(decoder.resolve_idle(), Vec::new());
            assert!(!decoder.needs_more());
            assert_eq!(decoder.feed(b"A"), vec![key("A")]);
        }
    }

    #[test]
    fn each_split_chunk_keeps_the_same_buffer_rules() {
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b"), Vec::new());
        assert!(decoder.needs_more());
        assert_eq!(decoder.feed(b"["), Vec::new());
        assert!(decoder.needs_more());
        assert_eq!(decoder.feed(b"A"), vec![key("up")]);
        assert!(!decoder.needs_more());
    }

    #[test]
    fn unfinished_mouse_sequence_is_kept_across_resolve_idle() {
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b[<0;1;2"), Vec::new());
        assert!(decoder.needs_more());
        assert_eq!(decoder.resolve_idle(), Vec::new());
        assert!(!decoder.needs_more());
        assert_eq!(decoder.feed(b"M"), vec![mouse(0, 1, 2, false)]);
    }

    #[test]
    fn ctrl_c_discards_a_buffered_escape() {
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\x1b["), Vec::new());
        assert_eq!(decoder.feed(b"\x03"), vec![key("ctrl-c")]);
        assert!(!decoder.needs_more());
        assert_eq!(decoder.feed(b"A"), vec![key("A")]);
    }

    #[test]
    fn resolve_idle_does_not_finish_incomplete_utf8() {
        let hangul = "한".as_bytes();
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(&hangul[..2]), Vec::new());
        assert_eq!(decoder.resolve_idle(), Vec::new());
        assert_eq!(decoder.feed(&hangul[2..]), vec![key("한")]);
    }

    #[test]
    fn invalid_utf8_matches_python_replace() {
        let cases: &[(&[u8], &[&str])] = &[
            (b"\xff", &["\u{FFFD}"]),
            (b"\xc3\x28", &["\u{FFFD}", "("]),
            (b"\xe0\x80\x80", &["\u{FFFD}", "\u{FFFD}", "\u{FFFD}"]),
            (b"\xed\xa0\x80", &["\u{FFFD}", "\u{FFFD}", "\u{FFFD}"]),
            (b"\xe0\xa0 ", &["\u{FFFD}", " "]),
            (
                b"\xf5\x80\x80\x80",
                &["\u{FFFD}", "\u{FFFD}", "\u{FFFD}", "\u{FFFD}"],
            ),
        ];
        for (bytes, expected) in cases {
            let mut decoder = InputDecoder::new();
            assert_eq!(names(&decoder.feed(bytes)), *expected, "{bytes:?}");
        }

        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(b"\xed\xa0"), Vec::new());
        assert!(!decoder.needs_more());
        assert_eq!(
            names(&decoder.feed(b"\x80")),
            ["\u{FFFD}", "\u{FFFD}", "\u{FFFD}"]
        );

        let emoji = "😀".as_bytes();
        let mut decoder = InputDecoder::new();
        assert_eq!(decoder.feed(&emoji[..2]), Vec::new());
        assert_eq!(names(&decoder.feed(&emoji[2..])), ["😀"]);
    }
}
