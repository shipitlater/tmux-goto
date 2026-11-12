//! Native driver for the existing isolated handoff scenarios.

use std::env;
use std::process::ExitCode;
use tmux_goto::tmux;

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.len() != 6 {
        eprintln!("handoff-driver: expected socket, picker, client, target, expected pane, and server PID");
        return ExitCode::from(2);
    }
    // These scenarios submit a handoff from outside the picker's process.
    // Match the signal policy the real UI establishes before this call.
    unsafe { libc::signal(libc::SIGHUP, libc::SIG_IGN) };
    let result = (|| {
        let pid = if args[5].is_empty() {
            tmux::read_server_pid(&args[0])?
        } else {
            args[5].clone()
        };
        tmux::queue_picker_handoff(&args[0], &args[1], &args[2], &args[3], &args[4], &pid)
    })();
    match result {
        Ok(code) => {
            println!("{code}");
            ExitCode::SUCCESS
        }
        Err(err) => {
            eprintln!("handoff-driver: {err}");
            ExitCode::from(1)
        }
    }
}
