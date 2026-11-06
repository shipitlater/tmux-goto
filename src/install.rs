//! Validate one server and register the prefix binding.
//!
//! Feature, key, and name checks run before any binding. A server with no
//! window gets a background `finish-install` instead, and the feature probe
//! option is removed in the window scope that created it. Hook registration
//! calls [`crate::hooks::install_hooks`] directly and does not print its
//! success line.

use std::path::Path;
use std::thread;
use std::time::Duration;

use crate::bell;
use crate::config;
use crate::hooks;
use crate::launcher;
use crate::tmux::{self, Error};

const PROBE_OPTION: &str = "@goto-feature-probe";

/// Register on this server, waiting for its first window only when deferred.
pub fn initialize_plugin(socket_path: &str, binary: &Path, deferred: bool) -> Result<(), Error> {
    if deferred {
        if wait_for_user_window(socket_path)?.is_none() {
            return Ok(());
        }
    } else {
        require_server_features(socket_path)?;
    }
    let key = config::load_key_setting(socket_path)?;
    require_bindable_key(socket_path, &key)?;
    config::load_name_settings(socket_path)?;
    if existing_window(socket_path)?.is_none() {
        schedule_window_install(socket_path, binary)?;
        return Ok(());
    }
    require_option_iteration(socket_path)?;
    if !key.is_empty() {
        bind_picker(socket_path, &key, binary)?;
    }
    hooks::install_hooks(socket_path)?;
    bell::cleanup_orphan_bells(socket_path, None)?;
    Ok(())
}

/// `bin/tmux-goto finish-install >/dev/null 2>&1` with `#` doubled.
///
/// The whole string, including the redirection, is what `run-shell -b` stores.
pub fn deferred_install_command(binary: &Path) -> Result<String, Error> {
    let command = format!(
        "{} finish-install >/dev/null 2>&1",
        tmux::shell_quote(path_str(binary)?)
    );
    Ok(command.replace('#', "##"))
}

fn schedule_window_install(socket_path: &str, binary: &Path) -> Result<(), Error> {
    let command = deferred_install_command(binary)?;
    let result = tmux::run(socket_path, ["run-shell", "-b", command.as_str()])?;
    if !result.success() {
        return Err(Error::failed(detail_or(
            &result.stderr,
            "cannot schedule the picker install",
        )));
    }
    Ok(())
}

fn require_server_features(socket_path: &str) -> Result<(), Error> {
    require_modal_panes(socket_path)?;
    require_pane_bell(socket_path)
}

fn require_modal_panes(socket_path: &str) -> Result<(), Error> {
    let result = tmux::run(
        socket_path,
        [
            "new-pane",
            "-O",
            "-K",
            "-C",
            "-s",
            "default",
            "-B",
            "single",
            "-t",
            "%no-such-pane",
            "--",
            "true",
        ],
    )?;
    let accepted =
        result.stderr.contains("can't find pane") || result.stderr.contains("no current target");
    if !result.success() && accepted && !result.stderr.contains("unknown flag") {
        return Ok(());
    }
    Err(Error::failed("tmux server does not support modal panes"))
}

fn require_pane_bell(socket_path: &str) -> Result<(), Error> {
    let result = tmux::run(socket_path, ["show-hooks", "-g", "pane-bell"])?;
    if !result.success() || result.stderr.contains("invalid option") {
        return Err(Error::failed("tmux server does not support pane-bell"));
    }
    Ok(())
}

fn require_option_iteration(socket_path: &str) -> Result<(), Error> {
    let Some(window_id) = existing_window(socket_path)? else {
        return Err(Error::failed(
            "tmux server does not support option iteration",
        ));
    };
    probe_option_iteration(socket_path, &window_id)
}

fn probe_option_iteration(socket_path: &str, window_id: &str) -> Result<(), Error> {
    let _unset = ProbeUnset {
        socket: socket_path,
        window: window_id,
    };
    let created = tmux::run(
        socket_path,
        ["set-option", "-w", "-t", window_id, PROBE_OPTION, "yes"],
    )?;
    if !created.success() {
        return Err(Error::failed(
            "tmux server does not support option iteration",
        ));
    }
    let shown = tmux::run(
        socket_path,
        [
            "list-windows",
            "-t",
            window_id,
            "-F",
            "#{O/w:#{?#{==:#{option_name},@goto-feature-probe},yes,}}",
        ],
    )?;
    if !shown.success() || shown.stdout.trim() != "yes" {
        return Err(Error::failed(
            "tmux server does not support option iteration",
        ));
    }
    Ok(())
}

struct ProbeUnset<'a> {
    socket: &'a str,
    window: &'a str,
}

