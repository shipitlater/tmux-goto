//! Socket-fixed tmux commands.
//!
//! Each command passes its socket as `-S` and runs `tmux` with an argument
//! vector. This module does not start a shell and does not accept a shell
//! command string. A worker guard keeps the server PID check and the
//! following commands in one tmux command queue.

use std::cell::RefCell;
use std::io;
use std::marker::PhantomData;
use std::path::Path;
use std::process::{Command, ExitStatus, Stdio};

use crate::config::{self, ConfigError, NameSettings};
use crate::tree::{Node, NodeKind, RawPaneRecord};

const TOTAL_FIELDS: usize = 19;
const SERVER_ACCEPTED: &str = "tmux-goto: worker server accepted";

thread_local! {
    static WORKER_SERVER: RefCell<Vec<(String, String)>> = RefCell::new(Vec::new());
}

/// A tmux command or connection context could not be used.
#[derive(Debug)]
pub enum Error {
    /// `tmux` could not be started. This is distinct from a process that ran
    /// and returned a status.
    Spawn(io::Error),
    /// The socket, command, or response could not be used.
    Failed(String),
    /// Raw mode cancelled the in-flight command. The owned child was reaped
    /// and the terminal was restored once. The UI process exit code is 0.
    Cancelled,
}

impl Error {
    pub(crate) fn failed(message: impl Into<String>) -> Self {
        Error::Failed(message.into())
    }

    /// Picker process exit code for a UI failure.
    ///
    /// Cancellation is 0. A spawn or command failure is 1. This is not the
    /// child status carried by [`Output::code`](Output::code).
    pub fn exit_code(&self) -> i32 {
        match self {
            Error::Cancelled => 0,
            Error::Spawn(_) | Error::Failed(_) => 1,
        }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Spawn(err) => write!(f, "failed to start tmux: {err}"),
            Error::Failed(message) => f.write_str(message),
            Error::Cancelled => f.write_str("cancelled"),
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Error::Spawn(err) => Some(err),
            Error::Failed(_) | Error::Cancelled => None,
        }
    }
}

impl From<ConfigError> for Error {
    fn from(err: ConfigError) -> Self {
        Error::Failed(err.to_string())
    }
}

/// Captured output from one synchronous `tmux` invocation.
#[derive(Debug)]
pub struct Output {
    pub status: ExitStatus,
    pub stdout: String,
    pub stderr: String,
}

impl Output {
    /// Process exit status: zero or positive for exit, negative for a signal.
    pub fn code(&self) -> i32 {
        exit_code(&self.status)
    }

    pub fn success(&self) -> bool {
        self.code() == 0
    }
}

/// One live storage location and its unformatted current value.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RenameTarget {
    pub scope: NodeKind,
    pub target_id: String,
    pub option: String,
    pub label: String,
    pub value: String,
}

/// Restores the previous worker server when dropped, including on panic.
///
/// The pin lives in thread-local storage, so the guard cannot move to another
/// thread. Drop pops the stack on the thread that created it.
#[must_use = "dropping the guard restores the previous worker server"]
pub struct WorkerGuard {
    active: bool,
    _not_send: PhantomData<*const ()>,
}

impl Drop for WorkerGuard {
    fn drop(&mut self) {
        if self.active {
            self.active = false;
            WORKER_SERVER.with(|stack| {
                stack.borrow_mut().pop();
            });
        }
    }
}

/// Quote one string as a POSIX shell single-quoted word.
pub fn shell_quote(value: &str) -> String {
    let mut quoted = String::with_capacity(value.len() + 2);
    quoted.push('\'');
    quoted.push_str(&value.replace('\'', "'\\''"));
    quoted.push('\'');
    quoted
}

/// Quote one argument for tmux's command parser, not for a shell.
///
/// Double quotes still expand `$` and a leading `~`. A raw newline also
/// consumes following whitespace, so those characters are escaped.
/// Plugin binary path as text, for quoting into stored commands.
pub(crate) fn path_str(path: &Path) -> Result<&str, Error> {
    path.to_str()
        .ok_or_else(|| Error::failed("plugin binary path is not valid UTF-8"))
}

pub fn tmux_quote(value: &str) -> String {
    let mut quoted = String::with_capacity(value.len() + 2);
    quoted.push('"');
    for ch in value.chars() {
        match ch {
            '\\' => quoted.push_str("\\\\"),
            '"' => quoted.push_str("\\\""),
            '$' => quoted.push_str("\\$"),
            '~' => quoted.push_str("\\~"),
            '\n' => quoted.push_str("\\n"),
            other => quoted.push(other),
        }
    }
    quoted.push('"');
    quoted
}

/// Return the socket from `TMUX` by removing the trailing pid and index.
///
/// The socket itself may contain commas, spaces, and quotes. Only the last
/// two comma-separated fields are removed.
pub fn socket_from_environ(tmux_env: &str) -> Result<String, Error> {
    if tmux_env.is_empty() {
        return Err(Error::failed("TMUX is not set; run this inside tmux"));
    }
    if tmux_env.matches(',').count() < 2 {
        return Err(Error::failed("cannot parse the tmux socket from TMUX"));
    }
    let (rest, index) = tmux_env.rsplit_once(',').expect("comma count was checked");
    let (socket_path, pid) = rest.rsplit_once(',').expect("comma count was checked");
    if socket_path.is_empty() || pid.is_empty() || index.is_empty() {
        return Err(Error::failed("cannot parse the tmux socket from TMUX"));
    }
    Ok(socket_path.to_string())
}

/// Capture the socket and server PID supplied by the invoking tmux server.
pub fn server_identity_from_environ() -> Result<(String, String), Error> {
    let tmux_env = std::env::var("TMUX").unwrap_or_default();
    let socket_path = socket_from_environ(&tmux_env)?;
    let mut fields = tmux_env.rsplitn(3, ',');
    let _index = fields.next();
    let server_pid = fields.next().unwrap_or("");
    if server_pid.is_empty() || !server_pid.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(Error::failed("cannot parse the tmux server PID from TMUX"));
    }
    Ok((socket_path, server_pid.to_string()))
}

/// Read the server PID when the caller has no matching `TMUX` value.
///
/// The command is `display-message -p '#{pid}'`. A non-zero status or a value
/// that is not decimal digits fails with the tmux stderr text, or `cannot
/// read the tmux server PID` when that text is empty.
pub fn read_server_pid(socket_path: &str) -> Result<String, Error> {
    let result = run(socket_path, ["display-message", "-p", "#{pid}"])?;
    let pid = result.stdout.trim();
    if result.success() && !pid.is_empty() && pid.bytes().all(|byte| byte.is_ascii_digit()) {
        return Ok(pid.to_string());
    }
    Err(Error::failed(stderr_detail(
        &result.stderr,
        "cannot read the tmux server PID",
    )))
}

/// Message shown when the selected row is gone before the client switches.
pub const MISSING_TARGET_MESSAGE: &str = "The move target no longer exists.";
/// Message shown when the target still exists but `switch-client` fails.
pub const SWITCH_FAILED_MESSAGE: &str = "Could not move to the selected pane.";

/// Set the picker pane border text on the given socket.
pub fn set_picker_border(socket_path: &str, pane_id: &str) -> Result<(), Error> {
    let result = run(
        socket_path,
        [
            "set-option",
            "-p",
            "-t",
            pane_id,
            "pane-border-format",
            "tmux Go to",
        ],
    )?;
    if !result.success() {
        return Err(Error::failed(stderr_detail(
            &result.stderr,
            "cannot set the picker border",
        )));
    }
    Ok(())
}

/// Return the live pane id for `target`, or empty when tmux rejects it.
pub fn target_pane_id(socket_path: &str, target: &str) -> Result<String, Error> {
    let result = run(
        socket_path,
        ["display-message", "-p", "-t", target, "#{pane_id}"],
    )?;
    if !result.success() {
        return Ok(String::new());
    }
    Ok(result.stdout.trim().to_string())
}

/// Show one message on a client. The text is an argument, not a shell command.
pub fn display_client_message(
    socket_path: &str,
    client_tty: &str,
    message: &str,
) -> Result<(), Error> {
    let _result = run(socket_path, ["display-message", "-c", client_tty, message])?;
    Ok(())
}

/// Close the picker and move its client on the captured server.
///
/// Call [`crate::ui::terminal::Terminal::begin_handoff`] first so the tty is
/// restored, picker stdin is not watched, and `SIGHUP` is ignored by this
/// process and by the tmux children spawned here. Each command is waited for
/// through the shared runner. A vanished target returns `Ok(1)`.
pub fn queue_picker_handoff(
    socket_path: &str,
    picker_pane_id: &str,
    client_tty: &str,
    target: &str,
    expected_pane_id: &str,
    server_pid: &str,
) -> Result<i32, Error> {
    let _guard = guard_worker_server(socket_path, server_pid);
    crate::hooks::ensure_picker_close_hook(socket_path)?;
    let live_pane = target_pane_id(socket_path, target)?;
    let wanted = wanted_pane_id(expected_pane_id, target);
    let valid = !live_pane.is_empty() && (wanted.is_empty() || live_pane == wanted);
    if !valid {
        display_client_message(socket_path, client_tty, MISSING_TARGET_MESSAGE)?;
    }
    let zoom = run(
        socket_path,
        [
            "display-message",
            "-p",
            "-t",
            target,
            "#{window_zoomed_flag}",
        ],
    )?;
    let was_zoomed = zoom.success() && zoom.stdout.trim() == "1";
    if !picker_pane_id.is_empty() {
        let closed = run(
            socket_path,
            [
                "set-hook",
                "-R",
                "-t",
                picker_pane_id,
                crate::bell::CLOSE_REQUEST,
            ],
        )?;
        if !closed.success() {
            return Ok(1);
        }
    }
    if !valid {
        return Ok(1);
    }
    let switched = run(
        socket_path,
        ["switch-client", "-Z", "-c", client_tty, "-t", target],
    )?;
    if !switched.success() {
        let live_after = target_pane_id(socket_path, target)?;
        let message = if !live_after.is_empty() && (wanted.is_empty() || live_after == wanted) {
            SWITCH_FAILED_MESSAGE
        } else {
            MISSING_TARGET_MESSAGE
        };
        display_client_message(socket_path, client_tty, message)?;
        return Ok(0);
    }
    if was_zoomed {
        let condition = format!(
            "#{{&&:#{{==:#{{pane_id}},{live_pane}}},#{{pane_active}},#{{>:#{{window_active_clients}},0}},#{{!=:#{{window_zoomed_flag}},1}}}}"
        );
        let command = format!("resize-pane -Z -t {}", tmux_quote(target));
        let _zoomed = run(
            socket_path,
            ["if-shell", "-F", "-t", target, &condition, &command],
        )?;
    }
    Ok(0)
}

fn wanted_pane_id(expected: &str, target: &str) -> String {
    let wanted = if expected.is_empty() {
        target.rsplit('.').next().unwrap_or("").to_string()
    } else {
        expected.to_string()
    };
    if is_pane_id(&wanted) {
        wanted
    } else {
        String::new()
    }
}

pub(crate) fn is_pane_id(value: &str) -> bool {
    let Some(digits) = value.strip_prefix('%') else {
        return false;
    };
    !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit())
}

