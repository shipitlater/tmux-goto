use std::process::Command;

fn version_line() -> &'static str {
    include_str!("../VERSION").trim_end_matches(['\r', '\n'])
}

#[test]
fn version_flag_prints_the_version_line() {
    let output = Command::new(env!("CARGO_BIN_EXE_tmux-goto"))
        .arg("--version")
        .output()
        .expect("spawn tmux-goto");
    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let mut expected = version_line().as_bytes().to_vec();
    expected.push(b'\n');
    assert_eq!(output.stdout, expected);
    assert!(output.stderr.is_empty());
}

#[test]
fn help_flags_list_picker_and_subcommand_arguments_without_tmux() {
    for command in [None, Some("sound"), Some("hooks")] {
        for flag in ["-h", "--help"] {
            let mut request = Command::new(env!("CARGO_BIN_EXE_tmux-goto"));
            if let Some(command) = command {
                request.arg(command);
            }
            let output = request.arg(flag).env_remove("TMUX").output().unwrap();
            assert!(output.status.success(), "{command:?} {flag}: {output:?}");
            assert!(output.stderr.is_empty(), "{output:?}");
            let help = String::from_utf8(output.stdout).unwrap();
            assert!(help.contains("--socket"), "{help}");
            if command.is_none() {
                for argument in ["--client", "--session", "--window", "--pane"] {
                    assert!(help.contains(argument), "{help}");
                }
            } else {
                assert!(help.contains("--server-pid"), "{help}");
            }
        }
    }
}
