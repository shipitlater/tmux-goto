//! Pane bell state stored in tmux server options.
//!
//! Unacknowledged bells are `@goto-bell-<pane id>` set to `1`. Ack and pane
//! exit unset that option. Nothing here copies the state into a pane option,
//! a window option, or a file.
//!
//! Visit hooks run inside tmux. They ack only the pane an attached client is
//! actually showing, and the close range skips the temporary activation that
//! picker removal creates.

use std::collections::HashSet;

use crate::focus;
use crate::tmux::{self, Error};

pub const BELL_PREFIX: &str = "@goto-bell-";
pub const CLOSE_REQUEST: &str = "tmux-goto-picker-close";
pub const CLOSE_HOOK_NAME: &str = "after-set-hook[tmux-goto]";
pub const BEGIN_HOOK_NAME: &str = "@goto-runtime-close-begin";
pub const END_HOOK_NAME: &str = "@goto-runtime-close-end";
pub const VISITS_OPTION: &str = "@goto-runtime-visits";
pub const CLOSE_OPTION: &str = "@goto-runtime-close";
pub const CLOSING_OPTION: &str = "@goto-runtime-closing";

pub const MARK_HOOK_NAME: &str = "pane-bell[tmux-goto]";
pub const MARK_HOOK_BODY: &str = "set-option -s \"@goto-bell-#{hook_pane}\" 1";

pub const EXIT_HOOK_NAME: &str = "pane-exited[tmux-goto]";
pub const EXIT_HOOK_BODY: &str = "set-option -u -s \"@goto-bell-#{hook_pane}\"";

const PANE_VISIT_HOOKS: [&str; 3] = [
    "window-pane-changed[tmux-goto]",
    "client-session-changed[tmux-goto]",
    "client-attached[tmux-goto]",
];
const WINDOW_VISIT_HOOK: &str = "session-window-changed[tmux-goto]";
const PICKER_PANE: &str = "%PICKER%";

/// Ack a displayed pane visit outside the picker close event range.
///
/// `pane_active` is read when the hook runs. A later command in the same
/// tmux list has already left an intermediate pane, so that hook does not
/// ack it.
pub fn pane_visit_hook_body() -> String {
    let when = and_format([
        option_value_format(VISITS_OPTION, "1"),
        not_closing(),
        "#{!=:#{pane_modal_flag},1}".to_string(),
        "#{>:#{window_active_clients},0}".to_string(),
        "#{>:#{session_attached},0}".to_string(),
        "#{pane_active}".to_string(),
    ]);
    let ack = "set-option -u -s \"@goto-bell-#{hook_pane}\"";
    format!("if-shell -F '{when}' '{ack}'")
}

/// Ack the active pane of a window change that is still on screen.
pub fn window_visit_hook_body() -> String {
    let when = and_format([
        option_value_format(VISITS_OPTION, "1"),
        not_closing(),
        "#{!=:#{pane_modal_flag},1}".to_string(),
        "#{>:#{window_active_clients},0}".to_string(),
        "#{>:#{session_attached},0}".to_string(),
        "#{==:#{hook_window},#{window_id}}".to_string(),
        "#{!=:#{pane_id},}".to_string(),
    ]);
    let ack = "set-option -u -s \"@goto-bell-#{pane_id}\"";
    format!("if-shell -F '{when}' '{ack}'")
}

/// Hook name and body pairs. The installer registers these once, not here.
pub fn state_hooks() -> Vec<(&'static str, String)> {
    let pane_body = pane_visit_hook_body();
    let mut hooks = vec![
        (MARK_HOOK_NAME, MARK_HOOK_BODY.to_string()),
        (EXIT_HOOK_NAME, EXIT_HOOK_BODY.to_string()),
    ];
    for name in PANE_VISIT_HOOKS {
        hooks.push((name, pane_body.clone()));
    }
    hooks.push((WINDOW_VISIT_HOOK, window_visit_hook_body()));
    hooks.push((CLOSE_HOOK_NAME, picker_close_hook_body()));
    hooks
}

/// Return `@goto-bell-%<digits>` pane ids in numeric order.
///
/// These ids are deletion candidates, not permission to delete. The option
/// value is ignored. `@goto-bell-sound` and runtime options are not pane state.
pub fn bell_pane_ids(show_options_text: &str) -> Vec<String> {
    let mut found = Vec::new();
    let mut seen = HashSet::new();
    for raw in show_options_text.lines() {
        let Ok(parts) = tmux::split_words(raw) else {
            continue;
        };
        let Some(name) = parts.first() else {
            continue;
        };
        let Some(pane_id) = bell_pane_from_name(name) else {
            continue;
        };
        if seen.insert(pane_id.to_string()) {
            found.push(pane_id.to_string());
        }
    }
    found.sort_by_key(|pane_id| pane_id[1..].parse::<u64>().unwrap_or(0));
    found
}

/// Tmux argv that drops bell state only when the pane id is gone.
///
/// Every candidate is one `if-shell -F` in the same command list. The format
/// test and the unset are that command's then/else pair. Nothing is inserted
/// between them. An id that is not `%<digits>` is rejected so it cannot be
/// interpolated into the format.
pub fn orphan_cleanup_argv<'a>(
    pane_ids: impl IntoIterator<Item = &'a str>,
) -> Result<Vec<String>, Error> {
    let mut commands = Vec::new();
    for pane_id in pane_ids {
        if !is_pane_id(pane_id) {
            return Err(Error::Failed(format!("invalid pane id: {pane_id}")));
        }
        if !commands.is_empty() {
            commands.push(";".to_string());
        }
        commands.extend([
            "if-shell".to_string(),
            "-F".to_string(),
            exists_format(pane_id),
            String::new(),
            format!("set-option -suq {BELL_PREFIX}{pane_id}"),
        ]);
    }
    Ok(commands)
}

/// Unset bell options for the given candidates that no longer exist.
///
/// With `pane_ids` omitted, candidates are read once from `show-options -s`
/// and then deleted. A caller that passes ids keeps that list: panes created
/// after the read are not added. A living pane keeps its option because the
/// format test runs in tmux at delete time.
pub fn cleanup_orphan_bells(socket_path: &str, pane_ids: Option<&[&str]>) -> Result<(), Error> {
    let ids = match pane_ids {
        Some(ids) => ids.iter().map(|id| (*id).to_string()).collect(),
        None => {
            let result = tmux::run(socket_path, ["show-options", "-s"])?;
            if !result.success() {
                return Err(Error::Failed(detail_or(
                    &result.stderr,
                    "cannot read bell options",
                )));
            }
            bell_pane_ids(&result.stdout)
        }
    };
    let argv = orphan_cleanup_argv(ids.iter().map(String::as_str))?;
    if argv.is_empty() {
        return Ok(());
    }
    let result = tmux::run(socket_path, argv)?;
    if !result.success() {
        return Err(Error::Failed(detail_or(
            &result.stderr,
            "cannot clean orphan bells",
        )));
    }
    Ok(())
}

