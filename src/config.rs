//! Read and validate the public `@goto-*` options.
//!
//! User settings are global session options (`set -g`). Unset is the default.
//! An explicit empty string stays in the option table and is not replaced by
//! the default. This module does not play audio.

use std::env;
use std::io;
use std::path::{Path, PathBuf};

use crate::tmux::{self, Error as TmuxError};

const NAME_PATTERN: &str = "@[A-Za-z0-9_][A-Za-z0-9_-]*";

/// Global option that selects the prefix key. Empty disables the binding.
pub const KEY_OPTION: &str = "@goto-key";
/// Global option that enables or disables bell audio.
pub const SOUND_OPTION: &str = "@goto-bell-sound";
/// Global option that selects the bell audio file.
pub const SOUND_FILE_OPTION: &str = "@goto-bell-sound-file";
/// Global option that names the local window user option.
pub const WINDOW_NAME_OPTION: &str = "@goto-window-name-option";
/// Global option that names the local pane user option.
pub const PANE_NAME_OPTION: &str = "@goto-pane-name-option";

/// Prefix key used when `@goto-key` is unset.
pub const DEFAULT_KEY: &str = "Tab";

/// A public option is set to a value this plugin cannot use.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigError {
    message: String,
}

impl ConfigError {
    fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }
}

impl std::fmt::Display for ConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ConfigError {}

/// Local user-option names captured for one picker start.
///
/// An empty string disables that custom name. The window name and the pane
/// process, title, and path stay available to search.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NameSettings {
    pub window_option: String,
    pub pane_option: String,
}

/// Audio choices captured for one playback request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AudioSettings {
    pub enabled: bool,
    pub sound_file: String,
}

/// Bundled bell sound at the plugin root.
pub fn bundled_sound() -> PathBuf {
    // Installed copies follow the same bin/ layout as stored hook commands.
    // Cargo binaries and test executables keep using the development checkout.
    if let Ok(exe) = env::current_exe() {
        if let Some(bin) = exe
            .parent()
            .filter(|bin| bin.file_name().is_some_and(|name| name == "bin"))
        {
            if let Some(root) = bin.parent() {
                return root.join("sounds").join("bell.wav");
            }
        }
    }
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("sounds")
        .join("bell.wav")
}

/// Return a `set -g` user option.
///
/// `Ok(None)` means unset. `Ok(Some(value))` means the option is set, and the
/// value may be empty. A missing `tmux` program and a failed command are
/// errors.
pub fn read_global_user_option(
    socket_path: &str,
    name: &str,
) -> Result<Option<String>, ConfigError> {
    let result = match tmux::run(socket_path, ["show-options", "-gqv", name]) {
        Ok(result) => result,
        Err(TmuxError::Spawn(err)) if err.kind() == io::ErrorKind::NotFound => {
            return Err(ConfigError::new("tmux is required"));
        }
        Err(err) => return Err(ConfigError::new(err.to_string())),
    };
    if !result.success() {
        let detail = result.stderr.trim();
        let message = if detail.is_empty() {
            format!("cannot read {name}")
        } else {
            detail.to_string()
        };
        return Err(ConfigError::new(message));
    }
    Ok(decode_option(&result.stdout))
}

/// Return a validated user-option name. Empty disables the custom name.
pub fn name_token(setting: &str, value: &str) -> Result<String, ConfigError> {
    if value.is_empty() {
        return Ok(String::new());
    }
    if !is_name_token(value) {
        return Err(ConfigError::new(format!(
            "invalid {setting}: expected {NAME_PATTERN}"
        )));
    }
    Ok(value.to_string())
}

/// Return the prefix key to bind, or `""` when the binding is disabled.
pub fn load_key_setting(socket_path: &str) -> Result<String, ConfigError> {
    match read_global_user_option(socket_path, KEY_OPTION)? {
        None => Ok(DEFAULT_KEY.to_string()),
        Some(raw) => Ok(raw),
    }
}

/// Read name options for the picker that is starting now.
pub fn load_name_settings(socket_path: &str) -> Result<NameSettings, ConfigError> {
    Ok(NameSettings {
        window_option: load_name(socket_path, WINDOW_NAME_OPTION)?,
        pane_option: load_name(socket_path, PANE_NAME_OPTION)?,
    })
}

/// Read audio options for one playback request.
///
/// Invalid values return [`ConfigError`] so the caller can fail that sound
/// only. The returned path is not opened.
pub fn load_playback_audio(socket_path: &str) -> Result<AudioSettings, ConfigError> {
    let sound = read_global_user_option(socket_path, SOUND_OPTION)?;
    let sound_file = read_global_user_option(socket_path, SOUND_FILE_OPTION)?;
    Ok(AudioSettings {
        enabled: interpret_sound(sound.as_deref())?,
        sound_file: interpret_sound_file(sound_file.as_deref(), &bundled_sound())?,
    })
}

