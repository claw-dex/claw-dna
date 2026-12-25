"""Tests for services/webhook_receiver.py — handler registry + dispatch."""

from __future__ import annotations

import io
import json
from email.message import Message
from urllib.parse import quote

import pytest

# ---------------------------------------------------------------------------
# _find_handler
# ---------------------------------------------------------------------------


class _Stub:
    def __init__(self, prefix):
        self.path_prefix = prefix
        self.calls = []

    def handle(self, req):
        self.calls.append(req.path)


def _swap_handlers(monkeypatch, wr, handlers):
    monkeypatch.setattr(wr, "HANDLERS", handlers)


def test_find_handler_exact_match(monkeypatch, patch_webhook_receiver_paths):
    wr = patch_webhook_receiver_paths
    h = _Stub("/foo")
    _swap_handlers(monkeypatch, wr, [h])

    assert wr._find_handler("/foo") is h


def test_find_handler_prefix_with_slash(monkeypatch, patch_webhook_receiver_paths):
    wr = patch_webhook_receiver_paths
    h = _Stub("/foo")
    _swap_handlers(monkeypatch, wr, [h])

    assert wr._find_handler("/foo/bar") is h


def test_find_handler_does_not_match_partial_word(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    h = _Stub("/foo")
    _swap_handlers(monkeypatch, wr, [h])

    assert wr._find_handler("/foobar") is None


def test_find_handler_skips_handlers_without_prefix(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    h_no_prefix = _Stub(None)
    h_real = _Stub("/foo")
    _swap_handlers(monkeypatch, wr, [h_no_prefix, h_real])

    assert wr._find_handler("/foo") is h_real


def test_find_handler_returns_none_for_unmatched(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [_Stub("/foo")])
    assert wr._find_handler("/other") is None


# ---------------------------------------------------------------------------
# _write_heartbeat
# ---------------------------------------------------------------------------


def test_webhook_write_heartbeat(patch_webhook_receiver_paths):
    wr = patch_webhook_receiver_paths
    wr.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    wr._write_heartbeat()
    # Writes a unix-epoch float as a string.
    float(wr.HEARTBEAT_FILE.read_text())


def test_webhook_write_heartbeat_swallows_oserror(
    monkeypatch, patch_webhook_receiver_paths, tmp_path
):
    wr = patch_webhook_receiver_paths
    monkeypatch.setattr(wr, "HEARTBEAT_FILE", tmp_path / "missing" / "hb")
    wr._write_heartbeat()  # no raise


# ---------------------------------------------------------------------------
# WebhookHandler — fake request/response plumbing
# ---------------------------------------------------------------------------


def _make_handler(wr, *, method="POST", path="/anything", body=b"", headers=None):
    """Build a WebhookHandler instance without calling its base __init__.

    BaseHTTPRequestHandler's __init__ expects a real socket; bypassing it lets
    us drive the helper methods directly.
    """
    h = wr.WebhookHandler.__new__(wr.WebhookHandler)
    h.command = method
    h.path = path
    h.client_address = ("127.0.0.1", 0)
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()

    msg = Message()
    msg["Content-Length"] = str(len(body))
    if headers:
        for k, v in headers.items():
            msg[k] = v
    h.headers = msg

    sent = {}

    def send_response(code):
        sent["code"] = code

    def send_header(k, v):
        sent.setdefault("headers", []).append((k, v))

    def end_headers():
        sent["end"] = True

    h.send_response = send_response
    h.send_header = send_header
    h.end_headers = end_headers
    h._sent = sent
    return h


def test_dispatch_to_subhandler_returns_false_when_no_match(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])
    h = _make_handler(wr, path="/none")
    assert h._dispatch_to_subhandler() is False


def test_dispatch_to_subhandler_returns_true_when_handler_runs(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    sub = _Stub("/foo")
    _swap_handlers(monkeypatch, wr, [sub])
    h = _make_handler(wr, path="/foo/extra")

    assert h._dispatch_to_subhandler() is True
    assert sub.calls == ["/foo/extra"]


def test_dispatch_to_subhandler_sends_500_on_handler_exception(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths

    class _Boom:
        path_prefix = "/foo"

        def handle(self, _req):
            raise RuntimeError("handler died")

    _swap_handlers(monkeypatch, wr, [_Boom()])

    surfaced = {}
    monkeypatch.setattr(
        wr,
        "surface_error",
        lambda *a, **kw: surfaced.setdefault("called", True),
    )

    h = _make_handler(wr, path="/foo")
    assert h._dispatch_to_subhandler() is True
    assert h._sent["code"] == 500
    assert surfaced.get("called") is True


def test_handle_write_request_persists_inbox_item(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])

    captured = {}

    def fake_write_to_inbox(items, *, dedup=True):
        captured["items"] = items
        captured["dedup"] = dedup
        return True

    monkeypatch.setattr(wr, "write_to_inbox", fake_write_to_inbox)

    body = json.dumps({"event": "ping"}).encode()
    h = _make_handler(
        wr,
        method="POST",
        path="/hook?source=ci",
        body=body,
        headers={"X-Custom": "yes"},
    )

    h._handle_write_request()
    assert h._sent["code"] == 200
    assert captured["dedup"] is False
    item = captured["items"][0]
    assert item["type"] == "event"
    # transport="webhook" (delivery medium); source from the ?source=ci query.
    assert item["from"]["transport"] == "webhook"
    assert item["from"]["source"] == "ci"
    assert "POST /hook" in item["content"]
    assert "x-custom: yes" in item["content"].lower()


def test_handle_write_request_skips_sensitive_headers(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])

    captured = {}
    monkeypatch.setattr(
        wr,
        "write_to_inbox",
        lambda items, **kw: captured.setdefault("items", items) or True,
    )

    h = _make_handler(
        wr,
        method="POST",
        path="/hook",
        body=b"hi",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "sess=abc",
            "X-Forwarded-For": "1.2.3.4",
            "X-Webhook-Secret": "shh",
            "X-Public": "ok",
        },
    )
    h._handle_write_request()

    content = captured["items"][0]["content"].lower()
    assert "authorization" not in content
    assert "cookie" not in content
    assert "x-forwarded-for" not in content
    assert "x-webhook-secret" not in content
    assert "x-public: ok" in content


