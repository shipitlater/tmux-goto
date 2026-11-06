//! Process checks for `tmux-goto sound`. Fork paths run in the CLI child.

use super::{
    commands_for_system, default_lock_directory, linux_players_in, lock_identity, normalize_os,
    playback_system, sha256,
};
use crate::bell::BELL_PREFIX;
use crate::config::bundled_sound;
use crate::focus;
use crate::tmux::harness::{self, debug_binary, Server};
use std::fs::{self, File};
use std::io::Read;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

static NEXT_DIR: AtomicU64 = AtomicU64::new(0);

const PLAYER: &str = r#"
import json, os, pathlib, signal, subprocess, sys, time
control = json.loads(pathlib.Path(os.environ["FAKE_CONTROL"]).read_text())
name = pathlib.Path(sys.argv[0]).name
behavior = control.get(name, {})
null = os.stat(os.devnull)
extra = []
for fd in range(3, 256):
    try:
        os.fstat(fd)
        extra.append(fd)
    except OSError:
        pass
event = {
    "name": name,
    "argv": sys.argv[1:],
    "pid": os.getpid(),
    "parent": os.getppid(),
    "extra_fds": extra,
    "tmpdir": os.environ.get("TMPDIR"),
    "stdio_detached": all(os.fstat(fd).st_rdev == null.st_rdev for fd in (0, 1, 2)),
    "stdin_eof": os.read(0, 1) == b"",
}
if os.environ.get("SOUND_SOCKET") and os.environ.get("SOUND_PANE"):
    event["mark"] = subprocess.run(
        [os.environ["REAL_TMUX"], "-S", os.environ["SOUND_SOCKET"],
         "show-options", "-sqv", "@goto-bell-" + os.environ["SOUND_PANE"]],
        capture_output=True, text=True).stdout.strip()
fd = os.open(os.environ["FAKE_LOG"], os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
os.write(fd, (json.dumps(event) + "\n").encode())
os.close(fd)
print("player stdout must stay detached", flush=True)
print("player stderr must stay detached", file=sys.stderr, flush=True)
if behavior.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if behavior.get("release"):
    while not pathlib.Path(behavior["release"]).exists():
        time.sleep(0.01)
time.sleep(float(behavior.get("delay", 0)))
sys.exit(int(behavior.get("exit", 0)))
"#;

const FAKE_TMUX: &str = r#"#!/bin/sh
if [ -n "$HOLD_READY" ] && [ ! -f "$HOLD_RELEASE" ]; then
  : > "$HOLD_READY"
  while [ ! -f "$HOLD_RELEASE" ]; do
    /bin/sleep 0.02
  done
fi
if [ "$1" = "-S" ]; then
  shift 2
fi
cmd="$1"
shift
last=""
for arg in "$@"; do
  last=$arg
done
case "$cmd" in
  display-message)
    printf '%s\n%s\n' "$FAKE_TMUX_PID" "$FAKE_TMUX_SOCKET"
    ;;
  show-options)
    case "$last" in
      @goto-bell-sound) printf '%s\n' "$FAKE_SOUND" ;;
      @goto-bell-sound-file) printf '%s\n' "$FAKE_SOUND_FILE" ;;
    esac
    ;;
esac
exit 0
"#;