/// Return pane ids whose server option value is `1`.
pub fn parse_pending_bells(show_options_text: &str) -> HashSet<String> {
    let mut pending = HashSet::new();
    for raw in show_options_text.lines() {
        let Ok(parts) = tmux::split_words(raw) else {
            continue;
        };
        if parts.len() < 2 {
            continue;
        }
        if let Some(pane_id) = bell_pane_from_name(&parts[0]) {
            if parts[1] == "1" {
                pending.insert(pane_id.to_string());
            }
        }
    }
    pending
}

/// Read every unacknowledged pane id with one `show-options -s`.
pub fn read_pending_bells(socket_path: &str) -> Result<HashSet<String>, Error> {
    let result = tmux::run(socket_path, ["show-options", "-s"])?;
    if !result.success() {
        return Err(Error::Failed(format!(
            "tmux show-options failed (code {}): {}",
            result.code(),
            result.stderr.trim()
        )));
    }
    Ok(parse_pending_bells(&result.stdout))
}

/// Close a picker from `after-set-hook` using the request's captured pane.
///
/// The outer `if-shell` expands hook formats when the hook runs. `#` inside
/// the `run-shell -C` command is doubled first, then the placeholder pane id
/// becomes `#{hook_flag_t}`, so the outer pass substitutes that id and the
/// inner pass still sees the other formats. The inner command therefore
/// targets the captured id rather than whatever pane is current later.
pub fn picker_close_hook_body() -> String {
    let remove = format!("kill-pane -t {PICKER_PANE}");
    let begin = format!("set-hook -E -t {PICKER_PANE} {BEGIN_HOOK_NAME}");
    let end = format!("set-hook -E {END_HOOK_NAME}");
    let close = format!("{begin} ; {remove} ; {end}");
    let installed = option_value_format(CLOSE_OPTION, "1");
    let exists = exists_format(PICKER_PANE);
    let condition = format!("#{{&&:{installed},{exists}}}");
    let args = ["if-shell", "-F", condition.as_str(), close.as_str(), ""];
    let native = args
        .iter()
        .copied()
        .map(tmux::tmux_quote)
        .collect::<Vec<_>>()
        .join(" ")
        .replace('#', "##")
        .replace(PICKER_PANE, "#{hook_flag_t}");
    let invoke = format!("run-shell -C {}", tmux::tmux_quote(&native));
    let when = format!(
        "#{{&&:#{{==:#{{hook_argument_0}},{CLOSE_REQUEST}}},#{{==:#{{hook_flag_R}},1}},#{{m/r:^%[0-9]+$,#{{hook_flag_t}}}},{installed}}}"
    );
    format!(
        "if-shell -F {} {}",
        tmux::tmux_quote(&when),
        tmux::tmux_quote(&invoke)
    )
}

/// Static BEGIN/END handlers for the picker close event range.
pub fn close_boundary_hooks() -> Vec<(&'static str, String)> {
    let visits = option_value_format(VISITS_OPTION, "1");
    let installed = option_value_format(CLOSE_OPTION, "1");
    let closing = option_value_format(CLOSING_OPTION, "#{option_value}");
    let begin_when = format!("#{{&&:{visits},{installed},#{{m/r:^%[0-9]+$,#{{hook_pane}}}}}}");
    let begin_command = format!("set-option -sF {CLOSING_OPTION} \"#{{hook_pane}}\"");
    let begin = format!(
        "if-shell -F {} {}",
        tmux::tmux_quote(&begin_when),
        tmux::tmux_quote(&begin_command)
    );
    let end_when = format!("#{{&&:{installed},#{{m/r:^%[0-9]+$,{closing}}}}}");
    let end_command = format!("set-option -suq {CLOSING_OPTION}");
    let end = format!(
        "if-shell -F {} {}",
        tmux::tmux_quote(&end_when),
        tmux::tmux_quote(&end_command)
    );
    vec![(BEGIN_HOOK_NAME, begin), (END_HOOK_NAME, end)]
}

/// Clear `@goto-bell-<id>` when `pane_id` is focused input.
///
/// Returns `Ok(true)` after the unset. The caller must not read audio
/// settings or open a playback lock. Returns `Ok(false)` when the pane is
/// not focused input, including when the focus query fails; the bell option
/// is left in place. An id that is not `%` plus digits is rejected and is
/// not interpolated.
#[must_use = "a focused pane must skip audio settings and the playback lock"]
pub fn clear_focused_pane_bell(socket_path: &str, pane_id: &str) -> Result<bool, Error> {
    if pane_id.is_empty() {
        return Ok(false);
    }
    if !is_pane_id(pane_id) {
        return Err(Error::Failed("invalid bell pane ID".to_string()));
    }
    if !focus::pane_has_focused_client(socket_path, pane_id) {
        return Ok(false);
    }
    let option = format!("{BELL_PREFIX}{pane_id}");
    tmux::run(socket_path, ["set-option", "-suq", option.as_str()])?;
    Ok(true)
}

fn option_value_format(option: &str, value: &str) -> String {
    format!("#{{O/v:#{{?#{{==:#{{option_name}},{option}}},{value},}}}}")
}

fn not_closing() -> String {
    format!(
        "#{{==:{},}}",
        option_value_format(CLOSING_OPTION, "#{option_value}")
    )
}

fn and_format<const N: usize>(parts: [String; N]) -> String {
    let mut out = String::from("#{&&:");
    for (index, part) in parts.iter().enumerate() {
        if index > 0 {
            out.push(',');
        }
        out.push_str(part);
    }
    out.push('}');
    out
}

fn exists_format(pane_id: &str) -> String {
    format!("#{{S:#{{W:#{{P:#{{?#{{==:#{{pane_id}},{pane_id}}},1,}}}}}}}}")
}

fn bell_pane_from_name(name: &str) -> Option<&str> {
    let pane_id = name.strip_prefix(BELL_PREFIX)?;
    if is_pane_id(pane_id) {
        Some(pane_id)
    } else {
        None
    }
}

