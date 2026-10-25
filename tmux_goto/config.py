"""Read and validate the public ``@goto-*`` options.

User settings are global session options (``set -g``). Unset is the default.
An explicit empty string keeps the meaning in the option table and is not
replaced by ``value or default``.

``@goto-key`` is read by install. Name options are read when a picker starts.
Audio options are read here when playback is requested; install does not call
that reader, and this module does not play audio.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tmux_goto.tmux import run_tmux


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
BUNDLED_SOUND = PLUGIN_ROOT / "sounds" / "bell.wav"
_NAME_PATTERN = r"@[A-Za-z0-9_][A-Za-z0-9_-]*"

KEY_OPTION = "@goto-key"
SOUND_OPTION = "@goto-bell-sound"
SOUND_FILE_OPTION = "@goto-bell-sound-file"
WINDOW_NAME_OPTION = "@goto-window-name-option"
PANE_NAME_OPTION = "@goto-pane-name-option"

DEFAULT_KEY = "Tab"
DEFAULT_WINDOW_NAME = "@window_name"
DEFAULT_PANE_NAME = "@pane_name"


class ConfigError(Exception):
    """A public option is set to a value this plugin cannot use."""


@dataclass(frozen=True, slots=True)
class NameSettings:
    """Local user-option names captured for one picker start.

    An empty string disables that custom name. The original window name and
    the pane process, title, and path stay available to search.
    """

    window_option: str
    pane_option: str


@dataclass(frozen=True, slots=True)
class AudioSettings:
    """Audio choices captured for one playback request."""

    enabled: bool
    sound_file: str


def read_global_user_option(socket_path: str, name: str) -> str | None:
    """Return a ``set -g`` user option.

    ``None`` means unset. A string, including ``""``, means the option is set.
    """
    try:
        result = run_tmux(socket_path, ["show-options", "-gqv", name])
    except FileNotFoundError as exc:
        raise ConfigError("tmux is required") from exc
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise ConfigError(detail or f"cannot read {name}")
    return _decode_option(result.stdout)


def name_token(setting: str, value: str) -> str:
    """Return a validated user-option name. Empty disables the custom name."""
    if value == "":
        return ""
    if re.fullmatch(_NAME_PATTERN, value) is None:
        raise ConfigError(f"invalid {setting}: expected {_NAME_PATTERN}")
    return value


def load_key_setting(socket_path: str) -> str:
    """Return the prefix key to bind, or ``""`` when the binding is disabled."""
    raw = read_global_user_option(socket_path, KEY_OPTION)
    if raw is None:
        return DEFAULT_KEY
    return raw


def load_name_settings(socket_path: str) -> NameSettings:
    """Read name options for the picker that is starting now."""
    return NameSettings(
        window_option=_load_name(socket_path, WINDOW_NAME_OPTION, DEFAULT_WINDOW_NAME),
        pane_option=_load_name(socket_path, PANE_NAME_OPTION, DEFAULT_PANE_NAME),
    )


def load_playback_audio(socket_path: str) -> AudioSettings:
    """Read audio options for one playback request.

    Call this when playback is requested, not during install. Invalid values
    raise ``ConfigError`` so the caller can fail that sound only.
    """
    sound = read_global_user_option(socket_path, SOUND_OPTION)
    sound_file = read_global_user_option(socket_path, SOUND_FILE_OPTION)
    return AudioSettings(
        enabled=interpret_sound(sound),
        sound_file=interpret_sound_file(sound_file, BUNDLED_SOUND),
    )


def interpret_sound(raw: str | None) -> bool:
    """Map ``@goto-bell-sound`` to enabled or disabled."""
    value = "on" if raw is None else raw
    if value == "on":
        return True
    if value == "off":
        return False
    raise ConfigError("invalid @goto-bell-sound: expected on or off")


def interpret_sound_file(raw: str | None, bundled: Path) -> str:
    """Map ``@goto-bell-sound-file`` to one filesystem path.

    Unset and explicit empty both select the bundled file. Any other value
    must be an absolute path or a ``~/`` path for the current user. ``~user``,
    relative paths, and environment-variable substitution are rejected.
    The returned path is not opened.
    """
    value = "" if raw is None else raw
    if value == "":
        return str(bundled)
    if value == "~" or value.startswith("~/"):
        return str(Path.home()) + value[1:]
    if value.startswith("~"):
        raise ConfigError("invalid @goto-bell-sound-file: ~user paths are not supported")
    if value.startswith("/"):
        return value
    raise ConfigError("invalid @goto-bell-sound-file: use an absolute path or ~/path")


def _load_name(socket_path: str, setting: str, default: str) -> str:
    raw = read_global_user_option(socket_path, setting)
    value = default if raw is None else raw
    return name_token(setting, value)


def _decode_option(stdout: str) -> str | None:
    # tmux prints nothing at all when the option is unset, and prints the
    # value plus one trailing newline when it is set. An explicit empty value
    # is therefore a lone newline.
    if stdout == "":
        return None
    if stdout.endswith("\n"):
        return stdout[:-1]
    return stdout
