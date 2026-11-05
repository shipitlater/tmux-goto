//! Process entry points for `tmux-goto hooks` and the `goto-hooks` wrapper.
//!
//! The server is an isolated `tmux -f /dev/null -S <temp>`. `TMUX` and
//! `TMUX_PANE` are unset so this never attaches to a live user server.

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};

use tmux_goto::hooks::{self, HookAction};

static LOCK: Mutex<()> = Mutex::new(());
static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

struct Server {
    _lock: MutexGuard<'static, ()>,
    dir: PathBuf,
    sock: PathBuf,
    saved_env: Vec<(&'static str, Option<std::ffi::OsString>)>,
}

impl Server {
    fn new() -> Self {
        let lock = LOCK.lock().unwrap_or_else(|err| err.into_inner());
        let dir = std::env::temp_dir().join(format!(
            "tmux-goto-hooks-cli-{}-{}",
            std::process::id(),
            NEXT_DIR.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&dir).unwrap();
        let sock = dir.join("tmux.sock");
        let saved_env = ["TMUX", "TMUX_PANE", "TMUX_TMPDIR"]
            .into_iter()
            .map(|key| (key, std::env::var_os(key)))
            .collect();
        std::env::remove_var("TMUX");
        std::env::remove_var("TMUX_PANE");
        std::env::set_var("TMUX_TMPDIR", &dir);
        let server = Self {
            _lock: lock,
            dir,
            sock,
            saved_env,
        };
        let started = server.tmux(&[
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "alpha",
            "--",
            "sleep",
            "300",
        ]);
        assert!(
            started.status.success(),
            "stdout={}\nstderr={}",
            started.stdout,
            started.stderr
        );
        server
    }

    fn socket(&self) -> &str {
        self.sock.to_str().expect("socket path")
    }

    fn pid(&self) -> String {
        let output = self.tmux(&["display-message", "-p", "#{pid}"]);
        assert!(output.status.success(), "{}", output.stderr);
        output.stdout.trim().to_string()
    }

    fn tmux(&self, args: &[&str]) -> Captured {
        let output = Command::new("tmux")
            .arg("-S")
            .arg(self.socket())
            .args(args)
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .env("TMUX_TMPDIR", &self.dir)
            .output()
            .expect("spawn tmux");
        Captured::from_output(output)
    }

    fn must(&self, args: &[&str]) -> String {
        let output = self.tmux(args);
        assert!(
            output.status.success(),
            "{args:?}\nstdout={}\nstderr={}",
            output.stdout,
            output.stderr
        );
        output.stdout
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = Command::new("tmux")
            .arg("-S")
            .arg(self.socket())
            .arg("kill-server")
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .env("TMUX_TMPDIR", &self.dir)
            .output();
        let _ = fs::remove_dir_all(&self.dir);
        for (key, value) in self.saved_env.drain(..) {
            match value {
                Some(value) => std::env::set_var(key, value),
                None => std::env::remove_var(key),
            }
        }
    }
}

struct Captured {
    status: std::process::ExitStatus,
    stdout: String,
    stderr: String,
}

impl Captured {
    fn from_output(output: std::process::Output) -> Self {
        Self {
            status: output.status,
            stdout: String::from_utf8(output.stdout).expect("stdout utf-8"),
            stderr: String::from_utf8(output.stderr).expect("stderr utf-8"),
        }
    }
}

#[test]
fn cli_and_wrapper_match_direct_hook_registration() {
    let server = Server::new();
    let socket = server.socket().to_string();
    let pid = server.pid();
    server.must(&[
        "set-hook",
        "-g",
        "pane-bell[aaa-user]",
        "display-message kept",
    ]);
    server.must(&[
        "bind-key",
        "-T",
        "prefix",
        "g",
        "display-message",
        "kept-key",
    ]);
    server.must(&["set-option", "-s", "@user-kept", "kept"]);
    let keys = server.must(&["list-keys", "-T", "prefix"]);

    hooks::install_hooks(&socket).unwrap();
    let installed = snapshot(&server);
    hooks::remove_hooks(&socket).unwrap();
    let removed = snapshot(&server);

    let cli = cli_bin();
    let installed_cli = run(
        &cli,
        &[
            "hooks",
            "install",
            "--socket",
            &socket,
            "--server-pid",
            &pid,
        ],
        "/",
    );
    assert!(installed_cli.status.success(), "{}", installed_cli.stderr);
    assert_eq!(
        installed_cli.stdout,
        format!("{}\n", hooks::success_message(HookAction::Install))
    );
    assert!(installed_cli.stderr.is_empty(), "{}", installed_cli.stderr);
    assert_eq!(snapshot(&server), installed);
    assert_eq!(server.must(&["list-keys", "-T", "prefix"]), keys);
    assert_eq!(
        server.must(&["show-options", "-sqv", "@user-kept"]).trim(),
        "kept"
    );

    let removed_cli = run(
        &cli,
        &["hooks", "remove", "--socket", &socket, "--server-pid", &pid],
        "/",
    );
    assert!(removed_cli.status.success(), "{}", removed_cli.stderr);
    assert_eq!(
        removed_cli.stdout,
        format!("{}\n", hooks::success_message(HookAction::Remove))
    );
    assert!(removed_cli.stderr.is_empty(), "{}", removed_cli.stderr);
    assert_eq!(snapshot(&server), removed);

    let before = snapshot(&server);
    let rejected = run(
        &cli,
        &["hooks", "remove", "--socket", &socket, "--server-pid", "0"],
        "/",
    );
    assert_eq!(rejected.status.code(), Some(1), "{}", rejected.stderr);
    assert!(rejected.stdout.is_empty(), "{}", rejected.stdout);
    assert!(
        rejected.stderr.starts_with("tmux-goto: "),
        "{}",
        rejected.stderr
    );
    assert!(rejected.stderr.ends_with('\n'), "{}", rejected.stderr);
    assert_eq!(snapshot(&server), before);

    let usage = run(&cli, &["hooks", "install"], "/");
    assert_eq!(usage.status.code(), Some(2), "{}", usage.stderr);
    assert!(usage.stderr.starts_with("tmux-goto: "), "{}", usage.stderr);

    let plugin = server.dir.join("plugin ' \"$HOME #{literal}");
    let binary = plugin.join("bin").join("tmux-goto");
    fs::create_dir_all(binary.parent().unwrap()).unwrap();
    fs::copy(&cli, &binary).unwrap();
    fs::set_permissions(&binary, fs::Permissions::from_mode(0o755)).unwrap();
    let wrapper = plugin.join("goto-hooks");
    fs::copy(repo_root().join("goto-hooks"), &wrapper).unwrap();
    fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o755)).unwrap();

