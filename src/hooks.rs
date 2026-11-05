//! Register or remove the reserved Goto hook names on one server.
//!
//! Only explicit local hook arrays are extended. Inherited hooks stay
//! inherited. No previous binding, hook body, or ownership history is stored.
//! Callers that know the server PID wrap these functions with
//! [`tmux::guard_worker_server`]. Nothing here execs `goto-hooks` or the
//! tmux-goto binary, and nothing here prints the success line.

use std::path::{Path, PathBuf};

use crate::bell::{self, CLOSE_OPTION, CLOSING_OPTION, VISITS_OPTION};
use crate::focus;
use crate::tmux::{self, Error};

const WINDOW_HOOKS: &[&str] = &["pane-bell", "pane-exited", "window-pane-changed"];
const PANE_HOOKS: &[&str] = &["pane-bell", "pane-exited"];
const SESSION_HOOKS: &[&str] = &[
    "session-window-changed",
    "client-session-changed",
    "client-attached",
    "after-set-hook",
    "client-focus-in",
    "client-focus-out",
    "client-detached",
];

/// Which hooks CLI outcome the shared success line describes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HookAction {
    Install,
    Remove,
}

/// A global hook table or an existing explicit local hook array.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookTarget {
    pub scope: HookScope,
    pub target: String,
    pub hook: String,
}

/// Where a hook array was found.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum HookScope {
    Global,
    Window,
    Pane,
    Session,
}

/// `Goto hooks installed on this server.` or `Goto hooks removed on this server.`
///
/// The hooks CLI prints this. Install and the picker menu do not print it
/// themselves.
pub fn success_message(action: HookAction) -> &'static str {
    match action {
        HookAction::Install => "Goto hooks installed on this server.",
        HookAction::Remove => "Goto hooks removed on this server.",
    }
}

/// Register named hooks without retaining their previous contents.
pub fn install_hooks(socket_path: &str) -> Result<(), Error> {
    install_hooks_with_binary(socket_path, &plugin_binary())
}

/// Remove only reserved Goto entries from hook tables that still exist.
pub fn remove_hooks(socket_path: &str) -> Result<(), Error> {
    let targets = collect_hook_targets(socket_path)?;
    let mut commands = Vec::new();
    for target in &targets {
        if !commands.is_empty() {
            commands.push(";".to_string());
        }
        if target.scope == HookScope::Global {
            commands.extend([
                "set-hook".to_string(),
                "-gu".to_string(),
                format!("{}[tmux-goto]", target.hook),
            ]);
        } else {
            commands.extend([
                "if-shell".to_string(),
                "-F".to_string(),
                array_exists_format(target)?,
                unset_hook_command(target)?,
                String::new(),
            ]);
        }
    }
    for (name, _body) in bell::close_boundary_hooks() {
        commands.extend([
            ";".to_string(),
            "set-hook".to_string(),
            "-gu".to_string(),
            name.to_string(),
        ]);
    }
    for name in [VISITS_OPTION, CLOSE_OPTION, CLOSING_OPTION] {
        commands.extend([
            ";".to_string(),
            "set-option".to_string(),
            "-suq".to_string(),
            name.to_string(),
        ]);
    }
    tmux_ok(socket_path, commands, "cannot remove Goto hooks")?;
    focus::clear_focus_state(socket_path)
}

/// Prepare only the executor needed to close a direct picker.
pub fn ensure_picker_close_hook(socket_path: &str) -> Result<(), Error> {
    let targets = collect_named(socket_path, &["after-set-hook"])?;
    merge_hook_targets(socket_path, &targets)?;
    install_close_boundaries(socket_path)
}

/// Read global hook tables and explicit local arrays.
///
/// Inherited hooks are not copied. An explicit empty local array is included.
/// Linked windows and panes are visited once, by id.
pub fn collect_hook_targets(socket_path: &str) -> Result<Vec<HookTarget>, Error> {
    let mut names = Vec::with_capacity(WINDOW_HOOKS.len() + SESSION_HOOKS.len());
    names.extend(WINDOW_HOOKS.iter().copied());
    names.extend(SESSION_HOOKS.iter().copied());
    collect_named(socket_path, &names)
}

/// Set one reserved key, keeping unrelated keys and local inheritance.
pub fn merge_hook_targets(socket_path: &str, targets: &[HookTarget]) -> Result<(), Error> {
    merge_hook_targets_with_binary(socket_path, targets, &plugin_binary())
}

fn install_hooks_with_binary(socket_path: &str, binary: &Path) -> Result<(), Error> {
    let targets = collect_hook_targets(socket_path)?;
    merge_hook_targets_with_binary(socket_path, &targets, binary)?;
    install_close_boundaries(socket_path)?;
    tmux_ok(
        socket_path,
        vec![
            "set-option".to_string(),
            "-s".to_string(),
            VISITS_OPTION.to_string(),
            "1".to_string(),
        ],
        "cannot enable visit hooks",
    )
}

