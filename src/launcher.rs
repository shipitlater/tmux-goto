//! Open the centered picker modal on the caller's pane.
//!
//! The key binding is a shell command. `new-pane` then execs the Rust binary
//! directly, with the caller's client, session, window, and pane as argv.
//! A focused input pane has its bell cleared in that same tmux command, before
//! the modal takes the client. An ambiguous focus leaves every bell in place.

use std::path::Path;

use crate::bell::BELL_PREFIX;
use crate::focus;
use crate::tmux::{self, Error};

/// `(width, height, x, y)` for a centered modal pane.
///
/// Width is 120 columns when the window is wider than 150, otherwise 80% of
/// the window. Height is 65% of the window.
pub fn modal_geometry(window_width: i32, window_height: i32) -> (i32, i32, i32, i32) {
    let pane_width = if window_width > 150 {
        120
    } else {
        window_width * 80 / 100
    };
    let pane_height = window_height * 65 / 100;
    let pos_x = (window_width - pane_width) / 2;
    let pos_y = (window_height - pane_height) / 2;
    (pane_width, pane_height, pos_x, pos_y)
}

/// Shell command that runs `open`. The path may contain spaces or quotes.
///
/// `#` is not doubled here. Callers that store the command in tmux double
/// literal hashes, then append the formats that must still expand.
pub fn open_shell_command(binary: &Path) -> Result<String, Error> {
    Ok(format!("{} open", tmux::shell_quote(path_str(binary)?)))
}

/// Binding stored for the prefix key.
///
/// The binary and `open` are shell-quoted, then `#` is doubled. The four
/// caller formats are appended after that doubling so one format pass expands
/// them and leaves a literal `#` in the path.
pub fn binding_command(binary: &Path) -> Result<String, Error> {
    let mut command = open_shell_command(binary)?.replace('#', "##");
    command.push_str(" #{q/s:client_tty} #{q/s:session_id} #{q/s:window_id} #{q/s:pane_id}");
    Ok(command)
}

/// Capture the caller, clear a focused bell, and open the modal picker.
///
/// `context` is client, session, window, pane captured by the binding. Without
/// it, the current client is read before the modal exists.
pub fn open_picker(
    socket_path: &str,
    binary: &Path,
    context: Option<&[String; 4]>,
) -> Result<(), Error> {
    let binary = path_str(binary)?.to_string();
    let (client, session, window, pane, width, height) = capture_context(socket_path, context)?;
    let (pane_width, pane_height, pos_x, pos_y) = modal_geometry(width, height);
    let mut args = Vec::new();
    if focus::pane_has_focused_client(socket_path, &pane) {
        args.extend([
            "set-option".to_string(),
            "-suq".to_string(),
            format!("{BELL_PREFIX}{pane}"),
            ";".to_string(),
        ]);
    }
    args.extend([
        "new-pane".to_string(),
        "-O".to_string(),
        "-K".to_string(),
        "-C".to_string(),
        "-s".to_string(),
        "default".to_string(),
        "-B".to_string(),
        "single".to_string(),
        "-x".to_string(),
        pane_width.to_string(),
        "-y".to_string(),
        pane_height.to_string(),
        "-X".to_string(),
        pos_x.to_string(),
        "-Y".to_string(),
        pos_y.to_string(),
        "-P".to_string(),
        "-F".to_string(),
        "#{pane_id}".to_string(),
        "-t".to_string(),
        pane.clone(),
        "--".to_string(),
        binary,
        "--socket".to_string(),
        socket_path.to_string(),
        "--client".to_string(),
        client,
        "--session".to_string(),
        session,
        "--window".to_string(),
        window,
        "--pane".to_string(),
        pane,
    ]);
    let created = tmux::run(socket_path, args)?;
    if !created.success() {
        return Err(Error::failed(detail_or(
            &created.stderr,
            "cannot open the picker",
        )));
    }
    let modal = created
        .stdout
        .trim()
        .lines()
        .last()
        .unwrap_or("")
        .to_string();
    if !modal.starts_with('%') {
        return Err(Error::failed("cannot open the picker"));
    }
    let remain = tmux::run(
        socket_path,
        [
            "set-option",
            "-p",
            "-t",
            modal.as_str(),
            "remain-on-exit",
            "off",
        ],
    )?;
    if !remain.success() {
        return Err(Error::failed(detail_or(
            &remain.stderr,
            "cannot set remain-on-exit",
        )));
    }
    Ok(())
}