/// Map `@goto-bell-sound` to enabled or disabled.
///
/// Unset means on. An explicit empty string is invalid.
pub fn interpret_sound(raw: Option<&str>) -> Result<bool, ConfigError> {
    match raw.unwrap_or("on") {
        "on" => Ok(true),
        "off" => Ok(false),
        _ => Err(ConfigError::new(
            "invalid @goto-bell-sound: expected on or off",
        )),
    }
}

/// Map `@goto-bell-sound-file` to one filesystem path.
///
/// Unset and explicit empty both select `bundled`. Any other value must be an
/// absolute path or a `~/` path for the current user. `~user`, relative
/// paths, and environment-variable substitution are rejected. The returned
/// path is not opened.
pub fn interpret_sound_file(raw: Option<&str>, bundled: &Path) -> Result<String, ConfigError> {
    let value = raw.unwrap_or("");
    if value.is_empty() {
        return Ok(path_text(bundled));
    }
    if value == "~" || value.starts_with("~/") {
        return Ok(format!("{}{}", current_home()?, &value[1..]));
    }
    if value.starts_with('~') {
        return Err(ConfigError::new(
            "invalid @goto-bell-sound-file: ~user paths are not supported",
        ));
    }
    if value.starts_with('/') {
        return Ok(value.to_string());
    }
    Err(ConfigError::new(
        "invalid @goto-bell-sound-file: use an absolute path or ~/path",
    ))
}

fn load_name(socket_path: &str, setting: &str) -> Result<String, ConfigError> {
    let raw = read_global_user_option(socket_path, setting)?;
    name_token(setting, raw.as_deref().unwrap_or(""))
}

fn decode_option(stdout: &str) -> Option<String> {
    // tmux prints nothing when the option is unset, and prints the value plus
    // one trailing newline when it is set. An explicit empty value is a lone
    // newline.
    if stdout.is_empty() {
        None
    } else if let Some(value) = stdout.strip_suffix('\n') {
        Some(value.to_string())
    } else {
        Some(stdout.to_string())
    }
}

fn is_name_token(value: &str) -> bool {
    let mut chars = value.chars();
    if chars.next() != Some('@') {
        return false;
    }
    match chars.next() {
        Some(ch) if is_name_start(ch) => chars.all(is_name_continue),
        _ => false,
    }
}

