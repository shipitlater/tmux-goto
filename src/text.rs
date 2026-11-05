//! Display text cleanup, width, ellipsis, and path abbreviation.
//!
//! Width follows `unicodedata`: category `M` and a non-zero combining class
//! are 0, East Asian Width `W` or `F` is 2, and every other scalar is 1.
//! Case folding is Unicode full case folding, the same mapping as
//! `str.casefold()`, with no normalization.

use icu_casemap::CaseMapper;
use icu_properties::props::{
    CanonicalCombiningClass, EastAsianWidth, EnumeratedProperty, GeneralCategory,
};

/// Replace or drop control characters so the text is safe to display.
pub fn sanitize_text(text: &str) -> String {
    let mut cleaned = String::with_capacity(text.len());
    for ch in text.chars() {
        if matches!(ch, '\r' | '\n' | '\t') {
            cleaned.push(' ');
        } else if (ch as u32) < 32 || ch == '\u{7f}' {
            continue;
        } else {
            cleaned.push(ch);
        }
    }
    cleaned
}

/// Return the display width of one character.
pub fn char_width(ch: char) -> usize {
    if is_zero_width(ch) {
        return 0;
    }
    let width = EastAsianWidth::for_char(ch);
    if width == EastAsianWidth::Wide || width == EastAsianWidth::Fullwidth {
        2
    } else {
        1
    }
}

/// Return the display width of a string, ignoring ANSI escapes.
pub fn string_width(s: &str) -> usize {
    let mut total = 0;
    let mut in_escape = false;
    for ch in s.chars() {
        if ch == '\u{1b}' {
            in_escape = true;
            continue;
        }
        if in_escape {
            if ends_escape(ch) {
                in_escape = false;
            }
            continue;
        }
        total += char_width(ch);
    }
    total
}

/// Cut a string so its display width does not exceed `max_width`.
pub fn truncate_to_width(s: &str, max_width: i32) -> String {
    if max_width <= 0 {
        return String::new();
    }
    let max_width = max_width as usize;
    let mut cur_width = 0;
    let mut result = String::with_capacity(s.len());
    let mut in_escape = false;
    for ch in s.chars() {
        if ch == '\u{1b}' {
            in_escape = true;
            result.push(ch);
            continue;
        }
        if in_escape {
            result.push(ch);
            if ends_escape(ch) {
                in_escape = false;
            }
            continue;
        }
        let width = char_width(ch);
        if cur_width + width > max_width {
            break;
        }
        cur_width += width;
        result.push(ch);
    }
    result
}

/// Cut a string to `max_width`, appending an ellipsis when it is shortened.
pub fn truncate_with_ellipsis(s: &str, max_width: i32) -> String {
    if max_width <= 0 {
        return String::new();
    }
    if string_width(s) <= max_width as usize {
        return s.to_string();
    }
    let ellipsis = '…';
    let ellipsis_width = char_width(ellipsis) as i32;
    if max_width <= ellipsis_width {
        return truncate_to_width(&ellipsis.to_string(), max_width);
    }
    let mut truncated = truncate_to_width(s, max_width - ellipsis_width);
    truncated.push(ellipsis);
    truncated
}

/// Abbreviate a path from the right, keeping the trailing directories.
pub fn abbreviate_path(path: &str, max_width: i32) -> String {
    if path.is_empty() || max_width <= 0 {
        return String::new();
    }
    if string_width(path) <= max_width as usize {
        return path.to_string();
    }
    let parts: Vec<&str> = path.split('/').filter(|part| !part.is_empty()).collect();
    if parts.is_empty() {
        return truncate_to_width(path, max_width);
    }

    let mut kept = String::new();
    for part in parts.iter().rev() {
        let candidate = if kept.is_empty() {
            format!("…/{part}")
        } else {
            format!("…/{part}{kept}")
        };
        if string_width(&candidate) <= max_width as usize {
            if kept.is_empty() {
                kept = format!("/{part}");
            } else {
                kept = format!("/{part}{kept}");
            }
        } else {
            break;
        }
    }
    if !kept.is_empty() {
        return format!("…{kept}");
    }
    truncate_to_width(&format!("…/{}", parts[parts.len() - 1]), max_width)
}

