"""Portal shell: routing, escaping, cross-site protection, lifespan, tab rendering."""

import shutil

import pytest

from app import main

ERROR_BOX = '<div class="tab-error"'
SLUGS = [t[4] for t in main.TAB_REGISTRY]


def test_healthz(client):
    r = client.get("/app/healthz")
    assert r.status_code == 200 and r.text == "ok"


@pytest.mark.parametrize("path", ["/", "/app"])
def test_root_redirects_to_portal(client, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"].endswith("/app/")


def test_full_page_renders_without_error_box(client):
    r = client.get("/app/")
    assert r.status_code == 200
    assert ERROR_BOX not in r.text
    assert '<base href="/app/">' in r.text


@pytest.mark.parametrize("slug", SLUGS)
def test_every_tab_renders_without_error_box(client, slug):
    r = client.get(f"/app/tab/{slug}")
    assert r.status_code == 200
    assert ERROR_BOX not in r.text


def test_unknown_tab_is_escaped(client):
    r = client.get("/app/tab/%3Cimg%20src=x%20onerror=alert(1)%3E")
    assert r.status_code == 200
    assert "<img src=x" not in r.text
    assert "&lt;img" in r.text


class TestCrossSiteWrites:
    """State-changing routes reject foreign Origin/Referer (CSRF guard)."""

    PATH = "/app/commands/send"
    DATA = {"cmd_type": "message", "content": "pytest csrf probe", "priority": "3"}

    def test_foreign_origin_is_rejected(self, client):
        r = client.post(
            self.PATH, data=self.DATA, headers={"Origin": "https://evil.example"}
        )
        assert r.status_code == 403

    def test_foreign_referer_is_rejected(self, client):
        r = client.post(
            self.PATH,
            data=self.DATA,
            headers={"Referer": "https://evil.example/page"},
        )
        assert r.status_code == 403

    def test_same_origin_is_allowed(self, client):
        r = client.post(
            self.PATH, data=self.DATA, headers={"Origin": "http://testserver"}
        )
        assert r.status_code == 200

    def test_no_origin_is_allowed(self, client):
        # Non-browser clients (curl, scripts) send neither header.
        r = client.post(self.PATH, data=self.DATA)
        assert r.status_code == 200

    def test_forwarded_host_is_allowed(self, client):
        # A proxy in front of Caddy rewrote Host but forwarded the original.
        r = client.post(
            self.PATH,
            data=self.DATA,
            headers={
                "Origin": "https://portal.example.com",
                "X-Forwarded-Host": "portal.example.com",
            },
        )
        assert r.status_code == 200

    def test_configured_public_url_is_allowed(self, client, sandbox):
        cfg = sandbox / "memory" / "portal_config.json"
        cfg.write_text('{"public_url": "https://agent.example.org"}')
        try:
            ok = client.post(
                self.PATH,
                data=self.DATA,
                headers={"Origin": "https://agent.example.org"},
            )
            bad = client.post(
                self.PATH,
                data=self.DATA,
                headers={"Origin": "https://agent.example.org.evil.example"},
            )
        finally:
            cfg.unlink()
        assert ok.status_code == 200
        assert bad.status_code == 403

    def test_null_origin_is_rejected(self, client):
        r = client.post(self.PATH, data=self.DATA, headers={"Origin": "null"})
        assert r.status_code == 403

    @pytest.mark.parametrize(
        "host, login, expected",
        [
            # DNS rebinding: evil.example now points at the container.
            ("evil.example:8080", False, 403),
            # The browser never sends the portal login to evil.example.
            ("evil.example:8080", True, 200),
            ("localhost:8080", False, 200),
            ("127.0.0.1:8080", False, 200),
            ("[::1]:8080", False, 200),
            ("myagent:8080", False, 200),
            ("nas.local:8080", False, 200),
        ],
    )
    def test_dns_rebinding(self, client, monkeypatch, host, login, expected):
        monkeypatch.setattr(main.portal_config, "login_enabled", lambda: login)
        r = client.post(
            self.PATH,
            data=self.DATA,
            headers={"Host": host, "Origin": f"http://{host}"},
        )
        assert r.status_code == expected

    @pytest.mark.parametrize(
        "host, expected",
        [
            # A page in the agent's own browser, re-pointed at 127.0.0.1: it
            # reaches the portal without passing Caddy, so no login is asked.
            ("evil.example:8081", 403),
            ("127.0.0.1:8081", 200),
            ("localhost:8081", 200),
        ],
    )
    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_dns_rebinding_past_the_login(
        self, client, monkeypatch, method, host, expected
    ):
        monkeypatch.setattr(main.portal_config, "login_enabled", lambda: True)
        headers = {"Host": host}
        if method == "POST":
            r = client.post(
                self.PATH,
                data=self.DATA,
                headers=headers | {"Origin": f"http://{host}"},
            )
        else:
            r = client.get("/app/", headers=headers)
        assert r.status_code == expected

    def test_public_url_on_the_portal_port_is_allowed(self, client, sandbox):
        cfg = sandbox / "memory" / "portal_config.json"
        cfg.write_text('{"public_url": "http://agent.example.org:8081"}')
        try:
            r = client.get("/app/", headers={"Host": "agent.example.org:8081"})
        finally:
            cfg.unlink()
        assert r.status_code == 200

    def test_https_domain_needs_no_setup(self, client, monkeypatch):
        monkeypatch.setattr(main.portal_config, "login_enabled", lambda: False)
        host = "portal.example.com"
        r = client.post(
            self.PATH,
            data=self.DATA,
            headers={"Host": host, "Origin": f"https://{host}"},
        )
        assert r.status_code == 200

    def test_plain_http_public_url_is_allowed(self, client, sandbox, monkeypatch):
        monkeypatch.setattr(main.portal_config, "login_enabled", lambda: False)
        cfg = sandbox / "memory" / "portal_config.json"
        cfg.write_text('{"public_url": "http://agent.example.org:8080"}')
        host = "agent.example.org:8080"
        try:
            r = client.post(
                self.PATH,
                data=self.DATA,
                headers={"Host": host, "Origin": f"http://{host}"},
            )
        finally:
            cfg.unlink()
        assert r.status_code == 200

    def test_cross_site_get_is_not_blocked(self, client):
        r = client.get("/app/healthz", headers={"Origin": "https://evil.example"})
        assert r.status_code == 200


def test_startup_check_runs_in_lifespan(sandbox):
    """_startup_check() must run via the outer app's lifespan (not lost under Mount)."""
    from starlette.testclient import TestClient

    import server

    web = sandbox / "web"
    shutil.rmtree(web, ignore_errors=True)
    assert not web.exists()
    with TestClient(server.asgi):
        assert web.is_dir()


def test_shutdown_hooks_run_on_lifespan_exit(monkeypatch):
    from starlette.testclient import TestClient

    import server

    calls = []
    mod = main._MODULES["chat"]
    monkeypatch.setattr(mod, "shutdown", lambda: calls.append("chat"), raising=False)
    with TestClient(server.asgi):
        pass
    assert calls == ["chat"]


def test_page_loads_no_script_from_another_site(client):
    """A script from a CDN would run as the logged-in portal user."""
    import re

    sources = re.findall(r'<script[^>]*\ssrc="([^"]+)"', client.get("/app/").text)
    assert "static/htmx.min.js" in sources
    assert [s for s in sources if "//" in s] == []
    for src in sources:
        assert client.get(f"/app/{src}").status_code == 200
