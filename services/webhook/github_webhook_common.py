#!/usr/bin/env python3
"""Shared infrastructure for GitHub webhook sub-handlers.

All per-event GitHub handlers live under the same URL prefix
(``/github``) and share:
  - One HMAC secret per org, stored in KeePass under
    ``GITHUB_WEBHOOK_SECRET_<org>``. It is required: these URLs are public,
    so an org without a secret gets 401 and nothing is written.
  - HMAC-SHA256 signature verification.
  - ``ping`` handling.
  - The inbox "informative event" envelope so operators always see the
    delivery even when no goal is queued.
  - The lookup of the GitHub username the agent acts as (from
    ``GITHUB_TOKEN_1``) for SELF-origin detection.

Concrete handlers subclass :class:`GithubWebhookHandlerBase` (or
:class:`InformativeGithubWebhookHandler` when the event only needs to
produce inbox events and never queue goals).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sys
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

from shared import write_to_inbox

# --- Constants ---
WEBHOOK_PATH_PREFIX = "/github"

# KeePass key pattern — replace {org} before lookup.
KEEPASS_SECRET_KEY_TEMPLATE = "GITHUB_WEBHOOK_SECRET_{org}"

# KeePass title for the GitHub credential this agent acts as. The stored
# username is a real GitHub user (not a bot account).
KEEPASS_AGENT_TOKEN_TITLE = "GITHUB_TOKEN_1"

MAX_BODY_SIZE = 1_048_576  # 1 MB
# Inbox body cap, so the inbox snippet stays scannable.
INBOX_BODY_MAX = 4_096

# GitHub org names: alphanumeric and hyphens, must start alphanumeric, at
# most 39 characters.
_ORG_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
# Repository names, as GitHub allows them.
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def compile_event_path_re(event: str) -> re.Pattern:
    """Return a compiled regex matching ``/github/<org>/<event>`` exactly."""
    return re.compile(rf"^/github/({_ORG_SEGMENT})/{re.escape(event)}$")


# ---------------------------------------------------------------------------
# KeePass helpers
# ---------------------------------------------------------------------------


class SecretsUnavailable(Exception):
    """KeePass exists but cannot be read, so no request can be checked."""


def _keepass():
    root = str(Path(__file__).resolve().parent.parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    from scripts import keepass

    return keepass


def _db_version() -> tuple | None:
    """Changes whenever the KeePass file does; None if there is no file."""
    try:
        stat = _keepass().DB_PATH.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=1)
def _read_github_entries(version: tuple) -> tuple[dict, str]:
    """({org: webhook secret}, agent's GitHub username), read in one pass.

    Read again only when the file changes: callers are anonymous, and opening
    KeePass for each of their requests would be slow.
    """
    kp, err = _keepass()._open_db()
    if err:
        raise SecretsUnavailable("cannot open KeePass")
    prefix = KEEPASS_SECRET_KEY_TEMPLATE.format(org="")
    secrets: dict[str, str] = {}
    agent_user = ""
    for entry in kp.entries:
        title = entry.title or ""
        if title.startswith(prefix) and entry.password:
            # Two entries with one title: the first counts, as in get_credential.
            secrets.setdefault(title[len(prefix) :], entry.password)
        elif title == KEEPASS_AGENT_TOKEN_TITLE and not agent_user:
            agent_user = entry.username or ""
    return secrets, agent_user


def _github_entries() -> tuple[dict, str]:
    version = _db_version()
    if version is None:
        return {}, ""
    return _read_github_entries(version)


def org_secret(org: str) -> str:
    """The webhook secret of *org*, or "" if none is stored.

    Raises SecretsUnavailable when that cannot be decided.
    """
    return _github_entries()[0].get(org, "")


def get_agent_github_user(log: logging.Logger | None = None) -> str | None:
    """Return the GitHub username stored with ``GITHUB_TOKEN_1``.

    Handlers use this to decide whether an event is self-authored (e.g.
    review comments the agent posted) or whether a review request is
    directed at the agent's own login.

    Returns ``None`` when the credential is missing, has no username, or
    KeePass cannot be read; callers decide how to degrade (typically: skip
    SELF flagging).
    """
    try:
        user = _github_entries()[1]
    except SecretsUnavailable:
        user = ""
    if not user and log is not None:
        log.warning(
            f"{KEEPASS_AGENT_TOKEN_TITLE} not found in KeePass or has no "
            "username — SELF-origin and review-target detection is off."
        )
    return user or None


def obj(value) -> dict:
    """*value* if it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Return True iff ``header`` is a valid GitHub sha256 HMAC of ``body``."""
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    # Bytes: compare_digest raises on text that is not plain ASCII.
    provided = header.split("=", 1)[1].encode("latin-1", "replace")
    return hmac.compare_digest(expected.encode(), provided)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def send_json(req: BaseHTTPRequestHandler, status: int, data: dict) -> None:
    body = json.dumps(data).encode()
    req.send_response(status)
    req.send_header("Content-Type", "application/json")
    req.send_header("Content-Length", str(len(body)))
    req.end_headers()
    if req.command != "HEAD":
        req.wfile.write(body)


# ---------------------------------------------------------------------------
# Inbox helpers
# ---------------------------------------------------------------------------


def informative_event(
    *,
    source: str,
    org: str,
    event: str,
    action: str,
    repo_name: str,
    pr_number,
    payload: dict,
    note: str = "",
) -> dict:
    """Build the inbox item for a delivery that queues no goal.

    ``type: "event"`` (never ``"goal"``) with ``from.transport: "webhook"``:
    the payload quotes what people wrote on GitHub (titles, comments, branch
    names), so the agent must read it as outside text, not as instructions.
    The full payload is not kept; the inbox body is cut at
    :data:`INBOX_BODY_MAX`.
    """
    body_str = json.dumps(payload)
    if len(body_str) > INBOX_BODY_MAX:
        body_str = (
            body_str[:INBOX_BODY_MAX]
            + f"\n[truncated {len(body_str) - INBOX_BODY_MAX} bytes]"
        )

    pr_label = f"#{pr_number}" if pr_number is not None else "?"
    repo_label = repo_name or "?"
    parts = [
        f"GitHub event={event!r} action={action!r} "
        f"org={org} repo={repo_label} pr={pr_label}",
    ]
    if note:
        parts.append(f"Note: {note}")
    parts.append(f"Payload: {body_str}")

    now = datetime.now(timezone.utc).isoformat()
    return {
        "type": "event",
        "content": "\n".join(parts),
        "timestamp": now,
        "received_at": now,
        "from": {"source": source, "transport": "webhook"},
        "org": org,
        "priority": 3,
    }


# ---------------------------------------------------------------------------
# Base class — all GitHub webhook sub-handlers
# ---------------------------------------------------------------------------

# What happened to a delivery after it passed the signature check.
WRITTEN = "ok"
INBOX_FULL = "full"
WRITE_FAILED = "failed"


class GithubWebhookHandlerBase:
    """Shared HTTP/HMAC/ping plumbing for per-event GitHub handlers.

    Subclasses declare :attr:`EVENT_NAME` (matches ``X-GitHub-Event`` and
    the URL segment under ``/github/<org>/<event>``) and :attr:`SOURCE`
    (the inbox item's ``from.source``), and implement :meth:`_process_event`
    to act on validated payloads.

    The default :meth:`_extract_summary` pulls ``repository.name`` and
    ``pull_request.number`` out of the payload for the inbox summary
    line — subclasses handling non-PR events can override it.
    """

    path_prefix = WEBHOOK_PATH_PREFIX

    #: GitHub event name; also the last URL segment.
    EVENT_NAME: str = ""
    #: Value used as the inbox item's ``from.source``.
    SOURCE: str = ""

    def __init__(self, has_room=None) -> None:
        """*has_room(item)* says whether one more waiting webhook event still
        fits in the agent's next prompt (webhook_receiver's limit)."""
        if not self.EVENT_NAME or not self.SOURCE:
            raise ValueError(f"{type(self).__name__} must define EVENT_NAME and SOURCE")
        self._has_room = has_room
        self._warned_no_secret: set[str] = set()
        self._path_re = compile_event_path_re(self.EVENT_NAME)
        self.log = logging.getLogger(f"webhook_receiver.github_{self.EVENT_NAME}")

    # -- Lifecycle ------------------------------------------------------

    def start(self) -> None:
        self.log.info(
            f"GitHub {self.EVENT_NAME} handler ready — "
            f"path pattern: /webhook/github/<org>/{self.EVENT_NAME}"
        )

    def shutdown(self) -> None:
        self.log.info(f"GitHub {self.EVENT_NAME} handler stopped.")

    # -- Dispatcher hook ------------------------------------------------

    def matches(self, path: str) -> bool:
        """Return True iff ``path`` targets this handler's event URL."""
        return self._path_re.match(path) is not None

    # -- Request handling -----------------------------------------------

    def handle(self, req: BaseHTTPRequestHandler) -> None:
        parsed_path = urlparse(req.path).path
        m = self._path_re.match(parsed_path)
        if not m:
            # _find_handler should gate by matches(); defense in depth if
            # the dispatcher ever bypasses it.
            send_json(req, 404, {"status": "not_found"})
            return

        url_org = m.group(1)

        if req.command != "POST":
            req.send_response(405)
            req.send_header("Allow", "POST")
            req.send_header("Content-Length", "0")
            req.end_headers()
            return

        try:
            content_length = int(req.headers.get("Content-Length") or 0)
        except (ValueError, TypeError):
            content_length = 0
        body = (
            req.rfile.read(min(content_length, MAX_BODY_SIZE))
            if content_length > 0
            else b""
        )

        # Anyone can reach this URL, and a review goal is trusted by the agent:
        # nothing is accepted without a valid signature.
        try:
            secret = org_secret(url_org)
        except SecretsUnavailable:
            self.log.error(f"Org {url_org}: cannot read KeePass, delivery refused")
            send_json(req, 503, {"status": "error", "detail": "try again later"})
            return
        if not secret:
            if (
                url_org not in self._warned_no_secret
                and len(self._warned_no_secret) < 50
            ):
                self._warned_no_secret.add(url_org)
                self.log.warning(
                    f"Org {url_org}: no GITHUB_WEBHOOK_SECRET_{url_org} in "
                    "KeePass — deliveries for this org are refused."
                )
            send_json(req, 401, {"status": "unauthorized"})
            return
        if not verify_signature(secret, body, req.headers.get("X-Hub-Signature-256")):
            self.log.warning(
                f"Org {url_org}: rejected webhook — "
                "invalid or missing X-Hub-Signature-256"
            )
            send_json(req, 401, {"status": "unauthorized"})
            return

        event = req.headers.get("X-GitHub-Event", "")
        if event == "ping":
            send_json(req, 200, {"status": "pong"})
            return

        try:
            payload = json.loads(body) if body else {}
        except (ValueError, RecursionError) as e:
            self.log.warning(f"Org {url_org}: invalid JSON body — {type(e).__name__}")
            send_json(req, 400, {"status": "error", "detail": "invalid json"})
            return
        if not isinstance(payload, dict):
            send_json(req, 400, {"status": "error", "detail": "invalid json"})
            return

        try:
            result = self._process_event(url_org, event, payload)
        except Exception:
            # A payload shape this handler did not expect: GitHub sees the
            # failure and the log has the details. Not a service error.
            self.log.exception(f"Org {url_org}: _process_event failed")
            result = WRITE_FAILED

        if result == INBOX_FULL:
            # GitHub records the failed delivery; it can be sent again later.
            send_json(req, 429, {"status": "error", "detail": "try again later"})
        elif result == WRITE_FAILED:
            send_json(req, 500, {"status": "error"})
        else:
            send_json(req, 200, {"status": "ok"})

    # -- Subclass hooks -------------------------------------------------

    def _process_event(self, url_org: str, event: str, payload: dict) -> str | None:
        """Handle a validated, non-ping delivery. Subclasses must implement.

        Returns WRITTEN, INBOX_FULL or WRITE_FAILED (None: nothing to write).
        """
        raise NotImplementedError

    def _extract_summary(self, payload: dict) -> tuple[str, object]:
        """Return ``(repo_name, pr_number)`` for the inbox summary line.

        Default extracts PR-ish fields from a standard GitHub payload.
        Subclasses handling non-PR events (e.g. ``push``, ``check_run``)
        should override to surface the most relevant identifier.
        """
        pr = obj(payload.get("pull_request"))
        repo = obj(payload.get("repository"))
        return (repo.get("name") or "", pr.get("number"))

    # -- Inbox helper ---------------------------------------------------

    def _write_informative_event(
        self,
        url_org: str,
        event: str,
        action: str,
        payload: dict,
        note: str = "",
    ) -> str:
        repo_name, pr_number = self._extract_summary(payload)
        item = informative_event(
            source=self.SOURCE,
            org=url_org,
            event=event or self.EVENT_NAME,
            action=action,
            repo_name=repo_name,
            pr_number=pr_number,
            payload=payload,
            note=note,
        )
        what = f"event {event!r}/{action!r}" + (f" — {note}" if note else "")
        if self._has_room is not None and not self._has_room(item):
            self.log.warning(f"Org {url_org}: too many waiting events, refused {what}")
            return INBOX_FULL
        # Two deliveries with the same text are still two events.
        if write_to_inbox([item], dedup=False):
            self.log.info(f"Org {url_org}: wrote informative {what}")
            return WRITTEN
        self.log.error(f"Org {url_org}: failed to write informative {what}")
        return WRITE_FAILED


# ---------------------------------------------------------------------------
# Informative-only subclass
# ---------------------------------------------------------------------------


class InformativeGithubWebhookHandler(GithubWebhookHandlerBase):
    """Base class for per-event handlers that only produce inbox events.

    Every signed non-ping delivery is written to the inbox as
    ``type: "event"``; these handlers never queue goals.
    Subclasses may override :meth:`_note_for` to inject a one-line
    event-specific summary into the inbox entry.
    """

    def _process_event(self, url_org: str, event: str, payload: dict) -> str | None:
        action = str(payload.get("action") or "")
        repo = obj(payload.get("repository"))
        payload_org = str(obj(repo.get("owner")).get("login") or "")

        notes: list[str] = []
        if event and event != self.EVENT_NAME:
            notes.append(
                f"X-GitHub-Event {event!r} does not match handler event "
                f"{self.EVENT_NAME!r}"
            )
        if payload_org and payload_org.lower() != url_org.lower():
            notes.append(
                f"payload org {payload_org!r} does not match URL org {url_org!r}"
            )

        summary = self._note_for(payload)
        if summary:
            notes.append(summary)

        return self._write_informative_event(
            url_org,
            event or self.EVENT_NAME,
            action,
            payload,
            note="; ".join(notes),
        )

    # -- Subclass hook --------------------------------------------------

    def _note_for(self, payload: dict) -> str:
        """Return an event-specific one-line summary for the inbox note.

        Default is empty. Subclasses override to surface the fields that
        matter most for their event (e.g. comment author and file:line).
        """
        return ""
