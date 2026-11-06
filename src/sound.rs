//! Bounded, server-local audio playback.
//!
//! The `sound` worker is single-threaded. It opens the shared lock, then
//! [`fork`](crate::unix::fork)s a supervisor in the same executable image.
//! The worker keeps the liveness pipe's write end open until it has read the
//! supervisor's result. The supervisor reaps the player before it closes the
//! lock. The lock file is never unlinked.

use std::fs::{self, OpenOptions};
use std::io::{self, ErrorKind};
use std::os::fd::{IntoRawFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use crate::bell;
use crate::config;
use crate::tmux;
use crate::unix;

const PLAYBACK_TIMEOUT: Duration = Duration::from_secs(10);
const PLAYER_POLL: Duration = Duration::from_millis(50);

enum CommandError {
    Usage(String),
    Failed(String),
}

struct SoundArgs {
    socket: String,
    server_pid: String,
    pane: String,
}

struct Fd(RawFd);

impl Fd {
    fn raw(&self) -> RawFd {
        self.0
    }
}

impl Drop for Fd {
    fn drop(&mut self) {
        unix::close(self.0);
        self.0 = -1;
    }
}

/// Play one bell, or report a usage or playback failure.
///
/// Success is silent and returns 0. Playback failure returns 1. A bad
/// argument list returns 2.
pub fn run(args: &[String]) -> i32 {
    match command(args) {
        Ok(()) => 0,
        Err(CommandError::Usage(message)) => {
            eprintln!("tmux-goto: {message}");
            2
        }
        Err(CommandError::Failed(message)) => {
            eprintln!("tmux-goto: {message}");
            1
        }
    }
}

fn command(args: &[String]) -> Result<(), CommandError> {
    let request = parse_args(args)?;
    play_sound(&request.socket, &request.server_pid, &request.pane).map_err(CommandError::Failed)
}

fn parse_args(args: &[String]) -> Result<SoundArgs, CommandError> {
    let usage = "usage: tmux-goto sound --socket PATH --server-pid PID [--pane PANE]";
    let mut socket = None;
    let mut server_pid = None;
    let mut pane = None;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let missing = |flag: &str| CommandError::Usage(format!("missing value for {flag}"));
        match arg.as_str() {
            "--socket" => {
                socket = Some(rest.next().ok_or_else(|| missing("--socket"))?.clone());
            }
            "--server-pid" => {
                let value = rest.next().ok_or_else(|| missing("--server-pid"))?;
                if value.is_empty() || !value.bytes().all(|byte| byte.is_ascii_digit()) {
                    return Err(CommandError::Usage(
                        "server PID must be an integer".to_string(),
                    ));
                }
                server_pid = Some(value.clone());
            }
            "--pane" => {
                pane = Some(rest.next().ok_or_else(|| missing("--pane"))?.clone());
            }
            other => {
                return Err(CommandError::Usage(format!(
                    "unexpected argument {other}\n{usage}"
                )));
            }
        }
    }
    Ok(SoundArgs {
        socket: socket.ok_or_else(|| CommandError::Usage(format!("missing --socket\n{usage}")))?,
        server_pid: server_pid
            .ok_or_else(|| CommandError::Usage(format!("missing --server-pid\n{usage}")))?,
        pane: pane.unwrap_or_default(),
    })
}

fn play_sound(socket: &str, server_pid: &str, pane: &str) -> Result<(), String> {
    if !pane.is_empty() && !is_pane_id(pane) {
        return Err("invalid bell pane ID".to_string());
    }
    let server_socket = require_server(socket, server_pid)?;
    if !pane.is_empty() {
        let _guard = tmux::guard_worker_server(socket, server_pid);
        match bell::clear_focused_pane_bell(socket, pane) {
            Ok(true) => return Ok(()),
            Ok(false) => {}
            Err(err) => return Err(err.to_string()),
        }
    }
    let settings = config::load_playback_audio(socket).map_err(|err| err.to_string())?;
    if !settings.enabled {
        return Ok(());
    }
    require_sound_file(&settings.sound_file)?;
    let lock = open_lock(&server_socket, server_pid)?;
    if !lock_exclusive(lock.raw())? {
        return Ok(());
    }
    let current = require_server(socket, server_pid)?;
    if current != server_socket {
        return Err("the audio request's tmux server no longer exists".to_string());
    }
    supervise(&settings.sound_file, lock.raw())
}

