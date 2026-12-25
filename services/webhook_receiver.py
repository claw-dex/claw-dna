#!/usr/bin/env python3
"""
Webhook Receiver Service
========================
Generic HTTP webhook handler that captures incoming webhook payloads and
writes them to /agent/messages/inbox.json for agent processing.

- Listens on port 8082
- Caddy routes /webhook/* to this service (prefix is stripped before proxying)
- POST/PUT/DELETE/PATCH: writes event to inbox.json (type="event", source="webhook")
  and logs full payload to webhook_receiver.log for audit
- GET/HEAD/OPTIONS: returns 200 without recording (probes/preflights)

Sub-handler registration:
  Registered handlers in HANDLERS own a URL path prefix and take over all
  requests (every HTTP method) to that path — bypassing the default
  inbox-writing behavior. Put handlers in
  services/webhook/*_handler.py modules; none are registered by default.

Optional secret:
  Off by default: anyone can post. To turn it on, store WEBHOOK_SECRET in KeePass
  (portal → Credentials, or scripts/keepass.py); it applies at once. A sender must
  then send X-Webhook-Secret or X-Gitlab-Token with that value, or a GitHub-style
  X-Hub-Signature-256; anything else gets 401. Sub-handlers do their own check, so
  use one for a service with another scheme (Stripe, Slack, ...).

Limit:
  Waiting events are capped at MAX_PENDING_CHARS in total; above that a sender
  gets 429 until the agent has finished a cycle.

Setup:
  Start via service manager:
    uv run python scripts/service_manager.py start webhook_receiver 8082 -- uv run python services/webhook_receiver.py

Management:
  uv run python scripts/service_manager.py status webhook_receiver   # check status
  uv run python scripts/service_manager.py stop webhook_receiver     # stop service
  uv run python scripts/service_manager.py list                     # list all services
"""

import hashlib
import hmac
import io
import json
import signal
import sys
import time
import logging
import re
import threading
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import shared
from envelope import SOURCES
from shared import read_json_file, surface_error, write_to_inbox

from webhook.github_pull_request_handler import GithubPullRequestHandler
from webhook.github_pull_request_review_comment_handler import (
    GithubPullRequestReviewCommentHandler,
)
from webhook.github_pull_request_review_thread_handler import (
    GithubPullRequestReviewThreadHandler,
)

# --- Paths ---
BASE = Path("/agent")
LOG_DIR = BASE / "memory" / "logs"
LOG_FILE = LOG_DIR / "webhook_receiver.log"
HEARTBEAT_DIR = BASE / "memory" / "heartbeats"
HEARTBEAT_FILE = HEARTBEAT_DIR / "webhook_receiver.heartbeat"

# --- Config ---
WEBHOOK_PORT = 8082
MAX_BODY_SIZE = 1_048_576  # 1 MB
REQUEST_TIMEOUT = 15  # seconds a client may stall before it is dropped
INBOX_PART_MAX = 4096  # longest query, header list or body kept in the inbox
# Every waiting event goes into the agent's next prompt. More than this and the
# prompt would no longer fit, so further events get 429 until a cycle has run.
MAX_PENDING_CHARS = 100_000
LOG_MAX_BYTES = 20_000_000  # full payloads are logged; keep this file and 2 older

# Headers that carry credentials: never logged, never put in the inbox.
SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
    "x-webhook-secret",
    "x-gitlab-token",
    "x-hub-signature",
    "x-hub-signature-256",
    "x-auth-token",
}
# Headers left out of the inbox: added by Caddy, or of no use to the agent.
_PROXY_HEADERS = {
    "via",
    "x-forwarded-for",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-real-ip",
    "host",
}

# ``?source=`` is only a label chosen by an anonymous sender, so it must not be
# able to name a sender the agent trusts.
_SOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
_RESERVED_SOURCES = (set(SOURCES) - {"github"}) | {
    "admin",
    "agent",
    "claw-update-dna",
    "member",
    "operator",
    "owner",
    "system",
    "user",
}

# --- Logging ---
log = logging.getLogger("webhook_receiver")


