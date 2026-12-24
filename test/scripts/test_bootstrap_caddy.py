"""Tests for how bootstrap.sh starts Caddy: with auth, or locked — never open."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

BOOTSTRAP = Path(__file__).resolve().parents[2] / "bootstrap.sh"


def _run(tmp_path, commands: str, *, keepass: bool) -> str:
    """Run *commands* with bootstrap.sh's service functions and fake binaries.

    Each fake `caddy` call prints ``CADDY <args> stdin=<stdin>``. `uv` prints
    the file ``built`` or fails if it does not exist.
    """
    text = BOOTSTRAP.read_text()
    start = text.index("# ── Service management functions")
    functions = text[start : text.index("trap cleanup SIGTERM")]
    db = tmp_path / "db"
    if keepass:
        db.write_text("x")
    script = f"""set -euo pipefail
DIM= NC= YELLOW=
warn() {{ echo "WARN $1"; }}
success() {{ echo "OK $1"; }}
cd() {{ :; }}
date() {{ :; }}
timeout() {{ shift 3; "$@"; }}
uv() {{ cat '{tmp_path}/built' 2>/dev/null; }}
caddy() {{ echo "CADDY $* stdin=$(cat)"; }}
{functions}
KEEPASS_DB='{db}'
{commands}
wait
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize(
    "start, caddyfile",
    [("start_caddy", "Caddyfile"), ("start_caddy_setup", "Caddyfile.setup")],
)
def test_without_keepass_uses_plain_caddyfile(tmp_path, start, caddyfile):
    out = _run(tmp_path, start, keepass=False)
    assert f"CADDY run --config /agent/{caddyfile} --adapter caddyfile" in out


@pytest.mark.parametrize("start", ["start_caddy", "start_caddy_setup"])
def test_with_keepass_starts_from_built_config(tmp_path, start):
    (tmp_path / "built").write_text('{"auth": 1}')
    out = _run(tmp_path, start, keepass=True)
    assert 'CADDY run --config - stdin={"auth": 1}' in out
    assert out.count("CADDY") == 1


@pytest.mark.parametrize(
    "command, verb",
    [
        ("start_caddy", "run"),
        ("start_caddy_setup", "run"),
        ("reload_caddy_production", "reload"),
    ],
)
@pytest.mark.parametrize("built", [None, ""])
def test_build_failure_locks_the_portal(tmp_path, command, verb, built):
    if built is not None:
        (tmp_path / "built").write_text(built)
    out = _run(tmp_path, command, keepass=True)
    assert f"CADDY {verb} --config /agent/Caddyfile.locked" in out
    assert out.count("CADDY") == 1
    assert "WARN Could not load the portal login" in out


def test_unlock_waits_until_login_is_readable(tmp_path):
    commands = f"""start_caddy
wait
try_unlock_caddy
echo "still locked=$CADDY_LOCKED"
echo '{{"auth": 1}}' > '{tmp_path}/built'
try_unlock_caddy
echo "now locked=$CADDY_LOCKED"
"""
    lines = _run(tmp_path, commands, keepass=True).splitlines()
    assert lines[-4:] == [
        "still locked=true",
        "OK Portal login loaded — unlocking the portal",
        'CADDY reload --config - stdin={"auth": 1}',
        "now locked=false",
    ]
