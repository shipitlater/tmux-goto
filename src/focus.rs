//! Observe terminal focus reports and decide when a pane is focused input.
//!
//! tmux marks a new client focused before any focus report arrives. That
//! flag is not enough to suppress audio. Only a recorded focus-in for the
//! current attachment counts, and attach, detach, and hook removal drop it.

use crate::tmux::{self, Error};

pub const FOCUS_PREFIX: &str = "@goto-runtime-focus-";

/// Record only real client focus reports, scoped to one attachment.
pub fn focus_hooks() -> Vec<(&'static str, String)> {
    let clear = format!("set-option -suq \"{FOCUS_PREFIX}#{{hook_client}}\"");
    let mut hooks = Vec::with_capacity(4);
    for (name, event) in [
        ("client-focus-in[tmux-goto]", "in"),
        ("client-focus-out[tmux-goto]", "out"),
    ] {
        let identity = format!(
            "#{{L:#{{?#{{==:#{{client_name}},#{{hook_client}}}},#{{client_pid}}:#{{client_created}}:{event},}}}}"
        );
        let record = format!("set-option -sF \"{FOCUS_PREFIX}#{{hook_client}}\" \"{identity}\"");
        hooks.push((name, record));
    }
    for name in ["client-attached[tmux-goto]", "client-detached[tmux-goto]"] {
        hooks.push((name, clear.clone()));
    }
    hooks
}

/// Drop this plugin's focus evidence.
///
/// Only `@goto-runtime-focus-` options whose remainder is a `/dev/` path are
/// removed. Other server options stay.
pub fn clear_focus_state(socket_path: &str) -> Result<(), Error> {
    let listed = tmux::run(socket_path, ["show-options", "-s", "-F", "#{option_name}"])?;
    if !listed.success() {
        return Err(Error::Failed(detail_or(
            &listed.stderr,
            "cannot read focus state",
        )));
    }
    let mut commands = Vec::new();
    for name in listed.stdout.lines() {
        if is_focus_option(name) {
            if !commands.is_empty() {
                commands.push(";".to_string());
            }
            commands.push("set-option".to_string());
            commands.push("-suq".to_string());
            commands.push(name.to_string());
        }
    }
    if commands.is_empty() {
        return Ok(());
    }
    let result = tmux::run(socket_path, commands)?;
    if !result.success() {
        return Err(Error::Failed(detail_or(
            &result.stderr,
            "cannot clear focus state",
        )));
    }
    Ok(())
}

/// True only after a real focus-in from an attached input client on this pane.
///
/// Query failures and unrecognized rows return false, which keeps audio and
/// leaves the bell mark in place.
pub fn pane_has_focused_client(socket_path: &str, pane_id: &str) -> bool {
    if pane_id.is_empty() {
        return false;
    }
    let enabled = match tmux::run(socket_path, ["show-options", "-sv", "focus-events"]) {
        Ok(output) => output,
        Err(_) => return false,
    };
    if !enabled.success() || enabled.stdout.trim() != "on" {
        return false;
    }
    let result = match tmux::run(socket_path, ["list-clients", "-F", &client_format()]) {
        Ok(output) => output,
        Err(_) => return false,
    };
    if !result.success() {
        return false;
    }
    for line in result.stdout.lines() {
        let fields: Vec<&str> = line.split('\t').collect();
        if client_is_focused_input(&fields, pane_id) {
            return true;
        }
    }
    false
}

fn client_format() -> String {
    let evidence = format!(
        "#{{O/v:#{{?#{{==:#{{option_name}},{FOCUS_PREFIX}#{{client_tty}}}},#{{option_value}},}}}}"
    );
    [
        "#{client_flags}",
        "#{client_pid}:#{client_created}",
        evidence.as_str(),
        "#{pane_id}",
        "#{window_id}",
        "#{window_modal_pane}",
        "#{pane_in_mode}",
        "#{==:#{client_key_table},root}",
    ]
    .join("\t")
}

/// Pure client row check. Eight tab fields, in list-clients order.
fn client_is_focused_input(fields: &[&str], pane_id: &str) -> bool {
    if pane_id.is_empty() {
        return false;
    }
    let &[flags, identity, observed, pane, window, modal, in_mode, root_table] = fields else {
        return false;
    };
    let mut attached = false;
    let mut focused = false;
    let mut blocked = false;
    for flag in flags.split(',') {
        match flag {
            "attached" => attached = true,
            "focused" => focused = true,
            "control-mode" | "read-only" | "suspended" => blocked = true,
            _ => {}
        }
    }
    attached
        && focused
        && !blocked
        && is_attachment_identity(identity)
        && observed == format!("{identity}:in")
        && pane == pane_id
        && window.starts_with('@')
        && modal.is_empty()
        && in_mode == "0"
        && root_table == "1"
}