#[test]
fn sha256_matches_the_empty_and_abc_vectors() {
    assert_eq!(
        hex(&sha256(b"")),
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    assert_eq!(
        hex(&sha256(b"abc")),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
}

#[test]
fn lock_identity_matches_python_and_separates_socket_from_pid() {
    let socket = "/owned/server.sock";
    let pid = "123";
    let expected = Command::new("python3")
        .args([
            "-c",
            "import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()+b'\\0'+sys.argv[2].encode()).hexdigest())",
            socket,
            pid,
        ])
        .output()
        .expect("python3");
    assert!(
        expected.status.success(),
        "{}",
        String::from_utf8_lossy(&expected.stderr)
    );
    assert_eq!(
        lock_identity(socket, pid),
        String::from_utf8(expected.stdout).unwrap().trim()
    );
    assert_ne!(lock_identity(socket, pid), lock_identity(socket, "124"));
    assert_ne!(
        lock_identity(socket, pid),
        lock_identity("/owned/other.sock", pid)
    );
}

#[test]
fn bundled_sound_is_short_uncompressed_pcm() {
    let bytes = fs::read(bundled_sound()).unwrap();
    let wav = parse_wav(&bytes);
    assert_eq!(wav.format, 1, "PCM");
    assert_eq!(wav.channels, 1);
    assert_eq!(wav.bits, 16);
    let duration = wav.data_bytes as f64 / (wav.rate as f64 * wav.channels as f64 * 2.0);
    assert!(duration >= 0.2 && duration <= 0.5, "{duration}");
}

#[test]
fn macos_player_is_the_absolute_system_binary() {
    assert_eq!(normalize_os("macos"), "Darwin");
    assert_eq!(normalize_os("linux"), "Linux");
    assert_eq!(playback_system(None, "macos"), "Darwin");
    assert_eq!(playback_system(Some("Linux"), "macos"), "Linux");
    assert_eq!(playback_system(Some("other"), "macos"), "Darwin");
    let players = commands_for_system("Darwin").unwrap();
    assert_eq!(players, vec![PathBuf::from("/usr/bin/afplay")]);
    let root = unique_dir("players");
    let bin = root.join("bin");
    fs::create_dir(&bin).unwrap();
    for name in ["pw-play", "paplay", "aplay"] {
        let path = bin.join(name);
        fs::write(&path, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
    }
    let found = linux_players_in(bin.as_os_str());
    assert_eq!(
        found
            .iter()
            .map(|path| path.file_name().unwrap())
            .collect::<Vec<_>>(),
        ["pw-play", "paplay", "aplay"]
    );
    fs::remove_file(bin.join("pw-play")).unwrap();
    let skipped = linux_players_in(bin.as_os_str());
    assert_eq!(
        skipped
            .iter()
            .map(|path| path.file_name().unwrap())
            .collect::<Vec<_>>(),
        ["paplay", "aplay"]
    );
    assert!(commands_for_system("FreeBSD")
        .unwrap_err()
        .contains("not supported"));
    let _ = fs::remove_dir_all(&root);
}

#[test]
fn linux_fallback_stops_at_success_and_passes_one_literal_path() {
    let mut fx = Fixture::new();
    fx.set_control(r#"{"pw-play":{"exit":1}}"#);
    let run = fx.run("sock", "123", &[]);
    assert_eq!((run.code, run.stdout.as_str()), (0, ""));
    assert!(!run.stderr.contains("player stderr"));
    assert!(!run.stdout.contains("player stdout"));
    let played = fx.events();
    assert_eq!(names(&played), vec!["pw-play", "paplay"]);
    for event in &played {
        assert_eq!(event.argv, vec![fx.audio.to_string_lossy().to_string()]);
        assert!(event.stdio_detached, "{event:?}");
        assert!(event.stdin_eof, "{event:?}");
        assert!(event.extra_fds.is_empty(), "{event:?}");
    }
    assert!(!fx.root.join("injected").exists());
}

#[test]
fn linux_skips_missing_and_unstartable_players() {
    let mut fx = Fixture::new();
    fs::remove_file(fx.bin.join("pw-play")).unwrap();
    fs::write(fx.bin.join("paplay"), "#!/missing/interpreter\n").unwrap();
    fs::set_permissions(fx.bin.join("paplay"), fs::Permissions::from_mode(0o755)).unwrap();
    let run = fx.run("sock", "123", &[]);
    assert_eq!((run.code, run.stdout.as_str()), (0, ""), "{}", run.stderr);
    assert_eq!(names(&fx.events()), vec!["aplay"]);
}

#[test]
fn player_failures_and_missing_players_have_english_diagnostics() {
    let mut fx = Fixture::new();
    fx.set_control(r#"{"pw-play":{"exit":3},"paplay":{"exit":3},"aplay":{"exit":3}}"#);
    let failed = fx.run("sock", "123", &[]);
    assert_eq!(failed.code, 1);
    assert!(failed.stdout.is_empty());
    assert!(failed.stderr.starts_with("tmux-goto: "));
    assert!(
        failed.stderr.contains("audio playback failed"),
        "{}",
        failed.stderr
    );
    assert_eq!(names(&fx.events()), vec!["pw-play", "paplay", "aplay"]);
    for player in ["pw-play", "paplay", "aplay"] {
        fs::remove_file(fx.bin.join(player)).unwrap();
    }
    let missing = fx.run("sock", "123", &[]);
    assert_eq!(missing.code, 1);
    assert!(missing.stdout.is_empty());
    assert!(
        missing.stderr.contains("no audio player found"),
        "{}",
        missing.stderr
    );
}

#[test]
fn directory_fifo_and_unreadable_files_fail_before_playback() {
    let mut fx = Fixture::new();
    let fifo = fx.root.join("fifo");
    let c_path = std::ffi::CString::new(fifo.as_os_str().as_bytes()).unwrap();
    assert_eq!(unsafe { libc::mkfifo(c_path.as_ptr(), 0o600) }, 0);
    let unreadable = fx.root.join("unreadable.wav");
    fs::write(&unreadable, b"not readable").unwrap();
    fs::set_permissions(&unreadable, fs::Permissions::from_mode(0o000)).unwrap();
    let mut paths = vec![fx.root.join("missing.wav"), fx.root.clone(), fifo];
    if unsafe { libc::geteuid() } != 0 {
        paths.push(unreadable);
    }
    for path in paths {
        let run = fx.run(
            "sock",
            "123",
            &[("FAKE_SOUND_FILE", path.to_str().unwrap())],
        );
        assert_eq!(
            (run.code, run.stdout.as_str()),
            (1, ""),
            "{path:?}\n{}",
            run.stderr
        );
        assert!(
            run.stderr.contains("sound file"),
            "{path:?}\n{}",
            run.stderr
        );
        assert!(lock_files(&fx.lock_dir).is_empty(), "{path:?}");
    }
    assert!(fx.events().is_empty());
}

#[test]
fn private_lock_paths_are_rejected_before_playback() {
    let mut fx = Fixture::new();
    let socket = "sock";
    let pid = "123";
    let identity = lock_identity(socket, pid);
    fs::create_dir_all(&fx.lock_dir).unwrap();
    fs::set_permissions(&fx.lock_dir, fs::Permissions::from_mode(0o755)).unwrap();
    let loose = fx.run(socket, pid, &[]);
    assert_eq!(loose.code, 1, "{}", loose.stderr);
    assert!(
        loose.stderr.contains("private to the current user"),
        "{}",
        loose.stderr
    );
    assert!(fx.events().is_empty());

    fs::remove_dir(&fx.lock_dir).unwrap();
    fs::write(&fx.lock_dir, b"not a directory").unwrap();
    let file_dir = fx.run(socket, pid, &[]);
    assert_eq!(file_dir.code, 1, "{}", file_dir.stderr);
    assert!(
        file_dir.stderr.contains("audio lock"),
        "{}",
        file_dir.stderr
    );
    fs::remove_file(&fx.lock_dir).unwrap();

    fs::create_dir(&fx.lock_dir).unwrap();
    fs::set_permissions(&fx.lock_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let lock = fx.lock_dir.join(format!("{identity}.lock"));
    fs::write(&lock, b"").unwrap();
    fs::set_permissions(&lock, fs::Permissions::from_mode(0o666)).unwrap();
    let open_file = fx.run(socket, pid, &[]);
    assert_eq!(open_file.code, 1, "{}", open_file.stderr);
    assert!(
        open_file.stderr.contains("private regular file"),
        "{}",
        open_file.stderr
    );
    fs::remove_file(&lock).unwrap();
    std::os::unix::fs::symlink("elsewhere", &lock).unwrap();
    let linked = fx.run(socket, pid, &[]);
    assert_eq!(linked.code, 1, "{}", linked.stderr);
    assert!(linked.stderr.contains("audio lock"), "{}", linked.stderr);
    assert!(fx.events().is_empty());
}

#[test]
fn overlap_is_dropped_and_locks_follow_socket_and_pid() {
    let mut fx = Fixture::new();
    let release = fx.root.join("release");
    fx.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 0.0,
            release: Some(release.clone()),
            ignore_term: false,
        },
    )]));
    let first = fx.start("sock", "123", &[]);
    fx.wait_events(1);
    let dropped = fx.run("sock", "123", &[]);
    assert_eq!((dropped.code, dropped.stdout.as_str()), (0, ""));
    assert_eq!(fx.events().len(), 1);
    let other_pid = fx.start("sock", "124", &[]);
    let other_socket = fx.start("other", "123", &[]);
    fx.wait_events(3);
    let locks = lock_files(&fx.lock_dir);
    assert_eq!(locks.len(), 3, "{locks:?}");
    let inodes = inodes_of(&locks);
    assert_eq!(mode_of(&fx.lock_dir) & 0o777, 0o700);
    assert!(locks.iter().all(|path| mode_of(path) & 0o777 == 0o600));
    File::create(&release).unwrap();
    for index in [first, other_pid, other_socket] {
        let run = fx.finish(index, Duration::from_secs(3));
        assert_eq!(
            (run.code, run.stdout.as_str(), run.stderr.as_str()),
            (0, "", "")
        );
    }
    assert_eq!(inodes_of(&locks), inodes);
    let again = fx.run("sock", "123", &[]);
    assert_eq!(again.code, 0, "{}", again.stderr);
    assert_eq!(inodes_of(&locks), inodes, "the lock file was replaced");
}

#[test]
fn fallbacks_share_one_timeout_and_reap_the_player() {
    let mut fx = Fixture::new();
    fx.set_control(&control(&[
        (
            "pw-play",
            Player {
                exit: 1,
                delay: 6.0,
                release: None,
                ignore_term: false,
            },
        ),
        (
            "paplay",
            Player {
                exit: 0,
                delay: 30.0,
                release: None,
                ignore_term: true,
            },
        ),
    ]));
    let started = Instant::now();
    let run = fx.run_timeout("sock", "123", &[], Duration::from_secs(14));
    let elapsed = started.elapsed();
    assert_eq!(run.code, 1, "{}", run.stderr);
    assert!(run.stdout.is_empty());
    assert!(
        run.stderr.contains("timed out after 10 seconds"),
        "{}",
        run.stderr
    );
    assert!(elapsed >= Duration::from_secs(9), "{elapsed:?}");
    assert!(elapsed < Duration::from_secs(14), "{elapsed:?}");
    let played = fx.events();
    assert_eq!(names(&played), vec!["pw-play", "paplay"]);
    assert!(played.iter().all(|event| !process_exists(event.pid)));
    fx.set_control("{}");
    let again = fx.run("sock", "123", &[]);
    assert_eq!(again.code, 0, "{}", again.stderr);
}

#[test]
fn sigkill_reaps_the_player_before_the_lock_can_be_reused() {
    let mut fx = Fixture::new();
    fx.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 30.0,
            release: None,
            ignore_term: true,
        },
    )]));
    let index = fx.start("sock", "123", &[]);
    fx.wait_events(1);
    let player = fx.events()[0].pid;
    assert!(process_exists(player));
    let pid = fx.workers[index].id() as i32;
    assert_eq!(unsafe { libc::kill(pid, libc::SIGKILL) }, 0);
    let run = fx.finish(index, Duration::from_secs(3));
    assert_eq!(run.signal, Some(libc::SIGKILL));
    wait_until(
        Duration::from_secs(3),
        || !process_exists(player),
        "player was not reaped",
    );
    fx.set_control("{}");
    let again = fx.run("sock", "123", &[]);
    assert_eq!(
        (again.code, again.stdout.as_str()),
        (0, ""),
        "{}",
        again.stderr
    );
    assert_eq!(fx.events().len(), 2);
    assert_eq!(lock_files(&fx.lock_dir).len(), 1);
}