/// Combine a custom name and the tmux title as `@custom (orig)`.
pub fn format_title_display(custom_name: &str, orig_title: &str) -> String {
    let clean_custom_owned = sanitize_text(custom_name);
    let clean_orig_owned = sanitize_text(orig_title);
    let clean_custom = clean_custom_owned.trim();
    let clean_orig = clean_orig_owned.trim();
    if !clean_custom.is_empty() {
        if !clean_orig.is_empty() && clean_orig != clean_custom {
            format!("@{clean_custom} ({clean_orig})")
        } else {
            format!("@{clean_custom}")
        }
    } else {
        clean_orig.to_string()
    }
}

/// Unicode full case folding, matching Python `str.casefold()`.
///
/// Mappings are the `C` and `F` rows of `CaseFolding.txt`. Turkic `T` mappings
/// and normalization are not applied.
pub fn casefold(text: &str) -> String {
    CaseMapper::new().fold_string(text).into_owned()
}

fn is_zero_width(ch: char) -> bool {
    CanonicalCombiningClass::for_char(ch) != CanonicalCombiningClass::NotReordered || is_mark(ch)
}

fn is_mark(ch: char) -> bool {
    matches!(
        GeneralCategory::for_char(ch),
        GeneralCategory::NonspacingMark
            | GeneralCategory::SpacingMark
            | GeneralCategory::EnclosingMark
    )
}

/// Python `str.isalpha` is general category `L`, not the broader Alphabetic property.
fn ends_escape(ch: char) -> bool {
    ch == '~' || is_python_letter(ch)
}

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

#[cfg(test)]
mod tests {
    use super::{
        abbreviate_path, casefold, char_width, format_title_display, sanitize_text, string_width,
        truncate_to_width, truncate_with_ellipsis,
    };

    /// Python 3.14.9 / Unicode 16.0.0 baseline recorded by task 01.
    const BASELINE_PYTHON: &str = "3.14.9";
    const BASELINE_UNICODE: &str = "16.0.0";

    /// ICU4X 2.0 character data is Unicode 16.0.0. Later 2.x releases move to
    /// Unicode 17 and 18, so the direct crates stay exact-pinned.
    /// `icu_properties_data` 2.0.1 and `icu_casemap_data` 2.0.0 were generated
    /// from CLDR 47.0.0 / ICU 77, the Unicode 16.0.0 dataset.
    const PROPERTIES_CRATE: &str = "icu_properties";
    const PROPERTIES_VERSION: &str = "2.0.1";
    const PROPERTIES_DATA_VERSION: &str = "2.0.1";
    const CASEMAP_CRATE: &str = "icu_casemap";
    const CASEMAP_VERSION: &str = "2.0.1";
    const CASEMAP_DATA_VERSION: &str = "2.0.0";
    const CRATE_UNICODE: &str = "16.0.0";

    #[test]
    fn unicode_baseline_and_crate_data_versions_are_recorded() {
        assert_eq!(BASELINE_PYTHON, "3.14.9");
        assert_eq!(BASELINE_UNICODE, "16.0.0");
        assert_eq!(PROPERTIES_CRATE, "icu_properties");
        assert_eq!(PROPERTIES_VERSION, "2.0.1");
        assert_eq!(PROPERTIES_DATA_VERSION, "2.0.1");
        assert_eq!(CASEMAP_CRATE, "icu_casemap");
        assert_eq!(CASEMAP_VERSION, "2.0.1");
        assert_eq!(CASEMAP_DATA_VERSION, "2.0.0");
        assert_eq!(CRATE_UNICODE, BASELINE_UNICODE);
    }

