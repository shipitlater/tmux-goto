//! `install`, `finish-install`, `open`, and `sound`.
//!
//! `install` failure exits 1. `finish-install` failure prints English on
//! stderr and exits 0, so a background `run-shell` does not open view mode.
//! `open` exits 2 unless it has no arguments or exactly four. Success writes
//! no stdout. Hook success lines stay on the hooks command. `sound` failure
//! exits 1 with an English diagnostic and writes no stdout.

use std::io::ErrorKind;
use std::path::Path;

use crate::install;
use crate::launcher;
use crate::tmux::{self, Error};

/// Run a server command when `args` starts with one. `None` leaves the picker
/// and hooks commands to the caller.
pub fn run_if_server(args: &[String]) -> Option<i32> {
    let command = args.first()?.as_str();
    if command == "sound" {
        return Some(crate::sound::run(&args[1..]));
    }
    if !matches!(command, "install" | "finish-install" | "open") {
        return None;
    }
    Some(run_server(command, &args[1..]))
}

fn run_server(command: &str, args: &[String]) -> i32 {
    let context = match parse_server_args(command, args) {
        Ok(context) => context,
        Err(message) => {
            eprintln!("tmux-goto: {message}");
            return 2;
        }
    };
    let binary = match std::env::current_exe() {
        Ok(path) => path,
        Err(err) => {
            eprintln!("tmux-goto: {err}");
            return failure_code(command);
        }
    };
    match invoke(command, &binary, context.as_ref()) {
        Ok(()) => 0,
        Err(err) => {
            eprintln!("tmux-goto: {}", display_error(&err));
            failure_code(command)
        }
    }
}

fn invoke(command: &str, binary: &Path, context: Option<&[String; 4]>) -> Result<(), Error> {
    let (socket, pid) = tmux::server_identity_from_environ()?;
    let _guard = tmux::guard_worker_server(&socket, &pid);
    match command {
        "open" => launcher::open_picker(&socket, binary, context),
        "install" => install::initialize_plugin(&socket, binary, false),
        "finish-install" => install::initialize_plugin(&socket, binary, true),
        other => Err(Error::failed(format!(
            "unsupported server command: {other}"
        ))),
    }
}

fn parse_server_args(command: &str, args: &[String]) -> Result<Option<[String; 4]>, String> {
    if command == "open" {
        if args.is_empty() {
            return Ok(None);
        }
        if args.len() == 4 {
            return Ok(Some([
                args[0].clone(),
                args[1].clone(),
                args[2].clone(),
                args[3].clone(),
            ]));
        }
        return Err(
            "open takes either no arguments or client, session, window, and pane".to_string(),
        );
    }
    if !args.is_empty() {
        return Err(format!("{command} does not take arguments"));
    }
    Ok(None)
}

fn failure_code(command: &str) -> i32 {
    if command == "finish-install" {
        0
    } else {
        1
    }
}