#[test]
fn worker_process_group_signal_preserves_the_supervisor() {
    let mut fx = Fixture::new();
    fx.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 30.0,
            release: None,
            ignore_term: false,
        },
    )]));
    let index = fx.start("sock", "123", &[]);
    fx.wait_events(1);
    let event = fx.events()[0].clone();
    let worker = fx.workers[index].id() as i32;
    assert_ne!(
        pgid(event.parent),
        pgid(worker),
        "supervisor stayed in the worker group"
    );
    assert_eq!(unsafe { libc::killpg(worker, libc::SIGTERM) }, 0);
    let run = fx.finish(index, Duration::from_secs(3));
    assert_eq!(run.signal, Some(libc::SIGTERM));
    wait_until(
        Duration::from_secs(3),
        || !process_exists(event.pid),
        "player was not reaped",
    );
    fx.set_control("{}");
    let again = fx.run("sock", "123", &[]);
    assert_eq!(again.code, 0, "{}", again.stderr);
}

#[test]
fn repeated_success_and_failure_do_not_leak_children() {
    let mut fx = Fixture::new();
    for _ in 0..3 {
        let ok = fx.run("sock", "123", &[]);
        assert_eq!(ok.code, 0, "{}", ok.stderr);
        fx.set_control(r#"{"pw-play":{"exit":1},"paplay":{"exit":1},"aplay":{"exit":1}}"#);
        let failed = fx.run("sock", "123", &[]);
        assert_eq!(failed.code, 1, "{}", failed.stderr);
        assert!(failed.stderr.contains("audio playback failed"));
        fx.set_control("{}");
    }
    for event in fx.events() {
        assert!(event.extra_fds.is_empty(), "{event:?}");
        assert!(!process_exists(event.pid), "player {} leaked", event.pid);
        assert!(
            !process_exists(event.parent),
            "supervisor {} leaked",
            event.parent
        );
    }
}

#[test]
fn replacing_the_executable_after_the_worker_starts_keeps_the_same_image() {
    let mut fx = Fixture::new();
    let copied = fx.root.join("tmux-goto");
    fs::copy(debug_binary(), &copied).unwrap();
    fs::set_permissions(&copied, fs::Permissions::from_mode(0o755)).unwrap();
    let ready = fx.root.join("hold-ready");
    let release = fx.root.join("hold-release");
    let marker = fx.root.join("reexec");
    let index = fx.start_binary(
        &copied,
        "sock",
        "123",
        &[
            ("HOLD_READY", ready.to_str().unwrap()),
            ("HOLD_RELEASE", release.to_str().unwrap()),
            ("MARKER", marker.to_str().unwrap()),
        ],
    );
    wait_until(
        Duration::from_secs(3),
        || ready.exists(),
        "worker did not reach tmux",
    );
    let saved = fx.root.join("tmux-goto.orig");
    fs::rename(&copied, &saved).unwrap();
    fs::write(
        &copied,
        format!("#!/bin/sh\nprintf '%s\\n' reexec >> \"$MARKER\"\nexit 99\n"),
    )
    .unwrap();
    fs::set_permissions(&copied, fs::Permissions::from_mode(0o755)).unwrap();
    File::create(&release).unwrap();
    let run = fx.finish(index, Duration::from_secs(5));
    assert_eq!((run.code, run.stdout.as_str()), (0, ""), "{}", run.stderr);
    assert!(!marker.exists(), "supervisor re-execed the replaced binary");
    let played = fx.events();
    assert_eq!(played.len(), 1, "{played:?}");
    assert!(!process_exists(played[0].pid));
    assert!(!process_exists(played[0].parent));
    let again = fx.run("sock", "123", &[]);
    assert_eq!(again.code, 0, "{}", again.stderr);
}

#[test]
fn invalid_pane_is_rejected_before_the_server_lookup() {
    let binary = debug_binary();
    let output = Command::new(binary)
        .args([
            "sound",
            "--socket",
            "/missing",
            "--server-pid",
            "1",
            "--pane",
            "%nope",
        ])
        .env("PATH", "/nonexistent")
        .stdin(Stdio::null())
        .output()
        .unwrap();
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert_eq!(output.status.code(), Some(1), "{stderr}");
    assert!(output.stdout.is_empty());
    assert!(stderr.contains("invalid bell pane ID"), "{stderr}");
    assert!(!stderr.contains("cannot read the audio server"), "{stderr}");
}

#[test]
fn options_are_reread_before_playback() {
    let live = Live::new();
    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "off"]);
    let off = live.sound(&live.server.server_pid(), "");
    assert_eq!(off.code, 0, "{}", off.stderr);
    assert!(live.events().is_empty());
    assert!(lock_files(&live.lock_dir).is_empty());

    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "sideways"]);
    let invalid = live.sound(&live.server.server_pid(), "");
    assert_eq!(invalid.code, 1);
    assert!(
        invalid.stderr.contains("invalid @goto-bell-sound"),
        "{}",
        invalid.stderr
    );
    assert!(live.events().is_empty());
    assert!(lock_files(&live.lock_dir).is_empty());

    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "on"]);
    live.server.must(&[
        "set-option",
        "-g",
        "@goto-bell-sound-file",
        live.root.join("missing.wav").to_str().unwrap(),
    ]);
    let missing = live.sound(&live.server.server_pid(), "");
    assert_eq!(missing.code, 1);
    assert!(
        missing.stderr.contains("cannot read sound file"),
        "{}",
        missing.stderr
    );
    assert!(lock_files(&live.lock_dir).is_empty());

    let home_name = "home-bell.wav";
    fs::write(live.root.join(home_name), b"home").unwrap();
    live.server.must(&[
        "set-option",
        "-g",
        "@goto-bell-sound-file",
        &format!("~/{home_name}"),
    ]);
    let expanded = live.sound_env(
        &live.server.server_pid(),
        "",
        &[("HOME", live.root.to_str().unwrap())],
    );
    assert_eq!(expanded.code, 0, "{}", expanded.stderr);
    assert_eq!(
        live.events()[0].argv,
        vec![live.root.join(home_name).to_string_lossy().to_string()]
    );
}

