"""Incremental UTF-8, CSI, SS3, and SGR mouse decoding.

The decoder returns logical key and mouse events. Incomplete UTF-8, a lone
Esc, the CSI/SS3 prefixes ``Esc[`` and ``EscO``, and an SGR sequence that
has not yet reached ``M`` or ``m`` stay buffered. Call ``resolve_idle``
after the wait window with no further bytes: a lone Esc becomes Esc, other
CSI/SS3 prefixes are dropped, and an unfinished mouse sequence is kept.
"""

from __future__ import annotations

import codecs
import dataclasses
import re


MOUSE_PATTERN = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_WAITING = object()


@dataclasses.dataclass(frozen=True, slots=True)
class Key:
    """A decoded key. ``name`` is a logical key or one Unicode character."""

    name: str


@dataclasses.dataclass(frozen=True, slots=True)
class Mouse:
    """An SGR 1006 mouse event. Coordinates are 1-based, as in the sequence."""

    button: int
    column: int
    row: int
    released: bool


class InputDecoder:
    """Decode a byte stream without blocking for more input."""

    def __init__(self) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""
        self._waiting: str | None = None

    def feed(self, data: bytes) -> list[Key | Mouse]:
        """Append bytes and return every event that is now complete.

        A chunk containing Ctrl+C yields only that key. Bytes already held
        from an earlier incomplete sequence are discarded with the chunk.
        """
        if b"\x03" in data:
            self._buffer = ""
            self._waiting = None
            self._utf8.reset()
            return [Key("ctrl-c")]
        self._buffer += self._utf8.decode(data, final=False)
        return self._drain_ready()

    def needs_more(self) -> bool:
        """True when the buffer may complete with another byte or an idle timeout."""
        return self._waiting is not None

    def resolve_idle(self) -> list[Key | Mouse]:
        """Finish the wait window. See the module docstring for each prefix."""
        if self._waiting == "prefix":
            lone_escape = self._buffer == "\x1b"
            self._buffer = ""
            self._waiting = None
            if lone_escape:
                return [Key("esc")]
            return []
        self._waiting = None
        return []

    def _drain_ready(self) -> list[Key | Mouse]:
        events: list[Key | Mouse] = []
        self._waiting = None
        while self._buffer:
            if not self._buffer.startswith("\x1b"):
                events.append(_key_from_character(self._buffer[0]))
                self._buffer = self._buffer[1:]
                continue
            event = self._consume_escape()
            if event is _WAITING:
                return events
            if event is not None:
                events.append(event)
        return events

    def _consume_escape(self) -> Key | Mouse | object | None:
        buf = self._buffer
        if buf.startswith("\x1b[<"):
            match = MOUSE_PATTERN.match(buf)
            if match:
                self._buffer = buf[match.end() :]
                return Mouse(
                    button=int(match.group(1)),
                    column=int(match.group(2)),
                    row=int(match.group(3)),
                    released=match.group(4) == "m",
                )
            if "M" not in buf and "m" not in buf:
                self._waiting = "mouse"
                return _WAITING
            end = min(
                buf.find("M") if "M" in buf else len(buf),
                buf.find("m") if "m" in buf else len(buf),
            )
            self._buffer = buf[end + 1 :]
            return None

        if buf in ("\x1b", "\x1b[", "\x1bO"):
            self._waiting = "prefix"
            return _WAITING
        if buf.startswith(("\x1b[A", "\x1bOA")):
            self._buffer = buf[3:]
            return Key("up")
        if buf.startswith(("\x1b[B", "\x1bOB")):
            self._buffer = buf[3:]
            return Key("down")
        for sequence, name in (
            ("\x1b[C", "right"), ("\x1bOC", "right"),
            ("\x1b[D", "left"), ("\x1bOD", "left"),
            ("\x1b[H", "home"), ("\x1bOH", "home"), ("\x1b[1~", "home"),
            ("\x1b[F", "end"), ("\x1bOF", "end"), ("\x1b[4~", "end"),
            ("\x1b[3~", "delete"),
        ):
            if buf.startswith(sequence):
                self._buffer = buf[len(sequence):]
                return Key(name)
        if any(sequence.startswith(buf) for sequence in ("\x1b[1~", "\x1b[3~", "\x1b[4~")):
            self._waiting = "prefix"
            return _WAITING

        index = 1
        while index < len(buf):
            character = buf[index]
            if character.isalpha() or character == "~":
                index += 1
                break
            index += 1
        self._buffer = buf[index:]
        return None


def _key_from_character(character: str) -> Key:
    if character in ("\r", "\n"):
        return Key("enter")
    if character in ("\x7f", "\x08"):
        return Key("backspace")
    return Key(character)
