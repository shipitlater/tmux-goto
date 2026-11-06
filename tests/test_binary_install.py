"""Black-box tests for local build placement and the shared placer.

Failure injection uses a temporary checkout, a stub ``cargo`` on ``PATH``, and
stand-in binaries. These tests do not touch the repository's ``bin/tmux-goto``.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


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


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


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
    owner = root / LOCK_NAME / "owner"
    if not owner.exists():
        return None
    return owner.read_text()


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
        candidate: Path,
        env: dict[str, str] | None = None,
        timeout: float = 20,
        command: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        args = [
            "sh",
            str(root / "scripts" / "place-binary.sh"),
            mode,
            str(root),
            version,
            str(candidate),
        ]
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
        self.wait_for(lambda: (root / LOCK_NAME / "owner").exists())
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
        for name in ("README.md", "scripts/build-local.sh", "VERSION"):
            proc = subprocess.run(
                ["git", "check-ignore", "-q", "--", name],
                cwd=REPO,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0, name)
