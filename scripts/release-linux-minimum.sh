#!/bin/sh
# Run one release asset on the current machine.
#
# The caller supplies the asset that will be published. This script checks
# startup (--version), a core CLI path (hooks install against a live tmux
# 3.8 server), terminal behavior (the picker on a pty), and the audio file
# lock. It is the Linux glibc 2.28 smoke test when that caller is Debian 10,
# and the macOS 11 smoke test when that caller is macOS 11.
#
# Debian 10's packaged tmux is too old for this CLI. The Debian driver builds
# tmux 3.8 inside that image and puts it on PATH before invoking this script.

set -eu

asset=${1:-}
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
plugin_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)

log() {
  printf '%s\n' "release-assets: $*"
}

fail() {
  printf '%s\n' "release-assets: $*" >&2
  exit 1
}

if [ -z "$asset" ] || [ ! -f "$asset" ]; then
  fail "usage: release-linux-minimum.sh ASSET"
fi
if [ ! -x "$asset" ]; then
  fail "asset is not executable: $asset"
fi

command -v tmux >/dev/null 2>&1 || fail "tmux is required"
command -v python3 >/dev/null 2>&1 || fail "python3 is required"
# tmux 3.8 refuses to attach when TERM is unset or dumb.
export TERM=xterm-256color
tmux_version=$(tmux -V)
[ "$tmux_version" = "tmux 3.8" ] || fail "tmux 3.8 is required, found $tmux_version"

case "$(uname -s)" in
  Linux)
    glibc_line=$(ldd --version | awk 'NR == 1 { print }')
    log "execution environment: $glibc_line"
    case "$glibc_line" in
      *'2.28'*) ;;
      *) fail "Linux minimum environment requires glibc 2.28" ;;
    esac
    ;;
  Darwin)
    product=$(sw_vers -productVersion)
    log "execution environment: macOS $product"
    case "$product" in
      11|11.*) ;;
      *) fail "macOS minimum environment requires macOS 11, found $product" ;;
    esac
    ;;
  *)
    fail "unsupported operating system $(uname -s)"
    ;;
esac

IFS= read -r version_line < "$plugin_dir/VERSION" || fail "cannot read VERSION"
cr=$(printf '\r')
version_line=${version_line%"$cr"}
[ -n "$version_line" ] || fail "VERSION is empty"

version_out=$(mktemp)
version_exp=$(mktemp)
trap 'rm -f "$version_out" "$version_exp"' EXIT
env -u TMUX -u TMUX_PANE "$asset" --version > "$version_out"
printf '%s\n' "$version_line" > "$version_exp"
if ! cmp -s "$version_exp" "$version_out"; then
  fail "--version does not match VERSION"
fi
log "startup --version matches VERSION"

work=$(mktemp -d)
holder_pid=
sock="$work/tmux.sock"
player_dir="$work/players"
player_log="$work/player.log"
lock_dir="$work/lock"
sound_file="$work/bell.bin"
mkdir -p "$player_dir" "$lock_dir"
chmod 700 "$lock_dir"
printf 'RIFF' > "$sound_file"
cat > "$player_dir/aplay" <<'EOF'
#!/bin/sh
printf '%s\n' called >> "$PLAYER_LOG"
exit 0
EOF
chmod 0755 "$player_dir/aplay"
: > "$player_log"

cleanup() {
  if [ -n "$holder_pid" ]; then
    kill "$holder_pid" >/dev/null 2>&1 || true
    wait "$holder_pid" >/dev/null 2>&1 || true
  fi
  if [ -S "$sock" ]; then
    tmux -S "$sock" kill-server >/dev/null 2>&1 || true
  fi
  rm -rf "$work"
  rm -f "$version_out" "$version_exp"
}
trap cleanup EXIT

tmux -S "$sock" new-session -d -s smoke -x 120 -y 30
server_pid=$(tmux -S "$sock" display-message -t smoke -p '#{pid}')
[ -n "$server_pid" ] || fail "tmux did not report a server pid"

hooks_out=$(mktemp)
hooks_exp=$(mktemp)
env -u TMUX -u TMUX_PANE "$asset" hooks install --socket "$sock" --server-pid "$server_pid" > "$hooks_out"
printf '%s\n' "Goto hooks installed on this server." > "$hooks_exp"
if ! cmp -s "$hooks_exp" "$hooks_out"; then
  printf '%s\n' "release-assets: hooks install output:" >&2
  cat "$hooks_out" >&2
  rm -f "$hooks_out" "$hooks_exp"
  fail "hooks install did not print the success line"
fi
rm -f "$hooks_out" "$hooks_exp"
tmux -S "$sock" show-hooks -g | grep -q 'tmux-goto' || fail "hooks install did not register a Goto hook"
log "core CLI: hooks install"
tmux -S "$sock" set-option -g @goto-bell-sound on
tmux -S "$sock" set-option -g @goto-bell-sound-file "$sound_file"

python3 - "$asset" "$sock" <<'PY'
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import time

try:
    import fcntl
    import termios
except ImportError:
    sys.stderr.write("python3 fcntl/termios is required\n")
    sys.exit(1)

asset, sock = sys.argv[1], sys.argv[2]


def set_size(fd):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))


def drain(fd, chunks):
    try:
        chunk = os.read(fd, 65536)
    except OSError:
        return False
    if chunk:
        chunks.append(chunk)
        return True
    return False


client_master, client_slave = pty.openpty()
set_size(client_slave)
client = subprocess.Popen(
    ["tmux", "-S", sock, "attach-session", "-t", "smoke"],
    stdin=client_slave,
    stdout=client_slave,
    stderr=client_slave,
    close_fds=True,
    preexec_fn=os.setsid,
)
os.close(client_slave)