impl Drop for ProbeUnset<'_> {
    fn drop(&mut self) {
        let _ = tmux::run(
            self.socket,
            ["set-option", "-wuq", "-t", self.window, PROBE_OPTION],
        );
    }
}

fn wait_for_user_window(socket_path: &str) -> Result<Option<String>, Error> {
    loop {
        let listed = tmux::run(socket_path, ["list-windows", "-F", "#{window_id}"])?;
        if !listed.success() {
            if server_is_gone(&listed.stderr) {
                return Ok(None);
            }
            thread::sleep(Duration::from_millis(50));
            continue;
        }
        if let Some(window) = first_window(&listed.stdout) {
            return Ok(Some(window));
        }
        thread::sleep(Duration::from_millis(50));
    }
}

fn server_is_gone(stderr: &str) -> bool {
    let text = stderr.to_lowercase();
    text.contains("no server running")
        || text.contains("error connecting")
        || text.contains("lost server")
}

fn existing_window(socket_path: &str) -> Result<Option<String>, Error> {
    let listed = tmux::run(socket_path, ["list-windows", "-F", "#{window_id}"])?;
    if !listed.success() {
        return Ok(None);
    }
    Ok(first_window(&listed.stdout))
}

fn first_window(stdout: &str) -> Option<String> {
    stdout
        .lines()
        .find(|line| line.starts_with('@'))
        .map(str::to_string)
}

fn require_bindable_key(socket_path: &str, key: &str) -> Result<(), Error> {
    if key.is_empty() {
        return Ok(());
    }
    let result = tmux::run(socket_path, ["list-keys", "-T", "prefix", "--", key])?;
    if result.stderr.contains("invalid key") {
        return Err(Error::failed("invalid @goto-key"));
    }
    Ok(())
}

fn bind_picker(socket_path: &str, key: &str, binary: &Path) -> Result<(), Error> {
    let command = launcher::binding_command(binary)?;
    let result = tmux::run(
        socket_path,
        [
            "bind-key",
            "-T",
            "prefix",
            key,
            "run-shell",
            command.as_str(),
        ],
    )?;
    if !result.success() {
        let err = result.stderr.trim();
        if err.contains("unknown key") || err.is_empty() {
            return Err(Error::failed("invalid @goto-key"));
        }
        return Err(Error::failed(err.to_string()));
    }
    Ok(())
}

fn path_str(path: &Path) -> Result<&str, Error> {
    path.to_str()
        .ok_or_else(|| Error::failed("plugin binary path is not valid UTF-8"))
}

