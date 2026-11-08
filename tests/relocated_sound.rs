use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;

struct TempRoot(std::path::PathBuf);

impl Drop for TempRoot {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn copy_tree(from: &Path, to: &Path) {
    fs::create_dir_all(to).unwrap();
    for entry in fs::read_dir(from).unwrap() {
        let entry = entry.unwrap();
        let target = to.join(entry.file_name());
        if entry.file_type().unwrap().is_dir() {
            copy_tree(&entry.path(), &target);
        } else {
            fs::copy(entry.path(), target).unwrap();
        }
    }
}

fn executable(path: &Path, body: &str) {
    fs::write(path, body).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

#[test]
fn installed_sound_works_after_the_build_checkout_is_deleted() {
    let temp =
        TempRoot(std::env::temp_dir().join(format!("goto-relocated-{}", std::process::id())));
    fs::create_dir(&temp.0).unwrap();
    let source = temp.0.join("source");
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"));
    copy_tree(&repo.join("src"), &source.join("src"));
    for name in ["Cargo.toml", "Cargo.lock", "VERSION"] {
        fs::copy(repo.join(name), source.join(name)).unwrap();
    }
    let build = Command::new(env!("CARGO"))
        .args(["build", "--locked", "--offline", "--target-dir"])
        .arg(temp.0.join("target"))
        .current_dir(&source)
        .output()
        .unwrap();
    assert!(
        build.status.success(),
        "{}",
        String::from_utf8_lossy(&build.stderr)
    );

    let plugin = temp.0.join("installed plugin's #root");
    let bin = plugin.join("bin");
    fs::create_dir_all(&bin).unwrap();
    copy_tree(&repo.join("sounds"), &plugin.join("sounds"));
    let binary = bin.join("tmux-goto");
    fs::copy(temp.0.join("target/debug/tmux-goto"), &binary).unwrap();
    fs::remove_dir_all(&source).unwrap();
    let tools = temp.0.join("tools");
    fs::create_dir(&tools).unwrap();
    executable(
        &tools.join("tmux"),
        r#"#!/bin/sh
case "$*" in
  *display-message*) printf '123\n/relocated-sound\n' ;;
  *'@goto-bell-sound-file'*)
    if [ "$SOUND_SETTING" != unset ]; then printf '%s\n' "$SOUND_SETTING"; fi ;;
esac
"#,
    );
    executable(
        &tools.join("pw-play"),
        "#!/bin/sh\nprintf '%s\\n' \"$1\" > \"$PLAYER_LOG\"\n",
    );
    let log = temp.0.join("player-log");
    let explicit = temp.0.join("custom sound.wav");
    fs::write(&explicit, b"RIFF").unwrap();
    for (setting, expected) in [
        ("unset".to_string(), plugin.join("sounds/bell.wav")),
        (String::new(), plugin.join("sounds/bell.wav")),
        (explicit.to_str().unwrap().to_string(), explicit.clone()),
        ("~/custom sound.wav".to_string(), explicit),
    ] {
        let _ = fs::remove_file(&log);
        let output = Command::new(&binary)
            .args([
                "sound",
                "--socket",
                "/relocated-sound",
                "--server-pid",
                "123",
            ])
            .env("PATH", &tools)
            .env("HOME", &temp.0)
            .env("TMUX_GOTO_SOUND_SYSTEM", "Linux")
            .env("TMUX_GOTO_AUDIO_LOCK_DIRECTORY", temp.0.join("locks"))
            .env("PLAYER_LOG", &log)
            .env("SOUND_SETTING", &setting)
            .current_dir(&temp.0)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "setting {setting:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            fs::read_to_string(&log).unwrap(),
            format!("{}\n", expected.display())
        );
    }
}
