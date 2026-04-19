"""Data helpers for the GitHub CLI card on the Credentials tab.

The token is stored in KeePass (entry ``GITHUB_TOKEN_1``) and used to log in the
``gh`` CLI. It is also written to ``~/.claude/settings.json`` as ``GITHUB_TOKEN``
for the GitHub MCP server. It is never returned to the caller.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from app.data import credentials_data as creds
from app.data._cache import _cache_clear_all

GH_KEEPASS_TITLE = "GITHUB_TOKEN_1"
GH_KEEPASS_GROUP = "API Keys"
GH_ENV_VAR = "GITHUB_TOKEN"
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


def stored_username() -> str | None:
    """Username of the stored GitHub token, or None if no token is stored."""
    for entry in creds.search_entries():
        if entry["title"] == GH_KEEPASS_TITLE:
            return entry["username"]
    return None


def auth_status() -> tuple[bool, str]:
    """Run ``gh auth status``. Returns (ok, output)."""
    try:
        res = subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True, timeout=10
        )
    except FileNotFoundError:
        return False, "gh is not installed or not in PATH."
    except subprocess.TimeoutExpired:
        return False, "gh auth status timed out."
    except Exception as exc:
        return False, f"Error: {exc}"
    output = (res.stdout or res.stderr).strip()
    if res.returncode == 0:
        return True, output
    return False, output or "gh auth status returned a non-zero exit code."


def _login(token: str) -> tuple[str, str]:
    """Log in the gh CLI. Returns (toast type, message)."""
    try:
        res = subprocess.run(
            ["gh", "auth", "login", "--with-token"],
            input=token,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except FileNotFoundError:
        return (
            "warning",
            "Token saved to KeePass, but gh is not installed or not in PATH.",
        )
    except Exception as exc:
        return "error", f"Token saved but gh login error: {exc}"
    if res.returncode == 0:
        return "success", "Token saved and gh CLI authenticated."
    return "error", f"Token saved but gh login failed: {res.stderr.strip()}"


def _write_settings_env(name: str, value: str) -> tuple[bool, str]:
    """Set ``env[name]`` in ~/.claude/settings.json, keeping all other keys.

    Returns (ok, error). A file that is not valid JSON is left untouched.
    """
    tmp_path = CLAUDE_SETTINGS_PATH.with_suffix(".json.tmp")
    try:
        CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if CLAUDE_SETTINGS_PATH.exists():
            raw = CLAUDE_SETTINGS_PATH.read_text()
            data = json.loads(raw) if raw.strip() else {}
        data.setdefault("env", {})[name] = value
        # The file holds a secret: readable by the owner only.
        tmp_path.unlink(missing_ok=True)
        tmp_path.touch(mode=0o600)
        tmp_path.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_path, CLAUDE_SETTINGS_PATH)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def save_token(username: str, token: str) -> tuple[bool, list[tuple[str, str]]]:
    """Store the token in KeePass and Claude settings, then log in the gh CLI.

    Returns (saved, [(toast type, message), ...]).
    """
    from scripts.keepass import store_credential

    with creds._WRITE_LOCK:
        saved = store_credential(
            GH_KEEPASS_TITLE, username, token, group=GH_KEEPASS_GROUP
        )
        _cache_clear_all()
    if not saved:
        return False, [("error", "Failed to save token to KeePass.")]
    messages = []
    ok, err = _write_settings_env(GH_ENV_VAR, token)
    if not ok:
        messages.append(
            (
                "warning",
                f"Token saved, but failed to update ~/.claude/settings.json: {err}",
            )
        )
    messages.append(_login(token))
    return True, messages
