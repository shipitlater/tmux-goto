"""Exercise the macOS 11 transfer without connecting to a real SSH host."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
ASSETS = (
    "tmux-goto-aarch64-apple-darwin",
    "tmux-goto-x86_64-apple-darwin",
    "tmux-goto-aarch64-unknown-linux-gnu",
    "tmux-goto-x86_64-unknown-linux-gnu",
)


class MacOSMinimumTransferTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plugin = self.root / "plugin with spaces"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.plugin / "scripts").mkdir(parents=True)
        (self.plugin / "dist").mkdir()
        self.report = self.root / "received"
        self.remote_dir = self.root / "remote-dir"
        self.ssh_log = self.root / "ssh.json"
        shutil.copy(REPO / "scripts/release-macos-11.sh", self.plugin / "scripts")
        (self.plugin / "VERSION").write_text("0.1.0\n")
        (self.plugin / "scripts/release-linux-minimum.sh").write_text(":\n")
        self.payloads = {name: b"binary\x00" + name.encode() + b"\n" for name in ASSETS}
        for name, data in self.payloads.items():
            (self.plugin / "dist" / name).write_bytes(data)
        (self.plugin / "dist/SHA256SUMS").write_text(
            "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in self.payloads.items())
        )
        # The receiver stands in for the real macOS 11 validation. The real
        # transfer, extraction, chmod, checksum checks, and cleanup still run.
        (self.plugin / "scripts/release-assets.sh").write_text(
            """#!/bin/sh
set -eu
test "$1" = macos-11
test -x dist/tmux-goto-aarch64-apple-darwin
test -x dist/tmux-goto-x86_64-apple-darwin
cat dist/tmux-goto-aarch64-apple-darwin dist/tmux-goto-x86_64-apple-darwin > "$TEST_REPORT"
printf '%s' "$PWD" > "$TEST_REMOTE_DIR"
if [ "${TEST_CORRUPT:-0}" = 1 ]; then
  printf corrupt >> dist/tmux-goto-x86_64-apple-darwin
fi
exit "${TEST_EXIT:-0}"
"""
        )
        ssh = self.bin / "ssh"
        ssh.write_text(
            """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
Path(os.environ["TEST_SSH_LOG"]).write_text(json.dumps(sys.argv[1:]))
os.execvp("sh", ["sh", "-c", sys.argv[-1]])
"""
        )
        ssh.chmod(0o755)

    def run_transfer(self, **extra: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "TEST_REPORT": str(self.report),
            "TEST_REMOTE_DIR": str(self.remote_dir),
            "TEST_SSH_LOG": str(self.ssh_log),
            **extra,
        }
        return subprocess.run(
            ["sh", str(self.plugin / "scripts/release-macos-11.sh"), "macos-11"],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_same_assets_are_executed_and_remote_files_are_cleaned_up(self) -> None:
        result = self.run_transfer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.report.read_bytes(), self.payloads[ASSETS[0]] + self.payloads[ASSETS[1]])
        self.assertFalse(Path(self.remote_dir.read_text()).exists())
        self.assertEqual(json.loads(self.ssh_log.read_text())[:-1], ["-o", "BatchMode=yes", "--", "macos-11"])

    def test_bad_checksum_stops_before_validation(self) -> None:
        (self.plugin / "dist" / ASSETS[0]).write_bytes(b"tampered")
        result = self.run_transfer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.report.exists())

    def test_validation_failure_is_propagated_and_cleaned_up(self) -> None:
        result = self.run_transfer(TEST_EXIT="17")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertFalse(Path(self.remote_dir.read_text()).exists())

    def test_changed_asset_after_validation_is_rejected(self) -> None:
        result = self.run_transfer(TEST_CORRUPT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.report.exists())

    def test_missing_asset_stops_before_ssh(self) -> None:
        (self.plugin / "dist" / ASSETS[0]).unlink()
        result = self.run_transfer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.ssh_log.exists())

    def test_minimum_os_guard_is_not_bypassed(self) -> None:
        shutil.copy(REPO / "scripts/release-assets.sh", self.plugin / "scripts/release-assets.sh")
        sw_vers = self.bin / "sw_vers"
        sw_vers.write_text("#!/bin/sh\nprintf '%s\\n' 12.0\n")
        sw_vers.chmod(0o755)
        result = self.run_transfer()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not macOS 11", result.stderr)


if __name__ == "__main__":
    unittest.main()
