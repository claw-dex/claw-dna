"""Tests for full_restore.sh: restoring a backup must not drop the portal login."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

RESTORE = Path(__file__).resolve().parents[2] / "scripts" / "full_restore.sh"


def _phase_4_5(tmp_path, *, keep_ok=True, build_ok=True, backup_config=True) -> str:
    text = RESTORE.read_text()
    start = text.index("# ── Phase 4.5")
    section = text[start : text.index("# ── Phase 5:", start)]
    old = tmp_path / "old.kdbx"
    old.write_text("x")
    if backup_config:
        (tmp_path / "caddy_config.json").write_text("{}")
    script = f"""set -euo pipefail
RESTORE_DIR='{tmp_path}'
OLD_KEEPASS_DB='{old}'
cd() {{ :; }}
uv() {{
  echo "UV $*" >&2
  case "$*" in
    *--keep-login-from*) {"true" if keep_ok else "false"} ;;
    *) {"echo BUILT" if build_ok else "false"} ;;
  esac
}}
curl() {{ echo "LOAD $(cat)"; }}
{section}
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


@pytest.mark.parametrize("backup_config", [True, False])
def test_login_is_kept_before_the_config_is_built(tmp_path, backup_config):
    out = _phase_4_5(tmp_path, backup_config=backup_config)
    assert out.index("--keep-login-from") < out.index("--build-config")
    source = f"{tmp_path}/caddy_config.json" if backup_config else "/agent/Caddyfile"
    assert f"--build-config {source}" in out
    assert "LOAD BUILT" in out
    assert not (tmp_path / "old.kdbx").exists()


@pytest.mark.parametrize("broken", [{"keep_ok": False}, {"build_ok": False}])
def test_no_config_is_loaded_without_the_login(tmp_path, broken):
    out = _phase_4_5(tmp_path, **broken)
    assert "LOAD" not in out and "NOT restored" in out
    # Kept for the --tail-only run after the problem is fixed.
    assert (tmp_path / "old.kdbx").exists() == ("keep_ok" in broken)


@pytest.mark.parametrize(
    "status,ok", [("200", True), ("401", True), ("503", False), ("000", False)]
)
def test_gateway_probe_accepts_the_login_page(status, ok):
    text = RESTORE.read_text()
    start = text.index("  GATEWAY_STATUS=")
    probe = text[start : text.index("  esac\n", start) + len("  esac\n")]
    fail = "return 7" if status == "000" else "true"
    script = f"set -euo pipefail\ncurl() {{ echo {status}; {fail}; }}\n{probe}"
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0
    assert ("Gateway OK" in result.stdout) == ok
