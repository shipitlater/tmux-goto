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
    assert!(output.status.success(), "stderr: {}", String::from_utf8_lossy(&output.stderr));
    let mut expected = version_line().as_bytes().to_vec();
    expected.push(b'\n');
    assert_eq!(output.stdout, expected);
    assert!(output.stderr.is_empty());
}