fn capture_context(
    socket_path: &str,
    context: Option<&[String; 4]>,
) -> Result<(String, String, String, String, i32, i32), Error> {
    let mut args = vec!["display-message".to_string(), "-p".to_string()];
    if let Some(context) = context {
        args.push("-t".to_string());
        args.push(format!("{}:{}.{}", context[1], context[2], context[3]));
    }
    args.push(
        "#{client_tty}\u{1f}#{session_id}\u{1f}#{window_id}\u{1f}#{pane_id}\u{1f}#{window_width}\u{1f}#{window_height}"
            .to_string(),
    );
    let result = tmux::run(socket_path, args)?;
    if !result.success() {
        return Err(Error::failed(detail_or(
            &result.stderr,
            "cannot capture the client context",
        )));
    }
    let text = result.stdout.strip_suffix('\n').unwrap_or(&result.stdout);
    let parts: Vec<&str> = text.split('\u{1f}').collect();
    if parts.len() != 6 {
        return Err(Error::failed("cannot capture the client context"));
    }
    let mut client = parts[0].to_string();
    let session = parts[1].to_string();
    let window = parts[2].to_string();
    let pane = parts[3].to_string();
    if let Some(context) = context {
        if (session.as_str(), window.as_str(), pane.as_str())
            != (
                context[1].as_str(),
                context[2].as_str(),
                context[3].as_str(),
            )
        {
            return Err(Error::failed("the picker caller's pane no longer exists"));
        }
        client = context[0].clone();
    }
    if !is_ascii_digits(parts[4]) || !is_ascii_digits(parts[5]) || pane.is_empty() {
        return Err(Error::failed("cannot capture the client context"));
    }
    let width = parts[4]
        .parse::<i32>()
        .map_err(|_| Error::failed("cannot capture the client context"))?;
    let height = parts[5]
        .parse::<i32>()
        .map_err(|_| Error::failed("cannot capture the client context"))?;
    Ok((client, session, window, pane, width, height))
}

fn path_str(path: &Path) -> Result<&str, Error> {
    path.to_str()
        .ok_or_else(|| Error::failed("plugin binary path is not valid UTF-8"))
}