fn display_error(err: &Error) -> String {
    match err {
        Error::Spawn(source) if source.kind() == ErrorKind::NotFound => {
            "tmux is required".to_string()
        }
        other => other.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::run_if_server;
    use crate::tmux::harness::{debug_binary, Server};
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::path::PathBuf;
    use std::process::{Command, Stdio};
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

    #[test]
    fn open_argument_count_exits_2_without_calling_tmux() {
        for args in [
            vec!["open", "only"],
            vec!["open", "client", "session"],
            vec!["open", "client", "session", "window"],
            vec!["open", "a", "b", "c", "d", "e"],
        ] {
            let run = spawn(&args, Some("/unused,1,0"));
            assert_eq!(run.code, 2, "{args:?}\n{}", run.stderr);
            assert!(run.stdout.is_empty(), "{}", run.stdout);
            assert!(
                run.stderr.contains(
                    "tmux-goto: open takes either no arguments or client, session, window, and pane"
                ),
                "{}",
                run.stderr
            );
            assert!(!run.marker.exists(), "tmux was called for {args:?}");
        }
    }

    #[test]
    fn install_and_finish_install_reject_extra_arguments() {
        for command in ["install", "finish-install"] {
            let run = spawn(&[command, "extra"], Some("/unused,1,0"));
            assert_eq!(run.code, 2, "{command}\n{}", run.stderr);
            assert!(run.stdout.is_empty());
            assert!(
                run.stderr
                    .contains(&format!("tmux-goto: {command} does not take arguments")),
                "{}",
                run.stderr
            );
            assert!(!run.marker.exists());
        }
    }

    #[test]
    fn missing_identity_does_not_call_tmux() {
        for command in ["install", "finish-install", "open"] {
            let missing = spawn(&[command], None);
            assert_eq!(
                missing.code,
                if command == "finish-install" { 0 } else { 1 }
            );
            assert!(missing.stdout.is_empty());
            assert!(
                missing.stderr.contains("tmux-goto: TMUX is not set"),
                "{}",
                missing.stderr
            );
            assert!(!missing.marker.exists(), "{command}");

            let pid = spawn(&[command], Some("/unused-owned-socket,invalid,0"));
            assert_eq!(pid.code, if command == "finish-install" { 0 } else { 1 });
            assert!(pid.stdout.is_empty());
            assert!(pid.stderr.contains("server PID"), "{}", pid.stderr);
            assert!(!pid.marker.exists(), "{command}");
        }
    }

    #[test]
    fn picker_arguments_stay_on_the_picker_path() {
        let run = spawn(&[], None);
        assert_eq!(run.code, 2, "{}", run.stderr);
        assert!(run.stderr.contains("--socket"), "{}", run.stderr);
        assert!(!run.stderr.contains("does not take arguments"));
        assert!(!run.marker.exists());
        assert!(run_if_server(&[]).is_none());
        assert!(run_if_server(&["--socket".to_string(), "sock".to_string()]).is_none());
    }

    #[test]
    fn status_codes_match_install_and_finish_install() {
        let server = Server::new();
        let installed = server.goto(&["install"]);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        assert_eq!(installed.stdout, "");
        assert_eq!(installed.stderr, "");
        assert!(!installed.stdout.contains("Goto hooks"));

        server.must(&["set-option", "-g", "@goto-key", "NotAKey"]);
        let rejected = server.goto(&["install"]);
        assert_eq!(rejected.code, 1);
        assert!(rejected.stdout.is_empty());
        assert!(rejected.stderr.contains("tmux-goto: invalid @goto-key"));
        let finished = server.goto(&["finish-install"]);
        assert_eq!(finished.code, 0, "{}", finished.stderr);
        assert!(finished.stdout.is_empty());
        assert!(finished.stderr.contains("tmux-goto: invalid @goto-key"));
        assert!(server.key_command("Tab").contains(" open"));
    }

    struct Spawned {
        code: i32,
        stdout: String,
        stderr: String,
        marker: PathBuf,
        _dir: PathBuf,
    }

    fn spawn(args: &[&str], tmux_env: Option<&str>) -> Spawned {
        let dir = std::env::temp_dir().join(format!(
            "tmux-goto-cli-{}-{}",
            std::process::id(),
            NEXT_DIR.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&dir).unwrap();
        let marker = dir.join("tmux-called");
        let wrapper = dir.join("tmux");
        let script = format!(
            "#!/bin/sh\n/usr/bin/touch {}\nexit 99\n",
            crate::tmux::shell_quote(marker.to_str().unwrap())
        );
        fs::write(&wrapper, script).unwrap();
        fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o755)).unwrap();
        let mut command = Command::new(debug_binary());
        command
            .args(args)
            .env("PATH", &dir)
            .env_remove("TMUX_PANE")
            .stdin(Stdio::null());
        match tmux_env {
            Some(value) => {
                command.env("TMUX", value);
            }
            None => {
                command.env_remove("TMUX");
            }
        }
        let output = command.output().expect("spawn tmux-goto");
        Spawned {
            code: output.status.code().unwrap_or(1),
            stdout: String::from_utf8(output.stdout).unwrap(),
            stderr: String::from_utf8(output.stderr).unwrap(),
            marker,
            _dir: dir,
        }
    }

    impl Drop for Spawned {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self._dir);
        }
    }
}