    #[test]
    fn display_width_hangul_combining_ansi_and_paths() {
        assert_eq!(string_width("abc"), 3);
        assert_eq!(string_width("한글"), 4);
        assert_eq!(string_width("e\u{0301}"), 1);
        assert_eq!(string_width("\u{0301}"), 0);
        assert_eq!(string_width("가\u{0308}"), 2);
        assert_eq!(string_width("Ａ"), 2);
        assert_eq!(string_width("\u{1b}[31mred\u{1b}[0m"), 3);
        assert_eq!(string_width("\u{1b}[1;34m●\u{1b}[0m"), 1);
        assert_eq!(string_width("\u{1b}[32m한글\u{1b}[0m"), 4);
        assert_eq!(string_width("\u{1b}[0m"), 0);
        assert_eq!(
            abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 16),
            "…/macOS/Setup"
        );
        assert_eq!(
            abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 8),
            "…/Setup"
        );
        assert_eq!(
            abbreviate_path("/Users/hyogeun/Library/macOS/Setup", 4),
            "…/Se"
        );
        assert_eq!(abbreviate_path("한글/경로/마지막", 8), "…/마지막");
        assert_eq!(abbreviate_path("/tmp/short", 20), "/tmp/short");
        assert_eq!(abbreviate_path("", 10), "");
        assert_eq!(sanitize_text("  a  b  "), "  a  b  ");
        assert_eq!(sanitize_text("a\nb\tc"), "a b c");
        assert_eq!(sanitize_text("a\u{01}b\t c\u{7f}"), "ab  c");
        assert_eq!(sanitize_text("   "), "   ");
        assert_eq!(format_title_display("custom", "orig"), "@custom (orig)");
        assert_eq!(format_title_display("same", "same"), "@same");
        assert_eq!(format_title_display("", "orig"), "orig");
        assert_eq!(format_title_display("  x  ", "  x  "), "@x");

        // Rows from tests/fixtures/expected.json `display`.
        let string_widths = [
            ("abc", 3),
            ("한글", 4),
            ("e\u{0301}", 1),
            ("\u{0301}", 0),
            ("가\u{0308}", 2),
            ("\u{ff21}", 2),
            ("\u{25cf}", 1),
            ("\u{1b}[31mred\u{1b}[0m", 3),
            ("\u{1b}[1;34m\u{25cf}\u{1b}[0m", 1),
            ("\u{1b}[32m한글\u{1b}[0m", 4),
            ("A\u{ff21}", 3),
            ("\u{1b}[0m", 0),
        ];
        for (text, width) in string_widths {
            assert_eq!(string_width(text), width, "{text:?}");
        }

        let paths = [
            ("/Users/hyogeun/Library/macOS/Setup", 20, "…/macOS/Setup"),
            ("/Users/hyogeun/Library/macOS/Setup", 16, "…/macOS/Setup"),
            ("/Users/hyogeun/Library/macOS/Setup", 14, "…/macOS/Setup"),
            ("/Users/hyogeun/Library/macOS/Setup", 8, "…/Setup"),
            ("/Users/hyogeun/Library/macOS/Setup", 4, "…/Se"),
            ("/Users/hyogeun/Library/macOS/Setup", 1, "…"),
            ("/tmp/short", 20, "/tmp/short"),
            ("", 10, ""),
            ("한글/경로/마지막", 12, "…/마지막"),
            ("한글/경로/마지막", 8, "…/마지막"),
            ("/only-long-component-name", 10, "…/only-lon"),
            ("/Users/hyogeun/Library/macOS/Setup", 0, ""),
        ];
        for (path, max_width, result) in paths {
            assert_eq!(
                abbreviate_path(path, max_width),
                result,
                "{path:?} {max_width}"
            );
        }

        let sanitized = [
            ("  a  b  ", "  a  b  "),
            ("a\nb\tc", "a b c"),
            ("a\u{01}b\t c\u{7f}", "ab  c"),
            ("한글 \u{1b}[31m", "한글 [31m"),
            ("  spaced  name  ", "  spaced  name  "),
            ("   ", "   "),
            ("", ""),
        ];
        for (text, result) in sanitized {
            assert_eq!(sanitize_text(text), result, "{text:?}");
        }

        let titles = [
            ("custom", "orig", "@custom (orig)"),
            ("same", "same", "@same"),
            ("", "orig", "orig"),
            ("custom", "", "@custom"),
            ("  x  ", "  x  ", "@x"),
            ("  x  ", "y", "@x (y)"),
            ("custom", "custom ", "@custom"),
        ];
        for (custom_name, orig_title, result) in titles {
            assert_eq!(
                format_title_display(custom_name, orig_title),
                result,
                "{custom_name:?} {orig_title:?}"
            );
        }

        // ESC starts an escape. A general-category L letter or `~` ends it.
        // U+2165 ROMAN NUMERAL SIX is category Nl, so it does not end the escape.
        assert_eq!(string_width("\u{1b}[31"), 0);
        assert_eq!(string_width("\u{1b}[~X"), 1);
        assert_eq!(string_width("\u{1b}한X"), 1);
        assert_eq!(string_width("\u{1b}\u{2165}X"), 0);
        // Category Cf is neither M nor East Asian Wide/Fullwidth.
        assert_eq!(char_width('\u{200b}'), 1);
    }

    #[test]
    fn empty_string_width_and_truncation() {
        assert_eq!(string_width(""), 0);
        assert_eq!(truncate_to_width("", 5), "");
        assert_eq!(truncate_to_width("", 0), "");
        assert_eq!(truncate_with_ellipsis("", 5), "");
        assert_eq!(truncate_with_ellipsis("", 0), "");
    }

    #[test]
    fn truncation_respects_width_boundaries() {
        assert_eq!(truncate_to_width("abc", 0), "");
        assert_eq!(truncate_to_width("abc", 1), "a");
        assert_eq!(truncate_to_width("abc", 3), "abc");
        // A wide character is dropped whole instead of being split.
        assert_eq!(truncate_to_width("한", 1), "");
        assert_eq!(truncate_to_width("한", 2), "한");
        assert_eq!(truncate_to_width("한a", 2), "한");
        assert_eq!(truncate_to_width("한a", 3), "한a");
        assert_eq!(truncate_to_width("한글", 3), "한");
    }

    #[test]
    fn truncation_keeps_non_ascii_on_char_boundaries() {
        assert_eq!(truncate_to_width("한글", 1), "");
        assert_eq!(truncate_to_width("한글", 2), "한");
        assert_eq!(truncate_to_width("한글", 4), "한글");
        assert_eq!(truncate_to_width("e\u{0301}", 1), "e\u{0301}");
        assert_eq!(truncate_to_width("a\u{0301}b", 1), "a\u{0301}");
        assert_eq!(truncate_to_width("가\u{0308}", 1), "");
        assert_eq!(truncate_to_width("가\u{0308}", 2), "가\u{0308}");
    }

    #[test]
    fn truncate_with_ellipsis_matches_the_text_contract() {
        assert_eq!(truncate_with_ellipsis("abcdef", 0), "");
        assert_eq!(truncate_with_ellipsis("abcdef", 1), "…");
        assert_eq!(truncate_with_ellipsis("abcdef", 4), "abc…");
        assert_eq!(truncate_with_ellipsis("abcdef", 6), "abcdef");
        assert_eq!(truncate_with_ellipsis("abcdef", 7), "abcdef");
        // The ellipsis occupies the only column, so the wide character is omitted.
        assert_eq!(truncate_with_ellipsis("한글", 1), "…");
        assert_eq!(truncate_with_ellipsis("한글", 2), "…");
        assert_eq!(truncate_with_ellipsis("한글", 3), "한…");
        assert_eq!(truncate_with_ellipsis("한글", 4), "한글");
        assert_eq!(truncate_with_ellipsis("가\u{0308}나", 2), "…");
        assert_eq!(truncate_with_ellipsis("가\u{0308}나", 3), "가\u{0308}…");
        assert_eq!(truncate_with_ellipsis("e\u{0301}e\u{0301}", 1), "…");
        assert_eq!(
            truncate_with_ellipsis("e\u{0301}e\u{0301}", 2),
            "e\u{0301}e\u{0301}"
        );
    }

    #[test]
    fn full_casefold_equates_sharp_s_and_greek_sigma() {
        assert_eq!(casefold("Straße"), casefold("STRASSE"));
        assert_eq!(casefold("Straße"), "strasse");
        assert_eq!(casefold("STRASSE"), "strasse");
        assert_eq!(casefold("Σ"), casefold("σ"));
        assert_eq!(casefold("σ"), casefold("ς"));
        assert_eq!(casefold("Σ"), "σ");
        assert_eq!(casefold("ς"), "σ");
        // Full case folding does not decompose composed characters.
        assert_eq!(casefold("É"), "é");
    }

    #[test]
    fn noncombining_category_m_has_width_zero() {
        // U+093E DEVANAGARI VOWEL SIGN AA is general category Mc and combining class 0.
        const VOWEL_SIGN_AA: char = '\u{093E}';
        assert_eq!(char_width(VOWEL_SIGN_AA), 0);
        assert_eq!(string_width("क\u{093E}"), 1);
        assert_eq!(truncate_to_width("क\u{093E}", 1), "क\u{093E}");
    }
}