fn install_close_boundaries(socket_path: &str) -> Result<(), Error> {
    for (name, body) in bell::close_boundary_hooks() {
        tmux_ok(
            socket_path,
            vec![
                "set-hook".to_string(),
                "-g".to_string(),
                name.to_string(),
                body,
            ],
            &format!("cannot register {name}"),
        )?;
    }
    tmux_ok(
        socket_path,
        vec![
            "set-option".to_string(),
            "-s".to_string(),
            CLOSE_OPTION.to_string(),
            "1".to_string(),
        ],
        "cannot enable picker close",
    )
}

fn collect_named(socket_path: &str, hook_names: &[&str]) -> Result<Vec<HookTarget>, Error> {
    let window_hooks = filter_hooks(WINDOW_HOOKS, hook_names);
    let pane_hooks = filter_hooks(PANE_HOOKS, hook_names);
    let session_hooks = filter_hooks(SESSION_HOOKS, hook_names);
    let mut targets = Vec::new();
    for hook in &window_hooks {
        require_hook_table(socket_path, &["show-options", "-gHw"], hook)?;
        targets.push(HookTarget {
            scope: HookScope::Global,
            target: String::new(),
            hook: (*hook).to_string(),
        });
    }
    for hook in &session_hooks {
        require_hook_table(socket_path, &["show-options", "-gH"], hook)?;
        targets.push(HookTarget {
            scope: HookScope::Global,
            target: String::new(),
            hook: (*hook).to_string(),
        });
    }
    if !window_hooks.is_empty() {
        for window_id in listed_ids(
            socket_path,
            &["list-windows", "-a", "-F", "#{window_id}"],
            '@',
        )? {
            for hook in &window_hooks {
                if explicit_array(
                    socket_path,
                    &["show-options", "-Hw", "-t", &window_id],
                    hook,
                )? {
                    targets.push(HookTarget {
                        scope: HookScope::Window,
                        target: window_id.clone(),
                        hook: (*hook).to_string(),
                    });
                }
            }
        }
    }
    if !pane_hooks.is_empty() {
        for pane_id in listed_ids(socket_path, &["list-panes", "-a", "-F", "#{pane_id}"], '%')? {
            for hook in &pane_hooks {
                if explicit_array(socket_path, &["show-options", "-Hp", "-t", &pane_id], hook)? {
                    targets.push(HookTarget {
                        scope: HookScope::Pane,
                        target: pane_id.clone(),
                        hook: (*hook).to_string(),
                    });
                }
            }
        }
    }
    if !session_hooks.is_empty() {
        for session_id in listed_ids(socket_path, &["list-sessions", "-F", "#{session_id}"], '$')? {
            for hook in &session_hooks {
                if explicit_array(
                    socket_path,
                    &["show-options", "-H", "-t", &session_id],
                    hook,
                )? {
                    targets.push(HookTarget {
                        scope: HookScope::Session,
                        target: session_id.clone(),
                        hook: (*hook).to_string(),
                    });
                }
            }
        }
    }
    Ok(targets)
}

fn merge_hook_targets_with_binary(
    socket_path: &str,
    targets: &[HookTarget],
    binary: &Path,
) -> Result<(), Error> {
    let bodies = reserved_bodies(socket_path, targets, binary)?;
    let mut commands = Vec::new();
    for target in targets {
        let body = bodies
            .iter()
            .find(|(name, _)| name == &target.hook)
            .map(|(_, body)| body.clone())
            .ok_or_else(|| Error::Failed(format!("cannot register {} hook", target.hook)))?;
        if !commands.is_empty() {
            commands.push(";".to_string());
        }
        if target.scope == HookScope::Global {
            commands.extend([
                "set-hook".to_string(),
                "-g".to_string(),
                format!("{}[tmux-goto]", target.hook),
                body,
            ]);
        } else {
            commands.extend([
                "if-shell".to_string(),
                "-F".to_string(),
                array_exists_format(target)?,
                set_hook_command(target, &body)?,
                String::new(),
            ]);
        }
    }
    if commands.is_empty() {
        return Ok(());
    }
    tmux_ok(socket_path, commands, "cannot register Goto hooks")
}

/// Reserved hook bodies, with focus and the pane-bell player appended.
///
/// `client-attached` is the visit body, then ` ; `, then the focus body.
/// The close hook body is stored as [`bell::picker_close_hook_body`] produced
/// it. The player command is appended only when a `pane-bell` target is in
/// this merge.
fn reserved_bodies(
    socket_path: &str,
    targets: &[HookTarget],
    binary: &Path,
) -> Result<Vec<(String, String)>, Error> {
    let mut bodies = Vec::new();
    for (name, body) in bell::state_hooks() {
        bodies.push((hook_base(name), body));
    }
    for (name, body) in focus::focus_hooks() {
        let hook = hook_base(name);
        if let Some((_, existing)) = bodies.iter_mut().find(|(name, _)| name == &hook) {
            existing.push_str(" ; ");
            existing.push_str(&body);
        } else {
            bodies.push((hook, body));
        }
    }
    if targets.iter().any(|target| target.hook == "pane-bell") {
        let pid = tmux::read_server_pid(socket_path)?;
        let command = sound_shell_command(binary, socket_path, &pid)?;
        let (_, body) = bodies
            .iter_mut()
            .find(|(name, _)| name == "pane-bell")
            .expect("pane-bell body");
        body.push_str("; run-shell -b ");
        body.push_str(&tmux::tmux_quote(&command));
    }
    Ok(bodies)
}