#[test]
fn focused_input_is_silent_before_settings_and_the_lock() {
    let live = Live::new();
    live.server
        .must(&["set-option", "-s", "focus-events", "on"]);
    for (name, body) in focus::focus_hooks() {
        live.server.must(&["set-hook", "-g", name, &body]);
    }
    let pane = live.server.display("alpha:0", "#{pane_id}");
    let bell = format!("{BELL_PREFIX}{pane}");
    live.server.must(&["set-option", "-s", &bell, "1"]);
    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "sideways"]);
    let mut client = live.server.pty(&["attach", "-t", "alpha"]);
    let (tty, shown) = client.wait_for_client(&live.server);
    assert_eq!(shown, pane);

    let unfocused = live.sound(&live.server.server_pid(), &pane);
    assert_eq!(unfocused.code, 1, "{}", unfocused.stderr);
    assert!(unfocused.stderr.contains("invalid @goto-bell-sound"));
    assert_eq!(option(&live, &bell), "1\n");
    assert!(lock_files(&live.lock_dir).is_empty());

    client.write_all(b"\x1b[I");
    let focus_name = format!("@goto-runtime-focus-{tty}");
    harness::wait_until(
        || client.drain(),
        || option(&live, &focus_name).trim().ends_with(":in"),
        || options(&live),
    );
    let silenced = live.sound(&live.server.server_pid(), &pane);
    assert_eq!(
        (
            silenced.code,
            silenced.stdout.as_str(),
            silenced.stderr.as_str()
        ),
        (0, "", "")
    );
    assert_eq!(option(&live, &bell), "");
    assert!(live.events().is_empty());
    assert!(lock_files(&live.lock_dir).is_empty());
    assert_eq!(
        live.server
            .must(&["show-options", "-gv", "@goto-bell-sound"])
            .stdout
            .trim(),
        "sideways"
    );

    client.write_all(b"\x1b[O");
    harness::wait_until(
        || client.drain(),
        || option(&live, &focus_name).trim().ends_with(":out"),
        || options(&live),
    );
    live.server.must(&["set-option", "-s", &bell, "1"]);
    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "on"]);
    live.server.must(&[
        "set-option",
        "-g",
        "@goto-bell-sound-file",
        live.audio.to_str().unwrap(),
    ]);
    let played = live.sound(&live.server.server_pid(), &pane);
    assert_eq!(played.code, 0, "{}", played.stderr);
    assert_eq!(live.events().len(), 1);
    assert_eq!(option(&live, &bell), "1\n");

    let ambiguous = live.sound(&live.server.server_pid(), "%999");
    assert_eq!(ambiguous.code, 0, "{}", ambiguous.stderr);
    assert_eq!(live.events().len(), 2, "an unfocused pane was silenced");
}

#[test]
fn stale_server_identity_does_not_play() {
    let live = Live::new();
    let stale = live.sound("1", "");
    assert_eq!(stale.code, 1);
    assert!(
        stale.stderr.contains("server no longer exists"),
        "{}",
        stale.stderr
    );
    assert!(live.events().is_empty());
    let fresh = live.sound(&live.server.server_pid(), "");
    assert_eq!(fresh.code, 0, "{}", fresh.stderr);
    assert_eq!(live.events().len(), 1);
}

#[test]
fn socket_aliases_share_one_lock() {
    let mut live = Live::new();
    let release = live.root.join("release");
    live.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 0.0,
            release: Some(release.clone()),
            ignore_term: false,
        },
    )]));
    let real = live.server.socket().to_string();
    let alias = live.root.join("alias.sock");
    std::os::unix::fs::symlink(&real, &alias).unwrap();
    let relative = "alias.sock";
    let first = live.start(&real, &live.server.server_pid(), "");
    live.wait_events(1);
    for socket in [alias.to_str().unwrap(), relative] {
        let dropped = live.sound_at(socket, &live.server.server_pid(), "", &[]);
        assert_eq!((dropped.code, dropped.stderr.as_str()), (0, ""), "{socket}");
        assert_eq!(live.events().len(), 1, "{socket} bypassed the server lock");
    }
    File::create(&release).unwrap();
    let run = live.finish(first, Duration::from_secs(3));
    assert_eq!(run.code, 0, "{}", run.stderr);
    assert_eq!(lock_files(&live.lock_dir).len(), 1);
}

#[test]
fn temp_directories_share_the_default_lock() {
    let mut fx = Fixture::new();
    let release = fx.root.join("release");
    fx.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 0.0,
            release: Some(release.clone()),
            ignore_term: false,
        },
    )]));
    let socket = format!(
        "/owned/{}-{}.sock",
        std::process::id(),
        NEXT_DIR.load(Ordering::Relaxed)
    );
    let pid = "123";
    let dir_a = fx.root.join("tmp-a");
    let dir_b = fx.root.join("tmp-b");
    let dir_c = fx.root.join("tmp-c");
    fs::create_dir_all(&dir_a).unwrap();
    fs::create_dir_all(&dir_b).unwrap();
    fs::create_dir_all(&dir_c).unwrap();
    let first = fx.start_unlocked(&socket, pid, &[("TMPDIR", dir_a.to_str().unwrap())]);
    fx.wait_events(1);
    assert_eq!(
        fx.events()[0].tmpdir.as_deref(),
        Some(dir_a.to_str().unwrap())
    );
    let dropped = fx.run_unlocked(&socket, pid, &[("TMPDIR", dir_b.to_str().unwrap())]);
    assert_eq!(
        (dropped.code, dropped.stdout.as_str()),
        (0, ""),
        "{}",
        dropped.stderr
    );
    assert_eq!(fx.events().len(), 1);
    let identity = lock_identity(&socket, pid);
    let shared = default_lock_directory().join(format!("{identity}.lock"));
    assert!(shared.is_file(), "lock was not the default /tmp file");
    assert!(!dir_a.join(format!("{identity}.lock")).exists());
    assert!(!dir_b.join(format!("{identity}.lock")).exists());
    let inode = fs::metadata(&shared).unwrap().ino();
    File::create(&release).unwrap();
    assert_eq!(fx.finish(first, Duration::from_secs(3)).code, 0);
    fx.set_control("{}");
    let third = fx.run_unlocked(&socket, pid, &[("TMPDIR", dir_c.to_str().unwrap())]);
    assert_eq!(third.code, 0, "{}", third.stderr);
    assert_eq!(
        fx.events()[1].tmpdir.as_deref(),
        Some(dir_c.to_str().unwrap())
    );
    assert_eq!(fs::metadata(&shared).unwrap().ino(), inode);
    let _ = fs::remove_file(&shared);
}

#[test]
fn restarted_server_does_not_wait_for_the_old_lock() {
    let mut live = Live::new();
    let release = live.root.join("release");
    live.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 0.0,
            release: Some(release.clone()),
            ignore_term: true,
        },
    )]));
    let old_pid = live.server.server_pid();
    let old_socket = live.server.socket().to_string();
    let old = live.start(&old_socket, &old_pid, "");
    live.wait_events(1);
    let old_player = live.events()[0].pid;
    live.server.must(&["kill-server"]);
    let restarted = live.server.tmux(&[
        "-f",
        "/dev/null",
        "new-session",
        "-d",
        "-s",
        "alpha",
        "--",
        "sleep",
        "300",
    ]);
    assert_eq!(restarted.code, 0, "{}", restarted.stderr);
    let new_pid = live.server.server_pid();
    assert_ne!(old_pid, new_pid);
    live.server
        .must(&["set-option", "-g", "@goto-bell-sound", "on"]);
    live.server.must(&[
        "set-option",
        "-g",
        "@goto-bell-sound-file",
        live.audio.to_str().unwrap(),
    ]);
    let stale = live.sound(&old_pid, "");
    assert_eq!(stale.code, 1, "{}", stale.stderr);
    assert!(
        stale.stderr.contains("server no longer exists"),
        "{}",
        stale.stderr
    );
    live.set_control("{}");
    let started = Instant::now();
    let fresh = live.sound(&new_pid, "");
    assert_eq!(fresh.code, 0, "{}", fresh.stderr);
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "new server waited on the old lock"
    );
    assert_eq!(live.events().len(), 2);
    assert!(
        process_exists(old_player),
        "old playback was tied to the new server"
    );
    File::create(&release).unwrap();
    let run = live.finish(old, Duration::from_secs(3));
    assert!(run.code == 0 || run.signal.is_some(), "{run:?}");
    wait_until(
        Duration::from_secs(3),
        || !process_exists(old_player),
        "old player leaked",
    );
}

