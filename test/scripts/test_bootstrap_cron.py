"""bootstrap.sh starts the cron daemon that fires the heartbeat."""

from __future__ import annotations

import subprocess
from pathlib import Path

BOOTSTRAP = Path(__file__).resolve().parents[2] / "bootstrap.sh"


def _start_cron(tmp_path, *, installed=True, running=False, sudo_works=True):
    """Call start_cron twice with stub commands; return (stdout, sudo calls)."""
    text = BOOTSTRAP.read_text()
    start = text.index("CRON_WARNED=false")
    code = text[start : text.index("\n}\n", start) + 3]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo_calls"
    stubs = {
        "pgrep": f"exit {0 if running else 1}",
        "sudo": f'echo "$*" >> {calls}\nexit {0 if sudo_works else 1}',
        "date": "echo now",
    }
    if installed:
        stubs["cron"] = "exit 0"
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/bash\n{body}\n")
        stub.chmod(0o755)
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'set -euo pipefail\nDIM= NC=\nwarn() {{ echo "WARN $1"; }}\n'
            f"{code}\nstart_cron\nstart_cron\n",
        ],
        capture_output=True,
        text=True,
        env={"PATH": str(bin_dir)},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout, calls.read_text().splitlines() if calls.exists() else []


def test_cron_is_started_when_it_is_not_running(tmp_path):
    out, calls = _start_cron(tmp_path)
    assert calls == ["-n cron", "-n cron"]
    assert "Cron daemon started" in out


def test_running_cron_is_left_alone(tmp_path):
    out, calls = _start_cron(tmp_path, running=True)
    assert calls == []
    assert out == ""


def test_image_without_cron_is_not_an_error(tmp_path):
    out, calls = _start_cron(tmp_path, installed=False)
    assert calls == []
    assert out == ""


def test_failed_start_warns_once(tmp_path):
    out, calls = _start_cron(tmp_path, sudo_works=False)
    assert len(calls) == 2
    assert out.count("WARN") == 1
