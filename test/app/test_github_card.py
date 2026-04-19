"""Tests for the GitHub CLI card on the Credentials tab."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


@pytest.fixture
def kdbx(monkeypatch, tmp_path):
    """Empty KeePass database, with settings.json redirected to tmp_path."""
    import scripts.keepass as keepass

    from app.data import _cache, credentials_data
    from app.data import github_data as data

    db = tmp_path / "keepass" / "credentials.kdbx"
    for mod in (keepass, credentials_data):
        monkeypatch.setattr(mod, "KEEPASS_DIR", db.parent)
        monkeypatch.setattr(mod, "DB_PATH", db)
    monkeypatch.setattr(data, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    _cache._cache_clear_all()
    assert credentials_data.init_db()[0] == "ok"
    yield data
    _cache._cache_clear_all()


@pytest.fixture
def gh(monkeypatch, kdbx):
    """Fake ``gh`` binary; ``calls`` records (args, stdin)."""
    fake = SimpleNamespace(calls=[], returncode=0, stdout="", stderr="")

    def run(args, input=None, **kw):
        fake.calls.append((args, input))
        return fake

    monkeypatch.setattr(kdbx.subprocess, "run", run)
    return fake


def _save(client, username="octo", token="ghp_secret"):
    return client.post(
        "/app/credentials/gh-save", data={"username": username, "token": token}
    )


def test_save_stores_token_and_logs_in(client, kdbx, gh):
    r = _save(client)
    assert r.headers["hx-retarget"] == "#tab-body"
    assert "gh CLI authenticated" in r.text
    assert "ghp_secret" not in r.text
    assert "tab-error" not in r.text
    assert gh.calls == [(["gh", "auth", "login", "--with-token"], "ghp_secret")]
    assert kdbx.stored_username() == "octo"


def test_save_requires_both_fields(client, kdbx, gh):
    assert "Username and PAT are required" in _save(client, token=" ").text
    assert kdbx.stored_username() is None
    assert gh.calls == []


def test_login_failure_keeps_token(client, kdbx, gh):
    gh.returncode, gh.stderr = 1, "bad token"
    assert "gh login failed: bad token" in _save(client).text
    assert kdbx.stored_username() == "octo"


def test_missing_gh_binary(client, kdbx, monkeypatch):
    def run(*a, **kw):
        raise FileNotFoundError

    monkeypatch.setattr(kdbx.subprocess, "run", run)
    assert "gh is not installed" in _save(client).text
    assert "gh is not installed" in client.post("/app/credentials/gh-test").text


def test_test_button_escapes_output(client, kdbx, gh):
    gh.stdout = "Logged in <b>"
    r = client.post("/app/credentials/gh-test")
    assert "Logged in &lt;b&gt;" in r.text


def test_replace_form(client, kdbx, gh):
    _save(client)
    assert "New Personal Access Token" in client.post("/app/credentials/gh-show").text
    assert "New Personal Access Token" not in _save(client, "hubot", "t2").text
    assert kdbx.stored_username() == "hubot"


def test_save_updates_claude_settings(client, kdbx, gh):
    path = kdbx.CLAUDE_SETTINGS_PATH
    path.write_text(json.dumps({"model": "x", "env": {"A": "1"}}))
    _save(client)
    assert json.loads(path.read_text()) == {
        "model": "x",
        "env": {"A": "1", "GITHUB_TOKEN": "ghp_secret"},
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_invalid_claude_settings_left_untouched(client, kdbx, gh):
    path = kdbx.CLAUDE_SETTINGS_PATH
    path.write_text("{broken")
    assert "failed to update ~/.claude/settings.json" in _save(client).text
    assert path.read_text() == "{broken"