fn require_server(socket: &str, server_pid: &str) -> Result<String, String> {
    let output = match tmux::run(socket, ["display-message", "-p", "#{pid}\n#{socket_path}"]) {
        Ok(output) => output,
        Err(err) => return Err(format!("cannot read the audio server: {err}")),
    };
    let text = output.stdout.strip_suffix('\n').unwrap_or(&output.stdout);
    if let Some((pid, server_socket)) = text.split_once('\n') {
        if output.success() && pid == server_pid && !server_socket.is_empty() {
            return Ok(server_socket.to_string());
        }
    }
    Err("the audio request's tmux server no longer exists".to_string())
}

fn require_sound_file(path: &str) -> Result<(), String> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(path)
        .map_err(|err| format!("cannot read sound file {path:?}: {err}"))?;
    let meta = file
        .metadata()
        .map_err(|err| format!("cannot read sound file {path:?}: {err}"))?;
    if !meta.is_file() {
        return Err(format!("sound file is not a regular file: {path:?}"));
    }
    Ok(())
}

fn open_lock(server_socket: &str, server_pid: &str) -> Result<Fd, String> {
    let directory = lock_directory();
    ensure_lock_directory(&directory)?;
    let path = directory.join(format!("{}.lock", lock_identity(server_socket, server_pid)));
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)
        .map_err(|err| format!("cannot open the audio lock: {err}"))?;
    let meta = file
        .metadata()
        .map_err(|err| format!("cannot open the audio lock: {err}"))?;
    let uid = unsafe { libc::getuid() } as u32;
    if !meta.is_file() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
        return Err("the audio lock must be a private regular file".to_string());
    }
    Ok(Fd(file.into_raw_fd()))
}

fn ensure_lock_directory(directory: &Path) -> Result<(), String> {
    let bytes = unix::cstring_bytes(directory.as_os_str().as_bytes())
        .map_err(|err| format!("cannot open the audio lock: {err}"))?;
    let created = unsafe { libc::mkdir(bytes.as_ptr(), 0o700) };
    if created != 0 {
        let err = io::Error::last_os_error();
        if err.kind() != ErrorKind::AlreadyExists {
            return Err(format!("cannot open the audio lock: {err}"));
        }
    }
    let info = fs::symlink_metadata(directory)
        .map_err(|err| format!("cannot open the audio lock: {err}"))?;
    let uid = unsafe { libc::getuid() } as u32;
    if !info.is_dir() || info.uid() != uid || info.mode() & 0o077 != 0 {
        return Err("the audio lock directory must be private to the current user".to_string());
    }
    Ok(())
}

fn lock_directory() -> PathBuf {
    if let Some(path) = std::env::var_os("TMUX_GOTO_AUDIO_LOCK_DIRECTORY") {
        if !path.is_empty() {
            return PathBuf::from(path);
        }
    }
    default_lock_directory()
}

fn default_lock_directory() -> PathBuf {
    PathBuf::from(format!("/tmp/tmux-goto-audio-{}", unsafe {
        libc::getuid()
    }))
}

fn lock_identity(server_socket: &str, server_pid: &str) -> String {
    let mut bytes = Vec::with_capacity(server_socket.len() + server_pid.len() + 1);
    bytes.extend(server_socket.as_bytes());
    bytes.push(0);
    bytes.extend(server_pid.as_bytes());
    hex(&sha256(&bytes))
}

fn lock_exclusive(fd: RawFd) -> Result<bool, String> {
    let rc = unsafe { libc::flock(fd, libc::LOCK_EX | libc::LOCK_NB) };
    if rc == 0 {
        return Ok(true);
    }
    let err = io::Error::last_os_error();
    if matches!(
        err.raw_os_error(),
        Some(code) if code == libc::EWOULDBLOCK || code == libc::EAGAIN
    ) {
        return Ok(false);
    }
    Err(err.to_string())
}