fn is_name_start(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

fn is_name_continue(ch: char) -> bool {
    is_name_start(ch) || ch == '-'
}

fn current_home() -> Result<String, ConfigError> {
    if let Some(home) = env::var_os("HOME") {
        if !home.is_empty() {
            return Ok(home.to_string_lossy().into_owned());
        }
    }
    match env::home_dir() {
        Some(home) if !home.as_os_str().is_empty() => Ok(home.to_string_lossy().into_owned()),
        _ => Err(ConfigError::new(
            "invalid @goto-bell-sound-file: cannot resolve ~ for the current user",
        )),
    }
}

fn path_text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

#[cfg(test)]
mod tests {
    use super::{
        bundled_sound, interpret_sound, interpret_sound_file, load_key_setting, load_name_settings,
        load_playback_audio, name_token, read_global_user_option, NameSettings, DEFAULT_KEY,
        KEY_OPTION, PANE_NAME_OPTION, SOUND_FILE_OPTION, SOUND_OPTION, WINDOW_NAME_OPTION,
    };
    use crate::tmux::harness::{self, Server};
    use std::path::Path;

    #[test]
    fn name_grammar_accepts_user_option_keys_and_empty() {
        for value in ["@window_name", "@pane_name", "@A", "@_", "@a-b_1", "@1abc"] {
            assert_eq!(name_token(WINDOW_NAME_OPTION, value).unwrap(), value);
        }
        assert_eq!(name_token(WINDOW_NAME_OPTION, "").unwrap(), "");
        for value in [
            "window_name",
            "@",
            "@a.b",
            "@a b",
            "#{session_name}",
            "@a,b",
        ] {
            let err = name_token(WINDOW_NAME_OPTION, value).unwrap_err();
            assert!(err.to_string().contains("invalid @goto-window-name-option"));
        }
    }

    #[test]
    fn sound_distinguishes_unset_from_empty() {
        assert!(interpret_sound(None).unwrap());
        assert!(!interpret_sound(Some("off")).unwrap());
        assert!(interpret_sound(Some("on")).unwrap());
        assert!(interpret_sound(Some("")).is_err());
        assert!(interpret_sound(Some("maybe")).is_err());
    }

    #[test]
    fn sound_file_accepts_only_absolute_and_current_home_paths() {
        let bundled = Path::new("/plugin/sounds/bell.wav");
        assert_eq!(
            interpret_sound_file(None, bundled).unwrap(),
            bundled.to_string_lossy()
        );
        assert_eq!(
            interpret_sound_file(Some(""), bundled).unwrap(),
            bundled.to_string_lossy()
        );
        assert_eq!(
            interpret_sound_file(Some("/tmp/a b \"c\".wav"), bundled).unwrap(),
            "/tmp/a b \"c\".wav"
        );
        let home = std::env::var("HOME").unwrap();
        assert_eq!(
            interpret_sound_file(Some("~/bell sounds.wav"), bundled).unwrap(),
            format!("{home}/bell sounds.wav")
        );
        assert_eq!(interpret_sound_file(Some("~"), bundled).unwrap(), home);
        assert!(interpret_sound_file(Some("~other/bell.wav"), bundled).is_err());
        assert!(interpret_sound_file(Some("sounds/bell.wav"), bundled).is_err());
        assert!(interpret_sound_file(Some("$HOME/bell.wav"), bundled).is_err());
        let bundled_path = bundled_sound();
        assert!(
            bundled_path.ends_with("sounds/bell.wav"),
            "{bundled_path:?}"
        );
        assert!(bundled_path.to_string_lossy().ends_with("/sounds/bell.wav"));
    }

    #[test]
    fn missing_tmux_is_a_config_error() {
        harness::without_tmux(|| {
            let err = read_global_user_option("unused-socket", KEY_OPTION).unwrap_err();
            assert_eq!(err.to_string(), "tmux is required");
        });
    }

    #[test]
    fn global_options_distinguish_unset_empty_and_errors() {
        let server = Server::new();
        let sock = server.socket();
        assert_eq!(read_global_user_option(sock, KEY_OPTION).unwrap(), None);
        assert_eq!(load_key_setting(sock).unwrap(), DEFAULT_KEY);
        assert_eq!(
            load_name_settings(sock).unwrap(),
            NameSettings {
                window_option: String::new(),
                pane_option: String::new(),
            }
        );
        let audio = load_playback_audio(sock).unwrap();
        assert!(audio.enabled);
        assert!(audio.sound_file.ends_with("/sounds/bell.wav"));

        server.must(&["set-option", "-g", KEY_OPTION, ""]);
        server.must(&["set-option", "-g", WINDOW_NAME_OPTION, ""]);
        server.must(&["set-option", "-g", PANE_NAME_OPTION, ""]);
        server.must(&["set-option", "-g", SOUND_OPTION, ""]);
        server.must(&["set-option", "-g", SOUND_FILE_OPTION, ""]);
        assert_eq!(
            read_global_user_option(sock, KEY_OPTION).unwrap(),
            Some(String::new())
        );
        assert_eq!(load_key_setting(sock).unwrap(), "");
        assert_eq!(
            load_name_settings(sock).unwrap(),
            NameSettings {
                window_option: String::new(),
                pane_option: String::new(),
            }
        );
        assert!(load_playback_audio(sock).is_err());

        server.must(&["set-option", "-g", KEY_OPTION, "g"]);
        server.must(&["set-option", "-g", WINDOW_NAME_OPTION, "@label"]);
        server.must(&["set-option", "-g", PANE_NAME_OPTION, "@task"]);
        server.must(&["set-option", "-g", SOUND_OPTION, "off"]);
        server.must(&["set-option", "-g", SOUND_FILE_OPTION, "~/bell sounds.wav"]);
        assert_eq!(load_key_setting(sock).unwrap(), "g");
        assert_eq!(
            load_name_settings(sock).unwrap(),
            NameSettings {
                window_option: "@label".to_string(),
                pane_option: "@task".to_string(),
            }
        );
        let home = std::env::var("HOME").unwrap();
        let audio = load_playback_audio(sock).unwrap();
        assert!(!audio.enabled);
        assert_eq!(audio.sound_file, format!("{home}/bell sounds.wav"));

        server.must(&["set-option", "-g", WINDOW_NAME_OPTION, "window_name"]);
        assert!(load_name_settings(sock).is_err());
        server.must(&["set-option", "-g", WINDOW_NAME_OPTION, "@label"]);
        server.must(&["set-option", "-g", SOUND_OPTION, "maybe"]);
        assert!(load_playback_audio(sock).is_err());
        server.must(&["set-option", "-g", SOUND_OPTION, "on"]);
        server.must(&["set-option", "-g", SOUND_FILE_OPTION, "~other/bell.wav"]);
        assert!(load_playback_audio(sock).is_err());
        server.must(&["set-option", "-g", SOUND_FILE_OPTION, "$HOME/bell.wav"]);
        assert!(load_playback_audio(sock).is_err());
        server.must(&["set-option", "-g", SOUND_FILE_OPTION, "sounds/bell.wav"]);
        assert!(load_playback_audio(sock).is_err());

        let missing = server.root().join("missing-parent").join("sock");
        let err = read_global_user_option(missing.to_str().unwrap(), KEY_OPTION).unwrap_err();
        assert_ne!(err.to_string(), "tmux is required");
        assert!(!err.to_string().is_empty());
    }
}
