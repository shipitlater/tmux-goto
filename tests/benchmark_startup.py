"""Measure existing isolated picker and fake-player paths; no timing assertions."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import select
import statistics
import subprocess
import sys
import time

from test_install import ROOT, ServerCase, copy_plugin


def readable(fd, marker, timeout=10):
    deadline = time.monotonic() + timeout
    output = bytearray()
    while time.monotonic() < deadline:
        if select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            output.extend(os.read(fd, 65536))
            if marker in output:
                return
    raise RuntimeError(f"output deadline: {bytes(output)!r}")


def measure():
    case = ServerCase()
    case.setUp()
    try:
        plugin = Path(case.tmp.name) / "plugin"
        copy_plugin(plugin)
        python_entry = plugin / "tmux-goto.py"
        python_entry.write_text(python_entry.read_text().replace(
            "from tmux_goto.cli import main",
            "from pathlib import Path\nfrom tmux_goto import sound\nsound.platform.system = lambda: 'Linux'\nsound._LOCK_DIRECTORY = Path(os.environ['TMUX_GOTO_AUDIO_LOCK_DIRECTORY'])\nfrom tmux_goto.cli import main",
        ))
        case._attach(120, 40)
        player_bin = Path(case.tmp.name) / "players"
        player_bin.mkdir()
        fifo = Path(case.tmp.name) / "player-ready"
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            player = player_bin / "pw-play"
            player.write_text('#!/bin/sh\nprintf x > "$PLAYER_READY"\n')
            player.chmod(0o755)
            env = case.env.copy()
            env.update(PATH=str(player_bin) + os.pathsep + env["PATH"],
                       PLAYER_READY=str(fifo), TMUX_GOTO_SOUND_SYSTEM="Linux",
                       TMUX_GOTO_AUDIO_LOCK_DIRECTORY=str(Path(case.tmp.name) / "locks"))
            for key in ("PATH", "PLAYER_READY", "TMUX_GOTO_SOUND_SYSTEM", "TMUX_GOTO_AUDIO_LOCK_DIRECTORY"):
                case.tmux("set-environment", "-g", key, env[key])
            pid = case._format("alpha:0", "#{pid}")
            output = {}
            commands = {
                "python": [sys.executable, "-B", str(python_entry)],
                "rust": [str(plugin / "bin" / "tmux-goto")],
            }
            for name, argv in commands.items():
                subprocess.run([*argv, "install"], env=env, check=True, capture_output=True)
                picker = []
                sound = []
                for sample in range(21):
                    case._drain()
                    started = time.perf_counter_ns()
                    os.write(case.master, b"\x02\t")
                    readable(case.master, b"j/k: row")
                    frame_ms = (time.perf_counter_ns() - started) / 1_000_000
                    modal = case._wait_modal()
                    case.tmux("send-keys", "-t", modal, "q")
                    case._wait_until(lambda: modal not in case._pane_ids())
                    case.tmux("set-option", "-g", "@goto-bell-sound", "on")
                    started = time.perf_counter_ns()
                    worker = subprocess.Popen(
                        [*argv, "sound", "--socket", case.sock, "--server-pid", pid],
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    )
                    try:
                        readable(reader, b"x")
                        sound_ms = (time.perf_counter_ns() - started) / 1_000_000
                        stdout, stderr = worker.communicate(timeout=5)
                        if worker.returncode or stdout or stderr:
                            raise RuntimeError((worker.returncode, stdout, stderr))
                    finally:
                        if worker.poll() is None:
                            worker.kill()
                        worker.communicate()
                    case.tmux("set-option", "-g", "@goto-bell-sound", "off")
                    if sample:
                        picker.append(frame_ms)
                        sound.append(sound_ms)
                output[name] = {
                    "picker_ms": picker, "sound_ms": sound,
                    "picker_median_ms": statistics.median(picker),
                    "sound_median_ms": statistics.median(sound),
                }
            return {"os": platform.platform(), "architecture": platform.machine(),
                    "python": platform.python_version(),
                    "version": (ROOT / "VERSION").read_text().strip(),
                    "tmux": subprocess.check_output(["tmux", "-V"], text=True).strip(),
                    "samples": 20, "warmups_per_runtime": 1,
                    "terminal": "xterm-256color 120x40; focus-events default; plugin audio off for picker",
                    "audio": "fake pw-play; macOS uses the existing Linux dispatch override in both runtimes",
                    "results": output}
        finally:
            os.close(reader)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = measure()
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({name: {key: value for key, value in values.items() if "median" in key}
                      for name, values in result["results"].items()}, indent=2))
