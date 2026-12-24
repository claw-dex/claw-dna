"""Data layer of the Agents tab — registered agents, transcripts, inboxes,
delegated goals, per-agent errors, and the operator actions.

The write paths go through the same shared helpers as
``scripts/interact_with_agent.py`` so behavior matches the CLI exactly.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.data._cache import _register_cache
from app.shared import AGENT_DIR, GOALS_PATH

# Same sys.path bootstrap as app/data/chat_data.py, so we share the daemon's
# `sys.modules["shared"]` instance.
_services_dir = str(Path(__file__).resolve().parents[2] / "services")
if _services_dir not in sys.path:
    sys.path.insert(0, _services_dir)
from shared import (  # noqa: E402
    AGENT_CONTROL_CLEAR_CHAT,  # noqa: F401 — used by app/agents_tab.py
    AGENT_CONTROL_CLEAR_SESSION,  # noqa: F401 — used by app/agents_tab.py
    chat_history_path,
    read_json_file,
    set_agent_control_flag,
    write_to_inbox,
)

BASE = Path(AGENT_DIR)
AGENTS_FILE = BASE / "memory" / "agents.json"
EXTERNAL_DIR = BASE / "messages" / "external"
SERVER_ERRORS_FILE = BASE / "memory" / "server_errors.json"

_PORTAL_SOURCE = "portal"  # `from` field on send-message envelopes
_REPLY_TO = "messages/inbox.json"  # main inbox path string

# Order delegated goals by lifecycle: active first, terminal last.
_GOAL_STATUS_ORDER = {"in_progress": 0, "pending": 1, "completed": 2, "failed": 3}

# {path: (list, mtime)} — the chat transcript polls every 10s, so files are
# only re-read when they change. Keyed by path because agents have one file each.
_LIST_CACHE = _register_cache()


def _read_list(path: str | Path) -> list:
    """Mtime-cached JSON list ([] when missing/invalid). Do not mutate."""
    key = str(path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    cached = _LIST_CACHE.get(key)
    if cached is not None and cached[1] == mtime:
        return cached[0]
    data = read_json_file(Path(path), default=[])
    _LIST_CACHE[key] = (data, mtime)
    return data


# ── loaders ──────────────────────────────────────────────────────────────


def load_agents() -> list[dict]:
    """Return every internal/external agent entry, sorted by name."""
    out = [
        a
        for a in _read_list(AGENTS_FILE)
        if isinstance(a, dict)
        and a.get("type") in {"internal", "external"}
        and isinstance(a.get("name"), str)
        and a.get("name")
    ]
    return sorted(out, key=lambda a: a["name"])


def load_internal_chat(name: str) -> list[dict]:
    """Chat history the internal-agent daemon keeps for *name*."""
    return _read_list(chat_history_path(name))


def envelope_ts(item: dict) -> str:
    """Best-effort timestamp for sorting heterogeneous envelope shapes."""
    for key in ("ts", "timestamp", "received_at", "processed_at"):
        v = item.get(key)
        if isinstance(v, str) and v:
            return v
    return ""


def synthesize_external_chat(agent: dict) -> list[dict]:
    """Build a chat-shaped transcript from an external agent's I/O files.

    Inbox = messages the *main* agent sent to the external agent → `user`.
    Outbox = messages the external agent sent back to main → `assistant`.
    Includes both the live and history files so old turns survive sweeps.
    """
    name = agent.get("name") or ""
    if not name:
        return []
    records: list[dict] = []
    for fname, role in (
        ("inbox.json", "user"),
        ("inbox_history.json", "user"),
        ("outbox.json", "assistant"),
        ("outbox_history.json", "assistant"),
    ):
        for it in _read_list(EXTERNAL_DIR / name / fname):
            if not isinstance(it, dict):
                continue
            content = str(it.get("content") or "")
            subject = str(it.get("subject") or "")
            records.append(
                {
                    "role": role,
                    "ts": envelope_ts(it),
                    "content": f"{subject}\n\n{content}" if subject else content,
                    "type": it.get("type"),
                    "id": it.get("id"),
                }
            )
    records.sort(key=lambda r: r["ts"])
    return records


def load_agent_goals(name: str) -> list[dict]:
    """Goals from goal.json whose `delegated_to.name` is *name*.

    Active buckets first, then newest first within each bucket.
    """
    if not name:
        return []
    out = [
        g
        for g in _read_list(GOALS_PATH)
        if isinstance(g, dict)
        and isinstance(g.get("delegated_to"), dict)
        and g["delegated_to"].get("name") == name
    ]
    # Stable sort: by time first, then by status bucket.
    out.sort(key=lambda g: g.get("created_at") or "", reverse=True)
    out.sort(key=lambda g: _GOAL_STATUS_ORDER.get(g.get("status") or "pending", 99))
    return out


def load_agent_errors(name: str) -> list[dict]:
    """server_errors.json entries associated with *name*, newest first.

    Matches entries whose ``context`` starts with ``<name>:`` (service-level
    errors logged by the internal_agent_chat daemon) or whose ``tab`` is
    ``name``.
    """
    if not name:
        return []
    out = [
        e
        for e in _read_list(SERVER_ERRORS_FILE)
        if isinstance(e, dict)
        and (str(e.get("context", "")).startswith(f"{name}:") or e.get("tab") == name)
    ]
    out.sort(key=lambda e: e.get("timestamp") or "", reverse=True)
    return out


def agent_inbox_path(agent: dict) -> Path | None:
    inbox = agent.get("inbox")
    return Path(inbox) if isinstance(inbox, str) and inbox else None


def load_agent_inbox(agent: dict) -> tuple[list, list]:
    """(pending, archived) envelopes of an agent's inbox."""
    path = agent_inbox_path(agent)
    if path is None:
        return [], []
    return _read_list(path), _read_list(path.with_name("inbox_history.json"))