identity = None
deadline = time.time() + 10
client_chunks = []
while time.time() < deadline:
    ready, _, _ = select.select([client_master], [], [], 0.2)
    if client_master in ready:
        drain(client_master, client_chunks)
    listed = subprocess.run(
        [
            "tmux",
            "-S",
            sock,
            "list-clients",
            "-F",
            "#{client_tty} #{session_id} #{window_id} #{pane_id}",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    line = listed.stdout.strip().splitlines()
    if line:
        parts = line[0].split()
        if len(parts) == 4:
            identity = parts
            break
if identity is None:
    sys.stderr.write("tmux client did not attach\n")
    os.killpg(client.pid, signal.SIGTERM)
    sys.exit(1)

tty, session, window, pane = identity
picker_master, picker_slave = pty.openpty()
set_size(picker_slave)
picker = subprocess.Popen(
    [
        asset,
        "--socket",
        sock,
        "--client",
        tty,
        "--session",
        session,
        "--window",
        window,
        "--pane",
        pane,
    ],
    stdin=picker_slave,
    stdout=picker_slave,
    stderr=picker_slave,
    close_fds=True,
    env={key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}},
)
os.close(picker_slave)

chunks = []
deadline = time.time() + 15
entered = False
while time.time() < deadline:
    ready, _, _ = select.select([picker_master, client_master], [], [], 0.2)
    if picker_master in ready:
        drain(picker_master, chunks)
    if client_master in ready:
        drain(client_master, client_chunks)
    blob = b"".join(chunks)
    if b"\x1b[?1049h" in blob and b"q/Esc: quit" in blob:
        entered = True
        break
    if picker.poll() is not None:
        break
if not entered:
    sys.stderr.write(b"".join(chunks).decode("utf-8", "replace")[-4000:])
    sys.stderr.write("\npicker did not enter the alternate screen\n")
    picker.kill()
    os.killpg(client.pid, signal.SIGTERM)
    sys.exit(1)

os.write(picker_master, b"q")
deadline = time.time() + 10
while time.time() < deadline and picker.poll() is None:
    ready, _, _ = select.select([picker_master, client_master], [], [], 0.2)
    if picker_master in ready:
        drain(picker_master, chunks)
    if client_master in ready:
        drain(client_master, client_chunks)
code = picker.wait(timeout=5)
# The restore sequence can still be in the pty buffer after the process exits.
deadline = time.time() + 1
while time.time() < deadline:
    ready, _, _ = select.select([picker_master], [], [], 0.1)
    if picker_master not in ready:
        break
    if not drain(picker_master, chunks):
        break
blob = b"".join(chunks)
os.killpg(client.pid, signal.SIGTERM)
if code != 0 or b"\x1b[?1049l" not in blob:
    sys.stderr.write(blob.decode("utf-8", "replace")[-4000:])
    sys.stderr.write("\npicker exit %s\n" % code)
    sys.exit(1)
PY
log "terminal: picker entered raw mode and quit"

sound_err=$(mktemp)
if ! env -u TMUX -u TMUX_PANE \
  TMUX_GOTO_SOUND_SYSTEM=Linux \
  PATH="$player_dir:$PATH" \
  PLAYER_LOG="$player_log" \
  TMUX_GOTO_AUDIO_LOCK_DIRECTORY="$lock_dir" \
  "$asset" sound --socket "$sock" --server-pid "$server_pid" \
  >/dev/null 2>"$sound_err"
then
  cat "$sound_err" >&2
  rm -f "$sound_err"
  fail "sound did not play through the file lock"
fi
rm -f "$sound_err"
player_lines=$(wc -l < "$player_log" | tr -d ' ')
[ "$player_lines" -eq 1 ] || fail "sound did not invoke the player once"
lock_file=$(find "$lock_dir" -type f -name '*.lock' | awk 'NR == 1 { print }')
[ -n "$lock_file" ] || fail "sound did not create a lock file"

cat > "$work/hold.py" <<'PY'
import fcntl
import sys
import time

handle = open(sys.argv[1], "r+")
fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
sys.stdout.write("locked\n")
sys.stdout.flush()
time.sleep(30)
PY
holder_out="$work/holder.out"
python3 "$work/hold.py" "$lock_file" > "$holder_out" &
holder_pid=$!
waited=0
while [ "$waited" -lt 10 ]; do
  if [ -f "$holder_out" ] && grep -q locked "$holder_out"; then
    break
  fi
  if ! kill -0 "$holder_pid" 2>/dev/null; then
    fail "could not hold the audio lock"
  fi
  waited=$((waited + 1))
  sleep 1
done
if ! grep -q locked "$holder_out" 2>/dev/null; then
  fail "could not hold the audio lock"
fi

sound_err=$(mktemp)
if ! env -u TMUX -u TMUX_PANE \
  TMUX_GOTO_SOUND_SYSTEM=Linux \
  PATH="$player_dir:$PATH" \
  PLAYER_LOG="$player_log" \
  TMUX_GOTO_AUDIO_LOCK_DIRECTORY="$lock_dir" \
  "$asset" sound --socket "$sock" --server-pid "$server_pid" \
  >/dev/null 2>"$sound_err"
then
  cat "$sound_err" >&2
  kill "$holder_pid" 2>/dev/null || true
  rm -f "$sound_err"
  fail "sound failed while the audio lock was held"
fi
rm -f "$sound_err"
kill "$holder_pid" 2>/dev/null || true
wait "$holder_pid" 2>/dev/null || true
player_lines=$(wc -l < "$player_log" | tr -d ' ')
[ "$player_lines" -eq 1 ] || fail "sound played while the audio lock was held"
log "file lock: second sound skipped playback"

log "minimum environment passed for $(basename "$asset")"