#[test]
fn pane_bell_hook_marks_first_and_does_not_block_input() {
    let live = Live::install_binary();
    let release = live.root.join("release");
    live.set_control(&control(&[(
        "pw-play",
        Player {
            exit: 0,
            delay: 0.0,
            release: Some(release.clone()),
            ignore_term: false,
        },
    )]));
    live.export_players();
    let pane = bell_pane(&live);
    live.server
        .must(&["set-environment", "-g", "SOUND_PANE", &pane]);
    live.server
        .must(&["resize-window", "-t", "alpha", "-x", "120", "-y", "40"]);
    let mut client = live.server.pty(&["attach", "-t", "alpha"]);
    let (_tty, _) = client.wait_for_client(&live.server);
    client.write_all(b"\x02\t");
    let modal = live.server.wait_modal();
    let frame = live.server.capture_until(&modal, "j/k: row");
    assert!(frame.contains("j/k: row"), "{frame}");
    ring(&live, &pane);
    live.wait_events(1);
    assert_eq!(live.events()[0].mark.as_deref(), Some("1"));
    assert_eq!(
        live.events()[0].argv,
        vec![live.audio.to_string_lossy().to_string()]
    );
    let barrier = live.root.join("barrier");
    live.server.must(&[
        "send-keys",
        "-t",
        &pane,
        &format!("printf ready > {}", barrier.display()),
        "Enter",
    ]);
    harness::wait_until(
        || client.drain(),
        || barrier.exists(),
        || "pane input did not run".to_string(),
    );
    live.server
        .must(&["send-keys", "-t", &modal, "/", "s", "h"]);
    live.server.capture_until(&modal, "/ sh");
    let other = line(
        &live
            .server
            .must(&[
                "split-window",
                "-d",
                "-t",
                &pane,
                "-P",
                "-F",
                "#{pane_id}",
                "--",
                "sh",
            ])
            .stdout,
    );
    ring(&live, &other);
    harness::wait_until(
        || client.drain(),
        || option_named(&live, &format!("{BELL_PREFIX}{other}")).trim() == "1",
        || options(&live),
    );
    thread::sleep(Duration::from_millis(400));
    assert_eq!(
        live.events().len(),
        1,
        "overlapping hook playback was not dropped"
    );
    assert!(option_named(&live, &format!("{BELL_PREFIX}{pane}")).trim() == "1");
    File::create(&release).unwrap();
    wait_until(
        Duration::from_secs(3),
        || !process_exists(live.events()[0].pid),
        "hook player was not reaped",
    );
    live.server.must(&["send-keys", "-t", &modal, "C-c"]);
    harness::wait_until(
        || client.drain(),
        || !pane_ids(&live).iter().any(|id| id == &modal),
        || pane_ids(&live).join(" "),
    );
    assert_eq!(
        option_named(&live, &format!("{BELL_PREFIX}{pane}")).trim(),
        "1"
    );
    assert!(!live.root.join("injected").exists());
}