# ── pure helpers ─────────────────────────────────────────────────────────


def caddy_url(abs_path: str | Path) -> str:
    """Map an absolute path under /agent to its Caddy file-browser URL.

    Paths outside ``/agent/`` are returned unchanged (passthrough). Path
    segments are percent-encoded so agent names containing parens, spaces,
    or other markdown-sensitive characters cannot break the rendered link.
    """
    p = str(abs_path)
    if p.startswith("/agent/"):
        return "/_" + urllib.parse.quote(p, safe="/")
    return p


def from_label(env: dict) -> str | None:
    """Human-readable sender for an envelope's structured (or legacy) `from`."""
    frm = env.get("from")
    if isinstance(frm, dict):
        return (
            frm.get("handle")
            or frm.get("source")
            or frm.get("transport")
            or frm.get("raw")
        )
    return str(frm) if frm else None


# ── operator actions — each returns (alert kind, message) ────────────────


def send_message(
    agent: dict,
    *,
    content: str,
    subject: str = "",
    cmd_type: str = "message",
    priority: int = 3,
) -> tuple[str, str]:
    """Write a goal/message envelope to the agent's inbox."""
    content = (content or "").strip()
    subject = (subject or "").strip()
    if not content:
        return "warning", "Content cannot be empty."
    target = agent_inbox_path(agent)
    if target is None:
        return "error", "Agent has no `inbox` path in agents.json — cannot deliver."
    envelope: dict = {
        "id": str(uuid.uuid4()),
        "type": cmd_type,
        "subject": subject,
        "content": content,
        # source="portal" (origin). No transport — the portal writes directly to
        # the inbox, so source already says how it arrived (no duplication).
        "from": {"source": _PORTAL_SOURCE, "role": "owner"},
        "priority": priority,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "reply_to": _REPLY_TO,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    if write_to_inbox([envelope], inbox_file=target, dedup=False):
        return "success", f"Queued {cmd_type} command to inbox (priority {priority})."
    return "error", "write_to_inbox failed — check the daemon log."


def set_clear_flag(name: str, flag: str, label: str) -> tuple[str, str]:
    """Ask the daemon to clear an internal agent's chat or session."""
    ok, matched = set_agent_control_flag([name], flag, agents_file=AGENTS_FILE)
    if not ok:
        return "error", "Failed to update agents.json (lock held / write error)."
    if name in matched:
        return (
            "success",
            f"Queued clear-{label} for {name!r}; daemon applies within ~10 s.",
        )
    return "warning", f"{name!r} not found in agents.json — has it just been removed?"