    let wrapped = run(
        &wrapper,
        &["install", "--socket", &socket, "--server-pid", &pid],
        "/",
    );
    assert!(
        wrapped.status.success(),
        "stdout={}\nstderr={}",
        wrapped.stdout,
        wrapped.stderr
    );
    assert_eq!(
        wrapped.stdout,
        format!("{}\n", hooks::success_message(HookAction::Install))
    );
    assert_eq!(
        without_pane_bell(&snapshot(&server)),
        without_pane_bell(&installed)
    );
    let bell = server.must(&["show-hooks", "-gw", "pane-bell"]);
    assert!(bell.contains("[aaa-user]"), "{bell}");
    assert_eq!(bell.matches("[tmux-goto]").count(), 1, "{bell}");
    assert!(bell.contains("run-shell -b"), "{bell}");
    assert!(bell.contains("##{literal}"), "{bell}");
    assert!(bell.contains("--pane '#{hook_pane}'"), "{bell}");
    assert!(!bell.contains("##{hook_pane}"), "{bell}");
    assert!(!bell.contains("target/debug/tmux-goto"), "{bell}");
    assert!(!bell.contains("tmux-goto.py"), "{bell}");
    assert_eq!(server.must(&["list-keys", "-T", "prefix"]), keys);

    let wrapped_remove = run(
        &wrapper,
        &["remove", "--socket", &socket, "--server-pid", &pid],
        "/",
    );
    assert!(wrapped_remove.status.success(), "{}", wrapped_remove.stderr);
    assert_eq!(
        wrapped_remove.stdout,
        format!("{}\n", hooks::success_message(HookAction::Remove))
    );
    assert_eq!(snapshot(&server), removed);

    let rejected_wrapper = run(
        &wrapper,
        &["remove", "--socket", &socket, "--server-pid", "0"],
        "/",
    );
    assert_eq!(
        rejected_wrapper.status.code(),
        Some(1),
        "stdout={}\nstderr={}",
        rejected_wrapper.stdout,
        rejected_wrapper.stderr
    );
    assert!(rejected_wrapper.stderr.starts_with("tmux-goto: "));
    assert_eq!(snapshot(&server), removed);

    let missing = server.dir.join("missing-plugin");
    fs::create_dir_all(&missing).unwrap();
    let missing_wrapper = missing.join("goto-hooks");
    fs::copy(&wrapper, &missing_wrapper).unwrap();
    fs::set_permissions(&missing_wrapper, fs::Permissions::from_mode(0o755)).unwrap();
    let failed = run(
        &missing_wrapper,
        &["install", "--socket", &socket, "--server-pid", &pid],
        "/",
    );
    assert!(
        !failed.status.success(),
        "missing binary was treated as success"
    );
    assert_ne!(failed.status.code(), Some(0));
    assert_eq!(snapshot(&server), removed);
}

fn cli_bin() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_tmux-goto"))
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

fn run(program: &Path, args: &[&str], cwd: &str) -> Captured {
    let output = Command::new(program)
        .args(args)
        .current_dir(cwd)
        .env_remove("TMUX")
        .env_remove("TMUX_PANE")
        .output()
        .unwrap_or_else(|err| panic!("failed to start {}: {err}", program.display()));
    Captured::from_output(output)
}

fn snapshot(server: &Server) -> String {
    let mut text = String::new();
    for (label, args) in hook_queries() {
        let output = server.tmux(&args);
        text.push_str(&format!(
            "## {label}\ncode={}\n{}{}\n",
            output.status.code().unwrap_or(-1),
            output.stdout,
            output.stderr
        ));
    }
    text
}

fn hook_queries() -> Vec<(String, Vec<&'static str>)> {
    let mut queries = Vec::new();
    for hook in ["pane-bell", "pane-exited", "window-pane-changed"] {
        queries.push((hook.to_string(), vec!["show-hooks", "-gw", hook]));
    }
    for hook in [
        "session-window-changed",
        "client-session-changed",
        "client-attached",
        "after-set-hook",
        "client-focus-in",
        "client-focus-out",
        "client-detached",
        "@goto-runtime-close-begin",
        "@goto-runtime-close-end",
    ] {
        queries.push((hook.to_string(), vec!["show-hooks", "-g", hook]));
    }
    for name in [
        "@goto-runtime-visits",
        "@goto-runtime-close",
        "@goto-runtime-closing",
        "@user-kept",
    ] {
        queries.push((name.to_string(), vec!["show-options", "-sqv", name]));
    }
    queries
}

fn without_pane_bell(snapshot: &str) -> String {
    let mut text = String::new();
    let mut skip = false;
    for line in snapshot.lines() {
        if let Some(rest) = line.strip_prefix("## ") {
            skip = rest == "pane-bell";
        }
        if !skip {
            text.push_str(line);
            text.push('\n');
        }
    }
    text
}
