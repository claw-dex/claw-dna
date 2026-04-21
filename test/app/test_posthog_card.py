"""Tests for the PostHog API key card on the Credentials tab."""

from __future__ import annotations

import json

import pytest


@pytest.fixture
def kdbx(monkeypatch, tmp_path):
    """Empty KeePass database, with settings.json redirected to tmp_path."""
    import scripts.keepass as keepass

    from app.data import _cache, credentials_data
    from app.data import posthog_data as data

    db = tmp_path / "keepass" / "credentials.kdbx"
    for mod in (keepass, credentials_data):
        monkeypatch.setattr(mod, "KEEPASS_DIR", db.parent)
        monkeypatch.setattr(mod, "DB_PATH", db)
    monkeypatch.setattr(data, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    _cache._cache_clear_all()
    assert credentials_data.init_db()[0] == "ok"
    yield data
    _cache._cache_clear_all()


def _save(client, label="acme", key="phx_secret"):
    return client.post(
        "/app/credentials/posthog-save", data={"label": label, "key": key}
    )


def test_save_stores_key(client, kdbx):
    r = _save(client)
    assert r.headers["hx-retarget"] == "#tab-body"
    assert "Key saved to KeePass and written" in r.text
    assert "phx_secret" not in r.text
    assert "tab-error" not in r.text
    assert kdbx.stored_label() == "acme"


def test_save_requires_both_fields(client, kdbx):
    assert "Label and API key are required" in _save(client, key=" ").text
    assert kdbx.stored_label() is None


def test_replace_form(client, kdbx):
    _save(client)
    assert "New API key" in client.post("/app/credentials/posthog-show").text
    assert "New API key" not in _save(client, "other", "k2").text
    assert kdbx.stored_label() == "other"


def test_save_updates_claude_settings(client, kdbx):
    path = kdbx.CLAUDE_SETTINGS_PATH
    path.write_text(json.dumps({"model": "x", "env": {"A": "1"}}))
    _save(client)
    assert json.loads(path.read_text()) == {
        "model": "x",
        "env": {"A": "1", "POSTHOG_API_KEY": "phx_secret"},
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_invalid_claude_settings_left_untouched(client, kdbx):
    path = kdbx.CLAUDE_SETTINGS_PATH
    path.write_text("{broken")
    assert "failed to update ~/.claude/settings.json" in _save(client).text
    assert path.read_text() == "{broken"
