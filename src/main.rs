use std::env;
use std::io::{self, Write};
use std::process::ExitCode;

use tmux_goto::cli;
use tmux_goto::hooks::{self, HookAction};
use tmux_goto::tmux;
use tmux_goto::ui::app::{self, PickerArgs};

fn version() -> &'static str {
    include_str!("../VERSION").trim_end_matches(['\r', '\n'])
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let help = args
        .iter()
        .any(|arg| matches!(arg.as_str(), "-h" | "--help"));
    if args.first().map(String::as_str) == Some("--version") {
        if args.len() == 1 {
            return print_version();
        }
        eprintln!("tmux-goto: only --version is available");
        return ExitCode::from(2);
    }
    if args.first().map(String::as_str) == Some("hooks") {
        if help {
            return print_help("usage: tmux-goto hooks install|remove --socket PATH --server-pid PID\n\nRegister or remove Goto hooks on the specified tmux server.\n");
        }
        return hooks_main(&args[1..]);
    }
    if args.first().map(String::as_str) == Some("sound") && help {
        return print_help("usage: tmux-goto sound --socket PATH --server-pid PID [--pane PANE]\n\nPlay one Goto bell on the specified tmux server.\n");
    }
    if let Some(code) = cli::run_if_server(&args) {
        return ExitCode::from(code as u8);
    }
    if help {
        return print_help(concat!(
            "usage: tmux-goto --socket SOCKET --client TTY --session ID --window ID --pane ID\n\n",
            "tmux Goto tree picker\n\n",
            "  --socket SOCKET  tmux socket path\n",
            "  --client TTY     client tty\n",
            "  --session ID     original session ID\n",
            "  --window ID      original window ID\n",
            "  --pane ID        original pane ID\n",
        ));
    }
    match parse_picker(&args) {
        Ok(picker) => ExitCode::from(app::run(picker) as u8),
        Err(message) => {
            eprintln!("tmux-goto: {message}");
            ExitCode::from(2)
        }
    }
}

fn print_help(text: &str) -> ExitCode {
    if io::stdout().lock().write_all(text.as_bytes()).is_err() {
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}

fn print_version() -> ExitCode {
    let mut stdout = io::stdout().lock();
    if writeln!(stdout, "{}", version()).is_err() {
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}

fn hooks_main(args: &[String]) -> ExitCode {
    let request = match parse_hooks(args) {
        Ok(request) => request,
        Err(message) => {
            eprintln!("tmux-goto: {message}");
            return ExitCode::from(2);
        }
    };
    match run_hooks(&request) {
        Ok(message) => {
            let mut stdout = io::stdout().lock();
            if writeln!(stdout, "{message}").is_err() {
                return ExitCode::from(1);
            }
            ExitCode::SUCCESS
        }
        Err(err) => {
            eprintln!("tmux-goto: {err}");
            ExitCode::from(1)
        }
    }
}

struct HooksRequest {
    action: HookAction,
    socket: String,
    server_pid: String,
}

fn parse_hooks(args: &[String]) -> Result<HooksRequest, String> {
    let usage = "usage: tmux-goto hooks install|remove --socket PATH --server-pid PID";
    let Some(action_name) = args.first() else {
        return Err(usage.to_string());
    };
    let action = match action_name.as_str() {
        "install" => HookAction::Install,
        "remove" => HookAction::Remove,
        _ => return Err(usage.to_string()),
    };
    let mut socket = None;
    let mut server_pid = None;
    let mut rest = args[1..].iter();
    while let Some(arg) = rest.next() {
        let missing = |flag: &str| format!("missing value for {flag}");
        match arg.as_str() {
            "--socket" => {
                socket = Some(rest.next().ok_or_else(|| missing("--socket"))?.clone());
            }
            "--server-pid" => {
                let value = rest.next().ok_or_else(|| missing("--server-pid"))?;
                if value.is_empty() || !value.bytes().all(|byte| byte.is_ascii_digit()) {
                    return Err("server PID must be an integer".to_string());
                }
                server_pid = Some(value.clone());
            }
            other => return Err(format!("unexpected argument {other}")),
        }
    }
    let socket = socket.ok_or("missing --socket")?;
    let server_pid = server_pid.ok_or("missing --server-pid")?;
    Ok(HooksRequest {
        action,
        socket,
        server_pid,
    })
}

fn parse_picker(args: &[String]) -> Result<PickerArgs, String> {
    let usage = "usage: tmux-goto --socket SOCKET --client TTY --session ID --window ID --pane ID";
    let mut socket = None;
    let mut client = None;
    let mut session = None;
    let mut window = None;
    let mut pane = None;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let missing = |flag: &str| format!("missing value for {flag}");
        match arg.as_str() {
            "--socket" => {
                socket = Some(rest.next().ok_or_else(|| missing("--socket"))?.clone());
            }
            "--client" => {
                client = Some(rest.next().ok_or_else(|| missing("--client"))?.clone());
            }
            "--session" => {
                session = Some(rest.next().ok_or_else(|| missing("--session"))?.clone());
            }
            "--window" => {
                window = Some(rest.next().ok_or_else(|| missing("--window"))?.clone());
            }
            "--pane" => {
                pane = Some(rest.next().ok_or_else(|| missing("--pane"))?.clone());
            }
            other => return Err(format!("unexpected argument {other}\n{usage}")),
        }
    }
    Ok(PickerArgs {
        socket: socket.ok_or_else(|| format!("missing --socket\n{usage}"))?,
        client: client.ok_or_else(|| format!("missing --client\n{usage}"))?,
        session: session.ok_or_else(|| format!("missing --session\n{usage}"))?,
        window: window.ok_or_else(|| format!("missing --window\n{usage}"))?,
        pane: pane.ok_or_else(|| format!("missing --pane\n{usage}"))?,
    })
}

fn run_hooks(request: &HooksRequest) -> Result<&'static str, tmux::Error> {
    let _guard = tmux::guard_worker_server(&request.socket, &request.server_pid);
    match request.action {
        HookAction::Install => hooks::install_hooks(&request.socket)?,
        HookAction::Remove => hooks::remove_hooks(&request.socket)?,
    }
    Ok(hooks::success_message(request.action))
}

#[cfg(test)]
mod tests {
    use super::version;

    #[test]
    fn version_is_a_single_nonempty_line() {
        let version = version();
        assert!(!version.is_empty());
        assert!(!version.contains('\n'));
        assert!(!version.contains('\r'));
    }
}
