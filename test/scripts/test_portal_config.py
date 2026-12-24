"""Tests for scripts/portal_config.py."""

from __future__ import annotations

import argparse
import json
import sys

import pytest

import portal_config as pc


@pytest.fixture
def redirect_paths(monkeypatch, tmp_path):
    cfg = tmp_path / "portal_config.json"
    monkeypatch.setattr(pc, "MEMORY", tmp_path)
    monkeypatch.setattr(pc, "CONFIG_PATH", cfg)
    return cfg


# ─── Helpers ────────────────────────────────────────────────────────────────


def test_read_json_safe_missing(tmp_path):
    p = tmp_path / "nope.json"
    assert pc._read_json_safe(p, {"a": 1}) == {"a": 1}


def test_read_json_safe_corrupt(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("not json")
    assert pc._read_json_safe(p, {"d": 1}) == {"d": 1}


def test_read_json_safe_ok(tmp_path):
    p = tmp_path / "ok.json"
    p.write_text(json.dumps({"k": "v"}))
    assert pc._read_json_safe(p, {}) == {"k": "v"}


def test_write_json_atomic_creates(tmp_path):
    p = tmp_path / "sub" / "f.json"
    pc._write_json_atomic(p, {"a": 1})
    assert json.loads(p.read_text()) == {"a": 1}


def test_save_portal_config_preserves(redirect_paths):
    pc._save_portal_config("a", "1")
    pc._save_portal_config("b", "2")
    data = json.loads(redirect_paths.read_text())
    assert data == {"a": "1", "b": "2"}


def test_detect_legacy_mode(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["portal-hostname.py"])
    assert pc._detect_legacy_mode() == "hostname"
    monkeypatch.setattr(sys, "argv", ["portal-auth.py"])
    assert pc._detect_legacy_mode() == "auth"
    monkeypatch.setattr(sys, "argv", ["portal_config.py"])
    assert pc._detect_legacy_mode() is None


# ─── Hostname ───────────────────────────────────────────────────────────────


def test_set_hostname_invalid_url(redirect_paths, capsys):
    with pytest.raises(SystemExit):
        pc._set_hostname("not-a-url")


def test_set_hostname_with_whitespace(redirect_paths, capsys):
    with pytest.raises(SystemExit):
        pc._set_hostname("https://exam ple.com")


def test_set_hostname_strips_trailing_slash(redirect_paths, capsys):
    pc._set_hostname("https://example.com/")
    data = json.loads(redirect_paths.read_text())
    assert data["public_url"] == "https://example.com"


def test_show_hostname_unset(redirect_paths, capsys):
    pc._show_hostname()
    out = capsys.readouterr().out
    assert "not configured" in out


def test_show_hostname_set(redirect_paths, capsys):
    pc._save_portal_config("public_url", "https://x")
    pc._show_hostname()
    assert "https://x" in capsys.readouterr().out


def test_clear_hostname_no_file(redirect_paths, capsys):
    pc._clear_hostname()
    assert "Nothing to clear" in capsys.readouterr().out


def test_clear_hostname_removes_key(redirect_paths, capsys):
    pc._save_portal_config("public_url", "https://x")
    pc._save_portal_config("timezone", "UTC")
    pc._clear_hostname()
    data = json.loads(redirect_paths.read_text())
    assert "public_url" not in data
    assert data["timezone"] == "UTC"


def test_cmd_hostname_dispatch_show(redirect_paths, capsys):
    pc.cmd_hostname(argparse.Namespace(set=None, show=True, clear=False))
    assert "not configured" in capsys.readouterr().out


def test_cmd_hostname_dispatch_set(redirect_paths, capsys):
    pc.cmd_hostname(
        argparse.Namespace(set="https://example.com", show=False, clear=False)
    )
    assert "Public hostname set" in capsys.readouterr().out


# ─── Timezone ───────────────────────────────────────────────────────────────


def test_set_timezone_invalid(redirect_paths, capsys):
    with pytest.raises(SystemExit):
        pc._set_timezone("Mars/Phobos")


def test_set_timezone_valid(redirect_paths, capsys):
    pc._set_timezone("America/New_York")
    data = json.loads(redirect_paths.read_text())
    assert data["timezone"] == "America/New_York"


def test_show_timezone_set(redirect_paths, capsys):
    pc._save_portal_config("timezone", "UTC")
    pc._show_timezone()
    assert "UTC" in capsys.readouterr().out


def test_show_timezone_unset(redirect_paths, capsys):
    pc._show_timezone()
    assert "not configured" in capsys.readouterr().out


def test_clear_timezone_removes_key(redirect_paths, capsys):
    pc._save_portal_config("timezone", "UTC")
    pc._save_portal_config("public_url", "https://x")
    pc._clear_timezone()
    data = json.loads(redirect_paths.read_text())
    assert "timezone" not in data
    assert data["public_url"] == "https://x"


# ─── Auth helpers ───────────────────────────────────────────────────────────


def test_build_auth_route_shape():
    route = pc._build_auth_route("user", "$2b$hash")
    assert route["@id"] == "portal_auth"
    accounts = route["handle"][0]["providers"]["http_basic"]["accounts"]
    assert accounts[0]["username"] == "user"
    assert accounts[0]["password"] == "$2b$hash"
    # Everything else needs the portal login.
    assert route["match"] == [{"not": [{"path": ["/webhook/*", "/external-agent/*"]}]}]


def test_caddy_api_url_error(monkeypatch):
    import urllib.error

    def fail(req, *a, **k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(pc.urllib.request, "urlopen", fail)
    status, body = pc._caddy_api("GET", "/x")
    assert status == 0
    assert "refused" in body


def test_caddy_api_http_error(monkeypatch):
    import urllib.error
    import io

    def fail(req, *a, **k):
        raise urllib.error.HTTPError("u", 500, "boom", {}, io.BytesIO(b"server failed"))

    monkeypatch.setattr(pc.urllib.request, "urlopen", fail)
    status, body = pc._caddy_api("GET", "/x")
    assert status == 500
    assert "server failed" in body


def test_get_server_name_finds(monkeypatch):
    payload = json.dumps({"srv1": {"listen": [":8080"]}, "srv2": {"listen": [":443"]}})
    monkeypatch.setattr(pc, "_caddy_api", lambda m, p: (200, payload))
    assert pc._get_server_name() == "srv1"


def test_get_server_name_none(monkeypatch):
    monkeypatch.setattr(pc, "_caddy_api", lambda m, p: (404, ""))
    assert pc._get_server_name() is None


def test_auth_exists_true(monkeypatch):
    monkeypatch.setattr(pc, "_caddy_api", lambda m, p: (200, ""))
    assert pc._auth_exists() is True


def test_auth_exists_false(monkeypatch):
    monkeypatch.setattr(pc, "_caddy_api", lambda m, p: (404, ""))
    assert pc._auth_exists() is False


def test_enable_auth_bad_format(redirect_paths, capsys):
    with pytest.raises(SystemExit):
        pc._enable_auth("nocolon")


def test_enable_auth_blank_parts(redirect_paths, capsys):
    with pytest.raises(SystemExit):
        pc._enable_auth(":pw")
    with pytest.raises(SystemExit):
        pc._enable_auth("user:")


def test_enable_auth_already_enabled(redirect_paths, monkeypatch, capsys):
    monkeypatch.setattr(pc, "_auth_exists", lambda: True)
    with pytest.raises(SystemExit) as exc:
        pc._enable_auth("u:p")
    assert exc.value.code == 0


def test_disable_auth_not_enabled(monkeypatch, capsys):
    monkeypatch.setattr(pc, "_auth_exists", lambda: False)
    pc._disable_auth()
    assert "not enabled" in capsys.readouterr().out


def test_disable_auth_success(monkeypatch, capsys):
    monkeypatch.setattr(pc, "_auth_exists", lambda: True)
    monkeypatch.setattr(pc, "_caddy_api", lambda m, p: (200, ""))
    monkeypatch.setattr(pc, "_delete_from_keepass", lambda: None)
    pc._disable_auth()
    assert "Auth disabled" in capsys.readouterr().out


def test_show_creds_none(monkeypatch, capsys):
    monkeypatch.setattr(pc, "_load_from_keepass", lambda: None)
    pc._show_creds()
    assert "No credentials" in capsys.readouterr().out


def test_show_creds_set(monkeypatch, capsys):
    monkeypatch.setattr(
        pc,
        "_load_from_keepass",
        lambda: {"username": "u", "password": "p", "password_hash": "h"},
    )
    pc._show_creds()
    out = capsys.readouterr().out
    assert "Username: u" in out


def test_rollback_not_enabled(monkeypatch, capsys):
    monkeypatch.setattr(pc, "_auth_exists", lambda: False)
    pc._rollback_auth()
    assert "nothing to rollback" in capsys.readouterr().out


# ─── --build-config (auth included before Caddy starts) ─────────────────────

_HASH = "$2a$14$" + "a" * 53


@pytest.fixture
def saved_auth(monkeypatch, tmp_path):
    """KeePass and `caddy adapt` stand-ins; returns the mutable saved login."""
    db = tmp_path / "c.kdbx"
    db.write_text("x")
    creds = {"username": "u", "password": "p", "password_hash": _HASH}
    adapted = {
        "apps": {
            "http": {
                "servers": {"srv0": {"listen": [":8080"], "routes": [{"handle": []}]}}
            }
        }
    }
    monkeypatch.setattr(pc, "KEEPASS_DB", db)
    monkeypatch.setattr(pc, "_open_keepass", lambda: (object(), None))
    monkeypatch.setattr(pc, "_load_from_keepass", lambda: creds)
    monkeypatch.setattr(pc, "_bcrypt_hash", lambda pw: f"hashed:{pw}")
    monkeypatch.setattr(
        pc.subprocess,
        "run",
        lambda *a, **k: argparse.Namespace(
            returncode=0, stdout=json.dumps(adapted), stderr=""
        ),
    )
    return creds


def _routes(config: str) -> list:
    return json.loads(config)["apps"]["http"]["servers"]["srv0"]["routes"]


def test_build_config_puts_auth_first(saved_auth):
    routes = _routes(pc._build_config("Caddyfile"))
    assert routes == [pc._build_auth_route("u", _HASH), {"handle": []}]


@pytest.mark.parametrize("bad_hash", ["", "junk"])
def test_build_config_rehashes_bad_hash(saved_auth, bad_hash):
    saved_auth["password_hash"] = bad_hash
    routes = _routes(pc._build_config("Caddyfile"))
    assert routes[0] == pc._build_auth_route("u", "hashed:p")


def test_build_config_without_saved_login_has_no_auth(saved_auth, monkeypatch):
    monkeypatch.setattr(pc, "_load_from_keepass", lambda: None)
    assert _routes(pc._build_config("Caddyfile")) == [{"handle": []}]


def _break_keepass(monkeypatch, creds):
    monkeypatch.setattr(pc, "_open_keepass", lambda: (None, "corrupt"))
    monkeypatch.setattr(pc, "_load_from_keepass", lambda: None)


def _break_login(monkeypatch, creds):
    creds.update(password="", password_hash="")


def _break_adapt(monkeypatch, creds):
    monkeypatch.setattr(
        pc.subprocess,
        "run",
        lambda *a, **k: argparse.Namespace(returncode=1, stdout="", stderr="bad"),
    )


@pytest.mark.parametrize("break_it", [_break_keepass, _break_login, _break_adapt])
def test_build_config_failure_prints_nothing_and_exits_1(
    saved_auth, monkeypatch, capsys, break_it
):
    break_it(monkeypatch, saved_auth)
    monkeypatch.setattr(
        sys, "argv", ["portal_config.py", "auth", "--build-config", "Caddyfile"]
    )
    with pytest.raises(SystemExit) as exc:
        pc.main()
    assert exc.value.code == 1
    assert capsys.readouterr().out == ""


def test_build_config_replaces_the_login_of_a_json_config(saved_auth, tmp_path):
    old = pc._build_auth_route("other", _HASH)
    server = {"listen": [":8080"], "routes": [old, {"handle": []}]}
    path = tmp_path / "caddy_config.json"
    path.write_text(json.dumps({"apps": {"http": {"servers": {"srv0": server}}}}))
    routes = _routes(pc._build_config(str(path)))
    assert routes == [pc._build_auth_route("u", _HASH), {"handle": []}]


# ─── create_login / --keep-login-from (real KeePass files) ──────────────────


@pytest.fixture
def caddy(monkeypatch, tmp_path):
    """No KeePass file yet; ``caddy`` collects the routes added to Caddy."""
    routes = []
    monkeypatch.setattr(pc, "KEEPASS_DB", tmp_path / "kp" / "credentials.kdbx")
    monkeypatch.setattr(pc, "_auth_exists", lambda: bool(routes))
    monkeypatch.setattr(pc, "_get_server_name", lambda: "srv0")
    monkeypatch.setattr(pc, "_bcrypt_hash", lambda pw: _HASH)
    monkeypatch.setattr(pc, "_prepend_auth_route", lambda s, r: not routes.append(r))
    return routes


def test_create_login_saves_and_enables(caddy):
    assert pc.create_login("u", "p") is None
    assert caddy == [pc._build_auth_route("u", _HASH)]
    assert pc._load_from_keepass()["password"] == "p"
    assert "already" in pc.create_login("u2", "p2")
    assert pc._load_from_keepass()["username"] == "u"


def test_login_that_cannot_be_saved_is_not_enabled(caddy, monkeypatch):
    monkeypatch.setattr(pc, "_save_to_keepass", lambda *a: False)
    assert "KeePass" in pc.create_login("u", "p")
    assert caddy == []


def test_login_that_cannot_be_enabled_is_not_saved(caddy, monkeypatch):
    monkeypatch.setattr(pc, "_prepend_auth_route", lambda s, r: False)
    assert "Caddy" in pc.create_login("u", "p")
    assert pc._load_from_keepass() is None


def test_keep_login_from_wins_over_the_restored_one(caddy, monkeypatch, tmp_path):
    pc._save_to_keepass("mine", "p", _HASH)
    old = pc.KEEPASS_DB
    monkeypatch.setattr(pc, "KEEPASS_DB", tmp_path / "restored.kdbx")
    pc._save_to_keepass("backup", "x", "y")
    pc._keep_login_from(str(old))
    creds = pc._load_from_keepass()
    assert creds == {"username": "mine", "password": "p", "password_hash": _HASH}


def test_keep_login_from_without_a_login_keeps_the_restored_one(
    caddy, monkeypatch, tmp_path
):
    pc._open_keepass(create=True)
    old = pc.KEEPASS_DB
    monkeypatch.setattr(pc, "KEEPASS_DB", tmp_path / "restored.kdbx")
    pc._save_to_keepass("backup", "x", _HASH)
    pc._keep_login_from(str(old))
    assert pc._load_from_keepass()["username"] == "backup"


def test_keep_login_from_unreadable_file_fails(caddy, tmp_path):
    bad = tmp_path / "bad.kdbx"
    bad.write_text("junk")
    with pytest.raises(SystemExit) as exc:
        pc._keep_login_from(str(bad))
    assert exc.value.code == 1


def test_login_is_cached_by_caddy():
    # Without the cache, bcrypt adds about a second to every single request.
    [handler] = pc._build_auth_route("u", _HASH)["handle"]
    assert "hash_cache" in handler["providers"]["http_basic"]