def _setup_logging():
    """Create log/heartbeat dirs and attach handlers.

    Deferred to main() so the module can be imported on hosts without /agent
    (e.g. tests, dev machines).
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    HEARTBEAT_DIR.mkdir(parents=True, exist_ok=True)
    # The service manager saves this output to a file that is never rotated, so
    # nothing a sender can cause at will may go there.
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.ERROR)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            RotatingFileHandler(LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=2),
            console,
        ],
    )


# ---------------------------------------------------------------------------
# Sub-handler registry
# ---------------------------------------------------------------------------
# Each handler owns a URL path prefix (matched after Caddy strips /webhook).
# Registered handlers take over all HTTP methods on their path; unmatched
# paths fall through to the default inbox-writing behavior.
# Add new handlers as a one-line import + append.


def _room_for(item: dict) -> bool:
    """Whether one more waiting event fits (the limit is defined below)."""
    return _inbox_has_room(item)


HANDLERS: list = [
    GithubPullRequestHandler(has_room=_room_for),
    GithubPullRequestReviewCommentHandler(has_room=_room_for),
    GithubPullRequestReviewThreadHandler(has_room=_room_for),
]
# Requests run in threads, but sub-handlers run one at a time so they may keep
# plain in-memory state.
_HANDLER_LOCK = threading.Lock()
_INBOX_LOCK = threading.Lock()  # room check and write belong together


def _find_handler(path: str):
    """Return the first registered handler that claims ``path``, or None.

    Selection is two-stage so multiple handlers can share a single
    ``path_prefix`` (e.g. several GitHub event handlers all under
    ``/github``):

    1. The handler's ``path_prefix`` must match — exact equality, or
       the URL starts with ``prefix + "/"`` (so "/foo" does not
       accidentally match "/foobar").
    2. If the handler defines an optional ``matches(path) -> bool``
       method, it must also return True. This lets handlers sharing a
       prefix disambiguate by full URL. Handlers without ``matches``
       continue to work by prefix alone (existing behaviour).
    """
    for h in HANDLERS:
        prefix = getattr(h, "path_prefix", None)
        if not prefix:
            continue
        if not (path == prefix or path.startswith(prefix + "/")):
            continue
        matches = getattr(h, "matches", None)
        if matches is None or matches(path):
            return h
    return None


def _write_heartbeat():
    try:
        HEARTBEAT_FILE.write_text(str(time.time()))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def _keepass():
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    from scripts import keepass

    return keepass


@lru_cache(maxsize=1)
def _read_secret(db_version: tuple) -> str:
    """WEBHOOK_SECRET, or "" if not set. Read again when the file changes."""
    kp, err = _keepass()._open_db()
    if err:
        raise RuntimeError("cannot open KeePass")
    entry = kp.find_entries(title="WEBHOOK_SECRET", first=True)
    return (entry.password or "") if entry else ""


def _webhook_secret() -> str:
    """The configured secret, or "". Raises if that cannot be decided."""
    try:
        stat = _keepass().DB_PATH.stat()
    except FileNotFoundError:
        return ""
    return _read_secret((stat.st_mtime_ns, stat.st_size))


def _sender_is_allowed(headers, body: bytes, secret: str) -> bool:
    key = secret.encode()
    signature = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
    return any(
        hmac.compare_digest(
            (headers.get(name) or "").encode("latin-1", "replace"), expected
        )
        for name, expected in (
            ("X-Webhook-Secret", key),
            ("X-Gitlab-Token", key),
            ("X-Hub-Signature-256", signature.encode()),
        )
    )


def _event_source(query: str) -> str | None:
    """The ``?source=`` label, or None if missing, malformed or reserved."""
    label = (parse_qs(query).get("source") or [""])[0]
    if not _SOURCE_RE.fullmatch(label) or label.lower() in _RESERVED_SOURCES:
        return None
    return label


def _inbox_has_room(item: dict) -> bool:
    waiting = [
        i
        for i in read_json_file(shared.INBOX_FILE, default=[]) or []
        if isinstance(i, dict)
        and isinstance(i.get("from"), dict)
        and i["from"].get("transport") == "webhook"
    ]
    text = json.dumps([*waiting, item])
    # heartbeat.sh writes each < and > as \u003c and \u003e: six characters.
    return len(text) + 5 * (text.count("<") + text.count(">")) <= MAX_PENDING_CHARS


def _clip(text: str) -> str:
    """Shorten *text* for the inbox; the log keeps the full payload."""
    if len(text) <= INBOX_PART_MAX:
        return text
    return (
        text[:INBOX_PART_MAX] + f"\n[truncated {len(text) - INBOX_PART_MAX} bytes"
        " — full payload in webhook_receiver.log]"
    )


class WebhookHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT

    def _drop_stalled_client(self):
        """Answer a client that stopped sending its body, then hang up.

        Not a service error: reporting it would let anyone trigger self-heal.
        """
        log.warning(f"{self.command} from {self.client_address[0]} timed out")
        self.close_connection = True
        try:
            self._send_json(408, {"status": "timeout"})
        except OSError:
            pass

    def _drop_gone_client(self):
        """A client that hung up before the answer was sent.

        Not a service error, for the same reason as a stalled client.
        """
        log.warning(f"{self.command} from {self.client_address[0]} hung up")
        self.close_connection = True

    def log_message(self, format, *args):
        log.debug(f"HTTP: {format % args}")

    def _send_json(self, status: int, data: dict):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":  # HEAD must not include a body (RFC 9110 §9.3.2)
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        """The request body, up to MAX_BODY_SIZE."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (ValueError, TypeError):
            length = 0
        return self.rfile.read(min(length, MAX_BODY_SIZE)) if length > 0 else b""

    def _dispatch_to_subhandler(self) -> bool:
        """If a registered sub-handler owns this path, let it handle the request.

        Returns True when a handler took over (response already sent), False
        otherwise. A crashing handler must not take down the server — log the
        error, try to send a 500, and return True so the default logic does
        not also write a response.
        """
        parsed = urlparse(self.path)
        handler = _find_handler(parsed.path)
        if handler is None:
            return False
        # Read the body first: a stalled client must not hold the lock.
        try:
            self.rfile = io.BytesIO(self._read_body())
        except TimeoutError:
            self._drop_stalled_client()
            return True
        try:
            with _HANDLER_LOCK:
                handler.handle(self)
        except ConnectionError:
            # The sender hung up before the answer: anyone can do that.
            self._drop_gone_client()
        except Exception as e:
            log.error(
                f"Sub-handler {type(handler).__name__} failed on "
                f"{self.command} {parsed.path}: {e}",
                exc_info=True,
            )
            # The self-heal prompt includes this report: no text from the sender.
            surface_error(
                "webhook_receiver",
                type(e).__name__,
                context=f"sub-handler {type(handler).__name__} "
                "(details in webhook_receiver.log)",
            )
            try:
                self._send_json(500, {"status": "error"})
            except Exception:
                pass
        return True

    def _handle_read_request(self):
        """Handle GET/HEAD/OPTIONS: respond 200 without recording."""
        if self._dispatch_to_subhandler():
            return
        parsed = urlparse(self.path)
        log.debug(
            f"{self.command} {parsed.path} from {self.client_address[0]} (not recorded)"
        )
        self._send_json(200, {"status": "ok"})

    def _handle_write_request(self):
        """Handle POST/PUT/DELETE/PATCH: write event to inbox.json."""
        if self._dispatch_to_subhandler():
            return
        try:
            parsed = urlparse(self.path)

            # Read body
            try:
                content_length = int(self.headers.get("Content-Length") or 0)
            except (ValueError, TypeError):
                content_length = 0
            body_raw = self._read_body()

            try:
                secret = _webhook_secret()
            except Exception as e:
                # A secret may be set, so do not accept the event.
                log.error(f"Cannot check the webhook secret: {e}")
                self._send_json(503, {"status": "error", "detail": "try again later"})
                return
            if secret and not _sender_is_allowed(self.headers, body_raw, secret):
                log.warning(f"Wrong or missing secret from {self.client_address[0]}")
                self._send_json(401, {"status": "error", "detail": "wrong secret"})
                return

            # Attempt JSON parse, fall back to text
            body_text = body_raw.decode("utf-8", errors="replace") if body_raw else ""
            body_parsed = None
            if body_text:
                try:
                    body_parsed = json.loads(body_text)
                except (json.JSONDecodeError, ValueError):
                    pass

            now = datetime.now(timezone.utc).isoformat()

            # Build full event record for logging
            record = {
                "timestamp": now,
                "method": self.command,
                "path": parsed.path,
                "query": parse_qs(parsed.query),
                "headers": {
                    k: "[redacted]" if k.lower() in SENSITIVE_HEADERS else v
                    for k, v in self.headers.items()
                },
                "body": body_parsed if body_parsed is not None else body_text,
                "body_type": "json" if body_parsed is not None else "text",
                "content_length": content_length,
                "client_address": self.client_address[0],
            }

            # Sanitize payload into human-readable content string for inbox
            query_str = f"?{parsed.query}" if parsed.query else ""

            header_pairs = ", ".join(
                f"{k}: {v}"
                for k, v in self.headers.items()
                if k.lower() not in SENSITIVE_HEADERS | _PROXY_HEADERS
            )

            body_str = json.dumps(body_parsed) if body_parsed is not None else body_text
            content_parts = [_clip(f"{self.command} {parsed.path}{query_str}")]
            if header_pairs:
                content_parts.append(f"Headers: {_clip(header_pairs)}")
            if body_str:
                content_parts.append(f"Body: {_clip(body_str)}")
            content_parts.append(f"From: {self.client_address[0]}")
            content = "\n".join(content_parts)

            # transport="webhook" (delivery medium); source = the originating
            # system from the ?source= query param (e.g. github, ci) when given.
            # Omit source when unknown — never duplicate "webhook" into source.
            # The agent treats every transport="webhook" message as untrusted.
            from_obj = {"transport": "webhook"}
            source = _event_source(parsed.query)
            if source:
                from_obj["source"] = source

            inbox_item = {
                "type": "event",
                "content": content,
                "timestamp": now,
                "received_at": now,
                # Structured origin. No user identity / channel — webhook events
                # are system events, not replyable.
                "from": from_obj,
                "priority": 3,
            }

            with _INBOX_LOCK:
                if not _inbox_has_room(inbox_item):
                    log.warning(
                        f"Too many waiting events, refused one from "
                        f"{self.client_address[0]}"
                    )
                    self._send_json(
                        429, {"status": "error", "detail": "try again later"}
                    )
                    return
                # Log full payload to webhook_receiver.log as the audit trail
                log.info(f"Webhook event: {json.dumps(record)}")
                success = write_to_inbox([inbox_item], dedup=False)

            if success:
                self._send_json(200, {"status": "received"})
            else:
                log.error(
                    f"Failed to write inbox item for {self.command} {parsed.path}"
                )
                self._send_json(500, {"status": "error", "detail": "failed to persist"})

        except TimeoutError:
            self._drop_stalled_client()
        except ConnectionError:
            self._drop_gone_client()
        except RecursionError:
            # Not a service error, for the same reason as a stalled client.
            log.warning(
                f"{self.command} from {self.client_address[0]}: nested too deep"
            )
            self._send_json(400, {"status": "error", "detail": "body nested too deep"})
        except Exception as e:
            log.error(f"Error handling {self.command} {self.path}: {e}", exc_info=True)
            surface_error(
                "webhook_receiver",
                type(e).__name__,
                context="webhook request (details in webhook_receiver.log)",
            )
            try:
                self._send_json(500, {"status": "error"})
            except Exception:
                pass

    # Route methods to handlers
    do_GET = _handle_read_request
    do_HEAD = _handle_read_request
    do_OPTIONS = _handle_read_request
    do_POST = _handle_write_request
    do_PUT = _handle_write_request
    do_DELETE = _handle_write_request
    do_PATCH = _handle_write_request


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    _setup_logging()
    log.info("=" * 60)
    log.info("Webhook Receiver starting up")
    log.info("=" * 60)

    # Start sub-handlers. A failure here must not prevent the generic receiver
    # from serving — a single bad handler self-disables via its own logging.
    for h in HANDLERS:
        name = type(h).__name__
        prefix = getattr(h, "path_prefix", "<no-prefix>")
        try:
            h.start()
            log.info(f"Registered sub-handler {name} on {prefix}")
        except Exception as e:
            log.error(f"Sub-handler {name} start() failed: {e}", exc_info=True)

    # Start HTTP server in a thread
    server = ThreadingHTTPServer(("127.0.0.1", WEBHOOK_PORT), WebhookHandler)
    serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
    serve_thread.start()
    log.info(f"HTTP server started on port {WEBHOOK_PORT}")

    # Signal handling
    shutdown_requested = False

    def _handle_shutdown(signum, frame):
        nonlocal shutdown_requested
        log.info(f"Received signal {signum}, shutting down...")
        shutdown_requested = True

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    log.info(f"Ready. Listening for webhooks on port {WEBHOOK_PORT}...")
    try:
        while not shutdown_requested:
            _write_heartbeat()
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Shutdown via KeyboardInterrupt")
    finally:
        log.info("Cleaning up...")
        # Stop the HTTP server first so no new requests land on sub-handlers
        # while they are tearing down their state.
        server.shutdown()
        serve_thread.join(timeout=5)
        for h in HANDLERS:
            name = type(h).__name__
            try:
                h.shutdown()
            except Exception as e:
                log.warning(f"Sub-handler {name} shutdown() failed: {e}")
        log.info("Webhook Receiver stopped.")


if __name__ == "__main__":
    main()