/// Keep later commands on the server that created a delayed plugin job.
///
/// Commands for this socket run inside `if-shell -F '#{==:#{pid},...}'`, so a
/// replacement server at the same socket is not modified. Dropping the guard
/// restores the previous server, including when the guarded work panics.
pub fn guard_worker_server(socket_path: &str, server_pid: &str) -> WorkerGuard {
    WORKER_SERVER.with(|stack| {
        stack
            .borrow_mut()
            .push((socket_path.to_string(), server_pid.to_string()));
    });
    WorkerGuard {
        active: true,
        _not_send: PhantomData,
    }
}

/// Run one tmux argv command with `-S socket_path`.
///
/// The returned output contains the child stdout, stderr, and exit status.
/// A non-zero status is still [`Ok`]. [`Error::Spawn`] means `tmux` was not
/// started. Stdin is not forwarded. This does not start a shell.
///
/// When a raw-mode [`Terminal`](crate::ui::terminal::Terminal) is active on
/// this thread, the child is spawned and waited with that terminal's poll.
/// One request runs at a time. Cancellation reaps the child, restores the
/// terminal once, and returns [`Error::Cancelled`]. Callers that are not in
/// raw mode still block in `Command::output` and see the same output fields.
pub fn run<I, S>(socket_path: &str, args: I) -> Result<Output, Error>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let args: Vec<String> = args
        .into_iter()
        .map(|arg| arg.as_ref().to_string())
        .collect();
    let guarded = worker_for(socket_path);
    let command = match &guarded {
        Some((_, pid)) => guarded_command(pid, &args),
        None => args,
    };
    let output = if crate::ui::terminal::session_active() {
        let mut child = tmux_command(socket_path);
        child.args(&command);
        crate::ui::terminal::drive_current(child)?
    } else {
        let child = tmux_command(socket_path)
            .args(&command)
            .output()
            .map_err(Error::Spawn)?;
        Output {
            status: child.status,
            stdout: decode_output(child.stdout, "stdout")?,
            stderr: decode_output(child.stderr, "stderr")?,
        }
    };
    if guarded.is_some() {
        return finish_guarded(output.status, output.stdout, output.stderr);
    }
    Ok(output)
}

/// Build the list-panes format for the name options fixed at picker start.
///
/// `O/w` and `O/p` read only the local window and pane tables. Option values
/// are inserted as literal text, not through `E:`. An empty option leaves
/// the custom-name field empty.
pub fn list_panes_format(window_option: &str, pane_option: &str) -> Result<String, ConfigError> {
    let window_name = local_name_format("w", window_option)?;
    let pane_name = local_name_format("p", pane_option)?;
    Ok([
        "#{q/s:session_id}",
        "#{q/s:session_name}",
        "#{q/s:session_windows}",
        "#{q/s:window_id}",
        "#{q/s:window_index}",
        "''#{q/s:window_name}",
        "#{q/s:window_active}",
        "#{q/s:pane_id}",
        "#{q/s:pane_index}",
        "''#{q/s:pane_title}",
        "''#{q/s:pane_current_command}",
        "''#{q/s:pane_current_path}",
        "#{q/s:pane_active}",
        "#{q/s:pane_modal_flag}",
        "''#{q/s:window_modal_pane}",
        window_name.as_str(),
        pane_name.as_str(),
        "#{q/s:pane_zoomed_flag}",
        "#{q/s:pane_synchronized}",
    ]
    .join(" "))
}

/// Return `list-panes -a` output for this picker's format.
pub fn read_list_panes(socket_path: &str, pane_format: &str) -> Result<String, Error> {
    let result = run(socket_path, ["list-panes", "-a", "-F", pane_format])?;
    if !result.success() {
        return Err(Error::failed(format!(
            "tmux list-panes failed (code {}): {}",
            result.code(),
            result.stderr.trim()
        )));
    }
    Ok(result.stdout)
}

/// Parse list-panes output into raw pane records.
///
/// The whole response is split with the same rules as
/// `shlex.split(text, comments=False, posix=True)`. Records are groups of
/// 19 fields. The picker pane is omitted. The original pane stays active in
/// every session where its window is linked, and only the calling session
/// treats that window as active.
pub fn parse_raw_records(
    stdout: &str,
    picker_pane_id: &str,
    orig_session_id: &str,
    orig_window_id: &str,
    orig_pane_id: &str,
) -> Result<Vec<RawPaneRecord>, Error> {
    let tokens = split_words(stdout)?;
    if tokens.len() % TOTAL_FIELDS != 0 {
        return Err(Error::failed(format!(
            "Output token count ({}) is not a multiple of the expected field count ({TOTAL_FIELDS}).",
            tokens.len()
        )));
    }
    let mut records = Vec::with_capacity(tokens.len() / TOTAL_FIELDS);
    for chunk in tokens.chunks(TOTAL_FIELDS) {
        let mut record = record_from_fields(chunk)?;
        if !picker_pane_id.is_empty() && record.pane_id == picker_pane_id {
            continue;
        }
        if !orig_window_id.is_empty() && record.window_id == orig_window_id {
            record.pane_active = if record.pane_id == orig_pane_id { 1 } else { 0 };
            if record.session_id == orig_session_id {
                record.window_active = 1;
            }
        }
        records.push(record);
    }
    Ok(records)
}

/// Read pane metadata and the local names configured for this picker start.
///
/// Option keys are read only when `name_settings` is omitted. A caller that
/// already captured them passes that snapshot again after rename.
pub fn load_pane_records(
    socket_path: &str,
    picker_pane_id: &str,
    orig_session_id: &str,
    orig_window_id: &str,
    orig_pane_id: &str,
    name_settings: Option<&NameSettings>,
) -> Result<Vec<RawPaneRecord>, Error> {
    let loaded;
    let names = match name_settings {
        Some(names) => names,
        None => {
            loaded = config::load_name_settings(socket_path)?;
            &loaded
        }
    };
    let pane_format = list_panes_format(&names.window_option, &names.pane_option)?;
    parse_raw_records(
        &read_list_panes(socket_path, &pane_format)?,
        picker_pane_id,
        orig_session_id,
        orig_window_id,
        orig_pane_id,
    )
}

/// Read the actual name storage, without inheriting a parent option.
pub fn read_rename_target(
    socket_path: &str,
    node: &Node,
    names: &NameSettings,
) -> Result<RenameTarget, Error> {
    let (target_id, option, label, args) = match node.key.kind() {
        NodeKind::Session => {
            let target = format!("{}:", node.session_id);
            let args = vec![
                "display-message".to_string(),
                "-p".to_string(),
                "-t".to_string(),
                target,
                "#{session_name}".to_string(),
            ];
            (
                node.session_id.clone(),
                String::new(),
                "Session name".to_string(),
                args,
            )
        }
        NodeKind::Window => {
            let option = names.window_option.clone();
            let label = if option.is_empty() {
                "Window name".to_string()
            } else {
                format!("Window option {option}")
            };
            let args = if option.is_empty() {
                vec![
                    "display-message".to_string(),
                    "-p".to_string(),
                    "-t".to_string(),
                    node.window_id.clone(),
                    "#{window_name}".to_string(),
                ]
            } else {
                vec![
                    "show-options".to_string(),
                    "-wqv".to_string(),
                    "-t".to_string(),
                    node.window_id.clone(),
                    option.clone(),
                ]
            };
            (node.window_id.clone(), option, label, args)
        }
        NodeKind::Pane => {
            if names.pane_option.is_empty() {
                return Err(Error::failed(
                    "Set @goto-pane-name-option to a user-option key to rename panes.",
                ));
            }
            let option = names.pane_option.clone();
            let label = format!("Pane option {option}");
            let args = vec![
                "show-options".to_string(),
                "-pqv".to_string(),
                "-t".to_string(),
                node.pane_id.clone(),
                option.clone(),
            ];
            (node.pane_id.clone(), option, label, args)
        }
    };
    let result = run(socket_path, args)?;
    if !result.success() {
        return Err(Error::failed(stderr_detail(
            &result.stderr,
            "The rename target no longer exists.",
        )));
    }
    Ok(RenameTarget {
        scope: node.key.kind(),
        target_id,
        option,
        label,
        value: without_trailing_newline(&result.stdout),
    })
}

/// Save one literal name, or remove an empty local custom name.
pub fn save_rename(socket_path: &str, target: &RenameTarget, value: &str) -> Result<(), Error> {
    if value.chars().any(|ch| (ch as u32) < 32 || ch == '\u{7f}') {
        return Err(Error::failed("Names cannot contain control characters."));
    }
    let args = if !target.option.is_empty() {
        let mut args = vec![
            "set-option".to_string(),
            if target.scope == NodeKind::Window {
                "-w"
            } else {
                "-p"
            }
            .to_string(),
            "-t".to_string(),
            target.target_id.clone(),
        ];
        if value.is_empty() {
            args.push("-uq".to_string());
            args.push(target.option.clone());
        } else {
            args.push("--".to_string());
            args.push(target.option.clone());
            args.push(value.to_string());
        }
        args
    } else {
        if value.is_empty() {
            return Err(Error::failed("The name cannot be empty."));
        }
        // rename-session and rename-window expand formats. Doubling # stores
        // the text the user typed. The command is then parsed by tmux, so a
        // value that is only ";" stays data.
        vec![
            format!("rename-{}", kind_name(target.scope)),
            "-t".to_string(),
            target.target_id.clone(),
            "--".to_string(),
            value.replace('#', "##"),
        ]
    };
    let command = args
        .iter()
        .map(|arg| tmux_quote(arg))
        .collect::<Vec<_>>()
        .join(" ");
    let result = run(socket_path, ["if-shell", "-F", "1", command.as_str(), ""])?;
    if !result.success() {
        return Err(Error::failed(stderr_detail(
            &result.stderr,
            "Could not rename the selected target.",
        )));
    }
    Ok(())
}

fn local_name_format(scope: &str, option: &str) -> Result<String, ConfigError> {
    if option.is_empty() {
        return Ok("''".to_string());
    }
    let token = config::name_token("name option", option)?;
    Ok(format!(
        "''#{{O/{scope}:#{{?#{{==:#{{option_name}},{token}}},#{{q/s:option_value}},}}}}"
    ))
}

fn kind_name(kind: NodeKind) -> &'static str {
    match kind {
        NodeKind::Session => "session",
        NodeKind::Window => "window",
        NodeKind::Pane => "pane",
    }
}

/// Trimmed stderr, or `fallback` when stderr has no text.
pub(crate) fn stderr_detail(stderr: &str, fallback: &str) -> String {
    let detail = stderr.trim();
    if detail.is_empty() {
        fallback.to_string()
    } else {
        detail.to_string()
    }
}

fn without_trailing_newline(stdout: &str) -> String {
    stdout.strip_suffix('\n').unwrap_or(stdout).to_string()
}

fn worker_for(socket_path: &str) -> Option<(String, String)> {
    WORKER_SERVER.with(|stack| {
        stack
            .borrow()
            .last()
            .filter(|(socket, _)| socket == socket_path)
            .cloned()
    })
}

fn guarded_command(pid: &str, args: &[String]) -> Vec<String> {
    let mut body = String::from("display-message -p ");
    body.push_str(&tmux_quote(SERVER_ACCEPTED));
    body.push_str(" ; ");
    for (index, arg) in args.iter().enumerate() {
        if index > 0 {
            body.push(' ');
        }
        if arg == ";" {
            body.push(';');
        } else {
            body.push_str(&tmux_quote(arg));
        }
    }
    vec![
        "if-shell".to_string(),
        "-F".to_string(),
        pid_condition(pid),
        body,
        String::new(),
    ]
}

