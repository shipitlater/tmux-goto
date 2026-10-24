"""Display text cleanup, width, ellipsis, and path abbreviation."""

from __future__ import annotations

import unicodedata


def sanitize_text(text: str) -> str:
    """Replace or drop control characters so the text is safe to display."""
    cleaned = []
    for ch in text:
        if ch in "\r\n\t":
            cleaned.append(" ")
        elif ord(ch) < 32 or ord(ch) == 127:
            continue
        else:
            cleaned.append(ch)
    return "".join(cleaned)


def char_width(ch: str) -> int:
    """Return the display width of one character."""
    if unicodedata.combining(ch) > 0 or unicodedata.category(ch).startswith("M"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def string_width(s: str) -> int:
    """Return the display width of a string, ignoring ANSI escapes."""
    total = 0
    in_escape = False
    for ch in s:
        if ch == "\x1b":
            in_escape = True
            continue
        if in_escape:
            if ch.isalpha() or ch == "~":
                in_escape = False
            continue
        total += char_width(ch)
    return total


def truncate_to_width(s: str, max_width: int) -> str:
    """Cut a string so its display width does not exceed max_width."""
    if max_width <= 0:
        return ""
    cur_width = 0
    result = []
    in_escape = False
    for ch in s:
        if ch == "\x1b":
            in_escape = True
            result.append(ch)
            continue
        if in_escape:
            result.append(ch)
            if ch.isalpha() or ch == "~":
                in_escape = False
            continue
        w = char_width(ch)
        if cur_width + w > max_width:
            break
        cur_width += w
        result.append(ch)
    return "".join(result)


def truncate_with_ellipsis(s: str, max_width: int) -> str:
    """Cut a string to max_width, appending an ellipsis when it is shortened."""
    if max_width <= 0:
        return ""
    if string_width(s) <= max_width:
        return s
    ellipsis_w = char_width("…")
    if max_width <= ellipsis_w:
        return truncate_to_width("…", max_width)
    return truncate_to_width(s, max_width - ellipsis_w) + "…"


def abbreviate_path(path: str, max_width: int) -> str:
    """Abbreviate a path from the right, keeping the trailing directories."""
    if not path or max_width <= 0:
        return ""
    if string_width(path) <= max_width:
        return path
    parts = [p for p in path.split("/") if p]
    if not parts:
        return truncate_to_width(path, max_width)

    cur = ""
    for p in reversed(parts):
        candidate = f"…/{p}{cur}" if cur else f"…/{p}"
        if string_width(candidate) <= max_width:
            cur = f"/{p}{cur}" if cur else f"/{p}"
        else:
            break
    if cur:
        return f"…{cur}"
    return truncate_to_width(f"…/{parts[-1]}", max_width)


def format_title_display(custom_name: str, orig_title: str) -> str:
    """Combine a custom name and the tmux title as '@custom (orig)'."""
    clean_custom = sanitize_text(custom_name).strip()
    clean_orig = sanitize_text(orig_title).strip()
    if clean_custom:
        if clean_orig and clean_orig != clean_custom:
            return f"@{clean_custom} ({clean_orig})"
        return f"@{clean_custom}"
    return clean_orig