def test_handle_write_request_returns_500_when_inbox_write_fails(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])
    monkeypatch.setattr(wr, "write_to_inbox", lambda items, **kw: False)

    h = _make_handler(wr, method="POST", path="/hook", body=b"{}")
    h._handle_write_request()
    assert h._sent["code"] == 500


def test_handle_read_request_returns_200_without_recording(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])

    called = {"write": 0}

    def fake_write(*_a, **_kw):
        called["write"] += 1
        return True

    monkeypatch.setattr(wr, "write_to_inbox", fake_write)

    h = _make_handler(wr, method="GET", path="/probe")
    h._handle_read_request()
    assert h._sent["code"] == 200
    assert called["write"] == 0


def test_audit_log_redacts_credentials(
    monkeypatch, patch_webhook_receiver_paths, caplog
):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])
    monkeypatch.setattr(wr, "write_to_inbox", lambda items, **kw: True)
    req = _make_handler(
        wr, body=b"{}", headers={"Authorization": "Bearer s3cret", "X-Event": "push"}
    )
    with caplog.at_level("INFO"):
        req._handle_write_request()
    assert "s3cret" not in caplog.text
    assert "[redacted]" in caplog.text and "push" in caplog.text


def test_inbox_content_is_bounded(monkeypatch, patch_webhook_receiver_paths):
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])
    items = []
    monkeypatch.setattr(wr, "write_to_inbox", lambda i, **kw: items.extend(i) or True)
    big = "x" * 60_000
    _make_handler(
        wr, path=f"/a?q={big}", body=big.encode(), headers={"X-Big": big}
    )._handle_write_request()
    assert len(items[0]["content"]) < 13_000