fn pid_condition(pid: &str) -> String {
    format!("#{{==:#{{pid}},{pid}}}")
}

fn finish_guarded(status: ExitStatus, stdout: String, stderr: String) -> Result<Output, Error> {
    let (marker, separator, rest) = partition_newline(&stdout);
    if !separator.is_empty() && marker == SERVER_ACCEPTED {
        return Ok(Output {
            status,
            stdout: rest.to_string(),
            stderr,
        });
    }
    if status.code() == Some(0) {
        return Ok(Output {
            status: status_from_code(1),
            stdout: String::new(),
            stderr: "no server running: original worker server exited".to_string(),
        });
    }
    Ok(Output {
        status,
        stdout,
        stderr,
    })
}

fn partition_newline(text: &str) -> (&str, &str, &str) {
    match text.find('\n') {
        Some(index) => (&text[..index], "\n", &text[index + 1..]),
        None => (text, "", ""),
    }
}

fn tmux_command(socket_path: &str) -> Command {
    let mut command = Command::new("tmux");
    command.arg("-S").arg(socket_path).stdin(Stdio::null());
    command
}

fn decode_output(bytes: Vec<u8>, stream: &str) -> Result<String, Error> {
    String::from_utf8(bytes).map_err(|_| Error::failed(format!("tmux {stream} is not valid UTF-8")))
}

fn record_from_fields(fields: &[String]) -> Result<RawPaneRecord, Error> {
    Ok(RawPaneRecord {
        session_id: fields[0].clone(),
        session_name: fields[1].clone(),
        session_windows: field_int(&fields[2])?,
        window_id: fields[3].clone(),
        window_index: field_int(&fields[4])?,
        window_name: fields[5].clone(),
        window_active: field_int(&fields[6])?,
        pane_id: fields[7].clone(),
        pane_index: field_int(&fields[8])?,
        pane_title: fields[9].clone(),
        pane_current_command: fields[10].clone(),
        pane_current_path: fields[11].clone(),
        pane_active: field_int(&fields[12])?,
        pane_modal_flag: field_int(&fields[13])?,
        window_modal_pane: fields[14].clone(),
        window_custom_name: fields[15].clone(),
        pane_custom_name: fields[16].clone(),
        pane_zoomed_flag: field_int(&fields[17])?,
        pane_synchronized: field_int(&fields[18])?,
    })
}

fn field_int(token: &str) -> Result<i32, Error> {
    token
        .trim()
        .parse::<i32>()
        .map_err(|_| Error::failed(format!("invalid integer field: {token:?}")))
}

fn exit_code(status: &ExitStatus) -> i32 {
    if let Some(code) = status.code() {
        return code;
    }
    use std::os::unix::process::ExitStatusExt;
    match status.signal() {
        Some(signal) => -signal,
        None => 1,
    }
}

fn status_from_code(code: i32) -> ExitStatus {
    use std::os::unix::process::ExitStatusExt;
    ExitStatus::from_raw(code << 8)
}

#[derive(Clone, Copy)]
enum Lex {
    Space,
    Word,
    Single,
    Double,
    EscapeWord,
    EscapeDouble,
}

/// Split text the way `shlex.split(text, comments=False, posix=True)` does.
pub(crate) fn split_words(text: &str) -> Result<Vec<String>, Error> {
    let mut tokens = Vec::new();
    let mut token = String::new();
    let mut quoted = false;
    let mut state = Lex::Space;
    let mut chars = text.chars();
    loop {
        let ch = chars.next();
        match state {
            Lex::Space => match ch {
                None => break,
                Some(ch) if is_shell_whitespace(ch) => {}
                Some('\\') => state = Lex::EscapeWord,
                Some('\'') => state = Lex::Single,
                Some('"') => state = Lex::Double,
                Some(ch) => {
                    token.push(ch);
                    state = Lex::Word;
                }
            },
            Lex::Word => match ch {
                None => {
                    push_token(&mut tokens, &mut token, &mut quoted);
                    break;
                }
                Some(ch) if is_shell_whitespace(ch) => {
                    push_token(&mut tokens, &mut token, &mut quoted);
                    state = Lex::Space;
                }
                Some('\'') => state = Lex::Single,
                Some('"') => state = Lex::Double,
                Some('\\') => state = Lex::EscapeWord,
                Some(ch) => token.push(ch),
            },
            Lex::Single => match ch {
                None => return Err(Error::failed("No closing quotation")),
                Some('\'') => {
                    quoted = true;
                    state = Lex::Word;
                }
                Some(ch) => {
                    quoted = true;
                    token.push(ch);
                }
            },
            Lex::Double => match ch {
                None => return Err(Error::failed("No closing quotation")),
                Some('"') => {
                    quoted = true;
                    state = Lex::Word;
                }
                Some('\\') => state = Lex::EscapeDouble,
                Some(ch) => {
                    quoted = true;
                    token.push(ch);
                }
            },
            Lex::EscapeWord => match ch {
                None => return Err(Error::failed("No escaped character")),
                Some(ch) => {
                    token.push(ch);
                    state = Lex::Word;
                }
            },
            Lex::EscapeDouble => match ch {
                None => return Err(Error::failed("No escaped character")),
                Some(ch) => {
                    if ch != '\\' && ch != '"' {
                        token.push('\\');
                    }
                    token.push(ch);
                    state = Lex::Double;
                }
            },
        }
    }
    Ok(tokens)
}

fn push_token(tokens: &mut Vec<String>, token: &mut String, quoted: &mut bool) {
    if *quoted || !token.is_empty() {
        tokens.push(std::mem::take(token));
    } else {
        token.clear();
    }
    *quoted = false;
}

fn is_shell_whitespace(ch: char) -> bool {
    matches!(ch, ' ' | '\t' | '\n' | '\r')
}