#[test]
fn playback_failure_leaves_the_mark_and_the_picker() {
    let live = Live::install_binary();
    live.set_control(r#"{"pw-play":{"exit":1},"paplay":{"exit":1},"aplay":{"exit":1}}"#);
    live.export_players();
    let pane = bell_pane(&live);
    ring(&live, &pane);
    live.wait_events(3);
    wait_until(
        Duration::from_secs(3),
        || live.events().iter().all(|event| !process_exists(event.pid)),
        "failed players were not reaped",
    );
    assert_eq!(
        option_named(&live, &format!("{BELL_PREFIX}{pane}")).trim(),
        "1"
    );
    let capture = live
        .server
        .must(&["capture-pane", "-p", "-t", &pane])
        .stdout;
    assert!(!capture.contains("tmux-goto:"), "{capture}");
    assert!(!capture.contains("player stderr"), "{capture}");
    assert_eq!(live.server.display(&pane, "#{pane_mode}"), "");
    live.server
        .must(&["resize-window", "-t", "alpha", "-x", "120", "-y", "40"]);
    let mut client = live.server.pty(&["attach", "-t", "alpha"]);
    let (_tty, _) = client.wait_for_client(&live.server);
    client.write_all(b"\x02\t");
    let modal = live.server.wait_modal();
    live.server.capture_until(&modal, "j/k: row");
    live.server
        .must(&["send-keys", "-t", &modal, "/", "s", "h"]);
    let frame = live.server.capture_until(&modal, "/ sh");
    assert!(frame.contains("/ sh"), "{frame}");
    live.server.must(&["send-keys", "-t", &modal, "C-c"]);
    harness::wait_until(
        || client.drain(),
        || !pane_ids(&live).iter().any(|id| id == &modal),
        || pane_ids(&live).join(" "),
    );
    assert_eq!(
        option_named(&live, &format!("{BELL_PREFIX}{pane}")).trim(),
        "1"
    );
}

struct Player {
    exit: i32,
    delay: f64,
    release: Option<PathBuf>,
    ignore_term: bool,
}

#[derive(Debug)]
struct Run {
    code: i32,
    signal: Option<i32>,
    stdout: String,
    stderr: String,
}

#[derive(Clone, Debug)]
struct Event {
    name: String,
    argv: Vec<String>,
    pid: i32,
    parent: i32,
    extra_fds: Vec<i64>,
    tmpdir: Option<String>,
    stdio_detached: bool,
    stdin_eof: bool,
    mark: Option<String>,
}

struct Fixture {
    root: PathBuf,
    bin: PathBuf,
    control: PathBuf,
    log: PathBuf,
    audio: PathBuf,
    lock_dir: PathBuf,
    path: std::ffi::OsString,
    workers: Vec<std::process::Child>,
}

impl Fixture {
    fn new() -> Self {
        let root = unique_dir("audio");
        let bin = root.join("bin");
        fs::create_dir(&bin).unwrap();
        for name in ["pw-play", "paplay", "aplay"] {
            write_exe(
                &bin.join(name),
                &format!("#!/usr/bin/env python3\n{PLAYER}"),
            );
        }
        write_exe(&bin.join("tmux"), FAKE_TMUX);
        let control = root.join("control.json");
        fs::write(&control, "{}\n").unwrap();
        let log = root.join("players.jsonl");
        let audio = root.join("bell ' \" #{pid} $(touch injected).wav");
        fs::write(&audio, b"RIFF").unwrap();
        let lock_dir = root.join(format!("tmux-goto-audio-{}", unsafe { libc::getuid() }));
        let mut path = std::ffi::OsString::from(&bin);
        path.push(":");
        if let Some(current) = std::env::var_os("PATH") {
            path.push(current);
        }
        Self {
            root,
            bin,
            control,
            log,
            audio,
            lock_dir,
            path,
            workers: Vec::new(),
        }
    }

    fn set_control(&self, text: &str) {
        fs::write(&self.control, text).unwrap();
    }

    fn events(&self) -> Vec<Event> {
        read_events(&self.log)
    }

    fn start(&mut self, socket: &str, pid: &str, extra: &[(&str, &str)]) -> usize {
        self.spawn(debug_binary(), socket, pid, true, extra)
    }

    fn start_unlocked(&mut self, socket: &str, pid: &str, extra: &[(&str, &str)]) -> usize {
        self.spawn(debug_binary(), socket, pid, false, extra)
    }

    fn start_binary(
        &mut self,
        binary: &Path,
        socket: &str,
        pid: &str,
        extra: &[(&str, &str)],
    ) -> usize {
        self.spawn(binary.to_path_buf(), socket, pid, true, extra)
    }

    fn spawn(
        &mut self,
        binary: PathBuf,
        socket: &str,
        pid: &str,
        lock: bool,
        extra: &[(&str, &str)],
    ) -> usize {
        let mut cmd = Command::new(binary);
        cmd.args(["sound", "--socket", socket, "--server-pid", pid])
            .current_dir(&self.root)
            .env("PATH", &self.path)
            .env("FAKE_CONTROL", &self.control)
            .env("FAKE_LOG", &self.log)
            .env("FAKE_TMUX_PID", pid)
            .env("FAKE_TMUX_SOCKET", socket)
            .env("FAKE_SOUND", "on")
            .env("FAKE_SOUND_FILE", &self.audio)
            .env("TMUX_GOTO_SOUND_SYSTEM", "Linux")
            .env("TMPDIR", &self.root)
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        if lock {
            cmd.env("TMUX_GOTO_AUDIO_LOCK_DIRECTORY", &self.lock_dir);
        } else {
            cmd.env_remove("TMUX_GOTO_AUDIO_LOCK_DIRECTORY");
        }
        for (key, value) in extra {
            cmd.env(key, value);
        }
        self.workers.push(cmd.spawn().expect("spawn sound worker"));
        self.workers.len() - 1
    }

    fn run(&mut self, socket: &str, pid: &str, extra: &[(&str, &str)]) -> Run {
        let index = self.start(socket, pid, extra);
        self.finish(index, Duration::from_secs(3))
    }

    fn run_unlocked(&mut self, socket: &str, pid: &str, extra: &[(&str, &str)]) -> Run {
        let index = self.start_unlocked(socket, pid, extra);
        self.finish(index, Duration::from_secs(3))
    }

    fn run_timeout(
        &mut self,
        socket: &str,
        pid: &str,
        extra: &[(&str, &str)],
        timeout: Duration,
    ) -> Run {
        let index = self.start(socket, pid, extra);
        self.finish(index, timeout)
    }

    fn finish(&mut self, index: usize, timeout: Duration) -> Run {
        finish_child(&mut self.workers[index], timeout)
    }

    fn wait_events(&self, count: usize) {
        let log = self.log.clone();
        wait_until(
            Duration::from_secs(3),
            || read_events(&log).len() >= count,
            "player did not start",
        );
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        for worker in &mut self.workers {
            if worker.try_wait().ok().flatten().is_none() {
                unsafe { libc::kill(worker.id() as i32, libc::SIGKILL) };
                let _ = worker.wait();
            }
        }
        for event in read_events(&self.log) {
            unsafe {
                libc::kill(event.pid, libc::SIGKILL);
                libc::kill(event.parent, libc::SIGKILL);
            }
        }
        let _ = fs::remove_dir_all(&self.root);
    }
}

struct Live {
    server: Server,
    root: PathBuf,
    control: PathBuf,
    log: PathBuf,
    audio: PathBuf,
    lock_dir: PathBuf,
    path: std::ffi::OsString,
    binary: PathBuf,
    workers: Vec<std::process::Child>,
}

impl Live {
    fn new() -> Self {
        Self::build(false)
    }

    fn install_binary() -> Self {
        let live = Self::build(true);
        let installed =
            live.server
                .run_binary(&live.binary, &["install"], &live.server.server_pid(), None);
        assert_eq!(installed.code, 0, "{}", installed.stderr);
        live.server
            .must(&["set-option", "-g", "@goto-bell-sound", "on"]);
        live.server.must(&[
            "set-option",
            "-g",
            "@goto-bell-sound-file",
            live.audio.to_str().unwrap(),
        ]);
        live
    }

    fn build(plugin_binary: bool) -> Self {
        let server = Server::new();
        let root = server.root().to_path_buf();
        let bin = root.join("bin");
        fs::create_dir(&bin).unwrap();
        for name in ["pw-play", "paplay", "aplay"] {
            write_exe(
                &bin.join(name),
                &format!("#!/usr/bin/env python3\n{PLAYER}"),
            );
        }
        let control = root.join("control.json");
        fs::write(&control, "{}\n").unwrap();
        let log = root.join("players.jsonl");
        let audio = root.join("bell ' \" #{pid} $(touch injected).wav");
        fs::write(&audio, b"RIFF").unwrap();
        let lock_dir = root.join("locks");
        let mut path = std::ffi::OsString::from(&bin);
        path.push(":");
        if let Some(current) = std::env::var_os("PATH") {
            path.push(current);
        }
        let binary = if plugin_binary {
            let path = root.join("plugin").join("bin").join("tmux-goto");
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::copy(debug_binary(), &path).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
            path
        } else {
            debug_binary()
        };
        Self {
            server,
            root,
            control,
            log,
            audio,
            lock_dir,
            path,
            binary,
            workers: Vec::new(),
        }
    }

    fn set_control(&self, text: &str) {
        fs::write(&self.control, text).unwrap();
    }

    fn events(&self) -> Vec<Event> {
        read_events(&self.log)
    }

    fn export_players(&self) {
        for (key, value) in [
            ("PATH", self.path.to_string_lossy().into_owned()),
            ("FAKE_CONTROL", self.control.to_string_lossy().into_owned()),
            ("FAKE_LOG", self.log.to_string_lossy().into_owned()),
            ("TMUX_GOTO_SOUND_SYSTEM", "Linux".to_string()),
            (
                "TMUX_GOTO_AUDIO_LOCK_DIRECTORY",
                self.lock_dir.to_string_lossy().into_owned(),
            ),
            ("HOME", self.root.to_string_lossy().into_owned()),
            ("SOUND_SOCKET", self.server.socket().to_string()),
            ("REAL_TMUX", real_tmux().to_string_lossy().into_owned()),
        ] {
            self.server.must(&["set-environment", "-g", key, &value]);
        }
    }

    fn sound(&self, pid: &str, pane: &str) -> Run {
        self.sound_at(self.server.socket(), pid, pane, &[])
    }

    fn sound_env(&self, pid: &str, pane: &str, extra: &[(&str, &str)]) -> Run {
        self.sound_at(self.server.socket(), pid, pane, extra)
    }

    fn sound_at(&self, socket: &str, pid: &str, pane: &str, extra: &[(&str, &str)]) -> Run {
        let mut cmd = self.command(socket, pid, pane, extra);
        let child = cmd.spawn().expect("spawn sound");
        finish_owned(child, Duration::from_secs(3))
    }

    fn start(&mut self, socket: &str, pid: &str, pane: &str) -> usize {
        let mut cmd = self.command(socket, pid, pane, &[]);
        self.workers.push(cmd.spawn().expect("spawn sound"));
        self.workers.len() - 1
    }

    fn command(&self, socket: &str, pid: &str, pane: &str, extra: &[(&str, &str)]) -> Command {
        let mut cmd = Command::new(&self.binary);
        cmd.arg("sound")
            .arg("--socket")
            .arg(socket)
            .arg("--server-pid")
            .arg(pid);
        if !pane.is_empty() {
            cmd.arg("--pane").arg(pane);
        }
        cmd.current_dir(&self.root)
            .env("PATH", &self.path)
            .env("FAKE_CONTROL", &self.control)
            .env("FAKE_LOG", &self.log)
            .env("TMUX_GOTO_SOUND_SYSTEM", "Linux")
            .env("TMUX_GOTO_AUDIO_LOCK_DIRECTORY", &self.lock_dir)
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        for (key, value) in extra {
            cmd.env(key, value);
        }
        cmd
    }

    fn finish(&mut self, index: usize, timeout: Duration) -> Run {
        finish_child(&mut self.workers[index], timeout)
    }

    fn wait_events(&self, count: usize) {
        let log = self.log.clone();
        wait_until(
            Duration::from_secs(5),
            || read_events(&log).len() >= count,
            "player did not start",
        );
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        for worker in &mut self.workers {
            if worker.try_wait().ok().flatten().is_none() {
                unsafe { libc::kill(worker.id() as i32, libc::SIGKILL) };
                let _ = worker.wait();
            }
        }
        for event in read_events(&self.log) {
            unsafe {
                libc::kill(event.pid, libc::SIGKILL);
                libc::kill(event.parent, libc::SIGKILL);
            }
        }
    }
}

fn control(players: &[(&str, Player)]) -> String {
    let mut out = String::from("{");
    for (index, (name, player)) in players.iter().enumerate() {
        if index > 0 {
            out.push(',');
        }
        out.push_str(&format!(
            "\"{}\":{{\"exit\":{},\"delay\":{}",
            json_escape(name),
            player.exit,
            player.delay
        ));
        if player.ignore_term {
            out.push_str(",\"ignore_term\":true");
        }
        if let Some(path) = &player.release {
            out.push_str(&format!(
                ",\"release\":\"{}\"",
                json_escape(&path.to_string_lossy())
            ));
        }
        out.push('}');
    }
    out.push('}');
    out
}

fn json_escape(value: &str) -> String {
    let mut out = String::new();
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c => out.push(c),
        }
    }
    out
}