fn detail_or(stderr: &str, fallback: &str) -> String {
    let detail = stderr.trim();
    if detail.is_empty() {
        fallback.to_string()
    } else {
        detail.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::deferred_install_command;
    use crate::bell::picker_close_hook_body;
    use crate::tmux::harness::{self, debug_binary, Server};
    use crate::tmux::{self, shell_quote};
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::process::{Command, Stdio};
    use std::thread;
    use std::time::{Duration, Instant};

    #[test]
    fn deferred_command_doubles_hashes_and_discards_output() {
        let path = Path::new("/tmp/plugin ' \" #{pid} ##{pid}/bin/tmux-goto");
        let command = deferred_install_command(path).unwrap();
        let expected = format!(
            "{} finish-install >/dev/null 2>&1",
            shell_quote(path.to_str().unwrap())
        )
        .replace('#', "##");
        assert_eq!(command, expected);
        assert!(command.contains("finish-install >/dev/null 2>&1"));
        assert!(command.contains("##{pid}"));
        assert!(!command.replace("##", "").contains('#'));
    }

    #[test]
    fn install_reload_is_silent_and_leaves_no_probe() {
        let server = Server::new();
        let before = pane_ids(&server);
        let binary = debug_binary();
        let binary = binary.to_str().unwrap();
        for _ in 0..2 {
            let installed = server.goto(&["install"]);
            assert_eq!(installed.code, 0, "{}", installed.stderr);
            assert_eq!(installed.stdout, "");
            assert_eq!(installed.stderr, "");
            assert!(!installed.stdout.contains("Goto hooks"));
        }
        let keys = server.tmux(&["list-keys", "-T", "prefix"]).stdout;
        assert_eq!(keys.matches(binary).count(), 1, "{keys}");
        assert_eq!(keys.matches(" open").count(), 1, "{keys}");
        let tab = server.key_command("Tab");
        assert!(tab.contains("run-shell"), "{tab}");
        assert!(tab.contains("#{q/s:client_tty}"), "{tab}");
        assert!(!tab.contains("##{q/s:client_tty}"), "{tab}");
        assert!(!tab.contains("switch-mode"), "{tab}");
        assert!(!server
            .tmux(&["list-keys", "-T", "root"])
            .stdout
            .contains(binary));
        assert!(option(&server, "-gqv", "@goto-runtime-key").is_empty());
        assert!(option(&server, "-sqv", "@goto-runtime-key").is_empty());
        assert!(window_probe(&server).is_empty());
        assert_eq!(pane_ids(&server), before);
        assert_hooks_once(&server);
        assert_close_hook_matches(&server);
        let bell = hook_body(
            &server.must(&["show-hooks", "-gw", "pane-bell"]).stdout,
            "[tmux-goto]",
        );
        assert!(bell.contains("run-shell -b"), "{bell}");
        assert!(
            bell.contains("--pane '#{hook_pane}' >/dev/null 2>&1; :"),
            "{bell}"
        );
        assert!(!bell.contains("##{hook_pane}"), "{bell}");
        assert!(!bell.contains("tmux-goto.py"), "{bell}");
    }

    #[test]
    fn key_policy_keeps_previous_bindings_and_rejects_invalid_values() {
        let server = Server::new();
        assert_eq!(server.goto(&["install"]).code, 0);
        server.must(&["set-option", "-g", "@goto-key", "g"]);
        assert_eq!(server.goto(&["install"]).code, 0);
        let keys = listed_keys(&server);
        assert_eq!(keys.matches(" open").count(), 2, "{keys}");
        assert!(server.key_command("Tab").contains(" open"));
        assert!(server.key_command("g").contains(" open"));

        server.must(&["set-option", "-g", "@goto-key", "NotAKey"]);
        let rejected = server.goto(&["install"]);
        assert_eq!(rejected.code, 1, "{}", rejected.stderr);
        assert!(rejected.stdout.is_empty());
        assert!(
            rejected.stderr.contains("tmux-goto: invalid @goto-key"),
            "{}",
            rejected.stderr
        );
        let finished = server.goto(&["finish-install"]);
        assert_eq!(finished.code, 0, "{}", finished.stderr);
        assert!(finished.stdout.is_empty());
        assert!(
            finished.stderr.contains("tmux-goto: invalid @goto-key"),
            "{}",
            finished.stderr
        );
        assert_eq!(listed_keys(&server).matches(" open").count(), 2);
        assert_hooks_once(&server);

        server.must(&["set-option", "-g", "@goto-key", "g"]);
        server.must(&[
            "set-option",
            "-g",
            "@goto-window-name-option",
            "window_name",
        ]);
        let named = server.goto(&["install"]);
        assert_eq!(named.code, 1);
        assert!(named
            .stderr
            .contains("tmux-goto: invalid @goto-window-name-option"));
        assert_eq!(listed_keys(&server).matches(" open").count(), 2);
        server.must(&["set-option", "-gu", "@goto-window-name-option"]);

        server.must(&["set-option", "-g", "@goto-key", ""]);
        let disabled = server.goto(&["install"]);
        assert_eq!(disabled.code, 0, "{}", disabled.stderr);
        assert!(disabled.stdout.is_empty());
        assert_eq!(listed_keys(&server).matches(" open").count(), 2);
        assert!(window_probe(&server).is_empty());
    }

    #[test]
    fn invalid_audio_does_not_block_install() {
        let server = Server::new();
        server.must(&["set-option", "-g", "@goto-bell-sound", "maybe"]);
        server.must(&["set-option", "-g", "@goto-bell-sound-file", "relative.wav"]);
        let installed = server.goto(&["install"]);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        assert!(installed.stdout.is_empty());
        assert!(server.key_command("Tab").contains(" open"));
    }

    #[test]
    fn failed_probes_and_invalid_options_leave_no_binding() {
        assert_probe_rejected(
            "*'%no-such-pane'*)\n      echo \"command new-pane: unknown flag -O\" >&2\n      exit 1\n      ;;\n",
            "tmux server does not support modal panes",
            &["%no-such-pane"],
            true,
        );
        assert_probe_rejected(
            "*'pane-bell'*)\n      echo \"invalid option: pane-bell\" >&2\n      exit 1\n      ;;\n",
            "tmux server does not support pane-bell",
            &["%no-such-pane", "pane-bell"],
            true,
        );
        assert_probe_rejected(
            "*'#{O/w:'*)\n      echo \"option iteration is unavailable\" >&2\n      exit 1\n      ;;\n",
            "tmux server does not support option iteration",
            &["%no-such-pane", "pane-bell", "#{O/w:"],
            false,
        );

        let server = Server::empty();
        let log = server.root().join("invalid.txt");
        let wrapper = logging_wrapper(server.root(), &log, "");
        server.must(&["set-option", "-g", "@goto-key", "NotAKey"]);
        let path = prefixed_path(&wrapper);
        let rejected = server.run_binary(
            &debug_binary(),
            &["install"],
            &server.server_pid(),
            Some(path.as_os_str()),
        );
        assert_eq!(rejected.code, 1, "{}", rejected.stderr);
        assert!(rejected.stderr.contains("invalid @goto-key"));
        let recorded = fs::read_to_string(&log).unwrap();
        assert!(!recorded.contains("finish-install"), "{recorded}");
        assert!(!recorded.contains("bind-key"), "{recorded}");
        assert!(!recorded.contains(PROBE_OPTION), "{recorded}");
        server.must(&["set-option", "-gu", "@goto-key"]);
        server.must(&[
            "set-option",
            "-g",
            "@goto-window-name-option",
            "window_name",
        ]);
        let _ = fs::write(&log, "");
        let named = server.run_binary(
            &debug_binary(),
            &["install"],
            &server.server_pid(),
            Some(path.as_os_str()),
        );
        assert_eq!(named.code, 1, "{}", named.stderr);
        assert!(named.stderr.contains("invalid @goto-window-name-option"));
        let recorded = fs::read_to_string(&log).unwrap();
        assert!(!recorded.contains("finish-install"), "{recorded}");
        assert!(!recorded.contains("bind-key"), "{recorded}");
        server.must(&["new-session", "-d", "-s", "alpha", "--", "sleep", "300"]);
        thread::sleep(Duration::from_millis(400));
        assert!(!listed_keys(&server).contains(debug_binary().to_str().unwrap()));
        assert!(window_probe(&server).is_empty());
        assert_hooks_absent(&server);
    }

    #[test]
    fn deferred_install_waits_for_the_first_window() {
        let server = Server::empty();
        let log = server.root().join("deferred.txt");
        let wrapper = logging_wrapper(server.root(), &log, "");
        let binary = debug_binary();
        let path = prefixed_path(&wrapper);
        let installed = server.run_binary(
            &binary,
            &["install"],
            &server.server_pid(),
            Some(path.as_os_str()),
        );
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        assert_eq!(installed.stdout, "");
        assert_eq!(installed.stderr, "");
        let recorded = fs::read_to_string(&log).unwrap();
        let expected = deferred_install_command(&binary).unwrap();
        assert!(recorded.contains(&expected), "{recorded}");
        assert!(recorded.contains("run-shell"), "{recorded}");
        assert!(!recorded.contains("bind-key"), "{recorded}");
        assert!(!listed_keys(&server).contains(binary.to_str().unwrap()));
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "alpha",
            "-x",
            "80",
            "-y",
            "24",
            "--",
            "sleep",
            "600",
        ]);
        harness::wait_until(
            || {},
            || server.key_command("Tab").contains(" open") && picker_hooks_visible(&server),
            || {
                format!(
                    "{}\n{}",
                    server.key_command("Tab"),
                    server.tmux(&["show-hooks", "-gw", "pane-bell"]).stdout
                )
            },
        );
        assert!(window_probe(&server).is_empty());
        assert_eq!(
            server
                .tmux(&["list-sessions", "-F", "#{session_name}"])
                .stdout,
            "alpha\n"
        );
        assert_hooks_once(&server);
    }

    #[test]
    fn config_install_returns_before_the_first_session_and_survives_a_delay() {
        assert_config_install(false);
        assert_config_install(true);
    }

    #[test]
    fn restarted_deferred_worker_does_not_install() {
        assert_restarted_worker("list-windows", true);
        assert_restarted_worker("@goto-feature-probe", false);
    }

    #[test]
    fn reload_preserves_user_hooks_settings_and_native_bells() {
        let server = Server::new();
        server.must(&["set-option", "-g", "monitor-bell", "off"]);
        let native: Vec<String> = ["monitor-bell", "bell-action", "visual-bell"]
            .into_iter()
            .map(|name| server.tmux(&["show-options", "-gv", name]).stdout)
            .collect();
        server.must(&["set-option", "-g", "@goto-window-name-option", "@label"]);
        server.must(&["set-option", "-g", "@goto-pane-name-option", "@task"]);
        server.must(&[
            "set-hook",
            "-g",
            "pane-bell[aaa-user]",
            "display-message kept",
        ]);
        assert_eq!(server.goto(&["install"]).code, 0);
        assert_eq!(server.goto(&["install"]).code, 0);
        let hooks = server.must(&["show-hooks", "-gw", "pane-bell"]).stdout;
        assert_eq!(hooks.matches("[tmux-goto]").count(), 1, "{hooks}");
        assert_eq!(hooks.matches("[aaa-user]").count(), 1, "{hooks}");
        assert!(hooks.contains("kept"), "{hooks}");
        for (name, before) in ["monitor-bell", "bell-action", "visual-bell"]
            .into_iter()
            .zip(native)
        {
            assert_eq!(
                server.tmux(&["show-options", "-gv", name]).stdout,
                before,
                "{name}"
            );
        }
        assert_eq!(
            option(&server, "-gqv", "@goto-window-name-option"),
            "@label"
        );
        assert_eq!(option(&server, "-gqv", "@goto-pane-name-option"), "@task");
        assert_eq!(listed_keys(&server).matches(" open").count(), 1);
    }

    #[test]
    fn install_clears_only_dead_bells() {
        let server = Server::new();
        let living = server.display("alpha:0", "#{pane_id}");
        server.must(&["set-option", "-s", &format!("@goto-bell-{living}"), "1"]);
        server.must(&["set-option", "-s", "@goto-bell-%999", "1"]);
        assert_eq!(server.goto(&["install"]).code, 0);
        assert_eq!(
            option(&server, "-sqv", &format!("@goto-bell-{living}")),
            "1"
        );
        assert!(option(&server, "-sqv", "@goto-bell-%999").is_empty());
        assert_eq!(server.goto(&["install"]).code, 0);
        assert_eq!(
            option(&server, "-sqv", &format!("@goto-bell-{living}")),
            "1"
        );
        let missed = server
            .must(&[
                "split-window",
                "-d",
                "-t",
                &living,
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "sleep",
                "600",
            ])
            .stdout
            .trim()
            .to_string();
        server.must(&["set-option", "-s", &format!("@goto-bell-{missed}"), "1"]);
        server.must(&["kill-pane", "-t", &missed]);
        assert_eq!(server.goto(&["install"]).code, 0);
        assert!(option(&server, "-sqv", &format!("@goto-bell-{missed}")).is_empty());
        assert_eq!(
            option(&server, "-sqv", &format!("@goto-bell-{living}")),
            "1"
        );
    }

    #[test]
    fn stored_binding_shows_the_picker_and_moves() {
        let server = Server::new();
        server.must(&["set-option", "-g", "@goto-bell-sound", "off"]);
        let installed = server.goto(&["install"]);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        assert_eq!(installed.stdout, "");
        let target = server
            .must(&[
                "new-window",
                "-d",
                "-n",
                "movetarget",
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "sleep",
                "600",
            ])
            .stdout
            .trim()
            .to_string();
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, _) = client.wait_for_client(&server);
        client.write_all(b"\x02\t");
        let modal = server.wait_modal();
        let frame = server.capture_until(&modal, "j/k: row");
        assert!(frame.contains("j/k: row"), "{frame}");
        server.must(&["send-keys", "-t", &modal, "/"]);
        server.must(&["send-keys", "-t", &modal, "-l", "movetarget"]);
        server.capture_until(&modal, "/ movetarget");
        server.must(&["send-keys", "-t", &modal, "Enter"]);
        harness::wait_until(
            || client.drain(),
            || {
                client_pane(&server, &tty) == target
                    && !pane_ids(&server).iter().any(|id| id == &modal)
            },
            || {
                format!(
                    "client={} panes={}",
                    client_pane(&server, &tty),
                    pane_ids(&server).join(" ")
                )
            },
        );
        drop(client);
    }

    #[test]
    fn quoted_path_and_comma_socket_run_the_binding_and_hook() {
        let server = Server::prepare("socket, dir/srv \"1\".sock");
        let conf = server.root().join("empty.conf");
        fs::write(&conf, "set-option -s exit-empty off\n").unwrap();
        let started = server.tmux(&["-f", conf.to_str().unwrap(), "start-server"]);
        assert_eq!(started.code, 0, "{}", started.stderr);
        let injected = server.root().join("injected");
        let plugin = server.root().join(format!(
            "plugin ' \" #{{pid}} ##{{pid}} $(touch {})",
            injected.display()
        ));
        let binary = plugin.join("bin").join("tmux-goto");
        copy_binary(&binary);
        assert!(binary.to_str().unwrap().contains('#'));
        assert!(binary.to_str().unwrap().contains('\''));
        assert!(binary.to_str().unwrap().contains('"'));
        assert!(binary.to_str().unwrap().contains(' '));
        let installed = server.run_binary(&binary, &["install"], &server.server_pid(), None);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        assert_eq!(installed.stdout, "");
        assert!(!injected.exists(), "install expanded a shell fragment");
        assert!(!listed_keys(&server).contains(" open"));
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "alpha",
            "-x",
            "120",
            "-y",
            "40",
            "--",
            "sleep",
            "600",
        ]);
        harness::wait_until(
            || {},
            || server.key_command("Tab").contains(" open") && picker_hooks_visible(&server),
            || {
                format!(
                    "{}\n{}",
                    server.key_command("Tab"),
                    server.tmux(&["show-hooks", "-gw", "pane-bell"]).stdout
                )
            },
        );
        let tab = server.key_command("Tab");
        assert!(tab.contains("##{pid}"), "{tab}");
        assert!(tab.contains("#{q/s:pane_id}"), "{tab}");
        assert!(!tab.contains("##{q/s:pane_id}"), "{tab}");
        assert!(window_probe(&server).is_empty());
        let bell = hook_body(
            &server.must(&["show-hooks", "-gw", "pane-bell"]).stdout,
            "[tmux-goto]",
        );
        assert!(bell.contains("socket, dir"), "{bell}");
        assert!(
            bell.contains("srv \"1\".sock") || bell.contains("srv \\\"1\\\".sock"),
            "{bell}"
        );
        assert!(bell.contains("##{pid}"), "{bell}");
        assert!(bell.contains("#{hook_pane}"), "{bell}");
        assert!(!bell.contains("##{hook_pane}"), "{bell}");
        assert!(bell.contains("run-shell -b"), "{bell}");

        server.must(&["respawn-pane", "-k", "-t", "alpha:0", "--", "sh"]);
        let pane = server.display("alpha:0", "#{pane_id}");
        harness::wait_until(
            || {},
            || {
                let command = server.display(&pane, "#{pane_current_command}");
                !command.is_empty() && command != "sleep"
            },
            || server.display(&pane, "#{pane_current_command}"),
        );
        server.must(&["send-keys", "-t", &pane, "printf '\\a'", "Enter"]);
        harness::wait_until(
            || {},
            || option(&server, "-sqv", &format!("@goto-bell-{pane}")) == "1",
            || server.tmux(&["show-options", "-s"]).stdout,
        );
        assert!(!injected.exists(), "hook expanded a shell fragment");

        let target = server
            .must(&[
                "new-window",
                "-d",
                "-n",
                "movetarget",
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "sleep",
                "600",
            ])
            .stdout
            .trim()
            .to_string();
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, _) = client.wait_for_client(&server);
        client.write_all(b"\x02\t");
        let modal = server.wait_modal();
        let frame = server.capture_until(&modal, "j/k: row");
        assert!(frame.contains("j/k: row"), "{frame}");
        server.must(&["send-keys", "-t", &modal, "/"]);
        server.must(&["send-keys", "-t", &modal, "-l", "movetarget"]);
        server.capture_until(&modal, "/ movetarget");
        server.must(&["send-keys", "-t", &modal, "Enter"]);
        harness::wait_until(
            || client.drain(),
            || client_pane(&server, &tty) == target,
            || format!("client={}", client_pane(&server, &tty)),
        );
        assert!(!injected.exists());
        drop(client);
    }

    fn assert_config_install(delay: bool) {
        let server = Server::prepare("tmux.sock");
        let binary = debug_binary();
        let install = format!(
            "{} install >/dev/null 2>&1",
            shell_quote(binary.to_str().unwrap())
        );
        let mut text = format!("run-shell {}\n", tmux::tmux_quote(&install));
        if delay {
            text.push_str("run-shell 'sleep 6'\n");
        }
        text.push_str("new-session -d -s alpha -x 80 -y 24 -- sleep 600\n");
        let conf = server
            .root()
            .join(if delay { "late.conf" } else { "early.conf" });
        fs::write(&conf, text).unwrap();
        let started = Instant::now();
        let result = server.tmux(&["-f", conf.to_str().unwrap(), "start-server"]);
        let elapsed = started.elapsed();
        assert_eq!(result.code, 0, "{}", result.stderr);
        if delay {
            assert!(elapsed >= Duration::from_secs(5), "{elapsed:?}");
        } else {
            assert!(elapsed < Duration::from_millis(2500), "{elapsed:?}");
        }
        harness::wait_until(
            || {},
            || server.key_command("Tab").contains(" open") && picker_hooks_visible(&server),
            || {
                format!(
                    "{elapsed:?}\n{}\n{}",
                    server.key_command("Tab"),
                    server.tmux(&["show-hooks", "-gw", "pane-bell"]).stdout
                )
            },
        );
        assert_eq!(
            server
                .tmux(&["list-sessions", "-F", "#{session_name}"])
                .stdout,
            "alpha\n"
        );
        assert!(window_probe(&server).is_empty());
        assert_eq!(server.display("alpha:", "#{pane_mode}"), "");
        assert_hooks_once(&server);
    }

    fn assert_restarted_worker(token: &str, empty: bool) {
        let server = if empty {
            Server::empty()
        } else {
            Server::new()
        };
        let old_pid = server.server_pid();
        let ready = server.root().join(format!("ready-{token}"));
        let release = server.root().join(format!("release-{token}"));
        let wrapper = pausing_wrapper(server.root(), &ready, &release, token);
        let child = Command::new(debug_binary())
            .arg("finish-install")
            .env("TMUX", format!("{},{old_pid},0", server.socket()))
            .env_remove("TMUX_PANE")
            .env("TMUX_TMPDIR", server.root())
            .env("PATH", prefixed_path(&wrapper))
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0)
            .spawn()
            .expect("spawn finish-install");
        let mut group = ProcessGroup {
            pid: child.id() as i32,
        };
        harness::wait_until(
            || {},
            || ready.is_file(),
            || format!("worker did not reach {token}"),
        );
        let _ = server.tmux(&["kill-server"]);
        let restarted = server.tmux(&[
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "alpha",
            "--",
            "sleep",
            "600",
        ]);
        assert_eq!(restarted.code, 0, "{}", restarted.stderr);
        assert_ne!(server.server_pid(), old_pid);
        fs::write(&release, b"").unwrap();
        let output = wait_child(child);
        group.pid = 0;
        let stdout = String::from_utf8(output.stdout).unwrap();
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert_eq!(output.status.code(), Some(0), "{stderr}");
        assert_eq!(stdout, "");
        if token == "list-windows" {
            assert_eq!(stderr, "");
        } else {
            assert!(stderr.contains("tmux-goto:"), "{stderr}");
        }
        assert!(!listed_keys(&server).contains(debug_binary().to_str().unwrap()));
        assert!(window_probe(&server).is_empty());
        assert_hooks_absent(&server);
    }

    fn assert_probe_rejected(arms: &str, message: &str, order: &[&str], forbid_probe: bool) {
        let server = Server::new();
        let log = server.root().join("probe.txt");
        let wrapper = logging_wrapper(server.root(), &log, arms);
        let path = prefixed_path(&wrapper);
        let result = server.run_binary(
            &debug_binary(),
            &["install"],
            &server.server_pid(),
            Some(path.as_os_str()),
        );
        assert_eq!(result.code, 1, "{}", result.stderr);
        assert!(result.stdout.is_empty(), "{}", result.stdout);
        assert!(
            result.stderr.contains("tmux-goto:") && result.stderr.contains(message),
            "{}",
            result.stderr
        );
        let tab = server.key_command("Tab");
        assert!(tab.contains("switch-mode"), "{tab}");
        assert!(!tab.contains(" open"), "{tab}");
        assert!(window_probe(&server).is_empty());
        assert_hooks_absent(&server);
        let recorded = fs::read_to_string(&log).unwrap();
        let mut last = None;
        for token in order {
            let at = recorded
                .find(token)
                .unwrap_or_else(|| panic!("{token} missing\n{recorded}"));
            if let Some(previous) = last {
                assert!(at > previous, "{recorded}");
            }
            last = Some(at);
        }
        assert!(!recorded.contains("bind-key"), "{recorded}");
        if forbid_probe {
            assert!(!recorded.contains(PROBE_OPTION), "{recorded}");
        }
    }

    fn assert_close_hook_matches(server: &Server) {
        let expected = picker_close_hook_body();
        server.must(&["set-hook", "-g", "after-set-hook[reference]", &expected]);
        let shown = server.must(&["show-hooks", "-g", "after-set-hook"]).stdout;
        assert_eq!(
            hook_body(&shown, "[tmux-goto]"),
            hook_body(&shown, "[reference]"),
            "{shown}"
        );
        server.must(&["set-hook", "-gu", "after-set-hook[reference]"]);
    }

    fn picker_hooks_visible(server: &Server) -> bool {
        server
            .tmux(&["show-hooks", "-gw", "pane-bell"])
            .stdout
            .contains("[tmux-goto]")
    }

    fn assert_hooks_once(server: &Server) {
        for hook in ["pane-bell", "pane-exited", "window-pane-changed"] {
            let text = server.must(&["show-hooks", "-gw", hook]).stdout;
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
        for hook in [
            "session-window-changed",
            "client-session-changed",
            "client-attached",
            "after-set-hook",
        ] {
            let text = server.must(&["show-hooks", "-g", hook]).stdout;
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
    }

    fn assert_hooks_absent(server: &Server) {
        for hook in ["pane-bell", "pane-exited", "window-pane-changed"] {
            let text = server.tmux(&["show-hooks", "-gw", hook]).stdout;
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
        for hook in [
            "session-window-changed",
            "client-session-changed",
            "client-attached",
            "after-set-hook",
        ] {
            let text = server.tmux(&["show-hooks", "-g", hook]).stdout;
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
    }

    fn logging_wrapper(root: &Path, log: &Path, arms: &str) -> PathBuf {
        let dir = root.join(format!("wrap-{}", root.join(log).exists() as u8));
        if dir.exists() {
            let _ = fs::remove_dir_all(&dir);
        }
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("tmux");
        let script = format!(
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> {}\nfor arg in \"$@\"; do\ncase \"$arg\" in\n{arms}esac\ndone\nexec {} \"$@\"\n",
            shell_quote(log.to_str().unwrap()),
            shell_quote(real_tmux().to_str().unwrap()),
        );
        fs::write(&path, script).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        dir
    }

    fn pausing_wrapper(root: &Path, ready: &Path, release: &Path, token: &str) -> PathBuf {
        let dir = root.join(format!("pause-{token}"));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("tmux");
        let script = format!(
            "#!/bin/sh\nfor arg in \"$@\"; do\ncase \"$arg\" in\n*{token}*)\n/usr/bin/touch {}\nwhile [ ! -f {} ]; do /bin/sleep 0.01; done\n;;\nesac\ndone\nexec {} \"$@\"\n",
            shell_quote(ready.to_str().unwrap()),
            shell_quote(release.to_str().unwrap()),
            shell_quote(real_tmux().to_str().unwrap()),
        );
        fs::write(&path, script).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        dir
    }

    fn prefixed_path(dir: &Path) -> std::ffi::OsString {
        let mut path = std::ffi::OsString::from(dir);
        path.push(":");
        if let Some(current) = std::env::var_os("PATH") {
            path.push(current);
        }
        path
    }

    fn copy_binary(dest: &Path) {
        fs::create_dir_all(dest.parent().unwrap()).unwrap();
        fs::copy(debug_binary(), dest).unwrap();
        fs::set_permissions(dest, fs::Permissions::from_mode(0o755)).unwrap();
    }

    fn real_tmux() -> PathBuf {
        let output = Command::new("/bin/sh")
            .args(["-c", "command -v tmux"])
            .output()
            .unwrap();
        let path = String::from_utf8(output.stdout).unwrap();
        PathBuf::from(path.trim())
    }

    fn wait_child(mut child: std::process::Child) -> std::process::Output {
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            match child.try_wait() {
                Ok(Some(_)) => return child.wait_with_output().expect("reap worker"),
                Ok(None) if Instant::now() >= deadline => {
                    let _ = child.kill();
                    let output = child.wait_with_output().expect("reap killed worker");
                    panic!(
                        "finish-install did not exit\n{}",
                        String::from_utf8_lossy(&output.stderr)
                    );
                }
                Ok(None) => thread::sleep(Duration::from_millis(20)),
                Err(err) => panic!("wait worker: {err}"),
            }
        }
    }

    struct ProcessGroup {
        pid: i32,
    }

    impl Drop for ProcessGroup {
        fn drop(&mut self) {
            if self.pid > 0 {
                unsafe {
                    libc::kill(-self.pid, libc::SIGKILL);
                }
            }
        }
    }

    fn listed_keys(server: &Server) -> String {
        server.tmux(&["list-keys", "-T", "prefix"]).stdout
    }

    fn option(server: &Server, flags: &str, name: &str) -> String {
        let mut args = vec!["show-options"];
        args.extend(flags.split_whitespace());
        args.push(name);
        server.tmux(&args).stdout.trim().to_string()
    }

    fn window_probe(server: &Server) -> String {
        option(server, "-wqv", PROBE_OPTION)
    }

    fn pane_ids(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-panes", "-a", "-F", "#{pane_id}"])
            .stdout
            .split_whitespace()
            .map(str::to_string)
            .collect()
    }

    fn client_pane(server: &Server, tty: &str) -> String {
        let listed = server
            .tmux(&["list-clients", "-F", "#{client_tty}\t#{pane_id}"])
            .stdout;
        for line in listed.lines() {
            let mut parts = line.split('\t');
            if let (Some(client), Some(pane)) = (parts.next(), parts.next()) {
                if client == tty {
                    return pane.to_string();
                }
            }
        }
        String::new()
    }

    fn hook_body(text: &str, key: &str) -> String {
        text.lines()
            .find(|line| line.contains(key))
            .map(|line| {
                let start = line.find(key).expect("key") + key.len();
                line[start..].trim().to_string()
            })
            .unwrap_or_default()
    }

    const PROBE_OPTION: &str = "@goto-feature-probe";
}
