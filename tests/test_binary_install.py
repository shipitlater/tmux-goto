"""Black-box tests for local build placement, the shared placer, and bootstrap.

Failure injection uses a temporary checkout, stand-in binaries, and command
stubs. These tests do not touch the repository's ``bin/tmux-goto``, a personal
repository, or the public network, and they do not change a real release.

Bootstrap evidence is split in two:

- Stub ``curl``, ``uname``, ``sha256sum``, and ``shasum`` record argv and
  force failure behavior. They do not open a network connection.
- Real ``curl`` against a local HTTPS server checks that an HTTPS redirect is
  followed, an HTTP redirect is rejected, an untrusted certificate fails, an
  HTTP error fails, and one shared deadline aborts a stalled transfer. The
  curl double accepts only a GitHub release asset URL, rewrites that host to
  the local server, and execs the real curl with the script's flags.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace


REPO = Path(__file__).resolve().parents[1]
LOCK_NAME = ".tmux-goto-place.lock"
OLD_BYTES = b"previous-binary\n"

CARGO_STUB = """#!/bin/sh
printf '%s\\n' "$*" > "$CARGO_ARGS"
echo $$ > "$CARGO_PID"
if [ -n "${CARGO_CHILD_PID:-}" ]; then
  sleep 300 &
  echo $! > "$CARGO_CHILD_PID"
fi
echo started > "$CARGO_STARTED"
if [ -n "${CARGO_GO:-}" ]; then
  while [ ! -f "$CARGO_GO" ]; do
    sleep 1
  done
fi
if [ -n "${CARGO_CHILD_PID:-}" ]; then
  wait
fi
if [ "${CARGO_EXIT:-0}" -ne 0 ]; then
  exit "$CARGO_EXIT"
fi
mkdir -p target/release
if [ -n "${PAYLOAD:-}" ]; then
  cat "$PAYLOAD" > target/release/tmux-goto
fi
exit 0
"""

BLOCKER = """#!/bin/sh
echo $$ > "$HOLDER_PID"
if [ "$1" = "--version" ]; then
  echo ready > "$HOLDER_READY"
  while [ ! -f "$HOLD_FILE" ]; do
    sleep 1
  done
  printf '%s\\n' "$HOLD_VERSION"
  exit 0
fi
exit 2
"""

MV_STUB = """#!/bin/sh
dest=
for arg in "$@"; do
  case "$arg" in
    --) continue ;;
    -*) continue ;;
  esac
  dest=$arg
done
case "$dest" in
  */tmux-goto)
    exit 1
    ;;
esac
exec /bin/mv "$@"
"""

CHMOD_STUB = """#!/bin/sh
printf '%s\\n' "$*" > "$CHMOD_LOG"
exit 1
"""

ASSETS = {
    ("Darwin", "arm64"): "tmux-goto-aarch64-apple-darwin",
    ("Darwin", "x86_64"): "tmux-goto-x86_64-apple-darwin",
    ("Linux", "aarch64"): "tmux-goto-aarch64-unknown-linux-gnu",
    ("Linux", "x86_64"): "tmux-goto-x86_64-unknown-linux-gnu",
}

SUPPORT_TOOLS = (
    "sh", "ps", "sed", "awk", "mkdir", "mv", "rm", "chmod", "cat", "cp", "cmp",
    "od", "tr", "date", "git", "uname", "stat", "sleep", "basename",
    "dirname", "expr", "rmdir",
)

PROXY_KEYS = (
    "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
    "ALL_PROXY", "all_proxy", "no_proxy", "NO_PROXY",
    "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR",
)

CURL_STUB = """#!/bin/sh
set -eu
printf '%s\\n' "---" >> "$CURL_LOG"
for arg in "$@"; do
  printf '%s\\n' "$arg" >> "$CURL_LOG"
done
if [ -n "${CURL_LOCK_DIR:-}" ] && [ -d "$CURL_LOCK_DIR" ]; then
  printf '%s\\n' locked >> "$CURL_LOCK_SEEN"
fi
if [ -n "${CURL_CHILD_PID:-}" ]; then
  sleep 300 &
  echo $! > "$CURL_CHILD_PID"
fi
if [ -n "${CURL_PID:-}" ]; then
  echo $$ > "$CURL_PID"
fi
if [ -n "${CURL_STARTED:-}" ]; then
  printf '%s\\n' started >> "$CURL_STARTED"
fi
if [ -n "${CURL_GO:-}" ]; then
  n=0
  if [ -f "$CURL_COUNT" ]; then
    n=$(cat "$CURL_COUNT")
  fi
  n=$((n + 1))
  printf '%s\\n' "$n" > "$CURL_COUNT"
  if [ "$n" -eq 1 ]; then
    while [ ! -f "$CURL_GO" ]; do
      sleep 1
    done
  fi
fi
if [ "${CURL_EXIT:-0}" -ne 0 ]; then
  exit "$CURL_EXIT"
fi
output=
url=
prev=
for arg in "$@"; do
  if [ "$prev" = "--output" ]; then
    output=$arg
  fi
  case "$arg" in
    https://*) url=$arg ;;
  esac
  prev=$arg
done
if [ -z "$output" ]; then
  exit 1
fi
case "$url" in
  */SHA256SUMS)
    cat "$SUMS_FILE" > "$output"
    exit 0
    ;;
esac
if [ "${CURL_ASSET_EXIT:-0}" -ne 0 ]; then
  exit "$CURL_ASSET_EXIT"
fi
cat "$CURL_PAYLOAD" > "$output"
exit 0
"""

HASH_STUB = """#!/bin/sh
set -eu
printf '%s\\n' "---" >> "$HASH_LOG"
printf '%s\\n' "$0" >> "$HASH_LOG"
for arg in "$@"; do
  printf '%s\\n' "$arg" >> "$HASH_LOG"
done
if [ "${HASH_EXIT:-0}" -ne 0 ]; then
  exit "$HASH_EXIT"
fi
target=
for arg in "$@"; do
  target=$arg
done
printf '%s  %s\\n' "$HASH_VALUE" "$target"
exit 0
"""

UNAME_STUB = """#!/bin/sh
set -eu
printf '%s\\n' "$1" >> "$UNAME_LOG"
case "$1" in
  -s) printf '%s\\n' "$WANT_S" ;;
  -m) printf '%s\\n' "$WANT_M" ;;
  *) exit 1 ;;
esac
"""

CURL_DOUBLE = """import os
import sys

args = sys.argv[1:]
with open(os.environ["CURL_LOG"], "a", encoding="utf-8") as log:
    log.write("---\\n")
    for arg in args:
        log.write(arg + "\\n")
urls = [arg for arg in args if arg.startswith("https://")]
if len(urls) != 1 or not urls[0].startswith("https://github.com/") or "/releases/download/" not in urls[0]:
    sys.stderr.write("curl double: refusing non-GitHub URL\\n")
    sys.exit(1)
old = urls[0]
rewritten = "https://127.0.0.1:" + os.environ["CURL_PORT"] + old[len("https://github.com"):]
new_args = [rewritten if arg == old else arg for arg in args]
pid_log = os.environ.get("CURL_PID_LOG")
if pid_log:
    with open(pid_log, "a", encoding="utf-8") as handle:
        handle.write(str(os.getpid()) + "\\n")
real = os.environ["REAL_CURL"]
os.execv(real, [real, *new_args])
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def host_asset() -> str:
    pair = (os.uname().sysname, os.uname().machine)
    try:
        return ASSETS[pair]
    except KeyError as exc:
        raise AssertionError(f"unsupported test host {pair}") from exc


def command_log(text: str) -> list[list[str]]:
    groups: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if line == "---":
            if current:
                groups.append(current)
            current = []
            continue
        current.append(line)
    if current:
        groups.append(current)
    return groups


def versioned_tool(version: str, marker: str) -> str:
    return (
        "#!/bin/sh\n"
        f"# {marker}\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  printf '%s\\n' '{version}'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "install" ]; then\n'
        '  if [ -n "${LOCK_DIR:-}" ] && [ -d "$LOCK_DIR" ]; then\n'
        '    printf \'%s\\n\' held > "$LOCK_SEEN"\n'
        '  elif [ -n "${LOCK_SEEN:-}" ]; then\n'
        '    printf \'%s\\n\' missing > "$LOCK_SEEN"\n'
        "  fi\n"
        '  if [ -n "${INSTALL_LOG:-}" ]; then\n'
        f"    printf '%s\\n' '{marker}' >> \"$INSTALL_LOG\"\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 2\n"
    )


def version_script(version: str, marker: str) -> str:
    return (
        "#!/bin/sh\n"
        f"# {marker}\n"
        'if [ "$1" = "--version" ]; then\n'
        f"  printf '%s\\n' '{version}'\n"
        "  exit 0\n"
        "fi\n"
        "exit 2\n"
    )


def leftovers(root: Path) -> list[str]:
    found: list[str] = []
    bin_dir = root / "bin"
    if bin_dir.exists():
        for path in bin_dir.iterdir():
            if path.name != "tmux-goto":
                found.append("bin/" + path.name)
    for path in root.iterdir():
        if path.name.startswith(".tmux-goto-place"):
            found.append(path.name)
    return sorted(found)


def owner_held_files(owner_pid: int) -> list[str]:
    """Files a live holder may keep while its in-lock version check is blocked."""
    return sorted([
        LOCK_NAME,
        "bin/.placing-owner",
        f"bin/.placing-{owner_pid}.ver",
    ])


def lock_text(root: Path) -> str | None:
    for owner in sorted((root / LOCK_NAME).glob("owner*")):
        try:
            return owner.read_text()
        except FileNotFoundError:
            continue
    return None


class LocalHTTPS:
    """Loopback HTTPS release server. The curl double is the only client."""

    def __init__(self, mode: str, sums: bytes, payload: bytes) -> None:
        self.mode = mode
        self.sums = sums
        self.payload = payload
        self.paths: list[str] = []
        self.http_hits = 0
        self.stop = threading.Event()
        self.https_port = 0
        self.http_port = 0
        self.https: ThreadingHTTPServer | None = None
        self.http: ThreadingHTTPServer | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                outer.paths.append(self.path)
                if outer.mode == "stall" and self.path.endswith("/SHA256SUMS"):
                    if outer.pause(20):
                        self.send_bytes(200, outer.sums)
                    return
                if outer.mode == "stall":
                    while not outer.stop.is_set():
                        time.sleep(0.2)
                    return
                if outer.mode == "http_error" and self.path.endswith("/SHA256SUMS"):
                    self.send_bytes(404, outer.sums)
                    return
                if outer.mode == "https_redirect" and self.path.endswith("/SHA256SUMS"):
                    self.redirect(f"https://127.0.0.1:{outer.https_port}/final-sums")
                    return
                if outer.mode == "https_redirect" and self.path == "/final-sums":
                    self.send_bytes(200, outer.sums)
                    return
                if outer.mode == "https_redirect" and "/releases/download/" in self.path:
                    self.redirect(f"https://127.0.0.1:{outer.https_port}/final-asset")
                    return
                if outer.mode == "https_redirect" and self.path == "/final-asset":
                    self.send_bytes(200, outer.payload)
                    return
                if outer.mode == "http_redirect" and self.path.endswith("/SHA256SUMS"):
                    self.redirect(f"http://127.0.0.1:{outer.http_port}/sums")
                    return
                if self.path.endswith("/SHA256SUMS"):
                    self.send_bytes(200, outer.sums)
                    return
                if "/releases/download/" in self.path:
                    self.send_bytes(200, outer.payload)
                    return
                self.send_bytes(404, b"missing\n")

            def send_bytes(self, code: int, body: bytes) -> None:
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def redirect(self, location: str) -> None:
                try:
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    return

            def log_message(self, fmt: str, *args: object) -> None:
                return

        class PlainHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                outer.http_hits += 1
                body = outer.sums
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self._handler = Handler
        self._plain = PlainHandler

    def pause(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.stop.is_set():
                return False
            time.sleep(0.2)
        return True

    def start(self, cert: Path, key: Path) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.https = ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self.https.socket = context.wrap_socket(self.https.socket, server_side=True)
        self.https.timeout = 0.5
        self.https_port = self.https.server_address[1]
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), self._plain)
        self.http.timeout = 0.5
        self.http_port = self.http.server_address[1]
        for server in (self.https, self.http):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        for server in (self.https, self.http):
            if server is not None:
                server.shutdown()
                server.server_close()


class BinaryInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.procs: list[subprocess.Popen[str]] = []
        self.addCleanup(self.stop_procs)

    def stop_procs(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, 15)
                except ProcessLookupError:
                    pass
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def root_for(self, name: str, version: str = "1.0.0", awkward: bool = False) -> Path:
        parent = Path(self.tmp.name)
        root = parent / ("plugin's #root" if awkward else name)
        (root / "scripts").mkdir(parents=True)
        shutil.copy(REPO / "scripts" / "build-local.sh", root / "scripts" / "build-local.sh")
        shutil.copy(REPO / "scripts" / "place-binary.sh", root / "scripts" / "place-binary.sh")
        shutil.copy(REPO / "scripts" / "bootstrap-binary.sh", root / "scripts" / "bootstrap-binary.sh")
        (root / "bin").mkdir()
        (root / "VERSION").write_text(version + "\n")
        return root

    def other_cwd(self) -> Path:
        path = Path(self.tmp.name) / "other work"
        path.mkdir(exist_ok=True)
        return path

    def stub_dir(self) -> Path:
        path = Path(self.tmp.name) / "stubs"
        path.mkdir(exist_ok=True)
        return path

    def base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env.pop("CDPATH", None)
        env["PATH"] = str(self.stub_dir()) + os.pathsep + env.get("PATH", "/bin:/usr/bin")
        if extra:
            env.update(extra)
        return env

    def install_cargo(self) -> None:
        write_exe(self.stub_dir() / "cargo", CARGO_STUB)

    def cargo_env(self, root: Path, **extra: str) -> dict[str, str]:
        parent = Path(self.tmp.name)
        values = {
            "CARGO_ARGS": str(parent / "cargo-args"),
            "CARGO_PID": str(parent / "cargo-pid"),
            "CARGO_STARTED": str(parent / "cargo-started"),
            "CARGO_EXIT": "0",
        }
        values.update(extra)
        return self.base_env(values)

    def spawn(
        self,
        args: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.procs.append(proc)
        return proc

    def wait_for(self, pred, timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return
            time.sleep(0.05)
        self.fail("timed out waiting for condition")

    def one_line(self, stderr: str) -> str:
        self.assertTrue(stderr.endswith("\n"), repr(stderr))
        lines = stderr.splitlines()
        self.assertEqual(len(lines), 1, repr(stderr))
        self.assertTrue(lines[0].isascii(), lines[0])
        return lines[0]

    def assert_dead(self, pid: int) -> None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        state = subprocess.run(
            ["ps", "-p", str(pid), "-o", "state="],
            capture_output=True,
            text=True,
        )
        self.fail(f"pid {pid} still present state={state.stdout!r}")

    def assert_alive(self, pid: int) -> None:
        os.kill(pid, 0)
        state = subprocess.check_output(["ps", "-p", str(pid), "-o", "state="], text=True)
        self.assertFalse(state.strip().startswith("Z"), state)

    def write_old_binary(self, root: Path, payload: bytes = OLD_BYTES) -> Path:
        binary = root / "bin" / "tmux-goto"
        binary.write_bytes(payload)
        return binary

    def place(
        self,
        root: Path,
        mode: str,
        version: str,
        candidate: Path | None,
        env: dict[str, str] | None = None,
        timeout: float = 20,
        command: list[str] | None = None,
        separator: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        args = [
            "sh",
            str(root / "scripts" / "place-binary.sh"),
            mode,
            str(root),
            version,
        ]
        if candidate is not None:
            args.append(str(candidate))
        if separator or candidate is None:
            args.append("--")
        if command:
            args.extend(command)
        return subprocess.run(
            args,
            cwd=self.other_cwd(),
            env=env or self.base_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def build(
        self,
        root: Path,
        env: dict[str, str],
        timeout: float = 20,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(root / "scripts" / "build-local.sh")],
            cwd=self.other_cwd(),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def start_holder(
        self,
        root: Path,
        pinned: str,
        hold_version: str,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[str], Path]:
        parent = Path(self.tmp.name)
        hold = parent / "hold"
        ready = parent / "holder-ready"
        holder_pid = parent / "holder-pid"
        for path in (hold, ready, holder_pid):
            if path.exists():
                path.unlink()
        write_exe(root / "bin" / "tmux-goto", BLOCKER)
        candidate = root / "bin" / ".placing-owner"
        write_exe(candidate, version_script("9.9.9", "owner-candidate"))
        env = os.environ.copy()
        env.pop("CDPATH", None)
        env["HOLD_FILE"] = str(hold)
        env["HOLD_VERSION"] = hold_version
        env["HOLDER_READY"] = str(ready)
        env["HOLDER_PID"] = str(holder_pid)
        if extra_env:
            env.update(extra_env)
        proc = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "download",
                str(root),
                pinned,
                str(candidate),
            ],
            self.other_cwd(),
            env,
        )
        self.wait_for(lambda: ready.exists())
        self.wait_for(lambda: lock_text(root) is not None)
        return proc, hold

    def test_local_build_places_candidate_from_another_directory(self) -> None:
        root = self.root_for("ignored", awkward=True)
        self.assertIn(" ", str(root))
        self.assertIn("'", str(root))
        self.assertIn("#", str(root))
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        write_exe(payload, version_script("1.0.0", "local-build"))
        self.install_cargo()
        env = self.cargo_env(root, PAYLOAD=str(payload))

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual((Path(self.tmp.name) / "cargo-args").read_text(), "build --release --locked --target-dir target\n")
        self.assertEqual(binary.read_bytes(), payload.read_bytes())
        self.assertEqual(stat.S_IMODE(binary.stat().st_mode), 0o755)
        version = subprocess.run([str(binary), "--version"], capture_output=True)
        self.assertEqual(version.returncode, 0)
        self.assertEqual(version.stdout, b"1.0.0\n")
        self.assertEqual(version.stderr, b"")
        self.assertEqual((root / "VERSION").read_text().strip(), "1.0.0")
        self.assertEqual(leftovers(root), [])
        self.assertIsNone(lock_text(root))

    def test_build_failure_keeps_binary_and_foreign_lock(self) -> None:
        root = self.root_for("build-fail")
        owner, _hold = self.start_holder(root, "1.0.0", "0.9.0")
        before = (root / "bin" / "tmux-goto").read_bytes()
        token = lock_text(root)
        self.assertIsNotNone(token)
        self.install_cargo()
        env = self.cargo_env(root, CARGO_EXIT="1")

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: local build failed")
        self.assertEqual(proc.stdout, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assertEqual(lock_text(root), token)
        self.assert_alive(owner.pid)
        holder_pid = int((Path(self.tmp.name) / "holder-pid").read_text().strip())
        self.assert_alive(holder_pid)
        cargo_pid = int((Path(self.tmp.name) / "cargo-pid").read_text().strip())
        self.assert_dead(cargo_pid)
        self.assertEqual(leftovers(root), owner_held_files(owner.pid))

    def test_copy_failure_keeps_binary(self) -> None:
        root = self.root_for("copy-fail")
        binary = self.write_old_binary(root)
        self.install_cargo()
        env = self.cargo_env(root)

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot copy the release binary")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])
        self.assert_dead(int((Path(self.tmp.name) / "cargo-pid").read_text().strip()))

    def test_chmod_failure_keeps_binary(self) -> None:
        root = self.root_for("chmod-fail")
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        write_exe(payload, version_script("1.0.0", "chmod"))
        self.install_cargo()
        write_exe(self.stub_dir() / "chmod", CHMOD_STUB)
        env = self.cargo_env(root, PAYLOAD=str(payload), CHMOD_LOG=str(Path(self.tmp.name) / "chmod-log"))

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot set the candidate mode")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])
        self.assertTrue((Path(self.tmp.name) / "chmod-log").exists())

    def test_exec_failure_keeps_binary(self) -> None:
        root = self.root_for("exec-fail")
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        payload.write_text("#!/no/such/tmux-goto-interpreter\n")
        self.install_cargo()
        env = self.cargo_env(root, PAYLOAD=str(payload))

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot execute the candidate")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])

    def test_version_mismatch_keeps_binary(self) -> None:
        root = self.root_for("version-mismatch")
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        marker = Path(self.tmp.name) / "ran-version"
        payload.write_text(
            "#!/bin/sh\n"
            f"echo ran > '{marker}'\n"
            "printf '%s\\n' '9.9.9'\n"
        )
        payload.chmod(0o755)
        self.install_cargo()
        env = self.cargo_env(root, PAYLOAD=str(payload))

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: candidate version does not match VERSION")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])
        self.assertTrue(marker.exists())

    def test_rename_failure_keeps_binary(self) -> None:
        root = self.root_for("rename-fail")
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        write_exe(payload, version_script("1.0.0", "rename"))
        self.install_cargo()
        write_exe(self.stub_dir() / "mv", MV_STUB)
        env = self.cargo_env(root, PAYLOAD=str(payload))

        proc = self.build(root, env)

        self.assertEqual(proc.returncode, 13)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot place the binary")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])

    def test_interrupt_reaps_children_and_keeps_foreign_lock(self) -> None:
        root = self.root_for("interrupt")
        owner, _hold = self.start_holder(root, "1.0.0", "0.9.0")
        before = (root / "bin" / "tmux-goto").read_bytes()
        token = lock_text(root)
        self.install_cargo()
        child_file = Path(self.tmp.name) / "cargo-child"
        env = self.cargo_env(root, CARGO_CHILD_PID=str(child_file))
        proc = self.spawn(
            ["sh", str(root / "scripts" / "build-local.sh")],
            self.other_cwd(),
            env,
        )
        self.wait_for(lambda: child_file.exists())
        cargo_pid = int((Path(self.tmp.name) / "cargo-pid").read_text().strip())
        child_pid = int(child_file.read_text().strip())
        os.kill(proc.pid, 15)
        stdout, stderr = proc.communicate(timeout=10)

        self.assertEqual(proc.returncode, 143)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: local build interrupted")
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assertEqual(lock_text(root), token)
        self.assert_alive(owner.pid)
        self.assert_dead(cargo_pid)
        self.assert_dead(child_pid)
        self.assertEqual(leftovers(root), owner_held_files(owner.pid))

    def test_version_change_during_build_discards_candidate(self) -> None:
        root = self.root_for("drift")
        binary = self.write_old_binary(root)
        payload = Path(self.tmp.name) / "payload"
        write_exe(payload, version_script("1.0.0", "stale-pin"))
        self.install_cargo()
        go = Path(self.tmp.name) / "cargo-go"
        env = self.cargo_env(root, PAYLOAD=str(payload), CARGO_GO=str(go))
        proc = self.spawn(
            ["sh", str(root / "scripts" / "build-local.sh")],
            self.other_cwd(),
            env,
        )
        started = Path(self.tmp.name) / "cargo-started"
        self.wait_for(lambda: started.exists())
        (root / "VERSION").write_text("2.0.0\n")
        go.write_text("go\n")
        stdout, stderr = proc.communicate(timeout=15)

        self.assertEqual(proc.returncode, 10, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])

    def test_concurrent_local_and_download_share_the_critical_section(self) -> None:
        root = self.root_for("concurrent")
        parent = Path(self.tmp.name)
        hold = parent / "hold"
        ready = parent / "holder-ready"
        holder_pid_file = parent / "holder-pid"
        write_exe(root / "bin" / "tmux-goto", BLOCKER)
        before = (root / "bin" / "tmux-goto").read_bytes()
        local_payload = parent / "local-payload"
        write_exe(local_payload, version_script("1.0.0", "older-local"))
        download_candidate = root / "bin" / ".placing-download"
        download_script = version_script("2.0.0", "newer-download")
        write_exe(download_candidate, download_script)
        self.install_cargo()
        go = parent / "cargo-go"
        build_env = self.cargo_env(root, PAYLOAD=str(local_payload), CARGO_GO=str(go))
        build_proc = self.spawn(
            ["sh", str(root / "scripts" / "build-local.sh")],
            self.other_cwd(),
            build_env,
        )
        self.wait_for(lambda: (parent / "cargo-started").exists())
        (root / "VERSION").write_text("2.0.0\n")
        download_env = os.environ.copy()
        download_env.pop("CDPATH", None)
        download_env["HOLD_FILE"] = str(hold)
        download_env["HOLD_VERSION"] = "0.9.0"
        download_env["HOLDER_READY"] = str(ready)
        download_env["HOLDER_PID"] = str(holder_pid_file)
        download = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "download",
                str(root),
                "2.0.0",
                str(download_candidate),
            ],
            self.other_cwd(),
            download_env,
        )
        self.wait_for(lambda: ready.exists())
        self.assertEqual(lock_text(root).splitlines()[0], str(download.pid))
        go.write_text("go\n")

        def local_candidate_ready() -> bool:
            for path in (root / "bin").iterdir():
                if path.name.startswith(".placing-") and path.name != ".placing-download" and ".ver" not in path.name and ".exp" not in path.name:
                    return True
            return False

        self.wait_for(local_candidate_ready)
        time.sleep(0.3)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assertTrue(local_candidate_ready())
        self.assertEqual(lock_text(root).splitlines()[0], str(download.pid))
        hold.write_text("go\n")
        build_out, build_err = build_proc.communicate(timeout=15)
        download_out, download_err = download.communicate(timeout=15)

        self.assertEqual(download.returncode, 0, download_err)
        self.assertEqual(download_out, "")
        self.assertEqual(download_err, "")
        self.assertEqual(build_proc.returncode, 10, build_err)
        self.assertEqual(build_out, "")
        self.assertEqual(self.one_line(build_err), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), download_script.encode())
        version = subprocess.run([str(root / "bin" / "tmux-goto"), "--version"], capture_output=True)
        self.assertEqual(version.stdout, b"2.0.0\n")
        self.assertEqual(leftovers(root), [])

    def test_download_keeps_existing_binary_when_version_matches(self) -> None:
        root = self.root_for("download-keep")
        existing = version_script("1.0.0", "already-installed")
        write_exe(root / "bin" / "tmux-goto", existing)
        candidate = root / "bin" / ".placing-new"
        write_exe(candidate, version_script("1.0.0", "should-not-replace"))

        proc = self.place(root, "download", "1.0.0", candidate)

        self.assertEqual(proc.returncode, 12, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), existing)
        self.assertEqual(leftovers(root), [])

    def test_local_replaces_existing_binary_when_version_matches(self) -> None:
        root = self.root_for("local-replace")
        write_exe(root / "bin" / "tmux-goto", version_script("1.0.0", "old-bytes"))
        candidate = root / "bin" / ".placing-new"
        replacement = version_script("1.0.0", "new-bytes")
        write_exe(candidate, replacement)

        proc = self.place(root, "local", "1.0.0", candidate)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), replacement)
        version = subprocess.run([str(root / "bin" / "tmux-goto"), "--version"], capture_output=True)
        self.assertEqual(version.stdout, b"1.0.0\n")
        self.assertEqual(leftovers(root), [])

    def test_contended_acquire_succeeds_after_owner_releases(self) -> None:
        root = self.root_for("contended")
        owner, hold = self.start_holder(root, "1.0.0", "1.0.0")
        before = (root / "bin" / "tmux-goto").read_bytes()
        token = lock_text(root)
        candidate = root / "bin" / ".placing-waiter"
        replacement = version_script("1.0.0", "waiter-bytes")
        write_exe(candidate, replacement)
        waiter = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "local",
                str(root),
                "1.0.0",
                str(candidate),
            ],
            self.other_cwd(),
            self.base_env(),
        )
        time.sleep(0.4)
        self.assertIsNone(waiter.poll())
        self.assertEqual(lock_text(root), token)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assert_alive(owner.pid)
        hold.write_text("go\n")
        waiter_out, waiter_err = waiter.communicate(timeout=10)
        owner_out, owner_err = owner.communicate(timeout=10)

        self.assertEqual(owner.returncode, 12, owner_err)
        self.assertEqual(owner_out, "")
        self.assertEqual(owner_err, "")
        self.assertEqual(waiter.returncode, 0, waiter_err)
        self.assertEqual(waiter_out, "")
        self.assertEqual(waiter_err, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), replacement)
        self.assertEqual(leftovers(root), [])

    def test_wait_past_limit_leaves_live_lock_and_binary(self) -> None:
        root = self.root_for("timeout")
        owner, _hold = self.start_holder(root, "1.0.0", "0.9.0")
        before = (root / "bin" / "tmux-goto").read_bytes()
        token = lock_text(root)
        candidate = root / "bin" / ".placing-waiter"
        write_exe(candidate, version_script("1.0.0", "should-not-land"))
        marker = Path(self.tmp.name) / "timeout-hook"
        hook = Path(self.tmp.name) / "timeout-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})
        started = time.monotonic()
        proc = self.place(
            root,
            "local",
            "1.0.0",
            candidate,
            env=env,
            timeout=60,
            command=[str(hook)],
        )
        elapsed = time.monotonic() - started

        self.assertEqual(proc.returncode, 11, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: timed out waiting for the placement lock")
        self.assertEqual(proc.stdout, "")
        self.assertGreaterEqual(elapsed, 29)
        self.assertLess(elapsed, 45)
        self.assertFalse(marker.exists())
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assertEqual(lock_text(root), token)
        self.assert_alive(owner.pid)
        holder_pid = int((Path(self.tmp.name) / "holder-pid").read_text().strip())
        self.assert_alive(holder_pid)
        self.assertEqual(leftovers(root), owner_held_files(owner.pid))

    def test_sigkill_orphan_is_reclaimed_and_non_owner_keeps_it(self) -> None:
        root = self.root_for("orphan")
        owner, _hold = self.start_holder(root, "1.0.0", "0.9.0")
        token = lock_text(root)
        self.assertTrue(token)
        self.assertTrue(token.startswith(str(owner.pid) + "\n"))
        os.kill(owner.pid, 9)
        time.sleep(0.2)
        self.assertEqual(lock_text(root), token)
        self.install_cargo()
        failed = self.build(root, self.cargo_env(root, CARGO_EXIT="1"))
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(self.one_line(failed.stderr), "tmux-goto: local build failed")
        self.assertEqual(lock_text(root), token)
        self.assertTrue((root / "bin" / ".placing-owner").exists())

        payload = Path(self.tmp.name) / "reclaim-payload"
        write_exe(payload, version_script("1.0.0", "reclaimed"))
        self.install_cargo()
        started = time.monotonic()
        placed = self.build(root, self.cargo_env(root, PAYLOAD=str(payload)))
        elapsed = time.monotonic() - started

        self.assertEqual(placed.returncode, 0, placed.stderr)
        self.assertEqual(placed.stderr, "")
        self.assertLess(elapsed, 2.5)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), payload.read_bytes())
        version = subprocess.run([str(root / "bin" / "tmux-goto"), "--version"], capture_output=True)
        self.assertEqual(version.stdout, b"1.0.0\n")
        self.assertIsNone(lock_text(root))
        self.assertFalse((root / LOCK_NAME).exists())
        owner.wait(timeout=2)

    def test_delayed_reclaimer_cannot_expose_a_live_owners_critical_section(self) -> None:
        root = self.root_for("reclaim-race")
        dead, _ = self.start_holder(root, "1.0.0", "0.9.0")
        dead.kill()
        dead.wait(timeout=3)
        parent = Path(self.tmp.name)
        before = parent / "before-reclaim"
        after = parent / "after-reclaim"
        resume_before = parent / "resume-before"
        resume_after = parent / "resume-after"
        for tool in ("mv", "rm"):
            write_exe(self.stub_dir() / tool, f'''#!/bin/sh
pause=0
for arg in "$@"; do
  case "$arg" in
    */.tmux-goto-place.reclaim.*|*/.tmux-goto-place.lock/owner*) pause=1 ;;
  esac
done
if [ "${{PAUSE_RECLAIM:-}}" = 1 ] && [ "$pause" = 1 ] && [ ! -f "{before}" ]; then
  : > "{before}"
  while [ ! -f "{resume_before}" ]; do /bin/sleep 0.02; done
  /bin/{tool} "$@"
  rc=$?
  : > "{after}"
  while [ ! -f "{resume_after}" ]; do /bin/sleep 0.02; done
  exit "$rc"
fi
exec /bin/{tool} "$@"
''')
        candidates = {}
        for role in ("a", "b", "c"):
            path = root / "bin" / f".placing-{role}"
            write_exe(path, version_script("1.0.0", role))
            candidates[role] = path
        b_bytes = candidates["b"].read_bytes()
        b_started, b_release = parent / "b-started", parent / "b-release"
        c_started = parent / "c-started"
        a_waiting, c_waiting = parent / "a-waiting", parent / "c-waiting"
        write_exe(self.stub_dir() / "sleep", '''#!/bin/sh
if [ -n "${WAITING_MARKER:-}" ]; then : > "$WAITING_MARKER"; fi
exec /bin/sleep "$@"
''')
        followup = parent / "followup"
        write_exe(followup, '''#!/bin/sh
: > "$1"
if [ "$#" -eq 2 ]; then
  while [ ! -f "$2" ]; do /bin/sleep 0.02; done
fi
''')

        def start(role, command=(), extra=None):
            return self.spawn([
                "sh", str(root / "scripts/place-binary.sh"), "local", str(root),
                "1.0.0", str(candidates[role]), "--", *map(str, command),
            ], self.other_cwd(), self.base_env(extra))

        a = start("a", extra={"PAUSE_RECLAIM": "1", "WAITING_MARKER": str(a_waiting)})
        self.wait_for(before.exists)
        b = start("b", [followup, b_started, b_release])
        self.wait_for(b_started.exists)
        b_token = lock_text(root)
        resume_before.touch()
        self.wait_for(after.exists)
        c = start("c", [followup, c_started], {"WAITING_MARKER": str(c_waiting)})
        self.wait_for(lambda: c_started.exists() or c_waiting.exists())
        self.assertFalse(c_started.exists(), "C entered B's critical section")
        self.assertIsNone(c.poll())
        self.assertEqual(lock_text(root), b_token)
        self.assertTrue(candidates["a"].exists())
        self.assertTrue(candidates["c"].exists())
        self.assertEqual((root / "bin/tmux-goto").read_bytes(), b_bytes)
        resume_after.touch()
        self.wait_for(a_waiting.exists)
        self.assertFalse(c_started.exists())
        self.assertEqual(lock_text(root), b_token)
        b_release.touch()
        for proc in (a, b, c):
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual((out, err), ("", ""))
        self.assertTrue(c_started.exists())
        self.assertEqual(leftovers(root), sorted([
            "bin/.placing-owner", f"bin/.placing-{dead.pid}.ver",
        ]))

    def test_delayed_publisher_cannot_enter_a_recreated_live_lock(self) -> None:
        root = self.root_for("publish-race")
        parent = Path(self.tmp.name)
        paused, resume = parent / "publisher-paused", parent / "publisher-resume"
        write_exe(self.stub_dir() / "mkdir", f'''#!/bin/sh
/bin/mkdir "$@"
rc=$?
case "$*" in
  *tmux-goto-place.lock)
    if [ "$rc" = 0 ] && [ "${{PAUSE_PUBLISH:-}}" = 1 ] && [ ! -f "{paused}" ]; then
      : > "{paused}"
      while [ ! -f "{resume}" ]; do /bin/sleep 0.02; done
    fi ;;
esac
exit "$rc"
''')
        write_exe(self.stub_dir() / "sleep", '''#!/bin/sh
if [ -n "${WAITING_MARKER:-}" ]; then : > "$WAITING_MARKER"; fi
if [ "${FAST_WAIT:-}" = 1 ]; then exec /bin/sleep 0.01; fi
exec /bin/sleep "$@"
''')
        a_candidate = root / "bin/.placing-a"
        b_candidate = root / "bin/.placing-b"
        write_exe(a_candidate, version_script("1.0.0", "a"))
        write_exe(b_candidate, version_script("1.0.0", "b"))
        b_bytes = b_candidate.read_bytes()
        b_started, b_release = parent / "b-started", parent / "b-release"
        a_waiting = parent / "a-waiting"
        followup = parent / "hold-followup"
        write_exe(followup, f'''#!/bin/sh
: > "{b_started}"
while [ ! -f "{b_release}" ]; do /bin/sleep 0.02; done
''')
        args = ["sh", str(root / "scripts/place-binary.sh"), "local", str(root), "1.0.0"]
        a = self.spawn(args + [str(a_candidate)], self.other_cwd(),
                       self.base_env({"PAUSE_PUBLISH": "1", "WAITING_MARKER": str(a_waiting)}))
        self.wait_for(paused.exists)
        b = self.spawn(args + [str(b_candidate), str(followup)], self.other_cwd(),
                       self.base_env({"FAST_WAIT": "1"}))
        self.wait_for(b_started.exists)
        token = lock_text(root)
        self.assertEqual(token.splitlines()[0], str(b.pid))
        resume.touch()
        self.wait_for(a_waiting.exists)
        self.assertIsNone(a.poll())
        self.assertTrue(a_candidate.exists())
        self.assertEqual(lock_text(root), token)
        self.assertEqual((root / "bin/tmux-goto").read_bytes(), b_bytes)
        b_release.touch()
        for proc in (a, b):
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual((out, err), ("", ""))
        self.assertEqual(leftovers(root), [])

    def test_invalid_call_preserves_an_unpublished_foreign_lock(self) -> None:
        root = self.root_for("foreign-empty-lock")
        installed = self.write_old_binary(root)
        lock = root / LOCK_NAME
        lock.mkdir()
        result = self.place(root, "local", "1.0.0", installed)
        self.assertEqual(result.returncode, 13, result.stderr)
        self.assertTrue(lock.is_dir())
        self.assertEqual(installed.read_bytes(), OLD_BYTES)

    def test_locale_mismatch_does_not_steal_a_live_lock(self) -> None:
        root = self.root_for("locale")
        owner, hold = self.start_holder(root, "1.0.0", "0.9.0")
        before = (root / "bin" / "tmux-goto").read_bytes()
        owner_bytes = (root / "bin" / ".placing-owner").read_bytes()
        token = lock_text(root)
        self.assertEqual(token.splitlines()[0], str(owner.pid))
        waiter_candidate = root / "bin" / ".placing-waiter"
        write_exe(waiter_candidate, version_script("1.0.0", "locale-waiter"))
        env = self.base_env()
        env["LC_ALL"] = "C"
        waiter = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "local",
                str(root),
                "1.0.0",
                str(waiter_candidate),
            ],
            self.other_cwd(),
            env,
        )
        time.sleep(1.2)
        self.assertIsNone(waiter.poll())
        self.assertEqual(lock_text(root), token)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)

        (root / "VERSION").write_text("2.0.0\n")
        hold.write_text("go\n")
        owner_out, owner_err = owner.communicate(timeout=10)
        waiter_out, waiter_err = waiter.communicate(timeout=10)

        self.assertEqual(owner.returncode, 0, owner_err)
        self.assertEqual(owner_out, "")
        self.assertEqual(owner_err, "")
        self.assertEqual(waiter.returncode, 10, waiter_err)
        self.assertEqual(waiter_out, "")
        self.assertEqual(self.one_line(waiter_err), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), owner_bytes)
        self.assertIsNone(lock_text(root))
        self.assertEqual(leftovers(root), [])

    def test_timezone_mismatch_does_not_steal_a_live_lock(self) -> None:
        root = self.root_for("timezone")
        owner, hold = self.start_holder(root, "1.0.0", "0.9.0", extra_env={"TZ": "UTC"})
        before = (root / "bin" / "tmux-goto").read_bytes()
        token = lock_text(root)
        self.assertEqual(token.splitlines()[0], str(owner.pid))
        waiter_candidate = root / "bin" / ".placing-waiter"
        write_exe(waiter_candidate, version_script("1.0.0", "tz-waiter"))
        waiter_bytes = waiter_candidate.read_bytes()
        env = self.base_env()
        env["TZ"] = "Asia/Seoul"
        waiter = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "local",
                str(root),
                "1.0.0",
                str(waiter_candidate),
            ],
            self.other_cwd(),
            env,
        )
        time.sleep(1.2)
        self.assertIsNone(waiter.poll())
        self.assertEqual(lock_text(root), token)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)

        hold.write_text("go\n")
        owner_out, owner_err = owner.communicate(timeout=10)
        waiter_out, waiter_err = waiter.communicate(timeout=10)

        self.assertEqual(owner.returncode, 0, owner_err)
        self.assertEqual(owner_out, "")
        self.assertEqual(owner_err, "")
        self.assertEqual(waiter.returncode, 0, waiter_err)
        self.assertEqual(waiter_out, "")
        self.assertEqual(waiter_err, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), waiter_bytes)
        self.assertIsNone(lock_text(root))
        self.assertEqual(leftovers(root), [])

    def test_followup_runs_inside_the_lock_and_then_waiter_proceeds(self) -> None:
        root = self.root_for("follow-up")
        write_exe(root / "bin" / "tmux-goto", version_script("0.0.1", "before-follow-up"))
        first = version_script("1.0.0", "owner-follow-up")
        second = version_script("1.0.0", "waiter-follow-up")
        first_path = root / "bin" / ".placing-first"
        second_path = root / "bin" / ".placing-second"
        write_exe(first_path, first)
        write_exe(second_path, second)
        marker = Path(self.tmp.name) / "hook-started"
        done = Path(self.tmp.name) / "hook-done"
        release = Path(self.tmp.name) / "hook-release"
        hook = Path(self.tmp.name) / "hook.sh"
        write_exe(
            hook,
            "#!/bin/sh\n"
            "printf '%s\\n' started > \"$HOOK_MARKER\"\n"
            "while [ ! -f \"$HOOK_RELEASE\" ]; do\n"
            "  sleep 1\n"
            "done\n"
            "printf '%s\\n' done > \"$HOOK_DONE\"\n"
            "exit 0\n",
        )
        env = self.base_env({
            "HOOK_MARKER": str(marker),
            "HOOK_DONE": str(done),
            "HOOK_RELEASE": str(release),
        })
        owner = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "local",
                str(root),
                "1.0.0",
                str(first_path),
                str(hook),
            ],
            self.other_cwd(),
            env,
        )
        self.wait_for(lambda: marker.exists())
        self.assertFalse(done.exists())
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), first)
        self.assertEqual(lock_text(root).splitlines()[0], str(owner.pid))
        waiter = self.spawn(
            [
                "sh",
                str(root / "scripts" / "place-binary.sh"),
                "local",
                str(root),
                "1.0.0",
                str(second_path),
            ],
            self.other_cwd(),
            self.base_env(),
        )
        time.sleep(0.4)
        self.assertIsNone(waiter.poll())
        self.assertFalse(done.exists())
        self.assertEqual(lock_text(root).splitlines()[0], str(owner.pid))
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), first)

        release.write_text("go\n")
        owner_out, owner_err = owner.communicate(timeout=10)
        self.assertEqual(owner.returncode, 0, owner_err)
        self.assertEqual(owner_out, "")
        self.assertEqual(owner_err, "")
        self.assertTrue(done.exists())
        held = lock_text(root)
        if held is not None:
            self.assertNotEqual(held.splitlines()[0], str(owner.pid))
        waiter_out, waiter_err = waiter.communicate(timeout=10)

        self.assertEqual(waiter.returncode, 0, waiter_err)
        self.assertEqual(waiter_out, "")
        self.assertEqual(waiter_err, "")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), second)
        self.assertIsNone(lock_text(root))
        self.assertEqual(leftovers(root), [])

    def test_version_drift_does_not_run_followup(self) -> None:
        root = self.root_for("drift-hook", version="2.0.0")
        binary = self.write_old_binary(root)
        candidate = root / "bin" / ".placing-drift"
        write_exe(candidate, version_script("1.0.0", "drift-candidate"))
        marker = Path(self.tmp.name) / "drift-hook-marker"
        hook = Path(self.tmp.name) / "drift-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "local", "1.0.0", candidate, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(proc.stdout, "")
        self.assertFalse(marker.exists())
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])

    def test_followup_failure_keeps_renamed_bytes_and_releases_lock(self) -> None:
        root = self.root_for("hook-fail")
        self.write_old_binary(root)
        replacement = version_script("1.0.0", "kept-after-hook-failure")
        candidate = root / "bin" / ".placing-new"
        write_exe(candidate, replacement)
        hook = Path(self.tmp.name) / "fail-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' 'tmux-goto: follow-up failed' >&2\nexit 1\n")

        proc = self.place(root, "local", "1.0.0", candidate, command=[str(hook)])

        self.assertEqual(proc.returncode, 14)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: follow-up failed")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), replacement)
        self.assertIsNone(lock_text(root))
        self.assertEqual(leftovers(root), [])

    def test_download_match_runs_followup_inside_the_hold(self) -> None:
        root = self.root_for("download-hook")
        existing = version_script("1.0.0", "already-current")
        write_exe(root / "bin" / "tmux-goto", existing)
        candidate = root / "bin" / ".placing-download"
        write_exe(candidate, version_script("1.0.0", "discard-me"))
        marker = Path(self.tmp.name) / "download-hook-marker"
        hook = Path(self.tmp.name) / "download-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "download", "1.0.0", candidate, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 12, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(marker.read_text(), "ran\n")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), existing)
        self.assertEqual(leftovers(root), [])

    def test_bad_mode_removes_candidate_but_not_installed_binary(self) -> None:
        root = self.root_for("bad-mode")
        installed = self.write_old_binary(root)
        candidate = root / "bin" / ".placing-x"
        candidate.write_bytes(b"temp-candidate\n")
        script = str(root / "scripts" / "place-binary.sh")

        proc = subprocess.run(
            ["sh", script, "nosuch", str(root), "1.0.0", str(candidate)],
            cwd=self.other_cwd(),
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(proc.returncode, 13)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot place the binary")
        self.assertEqual(proc.stdout, "")
        self.assertFalse(candidate.exists())
        self.assertFalse((root / LOCK_NAME).exists())
        self.assertEqual(installed.read_bytes(), OLD_BYTES)

        proc = subprocess.run(
            ["sh", script, "nosuch", str(root), "1.0.0", str(installed)],
            cwd=self.other_cwd(),
            capture_output=True,
            text=True,
            timeout=10,
        )

        self.assertEqual(proc.returncode, 13)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot place the binary")
        self.assertEqual(installed.read_bytes(), OLD_BYTES)
        self.assertFalse((root / LOCK_NAME).exists())
        self.assertEqual(leftovers(root), [])

    def test_gitignore_covers_binary_target_lock_and_candidates(self) -> None:
        ignored = [
            "bin/tmux-goto",
            "target/release/tmux-goto",
            ".tmux-goto-place.lock/owner",
            ".tmux-goto-place.owner.4.abcd",
            ".tmux-goto-place.reclaim.4.abcd.0",
            "bin/.placing-4-abcd",
            "bin/.placing-4.ver",
        ]
        for name in ignored:
            proc = subprocess.run(
                ["git", "check-ignore", "-q", "--", name],
                cwd=REPO,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, name)
        for name in ("README.md", "scripts/build-local.sh", "scripts/bootstrap-binary.sh", "VERSION"):
            proc = subprocess.run(
                ["git", "check-ignore", "-q", "--", name],
                cwd=REPO,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0, name)

    def init_origin(self, root: Path, url: str) -> None:
        git = shutil.which("git") or "git"
        subprocess.run([git, "init", "-q", str(root)], check=True, capture_output=True, text=True)
        subprocess.run([git, "-C", str(root), "remote", "remove", "origin"], capture_output=True, text=True)
        subprocess.run(
            [git, "-C", str(root), "remote", "add", "origin", url],
            check=True,
            capture_output=True,
            text=True,
        )

    def support_dir(self, hide: set[str]) -> Path:
        path = Path(self.tmp.name) / f"support-{len(list(Path(self.tmp.name).glob('support-*')))}"
        path.mkdir()
        for tool in SUPPORT_TOOLS:
            if tool in hide:
                continue
            found = shutil.which(tool)
            if found:
                os.symlink(found, path / tool)
        return path

    def bootstrap_env(
        self,
        extra: dict[str, str] | None = None,
        hide: set[str] | None = None,
    ) -> dict[str, str]:
        env = os.environ.copy()
        env.pop("CDPATH", None)
        for key in PROXY_KEYS:
            env.pop(key, None)
        if hide is None:
            env["PATH"] = str(self.stub_dir()) + os.pathsep + env.get("PATH", "/bin:/usr/bin")
        else:
            env["PATH"] = str(self.stub_dir()) + os.pathsep + str(self.support_dir(hide))
        if extra:
            env.update(extra)
        return env

    def bootstrap(
        self,
        root: Path,
        env: dict[str, str],
        timeout: float = 20,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(root / "scripts" / "bootstrap-binary.sh")],
            cwd=self.other_cwd(),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def spawn_bootstrap(self, root: Path, env: dict[str, str]) -> subprocess.Popen[str]:
        return self.spawn(
            ["sh", str(root / "scripts" / "bootstrap-binary.sh")],
            self.other_cwd(),
            env,
        )

    def release_urls(self, asset: str, version: str = "1.0.0") -> tuple[str, str]:
        base = f"https://github.com/acme/widgets/releases/download/{version}"
        return f"{base}/SHA256SUMS", f"{base}/{asset}"

    def assert_download(self, args: list[str], url: str) -> None:
        self.assertEqual(
            args[:10],
            [
                "--disable",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--location",
                "--fail",
                "--connect-timeout",
                "5",
                "--max-time",
            ],
        )
        self.assertGreaterEqual(int(args[10]), 1)
        self.assertLessEqual(int(args[10]), 30)
        self.assertEqual(args[11], "--output")
        output = Path(args[12])
        self.assertEqual(output.parent.name, "bin")
        self.assertNotEqual(output.name, "tmux-goto")
        self.assertTrue(output.name.startswith(".placing-"))
        self.assertEqual(args[13], "--")
        self.assertEqual(args[14], url)
        self.assertEqual(len(args), 15)
        for banned in ("--insecure", "-k", "--cacert", "--retry", "--retry-all-errors"):
            self.assertNotIn(banned, args)

    def enable_curl(self) -> None:
        write_exe(self.stub_dir() / "curl", CURL_STUB)

    def enable_hash(self, *names: str) -> None:
        for name in names:
            write_exe(self.stub_dir() / name, HASH_STUB)

    def enable_uname(self) -> None:
        write_exe(self.stub_dir() / "uname", UNAME_STUB)

    def stage_download(
        self,
        name: str,
        *,
        version: str = "1.0.0",
        origin: str | None = "https://github.com/acme/widgets.git",
        asset: str | None = None,
        payload_text: str | None = None,
        sums: str | None = None,
        awkward: bool = False,
    ) -> SimpleNamespace:
        root = self.root_for(name, version=version, awkward=awkward)
        if origin is not None:
            self.init_origin(root, origin)
        binary = self.write_old_binary(root)
        binary.chmod(0o644)
        asset = asset or host_asset()
        payload = Path(self.tmp.name) / f"{name}-payload"
        write_exe(payload, payload_text or versioned_tool(version, "downloaded"))
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        sums_path = Path(self.tmp.name) / f"{name}-sums"
        if sums is None:
            sums_path.write_text(f"{'11' * 32}  tmux-goto-other\n{digest}  {asset}\n")
        else:
            sums_path.write_text(sums)
        parent = Path(self.tmp.name)
        return SimpleNamespace(
            root=root,
            binary=binary,
            asset=asset,
            payload=payload,
            digest=digest,
            sums=sums_path,
            curl_log=parent / f"{name}-curl",
            hash_log=parent / f"{name}-hash",
            install_log=parent / f"{name}-install",
            lock_seen=parent / f"{name}-lock",
            uname_log=parent / f"{name}-uname",
            version=version,
        )

    def stage_env(
        self,
        stage: SimpleNamespace,
        extra: dict[str, str] | None = None,
        hide: set[str] | None = None,
    ) -> dict[str, str]:
        values = {
            "CURL_LOG": str(stage.curl_log),
            "HASH_LOG": str(stage.hash_log),
            "HASH_VALUE": stage.digest,
            "SUMS_FILE": str(stage.sums),
            "CURL_PAYLOAD": str(stage.payload),
            "INSTALL_LOG": str(stage.install_log),
            "LOCK_SEEN": str(stage.lock_seen),
            "LOCK_DIR": str(stage.root / LOCK_NAME),
            "UNAME_LOG": str(stage.uname_log),
        }
        if extra:
            values.update(extra)
        return self.bootstrap_env(values, hide=hide)

    def assert_kept(self, stage: SimpleNamespace, proc: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.one_line(proc.stderr), message)
        self.assertEqual(stage.binary.read_bytes(), OLD_BYTES)
        self.assertFalse(stage.install_log.exists())
        self.assertEqual(leftovers(stage.root), [])
        self.assertFalse((stage.root / LOCK_NAME).exists())

    def test_recheck_without_candidate_runs_followup(self) -> None:
        root = self.root_for("recheck-match")
        existing = version_script("1.0.0", "stay")
        write_exe(root / "bin" / "tmux-goto", existing)
        marker = Path(self.tmp.name) / "recheck-marker"
        hook = Path(self.tmp.name) / "recheck-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "download", "1.0.0", None, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 12, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(marker.read_text(), "\n")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), existing)
        self.assertEqual(leftovers(root), [])

    def test_recheck_without_candidate_returns_15_when_binary_differs(self) -> None:
        root = self.root_for("recheck-miss")
        existing = version_script("9.9.9", "different")
        write_exe(root / "bin" / "tmux-goto", existing)
        marker = Path(self.tmp.name) / "recheck-miss-marker"
        hook = Path(self.tmp.name) / "recheck-miss-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "download", "1.0.0", None, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 15, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertFalse(marker.exists())
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), existing)
        self.assertEqual(leftovers(root), [])

    def test_recheck_without_candidate_sees_version_drift(self) -> None:
        root = self.root_for("recheck-drift", version="2.0.0")
        write_exe(root / "bin" / "tmux-goto", version_script("1.0.0", "drift"))
        marker = Path(self.tmp.name) / "recheck-drift-marker"
        hook = Path(self.tmp.name) / "recheck-drift-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "download", "1.0.0", None, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(proc.stdout, "")
        self.assertFalse(marker.exists())
        self.assertEqual(leftovers(root), [])

    def test_local_mode_rejects_a_missing_candidate(self) -> None:
        root = self.root_for("local-omit")
        binary = self.write_old_binary(root)
        marker = Path(self.tmp.name) / "local-omit-marker"
        hook = Path(self.tmp.name) / "local-omit-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' ran > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(root, "local", "1.0.0", None, env=env, command=[str(hook)])

        self.assertEqual(proc.returncode, 13, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot place the binary")
        self.assertFalse(marker.exists())
        self.assertEqual(binary.read_bytes(), OLD_BYTES)
        self.assertEqual(leftovers(root), [])

    def test_separator_is_not_passed_to_the_followup(self) -> None:
        root = self.root_for("separator")
        existing = version_script("1.0.0", "separator-bytes")
        write_exe(root / "bin" / "tmux-goto", existing)
        candidate = root / "bin" / ".placing-separator"
        write_exe(candidate, version_script("1.0.0", "unused"))
        marker = Path(self.tmp.name) / "separator-marker"
        hook = Path(self.tmp.name) / "separator-hook.sh"
        write_exe(hook, "#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$HOOK_MARKER\"\nexit 0\n")
        env = self.base_env({"HOOK_MARKER": str(marker)})

        proc = self.place(
            root,
            "download",
            "1.0.0",
            candidate,
            env=env,
            command=[str(hook)],
            separator=True,
        )

        self.assertEqual(proc.returncode, 12, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(marker.read_text(), "\n")
        self.assertEqual((root / "bin" / "tmux-goto").read_text(), existing)
        self.assertEqual(leftovers(root), [])

    def test_first_download_installs_inside_the_lock(self) -> None:
        stage = self.stage_download("first", awkward=True)
        self.assertIn(" ", str(stage.root))
        self.assertIn("'", str(stage.root))
        self.assertIn("#", str(stage.root))
        self.enable_curl()
        self.enable_hash("sha256sum")

        proc = self.bootstrap(stage.root, self.stage_env(stage))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertEqual(stat.S_IMODE(stage.binary.stat().st_mode), 0o755)
        version = subprocess.run([str(stage.binary), "--version"], capture_output=True)
        self.assertEqual(version.stdout, b"1.0.0\n")
        self.assertEqual(stage.install_log.read_text(), "downloaded\n")
        self.assertEqual(stage.lock_seen.read_text(), "held\n")
        calls = command_log(stage.curl_log.read_text())
        sums_url, asset_url = self.release_urls(stage.asset)
        self.assertEqual(len(calls), 2)
        self.assert_download(calls[0], sums_url)
        self.assert_download(calls[1], asset_url)
        self.assertLessEqual(int(calls[1][10]), int(calls[0][10]))
        groups = command_log(stage.hash_log.read_text())
        self.assertEqual(len(groups), 1)
        self.assertEqual(Path(groups[0][0]).name, "sha256sum")
        self.assertEqual(groups[0][1:], ["--", groups[0][-1]])
        self.assertTrue(groups[0][-1].endswith(Path(groups[0][-1]).name))
        self.assertNotEqual(Path(groups[0][-1]).name, "tmux-goto")
        self.assertIsNone(lock_text(stage.root))
        self.assertEqual(leftovers(stage.root), [])

    def test_matching_binary_installs_without_download_tools(self) -> None:
        root = self.root_for("fast-tools")
        binary = root / "bin" / "tmux-goto"
        write_exe(binary, versioned_tool("1.0.0", "already"))
        before = binary.read_bytes()
        install_log = Path(self.tmp.name) / "fast-install"
        lock_seen = Path(self.tmp.name) / "fast-lock"
        env = self.bootstrap_env(
            {
                "INSTALL_LOG": str(install_log),
                "LOCK_SEEN": str(lock_seen),
                "LOCK_DIR": str(root / LOCK_NAME),
            },
            hide={"curl", "sha256sum", "shasum", "git", "uname"},
        )

        proc = self.bootstrap(root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(binary.read_bytes(), before)
        self.assertEqual(install_log.read_text(), "already\n")
        self.assertEqual(lock_seen.read_text(), "held\n")
        self.assertIsNone(lock_text(root))
        self.assertEqual(leftovers(root), [])

    def test_local_build_is_used_without_download(self) -> None:
        root = self.root_for("built-fast")
        payload = Path(self.tmp.name) / "built-payload"
        write_exe(payload, versioned_tool("1.0.0", "from-build"))
        self.install_cargo()
        built = self.build(root, self.cargo_env(root, PAYLOAD=str(payload)))
        self.assertEqual(built.returncode, 0, built.stderr)
        binary = root / "bin" / "tmux-goto"
        before = binary.read_bytes()
        self.assertEqual(before, payload.read_bytes())
        install_log = Path(self.tmp.name) / "built-install"
        lock_seen = Path(self.tmp.name) / "built-lock"
        env = self.bootstrap_env(
            {
                "INSTALL_LOG": str(install_log),
                "LOCK_SEEN": str(lock_seen),
                "LOCK_DIR": str(root / LOCK_NAME),
            },
            hide={"curl", "sha256sum", "shasum"},
        )

        proc = self.bootstrap(root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(binary.read_bytes(), before)
        self.assertEqual(install_log.read_text(), "from-build\n")
        self.assertEqual(lock_seen.read_text(), "held\n")
        self.assertEqual(leftovers(root), [])

    def test_release_targets_select_the_pinned_asset(self) -> None:
        stage = self.stage_download("targets", sums="")
        self.enable_curl()
        self.enable_hash("sha256sum")
        self.enable_uname()
        for (system, machine), asset in ASSETS.items():
            with self.subTest(system=system, machine=machine):
                stage.curl_log.unlink(missing_ok=True)
                stage.uname_log.unlink(missing_ok=True)
                env = self.stage_env(stage, {"WANT_S": system, "WANT_M": machine})
                proc = self.bootstrap(stage.root, env)
                self.assert_kept(stage, proc, "tmux-goto: checksum is missing")
                self.assertEqual(stage.uname_log.read_text().splitlines(), ["-s", "-m"])
                calls = command_log(stage.curl_log.read_text())
                sums_url, asset_url = self.release_urls(asset)
                self.assertEqual(len(calls), 2, calls)
                self.assert_download(calls[0], sums_url)
                self.assert_download(calls[1], asset_url)

    def test_origin_normalization_and_rejection(self) -> None:
        accepted = [
            "https://github.com/acme/widgets",
            "https://github.com/acme/widgets.git",
            "https://github.com/acme/widgets/",
            "https://github.com/acme/widgets.git/",
            "https://git::@github.com/acme/widgets",
            "https://git::@github.com/acme/widgets.git",
            "https://git::@github.com/acme/widgets/",
            "https://git::@github.com/acme/widgets.git/",
            "git@github.com:acme/widgets",
            "git@github.com:acme/widgets.git",
            "git@github.com:acme/widgets/",
            "https://user:token@github.com/acme/widgets",
        ]
        rejected = [
            "https://github.com/acme/widgets/extra",
            "https://github.com/acme/widgets?x=1",
            "https://github.com/acme/widgets#frag",
            "https://gitlab.com/acme/widgets",
            "http://github.com/acme/widgets",
            "https://github.com/acme",
            "git@gitlab.com:acme/widgets",
            "ssh://git@github.com/acme/widgets",
            "https://github.com/acme/widgets.git?x=1",
            "https://github.com.evil.com/acme/widgets",
            "https://github.com/acme/widgets//",
            "git@github.com:acme/widgets/extra",
            "https://github.com:443/acme/widgets",
            "https://GITHUB.com/acme/widgets",
            "https://github.com@evil.com/acme/widgets",
        ]
        stage = self.stage_download("origins", sums="")
        self.enable_curl()
        self.enable_uname()
        asset = ASSETS[("Darwin", "arm64")]
        for url in accepted:
            with self.subTest(origin=url):
                self.init_origin(stage.root, url)
                stage.curl_log.unlink(missing_ok=True)
                env = self.stage_env(stage, {"WANT_S": "Darwin", "WANT_M": "arm64"})
                proc = self.bootstrap(stage.root, env)
                self.assert_kept(stage, proc, "tmux-goto: checksum is missing")
                calls = command_log(stage.curl_log.read_text())
                sums_url, asset_url = self.release_urls(asset)
                self.assert_download(calls[0], sums_url)
                self.assert_download(calls[1], asset_url)
        for url in rejected:
            with self.subTest(origin=url):
                self.init_origin(stage.root, url)
                stage.curl_log.unlink(missing_ok=True)
                env = self.stage_env(stage, {"WANT_S": "Darwin", "WANT_M": "arm64"})
                proc = self.bootstrap(stage.root, env)
                self.assert_kept(stage, proc, "tmux-goto: unsupported plugin origin")
                self.assertFalse(stage.curl_log.exists())
        bare = self.root_for("no-origin")
        self.write_old_binary(bare).chmod(0o644)
        env = self.bootstrap_env({"WANT_S": "Darwin", "WANT_M": "arm64", "UNAME_LOG": str(stage.uname_log)})
        proc = self.bootstrap(bare, env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: cannot read the plugin origin")
        self.assertEqual((bare / "bin" / "tmux-goto").read_bytes(), OLD_BYTES)

    def test_insteadof_does_not_rewrite_the_stored_origin(self) -> None:
        stage = self.stage_download("insteadof", sums="")
        self.enable_curl()
        self.enable_uname()
        git = shutil.which("git") or "git"
        subprocess.run(
            [
                git, "-C", str(stage.root), "config", "--local",
                "url.ssh://git@github.com/.insteadOf", "https://github.com/",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        rewritten = subprocess.run(
            [git, "-C", str(stage.root), "remote", "get-url", "origin"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(rewritten.stdout.strip(), "ssh://git@github.com/acme/widgets.git")
        stored = subprocess.run(
            [git, "-C", str(stage.root), "config", "--get", "remote.origin.url"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(stored.stdout.strip(), "https://github.com/acme/widgets.git")

        asset = ASSETS[("Darwin", "arm64")]
        env = self.stage_env(stage, {"WANT_S": "Darwin", "WANT_M": "arm64"})
        proc = self.bootstrap(stage.root, env)
        self.assert_kept(stage, proc, "tmux-goto: checksum is missing")
        calls = command_log(stage.curl_log.read_text())
        sums_url, asset_url = self.release_urls(asset)
        self.assert_download(calls[0], sums_url)
        self.assert_download(calls[1], asset_url)

        self.init_origin(stage.root, "ssh://git@github.com/acme/widgets.git")
        stage.curl_log.unlink(missing_ok=True)
        proc = self.bootstrap(stage.root, env)
        self.assert_kept(stage, proc, "tmux-goto: unsupported plugin origin")
        self.assertFalse(stage.curl_log.exists())

    def test_unsupported_platform_is_not_downloaded(self) -> None:
        stage = self.stage_download("platform", origin=None)
        self.enable_curl()
        self.enable_uname()
        for system, machine in (("FreeBSD", "amd64"), ("Darwin", "i386"), ("Linux", "armv7l")):
            with self.subTest(system=system, machine=machine):
                stage.curl_log.unlink(missing_ok=True)
                stage.uname_log.unlink(missing_ok=True)
                env = self.stage_env(stage, {"WANT_S": system, "WANT_M": machine})
                proc = self.bootstrap(stage.root, env)
                self.assert_kept(stage, proc, "tmux-goto: unsupported platform")
                self.assertFalse(stage.curl_log.exists())
                self.assertEqual(stage.uname_log.read_text().splitlines(), ["-s", "-m"])

    def test_checksum_rejections(self) -> None:
        asset = ASSETS[("Darwin", "arm64")]
        good = "ab" * 32
        other = "cd" * 32
        cases = {
            "missing": (f"{other}  tmux-goto-other\n", "tmux-goto: checksum is missing"),
            "empty": ("", "tmux-goto: checksum is missing"),
            "duplicate": (f"{good}  {asset}\n{other}  {asset}\n", "tmux-goto: checksum is duplicated"),
            "one-space": (f"{good} {asset}\n", "tmux-goto: checksum is malformed"),
            "short-hash": (f"abcd  {asset}\n", "tmux-goto: checksum is malformed"),
            "mismatch": (f"{good}  {asset}\n", "tmux-goto: checksum does not match"),
        }
        for name, (body, message) in cases.items():
            with self.subTest(name=name):
                stage = self.stage_download(f"sum-{name}", asset=asset, sums=body)
                self.enable_curl()
                self.enable_hash("sha256sum")
                self.enable_uname()
                extra = {"WANT_S": "Darwin", "WANT_M": "arm64"}
                if name == "mismatch":
                    extra["HASH_VALUE"] = "ef" * 32
                proc = self.bootstrap(stage.root, self.stage_env(stage, extra))
                self.assert_kept(stage, proc, message)
                self.assertTrue(stage.curl_log.exists())

    def test_sha256sum_is_preferred_over_shasum(self) -> None:
        stage = self.stage_download("prefer-hash")
        self.enable_curl()
        self.enable_hash("sha256sum", "shasum")

        proc = self.bootstrap(stage.root, self.stage_env(stage))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(stage.install_log.read_text(), "downloaded\n")
        groups = command_log(stage.hash_log.read_text())
        self.assertEqual([Path(group[0]).name for group in groups], ["sha256sum"])
        self.assertEqual(groups[0][1:], ["--", groups[0][-1]])

    def test_shasum_is_used_when_sha256sum_is_absent(self) -> None:
        stage = self.stage_download("shasum-fallback")
        self.enable_curl()
        self.enable_hash("shasum")

        proc = self.bootstrap(
            stage.root,
            self.stage_env(stage, hide={"sha256sum"}),
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertEqual(stage.install_log.read_text(), "downloaded\n")
        groups = command_log(stage.hash_log.read_text())
        self.assertEqual(Path(groups[0][0]).name, "shasum")
        self.assertEqual(groups[0][1:], ["-a", "256", "--", groups[0][-1]])
        self.assertEqual(leftovers(stage.root), [])

    def test_missing_checksum_tool_does_not_download(self) -> None:
        stage = self.stage_download("no-hash-tool")
        self.enable_curl()

        proc = self.bootstrap(
            stage.root,
            self.stage_env(stage, hide={"sha256sum", "shasum"}),
        )

        self.assert_kept(stage, proc, "tmux-goto: checksum tool is not available")
        self.assertFalse(stage.curl_log.exists())

    def test_missing_asset_keeps_the_previous_binary(self) -> None:
        stage = self.stage_download("missing-asset")
        self.enable_curl()
        self.enable_hash("sha256sum")
        proc = self.bootstrap(stage.root, self.stage_env(stage, {"CURL_ASSET_EXIT": "1"}))
        self.assert_kept(stage, proc, "tmux-goto: download failed")
        calls = command_log(stage.curl_log.read_text())
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][14].endswith("/SHA256SUMS"))
        self.assertFalse(calls[1][14].endswith("/SHA256SUMS"))

    def test_bad_candidate_mode_keeps_the_previous_binary(self) -> None:
        stage = self.stage_download("bad-mode-download")
        self.enable_curl()
        self.enable_hash("sha256sum")
        write_exe(self.stub_dir() / "chmod", CHMOD_STUB)
        env = self.stage_env(stage, {"CHMOD_LOG": str(Path(self.tmp.name) / "chmod-log")})
        proc = self.bootstrap(stage.root, env)
        self.assert_kept(stage, proc, "tmux-goto: cannot set the candidate mode")
        self.assertTrue((Path(self.tmp.name) / "chmod-log").exists())

    def test_candidate_exec_and_version_failures_keep_the_previous_binary(self) -> None:
        bad = self.stage_download(
            "exec-download",
            payload_text="#!/no/such/tmux-goto-interpreter\n",
        )
        self.enable_curl()
        self.enable_hash("sha256sum")
        proc = self.bootstrap(bad.root, self.stage_env(bad))
        self.assert_kept(bad, proc, "tmux-goto: cannot execute the candidate")

        mismatch = self.stage_download(
            "version-download",
            payload_text="#!/bin/sh\nprintf '%s\\n' '9.9.9'\n",
        )
        proc = self.bootstrap(mismatch.root, self.stage_env(mismatch))
        self.assert_kept(mismatch, proc, "tmux-goto: candidate version does not match VERSION")

    def test_rename_failure_keeps_the_previous_binary(self) -> None:
        stage = self.stage_download("rename-download")
        self.enable_curl()
        self.enable_hash("sha256sum")
        write_exe(self.stub_dir() / "mv", MV_STUB)
        proc = self.bootstrap(stage.root, self.stage_env(stage))
        self.assert_kept(stage, proc, "tmux-goto: cannot place the binary")

    def test_followup_failure_exits_zero_without_a_second_line(self) -> None:
        payload = "#!/bin/sh\n"
        payload += 'if [ "$1" = "--version" ]; then printf \'%s\\n\' \'1.0.0\'; exit 0; fi\n'
        payload += 'if [ "$1" = "install" ]; then printf \'%s\\n\' \'tmux-goto: install failed\' >&2; exit 1; fi\n'
        payload += "exit 2\n"
        stage = self.stage_download("hook-fail-download", payload_text=payload)
        self.enable_curl()
        self.enable_hash("sha256sum")

        proc = self.bootstrap(stage.root, self.stage_env(stage))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: install failed")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertIsNone(lock_text(stage.root))
        self.assertEqual(leftovers(stage.root), [])

    def test_fast_path_followup_failure_does_not_download(self) -> None:
        root = self.root_for("fast-hook-fail")
        payload = "#!/bin/sh\n"
        payload += 'if [ "$1" = "--version" ]; then printf \'%s\\n\' \'1.0.0\'; exit 0; fi\n'
        payload += 'if [ "$1" = "install" ]; then printf \'%s\\n\' \'tmux-goto: install failed\' >&2; exit 1; fi\n'
        payload += "exit 2\n"
        binary = root / "bin" / "tmux-goto"
        write_exe(binary, payload)
        before = binary.read_bytes()
        self.enable_curl()
        curl_log = Path(self.tmp.name) / "fast-fail-curl"
        env = self.bootstrap_env({"CURL_LOG": str(curl_log), "CURL_PAYLOAD": str(binary), "SUMS_FILE": str(binary)})

        proc = self.bootstrap(root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: install failed")
        self.assertEqual(binary.read_bytes(), before)
        self.assertFalse(curl_log.exists())
        self.assertIsNone(lock_text(root))

    def test_final_binary_appears_only_after_verification(self) -> None:
        payload = "#!/bin/sh\n"
        payload += 'if [ "$1" = "--version" ]; then\n'
        payload += '  printf \'%s\\n\' started > "$VER_STARTED"\n'
        payload += '  while [ ! -f "$VER_GO" ]; do sleep 1; done\n'
        payload += "  printf '%s\\n' '1.0.0'\n"
        payload += "  exit 0\n"
        payload += "fi\n"
        payload += 'if [ "$1" = "install" ]; then\n'
        payload += '  if [ -d "$LOCK_DIR" ]; then printf \'%s\\n\' held > "$LOCK_SEEN"; fi\n'
        payload += '  printf \'%s\\n\' exposed >> "$INSTALL_LOG"\n'
        payload += "  exit 0\n"
        payload += "fi\n"
        payload += "exit 2\n"
        stage = self.stage_download("expose", payload_text=payload)
        self.enable_curl()
        self.enable_hash("sha256sum")
        started = Path(self.tmp.name) / "ver-started"
        go = Path(self.tmp.name) / "ver-go"
        env = self.stage_env(stage, {"VER_STARTED": str(started), "VER_GO": str(go)})
        proc = self.spawn_bootstrap(stage.root, env)
        self.wait_for(lambda: started.exists())

        self.assertEqual(stage.binary.read_bytes(), OLD_BYTES)
        matches = [
            path for path in (stage.root / "bin").iterdir()
            if path.name != "tmux-goto" and path.is_file() and path.read_bytes() == stage.payload.read_bytes()
        ]
        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0].name.startswith(".placing-"))
        self.assertEqual(stat.S_IMODE(matches[0].stat().st_mode), 0o755)
        self.assertTrue(stage.hash_log.exists())
        self.assertIn("sha256sum", stage.hash_log.read_text())
        self.assertFalse((stage.root / LOCK_NAME).exists())
        self.assertFalse(stage.install_log.exists())

        go.write_text("go\n")
        stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertEqual(stage.install_log.read_text(), "exposed\n")
        self.assertEqual(stage.lock_seen.read_text(), "held\n")
        self.assertEqual(leftovers(stage.root), [])

    def test_version_change_discards_the_candidate(self) -> None:
        stage = self.stage_download("drift-download")
        self.enable_curl()
        self.enable_hash("sha256sum")
        started = Path(self.tmp.name) / "drift-started"
        go = Path(self.tmp.name) / "drift-go"
        count = Path(self.tmp.name) / "drift-count"
        env = self.stage_env(stage, {
            "CURL_GO": str(go),
            "CURL_COUNT": str(count),
            "CURL_STARTED": str(started),
        })
        proc = self.spawn_bootstrap(stage.root, env)
        self.wait_for(lambda: started.exists())
        (stage.root / "VERSION").write_text("2.0.0\n")
        go.write_text("go\n")
        stdout, stderr = proc.communicate(timeout=20)

        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(stage.binary.read_bytes(), OLD_BYTES)
        self.assertFalse(stage.install_log.exists())
        self.assertEqual(leftovers(stage.root), [])

    def test_version_flip_before_recheck_does_not_download(self) -> None:
        root = self.root_for("flip")
        script = "#!/bin/sh\n"
        script += 'if [ "$1" = "--version" ]; then\n'
        script += '  if [ ! -f "$VERSION_FLIPPED" ]; then\n'
        script += '    printf \'%s\\n\' \'2.0.0\' > "$PLUGIN_ROOT/VERSION"\n'
        script += '    printf \'%s\\n\' flipped > "$VERSION_FLIPPED"\n'
        script += "  fi\n"
        script += "  printf '%s\\n' '1.0.0'\n"
        script += "  exit 0\n"
        script += "fi\n"
        script += 'if [ "$1" = "install" ]; then printf \'%s\\n\' ran >> "$INSTALL_LOG"; exit 0; fi\n'
        script += "exit 2\n"
        binary = root / "bin" / "tmux-goto"
        write_exe(binary, script)
        before = binary.read_bytes()
        self.enable_curl()
        parent = Path(self.tmp.name)
        curl_log = parent / "flip-curl"
        install_log = parent / "flip-install"
        env = self.bootstrap_env({
            "PLUGIN_ROOT": str(root),
            "VERSION_FLIPPED": str(parent / "flipped"),
            "INSTALL_LOG": str(install_log),
            "CURL_LOG": str(curl_log),
            "SUMS_FILE": str(parent / "unused-sums"),
            "CURL_PAYLOAD": str(binary),
        })

        proc = self.bootstrap(root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(binary.read_bytes(), before)
        self.assertFalse(curl_log.exists())
        self.assertFalse(install_log.exists())
        self.assertEqual((root / "VERSION").read_text(), "2.0.0\n")
        self.assertEqual(leftovers(root), [])

    def test_binary_mismatch_inside_the_lock_falls_through_to_download(self) -> None:
        script = "#!/bin/sh\n"
        script += 'if [ "$1" = "--version" ]; then\n'
        script += '  n=0\n'
        script += '  if [ -f "$VERSION_COUNT" ]; then n=$(cat "$VERSION_COUNT"); fi\n'
        script += "  n=$((n + 1))\n"
        script += '  printf \'%s\\n\' "$n" > "$VERSION_COUNT"\n'
        script += '  if [ "$n" -eq 1 ]; then printf \'%s\\n\' \'1.0.0\'; exit 0; fi\n'
        script += "  printf '%s\\n' '0.0.1'\n"
        script += "  exit 0\n"
        script += "fi\n"
        script += 'if [ "$1" = "install" ]; then printf \'%s\\n\' wrapper >> "$INSTALL_LOG"; exit 0; fi\n'
        script += "exit 2\n"
        stage = self.stage_download("fallthrough")
        write_exe(stage.binary, script)
        stage.binary.chmod(0o755)
        self.enable_curl()
        self.enable_hash("sha256sum")
        seen = Path(self.tmp.name) / "fall-lock-seen"
        env = self.stage_env(stage, {
            "VERSION_COUNT": str(Path(self.tmp.name) / "fall-count"),
            "CURL_LOCK_DIR": str(stage.root / LOCK_NAME),
            "CURL_LOCK_SEEN": str(seen),
        })

        proc = self.bootstrap(stage.root, env)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertEqual(stage.install_log.read_text(), "downloaded\n")
        self.assertFalse(seen.exists())
        self.assertTrue(stage.curl_log.exists())
        self.assertEqual(leftovers(stage.root), [])

    def test_older_download_does_not_replace_a_newer_local_place(self) -> None:
        stage = self.stage_download("older-place")
        self.enable_curl()
        self.enable_hash("sha256sum")
        parent = Path(self.tmp.name)
        started = parent / "older-place-started"
        go = parent / "older-place-go"
        env = self.stage_env(stage, {
            "CURL_GO": str(go),
            "CURL_COUNT": str(parent / "older-place-count"),
            "CURL_STARTED": str(started),
        })
        proc = self.spawn_bootstrap(stage.root, env)
        self.wait_for(lambda: started.exists())
        (stage.root / "VERSION").write_text("2.0.0\n")
        newer = stage.root / "bin" / ".placing-newer"
        write_exe(newer, version_script("2.0.0", "placed-newer"))
        newer_bytes = newer.read_bytes()
        placed = self.place(stage.root, "local", "2.0.0", newer)
        self.assertEqual(placed.returncode, 0, placed.stderr)
        go.write_text("go\n")
        stdout, stderr = proc.communicate(timeout=20)

        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(stage.binary.read_bytes(), newer_bytes)
        self.assertFalse(stage.install_log.exists())
        self.assertEqual(leftovers(stage.root), [])

    def test_older_download_does_not_replace_a_newer_local_build(self) -> None:
        stage = self.stage_download("older-build")
        self.enable_curl()
        self.enable_hash("sha256sum")
        parent = Path(self.tmp.name)
        started = parent / "older-build-started"
        go = parent / "older-build-go"
        env = self.stage_env(stage, {
            "CURL_GO": str(go),
            "CURL_COUNT": str(parent / "older-build-count"),
            "CURL_STARTED": str(started),
        })
        proc = self.spawn_bootstrap(stage.root, env)
        self.wait_for(lambda: started.exists())
        (stage.root / "VERSION").write_text("2.0.0\n")
        built_payload = parent / "older-built"
        write_exe(built_payload, version_script("2.0.0", "built-newer"))
        built_bytes = built_payload.read_bytes()
        self.install_cargo()
        built = self.build(stage.root, self.cargo_env(stage.root, PAYLOAD=str(built_payload)))
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(stage.binary.read_bytes(), built_bytes)
        go.write_text("go\n")
        stdout, stderr = proc.communicate(timeout=20)

        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: VERSION changed before the binary was placed")
        self.assertEqual(stage.binary.read_bytes(), built_bytes)
        self.assertFalse(stage.install_log.exists())
        self.assertEqual(leftovers(stage.root), [])

    def test_interrupt_reaps_curl_and_keeps_the_previous_binary(self) -> None:
        stage = self.stage_download("interrupt-download")
        self.enable_curl()
        parent = Path(self.tmp.name)
        started = parent / "int-started"
        child = parent / "int-child"
        curl_pid = parent / "int-curl-pid"
        sleeper = subprocess.Popen(["sleep", "300"])

        def stop_sleeper() -> None:
            if sleeper.poll() is None:
                sleeper.kill()
            sleeper.wait(timeout=5)

        self.addCleanup(stop_sleeper)
        lock = stage.root / LOCK_NAME
        lock.mkdir()
        (lock / "owner").write_text(f"{sleeper.pid}\nfake-start\n")
        token = (lock / "owner").read_text()
        env = self.stage_env(stage, {
            "CURL_GO": str(parent / "int-go"),
            "CURL_COUNT": str(parent / "int-count"),
            "CURL_STARTED": str(started),
            "CURL_CHILD_PID": str(child),
            "CURL_PID": str(curl_pid),
        })
        proc = self.spawn_bootstrap(stage.root, env)
        self.wait_for(lambda: child.exists())
        os.kill(proc.pid, 15)
        stdout, stderr = proc.communicate(timeout=10)

        self.assertEqual(proc.returncode, 0, stderr)
        self.assertEqual(stdout, "")
        self.assertEqual(self.one_line(stderr), "tmux-goto: download interrupted")
        self.assertEqual(stage.binary.read_bytes(), OLD_BYTES)
        self.assert_dead(int(curl_pid.read_text().strip()))
        self.assert_dead(int(child.read_text().strip()))
        self.assert_alive(sleeper.pid)
        self.assertEqual((lock / "owner").read_text(), token)
        self.assertFalse(stage.install_log.exists())
        self.assertEqual(leftovers(stage.root), [LOCK_NAME])

    def test_lock_timeout_keeps_the_previous_binary(self) -> None:
        root = self.root_for("boot-timeout")
        self.init_origin(root, "https://github.com/acme/widgets.git")
        owner, _hold = self.start_holder(root, "1.0.0", "0.9.0")
        token = lock_text(root)
        write_exe(root / "bin" / "tmux-goto", version_script("0.0.1", "not-pinned"))
        before = (root / "bin" / "tmux-goto").read_bytes()
        asset = host_asset()
        payload = Path(self.tmp.name) / "timeout-payload"
        write_exe(payload, versioned_tool("1.0.0", "should-not-install"))
        digest = hashlib.sha256(payload.read_bytes()).hexdigest()
        sums = Path(self.tmp.name) / "timeout-sums"
        sums.write_text(f"{digest}  {asset}\n")
        install_log = Path(self.tmp.name) / "timeout-install"
        self.enable_curl()
        self.enable_hash("sha256sum")
        env = self.bootstrap_env({
            "CURL_LOG": str(Path(self.tmp.name) / "timeout-curl"),
            "SUMS_FILE": str(sums),
            "CURL_PAYLOAD": str(payload),
            "HASH_LOG": str(Path(self.tmp.name) / "timeout-hash"),
            "HASH_VALUE": digest,
            "INSTALL_LOG": str(install_log),
            "LOCK_DIR": str(root / LOCK_NAME),
            "LOCK_SEEN": str(Path(self.tmp.name) / "timeout-lock"),
        })
        started = time.monotonic()
        proc = self.bootstrap(root, env, timeout=60)
        elapsed = time.monotonic() - started

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.one_line(proc.stderr), "tmux-goto: timed out waiting for the placement lock")
        self.assertEqual(proc.stdout, "")
        self.assertGreaterEqual(elapsed, 29)
        self.assertLess(elapsed, 45)
        self.assertEqual((root / "bin" / "tmux-goto").read_bytes(), before)
        self.assertFalse(install_log.exists())
        self.assertEqual(lock_text(root), token)
        self.assert_alive(owner.pid)
        self.assertEqual(leftovers(root), owner_held_files(owner.pid))

    def make_cert(self) -> tuple[Path, Path]:
        serial = len(list(Path(self.tmp.name).glob("key-*.pem")))
        key = Path(self.tmp.name) / f"key-{serial}.pem"
        cert = Path(self.tmp.name) / f"cert-{serial}.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key), "-out", str(cert),
                "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )
        return cert, key

    def start_https(self, mode: str, sums: bytes, payload: bytes) -> tuple[LocalHTTPS, Path]:
        cert, key = self.make_cert()
        server = LocalHTTPS(mode, sums, payload)
        server.start(cert, key)
        self.addCleanup(server.close)
        return server, cert

    def real_curl_env(self, stage: SimpleNamespace, server: LocalHTTPS, cert: Path, trust: bool) -> dict[str, str]:
        python = shutil.which("python3")
        if python is None:
            self.fail("python3 is required for the curl double")
        real = shutil.which("curl")
        if real is None:
            self.fail("curl is required")
        write_exe(self.stub_dir() / "curl", f"#!{python}\n" + CURL_DOUBLE)
        env = self.stage_env(stage, {
            "CURL_PORT": str(server.https_port),
            "CURL_PID_LOG": str(Path(self.tmp.name) / f"{stage.root.name}-curl-pids"),
            "REAL_CURL": real,
        })
        if trust:
            env["CURL_CA_BUNDLE"] = str(cert)
            env["SSL_CERT_FILE"] = str(cert)
        return env

    def test_real_curl_follows_https_redirect_and_rejects_http(self) -> None:
        stage = self.stage_download(
            "https-redirect",
            origin="https://git::@github.com/acme/widgets.git/",
        )
        server, cert = self.start_https("https_redirect", stage.sums.read_bytes(), stage.payload.read_bytes())
        proc = self.bootstrap(stage.root, self.real_curl_env(stage, server, cert, trust=True))

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")
        self.assertEqual(stage.binary.read_bytes(), stage.payload.read_bytes())
        self.assertEqual(stage.install_log.read_text(), "downloaded\n")
        self.assertEqual(stage.lock_seen.read_text(), "held\n")
        self.assertIn("/final-sums", server.paths)
        self.assertIn("/final-asset", server.paths)
        self.assertEqual(server.http_hits, 0)
        calls = command_log(stage.curl_log.read_text())
        sums_url, asset_url = self.release_urls(stage.asset)
        self.assert_download(calls[0], sums_url)
        self.assert_download(calls[1], asset_url)
        self.assertEqual(leftovers(stage.root), [])

        rejected = self.stage_download("http-redirect")
        http_server, http_cert = self.start_https(
            "http_redirect",
            rejected.sums.read_bytes(),
            rejected.payload.read_bytes(),
        )
        proc = self.bootstrap(rejected.root, self.real_curl_env(rejected, http_server, http_cert, trust=True))
        self.assert_kept(rejected, proc, "tmux-goto: download failed")
        self.assertEqual(http_server.http_hits, 0)
        self.assertTrue(rejected.curl_log.read_text().startswith("---\n--disable\n"))

    def test_real_curl_rejects_an_untrusted_certificate_and_http_errors(self) -> None:
        untrusted = self.stage_download("untrusted")
        server, cert = self.start_https("ok", untrusted.sums.read_bytes(), untrusted.payload.read_bytes())
        proc = self.bootstrap(untrusted.root, self.real_curl_env(untrusted, server, cert, trust=False))
        self.assert_kept(untrusted, proc, "tmux-goto: download failed")
        self.assertIn("https://github.com/", untrusted.curl_log.read_text())
        self.assertNotIn("--insecure", untrusted.curl_log.read_text())

        broken = self.stage_download("http-error")
        error_server, error_cert = self.start_https(
            "http_error",
            broken.sums.read_bytes(),
            broken.payload.read_bytes(),
        )
        proc = self.bootstrap(broken.root, self.real_curl_env(broken, error_server, error_cert, trust=True))
        self.assert_kept(broken, proc, "tmux-goto: download failed")
        self.assertFalse(broken.install_log.exists())

    def test_real_curl_shared_deadline_aborts_a_stalled_transfer(self) -> None:
        stage = self.stage_download("deadline")
        server, cert = self.start_https("stall", stage.sums.read_bytes(), stage.payload.read_bytes())
        env = self.real_curl_env(stage, server, cert, trust=True)
        started = time.monotonic()
        proc = self.bootstrap(stage.root, env, timeout=50)
        elapsed = time.monotonic() - started

        self.assert_kept(stage, proc, "tmux-goto: download failed")
        self.assertGreaterEqual(elapsed, 25)
        self.assertLess(elapsed, 42)
        calls = command_log(stage.curl_log.read_text())
        self.assertEqual(len(calls), 2, calls)
        first = int(calls[0][10])
        second = int(calls[1][10])
        self.assertGreaterEqual(first, 20)
        self.assertLess(second, first)
        self.assertLessEqual(second, 15)
        sums_url, asset_url = self.release_urls(stage.asset)
        self.assert_download(calls[0], sums_url)
        self.assert_download(calls[1], asset_url)
        pid_log = Path(env["CURL_PID_LOG"])
        for line in pid_log.read_text().splitlines():
            self.assert_dead(int(line))
        self.assertFalse(stage.install_log.exists())