fn supervise(path: &str, lock_fd: RawFd) -> Result<(), String> {
    let (owner_read, owner_write) =
        unix::pipe().map_err(|err| format!("cannot start the audio supervisor: {err}"))?;
    let (result_read, result_write) = match unix::pipe() {
        Ok(pair) => pair,
        Err(err) => {
            unix::close(owner_read);
            unix::close(owner_write);
            return Err(format!("cannot start the audio supervisor: {err}"));
        }
    };
    let pid = match unix::fork() {
        Ok(unix::Fork::Parent(pid)) => pid,
        Ok(unix::Fork::Child) => {
            // Returning or unwinding here would continue the worker's code in
            // the child. Exit instead, after the player has been reaped.
            let _exit = ExitNow;
            unix::close(owner_write);
            unix::close(result_read);
            let status = supervisor_child(path, owner_read, result_write);
            unix::close(lock_fd);
            unix::close(owner_read);
            unix::close(result_write);
            unix::exit_now(status);
        }
        Err(err) => {
            unix::close(owner_read);
            unix::close(owner_write);
            unix::close(result_read);
            unix::close(result_write);
            return Err(format!("cannot start the audio supervisor: {err}"));
        }
    };
    unix::close(owner_read);
    unix::close(result_write);
    let read = unix::read_to_end(result_read);
    unix::close(result_read);
    // The write end stays open until the result has been received.
    unix::close(owner_write);
    let waited = match unix::wait_pid(pid) {
        Ok(waited) => waited,
        Err(err) => return Err(format!("cannot start the audio supervisor: {err}")),
    };
    let message = match read {
        Ok(bytes) => String::from_utf8_lossy(&bytes).into_owned(),
        Err(err) => return Err(format!("cannot start the audio supervisor: {err}")),
    };
    if !waited.success() {
        return Err("the audio supervisor exited unexpectedly".to_string());
    }
    if message.is_empty() {
        Ok(())
    } else {
        Err(message)
    }
}

fn supervisor_child(path: &str, owner_read: RawFd, result_write: RawFd) -> i32 {
    if let Err(err) = unix::setsid() {
        return report(
            result_write,
            &format!("cannot start the audio supervisor: {err}"),
        );
    }
    if let Err(err) = unix::redirect_stdio_to_null() {
        return report(
            result_write,
            &format!("cannot start the audio supervisor: {err}"),
        );
    }
    let message = match play(path, owner_read) {
        Ok(()) => String::new(),
        Err(err) => err,
    };
    report(result_write, &message)
}

fn report(fd: RawFd, message: &str) -> i32 {
    if unix::write_all(fd, message.as_bytes()).is_ok() {
        0
    } else {
        1
    }
}

fn play(path: &str, owner: RawFd) -> Result<(), String> {
    let deadline = Instant::now() + PLAYBACK_TIMEOUT;
    let commands = player_commands()?;
    if commands.is_empty() {
        return Err("no audio player found (tried pw-play, paplay, aplay)".to_string());
    }
    let mut failures = Vec::new();
    for command in &commands {
        match run_player(command, path, owner, deadline)? {
            PlayerEnd::Success => return Ok(()),
            PlayerEnd::StartFailed(err) => {
                failures.push(format!("{}: {err}", command.display()));
            }
            PlayerEnd::Exited(code) => {
                failures.push(format!("{}: exited {code}", command.display()));
            }
        }
    }
    Err(format!("audio playback failed: {}", failures.join("; ")))
}

enum PlayerEnd {
    Success,
    StartFailed(String),
    Exited(i32),
}

fn run_player(
    command: &Path,
    audio: &str,
    owner: RawFd,
    deadline: Instant,
) -> Result<PlayerEnd, String> {
    check_owner(owner, deadline, Duration::ZERO)?;
    let argv = match player_argv(command, audio) {
        Ok(argv) => argv,
        Err(err) => return Ok(PlayerEnd::StartFailed(err.to_string())),
    };
    let pid = match unix::spawn_new_session(&argv) {
        Ok(pid) => pid,
        Err(err) => return Ok(PlayerEnd::StartFailed(err.to_string())),
    };
    let mut reaped = false;
    let outcome = loop {
        match unix::try_wait(pid) {
            Ok(Some(waited)) => {
                reaped = true;
                break Ok(if waited.success() {
                    PlayerEnd::Success
                } else {
                    PlayerEnd::Exited(waited.shell_code())
                });
            }
            Ok(None) => {
                if let Err(err) = check_owner(owner, deadline, PLAYER_POLL) {
                    break Err(err);
                }
            }
            Err(err) => break Err(err.to_string()),
        }
    };
    reap_player(pid, reaped);
    outcome
}

fn reap_player(pid: i32, already_reaped: bool) {
    match unix::kill_group(pid, libc::SIGKILL) {
        Ok(()) => {}
        Err(err) if err.raw_os_error() == Some(libc::ESRCH) => {}
        Err(_) => {}
    }
    if !already_reaped {
        let _ = unix::wait_pid(pid);
    }
}

fn check_owner(owner: RawFd, deadline: Instant, interval: Duration) -> Result<(), String> {
    let now = Instant::now();
    if now >= deadline {
        return Err(timeout_message());
    }
    let remaining = deadline.saturating_duration_since(now);
    let ready = unix::poll_read(owner, interval.min(remaining)).map_err(|err| err.to_string())?;
    if ready {
        match unix::read_some(owner, 1).map_err(|err| err.to_string())? {
            unix::ReadSome::Eof => return Err("the audio worker exited".to_string()),
            unix::ReadSome::Data => {}
        }
    }
    Ok(())
}