fn is_focus_option(name: &str) -> bool {
    let Some(rest) = name.strip_prefix(FOCUS_PREFIX) else {
        return false;
    };
    let Some(path) = rest.strip_prefix("/dev/") else {
        return false;
    };
    !path.is_empty()
        && path
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '/' | '.' | '-'))
}

fn is_attachment_identity(value: &str) -> bool {
    let Some((pid, created)) = value.split_once(':') else {
        return false;
    };
    !pid.is_empty()
        && !created.is_empty()
        && pid.bytes().all(|byte| byte.is_ascii_digit())
        && created.bytes().all(|byte| byte.is_ascii_digit())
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
        clear_focus_state, client_format, client_is_focused_input, focus_hooks, is_focus_option,
        pane_has_focused_client, FOCUS_PREFIX,
    };
    use crate::tmux::harness::{self, PtyClient, Server};

    const FOCUS_IN: &str = "set-option -sF \"@goto-runtime-focus-#{hook_client}\" \"#{L:#{?#{==:#{client_name},#{hook_client}},#{client_pid}:#{client_created}:in,}}\"";
    const FOCUS_OUT: &str = "set-option -sF \"@goto-runtime-focus-#{hook_client}\" \"#{L:#{?#{==:#{client_name},#{hook_client}},#{client_pid}:#{client_created}:out,}}\"";
    const FOCUS_CLEAR: &str = "set-option -suq \"@goto-runtime-focus-#{hook_client}\"";

    #[test]
    fn focus_hooks_record_only_real_reports() {
        assert_eq!(
            focus_hooks(),
            vec![
                ("client-focus-in[tmux-goto]", FOCUS_IN.to_string()),
                ("client-focus-out[tmux-goto]", FOCUS_OUT.to_string()),
                ("client-attached[tmux-goto]", FOCUS_CLEAR.to_string()),
                ("client-detached[tmux-goto]", FOCUS_CLEAR.to_string()),
            ]
        );
        assert_eq!(
            client_format(),
            [
                "#{client_flags}",
                "#{client_pid}:#{client_created}",
                "#{O/v:#{?#{==:#{option_name},@goto-runtime-focus-#{client_tty}},#{option_value},}}",
                "#{pane_id}",
                "#{window_id}",
                "#{window_modal_pane}",
                "#{pane_in_mode}",
                "#{==:#{client_key_table},root}",
            ]
            .join("\t")
        );
        assert!(is_focus_option("@goto-runtime-focus-/dev/ttys001"));
        assert!(!is_focus_option("@goto-runtime-focus-not-a-tty"));
        assert!(!is_focus_option("@goto-runtime-focus-"));
        assert!(!is_focus_option("@goto-runtime-focus-/dev/"));
        assert!(!is_focus_option("@goto-bell-%1"));
        assert!(!is_focus_option("@goto-feature-probe"));
    }

    #[test]
    fn client_row_rejects_blocked_and_unknown_states() {
        assert!(row(
            "attached,focused,UTF-8,ignore-size",
            "10:20:in",
            "%1",
            "",
            "0",
            "1"
        ));
        let rejected = [
            ("focused,UTF-8", "10:20:in", "%1", "", "0", "1"),
            ("attached,UTF-8", "10:20:in", "%1", "", "0", "1"),
            (
                "attached,focused,read-only,UTF-8",
                "10:20:in",
                "%1",
                "",
                "0",
                "1",
            ),
            (
                "attached,focused,suspended,UTF-8",
                "10:20:in",
                "%1",
                "",
                "0",
                "1",
            ),
            (
                "attached,focused,control-mode,UTF-8",
                "10:20:in",
                "%1",
                "",
                "0",
                "1",
            ),
            ("attached,focused", "10:20:out", "%1", "", "0", "1"),
            ("attached,focused", "10:20:maybe", "%1", "", "0", "1"),
            ("attached,focused", "10:20:in", "%2", "", "0", "1"),
            ("attached,focused", "10:20:in", "%1", "%9", "0", "1"),
            ("attached,focused", "10:20:in", "%1", "", "1", "1"),
            ("attached,focused", "10:20:in", "%1", "", "0", "0"),
            ("attached,focused", "abc:20:in", "%1", "", "0", "1"),
        ];
        assert!(!row("attached,focused", "nope:in", "%1", "", "0", "1"));
        let bad_identity = [
            "attached,focused",
            "xx:20",
            "xx:20:in",
            "%1",
            "@0",
            "",
            "0",
            "1",
        ];
        assert!(!client_is_focused_input(&bad_identity, "%1"));
        for (flags, observed, pane, modal, mode, root) in rejected {
            assert!(
                !row(flags, observed, pane, modal, mode, root),
                "{flags} {observed} {pane} modal={modal} mode={mode} root={root}"
            );
        }
        let mut fields = vec![
            "attached,focused",
            "10:20",
            "10:20:in",
            "%1",
            "window",
            "",
            "0",
            "1",
        ];
        assert!(!client_is_focused_input(&fields, "%1"));
        fields[4] = "@0";
        assert!(client_is_focused_input(&fields, "%1"));
        assert!(!client_is_focused_input(&fields[..7], "%1"));
        assert!(!client_is_focused_input(&fields, ""));
    }

    #[test]
    fn clear_focus_state_removes_only_plugin_tty_options() {
        let server = Server::new();
        let native = native_bells(&server);
        server.must(&["set-option", "-s", "focus-events", "on"]);
        server.must(&[
            "set-option",
            "-s",
            "@goto-runtime-focus-/dev/ttys001",
            "9:9:in",
        ]);
        server.must(&["set-option", "-s", "@goto-runtime-focus-not-a-tty", "keep"]);
        server.must(&["set-option", "-s", "@goto-runtime-focus-", "bare"]);
        server.must(&["set-option", "-s", "@goto-bell-%1", "1"]);
        server.must(&["set-option", "-s", "@user-kept", "kept"]);
        server.must(&["set-option", "-s", "@goto-feature-probe", "1"]);
        clear_focus_state(server.socket()).unwrap();
        assert_eq!(option(&server, "@goto-runtime-focus-/dev/ttys001"), "");
        assert_eq!(option(&server, "@goto-runtime-focus-not-a-tty"), "keep\n");
        assert_eq!(option(&server, "@goto-runtime-focus-"), "bare\n");
        assert_eq!(option(&server, "@goto-bell-%1"), "1\n");
        assert_eq!(option(&server, "@user-kept"), "kept\n");
        assert_eq!(option(&server, "@goto-feature-probe"), "1\n");
        assert_eq!(global_value(&server, "focus-events"), "on");
        assert_eq!(global_value(&server, "bell-action"), native.0);
        assert_eq!(global_value(&server, "visual-bell"), native.1);
        clear_focus_state(server.socket()).unwrap();
    }

    #[test]
    fn initial_flags_are_untrusted_until_a_new_focus_in() {
        let server = Server::new();
        let native = native_bells(&server);
        install_focus(&server);
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        assert!(client_flags(&server, &tty).contains("focused"));
        assert!(!pane_has_focused_client(server.socket(), &pane));
        assert!(!pane_has_focused_client(server.socket(), ""));
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        // Installing the same hooks again must not invent a focus-out.
        install_focus(&server);
        assert!(pane_has_focused_client(server.socket(), &pane));
        report(&mut client, &server, &tty, "out");
        assert!(!pane_has_focused_client(server.socket(), &pane));

        server.must(&["new-session", "-d", "-s", "beta", "--", "sleep", "600"]);
        server.must(&["switch-client", "-c", &tty, "-t", "beta"]);
        server.must(&["switch-client", "-c", &tty, "-t", "alpha"]);
        assert!(client_flags(&server, &tty).contains("focused"));
        assert!(option(&server, &focus_option(&tty))
            .trim()
            .ends_with(":out"));
        assert!(!pane_has_focused_client(server.socket(), &pane));
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));

        server.must(&["set-option", "-s", "focus-events", "off"]);
        assert!(option(&server, &focus_option(&tty)).trim().ends_with(":in"));
        assert!(!pane_has_focused_client(server.socket(), &pane));
        server.must(&["set-option", "-s", "focus-events", "on"]);
        assert!(pane_has_focused_client(server.socket(), &pane));

        server.must(&["detach-client", "-t", &tty]);
        let option_name = focus_option(&tty);
        harness::wait_until(
            || client.drain(),
            || option(&server, &option_name).is_empty(),
            || options(&server),
        );
        assert!(!pane_has_focused_client(server.socket(), &pane));
        drop(client);

        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        assert!(client_flags(&server, &tty).contains("focused"));
        assert!(!pane_has_focused_client(server.socket(), &pane));
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        assert_eq!(global_value(&server, "focus-events"), "on");
        assert_eq!(global_value(&server, "bell-action"), native.0);
        assert_eq!(global_value(&server, "visual-bell"), native.1);
        assert_eq!(global_value(&server, "monitor-bell"), native.2);
    }

    #[test]
    fn pane_window_modal_copy_mode_and_prefix_are_distinct() {
        let server = Server::new();
        install_focus(&server);
        let pane = server.display("alpha:0", "#{pane_id}");
        let other = line(
            &server
                .must(&[
                    "split-window",
                    "-d",
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sleep",
                    "600",
                ])
                .stdout,
        );
        let hidden = line(
            &server
                .must(&[
                    "new-window",
                    "-d",
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sleep",
                    "600",
                ])
                .stdout,
        );
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, shown) = client.wait_for_client(&server);
        assert_eq!(shown, pane);
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        assert!(!pane_has_focused_client(server.socket(), &other));
        assert_eq!(server.display(&hidden, "#{pane_active}"), "1");
        assert!(!pane_has_focused_client(server.socket(), &hidden));
        server.must(&["select-pane", "-t", &other]);
        assert!(!pane_has_focused_client(server.socket(), &pane));
        assert!(pane_has_focused_client(server.socket(), &other));
        server.must(&["select-pane", "-t", &pane]);
        let modal = line(
            &server
                .must(&[
                    "new-pane",
                    "-O",
                    "-t",
                    &pane,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    "--",
                    "sleep",
                    "600",
                ])
                .stdout,
        );
        assert!(!pane_has_focused_client(server.socket(), &pane));
        assert!(!pane_has_focused_client(server.socket(), &modal));
        server.must(&["kill-pane", "-t", &modal]);
        assert!(pane_has_focused_client(server.socket(), &pane));
        server.must(&["copy-mode", "-t", &pane]);
        assert!(!pane_has_focused_client(server.socket(), &pane));
        server.must(&["send-keys", "-X", "-t", &pane, "cancel"]);
        assert!(pane_has_focused_client(server.socket(), &pane));
        server.must(&["switch-client", "-c", &tty, "-T", "prefix"]);
        assert!(!pane_has_focused_client(server.socket(), &pane));
        assert_eq!(global_value(&server, "focus-events"), "on");
    }

    #[test]
    fn linked_window_and_any_matching_client() {
        let server = Server::new();
        install_focus(&server);
        let pane = server.display("alpha:0", "#{pane_id}");
        let window = server.display("alpha:0", "#{window_id}");
        server.must(&["new-session", "-d", "-s", "beta", "--", "sleep", "600"]);
        server.must(&["link-window", "-s", "alpha:0", "-t", "beta:"]);
        server.must(&["select-window", "-t", &format!("beta:{window}")]);
        let mut first = server.pty(&["attach", "-t", "alpha"]);
        let (first_tty, first_pane) = first.wait_for_client(&server);
        assert_eq!(first_pane, pane);
        report(&mut first, &server, &first_tty, "out");
        let mut second = server.pty(&["attach", "-t", "beta"]);
        let (second_tty, second_pane) = second.wait_for_client(&server);
        assert_eq!(second_pane, pane);
        assert!(!pane_has_focused_client(server.socket(), &pane));
        write_focus(&mut second, "in");
        wait_focus(&mut first, &mut second, &server, &second_tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        write_focus(&mut second, "out");
        wait_focus(&mut first, &mut second, &server, &second_tty, "out");
        assert!(!pane_has_focused_client(server.socket(), &pane));
        write_focus(&mut first, "in");
        wait_focus(&mut first, &mut second, &server, &first_tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
    }

    #[test]
    fn read_only_suspended_and_control_clients_are_not_input() {
        let server = Server::new();
        install_focus(&server);
        let pane = server.display("alpha:0", "#{pane_id}");

        let mut readonly = server.pty(&["attach", "-r", "-t", "alpha"]);
        let (tty, shown) = readonly.wait_for_client(&server);
        assert_eq!(shown, pane);
        report(&mut readonly, &server, &tty, "in");
        let line = client_row(&server, readonly.id());
        let fields = split_row(&line);
        assert!(
            fields[0].split(',').any(|flag| flag == "read-only"),
            "{line}"
        );
        assert_eq!(fields[2], format!("{}:in", fields[1]), "{line}");
        assert!(!client_is_focused_input(&fields, &pane), "{line}");
        assert!(would_accept_without(&fields, &pane, "read-only"), "{line}");
        assert!(!pane_has_focused_client(server.socket(), &pane));
        drop(readonly);

        let mut control = server.pty(&["-C", "attach", "-t", "alpha"]);
        let control_pid = control.id();
        harness::wait_until(
            || control.drain(),
            || client_line(&server, control_pid).is_some(),
            || server.tmux(&["list-clients"]).stdout,
        );
        let info = control_client(&server, control.id());
        let option_name = format!("{FOCUS_PREFIX}{}", info.tty);
        server.must(&[
            "set-option",
            "-s",
            &option_name,
            &format!("{}:in", info.identity),
        ]);
        let line = client_row(&server, control.id());
        let fields = split_row(&line);
        assert!(
            fields[0].split(',').any(|flag| flag == "control-mode"),
            "{line}"
        );
        assert_eq!(fields[1], info.identity);
        assert_eq!(fields[2], format!("{}:in", info.identity), "{line}");
        assert_eq!(fields[3], pane, "{line}");
        assert!(!client_is_focused_input(&fields, &pane), "{line}");
        assert!(
            would_accept_without(&fields, &pane, "control-mode"),
            "{line}"
        );
        assert!(!pane_has_focused_client(server.socket(), &pane));
        drop(control);

        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, shown) = client.wait_for_client(&server);
        assert_eq!(shown, pane);
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        server.must(&["suspend-client", "-t", &tty]);
        harness::wait_until(
            || client.drain(),
            || !client_ttys(&server).iter().any(|item| item == &tty),
            || server.tmux(&["list-clients"]).stdout,
        );
        assert!(option(&server, &focus_option(&tty)).trim().ends_with(":in"));
        assert!(!pane_has_focused_client(server.socket(), &pane));
        client.cont();
        harness::wait_until(
            || client.drain(),
            || client_ttys(&server).iter().any(|item| item == &tty),
            || server.tmux(&["list-clients"]).stdout,
        );
        assert!(
            pane_has_focused_client(server.socket(), &pane),
            "resume keeps the observed focus-in\n{}",
            options(&server)
        );
        assert_eq!(global_value(&server, "focus-events"), "on");
    }

    #[test]
    fn hook_removal_requires_a_new_focus_in() {
        let server = Server::new();
        install_focus(&server);
        server.must(&[
            "set-hook",
            "-g",
            "client-focus-in[user]",
            "set-option -s @user-focus kept",
        ]);
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        for (name, _) in focus_hooks() {
            server.must(&["set-hook", "-gu", name]);
        }
        clear_focus_state(server.socket()).unwrap();
        assert!(!options(&server).contains(FOCUS_PREFIX));
        assert!(server
            .must(&["show-hooks", "-g", "client-focus-in"])
            .stdout
            .contains("[user]"));
        assert!(!server
            .must(&["show-hooks", "-g", "client-focus-in"])
            .stdout
            .contains("[tmux-goto]"));
        client.write_all(b"\x1b[I");
        harness::wait_until(
            || client.drain(),
            || option(&server, "@user-focus").starts_with("kept"),
            || options(&server),
        );
        assert_eq!(option(&server, &focus_option(&tty)), "");
        assert!(!pane_has_focused_client(server.socket(), &pane));
        install_focus(&server);
        report(&mut client, &server, &tty, "in");
        assert!(pane_has_focused_client(server.socket(), &pane));
        assert_eq!(option(&server, "@user-focus"), "kept\n");
        assert_eq!(global_value(&server, "focus-events"), "on");
    }

    #[test]
    fn query_failure_returns_false() {
        harness::without_tmux(|| {
            assert!(!pane_has_focused_client("/no/socket", "%0"));
            assert!(!pane_has_focused_client("/no/socket", ""));
            let err = clear_focus_state("/no/socket").unwrap_err();
            assert!(err.to_string().contains("failed to start tmux"), "{err}");
        });
    }

    fn row(flags: &str, observed: &str, pane: &str, modal: &str, mode: &str, root: &str) -> bool {
        let fields = [flags, "10:20", observed, pane, "@0", modal, mode, root];
        client_is_focused_input(&fields, "%1")
    }

    fn would_accept_without(fields: &[&str], pane: &str, blocked: &str) -> bool {
        let flags = fields[0]
            .split(',')
            .filter(|flag| *flag != blocked && !flag.is_empty())
            .collect::<Vec<_>>()
            .join(",");
        let mut stripped = fields.to_vec();
        stripped[0] = &flags;
        client_is_focused_input(&stripped, pane)
    }

    fn split_row(line: &str) -> Vec<&str> {
        let fields: Vec<&str> = line.split('\t').collect();
        assert_eq!(fields.len(), 8, "{line}");
        fields
    }

    fn install_focus(server: &Server) {
        server.must(&["set-option", "-s", "focus-events", "on"]);
        for (name, body) in focus_hooks() {
            server.must(&["set-hook", "-g", name, &body]);
        }
    }

    fn report(client: &mut PtyClient, server: &Server, tty: &str, event: &str) {
        client.write_all(if event == "in" { b"\x1b[I" } else { b"\x1b[O" });
        let name = focus_option(tty);
        let suffix = format!(":{event}");
        harness::wait_until(
            || client.drain(),
            || option(server, &name).trim().ends_with(&suffix),
            || format!("focus {event} was not recorded\n{}", options(server)),
        );
    }

    fn write_focus(client: &mut PtyClient, event: &str) {
        client.write_all(if event == "in" { b"\x1b[I" } else { b"\x1b[O" });
    }

    fn wait_focus(
        first: &mut PtyClient,
        second: &mut PtyClient,
        server: &Server,
        tty: &str,
        event: &str,
    ) {
        let name = focus_option(tty);
        let suffix = format!(":{event}");
        harness::wait_until(
            || {
                first.drain();
                second.drain();
            },
            || option(server, &name).trim().ends_with(&suffix),
            || options(server),
        );
    }

    struct ControlInfo {
        tty: String,
        identity: String,
    }

    fn control_client(server: &Server, pid: u32) -> ControlInfo {
        let pid = pid.to_string();
        for line in server
            .tmux(&[
                "list-clients",
                "-F",
                "#{client_pid}\t#{client_tty}\t#{client_pid}:#{client_created}",
            ])
            .stdout
            .lines()
        {
            let mut parts = line.split('\t');
            let (Some(client_pid), Some(tty), Some(identity)) =
                (parts.next(), parts.next(), parts.next())
            else {
                continue;
            };
            if client_pid == pid {
                return ControlInfo {
                    tty: tty.to_string(),
                    identity: identity.to_string(),
                };
            }
        }
        panic!(
            "control client {pid} is not attached\n{}",
            server.tmux(&["list-clients"]).stdout
        );
    }

    fn client_row(server: &Server, pid: u32) -> String {
        client_line(server, pid).unwrap_or_else(|| {
            panic!(
                "client {pid} has no row\n{}",
                server.tmux(&["list-clients"]).stdout
            )
        })
    }

    fn client_line(server: &Server, pid: u32) -> Option<String> {
        let pid = pid.to_string();
        let listed = server.must(&[
            "list-clients",
            "-F",
            &format!("#{{client_pid}}\t{}", client_format()),
        ]);
        for line in listed.stdout.lines() {
            let (client_pid, rest) = line.split_once('\t')?;
            if client_pid == pid {
                return Some(rest.to_string());
            }
        }
        None
    }

    fn client_flags(server: &Server, tty: &str) -> String {
        for line in server
            .tmux(&["list-clients", "-F", "#{client_tty}\t#{client_flags}"])
            .stdout
            .lines()
        {
            let mut parts = line.split('\t');
            if parts.next() == Some(tty) {
                return parts.next().unwrap_or("").to_string();
            }
        }
        String::new()
    }

    fn client_ttys(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-clients", "-F", "#{client_tty}"])
            .stdout
            .lines()
            .map(|line| line.to_string())
            .collect()
    }

    fn focus_option(tty: &str) -> String {
        format!("{FOCUS_PREFIX}{tty}")
    }

    fn option(server: &Server, name: &str) -> String {
        server.tmux(&["show-options", "-sqv", name]).stdout
    }

    fn options(server: &Server) -> String {
        server.tmux(&["show-options", "-s"]).stdout
    }

    fn global_value(server: &Server, name: &str) -> String {
        server
            .must(&["show-options", "-gv", name])
            .stdout
            .trim()
            .to_string()
    }

    fn native_bells(server: &Server) -> (String, String, String) {
        (
            global_value(server, "bell-action"),
            global_value(server, "visual-bell"),
            global_value(server, "monitor-bell"),
        )
    }

    fn line(stdout: &str) -> String {
        stdout.strip_suffix('\n').unwrap_or(stdout).to_string()
    }
}