fn is_pane_id(value: &str) -> bool {
    let Some(digits) = value.strip_prefix('%') else {
        return false;
    };
    !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit())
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
        bell_pane_ids, cleanup_orphan_bells, clear_focused_pane_bell, close_boundary_hooks,
        exists_format, option_value_format, orphan_cleanup_argv, pane_visit_hook_body,
        parse_pending_bells, picker_close_hook_body, read_pending_bells, state_hooks,
        window_visit_hook_body, BEGIN_HOOK_NAME, CLOSE_HOOK_NAME, CLOSE_OPTION, CLOSE_REQUEST,
        CLOSING_OPTION, END_HOOK_NAME, EXIT_HOOK_BODY, EXIT_HOOK_NAME, MARK_HOOK_BODY,
        MARK_HOOK_NAME, VISITS_OPTION,
    };
    use crate::config::load_playback_audio;
    use crate::focus::{self, FOCUS_PREFIX};
    use crate::tmux::harness::{self, PtyClient, Server};
    use std::collections::HashSet;
    use std::path::Path;

    const PANE_VISIT: &str = "if-shell -F '#{&&:#{O/v:#{?#{==:#{option_name},@goto-runtime-visits},1,}},#{==:#{O/v:#{?#{==:#{option_name},@goto-runtime-closing},#{option_value},}},},#{!=:#{pane_modal_flag},1},#{>:#{window_active_clients},0},#{>:#{session_attached},0},#{pane_active}}' 'set-option -u -s \"@goto-bell-#{hook_pane}\"'";
    const WINDOW_VISIT: &str = "if-shell -F '#{&&:#{O/v:#{?#{==:#{option_name},@goto-runtime-visits},1,}},#{==:#{O/v:#{?#{==:#{option_name},@goto-runtime-closing},#{option_value},}},},#{!=:#{pane_modal_flag},1},#{>:#{window_active_clients},0},#{>:#{session_attached},0},#{==:#{hook_window},#{window_id}},#{!=:#{pane_id},}}' 'set-option -u -s \"@goto-bell-#{pane_id}\"'";
    const BEGIN_BODY: &str = "if-shell -F \"#{&&:#{O/v:#{?#{==:#{option_name},@goto-runtime-visits},1,}},#{O/v:#{?#{==:#{option_name},@goto-runtime-close},1,}},#{m/r:^%[0-9]+\\$,#{hook_pane}}}\" \"set-option -sF @goto-runtime-closing \\\"#{hook_pane}\\\"\"";
    const END_BODY: &str = "if-shell -F \"#{&&:#{O/v:#{?#{==:#{option_name},@goto-runtime-close},1,}},#{m/r:^%[0-9]+\\$,#{O/v:#{?#{==:#{option_name},@goto-runtime-closing},#{option_value},}}}}\" \"set-option -suq @goto-runtime-closing\"";
    const CLOSE_BODY: &str = r###"if-shell -F "#{&&:#{==:#{hook_argument_0},tmux-goto-picker-close},#{==:#{hook_flag_R},1},#{m/r:^%[0-9]+\$,#{hook_flag_t}},#{O/v:#{?#{==:#{option_name},@goto-runtime-close},1,}}}" "run-shell -C \"\\\"if-shell\\\" \\\"-F\\\" \\\"##{&&:##{O/v:##{?##{==:##{option_name},@goto-runtime-close},1,}},##{S:##{W:##{P:##{?##{==:##{pane_id},#{hook_flag_t}},1,}}}}}\\\" \\\"set-hook -E -t #{hook_flag_t} @goto-runtime-close-begin ; kill-pane -t #{hook_flag_t} ; set-hook -E @goto-runtime-close-end\\\" \\\"\\\"\"""###;

    #[test]
    fn hook_bodies_are_tmux_commands_without_audio_or_delay() {
        assert_eq!(
            option_value_format("@goto-runtime-visits", "1"),
            "#{O/v:#{?#{==:#{option_name},@goto-runtime-visits},1,}}"
        );
        assert_eq!(
            exists_format("%42"),
            "#{S:#{W:#{P:#{?#{==:#{pane_id},%42},1,}}}}"
        );
        assert_eq!(pane_visit_hook_body(), PANE_VISIT);
        assert_eq!(window_visit_hook_body(), WINDOW_VISIT);
        assert_eq!(picker_close_hook_body(), CLOSE_BODY);
        let boundary = close_boundary_hooks();
        assert_eq!(boundary[0], (BEGIN_HOOK_NAME, BEGIN_BODY.to_string()));
        assert_eq!(boundary[1], (END_HOOK_NAME, END_BODY.to_string()));

        let hooks = state_hooks();
        assert!(hooks.contains(&(MARK_HOOK_NAME, MARK_HOOK_BODY.to_string())));
        assert!(hooks.contains(&(EXIT_HOOK_NAME, EXIT_HOOK_BODY.to_string())));
        assert_eq!(
            MARK_HOOK_BODY,
            "set-option -s \"@goto-bell-#{hook_pane}\" 1"
        );
        assert_eq!(
            EXIT_HOOK_BODY,
            "set-option -u -s \"@goto-bell-#{hook_pane}\""
        );
        assert!(hooks
            .iter()
            .any(|(name, body)| { *name == CLOSE_HOOK_NAME && body == CLOSE_BODY }));
        for (name, body) in hooks {
            if name == CLOSE_HOOK_NAME {
                assert!(body.contains("run-shell -C"), "{name}");
                assert!(!body.contains("run-shell -b"), "{name}");
            } else {
                assert!(!body.contains("run-shell"), "{name}");
            }
            assert!(!body.contains("sleep"), "{name}");
            assert!(!body.contains("afplay"), "{name}");
            assert!(!body.contains("paplay"), "{name}");
        }
        let close = picker_close_hook_body();
        let (outer, inner) = close.split_once("run-shell -C").unwrap();
        assert!(outer.contains("#{hook_argument_0}"));
        assert!(outer.contains("#{hook_flag_R}"));
        assert!(outer.contains("#{hook_flag_t}"));
        assert!(!outer.contains("##{hook_argument_0}"));
        assert!(inner.contains("##{pane_id}"));
        assert!(inner.contains("#{hook_flag_t}"));
        assert!(!inner.contains("##{hook_flag_t}"));
        assert!(!close.contains("%PICKER%"));
    }

    #[test]
    fn server_table_keeps_only_unacknowledged_pane_ids() {
        let text = [
            "@goto-bell-%1 1",
            "@goto-bell-%2 \"1\"",
            "@goto-bell-%3 0",
            "@goto-bell-sound off",
            "@goto-runtime-closing \"%99\"",
            "monitor-bell off",
            "dark-theme-black \"#{?#{e|>=:#{client_colours},256},gray5,black}\"",
            "unclosed '",
        ]
        .join("\n");
        assert_eq!(
            parse_pending_bells(&text),
            HashSet::from(["%1".to_string(), "%2".to_string()])
        );
    }

    #[test]
    fn orphan_cleanup_checks_each_candidate_in_one_command() {
        let text = [
            "@goto-bell-%10 1",
            "@goto-bell-%2 0",
            "@goto-bell-%2 \"1\"",
            "@goto-bell-sound off",
            "@goto-runtime-closing %99",
            "@goto-bell-%x 1",
            "@goto-bell- 1",
        ]
        .join("\n");
        assert_eq!(
            bell_pane_ids(&text),
            vec!["%2".to_string(), "%10".to_string()]
        );
        assert_eq!(
            orphan_cleanup_argv(["%42"]).unwrap(),
            vec![
                "if-shell".to_string(),
                "-F".to_string(),
                "#{S:#{W:#{P:#{?#{==:#{pane_id},%42},1,}}}}".to_string(),
                String::new(),
                "set-option -suq @goto-bell-%42".to_string(),
            ]
        );
        let two = orphan_cleanup_argv(["%1", "%2"]).unwrap();
        assert_eq!(two.iter().filter(|arg| arg.as_str() == ";").count(), 1);
        assert!(!two.iter().any(|arg| arg.contains("run-shell")));
        assert!(!two.iter().any(|arg| arg == "-b"));
        assert_eq!(&two[0], "if-shell");
        assert_eq!(&two[1], "-F");
        assert_eq!(&two[3], "");
        assert_eq!(&two[4], "set-option -suq @goto-bell-%1");
        for pane_id in ["", "42", "%", "%42x", "%42;id", "%%1"] {
            let err = orphan_cleanup_argv([pane_id]).unwrap_err();
            assert!(
                err.to_string().contains("invalid pane id"),
                "{pane_id}: {err}"
            );
        }
        assert!(orphan_cleanup_argv(std::iter::empty()).unwrap().is_empty());
    }

    #[test]
    fn invalid_pane_ids_are_rejected_before_tmux() {
        harness::without_tmux(|| {
            let err = cleanup_orphan_bells("/no/socket", Some(&["%1;rm"])).unwrap_err();
            assert!(err.to_string().contains("invalid pane id: %1;rm"), "{err}");
            let err = read_pending_bells("/no/socket").unwrap_err();
            assert!(err.to_string().contains("failed to start tmux"), "{err}");
            let err = cleanup_orphan_bells("/no/socket", None).unwrap_err();
            assert!(err.to_string().contains("failed to start tmux"), "{err}");
            assert_eq!(clear_focused_pane_bell("/no/socket", "").unwrap(), false);
            let err = clear_focused_pane_bell("/no/socket", "pane").unwrap_err();
            assert_eq!(err.to_string(), "invalid bell pane ID");
        });
    }

    #[test]
    fn orphan_cleanup_keeps_bells_outside_the_candidate_list() {
        let server = Server::new();
        server.must(&["set-option", "-s", "@goto-feature-probe", "probe"]);
        server.must(&["set-option", "-s", "@goto-bell-sound", "off"]);
        server.must(&["set-option", "-s", "@goto-bell-%x", "1"]);
        server.must(&["set-option", "-s", "@user-kept", "kept"]);
        cleanup_orphan_bells(server.socket(), None).unwrap();
        assert_eq!(option(&server, "@goto-feature-probe"), "probe\n");
        assert_eq!(option(&server, "@goto-bell-sound"), "off\n");
        assert_eq!(option(&server, "@goto-bell-%x"), "1\n");
        assert_eq!(option(&server, "@user-kept"), "kept\n");

        let living = server.display("alpha:0", "#{pane_id}");
        let doomed = split_pane(&server, &living, "sh");
        server.must(&["new-session", "-d", "-s", "beta", "--", "sleep", "600"]);
        let detached = server.display("beta:", "#{pane_id}");
        let stayed = line(
            &server
                .must(&[
                    "new-window",
                    "-d",
                    "-t",
                    "alpha:",
                    "-n",
                    "stay",
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sh",
                ])
                .stdout,
        );
        server.must(&["set-option", "-w", "-t", &stayed, "remain-on-exit", "on"]);
        server.must(&["send-keys", "-t", &stayed, "exit", "Enter"]);
        harness::wait_until(
            || {},
            || server.display(&stayed, "#{pane_dead}") == "1",
            || {
                format!(
                    "stay pane did not exit\n{}",
                    server.display(&stayed, "#{pane_dead}")
                )
            },
        );
        let modal = modal_pane(&server, &living);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:1"]);
        for pane_id in [&living, &doomed, &detached, &stayed, &modal] {
            mark(&server, pane_id);
        }
        server.must(&["kill-pane", "-t", &doomed]);
        assert_eq!(option(&server, &bell_option(&doomed)), "1\n");
        assert!(!pane_ids(&server).contains(&doomed));

        let listed = server.must(&["show-options", "-s"]).stdout;
        let candidates = bell_pane_ids(&listed);
        assert!(candidates.iter().any(|id| id == &doomed));
        assert!(candidates.iter().any(|id| id == &living));
        let created = split_pane(&server, &living, "sh");
        mark(&server, &created);
        let refs: Vec<&str> = candidates.iter().map(String::as_str).collect();
        cleanup_orphan_bells(server.socket(), Some(&refs)).unwrap();
        assert_eq!(option(&server, &bell_option(&doomed)), "");
        for pane_id in [&living, &detached, &stayed, &modal, &created] {
            assert_eq!(option(&server, &bell_option(pane_id)), "1\n", "{pane_id}");
            assert!(pane_ids(&server).contains(pane_id), "{pane_id}");
        }
        assert_eq!(listed_once(&server, &bell_option(&living)), 1);
        assert_eq!(option(&server, "@goto-feature-probe"), "probe\n");

        // A pane created after the candidate read is outside that list even
        // after it dies. A later pass of the same list must not discover it.
        server.must(&["kill-pane", "-t", &created]);
        harness::wait_until(
            || {},
            || !pane_ids(&server).contains(&created),
            || format!("created pane still exists\n{}", panes_text(&server)),
        );
        cleanup_orphan_bells(server.socket(), Some(&refs)).unwrap();
        assert_eq!(option(&server, &bell_option(&created)), "1\n");
        mark(&server, "%999");
        cleanup_orphan_bells(server.socket(), Some(&refs)).unwrap();
        assert_eq!(option(&server, "@goto-bell-%999"), "1\n");
        assert_eq!(option(&server, &bell_option(&created)), "1\n");

        let err = cleanup_orphan_bells(server.socket(), Some(&[&living, "%nope"])).unwrap_err();
        assert!(err.to_string().contains("invalid pane id: %nope"), "{err}");
        assert_eq!(option(&server, &bell_option(&living)), "1\n");

        cleanup_orphan_bells(server.socket(), None).unwrap();
        assert_eq!(option(&server, &bell_option(&created)), "");
        assert_eq!(option(&server, "@goto-bell-%999"), "");
        assert_eq!(option(&server, &bell_option(&living)), "1\n");
        assert_eq!(option(&server, "@goto-feature-probe"), "probe\n");
        assert_eq!(option(&server, "@goto-bell-sound"), "off\n");
        assert_eq!(option(&server, "@goto-bell-%x"), "1\n");
        assert_eq!(option(&server, "@user-kept"), "kept\n");
    }

    #[test]
    fn real_bells_mark_repeat_and_share_a_linked_pane() {
        let server = Server::new();
        let native = native_bells(&server);
        let mut client = attached_shell(&server);
        install_state_hooks(&server);
        silence_native_bells(&server);
        let caller = client_pane(&server, &client.1);
        let other = split_pane(&server, &caller, "sh");
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &other);
        assert_pending(&server, &[&caller, &other], "repeat rings share one mark");
        assert_eq!(option(&server, &bell_option(&caller)).trim(), "1");
        assert!(!server
            .must(&["show-options", "-p", "-t", &caller])
            .stdout
            .contains("@goto-bell-"));
        assert!(!server
            .must(&["show-options", "-w", "-t", &caller])
            .stdout
            .contains("@goto-bell-"));

        server.must(&["new-session", "-d", "-s", "beta", "--", "sh"]);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:1"]);
        let listed = server
            .must(&["list-panes", "-a", "-F", "#{pane_id}"])
            .stdout;
        assert!(listed.lines().filter(|line| *line == caller).count() >= 2);
        assert_pending(
            &server,
            &[&caller, &other],
            "a linked pane has one server option",
        );

        // new-session leaves the command client on beta. A key on the
        // attached client makes alpha current again without changing panes.
        nudge(&mut client.0);
        server.must(&["select-pane", "-t", &other]);
        wait_pending(&server, &mut client.0, |pending| {
            *pending == set_of(&[&caller])
        });
        assert_native_unchanged(&server, &native, "off", "off");

        server.must(&["new-session", "-d", "-s", "gamma", "--", "sh"]);
        server.must(&["split-window", "-d", "-t", "gamma:0", "--", "sh"]);
        let detached = session_panes(&server, "gamma");
        for pane_id in &detached {
            ring(&server, &mut client.0, pane_id);
        }
        server.must(&["select-pane", "-t", &detached[1]]);
        let detached_ids = detached.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            detached_ids.iter().all(|pane_id| pending.contains(pane_id))
        });

        ring(&server, &mut client.0, &other);
        server.must(&["select-window", "-t", "alpha:0"]);
        let current = client_pane(&server, &client.1);
        let created = line(
            &server
                .must(&[
                    "new-window",
                    "-d",
                    "-t",
                    "alpha:",
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sh",
                ])
                .stdout,
        );
        ring(&server, &mut client.0, &created);
        server.must(&["select-window", "-t", &created]);
        let created_id = created.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&created_id)
        });
        assert!(pending(&server).contains(&current), "{}", options(&server));

        server.must(&["respawn-pane", "-k", "-t", &other, "sh", "-c", "exit 0"]);
        let other_id = other.clone();
        harness::wait_until(
            || client.0.drain(),
            || !pane_ids(&server).contains(&other_id) && !pending(&server).contains(&other_id),
            || format!("{}\n{}", panes_text(&server), options(&server)),
        );
        assert_native_unchanged(&server, &native, "off", "off");
    }

    #[test]
    fn detached_link_does_not_ack_until_an_attached_visit() {
        let server = Server::new();
        let native = native_bells(&server);
        let mut client = attached_shell(&server);
        install_state_hooks(&server);
        silence_native_bells(&server);
        let (tty, caller) = (client.1.clone(), client_pane(&server, &client.1));
        let other = split_pane(&server, &caller, "sh");
        server.must(&["new-session", "-d", "-s", "beta", "--", "sh"]);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:1"]);
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &other);

        // The attached client is showing this window. The select targets the
        // detached session that links it, so the visit hook does not ack.
        let detached_target = format!("beta:1.{other}");
        server.must(&["select-pane", "-t", &detached_target]);
        assert_eq!(client_pane(&server, &tty), other);
        assert_pending(&server, &[&caller, &other], "detached session select");

        nudge(&mut client.0);
        server.must(&["select-pane", "-t", &caller]);
        let caller_id = caller.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&caller_id)
        });
        assert!(pending(&server).contains(&other), "{}", options(&server));
        ring(&server, &mut client.0, &caller);
        server.must(&["switch-client", "-c", &tty, "-t", &other]);
        let other_id = other.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&other_id)
        });
        assert!(pending(&server).contains(&caller), "{}", options(&server));
        assert_native_unchanged(&server, &native, "off", "off");
    }

    #[test]
    fn visits_ack_the_displayed_pane_not_off_path_input() {
        let server = Server::new();
        let native = native_bells(&server);
        let mut client = attached_shell(&server);
        install_state_hooks(&server);
        silence_native_bells(&server);
        let tty = client.1.clone();
        let caller = client_pane(&server, &tty);
        let target = split_pane(&server, &caller, "sh");
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &target);

        server.must(&["new-session", "-d", "-s", "beta", "--", "sh"]);
        let mut second = server.pty(&["attach", "-t", "beta"]);
        let (second_tty, second_pane) = second.wait_for_client(&server);
        ring_both(&server, &mut client.0, &mut second, &second_pane);
        server.must(&["switch-client", "-c", &tty, "-t", &second_pane]);
        let switched = second_pane.clone();
        wait_pending_both(&server, &mut client.0, &mut second, move |pending| {
            !pending.contains(&switched)
        });
        assert!(pending(&server).contains(&caller), "{}", options(&server));
        server.must(&["switch-client", "-c", &tty, "-t", "alpha"]);
        drop(second);

        server.must(&["detach-client", "-t", &tty]);
        harness::wait_until(
            || client.0.drain(),
            || !client_ttys(&server).iter().any(|item| item == &tty),
            || server.must(&["list-clients"]).stdout,
        );
        server.must(&["send-keys", "-t", &target, "printf '\\a'", "Enter"]);
        let target_id = target.clone();
        harness::wait_until(
            || {},
            || pending(&server).contains(&target_id),
            || options(&server),
        );
        drop(client.0);
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, landed) = client.wait_for_client(&server);
        let landed_id = landed.clone();
        wait_pending(&server, &mut client, move |pending| {
            !pending.contains(&landed_id)
        });
        if landed != target {
            assert!(pending(&server).contains(&target), "{}", options(&server));
        }

        ring(&server, &mut client, &caller);
        ring(&server, &mut client, &target);
        // Typing does not change the attached client's displayed pane.
        // Picker cursor movement and search are this same non-visit.
        server.must(&["send-keys", "-t", &target, "echo off-path", "Enter"]);
        server.must(&["send-keys", "-t", &caller, "echo current", "Enter"]);
        client.drain();
        std::thread::sleep(std::time::Duration::from_millis(300));
        client.drain();
        assert!(pending(&server).contains(&caller), "{}", options(&server));
        assert!(pending(&server).contains(&target), "{}", options(&server));

        server.must(&["select-pane", "-t", &target]);
        let shown = target.clone();
        wait_pending(&server, &mut client, move |pending| {
            !pending.contains(&shown)
        });
        assert!(pending(&server).contains(&caller), "{}", options(&server));
        ring(&server, &mut client, &target);
        server.must(&["switch-client", "-c", &tty, "-t", &caller]);
        let returned = caller.clone();
        wait_pending(&server, &mut client, move |pending| {
            !pending.contains(&returned)
        });
        assert!(pending(&server).contains(&target), "{}", options(&server));

        ring(&server, &mut client, &caller);
        let modal = modal_pane(&server, &caller);
        server.must(&["send-keys", "-t", &modal, "j"]);
        server.must(&["send-keys", "-t", &modal, "/"]);
        server.must(&["send-keys", "-t", &modal, "a", "Escape"]);
        client.drain();
        std::thread::sleep(std::time::Duration::from_millis(300));
        assert!(pending(&server).contains(&caller), "{}", options(&server));
        assert!(pending(&server).contains(&target), "{}", options(&server));
        // Pane exit is the picker `q` path. The close hook is a different
        // path and is covered by the captured-pane test.
        server.must(&["kill-pane", "-t", &modal]);
        let origin = caller.clone();
        wait_pending(&server, &mut client, move |pending| {
            !pending.contains(&origin)
        });
        assert!(pending(&server).contains(&target), "{}", options(&server));
        assert_eq!(client_pane(&server, &tty), caller);
        assert_ne!(second_tty, tty);
        assert_native_unchanged(&server, &native, "off", "off");
    }

    #[test]
    fn one_command_acks_only_the_final_pane() {
        let server = Server::new();
        let native = native_bells(&server);
        let mut client = attached_shell(&server);
        install_state_hooks(&server);
        silence_native_bells(&server);
        let (tty, caller) = (client.1.clone(), client_pane(&server, &client.1));
        let other = split_pane(&server, &caller, "sh");
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &other);
        server.must(&[
            "select-pane",
            "-t",
            &other,
            ";",
            "select-pane",
            "-t",
            &caller,
        ]);
        assert_eq!(client_pane(&server, &tty), caller);
        let final_pane = caller.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&final_pane)
        });
        assert!(pending(&server).contains(&other), "{}", options(&server));
        assert_native_unchanged(&server, &native, "off", "off");
    }

    #[test]
    fn close_hook_captures_the_pane_and_skips_removal_ack() {
        let server = Server::new();
        let native = native_bells(&server);
        let mut client = attached_shell(&server);
        install_state_hooks(&server);
        silence_native_bells(&server);
        let (tty, caller) = (client.1.clone(), client_pane(&server, &client.1));
        let other = split_pane(&server, &caller, "sh");
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &other);
        server.must(&[
            "set-hook",
            "-g",
            "after-set-hook[50-trace]",
            "set-option -saF @seen \"|#{hook_argument_0}\"",
        ]);

        // [00-switch] runs before [01-record], which runs before [tmux-goto].
        // The record hook therefore sees hook formats after the client has
        // moved, and the generated hook's inner command runs after that.
        let switch = format!("switch-client -c {tty} -t {other}");
        server.must(&["set-hook", "-g", "after-set-hook[00-switch]", &switch]);
        server.must(&[
            "set-hook",
            "-g",
            "after-set-hook[01-record]",
            "set-option -sF @layer \"flag=#{hook_flag_t} pane=#{pane_id} R=#{hook_flag_R}\"",
        ]);
        let picker = modal_pane(&server, &caller);
        server.must(&["set-option", "-suq", "@layer"]);
        server.must(&["set-hook", "-R", "-t", &picker, CLOSE_REQUEST]);
        let captured = picker.clone();
        harness::wait_until(
            || client.0.drain(),
            || {
                !pane_ids(&server).contains(&captured)
                    && !option(&server, "@layer").trim().is_empty()
            },
            || format!("{}\n{}", panes_text(&server), options(&server)),
        );
        let layer = option(&server, "@layer");
        assert!(
            layer.contains(&format!("flag={picker}")),
            "outer hook saw hook_flag_t: {layer}"
        );
        assert!(layer.contains("R=1"), "outer hook saw hook_flag_R: {layer}");
        // after-set-hook's #{pane_id} is the -t target, so the record still
        // names the picker. The client's displayed pane is the fallback.
        assert_eq!(
            client_pane(&server, &tty),
            other,
            "the client was on the fallback while the inner command killed {picker}\n{layer}"
        );
        assert!(
            pane_ids(&server).contains(&other),
            "inner run-shell -C must kill hook_flag_t, not the fallback pane"
        );
        assert!(pane_ids(&server).contains(&caller));
        assert!(
            pending(&server).contains(&caller),
            "close range must not ack the pane under the removed picker\n{}",
            options(&server)
        );

        // Installing a hook fires after-set-hook, so the kill has to be
        // conditional. On the close request the hook's current pane is the
        // captured target; killing it leaves the client's pane as the fallback.
        server.must(&["set-hook", "-gu", "after-set-hook[00-switch]"]);
        server.must(&[
            "set-hook",
            "-g",
            "after-set-hook[00-prior]",
            "if-shell -F '#{==:#{hook_argument_0},tmux-goto-picker-close}' kill-pane",
        ]);
        let origin = client_pane(&server, &tty);
        let picker = modal_pane(&server, &origin);
        server.must(&["set-hook", "-R", "-t", &picker, CLOSE_REQUEST]);
        let captured = picker.clone();
        let fallback = origin.clone();
        harness::wait_until(
            || client.0.drain(),
            || !pane_ids(&server).contains(&captured),
            || panes_text(&server),
        );
        assert!(
            pane_ids(&server).contains(&fallback),
            "inner run-shell -C received the captured id, not the fallback pane\n{}",
            panes_text(&server)
        );

        for name in [
            "after-set-hook[00-prior]",
            "after-set-hook[00-switch]",
            "after-set-hook[01-record]",
        ] {
            server.must(&["set-hook", "-gu", name]);
        }
        server.must(&["set-option", "-suq", CLOSE_OPTION]);
        server.must(&["set-option", "-suq", "@seen"]);
        let picker = modal_pane(&server, &caller);
        server.must(&["set-hook", "-R", "-t", &picker, CLOSE_REQUEST]);
        wait_seen(&server, &mut client.0, CLOSE_REQUEST);
        assert!(
            pane_ids(&server).contains(&picker),
            "close option is required"
        );

        server.must(&["set-option", "-s", CLOSE_OPTION, "1"]);
        server.must(&["set-option", "-suq", "@seen"]);
        let wrong = server.tmux(&["set-hook", "-t", &picker, CLOSE_REQUEST]);
        assert_ne!(wrong.code, 0, "{}", wrong.stderr);
        assert!(wrong.stderr.contains("invalid option"), "{}", wrong.stderr);
        assert!(pane_ids(&server).contains(&picker));
        server.must(&["set-hook", "-R", "-t", &picker, "not-the-request"]);
        wait_seen(&server, &mut client.0, "not-the-request");
        assert!(pane_ids(&server).contains(&picker));
        let bad = server.tmux(&["set-hook", "-R", "-t", "not-a-pane", CLOSE_REQUEST]);
        assert_eq!(bad.code, 0, "{}", bad.stderr);
        assert!(pane_ids(&server).contains(&picker));
        assert!(pane_ids(&server).contains(&caller));

        server.must(&["kill-pane", "-t", &picker]);
        assert!(
            pane_ids(&server).contains(&other),
            "fallback pane disappeared before the dismissal check\ncaller={caller} other={other}\n{}",
            panes_text(&server)
        );
        ring(&server, &mut client.0, &caller);
        ring(&server, &mut client.0, &other);
        nudge(&mut client.0);
        server.must(&["select-pane", "-t", &caller]);
        let caller_id = caller.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&caller_id)
        });
        ring(&server, &mut client.0, &caller);
        let picker = modal_pane(&server, &caller);
        server.must(&["set-option", "-suq", "@seen"]);
        server.must(&["set-hook", "-R", "-t", &picker, CLOSE_REQUEST]);
        let captured = picker.clone();
        harness::wait_until(
            || client.0.drain(),
            || !pane_ids(&server).contains(&captured),
            || panes_text(&server),
        );
        assert_eq!(option(&server, CLOSING_OPTION).trim(), "");
        assert!(
            pending(&server).contains(&caller) && pending(&server).contains(&other),
            "BEGIN/END skips the temporary activation from picker removal\n{}",
            options(&server)
        );
        assert_eq!(client_pane(&server, &tty), caller);
        server.must(&["select-pane", "-t", &other]);
        let shown = other.clone();
        wait_pending(&server, &mut client.0, move |pending| {
            !pending.contains(&shown)
        });
        assert!(
            pending(&server).contains(&caller),
            "the later visit acks only the displayed pane\n{}",
            options(&server)
        );
        assert_native_unchanged(&server, &native, "off", "off");
    }

    #[test]
    fn focused_input_clears_the_bell_before_audio_and_a_lock() {
        let server = Server::new();
        let native = native_bells(&server);
        server.must(&["set-option", "-s", "focus-events", "on"]);
        for (name, body) in focus::focus_hooks() {
            server.must(&["set-hook", "-g", name, &body]);
        }
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        let bell = bell_option(&pane);
        server.must(&["set-option", "-s", &bell, "1"]);
        // load_playback_audio reads the global option, not the server option.
        server.must(&["set-option", "-g", "@goto-bell-sound", "sideways"]);
        let locks = audio_lock_dir();
        let before = directory_entries(&locks);

        assert!(!focus::pane_has_focused_client(server.socket(), &pane));
        assert_eq!(
            clear_focused_pane_bell(server.socket(), &pane).unwrap(),
            false
        );
        assert_eq!(option(&server, &bell), "1\n");

        report(&mut client, &server, &tty, "in");
        assert_eq!(
            clear_focused_pane_bell(server.socket(), &pane).unwrap(),
            true
        );
        assert_eq!(option(&server, &bell), "");
        let audio = load_playback_audio(server.socket()).unwrap_err();
        assert!(
            audio.to_string().contains("invalid @goto-bell-sound"),
            "{audio}"
        );
        assert_eq!(
            server
                .must(&["show-options", "-gv", "@goto-bell-sound"])
                .stdout
                .trim(),
            "sideways"
        );
        assert_eq!(directory_entries(&locks), before);

        server.must(&["set-option", "-s", &bell, "1"]);
        report(&mut client, &server, &tty, "out");
        assert_eq!(
            clear_focused_pane_bell(server.socket(), &pane).unwrap(),
            false
        );
        assert_eq!(option(&server, &bell), "1\n");
        let missing = server.root().join("no-server").join("sock");
        assert_eq!(
            clear_focused_pane_bell(missing.to_str().unwrap(), &pane).unwrap(),
            false
        );
        assert_eq!(option(&server, &bell), "1\n");
        assert_eq!(global_value(&server, "focus-events"), "on");
        assert_eq!(global_value(&server, "bell-action"), native.0);
        assert_eq!(global_value(&server, "visual-bell"), native.1);
    }

    fn attached_shell(server: &Server) -> (PtyClient, String) {
        server.must(&["respawn-pane", "-k", "-t", "alpha:0", "--", "sh"]);
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, _pane) = client.wait_for_client(server);
        (client, tty)
    }

    fn install_state_hooks(server: &Server) {
        for (name, body) in state_hooks().into_iter().chain(close_boundary_hooks()) {
            server.must(&["set-hook", "-g", name, &body]);
        }
        server.must(&["set-option", "-s", VISITS_OPTION, "1"]);
        server.must(&["set-option", "-s", CLOSE_OPTION, "1"]);
    }

    fn silence_native_bells(server: &Server) {
        server.must(&["set-option", "-g", "monitor-bell", "off"]);
        server.must(&["set-option", "-g", "focus-events", "off"]);
    }

    fn ring(server: &Server, client: &mut PtyClient, pane: &str) {
        server.must(&["send-keys", "-t", pane, "printf '\\a'", "Enter"]);
        let expected = pane.to_string();
        harness::wait_until(
            || client.drain(),
            || pending(server).contains(&expected),
            || format!("bell {expected} was not marked\n{}", options(server)),
        );
    }

    fn ring_both(server: &Server, first: &mut PtyClient, second: &mut PtyClient, pane: &str) {
        server.must(&["send-keys", "-t", pane, "printf '\\a'", "Enter"]);
        let expected = pane.to_string();
        harness::wait_until(
            || {
                first.drain();
                second.drain();
            },
            || pending(server).contains(&expected),
            || options(server),
        );
    }

    fn report(client: &mut PtyClient, server: &Server, tty: &str, event: &str) {
        client.write_all(if event == "in" { b"\x1b[I" } else { b"\x1b[O" });
        let option = format!("{FOCUS_PREFIX}{tty}");
        let suffix = format!(":{event}");
        harness::wait_until(
            || client.drain(),
            || option_value(server, &option).trim().ends_with(&suffix),
            || format!("focus {event} was not recorded\n{}", options(server)),
        );
    }

    fn nudge(client: &mut PtyClient) {
        client.write_all(b" ");
        client.drain();
        std::thread::sleep(std::time::Duration::from_millis(200));
        client.drain();
    }

    fn wait_pending(
        server: &Server,
        client: &mut PtyClient,
        mut ready: impl FnMut(&HashSet<String>) -> bool,
    ) {
        harness::wait_until(
            || client.drain(),
            || ready(&pending(server)),
            || options(server),
        );
    }

    fn wait_pending_both(
        server: &Server,
        first: &mut PtyClient,
        second: &mut PtyClient,
        mut ready: impl FnMut(&HashSet<String>) -> bool,
    ) {
        harness::wait_until(
            || {
                first.drain();
                second.drain();
            },
            || ready(&pending(server)),
            || options(server),
        );
    }

    fn wait_seen(server: &Server, client: &mut PtyClient, text: &str) {
        let text = text.to_string();
        harness::wait_until(
            || client.drain(),
            || option(server, "@seen").contains(&text),
            || options(server),
        );
    }

    fn assert_pending(server: &Server, expected: &[&str], what: &str) {
        assert_eq!(
            pending(server),
            set_of(expected),
            "{what}\n{}",
            options(server)
        );
    }

    fn assert_native_unchanged(
        server: &Server,
        native: &(String, String),
        focus: &str,
        monitor: &str,
    ) {
        assert_eq!(global_value(server, "bell-action"), native.0);
        assert_eq!(global_value(server, "visual-bell"), native.1);
        assert_eq!(global_value(server, "focus-events"), focus);
        assert_eq!(global_value(server, "monitor-bell"), monitor);
    }

    fn native_bells(server: &Server) -> (String, String) {
        (
            global_value(server, "bell-action"),
            global_value(server, "visual-bell"),
        )
    }

    fn global_value(server: &Server, name: &str) -> String {
        server
            .must(&["show-options", "-gv", name])
            .stdout
            .trim()
            .to_string()
    }

    fn pending(server: &Server) -> HashSet<String> {
        read_pending_bells(server.socket()).expect("read pending bells")
    }

    fn set_of(ids: &[&str]) -> HashSet<String> {
        ids.iter().map(|id| (*id).to_string()).collect()
    }

    fn mark(server: &Server, pane: &str) {
        server.must(&["set-option", "-s", &bell_option(pane), "1"]);
    }

    fn bell_option(pane: &str) -> String {
        format!("@goto-bell-{pane}")
    }

    fn option(server: &Server, name: &str) -> String {
        server.tmux(&["show-options", "-sqv", name]).stdout
    }

    fn option_value(server: &Server, name: &str) -> String {
        option(server, name)
    }

    fn options(server: &Server) -> String {
        server.tmux(&["show-options", "-s"]).stdout
    }

    fn listed_once(server: &Server, name: &str) -> usize {
        options(server).matches(name).count()
    }

    fn pane_ids(server: &Server) -> HashSet<String> {
        panes_text(server)
            .lines()
            .map(|line| line.to_string())
            .collect()
    }

    fn panes_text(server: &Server) -> String {
        server
            .must(&["list-panes", "-a", "-F", "#{pane_id}"])
            .stdout
    }

    fn session_panes(server: &Server, session: &str) -> Vec<String> {
        server
            .must(&["list-panes", "-s", "-t", session, "-F", "#{pane_id}"])
            .stdout
            .lines()
            .map(|line| line.to_string())
            .collect()
    }

    fn client_pane(server: &Server, tty: &str) -> String {
        line(
            &server
                .must(&["display-message", "-p", "-c", tty, "#{pane_id}"])
                .stdout,
        )
    }

    fn client_ttys(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-clients", "-F", "#{client_tty}"])
            .stdout
            .lines()
            .map(|line| line.to_string())
            .collect()
    }

    fn split_pane(server: &Server, target: &str, command: &str) -> String {
        line(
            &server
                .must(&[
                    "split-window",
                    "-d",
                    "-h",
                    "-t",
                    target,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    command,
                ])
                .stdout,
        )
    }

    fn modal_pane(server: &Server, target: &str) -> String {
        line(
            &server
                .must(&[
                    "new-pane",
                    "-O",
                    "-K",
                    "-C",
                    "-x",
                    "80",
                    "-y",
                    "20",
                    "-X",
                    "0",
                    "-Y",
                    "0",
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "-t",
                    target,
                    "--",
                    "sleep",
                    "30",
                ])
                .stdout,
        )
    }

    fn line(stdout: &str) -> String {
        stdout.strip_suffix('\n').unwrap_or(stdout).to_string()
    }

    fn audio_lock_dir() -> std::path::PathBuf {
        let uid = line(
            &String::from_utf8(
                std::process::Command::new("id")
                    .arg("-u")
                    .output()
                    .expect("id -u")
                    .stdout,
            )
            .expect("uid is utf-8"),
        );
        Path::new("/tmp").join(format!("tmux-goto-audio-{uid}"))
    }

    fn directory_entries(path: &Path) -> Vec<String> {
        let mut names = Vec::new();
        if let Ok(entries) = std::fs::read_dir(path) {
            for entry in entries.flatten() {
                names.push(entry.file_name().to_string_lossy().into_owned());
            }
        }
        names.sort();
        names
    }
}
