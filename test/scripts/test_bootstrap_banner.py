"""The startup banner frame must fit any DNA name and version."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

BOOTSTRAP = Path(__file__).resolve().parents[2] / "bootstrap.sh"


@pytest.mark.parametrize("locale", ["C", "en_US.UTF-8"])
@pytest.mark.parametrize(
    "label", [None, "x", "a/b - v1/codasst - 1.0.0", "n" * 47, "n" * 48, "n" * 90]
)
def test_banner_frame_is_aligned(label, locale):
    text = BOOTSTRAP.read_text()
    start = text.index("DNA_LABEL=")
    code = text[start : text.index("\n}\n", start) + 3]
    override = f"DNA_LABEL='{label}'" if label else ""
    result = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\nCYAN= NC=\n{code}\n{override}\nbanner"],
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": locale},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    rows = result.stdout.decode().strip("\n").splitlines()
    assert len(rows) == 12
    assert len({len(row) for row in rows}) == 1
    assert (label or "claw-dex/claw-dna") in rows[9]