#[cfg(test)]
pub(crate) mod harness {
    use std::cell::Cell;
    use std::ffi::OsStr;
    use std::fs::{self, File};
    use std::io::{Read, Write};
    use std::os::fd::{AsRawFd, OwnedFd};
    use std::os::unix::io::FromRawFd;
    use std::os::unix::process::CommandExt;
    use std::path::{Path, PathBuf};
    use std::process::{Command, Stdio};
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Mutex, MutexGuard};
    use std::time::{Duration, Instant};

    static PROCESS_LOCK: Mutex<()> = Mutex::new(());
    static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

    thread_local! {
        static LOCK_DEPTH: Cell<usize> = const { Cell::new(0) };
    }

    pub(crate) struct Lock {
        guard: Option<MutexGuard<'static, ()>>,
    }

    impl Drop for Lock {
        fn drop(&mut self) {
            drop(self.guard.take());
            LOCK_DEPTH.with(|depth| depth.set(depth.get().saturating_sub(1)));
        }
    }

    fn acquire_lock() -> Lock {
        LOCK_DEPTH.with(|depth| {
            let current = depth.get();
            depth.set(current + 1);
            if current == 0 {
                Lock {
                    guard: Some(PROCESS_LOCK.lock().unwrap_or_else(|err| err.into_inner())),
                }
            } else {
                Lock { guard: None }
            }
        })
    }

    struct EnvGuard {
        saved: Vec<(&'static str, Option<std::ffi::OsString>)>,
        active: bool,
    }

    impl EnvGuard {
        fn isolate(tmpdir: &Path) -> Self {
            let keys = ["TMUX", "TMUX_PANE", "TMUX_TMPDIR"];
            let saved = keys
                .into_iter()
                .map(|key| (key, std::env::var_os(key)))
                .collect();
            std::env::remove_var("TMUX");
            std::env::remove_var("TMUX_PANE");
            std::env::set_var("TMUX_TMPDIR", tmpdir);
            Self {
                saved,
                active: true,
            }
        }

        fn restore(&mut self) {
            if !self.active {
                return;
            }
            self.active = false;
            for (key, value) in self.saved.drain(..) {
                match value {
                    Some(value) => std::env::set_var(key, value),
                    None => std::env::remove_var(key),
                }
            }
        }
    }

    impl Drop for EnvGuard {
        fn drop(&mut self) {
            self.restore();
        }
    }

    pub(crate) struct CommandOutput {
        pub code: i32,
        pub stdout: String,
        pub stderr: String,
    }

    /// Isolated tmux server. Every command passes `-S`. `TMUX` and
    /// `TMUX_PANE` are unset for the server's lifetime.
    pub(crate) struct Server {
        dir: PathBuf,
        sock: PathBuf,
        // Drop restores TMUX, TMUX_PANE, and TMUX_TMPDIR.
        #[allow(dead_code)]
        env: EnvGuard,
        _lock: Lock,
    }

    impl Server {
        pub(crate) fn new() -> Self {
            Self::with_socket_name("tmux.sock")
        }

        pub(crate) fn with_socket_name(name: &str) -> Self {
            let server = Self::create(name);
            let dir_text = server.dir.to_str().expect("temp dir is utf-8").to_string();
            let started = server.tmux(&[
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "alpha",
                "-c",
                &dir_text,
                "--",
                "sleep",
                "300",
            ]);
            assert_eq!(
                started.code, 0,
                "failed to start isolated tmux\nstdout={}\nstderr={}",
                started.stdout, started.stderr
            );
            server
        }

        /// A live server with `exit-empty off` and no session yet.
        pub(crate) fn empty() -> Self {
            let server = Self::create("tmux.sock");
            let conf = server.dir.join("empty.conf");
            fs::write(&conf, "set-option -s exit-empty off\n").unwrap();
            let conf = conf.to_str().expect("config path").to_string();
            let started = server.tmux(&["-f", &conf, "start-server"]);
            assert_eq!(
                started.code, 0,
                "failed to start an empty tmux server\nstdout={}\nstderr={}",
                started.stdout, started.stderr
            );
            server
        }

        /// Socket directory and environment only. The caller starts tmux.
        pub(crate) fn prepare(name: &str) -> Self {
            Self::create(name)
        }

        fn create(name: &str) -> Self {
            let lock = acquire_lock();
            let dir = unique_dir();
            let sock = dir.join(name);
            if let Some(parent) = sock.parent() {
                fs::create_dir_all(parent).unwrap();
            }
            let dir_text = dir.to_str().expect("temp dir is utf-8").to_string();
            Self {
                dir,
                sock,
                env: EnvGuard::isolate(Path::new(&dir_text)),
                _lock: lock,
            }
        }

        pub(crate) fn socket(&self) -> &str {
            self.sock.to_str().expect("socket path is utf-8")
        }

        pub(crate) fn root(&self) -> &Path {
            &self.dir
        }

        pub(crate) fn tmux(&self, args: &[&str]) -> CommandOutput {
            let output = Command::new("tmux")
                .arg("-S")
                .arg(self.socket())
                .args(args)
                .stdin(Stdio::null())
                .env_remove("TMUX")
                .env_remove("TMUX_PANE")
                .env("TMUX_TMPDIR", &self.dir)
                .output()
                .unwrap_or_else(|err| panic!("failed to start tmux: {err}"));
            CommandOutput {
                code: crate::tmux::exit_code(&output.status),
                stdout: String::from_utf8(output.stdout).expect("tmux stdout is utf-8"),
                stderr: String::from_utf8(output.stderr).expect("tmux stderr is utf-8"),
            }
        }

        pub(crate) fn must(&self, args: &[&str]) -> CommandOutput {
            let result = self.tmux(args);
            assert_eq!(
                result.code, 0,
                "{args:?}\nstdout={}\nstderr={}",
                result.stdout, result.stderr
            );
            result
        }

        pub(crate) fn display(&self, target: &str, format: &str) -> String {
            let result = self.must(&["display-message", "-p", "-t", target, format]);
            one_line(&result.stdout)
        }

        pub(crate) fn server_pid(&self) -> String {
            let result = self.must(&["display-message", "-p", "#{pid}"]);
            one_line(&result.stdout)
        }

        /// Attach a tmux client to this server with its terminal on a new PTY.
        pub(crate) fn pty(&self, args: &[&str]) -> PtyClient {
            PtyClient::spawn(self.socket(), &self.dir, args)
        }

        /// Run `tmux-goto` as this server would, with `TMUX` set to `socket,pid,0`.
        pub(crate) fn goto(&self, args: &[&str]) -> CommandOutput {
            self.run_binary(&debug_binary(), args, &self.server_pid(), None)
        }

        pub(crate) fn run_binary(
            &self,
            binary: &Path,
            args: &[&str],
            pid: &str,
            path: Option<&OsStr>,
        ) -> CommandOutput {
            let mut command = Command::new(binary);
            command
                .args(args)
                .env("TMUX", format!("{},{pid},0", self.socket()))
                .env_remove("TMUX_PANE")
                .env("TMUX_TMPDIR", &self.dir)
                .stdin(Stdio::null());
            if let Some(path) = path {
                command.env("PATH", path);
            }
            let output = command
                .output()
                .unwrap_or_else(|err| panic!("spawn {} failed: {err}", binary.display()));
            CommandOutput {
                code: crate::tmux::exit_code(&output.status),
                stdout: String::from_utf8(output.stdout).expect("tmux-goto stdout is utf-8"),
                stderr: String::from_utf8(output.stderr).expect("tmux-goto stderr is utf-8"),
            }
        }

        pub(crate) fn key_command(&self, key: &str) -> String {
            self.tmux(&["list-keys", "-T", "prefix", "-F", "#{key_command}", key])
                .stdout
        }

        pub(crate) fn capture_until(&self, pane: &str, needle: &str) -> String {
            let mut found = String::new();
            wait_until(
                || {},
                || {
                    let text = self.tmux(&["capture-pane", "-p", "-t", pane]).stdout;
                    if text.contains(needle) {
                        found = text.clone();
                        true
                    } else {
                        false
                    }
                },
                || self.tmux(&["capture-pane", "-p", "-t", pane]).stdout,
            );
            found
        }

        pub(crate) fn wait_modal(&self) -> String {
            let mut found = String::new();
            wait_until(
                || {},
                || {
                    let panes = modal_panes(self);
                    if panes.len() == 1 {
                        found = panes[0].clone();
                        true
                    } else {
                        false
                    }
                },
                || format!("modals: {:?}", modal_panes(self)),
            );
            found
        }
    }

    fn modal_panes(server: &Server) -> Vec<String> {
        server
            .tmux(&["list-panes", "-a", "-F", "#{pane_id} #{pane_modal_flag}"])
            .stdout
            .lines()
            .filter_map(|line| {
                let mut parts = line.split_whitespace();
                let id = parts.next()?;
                let flag = parts.next()?;
                if flag == "1" {
                    Some(id.to_string())
                } else {
                    None
                }
            })
            .collect()
    }

    /// `target/debug/tmux-goto` next to the test harness.
    pub(crate) fn debug_binary() -> PathBuf {
        let mut path = std::env::current_exe().expect("test executable");
        path.pop();
        if path.file_name().and_then(|name| name.to_str()) == Some("deps") {
            path.pop();
        }
        path.push("tmux-goto");
        assert!(
            path.is_file(),
            "missing tmux-goto binary at {}",
            path.display()
        );
        path
    }

    const F_GETFL: i32 = 3;
    const F_SETFL: i32 = 4;
    const F_SETFD: i32 = 2;
    const FD_CLOEXEC: i32 = 1;
    #[cfg(target_os = "macos")]
    const O_NONBLOCK: i32 = 0x4;
    #[cfg(target_os = "linux")]
    const O_NONBLOCK: i32 = 0x800;
    /// `openpty` also receives the window size.
    #[cfg(target_os = "macos")]
    const TIOCSWINSZ: u64 = 0x8008_7467;
    #[cfg(target_os = "linux")]
    const TIOCSWINSZ: u64 = 0x5414;
    #[cfg(target_os = "macos")]
    const SIGCONT: i32 = 19;
    #[cfg(target_os = "linux")]
    const SIGCONT: i32 = 18;

    #[repr(C)]
    struct Winsize {
        ws_row: u16,
        ws_col: u16,
        ws_xpixel: u16,
        ws_ypixel: u16,
    }

    unsafe extern "C" {
        fn ioctl(fd: i32, request: u64, ...) -> i32;
        fn fcntl(fd: i32, cmd: i32, arg: i32) -> i32;
        fn kill(pid: i32, sig: i32) -> i32;
    }

    #[link(name = "util")]
    unsafe extern "C" {
        fn openpty(
            amaster: *mut i32,
            aslave: *mut i32,
            name: *mut i8,
            termp: *mut std::ffi::c_void,
            winp: *mut std::ffi::c_void,
        ) -> i32;
    }

    /// One tmux client whose stdin and stdout are an owned PTY.
    ///
    /// A background reader discards terminal output so a full PTY cannot stall
    /// the server. Drop stops that reader and kills the client. The server
    /// stays up until [`Server`] drops.
    pub(crate) struct PtyClient {
        master: File,
        child: std::process::Child,
        reader: Option<std::thread::JoinHandle<()>>,
        transcript: std::sync::Arc<Mutex<Vec<u8>>>,
    }

    impl PtyClient {
        fn spawn(socket: &str, tmpdir: &Path, args: &[&str]) -> Self {
            let mut master_fd = -1;
            let mut slave_fd = -1;
            let mut size = Winsize {
                ws_row: 40,
                ws_col: 120,
                ws_xpixel: 0,
                ws_ypixel: 0,
            };
            let opened = unsafe {
                openpty(
                    &mut master_fd,
                    &mut slave_fd,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    (&mut size as *mut Winsize).cast(),
                )
            };
            assert_eq!(
                opened,
                0,
                "openpty failed: {}",
                std::io::Error::last_os_error()
            );
            unsafe {
                let rc = ioctl(master_fd, TIOCSWINSZ, &mut size);
                assert_eq!(rc, 0, "TIOCSWINSZ: {}", std::io::Error::last_os_error());
                assert_eq!(fcntl(master_fd, F_SETFD, FD_CLOEXEC), 0);
                assert_eq!(fcntl(slave_fd, F_SETFD, FD_CLOEXEC), 0);
                let flags = fcntl(master_fd, F_GETFL, 0);
                assert!(flags >= 0, "fcntl F_GETFL failed");
                assert_eq!(fcntl(master_fd, F_SETFL, flags | O_NONBLOCK), 0);
            }
            let master = unsafe { File::from_raw_fd(master_fd) };
            let slave = unsafe { OwnedFd::from_raw_fd(slave_fd) };
            let transcript = std::sync::Arc::new(Mutex::new(Vec::new()));
            let stdin = Stdio::from(slave.try_clone().expect("dup pty slave"));
            let stdout = Stdio::from(slave.try_clone().expect("dup pty slave"));
            let stderr = Stdio::from(slave);
            let child = Command::new("tmux")
                .arg("-S")
                .arg(socket)
                .args(args)
                .stdin(stdin)
                .stdout(stdout)
                .stderr(stderr)
                .env_remove("TMUX")
                .env_remove("TMUX_PANE")
                .env("TMUX_TMPDIR", tmpdir)
                .env("TERM", "xterm-256color")
                .process_group(0)
                .spawn()
                .unwrap_or_else(|err| panic!("failed to start tmux client: {err}"));
            let mut reader_fd = master.try_clone().expect("dup pty master");
            let recorded = std::sync::Arc::clone(&transcript);
            let reader = std::thread::spawn(move || {
                let mut buf = [0u8; 8192];
                loop {
                    match reader_fd.read(&mut buf) {
                        Ok(0) => break,
                        Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(20));
                        }
                        Err(_) => break,
                        Ok(n) => {
                            if let Ok(mut saved) = recorded.lock() {
                                saved.extend_from_slice(&buf[..n]);
                            }
                        }
                    }
                }
            });
            Self {
                master,
                child,
                reader: Some(reader),
                transcript,
            }
        }

        pub(crate) fn id(&self) -> u32 {
            self.child.id()
        }

        pub(crate) fn write_all(&mut self, bytes: &[u8]) {
            self.master
                .write_all(bytes)
                .unwrap_or_else(|err| panic!("write to pty failed: {err}"));
        }

        /// Bytes read from the client PTY since it started.
        pub(crate) fn transcript(&self) -> Vec<u8> {
            self.transcript
                .lock()
                .unwrap_or_else(|err| err.into_inner())
                .clone()
        }

        /// Resize the client PTY and deliver `SIGWINCH` to the client process.
        pub(crate) fn resize(&self, rows: u16, cols: u16) {
            let mut size = Winsize {
                ws_row: rows,
                ws_col: cols,
                ws_xpixel: 0,
                ws_ypixel: 0,
            };
            let rc = unsafe { ioctl(self.master.as_raw_fd(), TIOCSWINSZ, &mut size) };
            assert_eq!(rc, 0, "TIOCSWINSZ: {}", std::io::Error::last_os_error());
            let rc = unsafe { kill(self.id() as i32, libc::SIGWINCH) };
            assert_eq!(
                rc,
                0,
                "resize pty client: {}",
                std::io::Error::last_os_error()
            );
        }

        pub(crate) fn drain(&mut self) {
            self.drain_ready();
        }

        #[cfg(target_os = "macos")]
        fn drain_ready(&mut self) {
            // A macOS pty master can ignore O_NONBLOCK and block a bare read.
            let fd = self.master.as_raw_fd();
            let mut buf = [0u8; 8192];
            loop {
                let mut read_set: libc::fd_set = unsafe { std::mem::zeroed() };
                unsafe {
                    libc::FD_ZERO(&mut read_set);
                    libc::FD_SET(fd, &mut read_set);
                }
                let mut timeout = libc::timeval {
                    tv_sec: 0,
                    tv_usec: 0,
                };
                let rc = unsafe {
                    libc::select(
                        fd + 1,
                        &mut read_set,
                        std::ptr::null_mut(),
                        std::ptr::null_mut(),
                        &mut timeout,
                    )
                };
                if rc <= 0 {
                    return;
                }
                match self.master.read(&mut buf) {
                    Ok(0) | Err(_) => return,
                    Ok(_) => {}
                }
            }
        }

        #[cfg(not(target_os = "macos"))]
        fn drain_ready(&mut self) {
            let mut buf = [0u8; 8192];
            loop {
                match self.master.read(&mut buf) {
                    Ok(0) | Err(_) => return,
                    Ok(_) => {}
                }
            }
        }

        /// Continue a client stopped by `suspend-client`.
        pub(crate) fn cont(&self) {
            let rc = unsafe { kill(self.id() as i32, SIGCONT) };
            assert_eq!(
                rc,
                0,
                "continue pty client: {}",
                std::io::Error::last_os_error()
            );
        }

        pub(crate) fn wait_for_client(&mut self, server: &Server) -> (String, String) {
            let pid = self.id().to_string();
            let mut found = None;
            wait_until(
                || self.drain(),
                || {
                    let listed = server.tmux(&[
                        "list-clients",
                        "-F",
                        "#{client_tty}\t#{pane_id}\t#{client_pid}",
                    ]);
                    for line in listed.stdout.lines() {
                        let mut parts = line.split('\t');
                        let (Some(tty), Some(pane), Some(client_pid)) =
                            (parts.next(), parts.next(), parts.next())
                        else {
                            continue;
                        };
                        if client_pid == pid {
                            found = Some((tty.to_string(), pane.to_string()));
                            return true;
                        }
                    }
                    false
                },
                || {
                    format!(
                        "client {pid} did not attach\n{}",
                        server.tmux(&["list-clients"]).stdout
                    )
                },
            );
            found.expect("wait_until returned after the client attached")
        }
    }

    impl Drop for PtyClient {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            let _ = self.reader.take().map(|reader| reader.join());
        }
    }

    /// Poll until `ready` is true, draining PTY output on each pass.
    pub(crate) fn wait_until(
        mut drain: impl FnMut(),
        mut ready: impl FnMut() -> bool,
        detail: impl Fn() -> String,
    ) {
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            drain();
            if ready() {
                return;
            }
            if Instant::now() >= deadline {
                panic!("timed out waiting for isolated tmux state\n{}", detail());
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    impl Drop for Server {
        fn drop(&mut self) {
            let _ = Command::new("tmux")
                .arg("-S")
                .arg(self.socket())
                .arg("kill-server")
                .stdin(Stdio::null())
                .env_remove("TMUX")
                .env_remove("TMUX_PANE")
                .env("TMUX_TMPDIR", &self.dir)
                .output();
            let _ = fs::remove_dir_all(&self.dir);
        }
    }

    pub(crate) fn with_var<T>(key: &str, value: Option<&str>, body: impl FnOnce() -> T) -> T {
        let _lock = acquire_lock();
        let saved = std::env::var_os(key);
        match value {
            Some(value) => std::env::set_var(key, value),
            None => std::env::remove_var(key),
        }
        let mut restore = VarRestore {
            key: key.to_string(),
            saved,
        };
        let result = body();
        restore.restore();
        result
    }

    struct VarRestore {
        key: String,
        saved: Option<std::ffi::OsString>,
    }

    impl VarRestore {
        fn restore(&mut self) {
            if self.key.is_empty() {
                return;
            }
            match self.saved.take() {
                Some(saved) => std::env::set_var(&self.key, saved),
                None => std::env::remove_var(&self.key),
            }
            self.key.clear();
        }
    }

    impl Drop for VarRestore {
        fn drop(&mut self) {
            self.restore();
        }
    }

    /// Re-run the calling test in a process whose PATH cannot find tmux.
    pub(crate) fn without_tmux(check: impl FnOnce()) {
        if std::env::var_os("TMUX_GOTO_NO_TMUX").is_some() {
            check();
            return;
        }
        let name = std::thread::current()
            .name()
            .expect("the test harness names the test thread")
            .to_string();
        let empty = std::env::temp_dir().join(format!(
            "tmux-goto-empty-path-{}-{}",
            std::process::id(),
            NEXT_DIR.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&empty).unwrap();
        let output = Command::new(std::env::current_exe().expect("test executable"))
            .arg(&name)
            .arg("--exact")
            .env("TMUX_GOTO_NO_TMUX", "1")
            .env("PATH", &empty)
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .output()
            .expect("re-run the test without tmux");
        let _ = fs::remove_dir_all(&empty);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            output.status.success() && stdout.contains("1 passed"),
            "status: {:?}\nstdout:\n{stdout}\nstderr:\n{stderr}",
            output.status
        );
    }

    fn unique_dir() -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "tmux-goto-test-{}-{}",
            std::process::id(),
            NEXT_DIR.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&path).unwrap();
        path
    }

    fn one_line(stdout: &str) -> String {
        stdout.strip_suffix('\n').unwrap_or(stdout).to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::{
        guard_worker_server, list_panes_format, load_pane_records, parse_raw_records,
        read_list_panes, read_rename_target, run, save_rename, server_identity_from_environ,
        shell_quote, socket_from_environ, split_words, tmux_quote, Error, WorkerGuard,
        SERVER_ACCEPTED,
    };
    use crate::config::{load_name_settings, NameSettings};
    use crate::tmux::harness::{self, Server};
    use crate::tmux::pid_condition;
    use crate::tree::{Node, NodeKey, NodeKind};
    use std::fs;
    use std::io;
    use std::panic::{catch_unwind, AssertUnwindSafe};

    #[test]
    fn shell_and_tmux_quotes_keep_parser_characters() {
        let cases = [
            ("", "''", "\"\""),
            ("a b", "'a b'", "\"a b\""),
            ("it's", "'it'\\''s'", "\"it's\""),
            ("a\"b", "'a\"b'", "\"a\\\"b\""),
            ("a,b", "'a,b'", "\"a,b\""),
            ("$HOME", "'$HOME'", "\"\\$HOME\""),
            ("~/x", "'~/x'", "\"\\~/x\""),
            ("a\\b", "'a\\b'", "\"a\\\\b\""),
            ("a\nb", "'a\nb'", "\"a\\nb\""),
            (";", "';'", "\";\""),
            ("#", "'#'", "\"#\""),
        ];
        for (value, shell, tmux) in cases {
            assert_eq!(shell_quote(value), shell, "shell {value:?}");
            assert_eq!(tmux_quote(value), tmux, "tmux {value:?}");
            assert_eq!(split_words(shell).unwrap(), vec![value.to_string()]);
        }
    }

    #[test]
    fn posix_words_match_shlex_rules() {
        let ok = [
            ("", Vec::<&str>::new()),
            ("''", vec![""]),
            ("\"\"", vec![""]),
            ("a b", vec!["a", "b"]),
            ("'a b'", vec!["a b"]),
            ("\"a b\"", vec!["a b"]),
            ("'it'\\''s'", vec!["it's"]),
            ("a\\b", vec!["ab"]),
            ("'a\\b'", vec!["a\\b"]),
            ("\"a\\b\"", vec!["a\\b"]),
            ("\"a\\\"b\"", vec!["a\"b"]),
            ("a#b", vec!["a#b"]),
            ("'#'", vec!["#"]),
            ("\"#\"", vec!["#"]),
            ("'a\nb'", vec!["a\nb"]),
            ("\"a\nb\"", vec!["a\nb"]),
            ("''a''", vec!["a"]),
            ("foo # comment", vec!["foo", "#", "comment"]),
            ("a'b'c", vec!["abc"]),
            ("''#{q}", vec!["#{q}"]),
            ("\"\\$\"", vec!["\\$"]),
            ("'a\tb'", vec!["a\tb"]),
            ("a\tb", vec!["a", "b"]),
            ("x '' y", vec!["x", "", "y"]),
            ("'' ''", vec!["", ""]),
            ("''\"\"", vec![""]),
            ("a\\ b", vec!["a b"]),
            ("'a b'c", vec!["a bc"]),
            ("#", vec!["#"]),
            ("''#literal", vec!["#literal"]),
            ("a\u{1}b", vec!["a\u{1}b"]),
            ("'a\u{1}b\t c\u{7f}'", vec!["a\u{1}b\t c\u{7f}"]),
            ("''\n''", vec!["", ""]),
        ];
        for (text, expected) in ok {
            let got = split_words(text).unwrap();
            assert_eq!(got, expected, "{text:?}");
        }
        assert!(split_words("unclosed '")
            .unwrap_err()
            .to_string()
            .contains("No closing quotation"));
        assert!(split_words("trail\\")
            .unwrap_err()
            .to_string()
            .contains("No escaped character"));
    }

    #[test]
    fn pid_format_compares_the_server_pid() {
        assert_eq!(pid_condition("123"), "#{==:#{pid},123}");
    }

    #[test]
    fn socket_keeps_commas_and_rejects_malformed_values() {
        let socket = "/tmp/socket, dir/srv \"1\".sock";
        assert_eq!(
            socket_from_environ(&format!("{socket},423,0")).unwrap(),
            socket
        );
        assert_eq!(
            socket_from_environ("/tmp/my,socket,9,1").unwrap(),
            "/tmp/my,socket"
        );
        assert!(socket_from_environ("")
            .unwrap_err()
            .to_string()
            .contains("TMUX is not set"));
        for value in [
            "nosep",
            "/tmp/sock,1",
            ",1,0",
            "/tmp/sock,,0",
            "/tmp/sock,1,",
        ] {
            assert!(socket_from_environ(value).is_err(), "{value}");
        }
    }

    #[test]
    fn server_identity_requires_a_numeric_pid() {
        harness::with_var("TMUX", None, || {
            assert!(server_identity_from_environ()
                .unwrap_err()
                .to_string()
                .contains("TMUX is not set"));
        });
        harness::with_var("TMUX", Some("/tmp/sock,not-a-pid,0"), || {
            assert!(server_identity_from_environ()
                .unwrap_err()
                .to_string()
                .contains("server PID"));
        });
        let socket = "/tmp/socket, dir/srv \"1\".sock";
        harness::with_var("TMUX", Some(&format!("{socket},423,0")), || {
            assert_eq!(
                server_identity_from_environ().unwrap(),
                (socket.to_string(), "423".to_string())
            );
        });
    }

    #[test]
    fn list_panes_format_inserts_option_names_as_text() {
        let disabled = list_panes_format("", "").unwrap();
        assert_eq!(
            disabled,
            "#{q/s:session_id} #{q/s:session_name} #{q/s:session_windows} #{q/s:window_id} #{q/s:window_index} ''#{q/s:window_name} #{q/s:window_active} #{q/s:pane_id} #{q/s:pane_index} ''#{q/s:pane_title} ''#{q/s:pane_current_command} ''#{q/s:pane_current_path} #{q/s:pane_active} #{q/s:pane_modal_flag} ''#{q/s:window_modal_pane} '' '' #{q/s:pane_zoomed_flag} #{q/s:pane_synchronized}"
        );
        assert!(!disabled.contains("O/w"));
        assert!(!disabled.contains("O/p"));
        assert!(!disabled.contains("E:"));
        let enabled = list_panes_format("@window_name", "@pane_name").unwrap();
        assert_eq!(
            enabled,
            "#{q/s:session_id} #{q/s:session_name} #{q/s:session_windows} #{q/s:window_id} #{q/s:window_index} ''#{q/s:window_name} #{q/s:window_active} #{q/s:pane_id} #{q/s:pane_index} ''#{q/s:pane_title} ''#{q/s:pane_current_command} ''#{q/s:pane_current_path} #{q/s:pane_active} #{q/s:pane_modal_flag} ''#{q/s:window_modal_pane} ''#{O/w:#{?#{==:#{option_name},@window_name},#{q/s:option_value},}} ''#{O/p:#{?#{==:#{option_name},@pane_name},#{q/s:option_value},}} #{q/s:pane_zoomed_flag} #{q/s:pane_synchronized}"
        );
        assert!(!enabled.contains("E:"));
        assert!(list_panes_format("#{foo}", "@pane_name").is_err());
    }

    #[test]
    fn parse_preserves_special_fields_and_rejects_bad_counts() {
        let err = parse_raw_records("only-one", "", "", "", "").unwrap_err();
        assert_eq!(
            err.to_string(),
            "Output token count (1) is not a multiple of the expected field count (19)."
        );
        assert!(parse_raw_records("unclosed '", "", "", "", "").is_err());

        let mut fields = [
            "$1", "name", "2", "@1", "1", "win", "0", "%1", "0", "title", "sleep", "/tmp", "0",
            "0", "", "", "", "0", "0",
        ];
        fields[9] = "a\nb \"quote\" \\ path #";
        fields[11] = "  spaced  ";
        let text = fields
            .iter()
            .map(|field| shell_quote(field))
            .collect::<Vec<_>>()
            .join(" ");
        let records = parse_raw_records(&text, "", "", "", "").unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].pane_title, "a\nb \"quote\" \\ path #");
        assert_eq!(records[0].pane_current_path, "  spaced  ");
        assert_eq!(records[0].window_active, 0);

        let adjusted = parse_raw_records(&text, "", "$1", "@1", "%1").unwrap();
        assert_eq!(adjusted[0].window_active, 1);
        assert_eq!(adjusted[0].pane_active, 1);

        let mut bad = fields;
        bad[2] = "nope";
        let bad_text = bad
            .iter()
            .map(|field| shell_quote(field))
            .collect::<Vec<_>>()
            .join(" ");
        assert!(parse_raw_records(&bad_text, "", "", "", "").is_err());
    }

    #[test]
    fn original_pane_flags_follow_the_linked_window() {
        let rows = [
            row("$1", "2", "@1", "1", "0", "%1", "0", "0"),
            row("$1", "2", "@1", "1", "0", "%3", "1", "1"),
            row("$1", "2", "@8", "2", "1", "%8", "0", "1"),
            row("$2", "2", "@1", "0", "0", "%1", "0", "0"),
            row("$2", "2", "@1", "0", "0", "%3", "1", "1"),
            row("$2", "2", "@2", "1", "1", "%2", "0", "1"),
            row("$1", "2", "@1", "1", "0", "%10", "2", "1"),
        ];
        let records = parse_raw_records(&rows.join("\n"), "%10", "$1", "@1", "%1").unwrap();
        let flags: Vec<_> = records
            .iter()
            .map(|record| {
                (
                    record.session_id.as_str(),
                    record.window_id.as_str(),
                    record.pane_id.as_str(),
                    record.window_active,
                    record.pane_active,
                )
            })
            .collect();
        assert_eq!(
            flags,
            vec![
                ("$1", "@1", "%1", 1, 1),
                ("$1", "@1", "%3", 1, 0),
                ("$1", "@8", "%8", 1, 1),
                ("$2", "@1", "%1", 0, 1),
                ("$2", "@1", "%3", 0, 0),
                ("$2", "@2", "%2", 1, 1),
            ]
        );
    }

    #[test]
    fn fixture_records_match_expected_json() {
        let raw = include_str!("../tests/fixtures/list-panes.txt");
        let expected = parse_json(include_str!("../tests/fixtures/expected.json"));
        let picker = json_str(json_key(&expected, "picker_pane_id"));
        let caller = json_key(&expected, "caller");
        let records = parse_raw_records(
            raw,
            picker,
            json_str(json_key(caller, "session_id")),
            json_str(json_key(caller, "window_id")),
            json_str(json_key(caller, "pane_id")),
        )
        .unwrap();
        let expected_records: Vec<_> = json_array(json_key(&expected, "records"))
            .iter()
            .map(json_record)
            .collect();
        assert_eq!(records, expected_records);
        assert_eq!(records.len(), 12);
        assert!(records.iter().all(|record| record.pane_id != "%10"));
        assert!(records.iter().any(|record| record.pane_id == "%9"));
    }

    #[test]
    fn missing_tmux_is_a_spawn_error() {
        harness::without_tmux(|| {
            let err = run("/no/socket", ["display-message", "-p", "x"]).unwrap_err();
            match err {
                Error::Spawn(err) => assert_eq!(err.kind(), io::ErrorKind::NotFound),
                other => panic!("expected spawn failure, got {other}"),
            }
        });
    }

    #[test]
    fn run_returns_child_output_and_does_not_start_a_shell() {
        let server = Server::new();
        let sock = server.socket();
        let sentinel = server.root().join("injected");
        let message = format!("a b ' \" $HOME ; $(touch {})", sentinel.display());
        let output = run(sock, ["display-message", "-p", "--", message.as_str()]).unwrap();
        assert_eq!(output.code(), 0);
        assert_eq!(output.stdout, format!("{message}\n"));
        assert_eq!(output.stderr, "");
        assert!(!sentinel.exists());

        let failed = run(sock, ["has-session", "-t", "missing-session"]).unwrap();
        assert_ne!(failed.code(), 0);
        assert!(!failed.stderr.is_empty());

        let marker = run(sock, ["display-message", "-p", SERVER_ACCEPTED]).unwrap();
        assert_eq!(marker.code(), 0);
        assert_eq!(marker.stdout, format!("{SERVER_ACCEPTED}\n"));
    }

    #[test]
    fn special_socket_and_quoted_values_roundtrip_through_tmux() {
        let server = Server::with_socket_name("socket, dir/srv \"1\".sock");
        let sock = server.socket().to_string();
        assert!(sock.contains(", ") && sock.contains("srv \"1\".sock"));
        let output = run(&sock, ["display-message", "-p", "socket-ok"]).unwrap();
        assert_eq!(output.stdout, "socket-ok\n");

        let value = "sp ace, ' \" $HOME ~/tilde \\ #{pid}\nnext";
        let args = ["set-option", "-s", "--", "@quote-roundtrip", value];
        let command = args
            .iter()
            .map(|arg| tmux_quote(arg))
            .collect::<Vec<_>>()
            .join(" ");
        let stored = run(&sock, ["if-shell", "-F", "1", command.as_str(), ""]).unwrap();
        assert_eq!(stored.code(), 0, "{}", stored.stderr);
        let got = server.must(&["show-options", "-sqv", "@quote-roundtrip"]);
        assert_eq!(got.stdout, format!("{value}\n"));
    }

    #[test]
    fn worker_guard_preserves_output_and_resets_after_panic() {
        let server = Server::new();
        let sock = server.socket().to_string();
        let pid = server.server_pid();
        let literal = "' \" \\ $HOME #{pid} ;";
        {
            let _guard = guard_worker_server(&sock, &pid);
            let result = run(
                &sock,
                [
                    "set-option",
                    "-s",
                    "@guard-first",
                    literal,
                    ";",
                    "set-option",
                    "-s",
                    "@guard-second",
                    "kept",
                ],
            )
            .unwrap();
            assert_eq!(
                (
                    result.code(),
                    result.stdout.as_str(),
                    result.stderr.as_str()
                ),
                (0, "", "")
            );
            let output = run(&sock, ["display-message", "-p", SERVER_ACCEPTED]).unwrap();
            assert_eq!(output.stdout, format!("{SERVER_ACCEPTED}\n"));
        }
        assert_eq!(
            server
                .must(&["show-options", "-sqv", "@guard-first"])
                .stdout,
            format!("{literal}\n")
        );
        assert_eq!(
            server
                .must(&["show-options", "-sqv", "@guard-second"])
                .stdout,
            "kept\n"
        );

        let panicked = catch_unwind(AssertUnwindSafe(|| {
            let _guard = guard_worker_server(&sock, "0");
            let rejected = run(&sock, ["set-option", "-s", "@guard-rejected", "bad"]).unwrap();
            assert_ne!(rejected.code(), 0);
            assert_eq!(rejected.stdout, "");
            assert_eq!(
                rejected.stderr,
                "no server running: original worker server exited"
            );
            panic!("fixture exception");
        }));
        assert!(panicked.is_err());
        assert_eq!(
            server
                .must(&["show-options", "-sqv", "@guard-rejected"])
                .stdout,
            ""
        );
        let kept = run(&sock, ["show-options", "-sqv", "@guard-second"]).unwrap();
        assert_eq!(kept.stdout, "kept\n");
    }

    const _: fn() = || {
        struct NotSend;
        trait AmbiguousIfSend<Marker> {
            fn item() {}
        }
        impl<T: ?Sized> AmbiguousIfSend<()> for T {}
        impl<T: ?Sized + Send> AmbiguousIfSend<NotSend> for T {}
        let _ = <WorkerGuard as AmbiguousIfSend<_>>::item;
    };

    #[test]
    fn worker_guard_does_not_cross_sockets_or_threads() {
        let first = Server::new();
        let second = Server::with_socket_name("other.sock");
        let first_sock = first.socket().to_string();
        let second_sock = second.socket().to_string();
        first.must(&["set-option", "-s", "@thread-marker", "kept"]);
        let thread_sock = first_sock.clone();
        std::thread::spawn(move || {
            let _guard = guard_worker_server(&thread_sock, "0");
            let rejected =
                run(&thread_sock, ["set-option", "-s", "@thread-marker", "bad"]).unwrap();
            assert_ne!(rejected.code(), 0);
        })
        .join()
        .unwrap();
        assert_eq!(
            first
                .must(&["show-options", "-sqv", "@thread-marker"])
                .stdout,
            "kept\n"
        );

        let _guard = guard_worker_server(&first_sock, "0");
        let other = run(&second_sock, ["display-message", "-p", "other"]).unwrap();
        assert_eq!(other.code(), 0);
        assert_eq!(other.stdout, "other\n");
    }

    #[test]
    fn local_names_come_from_the_fixed_options() {
        let server = Server::new();
        let root = server.root().to_str().unwrap().to_string();
        server.must(&[
            "new-window",
            "-d",
            "-t",
            "alpha:",
            "-n",
            "notes",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        server.must(&[
            "split-window",
            "-d",
            "-t",
            "alpha:notes",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "zeta",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let alpha_window = server.display("alpha:0", "#{window_id}");
        let notes_window = server.display("alpha:notes", "#{window_id}");
        let zeta_window = server.display("zeta:0", "#{window_id}");
        let alpha_pane = server.display("alpha:0", "#{pane_id}");
        let notes_panes: Vec<String> = server
            .must(&["list-panes", "-t", &notes_window, "-F", "#{pane_id}"])
            .stdout
            .split_whitespace()
            .map(str::to_string)
            .collect();
        assert_eq!(notes_panes.len(), 2);
        server.must(&["link-window", "-s", &notes_window, "-t", "zeta:"]);
        server.must(&["set-option", "-g", "@window_name", "GLOBAL_SESSION_WINDOW"]);
        server.must(&["set-option", "-g", "@pane_name", "GLOBAL_SESSION_PANE"]);
        server.must(&["set-option", "-wg", "@window_name", "GLOBAL_WINDOW_PARENT"]);
        server.must(&["set-option", "-wg", "@pane_name", "GLOBAL_PANE_PARENT"]);
        server.must(&[
            "set-option",
            "-w",
            "-t",
            &alpha_window,
            "@window_name",
            "   ",
        ]);
        server.must(&[
            "set-option",
            "-w",
            "-t",
            &notes_window,
            "@window_name",
            "linked local",
        ]);
        server.must(&[
            "set-option",
            "-p",
            "-t",
            &notes_panes[0],
            "@pane_name",
            "pane local",
        ]);
        server.must(&["set-option", "-p", "-t", &notes_panes[1], "@pane_name", ""]);

        for empty in [false, true] {
            if empty {
                server.must(&["set-option", "-g", "@goto-window-name-option", ""]);
                server.must(&["set-option", "-g", "@goto-pane-name-option", ""]);
            }
            let disabled = load_pane_records(server.socket(), "", "", "", "", None).unwrap();
            assert!(disabled
                .iter()
                .all(|record| record.window_custom_name.is_empty()));
            assert!(disabled
                .iter()
                .all(|record| record.pane_custom_name.is_empty()));
        }
        assert_eq!(
            local_option(&server, "-wv", &notes_window, "@window_name"),
            "linked local"
        );
        assert_eq!(
            local_option(&server, "-pv", &notes_panes[0], "@pane_name"),
            "pane local"
        );

        server.must(&[
            "set-option",
            "-g",
            "@goto-window-name-option",
            "@window_name",
        ]);
        server.must(&["set-option", "-g", "@goto-pane-name-option", "@pane_name"]);
        let records = load_pane_records(server.socket(), "", "", "", "", None).unwrap();
        let listed = server.must(&["list-sessions", "-F", "#{session_name}"]);
        let listed_sessions: std::collections::BTreeSet<_> =
            listed.stdout.split_whitespace().collect();
        assert_eq!(
            records
                .iter()
                .map(|record| record.session_name.as_str())
                .collect::<std::collections::BTreeSet<_>>(),
            listed_sessions
        );
        let linked: Vec<_> = records
            .iter()
            .filter(|record| record.window_id == notes_window)
            .collect();
        assert_eq!(
            linked
                .iter()
                .map(|record| record.session_name.as_str())
                .collect::<std::collections::BTreeSet<_>>(),
            std::collections::BTreeSet::from(["alpha", "zeta"])
        );
        assert!(linked
            .iter()
            .all(|record| record.window_custom_name == "linked local"));
        let spaced: Vec<_> = records
            .iter()
            .filter(|record| record.window_id == alpha_window)
            .collect();
        assert!(!spaced.is_empty());
        assert!(spaced
            .iter()
            .all(|record| record.window_custom_name == "   "));
        let unset: Vec<_> = records
            .iter()
            .filter(|record| record.window_id == zeta_window)
            .collect();
        assert!(!unset.is_empty());
        assert!(unset
            .iter()
            .all(|record| record.window_custom_name.is_empty()));
        assert_eq!(
            server.display(&zeta_window, "#{@window_name}"),
            "GLOBAL_WINDOW_PARENT"
        );

        for record in &records {
            assert!(!record.window_custom_name.contains("GLOBAL_"));
            assert!(!record.pane_custom_name.contains("GLOBAL_"));
        }
        let by_pane: std::collections::BTreeMap<_, _> = records
            .iter()
            .map(|record| {
                (
                    (record.session_name.as_str(), record.pane_id.as_str()),
                    record,
                )
            })
            .collect();
        for session_name in ["alpha", "zeta"] {
            assert_eq!(
                by_pane[&(session_name, notes_panes[0].as_str())].pane_custom_name,
                "pane local"
            );
            assert_eq!(
                by_pane[&(session_name, notes_panes[1].as_str())].pane_custom_name,
                ""
            );
        }
        assert_eq!(
            by_pane[&("alpha", alpha_pane.as_str())].pane_custom_name,
            ""
        );
        assert_eq!(
            server.display(&alpha_pane, "#{@pane_name}"),
            "GLOBAL_PANE_PARENT"
        );
        assert_eq!(
            local_option(&server, "-pv", &notes_panes[1], "@pane_name"),
            ""
        );

        let listed = server.must(&["list-panes", "-a", "-F", STRUCT_FORMAT]);
        let lines: Vec<_> = listed.stdout.split_terminator('\n').collect();
        assert_eq!(lines.len(), records.len());
        for (line, record) in lines.iter().zip(&records) {
            let parts: Vec<_> = line.split('\u{1f}').collect();
            assert_eq!(parts.len(), STRUCT_NAMES.len(), "{line}");
            let expected = structural_record(
                &parts,
                local_option(&server, "-wv", parts[3], "@window_name"),
                local_option(&server, "-pv", parts[7], "@pane_name"),
            );
            assert_eq!(record, &expected);
        }

        let fixed = load_name_settings(server.socket()).unwrap();
        server.must(&["set-option", "-g", "@goto-window-name-option", "@changed"]);
        server.must(&[
            "set-option",
            "-g",
            "@goto-pane-name-option",
            "@changed_pane",
        ]);
        let kept = load_pane_records(server.socket(), "", "", "", "", Some(&fixed)).unwrap();
        assert_eq!(kept, records);
        let reread = load_pane_records(server.socket(), "", "", "", "", None).unwrap();
        assert!(reread
            .iter()
            .all(|record| record.window_custom_name.is_empty()));
        assert!(reread
            .iter()
            .all(|record| record.pane_custom_name.is_empty()));
        server.must(&[
            "set-option",
            "-g",
            "@goto-window-name-option",
            "not a token",
        ]);
        assert!(load_pane_records(server.socket(), "", "", "", "", Some(&fixed)).is_ok());
        assert!(load_pane_records(server.socket(), "", "", "", "", None).is_err());

        let missing = server.root().join("missing-parent").join("sock");
        let err = read_list_panes(missing.to_str().unwrap(), "#{pane_id}").unwrap_err();
        assert!(err.to_string().contains("tmux list-panes failed"), "{err}");
    }

    #[test]
    fn rename_stores_literal_native_names_and_local_options() {
        let server = Server::new();
        let root = server.root().to_str().unwrap().to_string();
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "beta",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let session = server.display("alpha:0", "#{session_id}");
        let window = server.display("alpha:0", "#{window_id}");
        let pane = server.display("alpha:0", "#{pane_id}");
        let native = NameSettings {
            window_option: String::new(),
            pane_option: String::new(),
        };
        let session_node = test_node(NodeKind::Session, &session, "", "");
        let target = read_rename_target(server.socket(), &session_node, &native).unwrap();
        assert_eq!(target.label, "Session name");
        assert_eq!(target.value, "alpha");
        let literal = "zeta 한글 ' \" $HOME #{pid} ##{pid} #(printf x)";
        save_rename(server.socket(), &target, literal).unwrap();
        assert_eq!(
            server.display(&format!("{session}:"), "#{session_name}"),
            literal
        );

        let empty = save_rename(server.socket(), &target, "");
        assert_eq!(empty.unwrap_err().to_string(), "The name cannot be empty.");
        let control = save_rename(server.socket(), &target, "bad\nname");
        assert_eq!(
            control.unwrap_err().to_string(),
            "Names cannot contain control characters."
        );
        assert_eq!(
            server.display(&format!("{session}:"), "#{session_name}"),
            literal
        );
        server.must(&[
            "new-session",
            "-d",
            "-s",
            "duplicate",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let duplicate = save_rename(server.socket(), &target, "duplicate").unwrap_err();
        assert!(duplicate.to_string().contains("duplicate"), "{duplicate}");
        assert_eq!(
            server.display(&format!("{session}:"), "#{session_name}"),
            literal
        );

        server.must(&["set-option", "-w", "-t", &window, "automatic-rename", "on"]);
        let window_node = test_node(NodeKind::Window, &session, &window, &pane);
        for name in [
            ";",
            "-leading",
            "window 한글 ' \" $HOME #{pid} ##{pid} #(printf x)",
        ] {
            let target = read_rename_target(server.socket(), &window_node, &native).unwrap();
            assert_eq!(target.label, "Window name");
            assert_eq!(target.option, "");
            save_rename(server.socket(), &target, name).unwrap();
            assert_eq!(server.display(&window, "#{window_name}"), name);
        }
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "automatic-rename"])
                .stdout,
            "off\n"
        );

        let pane_node = test_node(NodeKind::Pane, &session, &window, &pane);
        let missing_option = read_rename_target(server.socket(), &pane_node, &native).unwrap_err();
        assert_eq!(
            missing_option.to_string(),
            "Set @goto-pane-name-option to a user-option key to rename panes."
        );

        server.must(&["set-option", "-g", "@goto-window-name-option", "@label"]);
        server.must(&["set-option", "-g", "@goto-pane-name-option", "@task"]);
        server.must(&["set-option", "-wg", "@label", "parent window"]);
        server.must(&["set-option", "-wg", "@task", "parent pane"]);
        server.must(&["set-option", "-w", "-t", &window, "automatic-rename", "on"]);
        server.must(&["link-window", "-s", &window, "-t", "beta:"]);
        let names = load_name_settings(server.socket()).unwrap();
        let target = read_rename_target(server.socket(), &window_node, &names).unwrap();
        assert_eq!(target.value, "");
        assert_eq!(target.label, "Window option @label");
        assert_eq!(target.option, "@label");
        server.must(&["set-option", "-g", "@goto-window-name-option", "@changed"]);
        let value = "linked 한글 #{pid}";
        save_rename(server.socket(), &target, value).unwrap();
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "@label"])
                .stdout,
            format!("{value}\n")
        );
        assert_eq!(
            server
                .must(&["show-options", "-wqv", "-t", &window, "@changed"])
                .stdout,
            ""
        );
        assert_eq!(
            server
                .must(&["show-options", "-wv", "-t", &window, "automatic-rename"])
                .stdout,
            "on\n"
        );
        let linked = load_pane_records(server.socket(), "", "", "", "", Some(&names)).unwrap();
        let linked_windows: Vec<_> = linked
            .iter()
            .filter(|record| record.window_id == window)
            .map(|record| record.session_name.as_str())
            .collect();
        assert_eq!(linked_windows.len(), 2);
        assert!(linked
            .iter()
            .filter(|record| record.window_id == window)
            .all(|record| record.window_custom_name == value));
        save_rename(server.socket(), &target, "").unwrap();
        assert_eq!(
            server
                .must(&["show-options", "-wqv", "-t", &window, "@label"])
                .stdout,
            ""
        );
        assert_eq!(
            server.must(&["show-options", "-wgv", "@label"]).stdout,
            "parent window\n"
        );

        let pane_target = read_rename_target(server.socket(), &pane_node, &names).unwrap();
        assert_eq!(pane_target.value, "");
        assert_eq!(pane_target.label, "Pane option @task");
        let sentinel = server.root().join("injected");
        let pane_value = format!(
            "pane 한글 ' \" $HOME #{{pid}} ; $(touch {})",
            sentinel.display()
        );
        save_rename(server.socket(), &pane_target, &pane_value).unwrap();
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            format!("{pane_value}\n")
        );
        assert!(!sentinel.exists());
        let panes = load_pane_records(server.socket(), "", "", "", "", Some(&names)).unwrap();
        assert_eq!(
            panes
                .iter()
                .filter(|record| record.pane_id == pane && record.pane_custom_name == pane_value)
                .count(),
            2
        );
        save_rename(server.socket(), &pane_target, "").unwrap();
        assert_eq!(
            server
                .must(&["show-options", "-pqv", "-t", &pane, "@task"])
                .stdout,
            ""
        );
        assert_eq!(
            server.must(&["show-options", "-wgv", "@task"]).stdout,
            "parent pane\n"
        );

        let victim = server.must(&[
            "new-window",
            "-d",
            "-P",
            "-F",
            "#{window_id}",
            "-c",
            &root,
            "--",
            "sleep",
            "300",
        ]);
        let victim_id = one_line(&victim.stdout);
        let victim_node = test_node(NodeKind::Window, &session, &victim_id, &pane);
        let victim_target = read_rename_target(server.socket(), &victim_node, &native).unwrap();
        server.must(&["kill-window", "-t", &victim_id]);
        let missing = save_rename(server.socket(), &victim_target, "missing target").unwrap_err();
        assert!(!missing.to_string().is_empty());
        let _ = fs::metadata(&sentinel);
    }

    fn row(
        session: &str,
        windows: &str,
        window: &str,
        windex: &str,
        wactive: &str,
        pane: &str,
        pindex: &str,
        pactive: &str,
    ) -> String {
        [
            session, "name", windows, window, windex, "win", wactive, pane, pindex, "title",
            "sleep", "/tmp", pactive, "0", "", "", "", "0", "0",
        ]
        .into_iter()
        .map(shell_quote)
        .collect::<Vec<_>>()
        .join(" ")
    }

    fn test_node(kind: NodeKind, session: &str, window: &str, pane: &str) -> Node {
        let key = match kind {
            NodeKind::Session => NodeKey::Session {
                session_id: session.to_string(),
            },
            NodeKind::Window => NodeKey::Window {
                session_id: session.to_string(),
                window_id: window.to_string(),
            },
            NodeKind::Pane => NodeKey::Pane {
                session_id: session.to_string(),
                window_id: window.to_string(),
                pane_id: pane.to_string(),
            },
        };
        Node {
            key,
            session_id: session.to_string(),
            session_name: String::new(),
            window_id: window.to_string(),
            window_index: 0,
            pane_id: pane.to_string(),
            pane_index: 0,
            target: String::new(),
            target_pane_id: pane.to_string(),
            display_name: String::new(),
            original_name: String::new(),
            process: String::new(),
            path: String::new(),
            location: String::new(),
            is_active_window: false,
            is_active_pane: false,
            main_name: String::new(),
            is_current_location: false,
            is_zoomed: false,
            is_sync: false,
            show_process: String::new(),
            count_or_path: String::new(),
            custom_name: String::new(),
        }
    }

    fn local_option(server: &Server, scope: &str, target: &str, name: &str) -> String {
        let result = server.tmux(&["show-options", scope, "-t", target, name]);
        if result.code != 0 {
            assert_eq!(result.stdout, "");
            return String::new();
        }
        assert!(result.stdout.ends_with('\n'), "{:?}", result.stdout);
        result.stdout[..result.stdout.len() - 1].to_string()
    }

    fn one_line(stdout: &str) -> String {
        stdout.strip_suffix('\n').unwrap_or(stdout).to_string()
    }

    const STRUCT_NAMES: [&str; 17] = [
        "session_id",
        "session_name",
        "session_windows",
        "window_id",
        "window_index",
        "window_name",
        "window_active",
        "pane_id",
        "pane_index",
        "pane_title",
        "pane_current_command",
        "pane_current_path",
        "pane_active",
        "pane_modal_flag",
        "window_modal_pane",
        "pane_zoomed_flag",
        "pane_synchronized",
    ];

    const STRUCT_FORMAT: &str = "#{session_id}\u{1f}#{session_name}\u{1f}#{session_windows}\u{1f}#{window_id}\u{1f}#{window_index}\u{1f}#{window_name}\u{1f}#{window_active}\u{1f}#{pane_id}\u{1f}#{pane_index}\u{1f}#{pane_title}\u{1f}#{pane_current_command}\u{1f}#{pane_current_path}\u{1f}#{pane_active}\u{1f}#{pane_modal_flag}\u{1f}#{window_modal_pane}\u{1f}#{pane_zoomed_flag}\u{1f}#{pane_synchronized}";

    fn structural_record(
        parts: &[&str],
        window_custom: String,
        pane_custom: String,
    ) -> crate::tree::RawPaneRecord {
        assert_eq!(parts.len(), STRUCT_NAMES.len());
        crate::tree::RawPaneRecord {
            session_id: parts[0].to_string(),
            session_name: parts[1].to_string(),
            session_windows: parts[2].parse().unwrap(),
            window_id: parts[3].to_string(),
            window_index: parts[4].parse().unwrap(),
            window_name: parts[5].to_string(),
            window_active: parts[6].parse().unwrap(),
            pane_id: parts[7].to_string(),
            pane_index: parts[8].parse().unwrap(),
            pane_title: parts[9].to_string(),
            pane_current_command: parts[10].to_string(),
            pane_current_path: parts[11].to_string(),
            pane_active: parts[12].parse().unwrap(),
            pane_modal_flag: parts[13].parse().unwrap(),
            window_modal_pane: parts[14].to_string(),
            window_custom_name: window_custom,
            pane_custom_name: pane_custom,
            pane_zoomed_flag: parts[15].parse().unwrap(),
            pane_synchronized: parts[16].parse().unwrap(),
        }
    }

    #[derive(Debug)]
    #[allow(dead_code)]
    enum Json {
        Null,
        Bool(bool),
        Number(i64),
        String(String),
        Array(Vec<Json>),
        Object(Vec<(String, Json)>),
    }

    struct Parser<'a> {
        src: &'a str,
        index: usize,
    }

    fn parse_json(src: &str) -> Json {
        let mut parser = Parser { src, index: 0 };
        let value = parser.value();
        parser.skip();
        assert!(parser.done(), "trailing JSON");
        value
    }

    impl Parser<'_> {
        fn value(&mut self) -> Json {
            self.skip();
            match self.peek() {
                Some('{') => self.object(),
                Some('[') => self.array(),
                Some('"') => Json::String(self.string()),
                Some('t') => self.keyword("true", Json::Bool(true)),
                Some('f') => self.keyword("false", Json::Bool(false)),
                Some('n') => self.keyword("null", Json::Null),
                Some('-') | Some('0'..='9') => self.number(),
                other => panic!("bad JSON at {}: {other:?}", self.index),
            }
        }

        fn object(&mut self) -> Json {
            self.bump('{');
            let mut entries = Vec::new();
            self.skip();
            if self.peek() == Some('}') {
                self.bump('}');
                return Json::Object(entries);
            }
            loop {
                self.skip();
                let key = self.string();
                self.skip();
                self.bump(':');
                let value = self.value();
                entries.push((key, value));
                self.skip();
                match self.peek() {
                    Some(',') => self.bump(','),
                    Some('}') => {
                        self.bump('}');
                        break;
                    }
                    other => panic!("bad object at {}: {other:?}", self.index),
                }
            }
            Json::Object(entries)
        }

        fn array(&mut self) -> Json {
            self.bump('[');
            let mut items = Vec::new();
            self.skip();
            if self.peek() == Some(']') {
                self.bump(']');
                return Json::Array(items);
            }
            loop {
                items.push(self.value());
                self.skip();
                match self.peek() {
                    Some(',') => self.bump(','),
                    Some(']') => {
                        self.bump(']');
                        break;
                    }
                    other => panic!("bad array at {}: {other:?}", self.index),
                }
            }
            Json::Array(items)
        }

        fn string(&mut self) -> String {
            self.bump('"');
            let mut text = String::new();
            loop {
                match self.next() {
                    '"' => break,
                    '\\' => text.push(self.escape()),
                    ch => text.push(ch),
                }
            }
            text
        }

        fn escape(&mut self) -> char {
            match self.next() {
                '"' => '"',
                '\\' => '\\',
                '/' => '/',
                'b' => '\u{8}',
                'f' => '\u{c}',
                'n' => '\n',
                'r' => '\r',
                't' => '\t',
                'u' => {
                    let hex: String = (0..4).map(|_| self.next()).collect();
                    let code = u32::from_str_radix(&hex, 16).expect("unicode escape");
                    char::from_u32(code).expect("unicode scalar")
                }
                ch => panic!("bad escape {ch}"),
            }
        }

        fn number(&mut self) -> Json {
            let start = self.index;
            if self.peek() == Some('-') {
                self.bump('-');
            }
            while matches!(self.peek(), Some('0'..='9')) {
                self.index += 1;
            }
            let text = &self.src[start..self.index];
            Json::Number(text.parse().expect("integer"))
        }

        fn keyword(&mut self, word: &str, value: Json) -> Json {
            assert!(self.src[self.index..].starts_with(word));
            self.index += word.len();
            value
        }

        fn skip(&mut self) {
            while matches!(self.peek(), Some(' ' | '\n' | '\r' | '\t')) {
                self.index += 1;
            }
        }

        fn peek(&self) -> Option<char> {
            self.src[self.index..].chars().next()
        }

        fn next(&mut self) -> char {
            let ch = self.peek().expect("unexpected end");
            self.index += ch.len_utf8();
            ch
        }

        fn bump(&mut self, expected: char) {
            let ch = self.next();
            assert_eq!(ch, expected);
        }

        fn done(&self) -> bool {
            self.index == self.src.len()
        }
    }

    fn json_key<'a>(value: &'a Json, key: &str) -> &'a Json {
        match value {
            Json::Object(entries) => entries
                .iter()
                .find(|(name, _)| name == key)
                .map(|(_, value)| value)
                .unwrap_or_else(|| panic!("missing {key}")),
            _ => panic!("expected object"),
        }
    }

    fn json_str(value: &Json) -> &str {
        match value {
            Json::String(text) => text,
            _ => panic!("expected string"),
        }
    }

    fn json_i32(value: &Json) -> i32 {
        match value {
            Json::Number(number) => i32::try_from(*number).expect("field fits i32"),
            _ => panic!("expected number"),
        }
    }

    fn json_array(value: &Json) -> &[Json] {
        match value {
            Json::Array(items) => items,
            _ => panic!("expected array"),
        }
    }

    fn json_record(value: &Json) -> crate::tree::RawPaneRecord {
        crate::tree::RawPaneRecord {
            session_id: json_str(json_key(value, "session_id")).to_string(),
            session_name: json_str(json_key(value, "session_name")).to_string(),
            session_windows: json_i32(json_key(value, "session_windows")),
            window_id: json_str(json_key(value, "window_id")).to_string(),
            window_index: json_i32(json_key(value, "window_index")),
            window_name: json_str(json_key(value, "window_name")).to_string(),
            window_active: json_i32(json_key(value, "window_active")),
            pane_id: json_str(json_key(value, "pane_id")).to_string(),
            pane_index: json_i32(json_key(value, "pane_index")),
            pane_title: json_str(json_key(value, "pane_title")).to_string(),
            pane_current_command: json_str(json_key(value, "pane_current_command")).to_string(),
            pane_current_path: json_str(json_key(value, "pane_current_path")).to_string(),
            pane_active: json_i32(json_key(value, "pane_active")),
            pane_modal_flag: json_i32(json_key(value, "pane_modal_flag")),
            window_modal_pane: json_str(json_key(value, "window_modal_pane")).to_string(),
            window_custom_name: json_str(json_key(value, "window_custom_name")).to_string(),
            pane_custom_name: json_str(json_key(value, "pane_custom_name")).to_string(),
            pane_zoomed_flag: json_i32(json_key(value, "pane_zoomed_flag")),
            pane_synchronized: json_i32(json_key(value, "pane_synchronized")),
        }
    }
}