fn is_ascii_digits(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())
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
    use super::{binding_command, modal_geometry, open_shell_command};
    use crate::bell::BELL_PREFIX;
    use crate::focus::FOCUS_PREFIX;
    use crate::tmux::harness::{self, debug_binary, Server};
    use crate::tmux::{self, shell_quote};
    use std::path::Path;
    use std::process::Command;
    use std::thread;
    use std::time::Duration;

    #[test]
    fn geometry_uses_120_only_above_150() {
        assert_eq!(modal_geometry(151, 40).0, 120);
        assert_eq!(modal_geometry(151, 40).1, 26);
        assert_eq!(modal_geometry(150, 40).0, 120);
        assert_eq!(modal_geometry(149, 40).0, 119);
        assert_eq!(modal_geometry(200, 40), (120, 26, 40, 7));
        assert_eq!(modal_geometry(100, 40), (80, 26, 10, 7));
    }

    #[test]
    fn open_command_quotes_spaces_and_quotes() {
        let path = "/tmp/plugin \"dir\"/it's/tmux-goto";
        let command = open_shell_command(Path::new(path)).unwrap();
        assert_eq!(
            tmux::split_words(&command).unwrap(),
            vec![path.to_string(), "open".to_string()]
        );
    }

    #[test]
    fn binding_doubles_literal_hashes_and_appends_live_formats() {
        let path = "/tmp/plugin ' \" #{pid} ##{pid}/bin/tmux-goto";
        let command = binding_command(Path::new(path)).unwrap();
        let expected = format!(
            "{} open #{{q/s:client_tty}} #{{q/s:session_id}} #{{q/s:window_id}} #{{q/s:pane_id}}",
            shell_quote(path).replace('#', "##")
        );
        assert_eq!(command, expected);
        assert!(command.contains("##{pid}"));
        assert!(command.contains("#{q/s:client_tty}"));
        assert!(!command.contains("##{q/s:client_tty}"));
    }

    #[test]
    fn modal_uses_direct_argv_geometry_and_the_original_client() {
        let server = Server::new();
        server.must(&["set-option", "-g", "remain-on-exit", "on"]);
        server.must(&["set-option", "-w", "pane-border-lines", "double"]);
        server.must(&["set-option", "-w", "window-style", "bg=red"]);
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        let session = server.display("alpha:", "#{session_id}");
        let window = server.display("alpha:0", "#{window_id}");

        client.resize(40, 200);
        server.must(&["refresh-client", "-S", "-t", &tty]);
        harness::wait_until(
            || client.drain(),
            || {
                server
                    .display("alpha:", "#{window_width}")
                    .parse::<i32>()
                    .unwrap_or(0)
                    > 150
            },
            || server.display("alpha:", "#{window_width} #{window_height}"),
        );
        let (width, height) = window_size(&server);
        let opened = server.goto(&["open", &tty, &session, &window, &pane]);
        assert_eq!(opened.code, 0, "{}", opened.stderr);
        assert!(opened.stdout.is_empty(), "{}", opened.stdout);
        let modal = server.wait_modal();
        assert_modal_box(&server, &modal, width, height);
        assert_direct_argv(&server, &modal, &tty, &pane);
        let options = server.must(&["show-options", "-p", "-t", &modal]).stdout;
        assert!(options.contains("pane-border-lines single\n"), "{options}");
        assert!(options.contains("window-style default\n"), "{options}");
        assert_eq!(
            server
                .must(&["show-options", "-pv", "-t", &modal, "remain-on-exit"])
                .stdout,
            "off\n"
        );
        let frame = server.capture_until(&modal, "j/k: row");
        assert!(frame.contains("j/k: row"), "{frame}");

        server.must(&["send-keys", "-t", &modal, "q"]);
        wait_closed(&server, &mut client, &modal);
        client.resize(40, 100);
        server.must(&["refresh-client", "-S", "-t", &tty]);
        harness::wait_until(
            || client.drain(),
            || {
                server
                    .display("alpha:", "#{window_width}")
                    .parse::<i32>()
                    .unwrap_or(0)
                    <= 150
            },
            || server.display("alpha:", "#{window_width} #{window_height}"),
        );
        let (width, height) = window_size(&server);
        assert!(width <= 150, "{width}");
        let opened = server.goto(&["open", &tty, &session, &window, &pane]);
        assert_eq!(opened.code, 0, "{}", opened.stderr);
        let modal = server.wait_modal();
        assert_modal_box(&server, &modal, width, height);
        assert_direct_argv(&server, &modal, &tty, &pane);
        drop(client);
    }

    #[test]
    fn open_rejects_a_caller_pane_that_is_gone() {
        let server = Server::new();
        let session = server.display("alpha:", "#{session_id}");
        let window = server.display("alpha:0", "#{window_id}");
        let opened = server.goto(&["open", "/dev/tty", &session, &window, "%999"]);
        assert_eq!(opened.code, 1, "{}", opened.stderr);
        assert!(opened.stdout.is_empty(), "{}", opened.stdout);
        assert!(
            opened.stderr.contains("no longer exists") || opened.stderr.contains("cannot capture"),
            "{}",
            opened.stderr
        );
        assert!(no_modal(&server));
    }

    #[test]
    fn focused_origin_bell_is_cleared_and_ambiguous_focus_keeps_bells() {
        let server = Server::new();
        server.must(&["set-option", "-g", "@goto-bell-sound", "off"]);
        server.must(&["set-option", "-s", "focus-events", "on"]);
        let installed = server.goto(&["install"]);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        let other = server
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
            .stdout
            .trim()
            .to_string();
        let mut client = server.pty(&["attach", "-t", "alpha"]);
        let (tty, pane) = client.wait_for_client(&server);
        let origin = format!("{BELL_PREFIX}{pane}");
        let other_bell = format!("{BELL_PREFIX}{other}");

        set_bell(&server, &origin);
        set_bell(&server, &other_bell);
        let opened = server.goto(&["open"]);
        assert_eq!(opened.code, 0, "{}", opened.stderr);
        assert!(opened.stdout.is_empty(), "{}", opened.stdout);
        let modal = server.wait_modal();
        assert_eq!(option(&server, &origin), "1");
        assert_eq!(option(&server, &other_bell), "1");
        quit_modal(&server, &mut client, &modal);

        client.write_all(b"\x1b[I");
        let focus = format!("{FOCUS_PREFIX}{tty}");
        harness::wait_until(
            || client.drain(),
            || option(&server, &focus).ends_with(":in"),
            || option(&server, &focus),
        );
        set_bell(&server, &origin);
        set_bell(&server, &other_bell);
        client.write_all(b"\x02\t");
        let modal = server.wait_modal();
        assert_eq!(option(&server, &origin), "");
        assert_eq!(option(&server, &other_bell), "1");
        let frame = server.capture_until(&modal, "j/k: row");
        assert!(!frame.contains("Bell: pending"), "{frame}");
        quit_modal(&server, &mut client, &modal);

        server.must(&["set-option", "-s", "focus-events", "off"]);
        set_bell(&server, &origin);
        let opened = server.goto(&["open"]);
        assert_eq!(opened.code, 0, "{}", opened.stderr);
        let modal = server.wait_modal();
        assert_eq!(option(&server, &origin), "1");
        assert_eq!(option(&server, &other_bell), "1");
        quit_modal(&server, &mut client, &modal);
        drop(client);
    }

    fn window_size(server: &Server) -> (i32, i32) {
        let text = server.display("alpha:", "#{window_width} #{window_height}");
        let mut parts = text.split_whitespace();
        let width = parts.next().unwrap().parse().unwrap();
        let height = parts.next().unwrap().parse().unwrap();
        (width, height)
    }

    fn assert_modal_box(server: &Server, modal: &str, width: i32, height: i32) {
        let text = server.display(
            modal,
            "#{pane_modal_flag} #{pane_width} #{pane_height} #{pane_left} #{pane_top}",
        );
        let mut parts = text.split_whitespace();
        assert_eq!(parts.next(), Some("1"), "{text}");
        let pane_width: i32 = parts.next().unwrap().parse().unwrap();
        let pane_height: i32 = parts.next().unwrap().parse().unwrap();
        let pane_left: i32 = parts.next().unwrap().parse().unwrap();
        let pane_top: i32 = parts.next().unwrap().parse().unwrap();
        assert_eq!(
            (pane_width + 2, pane_height + 2, pane_left - 1, pane_top - 1),
            modal_geometry(width, height),
            "{text}"
        );
    }

    fn assert_direct_argv(server: &Server, modal: &str, tty: &str, pane: &str) {
        let binary = debug_binary();
        let binary = binary.to_str().expect("utf-8 binary");
        harness::wait_until(
            || {},
            || server.display(modal, "#{pane_current_command}") == "tmux-goto",
            || server.display(modal, "#{pane_current_command} #{pane_pid}"),
        );
        let pid = server.display(modal, "#{pane_pid}");
        let args = process_command(&pid);
        assert!(args.contains(binary), "{args}");
        assert!(args.contains("--socket"), "{args}");
        assert!(args.contains(tty), "{args}");
        assert!(args.contains(pane), "{args}");
        assert!(args.contains("--pane"), "{args}");
        assert!(!args.contains("tmux-goto.py"), "{args}");
        assert!(!args.contains(" -B "), "{args}");
        assert!(!args.contains("sh -c"), "{args}");
    }

    fn process_command(pid: &str) -> String {
        let output = Command::new("ps")
            .args(["-p", pid, "-o", "command="])
            .output()
            .expect("ps");
        String::from_utf8_lossy(&output.stdout).into_owned()
    }

    fn set_bell(server: &Server, option: &str) {
        server.must(&["set-option", "-s", option, "1"]);
    }

    fn option(server: &Server, name: &str) -> String {
        server
            .tmux(&["show-options", "-sqv", name])
            .stdout
            .trim()
            .to_string()
    }

    fn quit_modal(server: &Server, client: &mut harness::PtyClient, modal: &str) {
        server.capture_until(modal, "j/k: row");
        server.must(&["send-keys", "-t", modal, "q"]);
        wait_closed(server, client, modal);
    }

    fn wait_closed(server: &Server, client: &mut harness::PtyClient, modal: &str) {
        harness::wait_until(
            || client.drain(),
            || !pane_ids(server).iter().any(|id| id == modal),
            || format!("modal {modal} stayed open\n{}", pane_ids(server).join(" ")),
        );
    }

    fn pane_ids(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-panes", "-a", "-F", "#{pane_id}"])
            .stdout
            .split_whitespace()
            .map(str::to_string)
            .collect()
    }

    fn no_modal(server: &Server) -> bool {
        thread::sleep(Duration::from_millis(200));
        server
            .tmux(&["list-panes", "-a", "-F", "#{pane_modal_flag}"])
            .stdout
            .lines()
            .all(|line| line.trim() != "1")
    }
}