fn write_exe(path: &Path, text: &str) {
    fs::write(path, text).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

fn unique_dir(label: &str) -> PathBuf {
    let path = std::env::temp_dir().join(format!(
        "tmux-goto-sound-{label}-{}-{}",
        std::process::id(),
        NEXT_DIR.fetch_add(1, Ordering::Relaxed)
    ));
    fs::create_dir_all(&path).unwrap();
    path
}

fn finish_child(child: &mut std::process::Child, timeout: Duration) -> Run {
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                match child.wait() {
                    Ok(status) => break status,
                    Err(err) => panic!("reap timed out sound worker: {err}"),
                }
            }
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(err) => panic!("wait sound worker: {err}"),
        }
    };
    let mut stdout = Vec::new();
    let mut stderr = Vec::new();
    if let Some(mut pipe) = child.stdout.take() {
        pipe.read_to_end(&mut stdout).expect("read stdout");
    }
    if let Some(mut pipe) = child.stderr.take() {
        pipe.read_to_end(&mut stderr).expect("read stderr");
    }
    Run {
        code: status.code().unwrap_or(1),
        signal: status.signal(),
        stdout: String::from_utf8(stdout).expect("stdout utf-8"),
        stderr: String::from_utf8(stderr).expect("stderr utf-8"),
    }
}

fn finish_owned(mut child: std::process::Child, timeout: Duration) -> Run {
    finish_child(&mut child, timeout)
}

fn read_events(log: &Path) -> Vec<Event> {
    let Ok(text) = fs::read_to_string(log) else {
        return Vec::new();
    };
    text.lines()
        .filter(|line| !line.is_empty())
        .map(parse_event)
        .collect()
}

fn parse_event(line: &str) -> Event {
    let value = parse_json(line);
    let object = value
        .as_object()
        .unwrap_or_else(|| panic!("bad player event {line}"));
    Event {
        name: field(object, "name")
            .and_then(Json::as_str)
            .unwrap_or("")
            .to_string(),
        argv: field(object, "argv").map(Json::strings).unwrap_or_default(),
        pid: field(object, "pid").and_then(Json::as_i64).unwrap_or(0) as i32,
        parent: field(object, "parent").and_then(Json::as_i64).unwrap_or(0) as i32,
        extra_fds: field(object, "extra_fds")
            .map(Json::ints)
            .unwrap_or_default(),
        tmpdir: field(object, "tmpdir")
            .and_then(Json::as_str)
            .map(str::to_string),
        stdio_detached: field(object, "stdio_detached")
            .and_then(Json::as_bool)
            .unwrap_or(false),
        stdin_eof: field(object, "stdin_eof")
            .and_then(Json::as_bool)
            .unwrap_or(false),
        mark: field(object, "mark")
            .and_then(Json::as_str)
            .map(str::to_string),
    }
}

fn field<'a>(object: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    object
        .iter()
        .find(|(name, _)| name == key)
        .map(|(_, value)| value)
}

fn names(events: &[Event]) -> Vec<&str> {
    events.iter().map(|event| event.name.as_str()).collect()
}

fn process_exists(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    unsafe { libc::kill(pid, 0) == 0 }
}

fn pgid(pid: i32) -> i32 {
    unsafe { libc::getpgid(pid) }
}

fn wait_until(timeout: Duration, mut ready: impl FnMut() -> bool, detail: &str) {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if ready() {
            return;
        }
        thread::sleep(Duration::from_millis(20));
    }
    panic!("{detail}");
}

fn lock_files(dir: &Path) -> Vec<PathBuf> {
    let mut files = Vec::new();
    let Ok(entries) = fs::read_dir(dir) else {
        return files;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().and_then(|ext| ext.to_str()) == Some("lock") {
            files.push(path);
        }
    }
    files.sort();
    files
}

fn mode_of(path: &Path) -> u32 {
    fs::symlink_metadata(path).unwrap().permissions().mode()
}

fn inodes_of(paths: &[PathBuf]) -> Vec<u64> {
    paths
        .iter()
        .map(|path| fs::metadata(path).unwrap().ino())
        .collect()
}

fn option(live: &Live, name: &str) -> String {
    live.server.tmux(&["show-options", "-sqv", name]).stdout
}

fn option_named(live: &Live, name: &str) -> String {
    option(live, name)
}

fn options(live: &Live) -> String {
    live.server.tmux(&["show-options", "-s"]).stdout
}

fn bell_pane(live: &Live) -> String {
    let pane = line(
        &live
            .server
            .must(&["new-window", "-d", "-P", "-F", "#{pane_id}", "--", "sh"])
            .stdout,
    );
    let expected = pane.clone();
    harness::wait_until(
        || {},
        || {
            matches!(
                live.server
                    .display(&expected, "#{pane_current_command}")
                    .as_str(),
                "sh" | "bash" | "dash" | "zsh"
            )
        },
        || live.server.display(&expected, "#{pane_current_command}"),
    );
    pane
}

