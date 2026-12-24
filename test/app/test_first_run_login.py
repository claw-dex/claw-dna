"""The first-run setup starts with a mandatory portal login."""

import json

import pytest

from app import main
from app.data import _cache_clear_all

PASSWORD = "correct horse 1!"


@pytest.fixture
def login(sandbox, monkeypatch):
    """A fresh agent. ``login["user"]`` is the created login, or None."""
    state = sandbox / "memory" / "state.json"
    saved = state.read_text()
    state.write_text(json.dumps({"cycle_number": 0}))
    _cache_clear_all()
    created = {"user": None, "error": None}

    def create(username, password):
        if not created["error"]:
            created["user"] = (username, password)
        return created["error"]

    monkeypatch.setattr(
        main.portal_config, "login_enabled", lambda: created["user"] is not None
    )
    monkeypatch.setattr(main.portal_config, "create_login", create)
    yield created
    state.write_text(saved)
    _cache_clear_all()


def _create(client, username="vin", password=PASSWORD, confirm=None):
    data = {"username": username, "password": password}
    data["confirm"] = password if confirm is None else confirm
    return client.post("/app/first-run/login", data=data)


def test_only_the_login_step_is_shown(client, login):
    page = client.get("/app/").text
    assert 'name="password"' in page
    assert 'name="first_goal"' not in page
    assert 'hx-get="header"' not in page  # would be refused every 60s


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "first-run/start"),
        ("POST", "upload/chunk"),
        ("POST", "commands/send"),
        ("POST", "chat/send"),
        ("GET", "tab/credentials"),
        ("GET", "nav?tab=system"),
        ("GET", "header"),
    ],
)
def test_everything_else_is_blocked(client, login, method, path):
    assert client.request(method, f"/app/{path}").status_code == 403


def test_health_check_and_styles_still_work(client, login):
    assert client.get("/app/healthz").text == "ok"
    assert client.get("/app/static/style.css").status_code == 200


def test_login_opens_the_goal_step(client, login):
    r = _create(client)
    assert login["user"] == ("vin", PASSWORD)
    assert r.headers["HX-Refresh"] == "true"
    page = client.get("/app/").text
    assert 'name="first_goal"' in page and 'name="password"' not in page


@pytest.mark.parametrize(
    "bad",
    [
        {"username": ""},
        {"username": "a:b"},
        {"username": "{env.HOME}"},
        {"password": "short"},
        {"password": "x" * 73},
        {"password": "pässwörd-long-enough"},
        {"password": " starts-with-space"},
        {"confirm": "something else"},
    ],
)
def test_bad_login_is_refused(client, login, bad):
    r = _create(client, **bad)
    assert "alert-error" in r.text and "HX-Refresh" not in r.headers
    assert login["user"] is None
    assert PASSWORD not in r.text


def test_failed_save_keeps_the_portal_blocked(client, login):
    login["error"] = "Could not save the login to KeePass."
    assert "Could not save" in _create(client).text
    assert client.get("/app/header").status_code == 403


def test_existing_login_cannot_be_replaced(client, login):
    _create(client)
    _create(client, username="other")
    assert login["user"][0] == "vin"


def test_agents_that_finished_setup_need_no_login(client, monkeypatch):
    monkeypatch.setattr(main.portal_config, "login_enabled", lambda: False)
    assert client.get("/app/tab/system").status_code == 200