fn hook_base(name: &str) -> String {
    name.split_once('[')
        .map(|(base, _)| base)
        .unwrap_or(name)
        .to_string()
}

/// Shell command run after the bell mark.
///
/// `#` in the plugin binary, socket, and PID is doubled so one format pass
/// leaves those characters literal. `#{hook_pane}` is appended after that
/// doubling and expands to the pane that rang.
fn sound_shell_command(
    binary: &Path,
    socket_path: &str,
    server_pid: &str,
) -> Result<String, Error> {
    let binary = binary
        .to_str()
        .ok_or_else(|| Error::Failed("plugin binary path is not valid UTF-8".to_string()))?;
    let mut command = format!(
        "{} sound --socket {} --server-pid {}",
        tmux::shell_quote(binary),
        tmux::shell_quote(socket_path),
        server_pid,
    );
    command = command.replace('#', "##");
    command.push_str(" --pane '#{hook_pane}' >/dev/null 2>&1; :");
    Ok(command)
}

/// Plugin `bin/tmux-goto`.
///
/// An executed copy whose parent directory is `bin` uses that path, so a
/// plugin checkout is independent of the process working directory. A cargo
/// test or `target/debug/tmux-goto` falls back to this crate's `bin/tmux-goto`.
fn plugin_binary() -> PathBuf {
    if let Ok(exe) = std::env::current_exe() {
        if is_plugin_binary(&exe) {
            return exe;
        }
    }
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("bin")
        .join("tmux-goto")
}

fn is_plugin_binary(path: &Path) -> bool {
    path.file_name().and_then(|name| name.to_str()) == Some("tmux-goto")
        && path
            .parent()
            .and_then(|parent| parent.file_name())
            .and_then(|name| name.to_str())
            == Some("bin")
}

fn filter_hooks<'a>(group: &[&'a str], names: &[&str]) -> Vec<&'a str> {
    group
        .iter()
        .copied()
        .filter(|hook| names.iter().any(|name| name == hook))
        .collect()
}

fn require_hook_table(socket_path: &str, show_args: &[&str], hook: &str) -> Result<(), Error> {
    let args: Vec<String> = show_args.iter().map(|arg| (*arg).to_string()).collect();
    let _exists = hook_array_visible(socket_path, &args, hook, true)?;
    Ok(())
}

fn explicit_array(socket_path: &str, show_args: &[&str], hook: &str) -> Result<bool, Error> {
    let args: Vec<String> = show_args.iter().map(|arg| (*arg).to_string()).collect();
    hook_array_visible(socket_path, &args, hook, false)
}

fn hook_array_visible(
    socket_path: &str,
    show_args: &[String],
    hook: &str,
    required: bool,
) -> Result<bool, Error> {
    let mut args = show_args.to_vec();
    args.push("-F".to_string());
    args.push("#{option_name}".to_string());
    args.push(hook.to_string());
    let result = tmux::run(socket_path, args)?;
    if !result.success() {
        if required {
            return Err(Error::Failed(detail_or(
                &result.stderr,
                &format!("cannot read {hook}"),
            )));
        }
        return Ok(false);
    }
    Ok(!result.stdout.is_empty())
}

fn listed_ids(socket_path: &str, args: &[&str], sigil: char) -> Result<Vec<String>, Error> {
    let result = tmux::run(socket_path, args.iter().copied())?;
    if !result.success() {
        return Ok(Vec::new());
    }
    let mut found = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for line in result.stdout.lines() {
        let Some(rest) = line.strip_prefix(sigil) else {
            continue;
        };
        if rest.is_empty()
            || !rest.bytes().all(|byte| byte.is_ascii_digit())
            || !seen.insert(line.to_string())
        {
            continue;
        }
        found.push(line.to_string());
    }
    Ok(found)
}

fn array_exists_format(target: &HookTarget) -> Result<String, Error> {
    let hook = &target.hook;
    let id = &target.target;
    let text = match target.scope {
        HookScope::Window => {
            let mut text = String::from("#{S:#{W:#{?#{==:#{window_id},");
            text.push_str(id);
            text.push_str("},#{O/w:#{?#{==:#{option_name},");
            text.push_str(hook);
            text.push_str("},1,}},}}}");
            text
        }
        HookScope::Pane => {
            let mut text = String::from("#{S:#{W:#{P:#{?#{==:#{pane_id},");
            text.push_str(id);
            text.push_str("},#{O/p:#{?#{==:#{option_name},");
            text.push_str(hook);
            text.push_str("},1,}},}}}}");
            text
        }
        HookScope::Session => {
            let mut text = String::from("#{S:#{?#{==:#{session_id},");
            text.push_str(id);
            text.push_str("},#{O/s:#{?#{==:#{option_name},");
            text.push_str(hook);
            text.push_str("},1,}},}}");
            text
        }
        HookScope::Global => {
            return Err(Error::Failed(format!("cannot guard global hook {hook}")));
        }
    };
    Ok(text)
}