fn ring(live: &Live, pane: &str) {
    live.server
        .must(&["send-keys", "-t", pane, "printf '\\a'", "Enter"]);
    let bell = format!("{BELL_PREFIX}{pane}");
    harness::wait_until(
        || {},
        || option(live, &bell).trim() == "1",
        || options(live),
    );
}

fn pane_ids(live: &Live) -> Vec<String> {
    live.server
        .tmux(&["list-panes", "-a", "-F", "#{pane_id}"])
        .stdout
        .lines()
        .map(|line| line.to_string())
        .collect()
}

fn line(stdout: &str) -> String {
    stdout.trim().to_string()
}

fn real_tmux() -> PathBuf {
    let output = Command::new("/bin/sh")
        .args(["-c", "command -v tmux"])
        .output()
        .unwrap();
    PathBuf::from(String::from_utf8(output.stdout).unwrap().trim())
}

struct Wav {
    format: u16,
    channels: u16,
    rate: u32,
    bits: u16,
    data_bytes: u32,
}

fn parse_wav(bytes: &[u8]) -> Wav {
    assert!(bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WAVE");
    let mut offset = 12;
    let mut format = 0;
    let mut channels = 0;
    let mut rate = 0;
    let mut bits = 0;
    let mut data_bytes = 0;
    while offset + 8 <= bytes.len() {
        let id = &bytes[offset..offset + 4];
        let size = u32::from_le_bytes(bytes[offset + 4..offset + 8].try_into().unwrap()) as usize;
        let start = offset + 8;
        let end = start + size;
        assert!(end <= bytes.len(), "truncated wav chunk");
        if id == b"fmt " && size >= 16 {
            format = u16::from_le_bytes(bytes[start..start + 2].try_into().unwrap());
            channels = u16::from_le_bytes(bytes[start + 2..start + 4].try_into().unwrap());
            rate = u32::from_le_bytes(bytes[start + 4..start + 8].try_into().unwrap());
            bits = u16::from_le_bytes(bytes[start + 14..start + 16].try_into().unwrap());
        } else if id == b"data" {
            data_bytes = size as u32;
        }
        offset = end + (size % 2);
    }
    Wav {
        format,
        channels,
        rate,
        bits,
        data_bytes,
    }
}

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::new();
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 0xf) as usize] as char);
    }
    out
}

enum Json {
    Null,
    Bool(bool),
    Number(i64),
    String(String),
    Array(Vec<Json>),
    Object(Vec<(String, Json)>),
}

impl Json {
    fn as_object(&self) -> Option<&[(String, Json)]> {
        match self {
            Json::Object(items) => Some(items),
            _ => None,
        }
    }

    fn as_str(&self) -> Option<&str> {
        match self {
            Json::String(text) => Some(text),
            _ => None,
        }
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            Json::Bool(value) => Some(*value),
            _ => None,
        }
    }

    fn as_i64(&self) -> Option<i64> {
        match self {
            Json::Number(value) => Some(*value),
            _ => None,
        }
    }

    fn strings(&self) -> Vec<String> {
        match self {
            Json::Array(items) => items
                .iter()
                .filter_map(Json::as_str)
                .map(str::to_string)
                .collect(),
            _ => Vec::new(),
        }
    }

    fn ints(&self) -> Vec<i64> {
        match self {
            Json::Array(items) => items.iter().filter_map(Json::as_i64).collect(),
            _ => Vec::new(),
        }
    }
}

fn parse_json(text: &str) -> Json {
    let mut parser = Parser {
        bytes: text.as_bytes(),
        index: 0,
    };
    parser.parse_value()
}

struct Parser<'a> {
    bytes: &'a [u8],
    index: usize,
}

impl<'a> Parser<'a> {
    fn parse_value(&mut self) -> Json {
        self.skip();
        match self.peek() {
            Some(b'{') => self.parse_object(),
            Some(b'[') => self.parse_array(),
            Some(b'"') => Json::String(self.parse_string()),
            Some(b't') => {
                self.eat(b"true");
                Json::Bool(true)
            }
            Some(b'f') => {
                self.eat(b"false");
                Json::Bool(false)
            }
            Some(b'n') => {
                self.eat(b"null");
                Json::Null
            }
            Some(b'-') | Some(b'0'..=b'9') => Json::Number(self.parse_number()),
            other => panic!("bad json {:?} at {}", other, self.index),
        }
    }

    fn parse_object(&mut self) -> Json {
        self.bump();
        let mut items = Vec::new();
        loop {
            self.skip();
            if self.peek() == Some(b'}') {
                self.bump();
                break;
            }
            let key = self.parse_string();
            self.skip();
            assert_eq!(self.bump(), Some(b':'));
            items.push((key, self.parse_value()));
            self.skip();
            if self.peek() == Some(b',') {
                self.bump();
            }
        }
        Json::Object(items)
    }

    fn parse_array(&mut self) -> Json {
        self.bump();
        let mut items = Vec::new();
        loop {
            self.skip();
            if self.peek() == Some(b']') {
                self.bump();
                break;
            }
            items.push(self.parse_value());
            self.skip();
            if self.peek() == Some(b',') {
                self.bump();
            }
        }
        Json::Array(items)
    }

    fn parse_string(&mut self) -> String {
        assert_eq!(self.bump(), Some(b'"'));
        let mut out = String::new();
        loop {
            match self.bump() {
                Some(b'"') => break,
                Some(b'\\') => match self.bump() {
                    Some(b'"') => out.push('"'),
                    Some(b'\\') => out.push('\\'),
                    Some(b'/') => out.push('/'),
                    Some(b'n') => out.push('\n'),
                    Some(b'r') => out.push('\r'),
                    Some(b't') => out.push('\t'),
                    Some(b'u') => {
                        let mut hex = 0u32;
                        for _ in 0..4 {
                            hex = (hex << 4) + hex_value(self.bump().unwrap());
                        }
                        out.push(char::from_u32(hex).unwrap_or('\u{FFFD}'));
                    }
                    Some(other) => out.push(other as char),
                    None => break,
                },
                Some(byte) => out.push(byte as char),
                None => break,
            }
        }
        out
    }

    fn parse_number(&mut self) -> i64 {
        let start = self.index;
        if self.peek() == Some(b'-') {
            self.bump();
        }
        while matches!(self.peek(), Some(b'0'..=b'9')) {
            self.bump();
        }
        if self.peek() == Some(b'.') {
            self.bump();
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.bump();
            }
        }
        let text = std::str::from_utf8(&self.bytes[start..self.index]).unwrap();
        if let Some(dot) = text.find('.') {
            text[..dot].parse().unwrap_or(0)
        } else {
            text.parse().unwrap_or(0)
        }
    }

    fn eat(&mut self, text: &[u8]) {
        assert_eq!(&self.bytes[self.index..self.index + text.len()], text);
        self.index += text.len();
    }

    fn skip(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\n' | b'\r' | b'\t')) {
            self.bump();
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.index).copied()
    }

    fn bump(&mut self) -> Option<u8> {
        let byte = self.peek()?;
        self.index += 1;
        Some(byte)
    }
}

fn hex_value(byte: u8) -> u32 {
    match byte {
        b'0'..=b'9' => (byte - b'0') as u32,
        b'a'..=b'f' => (byte - b'a' + 10) as u32,
        b'A'..=b'F' => (byte - b'A' + 10) as u32,
        _ => 0,
    }
}

use std::os::unix::fs::MetadataExt;