fn timeout_message() -> String {
    format!(
        "audio playback timed out after {} seconds",
        PLAYBACK_TIMEOUT.as_secs()
    )
}

fn player_argv(command: &Path, audio: &str) -> io::Result<Vec<std::ffi::CString>> {
    Ok(vec![
        unix::cstring_bytes(command.as_os_str().as_bytes())?,
        unix::cstring_bytes(audio.as_bytes())?,
    ])
}

fn player_commands() -> Result<Vec<PathBuf>, String> {
    commands_for_system(&playback_system(
        std::env::var("TMUX_GOTO_SOUND_SYSTEM").ok().as_deref(),
        std::env::consts::OS,
    ))
}

fn commands_for_system(system: &str) -> Result<Vec<PathBuf>, String> {
    match system {
        "Darwin" => Ok(vec![PathBuf::from("/usr/bin/afplay")]),
        "Linux" => Ok(linux_players()),
        other => Err(format!("audio playback is not supported on {other}")),
    }
}

fn playback_system(override_name: Option<&str>, os: &str) -> String {
    match override_name {
        Some("Darwin" | "Linux") => override_name.unwrap_or(os).to_string(),
        _ => normalize_os(os),
    }
}

fn normalize_os(os: &str) -> String {
    match os {
        "macos" => "Darwin".to_string(),
        "linux" => "Linux".to_string(),
        other => other.to_string(),
    }
}

fn linux_players() -> Vec<PathBuf> {
    let Some(path) = std::env::var_os("PATH") else {
        return Vec::new();
    };
    linux_players_in(&path)
}

fn linux_players_in(path: &std::ffi::OsStr) -> Vec<PathBuf> {
    ["pw-play", "paplay", "aplay"]
        .into_iter()
        .filter_map(|name| which(path, name))
        .collect()
}

fn which(path: &std::ffi::OsStr, name: &str) -> Option<PathBuf> {
    for dir in std::env::split_paths(path) {
        if dir.as_os_str().is_empty() {
            continue;
        }
        let candidate = dir.join(name);
        if can_execute(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn can_execute(path: &Path) -> bool {
    let Ok(meta) = fs::metadata(path) else {
        return false;
    };
    if !meta.is_file() {
        return false;
    }
    let Ok(bytes) = unix::cstring_bytes(path.as_os_str().as_bytes()) else {
        return false;
    };
    unsafe { libc::access(bytes.as_ptr(), libc::X_OK) == 0 }
}

fn is_pane_id(value: &str) -> bool {
    let Some(digits) = value.strip_prefix('%') else {
        return false;
    };
    !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit())
}

struct ExitNow;

impl Drop for ExitNow {
    fn drop(&mut self) {
        unix::exit_now(1);
    }
}

fn sha256(message: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let bit_len = (message.len() as u64).saturating_mul(8);
    let mut data = message.to_vec();
    data.push(0x80);
    while data.len() % 64 != 56 {
        data.push(0);
    }
    data.extend(bit_len.to_be_bytes());
    for chunk in data.chunks(64) {
        let mut word = [0u32; 64];
        for index in 0..16 {
            let start = index * 4;
            word[index] = u32::from_be_bytes(chunk[start..start + 4].try_into().expect("chunk"));
        }
        for index in 16..64 {
            let s0 = word[index - 15].rotate_right(7)
                ^ word[index - 15].rotate_right(18)
                ^ (word[index - 15] >> 3);
            let s1 = word[index - 2].rotate_right(17)
                ^ word[index - 2].rotate_right(19)
                ^ (word[index - 2] >> 10);
            word[index] = word[index - 16]
                .wrapping_add(s0)
                .wrapping_add(word[index - 7])
                .wrapping_add(s1);
        }
        let mut a = state[0];
        let mut b = state[1];
        let mut c = state[2];
        let mut d = state[3];
        let mut e = state[4];
        let mut f = state[5];
        let mut g = state[6];
        let mut h = state[7];
        for index in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let choose = (e & f) ^ (!e & g);
            let t1 = h
                .wrapping_add(s1)
                .wrapping_add(choose)
                .wrapping_add(K[index])
                .wrapping_add(word[index]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let majority = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(majority);
            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }
    let mut out = [0u8; 32];
    for (index, value) in state.iter().enumerate() {
        out[index * 4..index * 4 + 4].copy_from_slice(&value.to_be_bytes());
    }
    out
}

#[cfg(test)]
#[path = "sound_tests.rs"]
mod tests;

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 0xf) as usize] as char);
    }
    out
}
