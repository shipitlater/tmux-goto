use std::env;
use std::io::{self, Write};
use std::process::ExitCode;

fn version() -> &'static str {
    include_str!("../VERSION").trim_end_matches(['\r', '\n'])
}

fn main() -> ExitCode {
    let mut args = env::args().skip(1);
    if args.next().as_deref() == Some("--version") && args.next().is_none() {
        let mut stdout = io::stdout().lock();
        if writeln!(stdout, "{}", version()).is_err() {
            return ExitCode::from(1);
        }
        ExitCode::SUCCESS
    } else {
        eprintln!("tmux-goto: only --version is available");
        ExitCode::from(2)
    }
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
