"""Data helpers for the PostHog API key card on the Credentials tab.

The key is stored in KeePass (entry ``POSTHOG_API_KEY_1``) and written to
``~/.claude/settings.json`` as ``POSTHOG_API_KEY`` for the posthog MCP server.
It is never returned to the caller.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.data import credentials_data as creds
from app.data._cache import _cache_clear_all

PH_KEEPASS_TITLE = "POSTHOG_API_KEY_1"
PH_KEEPASS_GROUP = "API Keys"
PH_ENV_VAR = "POSTHOG_API_KEY"
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"


def stored_label() -> str | None:
    """Label of the stored PostHog key, or None if no key is stored."""
    for entry in creds.search_entries():
        if entry["title"] == PH_KEEPASS_TITLE:
            return entry["username"]
    return None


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


def save_key(label: str, key: str) -> tuple[bool, tuple[str, str]]:
    """Store the key in KeePass and Claude settings.

    Returns (saved, (toast type, message)).
    """
    from scripts.keepass import store_credential

    with creds._WRITE_LOCK:
        saved = store_credential(PH_KEEPASS_TITLE, label, key, group=PH_KEEPASS_GROUP)
        _cache_clear_all()
    if not saved:
        return False, ("error", "Failed to save key to KeePass.")
    ok, err = _write_settings_env(PH_ENV_VAR, key)
    if not ok:
        return True, (
            "warning",
            f"Key saved to KeePass, but failed to update ~/.claude/settings.json: {err}",
        )
    return True, (
        "success",
        "Key saved to KeePass and written to ~/.claude/settings.json. The posthog "
        "MCP server will pick it up on the next Claude Code session.",
    )