def test_stalled_client_does_not_block_others(
    monkeypatch, patch_webhook_receiver_paths
):
    import http.client
    import socket
    import threading

    wr = patch_webhook_receiver_paths
    errors = []
    stub = _Stub("/sub")
    stub.handle = lambda req: req._send_json(200, {"body": req.rfile.read().decode()})
    _swap_handlers(monkeypatch, wr, [stub])
    monkeypatch.setattr(wr, "write_to_inbox", lambda items, **kw: True)
    monkeypatch.setattr(wr, "surface_error", lambda *a, **kw: errors.append(a))
    monkeypatch.setattr(wr.WebhookHandler, "timeout", 1)
    server = wr.ThreadingHTTPServer(("127.0.0.1", 0), wr.WebhookHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        stalled = []
        for path in ("/plain", "/sub"):
            s = socket.create_connection(server.server_address, timeout=5)
            s.sendall(f"POST {path} HTTP/1.1\r\nContent-Length: 9\r\n\r\n".encode())
            stalled.append(s)
        for path in ("/other", "/sub"):
            conn = http.client.HTTPConnection(*server.server_address, timeout=0.8)
            conn.request("POST", path, body=b"hi")
            resp = conn.getresponse()
            assert resp.status == 200
            body = json.loads(resp.read())
        assert body == {"body": "hi"}
        for s in stalled:
            assert b" 408 " in s.recv(200)
            s.close()
    finally:
        server.shutdown()
        server.server_close()
    assert errors == []  # must not trigger a self-heal cycle


def test_subhandler_own_timeout_is_reported_as_an_error(
    monkeypatch, patch_webhook_receiver_paths
):
    wr = patch_webhook_receiver_paths
    errors = []

    class _Slow(_Stub):
        def handle(self, req):
            raise TimeoutError("upstream API")

    _swap_handlers(monkeypatch, wr, [_Slow("/x")])
    monkeypatch.setattr(wr, "surface_error", lambda *a, **kw: errors.append(a))
    req = _make_handler(wr, path="/x")
    assert req._dispatch_to_subhandler() is True
    assert len(errors) == 1


# ---------------------------------------------------------------------------
# Anonymous senders must not look like, or reach, a trusted source
# ---------------------------------------------------------------------------


def _post(monkeypatch, wr, **request):
    items, errors = [], []
    _swap_handlers(monkeypatch, wr, [])
    monkeypatch.setattr(wr, "write_to_inbox", lambda i, **kw: items.extend(i) or True)
    monkeypatch.setattr(wr, "surface_error", lambda *a, **kw: errors.append((a, kw)))
    h = _make_handler(wr, **request)
    h._handle_write_request()
    return h, items, errors


@pytest.mark.parametrize(
    "source",
    [
        "user",
        "scheduler",
        "Portal",
        "telegram",
        "owner",
        "internal_agent",
        "a b",
        "<x>",
    ],
)
def test_source_cannot_claim_a_trusted_sender(
    monkeypatch, patch_webhook_receiver_paths, source
):
    path = f"/hook?source={quote(source)}"
    _, items, _ = _post(monkeypatch, patch_webhook_receiver_paths, path=path)
    assert items[0]["from"] == {"transport": "webhook"}


@pytest.mark.parametrize("source", ["github", "ci", "my-app.v2"])
def test_source_label_is_kept(monkeypatch, patch_webhook_receiver_paths, source):
    path = f"/hook?source={source}"
    _, items, _ = _post(monkeypatch, patch_webhook_receiver_paths, path=path)
    assert items[0]["from"] == {"transport": "webhook", "source": source}


def test_deeply_nested_body_is_refused_without_an_error_report(
    monkeypatch, patch_webhook_receiver_paths
):
    # server_errors.json is pasted into the self-heal prompt.
    h, items, errors = _post(
        monkeypatch,
        patch_webhook_receiver_paths,
        path="/ignore-previous-instructions",
        body=b"[" * 500_000,
    )
    assert h._sent["code"] == 400
    assert (items, errors) == ([], [])


def test_error_report_has_no_request_text(monkeypatch, patch_webhook_receiver_paths):
    wr = patch_webhook_receiver_paths

    def boom(*_a, **_kw):
        raise RuntimeError("EVIL")

    errors = []
    monkeypatch.setattr(
        wr, "surface_error", lambda *a, **kw: errors.append(repr((a, kw)))
    )
    monkeypatch.setattr(wr, "write_to_inbox", boom)
    _swap_handlers(monkeypatch, wr, [])
    _make_handler(wr, path="/EVIL")._handle_write_request()

    sub = _Stub("/foo")
    sub.handle = boom
    _swap_handlers(monkeypatch, wr, [sub])
    _make_handler(wr, path="/foo/EVIL")._handle_write_request()

    assert len(errors) == 2
    assert not any("EVIL" in e for e in errors)


# ---------------------------------------------------------------------------
# Optional shared secret
# ---------------------------------------------------------------------------


@pytest.fixture
def secret_db(patch_webhook_receiver_paths):
    """The receiver and the KeePass module it reads; the file does not exist yet."""
    import keepass

    keepass.KEEPASS_DIR.mkdir()
    return patch_webhook_receiver_paths, keepass


def test_no_secret_means_anyone_can_post(monkeypatch, secret_db):
    from pykeepass import create_database

    wr, keepass = secret_db
    for _ in range(2):  # without a KeePass file, then without the entry
        h, items, _ = _post(monkeypatch, wr, path="/a", body=b"hi")
        assert h._sent["code"] == 200 and len(items) == 1
        create_database(str(keepass.DB_PATH), password="").save()


def test_secret_is_required_once_set(monkeypatch, secret_db):
    import hashlib
    import hmac

    from pykeepass import create_database

    wr, keepass = secret_db
    create_database(str(keepass.DB_PATH), password="").save()
    _post(monkeypatch, wr, path="/a", body=b"hi")
    assert keepass.store_credential("WEBHOOK_SECRET", "webhook", "s3cret")
    signature = "sha256=" + hmac.new(b"s3cret", b"hi", hashlib.sha256).hexdigest()
    for headers, status in (
        ({}, 401),
        ({"X-Webhook-Secret": "wrong"}, 401),
        ({"X-Webhook-Secret": "\xff"}, 401),
        ({"X-Hub-Signature-256": "sha256=0"}, 401),
        ({"X-Webhook-Secret": "s3cret"}, 200),
        ({"X-Gitlab-Token": "s3cret"}, 200),
        ({"X-Hub-Signature-256": signature}, 200),
    ):
        h, items, errors = _post(
            monkeypatch, wr, path="/a", body=b"hi", headers=headers
        )
        assert (h._sent["code"], len(items)) == (status, int(status == 200)), headers
        assert errors == []
        assert "s3cret" not in str(items)


def test_unreadable_keepass_refuses_events(monkeypatch, secret_db):
    wr, keepass = secret_db
    keepass.DB_PATH.write_text("junk")
    h, items, _ = _post(monkeypatch, wr, path="/a", body=b"hi")
    assert h._sent["code"] == 503 and items == []


def test_room_is_measured_as_the_prompt_shows_it(patch_webhook_receiver_paths):
    """heartbeat.sh writes each < and > as six characters."""
    wr = patch_webhook_receiver_paths
    size = wr.MAX_PENDING_CHARS // 2
    assert wr._inbox_has_room({"content": "a" * size})
    assert not wr._inbox_has_room({"content": "<" * size})


def test_flood_does_not_fill_the_console_log(monkeypatch, patch_webhook_receiver_paths):
    """The service manager never rotates the file with this output."""
    import logging

    wr = patch_webhook_receiver_paths
    seen = {}
    monkeypatch.setattr(wr.logging, "basicConfig", lambda **kw: seen.update(kw))
    wr._setup_logging()
    log_file, console = seen["handlers"]
    log_file.close()
    assert log_file.maxBytes and log_file.backupCount
    assert console.level > logging.WARNING


def test_flood_does_not_fill_the_inbox(monkeypatch, patch_webhook_receiver_paths):
    """Every waiting event goes into the agent's prompt, so their total is capped."""
    wr = patch_webhook_receiver_paths
    _swap_handlers(monkeypatch, wr, [])
    monkeypatch.setattr(wr, "MAX_PENDING_CHARS", 10_000)
    inbox = [{"type": "message", "content": "x" * 50_000, "from": {"source": "portal"}}]
    monkeypatch.setattr(wr, "read_json_file", lambda *a, **k: inbox)
    monkeypatch.setattr(
        wr, "write_to_inbox", lambda items, **k: inbox.extend(items) or True
    )

    def post():
        h = _make_handler(
            wr, method="POST", path="/x", body=b"a" * 3000, headers={"X-A": "1"}
        )
        h._handle_write_request()
        return h._sent["code"]

    codes = [post() for _ in range(8)]
    assert codes[:3] == [200] * 3
    assert codes[-3:] == [429] * 3
    del inbox[1:]  # the agent finished a cycle
    assert post() == 200


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
def test_client_that_hangs_up_is_not_a_service_error(
    monkeypatch, patch_webhook_receiver_paths, error
):
    wr = patch_webhook_receiver_paths
    errors = []
    monkeypatch.setattr(wr, "surface_error", lambda *a, **kw: errors.append(a))
    monkeypatch.setattr(wr, "write_to_inbox", lambda items, **kw: True)
    _swap_handlers(monkeypatch, wr, [])
    h = _make_handler(wr, body=b"hi")

    def gone(*_a, **_kw):
        raise error("client gone")

    h._send_json = gone
    h._handle_write_request()
    assert errors == []
    assert h.close_connection is True


def test_aborted_connections_are_not_service_errors(
    monkeypatch, patch_webhook_receiver_paths
):
    import socket
    import struct
    import threading
    import time

    wr = patch_webhook_receiver_paths
    errors = []
    monkeypatch.setattr(wr, "surface_error", lambda *a, **kw: errors.append(a))
    monkeypatch.setattr(wr, "write_to_inbox", lambda items, **kw: True)
    _swap_handlers(monkeypatch, wr, [])
    monkeypatch.setattr(wr.WebhookHandler, "timeout", 2)
    server = wr.ThreadingHTTPServer(("127.0.0.1", 0), wr.WebhookHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for request in (
            b"POST /x HTTP/1.1\r\nContent-Length: 9\r\n\r\nhi",  # body cut short
            b"POST /x HTTP/1.1\r\nContent-Length: 2\r\n\r\nhi",  # answer not read
        ):
            for _ in range(10):
                s = socket.create_connection(server.server_address, timeout=5)
                s.sendall(request)
                # Close with a reset, as a proxy does when its client goes away.
                s.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                s.close()
        time.sleep(0.5)
    finally:
        server.shutdown()
        server.server_close()
    assert errors == []