fn set_hook_command(target: &HookTarget, body: &str) -> Result<String, Error> {
    let name = tmux::tmux_quote(&format!("{}[tmux-goto]", target.hook));
    let quoted = tmux::tmux_quote(body);
    let command = match target.scope {
        HookScope::Window => format!("set-hook -w -t {} {name} {quoted}", target.target),
        HookScope::Pane => format!("set-hook -p -t {} {name} {quoted}", target.target),
        HookScope::Session => format!("set-hook -t {} {name} {quoted}", target.target),
        HookScope::Global => {
            return Err(Error::Failed(format!(
                "cannot set global hook {}",
                target.hook
            )));
        }
    };
    Ok(command)
}

fn unset_hook_command(target: &HookTarget) -> Result<String, Error> {
    let name = tmux::tmux_quote(&format!("{}[tmux-goto]", target.hook));
    let command = match target.scope {
        HookScope::Global => format!("set-hook -gu {name}"),
        HookScope::Window => format!("set-hook -uw -t {} {name}", target.target),
        HookScope::Pane => format!("set-hook -up -t {} {name}", target.target),
        HookScope::Session => format!("set-hook -u -t {} {name}", target.target),
    };
    Ok(command)
}

fn tmux_ok(socket_path: &str, args: Vec<String>, message: &str) -> Result<(), Error> {
    let result = tmux::run(socket_path, args)?;
    if !result.success() {
        return Err(Error::Failed(detail_or(&result.stderr, message)));
    }
    Ok(())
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
    use super::{
        collect_hook_targets, ensure_picker_close_hook, install_hooks, install_hooks_with_binary,
        merge_hook_targets, remove_hooks, success_message, HookAction, HookScope,
    };
    use crate::bell::{
        self, picker_close_hook_body, read_pending_bells, CLOSE_OPTION, CLOSING_OPTION,
        VISITS_OPTION,
    };
    use crate::focus::{self, FOCUS_PREFIX};
    use crate::tmux::harness::{self, Server};
    use crate::tmux::{self, guard_worker_server};
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use std::path::Path;

    const GLOBAL_WINDOW_HOOKS: [&str; 3] = ["pane-bell", "pane-exited", "window-pane-changed"];
    const GLOBAL_SESSION_HOOKS: [&str; 7] = [
        "session-window-changed",
        "client-session-changed",
        "client-attached",
        "after-set-hook",
        "client-focus-in",
        "client-focus-out",
        "client-detached",
    ];

    #[test]
    fn success_lines_are_produced_by_one_function() {
        assert_eq!(
            success_message(HookAction::Install),
            "Goto hooks installed on this server."
        );
        assert_eq!(
            success_message(HookAction::Remove),
            "Goto hooks removed on this server."
        );
    }

    #[test]
    fn local_hooks_survive_registration_and_explicit_removal() {
        let server = Server::new();
        let socket = server.socket();
        let window_id = server.display("alpha:0", "#{window_id}");
        let session_id = server.display("alpha:", "#{session_id}");
        let pane_id = server.display("alpha:0", "#{pane_id}");
        server.must(&[
            "set-hook",
            "-g",
            "pane-bell[aaa-user]",
            "display-message global-user",
        ]);
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "pane-bell[aaa-user]",
            "display-message kept",
        ]);
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "pane-bell[zzz-user]",
            "display-message later",
        ]);
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "window-pane-changed",
            "",
        ]);
        server.must(&["set-hook", "-p", "-t", &pane_id, "pane-exited", ""]);
        server.must(&[
            "set-hook",
            "-t",
            &session_id,
            "client-attached[aaa-user]",
            "display-message session-user",
        ]);
        server.must(&["new-window", "-d", "-t", "alpha:", "--", "sleep", "300"]);
        let inherited = server.display("alpha:1", "#{window_id}");
        let before = show(
            &server,
            &["show-hooks", "-w", "-t", &window_id, "pane-bell"],
        );
        server.must(&[
            "bind-key",
            "-T",
            "prefix",
            "g",
            "display-message",
            "kept-key",
        ]);
        server.must(&["set-option", "-s", "@user-kept", "kept"]);
        server.must(&[
            "set-option",
            "-s",
            &format!("{FOCUS_PREFIX}/dev/ttys001"),
            "1:2:in",
        ]);
        server.must(&["set-option", "-s", "@goto-bell-%999", "1"]);
        let keys = show(&server, &["list-keys", "-T", "prefix"]);

        let targets = collect_hook_targets(socket).unwrap();
        assert!(targets.iter().any(|target| {
            target.scope == HookScope::Global
                && target.hook == "pane-bell"
                && target.target.is_empty()
        }));
        assert!(targets
            .iter()
            .any(|target| target.target == window_id && target.hook == "pane-bell"));
        assert!(targets
            .iter()
            .any(|target| target.target == window_id && target.hook == "window-pane-changed"));
        assert!(targets
            .iter()
            .any(|target| target.target == pane_id && target.hook == "pane-exited"));
        assert!(targets
            .iter()
            .any(|target| target.target == session_id && target.hook == "client-attached"));
        assert!(!targets.iter().any(|target| target.target == inherited));

        install_hooks(socket).unwrap();
        install_hooks(socket).unwrap();
        assert_installed_once(&server);
        let merged = show(
            &server,
            &["show-hooks", "-w", "-t", &window_id, "pane-bell"],
        );
        assert_eq!(merged.matches("[tmux-goto]").count(), 1, "{merged}");
        assert_eq!(merged.matches("[aaa-user]").count(), 1, "{merged}");
        assert_eq!(merged.matches("[zzz-user]").count(), 1, "{merged}");
        assert!(merged.find("[aaa-user]").unwrap() < merged.find("[tmux-goto]").unwrap());
        assert!(merged.find("[tmux-goto]").unwrap() < merged.find("[zzz-user]").unwrap());
        for line in before.lines() {
            if line.contains("[tmux-goto]") {
                continue;
            }
            assert!(merged.contains(line), "{line} missing from {merged}");
        }
        assert!(show(
            &server,
            &["show-hooks", "-w", "-t", &window_id, "window-pane-changed"]
        )
        .contains("[tmux-goto]"));
        assert!(show(
            &server,
            &["show-hooks", "-p", "-t", &pane_id, "pane-exited"]
        )
        .contains("[tmux-goto]"));
        assert!(show(
            &server,
            &["show-hooks", "-t", &session_id, "client-attached"]
        )
        .contains("[tmux-goto]"));
        assert_eq!(
            show(
                &server,
                &["show-options", "-Hw", "-t", &inherited, "pane-bell"]
            ),
            ""
        );
        assert!(show(&server, &["show-hooks", "-gw", "pane-bell"]).contains("[aaa-user]"));
        assert_eq!(option(&server, VISITS_OPTION).trim(), "1");
        assert_eq!(option(&server, CLOSE_OPTION).trim(), "1");
        assert_eq!(option(&server, "@user-kept").trim(), "kept");
        assert_eq!(option(&server, "@goto-bell-%999").trim(), "1");
        assert_eq!(show(&server, &["list-keys", "-T", "prefix"]), keys);
        assert_plugin_binary(&server);

        let visit = bell::pane_visit_hook_body();
        let focus_clear = focus::focus_hooks()
            .into_iter()
            .find(|(name, _)| *name == "client-attached[tmux-goto]")
            .map(|(_, body)| body)
            .unwrap();
        let combined = format!("{visit} ; {focus_clear}");
        server.must(&["set-hook", "-g", "client-attached[reference]", &combined]);
        let attached = show(&server, &["show-hooks", "-g", "client-attached"]);
        assert_eq!(
            command_for(&attached, "[tmux-goto]"),
            command_for(&attached, "[reference]"),
            "{attached}"
        );
        server.must(&["set-hook", "-gu", "client-attached[reference]"]);
        let focus_in = reserved_body(&show(&server, &["show-hooks", "-g", "client-focus-in"]));
        assert!(!focus_in.contains("@goto-bell-"), "{focus_in}");
        assert!(focus_in.contains(FOCUS_PREFIX), "{focus_in}");
        assert_close_hook_unchanged(&server);

        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &inherited,
            "pane-bell[aaa-user]",
            "display-message created",
        ]);
        install_hooks(socket).unwrap();
        let created = show(
            &server,
            &["show-hooks", "-w", "-t", &inherited, "pane-bell"],
        );
        assert!(created.contains("[aaa-user]"), "{created}");
        assert_eq!(created.matches("[tmux-goto]").count(), 1, "{created}");
        assert_eq!(
            show(
                &server,
                &["show-hooks", "-w", "-t", &window_id, "pane-bell"]
            ),
            merged
        );

        server.must(&["set-hook", "-uw", "-t", &inherited, "pane-bell"]);
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &inherited,
            "pane-bell[new-user]",
            "display-message replaced",
        ]);
        install_hooks(socket).unwrap();
        let replaced = show(
            &server,
            &["show-hooks", "-w", "-t", &inherited, "pane-bell"],
        );
        assert!(replaced.contains("[new-user]"), "{replaced}");
        assert!(!replaced.contains("[aaa-user]"), "{replaced}");
        assert_eq!(replaced.matches("[tmux-goto]").count(), 1, "{replaced}");

        server.must(&["set-hook", "-uw", "-t", &inherited, "pane-bell"]);
        install_hooks(socket).unwrap();
        assert_eq!(
            show(
                &server,
                &["show-options", "-Hw", "-t", &inherited, "pane-bell"]
            ),
            ""
        );
        assert_eq!(
            show(&server, &["show-hooks", "-gw", "pane-bell"])
                .matches("[tmux-goto]")
                .count(),
            1
        );

        for _ in 0..2 {
            remove_hooks(socket).unwrap();
            assert_hooks_absent(&server);
            let local = show(
                &server,
                &["show-hooks", "-w", "-t", &window_id, "pane-bell"],
            );
            assert!(local.contains("kept"), "{local}");
            assert!(local.contains("later"), "{local}");
            assert!(!local.contains("[tmux-goto]"), "{local}");
            assert_eq!(
                show(
                    &server,
                    &["show-options", "-Hp", "-t", &pane_id, "pane-exited"]
                ),
                "pane-exited\n"
            );
            assert!(show(
                &server,
                &["show-hooks", "-t", &session_id, "client-attached"]
            )
            .contains("session-user"));
            assert_eq!(show(&server, &["list-keys", "-T", "prefix"]), keys);
            assert_eq!(option(&server, "@user-kept").trim(), "kept");
            assert_eq!(option(&server, "@goto-bell-%999").trim(), "1");
            assert_eq!(option(&server, VISITS_OPTION).trim(), "");
            assert_eq!(option(&server, CLOSE_OPTION).trim(), "");
            assert_eq!(option(&server, CLOSING_OPTION).trim(), "");
            assert_eq!(
                option(&server, &format!("{FOCUS_PREFIX}/dev/ttys001")).trim(),
                ""
            );
            install_hooks(socket).unwrap();
            assert_installed_once(&server);
        }
    }

    #[test]
    fn stale_merge_skips_a_removed_array_and_scope() {
        let server = Server::new();
        let socket = server.socket();
        install_hooks(socket).unwrap();
        let window_id = server.display("alpha:0", "#{window_id}");
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "pane-bell[aaa-user]",
            "display-message kept",
        ]);
        server.must(&["new-window", "-d", "-t", "alpha:", "--", "sleep", "300"]);
        let other = server.display("alpha:1", "#{window_id}");
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &other,
            "pane-exited[aaa-user]",
            "display-message other",
        ]);
        let targets = collect_hook_targets(socket).unwrap();
        assert!(targets
            .iter()
            .any(|target| target.target == window_id && target.hook == "pane-bell"));
        assert!(targets
            .iter()
            .any(|target| target.target == other && target.hook == "pane-exited"));
        server.must(&["set-hook", "-uw", "-t", &window_id, "pane-bell"]);
        server.must(&["kill-window", "-t", &other]);
        merge_hook_targets(socket, &targets).unwrap();
        assert_eq!(
            show(
                &server,
                &["show-options", "-Hw", "-t", &window_id, "pane-bell"]
            ),
            ""
        );
        assert!(!show(&server, &["list-windows", "-a", "-F", "#{window_id}"]).contains(&other));
        assert_installed_once(&server);
        assert!(!show(&server, &["show-options", "-s"]).contains(&other));
    }

    #[test]
    fn linked_window_runs_mark_and_ack_once() {
        let server = Server::new();
        let socket = server.socket();
        let log = server.root().join("hook-log.txt");
        let log_quoted = tmux::shell_quote(log.to_str().expect("log path"));
        let window_id = server.display("alpha:0", "#{window_id}");
        server.must(&["respawn-pane", "-k", "-t", &window_id, "--", "sh"]);
        let caller = server.display(&window_id, "#{pane_id}");
        let other = one_line(
            &server
                .must(&[
                    "split-window",
                    "-d",
                    "-t",
                    &caller,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sh",
                ])
                .stdout,
        );
        let user = format!(
            "run-shell {}",
            tmux::shell_quote(&format!("printf '%s\\n' user >> {log_quoted}"))
        );
        let ack = format!(
            "run-shell {}",
            tmux::shell_quote(&format!("printf '%s\\n' ack >> {log_quoted}"))
        );
        let shadow = format!(
            "run-shell {}",
            tmux::shell_quote(&format!("printf '%s\\n' global >> {log_quoted}"))
        );
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "pane-bell[aaa-user]",
            &user,
        ]);
        server.must(&[
            "set-hook",
            "-w",
            "-t",
            &window_id,
            "window-pane-changed[aaa-user]",
            &ack,
        ]);
        server.must(&["set-hook", "-g", "pane-bell[zzz-shadow]", &shadow]);
        server.must(&["new-session", "-d", "-s", "beta", "--", "sleep", "300"]);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:1"]);
        let listed = show(&server, &["list-windows", "-a", "-F", "#{window_id}"]);
        assert!(listed.lines().filter(|line| *line == window_id).count() >= 2);
        let targets = collect_hook_targets(socket).unwrap();
        assert_eq!(
            targets
                .iter()
                .filter(|target| target.target == window_id && target.hook == "pane-bell")
                .count(),
            1
        );

        install_hooks(socket).unwrap();
        assert_eq!(
            show(
                &server,
                &["show-hooks", "-w", "-t", &window_id, "pane-bell"]
            )
            .matches("[tmux-goto]")
            .count(),
            1
        );
        wait_for_shell(&server, &other);
        server.must(&["send-keys", "-t", &other, "printf '\\a'", "Enter"]);
        harness::wait_until(
            || {},
            || log.is_file() && read_pending_bells(socket).unwrap().contains(&other),
            || {
                format!(
                    "log={:?}\n{}",
                    fs::read_to_string(&log).ok(),
                    show(&server, &["show-options", "-s"])
                )
            },
        );
        assert_eq!(
            fs::read_to_string(&log)
                .unwrap()
                .lines()
                .collect::<Vec<_>>(),
            ["user"]
        );

        let mut client = server.pty(&["attach", "-t", "alpha"]);
        client.wait_for_client(&server);
        server.must(&["select-pane", "-t", &other]);
        harness::wait_until(
            || client.drain(),
            || {
                !read_pending_bells(socket).unwrap().contains(&other)
                    && fs::read_to_string(&log)
                        .unwrap_or_default()
                        .lines()
                        .filter(|line| *line == "ack")
                        .count()
                        >= 1
            },
            || {
                format!(
                    "log={:?}\n{}",
                    fs::read_to_string(&log).ok(),
                    show(&server, &["show-options", "-s"])
                )
            },
        );
        let text = fs::read_to_string(&log).unwrap();
        assert_eq!(
            text.lines().filter(|line| *line == "ack").count(),
            1,
            "{text}"
        );
        assert!(!text.contains("global"), "{text}");
        assert!(!read_pending_bells(socket).unwrap().contains(&caller));
    }

    #[test]
    fn different_server_pid_does_not_mutate() {
        let server = Server::new();
        let socket = server.socket().to_string();
        install_hooks(&socket).unwrap();
        let options = show(&server, &["show-options", "-s"]);
        let hook = show(&server, &["show-hooks", "-gw", "pane-bell"]);
        {
            let _guard = guard_worker_server(&socket, "0");
            let err = remove_hooks(&socket).unwrap_err();
            assert!(!err.to_string().is_empty());
        }
        assert_eq!(show(&server, &["show-options", "-s"]), options);
        assert_eq!(show(&server, &["show-hooks", "-gw", "pane-bell"]), hook);

        remove_hooks(&socket).unwrap();
        let cleared = show(&server, &["show-hooks", "-gw", "pane-bell"]);
        {
            let _guard = guard_worker_server(&socket, "0");
            assert!(install_hooks(&socket).is_err());
        }
        assert_eq!(show(&server, &["show-hooks", "-gw", "pane-bell"]), cleared);
        assert_eq!(option(&server, VISITS_OPTION).trim(), "");
        assert_eq!(option(&server, CLOSE_OPTION).trim(), "");
        assert_eq!(tmux::read_server_pid(&socket).unwrap(), server.server_pid());
    }

    #[test]
    fn pane_bell_keeps_a_literal_hash_and_expands_hook_pane() {
        let server = Server::new();
        let socket = server.socket();
        let plugin = server.root().join("plugin ' \"$HOME #{literal}");
        let binary = plugin.join("bin").join("tmux-goto");
        fs::create_dir_all(binary.parent().unwrap()).unwrap();
        let log = server.root().join("sound-args.txt");
        let script = format!(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > {}\n",
            tmux::shell_quote(log.to_str().expect("log path"))
        );
        fs::write(&binary, script).unwrap();
        fs::set_permissions(&binary, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(binary.to_str().unwrap().contains('#'));
        assert!(binary.to_str().unwrap().contains('\''));
        assert!(binary.to_str().unwrap().contains('"'));
        assert!(binary.to_str().unwrap().contains(' '));

        install_hooks_with_binary(socket, &binary).unwrap();
        assert!(!log.exists(), "install must not execute the player");
        let shown = show(&server, &["show-hooks", "-gw", "pane-bell"]);
        let body = reserved_body(&shown);
        let mark = body
            .find("set-option -s \"@goto-bell-#{hook_pane}\" 1")
            .expect(&body);
        let player = body.find("run-shell -b").expect(&body);
        assert!(mark < player, "{body}");
        assert!(
            body.contains("--pane '#{hook_pane}' >/dev/null 2>&1; :"),
            "{body}"
        );
        assert!(body.contains("##{literal}"), "{body}");
        assert!(!body.contains("##{hook_pane}"), "{body}");
        assert!(!body.contains("tmux-goto.py"), "{body}");
        assert!(!body.contains("target/debug/tmux-goto"), "{body}");
        assert_close_hook_unchanged(&server);

        server.must(&["respawn-pane", "-k", "-t", "alpha:0", "--", "sh"]);
        let pane = server.display("alpha:0", "#{pane_id}");
        wait_for_shell(&server, &pane);
        server.must(&["send-keys", "-t", &pane, "printf '\\a'", "Enter"]);
        harness::wait_until(
            || {},
            || log.is_file(),
            || format!("{body}\n{}", show(&server, &["show-options", "-s"])),
        );
        let args: Vec<String> = fs::read_to_string(&log)
            .unwrap()
            .lines()
            .map(str::to_string)
            .collect();
        assert_eq!(
            args,
            vec![
                "sound".to_string(),
                "--socket".to_string(),
                socket.to_string(),
                "--server-pid".to_string(),
                server.server_pid(),
                "--pane".to_string(),
                pane,
            ],
            "registered command was not one shell word\n{body}"
        );
    }

    #[test]
    fn ensure_picker_close_hook_leaves_visits_and_bell_alone() {
        let server = Server::new();
        let socket = server.socket();
        ensure_picker_close_hook(socket).unwrap();
        assert_eq!(option(&server, CLOSE_OPTION).trim(), "1");
        assert_eq!(option(&server, VISITS_OPTION).trim(), "");
        assert_eq!(
            show(&server, &["show-hooks", "-gw", "pane-bell"])
                .matches("[tmux-goto]")
                .count(),
            0
        );
        assert!(show(&server, &["show-hooks", "-g", "after-set-hook"]).contains("[tmux-goto]"));
        assert_close_hook_unchanged(&server);
        for name in [bell::BEGIN_HOOK_NAME, bell::END_HOOK_NAME] {
            assert!(
                show(&server, &["show-hooks", "-g", name]).contains(name),
                "{name}"
            );
        }
        let bell = reserved_body(&show(&server, &["show-hooks", "-gw", "pane-bell"]));
        assert!(!bell.contains("run-shell"), "{bell}");
    }

    fn assert_close_hook_unchanged(server: &Server) {
        let expected = picker_close_hook_body();
        server.must(&["set-hook", "-g", "after-set-hook[reference]", &expected]);
        let shown = show(server, &["show-hooks", "-g", "after-set-hook"]);
        let stored = command_for(&shown, "[tmux-goto]");
        let reference = command_for(&shown, "[reference]");
        assert_eq!(
            stored, reference,
            "close hook body changed at registration\n{shown}"
        );
        assert!(stored.contains("#{hook_argument_0}"), "{stored}");
        assert!(stored.contains("#{hook_flag_R}"), "{stored}");
        assert!(stored.contains("#{hook_flag_t}"), "{stored}");
        assert!(stored.contains("run-shell -C"), "{stored}");
        assert!(!stored.contains("##{hook_argument_0}"), "{stored}");
        assert!(!stored.contains("##{hook_flag_t}"), "{stored}");
        assert!(!stored.contains("run-shell -b"), "{stored}");
        server.must(&["set-hook", "-gu", "after-set-hook[reference]"]);
    }

    fn assert_plugin_binary(server: &Server) {
        let body = reserved_body(&show(server, &["show-hooks", "-gw", "pane-bell"]));
        let binary = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("bin")
            .join("tmux-goto");
        let quoted = tmux::shell_quote(binary.to_str().expect("plugin binary"));
        assert!(
            body.contains(&quoted.replace('#', "##")),
            "expected {quoted} in {body}"
        );
        assert!(body.contains("run-shell -b"), "{body}");
        assert!(!body.contains("tmux-goto.py"), "{body}");
        assert!(!body.contains("target/debug/tmux-goto"), "{body}");
    }

    fn assert_installed_once(server: &Server) {
        for hook in GLOBAL_WINDOW_HOOKS {
            let text = show(server, &["show-hooks", "-gw", hook]);
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
        for hook in GLOBAL_SESSION_HOOKS {
            let text = show(server, &["show-hooks", "-g", hook]);
            assert_eq!(text.matches("[tmux-goto]").count(), 1, "{hook}\n{text}");
        }
    }

    fn assert_hooks_absent(server: &Server) {
        for hook in GLOBAL_WINDOW_HOOKS {
            let text = show(server, &["show-hooks", "-gw", hook]);
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
        for hook in GLOBAL_SESSION_HOOKS {
            let text = show(server, &["show-hooks", "-g", hook]);
            assert!(!text.contains("[tmux-goto]"), "{hook}\n{text}");
        }
    }

    fn reserved_body(text: &str) -> String {
        command_for(text, "[tmux-goto]")
    }

    fn command_for(text: &str, key: &str) -> String {
        let marker = format!("{key} ");
        text.lines()
            .find(|line| line.contains(&marker))
            .map(|line| {
                let start = line.find(&marker).expect("marker") + marker.len();
                line[start..].to_string()
            })
            .unwrap_or_default()
    }

    fn show(server: &Server, args: &[&str]) -> String {
        server.must(args).stdout
    }

    fn option(server: &Server, name: &str) -> String {
        server.tmux(&["show-options", "-sqv", name]).stdout
    }

    fn one_line(text: &str) -> String {
        text.trim_end_matches(['\r', '\n']).to_string()
    }

    fn wait_for_shell(server: &Server, pane: &str) {
        let pane = pane.to_string();
        harness::wait_until(
            || {},
            || {
                let command = server.display(&pane, "#{pane_current_command}");
                !command.is_empty() && command != "sleep"
            },
            || server.display(&pane, "#{pane_current_command}"),
        );
    }
}
