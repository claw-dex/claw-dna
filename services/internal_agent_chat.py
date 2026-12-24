#!/usr/bin/env python3
"""
Internal Agent Chat Service
===========================
Headless daemon that hosts a fleet of long-lived `claude_agent_sdk`
sessions, one per registered *internal* agent in
`/agent/memory/agents.json`.

No HTTP surface. Inputs come from the filesystem:

  /agent/messages/internal/<name>/inbox.json              # senders drop envelopes
  /agent/messages/internal/<name>/inbox_history.json      # daemon archives drained
  /agent/memory/chat/<name>/chat_history.json             # turn-by-turn transcript
  /agent/memory/chat/<name>/chat_history_archive.json     # records preserved across clear_chat
  /agent/memory/chat/<name>/<name>.session                # SDK resume id (bare string)

Per-message flow:

  1. Sender appends a `{type:"message", subject, content, reply_to, from,
     timestamp}` envelope to the agent's `inbox.json`.
  2. Sweeper (10 s) sees unread items and pokes the session.
  3. After the current turn (if any) finishes, the session atomically pops
     the inbox, stamps each envelope with a fresh uuid4 `id` +
     `processed_at`, archives them to `inbox_history.json`, and groups
     them by `reply_to`.
  4. Each group becomes one merged user turn into the SDK session. The
     `user` record is appended to `chat_history.json` BEFORE the SDK runs
     so the portal Chat tab can show the inbound prompt immediately.
  5. The assistant's response is appended to `chat_history.json` once the
     SDK turn ends (or an error placeholder on timeout). Both records
     carry the same `source_ids` for correlation.
  6. Outbound delivery is driven by the LLM itself via the per-session
     `mcp__internal_agent_routing__send_reply` MCP tool. The tool's
     description is built from the agent's `outbox_routing_rules` so the
     LLM sees, in-context, which named recipients are valid and what
     each routing scenario means. Two calling modes: `agent=<name>`
     (deliver to that agent's `inbox` from agents.json — `main` is
     reserved and always available) or `message_id=<inbox-id>` (use the
     original message's `reply_to` — fails if absent).

Setup (no port — heartbeat-only liveness):
  uv run python scripts/service_manager.py start internal_agent_chat \\
      -- uv run python services/internal_agent_chat.py
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import queue
import signal
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import json

from envelope import make_from
from shared import (
    atomic_write_json,
    DEAD_SUBPROCESS_HINTS,
    EFFORT_LEVELS,
    FATAL_SDK_ERROR_HINTS,
    INBOX_FILE,
    MESSAGES_DIR,
    append_to_history,
    chat_archive_path,
    chat_history_path,
    ensure_chat_dir,
    load_session_id,
    locked_json_rw,
    migrate_chat_layout,
    normalize_effort,
    normalize_model,
    read_json_file,
    save_session_id,
    sdk_buffer_size_kwargs,
    sdk_effort_kwargs,
    session_path,
    surface_error,
    write_to_inbox,
    write_to_outbox,
)

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Only imported for static analysis — never at runtime at module level.
    # claude_agent_sdk takes ~550 ms to import; the lazy loader below is
    # called only when the service actually connects (i.e., never in tests).
    from claude_agent_sdk import (  # noqa: F401
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        ResultMessage,
        TextBlock,
        create_sdk_mcp_server,
        tool,
    )


_SDK_IMPORT_CACHE: tuple | None = None


def _import_claude_sdk():
    """Lazy-load claude_agent_sdk (~550 ms import) on first real SDK call.

    Result is cached in a module-level variable so repeated calls within the
    same process pay no import overhead after the first invocation.
    """
    global _SDK_IMPORT_CACHE
    if _SDK_IMPORT_CACHE is not None:
        return _SDK_IMPORT_CACHE
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        ResultMessage,
        TextBlock,
        ThinkingBlock,
        ToolUseBlock,
        create_sdk_mcp_server,
        tool,
    )
    from claude_agent_sdk import SystemMessage

    # NOTE: append-only. Every unpack site spells out all positions, so a
    # new symbol goes on the END and each caller gains one more `_`.
    # `SystemMessage` is needed by `_invoke_sdk_once` to read the CLI's
    # task-lifecycle frames (see the run-boundary section below).
    _SDK_IMPORT_CACHE = (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        ResultMessage,
        TextBlock,
        ThinkingBlock,
        ToolUseBlock,
        create_sdk_mcp_server,
        tool,
        SystemMessage,
    )
    return _SDK_IMPORT_CACHE


# --- Paths ---
BASE = Path("/agent")
AGENTS_FILE = BASE / "memory" / "agents.json"
INTERNAL_DIR = MESSAGES_DIR / "internal"
LOG_DIR = BASE / "memory" / "logs"
LOG_FILE = LOG_DIR / "internal_agent_chat.log"
# Global JSONL audit log for operator-driven control-flag actions across
# every internal agent. One JSON object per line; each line carries an
# `agent` field so a single tail/grep can reconstruct the clear-history
# of any agent.
CONTROL_AUDIT_LOG = LOG_DIR / "internal-agent-control-audit.log"
HEARTBEAT_DIR = BASE / "memory" / "heartbeats"
HEARTBEAT_FILE = HEARTBEAT_DIR / "internal_agent_chat.heartbeat"

# --- System prompt sources (mirrors app/chat.py exactly) ---
SYSTEM_MD = Path("/agent/system.md")
CONSTITUTION_MD = Path("/agent/constitution.md")
PORTAL_CONFIG = Path("/agent/memory/portal_config.json")
CLAUDE_SYSTEM_PROMPT_MD = Path("/home/agent/claude-system-prompt.md")

# --- Config ---
SWEEP_SECONDS = 10
TURN_TIMEOUT_SECONDS = (
    900  # safety cap on a single turn (15 min, aligned with heartbeat)
)
INBOX_HISTORY_MAX = 500

# --- Session-start backoff ---
# When an internal-agent session fails to connect, the fleet manager backs
# off exponentially before retrying.  This prevents rapid-fire error spam
# in server_errors.json while the underlying issue is being resolved.
#   first failure  → wait START_BACKOFF_BASE_S (10 s = one sweep tick)
#   second failure → wait 20 s
#   third failure  → wait 40 s  … capped at START_BACKOFF_MAX_S (10 min)
START_BACKOFF_BASE_S: float = float(SWEEP_SECONDS)
START_BACKOFF_MAX_S: float = 600.0
SDK_CONNECT_TIMEOUT = 30
# Reconnect thrash guard — see InternalAgentSession.__init__.
RECONNECT_THRASH_THRESHOLD = 3
RECONNECT_THRASH_WINDOW_S = 60.0
RECONNECT_COOLDOWN_S = 120.0
# How many attempts a single inbox-group turn gets before we give up. The
# extra attempt(s) are only consumed when the SDK error matches a known
# "subprocess died" signature — see `_is_dead_subprocess_error`.
MAX_TURN_ATTEMPTS = 2
# Substrings the Claude SDK surfaces when its Claude Code subprocess has
# been killed (SIGKILL / OOM / pipe closed). When we see these we
# reconnect and retry the turn once with the same session_id. Observed
# emitted by claude-agent-sdk ~0.x — re-validate on SDK upgrades since
# this is a brittle substring match against exception text. The negative
# `exit code: -` prefix matches SIGKILL (-9), SIGTERM (-15), SIGABRT (-6),
# etc. without enumerating each signal individually.
#
# Deliberately excludes the SDK's client-side reader-task failures (see
# `READER_DEATH_HINTS` in shared.py, e.g. "Failed to decode JSON" from a
# `max_buffer_size` overflow). Those mean the *reader* died while the CLI
# subprocess kept running — it may already have executed its tools and
# delivered a reply via `send_reply`, so replaying the prompt would risk
# duplicate side effects. They still get a reconnect, just not a retry:
# `_run_turn_for_group` reconnects for *any* non-None `runner_error` once the
# assistant record is written.
_DEAD_SUBPROCESS_HINTS = DEAD_SUBPROCESS_HINTS


def _is_dead_subprocess_error(msg: str) -> bool:
    if not msg:
        return False
    return any(h in msg for h in _DEAD_SUBPROCESS_HINTS)


def _is_fatal_sdk_error(msg: str) -> bool:
    """True if *msg* means this SDK client can no longer serve turns.

    Superset of `_is_dead_subprocess_error`: also covers the client-side
    reader deaths that need a reconnect but must NOT be retried.
    """
    if not msg:
        return False
    return any(h in msg for h in FATAL_SDK_ERROR_HINTS)


# ---------------------------------------------------------------------------
# Run-boundary detection for background subagent tasks
# ---------------------------------------------------------------------------
# The CLI emits one `result` frame per *turn*, but a run in which the agent
# spawns background subagents (the Task/Agent tool) spans SEVERAL turns:
# each task completion wakes the parent for a continuation turn, and every
# one of those ends in its own `result` frame. So "first result frame" does
# NOT mean "the agent is done".
#
# This service used to `break` on the first ResultMessage. Reproduced on
# 2026-09-04 against claude-agent-sdk 0.2.143, that has three compounding
# consequences:
#
#   1. The assistant record captures only the pre-subagent prologue
#      ("Now launching the remaining 2 verification agents…"), so the agent
#      looks like it stopped mid-task.
#   2. The unread continuation frames pile up in the SDK's receive channel —
#      an anyio memory stream with `max_buffer_size=100`. It pins at 100
#      within ~10s, and `Query._read_messages` then blocks on
#      `_message_send.send()`. That is the SAME task that services
#      `control_request` frames, i.e. every SDK-MCP tool call. The CLI's
#      `send_reply` call is starved and hangs (observed tool-result
#      latencies of 3216s and 13580s) until something resumes reading.
#   3. When the next inbox message finally arrives, `receive_response()`
#      hands the buffered frames of the OLD run to the NEW prompt — a ~10ms
#      "turn" whose text answers the previous request. The transcript then
#      stays permanently off by one.
#
# Operator-visible symptom: "the agent pauses forever waiting for subagents
# and needs a nudge to continue". The nudge is simply whatever resumes
# reading the stream.
#
# Fix: read until the RUN ends, not until the first TURN ends — keep our own
# in-flight-task ledger and only finalize on a result frame with nothing in
# flight. See claude-agent-sdk issue #1088, which fixed the stdin side of
# this same turn/run split. NOTE: the SDK helper this was modelled on
# (`Query._track_task_lifecycle`) is gone as of the pinned 0.1.76 — the
# ledger below is ours to maintain, so re-derive it from the task frames
# themselves rather than looking for an SDK counterpart.
#
# Only delegated agent work is tracked, matching the SDK: a background
# *shell* (`Bash(run_in_background=True)`, `tail -f`) is reported through the
# same frames but may never reach a terminal status, so tracking one would
# hold the turn open indefinitely.
DEFERRING_TASK_TYPES = frozenset({"local_agent", "local_workflow"})
TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "stopped", "killed"})
# Statuses that mean "still working". Used as an allowlist on
# `task_notification`, which is terminal by definition in the SDK
# (`TaskNotificationStatus = completed|failed|stopped`; in-progress updates
# arrive as `task_progress`). Matching non-terminal names rather than
# terminal ones keeps a status this file has never heard of — a future
# "cancelled"/"aborted" — from pinning the task in `inflight` and stalling
# the turn for the whole idle window.
NON_TERMINAL_TASK_STATUSES = frozenset({"running", "pending", "queued", "in_progress"})

# Grace window after a result frame that arrives with no tasks in flight in
# a run that never spawned a subagent. The SDK can still push trailing
# frames 100-1500ms after the result — app/chat.py hit the same thing and
# uses 1.5s.
POST_RESULT_DRAIN_S = 2.0
# Longer window for the same situation in a run that DID spawn subagents.
# The SDK's ledger has a documented hole: a task that settles *before* the
# turn's result frame leaves the set empty at that frame even though a
# continuation turn is still coming. Wait long enough to see it arrive.
POST_TASK_DRAIN_S = 30.0
# Floor only. `_drain_windows` scales the post-task window with the agent's
# turn timeout: after subagent work the parent can spend a long time
# thinking or reading files before its first continuation frame, and a flat
# 30s of silence cut that continuation off and discarded its answer. A
# long-running agent (large `timeout_seconds`) gets a proportionally longer
# window; the cost is only paid at the end of a run that really is over.
POST_TASK_DRAIN_FRACTION = 0.1
# Share of the turn budget any single drain window may occupy. See
# `_drain_windows` — a window sized at the full budget can never elapse
# before the outer turn timeout fires.
DRAIN_WINDOW_BUDGET_FRACTION = 0.5
# Hard stop for "tasks in flight but the stream has gone completely
# silent". A dropped task notification (seen once CLI-side: a notification
# enqueued while the parent was mid-turn was REMOVEd instead of delivered)
# would otherwise hold the turn open until the full turn timeout and then
# discard all its text. Finalizing with the output collected so far is the
# better failure mode.
INFLIGHT_IDLE_TIMEOUT_S = 300.0
# Cap on frames discarded by `_flush_stale_stream` in one pass, so a
# pathological backlog cannot spin the drain loop forever.
STALE_FLUSH_MAX_FRAMES = 1000
# Per-frame and total windows for `_flush_stale_stream`, matched to its real
# sibling `app/chat.py::_async_drain` (per-frame `min(0.2, remaining)`,
# 2.0s total). The original 50ms per-frame window returned before frames
# arriving 100-1500ms apart had landed, so they stayed in the SDK's anyio
# channel for the next turn's iterator to pick up — the exact off-by-one
# this flush exists to prevent. NOT app/chat.py's 1.5s in-turn post-result
# drain: that is a different job, and paying it on every turn start would
# add 1.5s of latency to each turn.
STALE_FLUSH_FRAME_WAIT_S = 0.2
STALE_FLUSH_TOTAL_S = 2.0


def _apply_task_lifecycle(msg, inflight: set) -> bool:
    """Fold one `system` task-lifecycle frame into *inflight* (mutated).

    ``task_started`` marks a delegated agent task in flight, and either a
    ``task_notification`` or a ``task_updated`` patch with a terminal status
    clears it. Terminal completion can arrive as either frame, so both are
    handled, and `discard` keeps the pair idempotent.

    Modelled on the SDK's own ledger, which no longer exists as a named
    helper in the pinned 0.1.76 — this reads the frames directly instead.

    Returns True iff this frame started a NEW agent task — the caller reads
    that as "the run is not over after all".
    """
    subtype = getattr(msg, "subtype", None)
    data = getattr(msg, "data", None)
    if not isinstance(data, dict):
        data = {}
    # The typed subclasses (TaskStartedMessage etc.) expose these as real
    # attributes; the base SystemMessage only carries the raw `data` payload.
    task_id = getattr(msg, "task_id", None) or data.get("task_id")
    if not task_id:
        return False
    if subtype == "task_started":
        task_type = getattr(msg, "task_type", None) or data.get("task_type")
        if task_type in DEFERRING_TASK_TYPES:
            inflight.add(task_id)
            return True
    elif subtype == "task_notification":
        status = getattr(msg, "status", None) or data.get("status")
        # Default is DISCARD — including for a missing or unrecognised
        # status. Only an explicitly non-terminal status keeps the task
        # tracked; see NON_TERMINAL_TASK_STATUSES for why it is an
        # allowlist rather than a TERMINAL_TASK_STATUSES membership test.
        if status not in NON_TERMINAL_TASK_STATUSES:
            inflight.discard(task_id)
    elif subtype == "task_updated":
        patch = getattr(msg, "patch", None) or data.get("patch")
        status = patch.get("status") if isinstance(patch, dict) else None
        if status in TERMINAL_TASK_STATUSES:
            inflight.discard(task_id)
    return False


# System-prompt history selection: include every chat record from the last
# CHAT_HISTORY_RECENT_HOURS regardless of count; if none qualify, fall back
# to the most recent CHAT_HISTORY_SOFT_LIMIT records, extending the window
# by one entry at either end so a user/assistant pair is never split.
CHAT_HISTORY_RECENT_HOURS = 24
CHAT_HISTORY_SOFT_LIMIT = 20

# Hard character budget for the inlined chat-history block. The whole
# system prompt (this history plus system.md/constitution.md/agent-specific
# text) is passed to the bundled `claude` CLI as a single `--system-prompt`
# argument. Linux caps any single exec() argument at MAX_ARG_STRLEN (128KiB)
# regardless of the combined ARG_MAX — a burst of large messages within the
# CHAT_HISTORY_RECENT_HOURS window (e.g. a chatty PR review agent) can push
# a single record set past that limit with no warning, and `claude` then
# fails to launch at all with "OSError: [Errno 7] Argument list too long"
# (observed for myspec-reviewer, cycle 8686). Keep well under the limit to
# leave headroom for the rest of the prompt.
CHAT_HISTORY_MAX_CHARS = 40_000
# Per-record rendering overhead the budget must account for on top of the
# content itself: `"**" + role + "**: "` (6 bytes around the role) plus the
# newline `_build_system_prompt` joins records with. Counting one newline
# per record rather than N-1 is deliberately conservative.
_HISTORY_RECORD_OVERHEAD = 7
# Appended to the content of a single record that is over budget on its own.
_HISTORY_TRUNCATION_MARKER = "… [truncated]"

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Snippet length written to the turn-timeout inbox notification.  Long enough
# to identify the task (e.g., a PR URL), short enough to keep envelopes tidy.
_TIMEOUT_SNIPPET_LEN = 300


def _notify_main_inbox_on_timeout(
    agent_name: str,
    ids: list[str],
    prompt_snippet: str,
    timeout_seconds: int,
) -> None:
    """Write a turn-timeout notification to the main agent's inbox.

    Called when an internal-agent SDK turn exceeds TURN_TIMEOUT_SECONDS.
    The notification lets the next heartbeat see what was being processed and
    decide whether to re-queue the task or escalate to the user.

    Errors are swallowed — a notification failure must never crash the turn
    handler itself.
    """
    snippet = (prompt_snippet or "").strip()
    if len(snippet) > _TIMEOUT_SNIPPET_LEN:
        snippet = snippet[:_TIMEOUT_SNIPPET_LEN] + "…"
    envelope: dict = {
        "type": "message",
        "source": "internal_agent_chat",
        "subject": f"[{agent_name}] turn timed out after {timeout_seconds}s",
        "content": (
            f"Internal agent '{agent_name}' did not complete its turn within "
            f"{timeout_seconds}s.\n"
            f"Message IDs: {', '.join(ids)}\n"
            f"Task snippet: {snippet!r}\n\n"
            "The task was not completed. Consider re-queuing the review or "
            "escalating to the user if this is a time-sensitive task."
        ),
        "agent": agent_name,
        "timed_out_ids": ids,
        "timestamp": _now_iso(),
    }
    write_to_inbox([envelope], inbox_file=INBOX_FILE, dedup=False)


def _notify_main_inbox_on_failure(
    agent_name: str, ids: list[str], prompt_snippet: str, reason: str
) -> None:
    """Tell the main agent that a task was taken from the inbox but failed.

    The task is not retried here: the turn may already have done part of it.
    """
    snippet = (prompt_snippet or "").strip()
    if len(snippet) > _TIMEOUT_SNIPPET_LEN:
        snippet = snippet[:_TIMEOUT_SNIPPET_LEN] + "…"
    envelope: dict = {
        "type": "message",
        "source": "internal_agent_chat",
        "subject": f"[{agent_name}] task not completed",
        "content": (
            f"Internal agent '{agent_name}' did not complete a task: "
            f"{reason[:_TIMEOUT_SNIPPET_LEN]}\n"
            f"Message IDs: {', '.join(ids)}\n"
            f"Task snippet: {snippet!r}\n\n"
            "It may be partly done. Check before sending it again, or tell the "
            "user if the cause needs them (for example a usage limit)."
        ),
        "agent": agent_name,
        "failed_ids": ids,
        "timestamp": _now_iso(),
    }
    if not write_to_inbox([envelope], inbox_file=INBOX_FILE, dedup=False):
        log.warning("[%s] failed to notify main inbox of a failed task", agent_name)


def _is_task(msg) -> bool:
    """True for the inbox entries an internal agent works on."""
    return isinstance(msg, dict) and msg.get("type") in ("message", "goal")


def _group_key(msg: dict) -> str:
    """Messages with the same reply_to are answered in one turn."""
    reply_to = msg.get("reply_to")
    return str(reply_to) if reply_to else "__none__"


def _agent_dir(name: str) -> Path:
    return INTERNAL_DIR / name


def _inbox_path(name: str) -> Path:
    return _agent_dir(name) / "inbox.json"


def _in_flight_path(name: str) -> Path:
    """The task being worked on. Left behind only when a turn was cut off."""
    return _agent_dir(name) / "in_flight.json"


def _inbox_history_path(name: str) -> Path:
    return _agent_dir(name) / "inbox_history.json"


# Chat-side helpers (history / archive / session sidecar) are thin
# wrappers around the canonical `services.shared` paths so tests can keep
# using `iac._chat_history_path(name)` style access. The actual files
# live under `/agent/memory/chat/<name>/` — see CHAT_DIR in shared.py.
def _chat_history_path(name: str) -> Path:
    return chat_history_path(name)


def _chat_archive_path(name: str) -> Path:
    """Append-only archive of chat records preserved across `clear_chat`.

    Every `clear_chat` op moves the live `chat_history.json` contents into
    this file *before* truncation, so cleared turns are recoverable. Like
    `chat_history.json`, this file is never truncated by the daemon.
    """
    return chat_archive_path(name)


def _session_path(name: str) -> Path:
    return session_path(name)


# Operator-driven clears are encoded as boolean flags inside the agent's
# entry in agents.json under the `control` key, e.g.:
#     {"name": "planner", "type": "internal", ...,
#      "control": {"clear_chat": true, "clear_session": true}}
# The daemon consumes a flag by performing the requested op and then
# removing that key (and the empty `control` dict) under the
# agents.json file lock. This avoids a parallel sentinel-file channel
# and reuses the registry the daemon already polls every sweep tick.
CONTROL_FIELD = "control"
CONTROL_CLEAR_CHAT = "clear_chat"
CONTROL_CLEAR_SESSION = "clear_session"


def _ensure_agent_files(name: str) -> None:
    # Inbox files stay under /agent/messages/internal/<name>/.
    d = _agent_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    for f in (_inbox_path(name), _inbox_history_path(name)):
        if not f.exists():
            f.write_text("[]")
    # Chat files (history, archive, .session) live under
    # /agent/memory/chat/<name>/ — see CHAT_DIR in shared.py. A failure
    # here would leave the agent half-registered (inbox present, chat
    # missing); surface it loudly and re-raise so the caller can decide
    # whether to retry or roll back.
    try:
        ensure_chat_dir(name)
    except OSError as exc:
        log.error(
            "[%s] could not create chat dir %s: %s",
            name,
            chat_history_path(name).parent,
            exc,
        )
        surface_error(
            "internal_agent_chat",
            "ensure_chat_dir failed for " + name + ": " + str(exc),
            context="ensure_agent_files:" + name,
        )
        raise


def _archive_chat_history(name: str) -> tuple[bool, int, str | None]:
    """Atomically move the live chat_history.json contents into the
    archive.

    Steps, in order:
      1. Under the source file lock: capture the records and truncate
         `chat_history.json` to ``[]`` in a single read-modify-write so
         no record can be appended between read and clear (TOCTOU-safe).
         If the on-disk content is not a JSON list (corrupted /
         hand-edited), the truncation is REFUSED and the original bytes
         are preserved so the operator can intervene.
      2. Under the destination file lock: append the captured records
         to `chat_history_archive.json` (append-only, unbounded).
      3. On archive-write failure, restore the captured records to the
         source file under its lock so the live state is recovered.

    Returns ``(ok, archived_count, error_message)``. Caller truncates
    nothing else: the truncate is part of the swap.
    """
    src = _chat_history_path(name)
    dst = _chat_archive_path(name)

    captured: dict = {"records": None, "error": None}

    def _swap(items):
        if not isinstance(items, list):
            captured["error"] = "chat_history.json is not a JSON list"
            # Refuse the truncate — leave the file untouched.
            return items
        captured["records"] = list(items)
        return []

    if not locked_json_rw(_swap, json_file=src, default=[]):
        return False, 0, "locked_json_rw on chat_history failed"
    if captured["error"] is not None:
        return False, 0, captured["error"]

    records = captured["records"] or []
    if not records:
        return True, 0, None

    def _append(items):
        if not isinstance(items, list):
            items = []
        items.extend(records)
        return items

    if locked_json_rw(_append, json_file=dst, default=[]):
        return True, len(records), None

    # Archive write failed — put the captured records back in the live
    # file so we don't leave the operator with truncated, unarchived data.
    def _restore(items):
        if not isinstance(items, list):
            items = []
        # Prepend the captured records ahead of anything that landed
        # between the swap and the rollback (defensive — same-task usage
        # makes this case unlikely).
        return list(records) + items

    locked_json_rw(_restore, json_file=src, default=[])
    return False, 0, "locked_json_rw on archive failed (records restored to live file)"


def _append_audit_entry(name: str, entry: dict) -> None:
    """Append one JSONL line to the global control-audit log.

    Each line is a JSON object with the agent name merged in as the
    leading `agent` field, so a single tail/grep over
    ``CONTROL_AUDIT_LOG`` reconstructs every clear action across every
    agent. The append is serialized via a sidecar `.lock` flock and the
    file is opened in O_APPEND mode so concurrent writers stay
    line-aligned.

    Best-effort: a failure is logged but never raised, so an audit-write
    glitch cannot abort the operator action it is recording.
    """
    record = {"agent": name, **entry}
    line = json.dumps(record, separators=(",", ":")) + "\n"
    try:
        CONTROL_AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        lock_path = str(CONTROL_AUDIT_LOG) + ".lock"
        with open(lock_path, "a+") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            try:
                with open(CONTROL_AUDIT_LOG, "a", encoding="utf-8") as f:
                    f.write(line)
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
    except Exception as exc:
        log.warning("[%s] control-audit append raised: %s", name, exc)


def _load_agents() -> list:
    return read_json_file(AGENTS_FILE, default=[])


def _internal_agents(agents: list) -> dict:
    """Return {name: cfg} for every active type=internal entry."""
    out: dict = {}
    for a in agents:
        if not isinstance(a, dict):
            continue
        if a.get("type") != "internal":
            continue
        name = a.get("name")
        if not isinstance(name, str) or not name:
            continue
        if a.get("status") == "deactivated":
            continue
        out[name] = a
    return out


def _parse_chat_ts(msg: dict) -> datetime | None:
    raw = msg.get("ts")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _select_history_for_prompt(chat_history: list) -> list:
    """Pick which chat records to inline into the system prompt.

    Rule: include every record from the last CHAT_HISTORY_RECENT_HOURS,
    regardless of count. If none qualify, fall back to the trailing
    CHAT_HISTORY_SOFT_LIMIT records. Then extend the window by one entry
    at either end so a user/assistant turn pair (same `source_ids`) is
    never split — keeps assistant replies attached to their prompts even
    if doing so exceeds the soft limit.
    """
    n = len(chat_history)
    if n == 0:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=CHAT_HISTORY_RECENT_HOURS)
    recent_idx = []
    for i, m in enumerate(chat_history):
        if not isinstance(m, dict):
            continue
        ts = _parse_chat_ts(m)
        if ts is not None and ts >= cutoff:
            recent_idx.append(i)
    if recent_idx:
        start, end = recent_idx[0], recent_idx[-1]
    else:
        start = max(0, n - CHAT_HISTORY_SOFT_LIMIT)
        end = n - 1

    first = chat_history[start] if isinstance(chat_history[start], dict) else {}
    if (
        first.get("role") == "assistant"
        and start > 0
        and isinstance(chat_history[start - 1], dict)
        and chat_history[start - 1].get("role") == "user"
        and chat_history[start - 1].get("source_ids") == first.get("source_ids")
    ):
        start -= 1

    last = chat_history[end] if isinstance(chat_history[end], dict) else {}
    if (
        last.get("role") == "user"
        and end + 1 < n
        and isinstance(chat_history[end + 1], dict)
        and chat_history[end + 1].get("role") == "assistant"
        and chat_history[end + 1].get("source_ids") == last.get("source_ids")
    ):
        end += 1

    selected = [m for m in chat_history[start : end + 1] if isinstance(m, dict)]
    return _cap_history_chars(selected, CHAT_HISTORY_MAX_CHARS)


def _utf8_len(s: str) -> int:
    """UTF-8 byte length. MAX_ARG_STRLEN is a *byte* limit, so counting
    characters would under-count non-ASCII content by up to 4x."""
    return len(s.encode("utf-8"))


def _history_record_chars(m: dict) -> int:
    """Bytes one record contributes, matching how `_build_system_prompt`
    renders it: ``"**<role>**: <content>"`` plus the joining newline."""
    role = str(m.get("role", "unknown"))
    content = str(m.get("content", ""))
    return _utf8_len(role) + _utf8_len(content) + _HISTORY_RECORD_OVERHEAD


def _cap_history_chars(selected: list, max_chars: int) -> list:
    """Trim history until the rendered block fits `max_chars` UTF-8 bytes.

    Prevents the `<previous_chat_history>` block from growing past the
    kernel's per-argument exec() limit (see `CHAT_HISTORY_MAX_CHARS`).
    Drops the oldest records first; if the single most recent record is
    still over budget on its own, its content is truncated rather than
    dropped — keeping it whole is what let one chatty reply push
    `--system-prompt` past MAX_ARG_STRLEN and fail the CLI launch with
    `OSError: [Errno 7] Argument list too long`.
    """
    if not selected:
        return selected
    total = sum(_history_record_chars(m) for m in selected)
    while len(selected) > 1 and total > max_chars:
        dropped = selected.pop(0)
        total -= _history_record_chars(dropped)
    if total > max_chars:
        # One oversized record left. Copy before editing — `selected` holds
        # references into the caller's chat_history.
        last = dict(selected[-1])
        content = str(last.get("content", ""))
        overhead = _history_record_chars(last) - _utf8_len(content)
        keep = max(0, max_chars - overhead - _utf8_len(_HISTORY_TRUNCATION_MARKER))
        if keep <= 0:
            # Budget too small to hold even the marker — drop the content
            # rather than emit a record that is still over budget.
            last["content"] = ""
        else:
            # Slice by BYTES and discard any partial trailing code point,
            # so a multi-byte character is never cut in half.
            truncated = content.encode("utf-8")[:keep].decode("utf-8", "ignore")
            last["content"] = truncated + _HISTORY_TRUNCATION_MARKER
        selected[-1] = last
    return selected


def _build_system_prompt(
    chat_history: list | None = None, custom_appendix: str = ""
) -> str:
    """Build system prompt — kept in lock-step with `app/chat.py:_build_system_prompt`.

    The first three sections (`agent_system_prompt`, `agent_constitution`,
    `public_url`) match `heartbeat.sh`'s `build_system_prompt` byte-for-byte
    in tag names and order, so all three entry points (heartbeat shell agent,
    chat tab, internal-agent daemon) hand the SDK an identically-shaped
    header. After those, the chat tab and the internal-agent daemon append
    `<previous_chat_history>` and `<claude_system_prompt>`. The internal-
    agent daemon additionally appends a final `<internal_agent_system_prompt>`
    section carrying the agent-specific text from agents.json — the only
    customization we expose for internal agents.
    """
    parts: list[str] = []
    if SYSTEM_MD.exists():
        parts.append("<agent_system_prompt>")
        parts.append(SYSTEM_MD.read_text())
        parts.append("</agent_system_prompt>")
    if CONSTITUTION_MD.exists():
        parts.append("<agent_constitution>")
        parts.append(CONSTITUTION_MD.read_text())
        parts.append("</agent_constitution>")
    if PORTAL_CONFIG.exists():
        try:
            cfg = json.loads(PORTAL_CONFIG.read_text())
            public_url = cfg.get("public_url", "")
            if public_url:
                parts.append("<public_url>")
                parts.append("This agent is accessible at: " + public_url)
                parts.append(
                    "When sharing links with the user (portal, file explorer, "
                    "workspace files, generated reports), use this public URL "
                    "as the base instead of localhost:8080. For example:\n"
                    "- Portal: " + public_url + "/app/\n"
                    "- Static Web: "
                    + public_url
                    + "/web/ (static files from /agent/web/)\n"
                    "- File Explorer: "
                    + public_url
                    + "/_/agent/ (only files under /agent/)\n"
                    "- Workspace files: "
                    + public_url
                    + "/_/agent/workspace/path/to/<filename>"
                )
                parts.append(
                    "Note: For internal operations (curl, health checks, Caddy "
                    "admin API), continue using localhost."
                )
                parts.append("</public_url>")
        except (json.JSONDecodeError, OSError):
            pass
    if CLAUDE_SYSTEM_PROMPT_MD.exists():
        parts.append("<claude_system_prompt>")
        parts.append(CLAUDE_SYSTEM_PROMPT_MD.read_text())
        parts.append("</claude_system_prompt>")
    if custom_appendix:
        parts.append("<internal_agent_system_prompt>")
        parts.append(custom_appendix)
        parts.append("</internal_agent_system_prompt>")
    if chat_history:
        selected = _select_history_for_prompt(chat_history)
        if selected:
            parts.append("<previous_chat_history>")
            parts.append(
                "Below is the conversation history from the previous session. "
                "Use it for context."
            )
            for msg in selected:
                role = msg.get("role", "unknown")
                content = msg.get("content", "")
                parts.append("**" + str(role) + "**: " + str(content))
            parts.append("</previous_chat_history>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# send_reply tool — the only outbound channel for an internal agent.
# ---------------------------------------------------------------------------

# Reserved target name; never a registered agent.
MAIN_AGENT = "main"

# MCP server / tool naming. The LLM-visible tool name is
# `mcp__<server>__<tool>`.
ROUTING_MCP_SERVER = "internal_agent_routing"
SEND_REPLY_TOOL = "send_reply"
SEND_REPLY_TOOL_FQN = "mcp__" + ROUTING_MCP_SERVER + "__" + SEND_REPLY_TOOL

# Allowed envelope types an internal agent is permitted to *synthesize*
# (i.e. write via send_reply). Internal agents may RECEIVE both `message`
# and `goal` entries from their inbox (see _pop_and_group_inbox), but they
# may not synthesize `goal` / `message` / `event` themselves — those types
# are reserved for users / schedulers / webhooks respectively.
_ALLOWED_REPLY_TYPES = (
    "agent_response",
    "agent_needs_human",
    "agent_error",
    "agent_info",
)
# Source value the daemon stamps on every outbound reply. Matches the
# `source` enum from the inbox.json schema.
_REPLY_SOURCE = "internal_agent"

# Explicit JSON Schema for the send_reply tool's arguments.
#
# NOTE: the {"name": type} shorthand form of input_schema (see
# claude_agent_sdk._build_input_schema) marks EVERY listed key as
# "required" in the wire JSON Schema, with no way to opt a field out.
# `agent`/`message_id` are a mutually-exclusive *optional* pair (the
# handler enforces "exactly one of the two", not "both required") and
# `priority` is genuinely optional — using the shorthand here previously
# forced callers to pass `message_id: ""` as a workaround just to satisfy
# the schema's required-property check, a self-contradictory tool contract
# (see memory/dream/learnings/
# internal-agent-chat-send-reply-schema-contradiction.md). This explicit
# dict is passed straight through by `_build_input_schema` (it already has
# top-level "type"/"properties" keys), so only the two fields the handler
# truly always requires (`type`, `content`) are marked required.
SEND_REPLY_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "agent": {"type": "string"},
        "message_id": {"type": "string"},
        "type": {"type": "string"},
        "content": {"type": "string"},
        "priority": {"type": "integer"},
    },
    "required": ["type", "content"],
}


def _routing_rules(cfg: dict) -> list:
    rules = cfg.get("outbox_routing_rules")
    return rules if isinstance(rules, list) else []


def _allowed_agent_names(cfg: dict) -> list[str]:
    """Names the LLM may pass as `agent=...` to send_reply.

    Always includes MAIN_AGENT plus any `agent` listed in the rules
    (deduped, order-preserving).
    """
    seen: dict[str, None] = {MAIN_AGENT: None}
    for rule in _routing_rules(cfg):
        if not isinstance(rule, dict):
            continue
        nm = rule.get("agent")
        if isinstance(nm, str) and nm and nm not in seen:
            seen[nm] = None
    return list(seen.keys())


def _build_tool_description(cfg: dict) -> str:
    """Compose the per-agent description shown to the LLM for send_reply.

    The skeleton explains the two calling modes; then we append one bullet
    per routing rule (description + agent) so the LLM knows which named
    agent to choose for each scenario.
    """
    lines = [
        "Send a reply message into another agent's inbox.json. Use this "
        "tool to hand work off, return results, ask for help, or report "
        "errors — it is the ONLY way for you to deliver outbound messages.",
        "",
        "Two ways to address the recipient — exactly ONE of `agent` or "
        "`message_id` must be provided:",
        "",
        "1. agent=<name> — deliver directly to that agent's inbox. Valid "
        "names are 'main' (the main agent) plus the names listed below.",
        "2. message_id=<inbox-id> — reply to a specific inbound message "
        "(the id you saw in its [from=... id=<id>] header). The reply is "
        "sent to that message's `reply_to` path. Fails if the original "
        "message had no reply_to.",
        "",
        "Required arguments:",
        "- type: one of "
        + ", ".join(repr(t) for t in _ALLOWED_REPLY_TYPES)
        + ". Use 'agent_response' for normal results, 'agent_needs_human' "
        "when blocked and a human must intervene, 'agent_error' for an "
        "unrecoverable failure, 'agent_info' for unsolicited status.",
        "- content: the full message body (non-empty string). Include any "
        "subject/headline as the first line of `content` — there is no "
        "separate subject field.",
        "",
        "Optional argument:",
        "- priority: integer 1-5 (lower = more urgent). Omit if unsure.",
        "",
        "The daemon stamps `timestamp`, `source` ('internal_agent'), and "
        "`reply_to` (your own inbox) on every delivered envelope. "
        "`received_at` is stamped at the moment the envelope is written "
        "into the target inbox.json.",
    ]
    rules = _routing_rules(cfg)
    if rules:
        lines.append("")
        lines.append("Routing scenarios for `agent=<name>`:")
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            nm = str(rule.get("agent") or "").strip()
            desc = str(rule.get("description") or "").strip()
            if not nm:
                continue
            if desc:
                lines.append("- agent=" + nm + " — " + desc)
            else:
                lines.append("- agent=" + nm)
    else:
        lines.append("")
        lines.append(
            "(No routing rules configured for this agent; `agent=main` is "
            "always available, otherwise prefer `message_id`.)"
        )
    return "\n".join(lines)


def _resolve_agent_inbox(name: str) -> Path | None:
    """Map an agent name to its inbox path via agents.json.

    `main` always resolves to `shared.INBOX_FILE`. For any other name,
    look up the agents.json entry and use its `inbox` field. Returns
    None if the name is unknown or the entry has no `inbox`.
    """
    if name == MAIN_AGENT:
        return INBOX_FILE
    for a in _load_agents():
        if not isinstance(a, dict):
            continue
        if a.get("name") != name:
            continue
        inbox = a.get("inbox")
        if isinstance(inbox, str) and inbox:
            return Path(inbox)
        return None
    return None


def _safe_target_path(target: Path) -> bool:
    """True iff *target* is inside MESSAGES_DIR and named inbox.json."""
    try:
        target.resolve().relative_to(MESSAGES_DIR.resolve())
    except ValueError:
        return False
    return target.name == "inbox.json"


def _lookup_inbox_history_reply_to(self_name: str, message_id: str) -> str | None:
    history = read_json_file(_inbox_history_path(self_name), default=[])
    for m in history:
        if isinstance(m, dict) and m.get("id") == message_id:
            rt = m.get("reply_to")
            if isinstance(rt, str) and rt.strip():
                return rt.strip()
            return None
    return None


def _build_send_reply_handler(session_name: str, cfg: dict):
    """Build the bare async send_reply closure for a session.

    Returned separately from the MCP-server wrapper so unit tests can
    invoke it directly without spinning up MCP plumbing.
    """
    allowed_names = set(_allowed_agent_names(cfg))

    async def send_reply(args):  # noqa: ANN001  (SDK signature)
        args = args or {}
        agent_name = (args.get("agent") or "").strip()
        message_id = (args.get("message_id") or "").strip()
        msg_type = (args.get("type") or "").strip()
        content = args.get("content") or ""
        priority = args.get("priority")

        def _err(msg: str):
            return {
                "content": [{"type": "text", "text": "send_reply error: " + msg}],
                "is_error": True,
            }

        if bool(agent_name) == bool(message_id):
            return _err("provide exactly one of `agent` or `message_id`")
        if not msg_type:
            return _err("`type` is required")
        if msg_type not in _ALLOWED_REPLY_TYPES:
            return _err(
                "invalid type "
                + repr(msg_type)
                + "; must be one of "
                + str(list(_ALLOWED_REPLY_TYPES))
            )
        if not isinstance(content, str) or not content.strip():
            return _err("`content` must be a non-empty string")
        if priority is not None:
            if not isinstance(priority, int) or isinstance(priority, bool):
                return _err("`priority` must be an integer if provided")
            if priority < 1 or priority > 5:
                return _err("`priority` must be between 1 and 5")

        # Resolve target inbox
        if agent_name:
            if agent_name not in allowed_names:
                return _err(
                    "agent "
                    + repr(agent_name)
                    + " is not allowed; valid names: "
                    + str(sorted(allowed_names))
                )
            target = _resolve_agent_inbox(agent_name)
            if target is None:
                return _err(
                    "agent "
                    + repr(agent_name)
                    + " is not registered or has no `inbox` in agents.json"
                )
        else:
            reply_to = _lookup_inbox_history_reply_to(session_name, message_id)
            if reply_to is None:
                return _err(
                    "message_id "
                    + repr(message_id)
                    + " not found in inbox_history, or its `reply_to` is empty"
                )
            target = (BASE / reply_to.lstrip("/")).resolve()

        if not _safe_target_path(target):
            return _err(
                "delivery target must live under "
                + str(MESSAGES_DIR)
                + " and be named inbox.json: got "
                + str(target)
            )

        # Self-talk guard
        if target.resolve() == _inbox_path(session_name).resolve():
            return _err("cannot send a reply to your own inbox")

        # Schema per /agent/messages inbox.json spec: required fields are
        # type, content, timestamp, received_at, source. reply_to is
        # always set to THIS internal agent's own inbox so the recipient
        # can reply back via its own send_reply (or write_to_inbox).
        # `received_at` is intentionally NOT set here — it is stamped at
        # the moment the envelope is appended to the target file (see
        # below), so the timestamp reflects when the entry actually
        # landed in the recipient's inbox, not when send_reply was
        # invoked.
        envelope = {
            "type": msg_type,
            "content": content,
            "timestamp": _now_iso(),
            # Structured sender identity (matches external_agent_api forwards):
            # this internal peer is the sender (source); transport="polling_script"
            # — the daemon polls per-agent inboxes and forwards the reply. No
            # channel — replies route back via reply_to / reply_to_id.
            "from": make_from(
                _REPLY_SOURCE, transport="polling_script", handle=session_name
            ),
            "reply_to": "messages/internal/" + session_name + "/inbox.json",
        }
        # When the reply is addressed to a specific inbound message, stamp
        # `reply_to_id` so the recipient (e.g. the main agent's polling step)
        # can correlate this reply back to the originating delegated message.
        if message_id:
            envelope["reply_to_id"] = message_id
        if priority is not None:
            envelope["priority"] = priority

        # Main inbox uses shared.write_to_inbox so the heartbeat agent
        # picks the entry up exactly like every other source.
        # write_to_inbox stamps `received_at` itself at the moment of
        # write (services/shared.py:142-144).
        if target.resolve() == INBOX_FILE.resolve():
            ok = write_to_inbox([envelope], inbox_file=INBOX_FILE, dedup=False)
            if not ok:
                return _err("write_to_inbox failed; see service logs")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)

            def _rw(items):
                if not isinstance(items, list):
                    items = []
                # Stamp received_at at the moment of the actual write,
                # mirroring shared.write_to_inbox's behaviour for the
                # main inbox.
                envelope["received_at"] = _now_iso()
                items.append(envelope)
                return items

            if not locked_json_rw(_rw, json_file=target, default=[]):
                return _err("locked_json_rw failed; see service logs")

        # Mirror agent_needs_human and agent_response into the main outbox so
        # the existing human-notification channels (Telegram / Slack / etc.)
        # and the main agent pick them up.  agent_error and agent_info are
        # delivered to the target inbox only.  The primary delivery has already
        # succeeded; a failed mirror is surfaced but does NOT fail the tool call.
        #
        # The mirror keeps the agent's own type with the `agent_` prefix
        # stripped, rather than flattening both to needs_human.  The bridges
        # forward every outbox entry regardless of type, so delivery is the
        # same either way — but the type drives the badge: `needs_human`
        # renders as "🚨 ACTION REQUIRED" and is counted by Telegram's
        # /outbox as needing attention.  Completed work is not action-required.
        #
        # This goes further than external_agent_api.py:732-746, which mirrors
        # needs_human only and does not mirror responses at all.
        _MIRROR_TYPE_MAP = {
            "agent_needs_human": "needs_human",
            "agent_response": "response",
        }
        mirrored = False
        if msg_type in _MIRROR_TYPE_MAP:
            outbox_type = _MIRROR_TYPE_MAP[msg_type]
            mirror_env = {
                "type": outbox_type,
                "subject": "[from internal agent " + session_name + "]",
                "content": ("[from internal agent " + session_name + "] " + content),
                "timestamp": envelope["timestamp"],
            }
            if write_to_outbox([mirror_env]):
                mirrored = True
            else:
                log.warning(
                    "[%s] write_to_outbox failed for %s mirror",
                    session_name,
                    outbox_type,
                )
                surface_error(
                    "internal_agent_chat",
                    "write_to_outbox failed for " + outbox_type + " mirror",
                    context=session_name,
                )

        text = "Delivered " + msg_type + " to " + str(target)
        if mirrored:
            text += " (and mirrored to main outbox for human notification)"
        return {"content": [{"type": "text", "text": text}]}

    return send_reply


def _build_send_reply_server(session_name: str, cfg: dict):
    """Create an in-process MCP server exposing `send_reply` for one session.

    The tool's description is built from the agent's outbox_routing_rules
    so the LLM sees, in-context, which named agents it may target and
    when each is appropriate. The handler closes over `session_name` so
    self-talk and message_id lookups resolve against the right agent.
    """
    _, _, _, _, _, _, _, create_sdk_mcp_server, tool, _ = _import_claude_sdk()
    description = _build_tool_description(cfg)
    handler = _build_send_reply_handler(session_name, cfg)
    decorated = tool(SEND_REPLY_TOOL, description, SEND_REPLY_INPUT_SCHEMA)(handler)
    return create_sdk_mcp_server(ROUTING_MCP_SERVER, tools=[decorated])


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------


class InternalAgentSession:
    """Long-lived ClaudeSDKClient bound to one internal agent.

    Lifecycle is single-threaded inside a dedicated asyncio loop running
    on its own daemon thread. Public methods are thread-safe and just
    schedule coroutines onto that loop.
    """

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg

        # Per-agent turn timeout — agents that run long tasks (e.g. E2E QA
        # flows) can override the global TURN_TIMEOUT_SECONDS by setting
        # "timeout_seconds" in their agents.json entry.
        raw_timeout = cfg.get("timeout_seconds")
        self._turn_timeout: int = (
            int(raw_timeout)
            if isinstance(raw_timeout, (int, float)) and raw_timeout > 0
            else TURN_TIMEOUT_SECONDS
        )

        self._loop: asyncio.AbstractEventLoop | None = None
        self._sdk: ClaudeSDKClient | None = None
        self._thread = threading.Thread(
            target=self._run_loop, name="iac-" + name, daemon=True
        )
        self._ready = threading.Event()
        self._error: Exception | None = None
        # Set when `_invoke_sdk_once` reconnects on its own during the
        # stale-frame flush; read by `_run_turn_for_group` so one turn never
        # spends two entries from the reconnect thrash budget.
        self._reconnected_this_turn = False
        self._stop_event = threading.Event()

        self._lock = threading.Lock()
        self._busy = False
        self._pending_drain = threading.Event()

        self._session_id: str | None = self._load_session_id()
        self._chat_history: list = read_json_file(_chat_history_path(name), default=[])

        # Reconnect thrash guard: if the SDK subprocess keeps dying we don't
        # want to spin up new ones every drain tick (each spawn burns
        # resources and produces an identical [error] record). After
        # `RECONNECT_THRASH_THRESHOLD` reconnects within
        # `RECONNECT_THRASH_WINDOW_S` seconds, drains pause until
        # `_reconnect_cooldown_until`. Operators see one surface_error per
        # cooldown rather than a flood.
        self._recent_reconnects: list[float] = []
        self._reconnect_cooldown_until: float = 0.0

    # ── boot / shutdown ────────────────────────────────────────

    def start(self) -> None:
        _ensure_agent_files(self.name)
        self._thread.start()
        if not self._ready.wait(timeout=SDK_CONNECT_TIMEOUT):
            raise TimeoutError(
                "SDK for internal agent '" + self.name + "' did not connect in time"
            )
        if self._error is not None:
            raise self._error

    def stop(self) -> None:
        # Set the stop flag, wake the worker, and let _run_loop exit
        # naturally — it will await sdk.disconnect() and finalize the
        # loop. Only force-stop the loop if the worker fails to exit in
        # time.
        self._stop_event.set()
        self._pending_drain.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)
        if self._thread.is_alive():
            log.warning("[%s] worker did not exit in 10s, forcing loop stop", self.name)
            loop = self._loop
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            self._thread.join(timeout=5)

    def notify_inbox(self) -> None:
        """Mark that drain is pending. Worker picks it up between turns."""
        self._pending_drain.set()

    def is_alive(self) -> bool:
        """True iff this session has a connected SDK, its worker thread is
        still running, and shutdown has not been requested. Public predicate
        so the fleet (and tests) don't have to reach into ``_sdk`` /
        ``_stop_event`` directly.

        Checking ``self._thread.is_alive()`` (in addition to ``_sdk`` and
        ``_stop_event``) matters because if ``_worker()`` raises an
        exception that escapes its internal handlers, ``_run_loop``'s
        ``finally`` block disconnects the SDK and exits the thread but does
        not clear ``_sdk`` or set ``_stop_event`` on that path. Without the
        thread check, a crashed worker would be reported alive forever,
        so the fleet sweep would keep marking it online and delivering to
        an inbox nothing is left to drain.
        """
        return (
            self._sdk is not None
            and self._thread is not None
            and self._thread.is_alive()
            and not self._stop_event.is_set()
        )

    # ── thread entry ───────────────────────────────────────────

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect())
        except Exception as exc:
            self._error = exc
            self._ready.set()
            self._loop.close()
            return
        try:
            # Trigger one drain at startup in case messages piled up while down.
            self._pending_drain.set()
            self._loop.run_until_complete(self._worker())
        except Exception as exc:
            log.error("[%s] worker crashed: %s", self.name, exc, exc_info=True)
            surface_error("internal_agent_chat", exc, context="worker:" + self.name)
        finally:
            # Disconnect the SDK on the same loop while it is still running
            # so any in-flight subprocess gets reaped cleanly.
            if self._sdk is not None:
                try:
                    self._loop.run_until_complete(self._sdk.disconnect())
                except Exception:
                    pass
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception:
                pass
            self._loop.close()
            # Null out _sdk on every exit path (matches the reconnect-failure
            # paths above at lines ~1177/1189/1203) so a worker that exits
            # here — whether cleanly or via an uncaught exception from
            # _worker() — is never mistaken for a connected session even if
            # is_alive()'s thread check were ever bypassed.
            self._sdk = None

    def _build_options(self) -> ClaudeAgentOptions:
        # Internal-agent SDK options are intentionally identical to
        # app/chat.py — keep these two call sites in lock-step. The only
        # per-agent customizations are:
        #   1. an optional `system_prompt` appended to the shared prompt;
        #   2. the per-session `send_reply` MCP tool, whose description
        #      is built from this agent's outbox_routing_rules;
        #   3. an optional `model` override (haiku/sonnet/opus, or a full
        #      model id) — passed through to the SDK, which handles alias
        #      → id resolution. Absent or blank → SDK default.
        #   4. an optional `effort` level (see shared.EFFORT_LEVELS) guiding
        #      how much the model thinks per turn. Absent → SDK default.
        #
        # Both overrides are read from agents.json, which is hand-editable and
        # hot-reloaded on every sweep, so a bad value must degrade to the SDK
        # default rather than reach the CLI — an invalid `--effort` would fail
        # the connect and be retried every 10s.
        _, ClaudeAgentOptions, ClaudeSDKClient, _, _, _, _, _, _, _ = (
            _import_claude_sdk()
        )
        custom = self.cfg.get("system_prompt") or ""
        if not isinstance(custom, str):
            custom = ""
        model = normalize_model(self.cfg.get("model"))
        raw_effort = self.cfg.get("effort")
        effort = normalize_effort(raw_effort)
        if effort is None and raw_effort not in (None, ""):
            # Latched per rejected value: `_build_options` runs on every
            # connect and the daemon reconnects on its 10s sweep, so an
            # unlatched warning would flood the log for a thrashing agent.
            # Keyed by the value so a *different* typo is still reported.
            if getattr(self, "_warned_effort", None) != raw_effort:
                self._warned_effort = raw_effort
                log.warning(
                    "agent %s: ignoring invalid effort %r (expected one of %s)",
                    self.name,
                    raw_effort,
                    ", ".join(EFFORT_LEVELS),
                )
        routing_server = _build_send_reply_server(self.name, self.cfg)
        return ClaudeAgentOptions(
            **sdk_buffer_size_kwargs(ClaudeAgentOptions),
            **sdk_effort_kwargs(ClaudeAgentOptions, effort),
            system_prompt=_build_system_prompt(self._chat_history, custom),
            model=model,
            permission_mode="bypassPermissions",
            include_partial_messages=False,
            # Recent claude-agent-sdk versions default extended-thinking
            # output to a degraded/empty form unless a `thinking` config is
            # set explicitly (see app/chat.py for the portal-chat repro of
            # this same regression). Set it here too so reasoning quality
            # isn't silently affected for internal agents (e.g.
            # myspec-reviewer on opus). Note: this service is headless and
            # today only persists `TextBlock` content to chat_history.json
            # (see `_invoke_sdk_once` / `_append_assistant_record`) — it does
            # not read or store `ThinkingBlock` at all, so this change does
            # not yet surface thinking text anywhere; it only restores
            # normal reasoning behavior under the hood.
            thinking={"type": "adaptive", "display": "summarized"},
            cwd="/agent",
            add_dirs=["/home/agent", "/home/agent/.claude", "/agent/.claude"],
            setting_sources=["user", "project"],
            mcp_servers={ROUTING_MCP_SERVER: routing_server},
            allowed_tools=[
                "Skill",
                "Bash",
                "Glob",
                "Grep",
                "Read",
                "Edit",
                "Write",
                "TodoWrite",
                "WebFetch",
                "WebSearch",
                "BashOutput",
                "KillShell",
                "ListMcpResourcesTool",
                "ReadMcpResourceTool",
                SEND_REPLY_TOOL_FQN,
            ],
            disallowed_tools=["AskUserQuestion"],
            resume=self._session_id,
        )

    async def _connect_sdk(self) -> None:
        options = self._build_options()
        _, _, ClaudeSDKClient, _, _, _, _, _, _, _ = _import_claude_sdk()
        self._sdk = ClaudeSDKClient(options)
        await self._sdk.connect()
        log.info("[%s] connected (resume=%s)", self.name, self._session_id or "<new>")

    async def _connect(self) -> None:
        await self._connect_sdk()
        self._ready.set()

    async def _reconnect_after_error(self, reason: str) -> bool:
        """Best-effort SDK reconnect after a turn error / timeout.

        The Claude SDK runs Claude Code in a subprocess. If that subprocess
        dies (OOM kill / SIGKILL / pipe closed) the SDK starts raising
        "Cannot write to terminated process" and every subsequent turn fails
        with the same message until we recreate the client. This helper
        disconnects the dead client and reconnects, preserving
        ``self._session_id`` so the SDK resumes the same conversation.

        Skips reconnect if shutdown has been requested (avoids creating a
        fresh client that the shutdown path will then leak as an orphan
        subprocess). Records each successful reconnect timestamp; the
        worker loop checks the thrash counter and short-circuits drains
        when we are reconnecting too often.

        Returns True on success. On failure, leaves ``self._sdk = None`` so
        the worker loop's self-heal branch retries on the next sweep.
        """
        if self._stop_event.is_set():
            log.info(
                "[%s] skipping reconnect (%s) — shutdown in progress",
                self.name,
                reason,
            )
            return False
        log.warning("[%s] reconnecting SDK after error: %s", self.name, reason)
        if self._sdk is not None:
            try:
                await self._sdk.disconnect()
            except Exception as exc:
                log.warning(
                    "[%s] disconnect during reconnect failed: %s", self.name, exc
                )
            self._sdk = None
        try:
            await self._connect_sdk()
        except Exception as exc:
            log.error(
                "[%s] reconnect after error failed: %s", self.name, exc, exc_info=True
            )
            surface_error(
                "internal_agent_chat",
                exc,
                context="reconnect:" + self.name,
            )
            self._sdk = None
            return False

        # If shutdown was requested while we were reconnecting, immediately
        # tear the fresh client back down so it is not leaked.
        if self._stop_event.is_set():
            try:
                await self._sdk.disconnect()
            except Exception as exc:
                log.warning(
                    "[%s] post-reconnect shutdown disconnect failed: %s",
                    self.name,
                    exc,
                )
            self._sdk = None
            return False

        # Record this reconnect for thrash detection. If we cross the
        # threshold inside the window, set a cooldown so the worker loop
        # pauses drains until the subprocess problem is investigated.
        now = time.monotonic()
        self._recent_reconnects.append(now)
        cutoff = now - RECONNECT_THRASH_WINDOW_S
        self._recent_reconnects = [t for t in self._recent_reconnects if t >= cutoff]
        if len(self._recent_reconnects) >= RECONNECT_THRASH_THRESHOLD:
            self._reconnect_cooldown_until = now + RECONNECT_COOLDOWN_S
            self._recent_reconnects.clear()
            log.error(
                "[%s] reconnect thrash detected (%d in %ds) — pausing drains for %ds",
                self.name,
                RECONNECT_THRASH_THRESHOLD,
                int(RECONNECT_THRASH_WINDOW_S),
                int(RECONNECT_COOLDOWN_S),
            )
            surface_error(
                "internal_agent_chat",
                "reconnect thrash — drains paused",
                context=f"{self.name}:reason={reason}",
            )
        return True

    # ── worker loop ────────────────────────────────────────────

    def _report_interrupted_task(self) -> None:
        """Tell the main agent about a task cut off by the last shutdown."""
        path = _in_flight_path(self.name)
        try:
            task = json.loads(path.read_text())
            _notify_main_inbox_on_failure(
                agent_name=self.name,
                ids=task["ids"],
                prompt_snippet=task["prompt"],
                reason="the service restarted while it was running",
            )
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("[%s] could not report interrupted task: %s", self.name, exc)
        path.unlink(missing_ok=True)

    async def _run_tracked_turn(self, reply_to: str, msgs: list) -> None:
        """Run one turn, with a marker on disk in case it is cut off."""
        ids = [m["id"] for m in msgs]
        prompt = self._build_user_prompt(msgs)
        path = _in_flight_path(self.name)
        try:
            atomic_write_json(path, {"ids": ids, "prompt": prompt})
        except OSError as exc:
            log.warning("[%s] could not write in-flight marker: %s", self.name, exc)
        # No `finally`: a cancelled turn must leave the marker for the next start.
        try:
            await self._run_turn_for_group(reply_to, msgs)
        except Exception as exc:
            _notify_main_inbox_on_failure(
                agent_name=self.name, ids=ids, prompt_snippet=prompt, reason=str(exc)
            )
            path.unlink(missing_ok=True)
            raise
        path.unlink(missing_ok=True)

    async def _worker(self) -> None:
        loop = asyncio.get_running_loop()
        self._report_interrupted_task()
        while not self._stop_event.is_set():
            # Wait until the sweeper notifies us (or we self-trigger).
            await loop.run_in_executor(None, self._pending_drain.wait)
            if self._stop_event.is_set():
                break
            self._pending_drain.clear()
            try:
                await self._consume_control_flags()
            except Exception as exc:
                log.error(
                    "[%s] control-flag consume failed: %s",
                    self.name,
                    exc,
                    exc_info=True,
                )
                surface_error(
                    "internal_agent_chat",
                    exc,
                    context="control:" + self.name,
                )
            if self._reconnect_cooldown_until > time.monotonic():
                # Reconnect thrash cooldown — see _reconnect_after_error.
                # Skip drains so we don't keep popping inbox messages and
                # writing identical [error] records while the subprocess
                # situation is unresolved. The next sweep will re-check
                # the clock and resume once the cooldown expires.
                continue
            if self._sdk is None:
                # SDK is missing — either a previous clear_session reconnect
                # failed (clear_session flag still set in agents.json) or a
                # turn-error self-heal in `_reconnect_after_error` couldn't
                # bring the client back. Try one reconnect here so a
                # transient subprocess death recovers without operator
                # action; if it still fails we skip the drain and the next
                # sweep retries.
                ok = await self._reconnect_after_error(
                    "self-heal: SDK missing at worker tick"
                )
                if not ok:
                    continue
            try:
                await self._drain_and_process_all()
            except Exception as exc:
                log.error("[%s] drain failed: %s", self.name, exc, exc_info=True)
                surface_error(
                    "internal_agent_chat",
                    exc,
                    context="drain:" + self.name,
                )

    async def _drain_and_process_all(self) -> None:
        """Take one reply_to group at a time from the inbox and run its turn.

        Loops until the inbox is empty so messages that arrive while we
        are mid-turn are processed in the same drain pass — but checks
        the stop flag between turns so shutdown is prompt. Groups that have
        not started stay in the inbox, so a restart does not lose them.
        """
        with self._lock:
            self._busy = True
        try:
            while not self._stop_event.is_set():
                groups = self._pop_and_group_inbox(first_group_only=True)
                if groups is None:
                    return
                for reply_to, msgs in groups.items():
                    await self._run_tracked_turn(reply_to, msgs)
                if (
                    self._sdk is None
                    or self._reconnect_cooldown_until > time.monotonic()
                ):
                    # Claude is down: keep the other tasks for the next sweep.
                    return
        finally:
            with self._lock:
                self._busy = False

    def _pop_and_group_inbox(self, first_group_only: bool = False) -> dict | None:
        """Atomically empty inbox.json; archive every popped item; return
        {reply_to_key: [stamped_msgs]} for processing, or None if nothing
        was popped.

        With *first_group_only*, pop only the group holding the earliest
        message (plus any invalid entries) and leave the rest in the inbox.

        Messages with a ``not_before`` field set to a future ISO-8601 timestamp
        are left in the inbox and silently skipped until that time arrives.
        This allows callers (e.g. the webhook handler) to schedule a delivery
        with a built-in delay without needing an external scheduler.
        """
        now = datetime.now(timezone.utc)
        popped_holder: dict = {"items": []}

        def _rw(items):
            if not isinstance(items, list):
                items = []
            ready = []
            deferred = []
            for item in items:
                if not isinstance(item, dict):
                    ready.append(item)  # validator will surface the error below
                    continue
                nb_raw = item.get("not_before")
                if nb_raw:
                    try:
                        nb_dt = datetime.fromisoformat(str(nb_raw))
                        if nb_dt.tzinfo is None:
                            nb_dt = nb_dt.replace(tzinfo=timezone.utc)
                        if nb_dt > now:
                            deferred.append(item)
                            continue
                    except (ValueError, TypeError):
                        pass  # unparseable not_before → treat as immediately ready
                ready.append(item)
            tasks = [m for m in ready if _is_task(m)]
            if first_group_only and tasks:
                first = min(tasks, key=lambda m: str(m.get("timestamp") or ""))
                later = [m for m in tasks if _group_key(m) != _group_key(first)]
                ready = [m for m in ready if not any(m is x for x in later)]
                deferred += later
            popped_holder["items"] = ready
            # Write deferred items back so they are retried on the next sweep.
            return deferred

        if not locked_json_rw(_rw, json_file=_inbox_path(self.name), default=[]):
            return None

        popped = popped_holder["items"]
        if not popped:
            return None

        valid: list[dict] = []
        seen_ids: set[str] = set()
        for raw in popped:
            if not isinstance(raw, dict):
                surface_error(
                    "internal_agent_chat",
                    "non-dict inbox entry",
                    context=self.name + ":" + repr(raw)[:200],
                )
                continue
            # Internal/external agents accept both "message" and "goal"
            # envelopes from their inbox — they don't differentiate the two
            # operationally, but mirroring the main agent's input shape lets
            # any caller (portal UI, scheduler, scripts) deliver either type
            # without a special-case path. Anything else (e.g. "event",
            # "agent_*" reply types, unknown) is still surfaced as an error.
            if not _is_task(raw):
                surface_error(
                    "internal_agent_chat",
                    "unsupported inbox type=" + str(raw.get("type")),
                    context=self.name,
                )
                continue
            stamped = dict(raw)
            # Preserve the sender-supplied id when present (e.g. a delegating
            # main agent's `delegated_message_id`); only mint a fresh uuid4
            # when no id was provided. This keeps end-to-end reply
            # correlation possible — a downstream `send_reply(message_id=…)`
            # stamps `reply_to_id` with this exact id on the reply envelope.
            # Defensive: if the same id appears twice in the same pop batch
            # (sender bug or replay), fall back to uuid4 for the duplicate to
            # preserve per-batch id uniqueness.
            existing_id = raw.get("id")
            candidate = (
                existing_id.strip()
                if isinstance(existing_id, str) and existing_id.strip()
                else None
            )
            if candidate and candidate in seen_ids:
                surface_error(
                    "internal_agent_chat",
                    "duplicate inbox id in pop batch — minting fresh uuid",
                    context=f"{self.name}: duplicate id={candidate}",
                )
                candidate = None
            stamped["id"] = candidate or str(uuid.uuid4())
            seen_ids.add(stamped["id"])
            stamped["processed_at"] = _now_iso()
            valid.append(stamped)

        # Archive every popped+stamped item before processing so a crash
        # mid-turn does not lose the audit trail.
        if valid:
            try:
                append_to_history(
                    valid,
                    _inbox_history_path(self.name),
                    max_entries=INBOX_HISTORY_MAX,
                )
            except Exception as exc:
                log.warning("[%s] failed to archive inbox history: %s", self.name, exc)

        groups: dict = {}
        for m in valid:
            groups.setdefault(_group_key(m), []).append(m)
        return groups

    # ── one turn ───────────────────────────────────────────────

    async def _flush_stale_stream(self) -> int:
        """Discard frames a previous turn left in the SDK receive channel.

        Belt-and-braces for the run-boundary loop in `_invoke_sdk_once`: a
        turn that hits `self._turn_timeout` is cancelled mid-iteration, so
        its unread frames stay buffered. Dropping them here — instead of
        letting the next `query()` consume them as if they answered the new
        prompt — is what stops one bad turn from putting the transcript
        permanently off by one.

        Safe only between turns; the worker serializes turns, so it is.
        Returns the number of frames discarded.

        Raises the underlying exception if the stream reports a fatal SDK
        error (dead subprocess or dead reader task). Swallowing it here left
        the caller to `query()` a dead client, which then hung until the
        turn timeout instead of taking the reconnect path.
        """
        sdk = self._sdk
        if sdk is None:
            return 0
        dropped = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STALE_FLUSH_TOTAL_S
        it = sdk.receive_messages().__aiter__()
        while dropped < STALE_FLUSH_MAX_FRAMES:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(
                    it.__anext__(),
                    timeout=min(STALE_FLUSH_FRAME_WAIT_S, remaining),
                )
            except (asyncio.TimeoutError, StopAsyncIteration):
                break
            except Exception as exc:
                if _is_fatal_sdk_error(str(exc)):
                    log.error(
                        "[%s] fatal SDK error during stale-frame flush: %s",
                        self.name,
                        exc,
                    )
                    raise
                log.warning("[%s] stale-frame flush aborted: %s", self.name, exc)
                break
            dropped += 1
        if dropped:
            log.warning(
                "[%s] discarded %d stale SDK frame(s) left over from an "
                "earlier turn (a cancelled/timed-out turn is the usual cause)",
                self.name,
                dropped,
            )
        return dropped

    def _drain_windows(self) -> tuple[float, float, float]:
        """`(post_result, post_task, inflight_idle)` waits for this agent.

        Every window is capped at a FRACTION of `self._turn_timeout`, not the
        whole of it. A window equal to the full budget can never elapse: it
        only starts once frames stop arriving, while the outer
        `wait_for(done.wait(), timeout=self._turn_timeout)` has been running
        since t=0 — so the hard timeout always wins and the graceful
        "finalize with what we have" path never runs. Leaving headroom is
        what makes that path reachable for an agent whose `timeout_seconds`
        is smaller than the raw constants.

        The concrete rule this buys, with the default fraction of 0.5: a
        window elapses before the hard timeout iff it STARTS in the first
        half of the turn. That is headroom, not a guarantee — a drain that
        begins late in the budget is still cut off, which is why the timeout
        path preserves its partial text rather than relying on this.

        The post-task window scales UP with a long turn timeout so a slow
        continuation turn is not cut off — see POST_TASK_DRAIN_FRACTION. At
        the 900s default it lands at 90s, well inside the 450s cap; only a
        short-timeout agent is squeezed against `budget`.
        """
        budget = float(self._turn_timeout) * DRAIN_WINDOW_BUDGET_FRACTION
        post_result = min(POST_RESULT_DRAIN_S, budget)
        post_task = min(
            max(
                POST_TASK_DRAIN_S, float(self._turn_timeout) * POST_TASK_DRAIN_FRACTION
            ),
            INFLIGHT_IDLE_TIMEOUT_S,
            budget,
        )
        inflight_idle = min(INFLIGHT_IDLE_TIMEOUT_S, budget)
        return post_result, post_task, inflight_idle

    async def _invoke_sdk_once(
        self, prompt: str, ids: list[str]
    ) -> tuple[str | None, list[str], float | None, int | None, bool, bool, list[str]]:
        """Run a single SDK turn against ``self._sdk``.

        Returns ``(runner_error, text_parts, cost_usd, duration_ms,
        sdk_is_error, timed_out, thinking_parts)``. ``runner_error`` is the
        stringified exception text from the SDK loop (e.g. "Cannot write to
        terminated process") if the SDK raised, otherwise ``None``.
        ``text_parts`` is the assistant text accumulated so far — even on
        error, it carries any partial output up to the failure point.
        ``thinking_parts`` collects each non-empty ``ThinkingBlock.thinking``
        seen during the turn, in order, for the caller to merge/persist.

        Reads to the end of the RUN, not just the first turn: a run that
        spawns background subagents emits one result frame per turn and this
        loop must consume all of them. See the "Run-boundary detection"
        section above for why stopping early wedges the whole session.
        ``duration_ms`` is therefore wall-clock across the whole run rather
        than any single result frame's own figure — measured to the LAST
        result frame, so the trailing drain window is not billed as agent
        latency.
        """
        (
            AssistantMessage,
            _,
            _,
            ResultMessage,
            TextBlock,
            ThinkingBlock,
            _,
            _,
            _,
            SystemMessage,
        ) = _import_claude_sdk()

        chunk_q: queue.Queue = queue.Queue()
        done = asyncio.Event()
        text_parts: list[str] = []
        thinking_parts: list[str] = []

        # Drop anything a previous turn left behind before adding to it. A
        # fatal error here means the client is already unusable, so
        # reconnect before querying rather than hanging on a dead reader
        # until the turn timeout.
        try:
            await self._flush_stale_stream()
        except Exception as exc:
            log.warning(
                "[%s] reconnecting after fatal stale-flush error: %s", self.name, exc
            )
            # Flagged so `_run_turn_for_group` does not reconnect a second
            # time for the same turn — two successful reconnects would burn
            # two entries from the thrash budget instead of one.
            self._reconnected_this_turn = True
            await self._reconnect_after_error(str(exc))

        sdk = self._sdk
        if sdk is None:
            return (
                "SDK client unavailable after stale-flush reconnect",
                text_parts,
                None,
                None,
                True,
                False,
                thinking_parts,
            )

        post_result_drain_s, post_task_drain_s, inflight_idle_s = self._drain_windows()

        summary: dict = {"cost": None, "duration_ms": None, "is_error": False}

        async def _runner():
            inflight: set = set()
            saw_agent_task = False
            result_seen = False
            result_frames = 0
            started = time.monotonic()
            last_result_at: float | None = None
            # Set when a continuation turn starts after text was already
            # collected, so the next text block is separated from the
            # previous turn's instead of being glued onto it.
            need_separator = False
            try:
                await sdk.query(prompt)
                # `receive_messages()` rather than `receive_response()`: the
                # latter returns at the first ResultMessage, which is only a
                # turn boundary. Staying on ONE iterator matters — opening a
                # second one on the SDK's shared receive channel would steal
                # frames from this loop.
                it = sdk.receive_messages().__aiter__()
                while True:
                    # How long to wait for the next frame:
                    #   tasks in flight  → a continuation turn is coming, wait
                    #   result already seen → grace window, then we're done
                    #   otherwise        → block (outer turn timeout bounds us)
                    if inflight:
                        wait_s = inflight_idle_s
                    elif result_seen:
                        wait_s = (
                            post_task_drain_s if saw_agent_task else post_result_drain_s
                        )
                    else:
                        wait_s = None
                    try:
                        if wait_s is None:
                            msg = await it.__anext__()
                        else:
                            msg = await asyncio.wait_for(it.__anext__(), timeout=wait_s)
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        if not inflight:
                            break  # grace window elapsed — the run is over
                        # Tasks in flight but total silence: a task's terminal
                        # frame never arrived. Finalize with what we have
                        # rather than burn the whole turn timeout and then
                        # throw the text away.
                        log.warning(
                            "[%s] %d subagent task(s) still in flight but the SDK "
                            "stream has been silent for %ds — finalizing the turn "
                            "with the output collected so far",
                            self.name,
                            len(inflight),
                            int(inflight_idle_s),
                        )
                        surface_error(
                            "internal_agent_chat",
                            "subagent task never reported terminal status; "
                            "turn finalized early",
                            context=self.name
                            + ":inflight="
                            + ",".join(sorted(inflight)),
                        )
                        break

                    if isinstance(msg, AssistantMessage):
                        # A sidechain frame (parent_tool_use_id set) is a
                        # subagent's own transcript, not this agent's reply —
                        # concatenating it would splice a subagent's internal
                        # monologue into the recorded response.
                        if getattr(msg, "parent_tool_use_id", None) is None:
                            # Top-level assistant activity after a result
                            # frame means a continuation turn began. Its text
                            # is a separate paragraph, not a continuation of
                            # the previous turn's last sentence.
                            if result_seen and text_parts:
                                need_separator = True
                            result_seen = False
                            for block in msg.content:
                                if isinstance(block, TextBlock) and block.text:
                                    if need_separator:
                                        text_parts.append("\n\n")
                                        need_separator = False
                                    text_parts.append(block.text)
                                elif (
                                    isinstance(block, ThinkingBlock) and block.thinking
                                ):
                                    thinking_parts.append(block.thinking)
                    elif isinstance(msg, ResultMessage):
                        result_frames += 1
                        result_seen = True
                        last_result_at = time.monotonic()
                        sid = getattr(msg, "session_id", None)
                        # Re-saving an unchanged id would rewrite the session
                        # file once per turn of a multi-turn run.
                        if sid and sid != self._session_id:
                            self._session_id = sid
                            self._save_session_id(sid)
                        # Last frame wins for cost (the CLI reports it
                        # cumulatively per session); is_error is sticky so a
                        # failed intermediate turn is not masked by a clean
                        # continuation.
                        summary["cost"] = msg.total_cost_usd
                        if msg.is_error:
                            summary["is_error"] = True
                    elif isinstance(msg, SystemMessage):
                        if _apply_task_lifecycle(msg, inflight):
                            saw_agent_task = True
                            result_seen = False
            except Exception as exc:
                chunk_q.put({"error": str(exc)})
            finally:
                # Measure to the LAST result frame, not to "now": the trailing
                # drain window (up to post_task_drain_s) is bookkeeping, not
                # time the agent spent working, and billing it here inflated
                # every duration the portal renders.
                if result_frames and last_result_at is not None:
                    summary["duration_ms"] = int((last_result_at - started) * 1000)
                if result_frames > 1 or saw_agent_task:
                    duration_txt = (
                        f"{summary['duration_ms']}ms"
                        if summary["duration_ms"] is not None
                        else "an unknown duration (no result frame)"
                    )
                    log.info(
                        "[%s] run spanned %d result frame(s) across %s "
                        "(subagents=%s, unresolved_tasks=%d)",
                        self.name,
                        result_frames,
                        duration_txt,
                        saw_agent_task,
                        len(inflight),
                    )
                chunk_q.put(dict(summary))
                done.set()

        task = asyncio.create_task(_runner())
        timed_out = False
        try:
            await asyncio.wait_for(done.wait(), timeout=self._turn_timeout)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            timed_out = True

        runner_error: str | None = None
        cost: float | None = None
        duration_ms: int | None = None
        sdk_is_error = False
        while not chunk_q.empty():
            ev = chunk_q.get_nowait()
            if "error" in ev:
                sdk_is_error = True
                if runner_error is None:
                    runner_error = str(ev["error"])
            else:
                cost = ev.get("cost")
                duration_ms = ev.get("duration_ms")
                sdk_is_error = bool(ev.get("is_error")) or sdk_is_error
        return (
            runner_error,
            text_parts,
            cost,
            duration_ms,
            sdk_is_error,
            timed_out,
            thinking_parts,
        )

    async def _run_turn_for_group(self, reply_to_key: str, msgs: list) -> None:
        prompt = self._build_user_prompt(msgs)
        ids = [m["id"] for m in msgs]
        merged_reply_to = reply_to_key if reply_to_key != "__none__" else None

        # Persist the user record up-front so the portal chat tab shows the
        # received prompt as soon as it arrives, not only after the agent
        # finishes responding. The assistant record is appended once the
        # SDK turn completes (or with an error placeholder on timeout).
        self._append_user_record(
            ids=ids,
            merged_reply_to=merged_reply_to,
            user_text=self._readable_user_record(msgs),
        )

        # Retry-once loop: if the SDK reports its Claude Code subprocess
        # has died (e.g. "Cannot write to terminated process", exit -9),
        # reconnect (preserving session_id) and re-run the same turn. We
        # do NOT retry on plain timeouts, on `is_error=True` ResultMessages,
        # or on other exceptions — those are surfaced as-is so operators
        # can see real model/tool failures rather than burning attempts.
        attempts = 0
        runner_error: str | None = None
        text_parts: list[str] = []
        cost: float | None = None
        duration_ms: int | None = None
        sdk_is_error = False
        timed_out = False
        thinking_parts: list[str] = []
        # Track whether the in-loop retry already triggered a reconnect for
        # this turn. The trailing reconnect at the end of the function
        # (after the assistant record is written) is a belt-and-suspenders
        # for non-retryable errors — but if the in-loop retry already
        # reconnected we must NOT reconnect again, otherwise a single
        # subprocess-death turn would burn 2 entries from the thrash budget
        # instead of 1.
        reconnected_in_loop = False
        # `_invoke_sdk_once` can also reconnect on its own (a fatal error
        # surfacing during the stale-frame flush). It reports that here so
        # the trailing reconnect below is suppressed the same way.
        self._reconnected_this_turn = False
        while True:
            attempts += 1
            # NOTE: the second invocation's text_parts/cost/duration_ms/
            # sdk_is_error/timed_out/thinking_parts fully replace the first
            # attempt's by design — we never concatenate partial output
            # across attempts because there's no streaming buffer for
            # operators to tell mid-output truncation apart from a complete
            # reply.
            (
                runner_error,
                text_parts,
                cost,
                duration_ms,
                sdk_is_error,
                timed_out,
                thinking_parts,
            ) = await self._invoke_sdk_once(prompt, ids)
            if (
                runner_error is not None
                and _is_dead_subprocess_error(runner_error)
                and attempts < MAX_TURN_ATTEMPTS
            ):
                log.warning(
                    "[%s] SDK subprocess died (attempt #%d): %s — reconnecting and retrying",
                    self.name,
                    attempts,
                    runner_error,
                )
                if await self._reconnect_after_error(runner_error):
                    reconnected_in_loop = True
                    continue
                # Reconnect failed; fall through and surface the error.
                reconnected_in_loop = True
            break

        # Fold in a reconnect `_invoke_sdk_once` performed for the stale-frame
        # flush, so it counts against the thrash budget exactly once.
        reconnected_in_loop = reconnected_in_loop or getattr(
            self, "_reconnected_this_turn", False
        )

        if timed_out:
            # Prefer the underlying SDK exception over a generic "timed out"
            # marker — the SDK subprocess may have died which is itself why
            # we ran past self._turn_timeout.
            if runner_error is not None:
                log.error(
                    "[%s] turn timed out after %ds (runner error: %s)",
                    self.name,
                    self._turn_timeout,
                    runner_error,
                )
                surface_error(
                    "internal_agent_chat",
                    "turn timeout: " + runner_error,
                    context=self.name + ":ids=" + ",".join(ids),
                )
                assistant_text = "[error] " + runner_error
            else:
                log.error(
                    "[%s] turn timed out after %ds", self.name, self._turn_timeout
                )
                surface_error(
                    "internal_agent_chat",
                    "turn timeout",
                    context=self.name + ":ids=" + ",".join(ids),
                )
                assistant_text = f"[error] turn timed out after {self._turn_timeout}s"
            # Keep whatever the run produced before the timeout, below an
            # explicit marker. A timeout now bounds a whole multi-turn RUN,
            # so dropping the text discards every completed turn's output,
            # not a few truncated words. The marker is what the original
            # "drop it all" rule was really after: an operator must be able
            # to tell a truncated reply from a complete one.
            partial_text = "".join(text_parts).strip()
            if partial_text:
                assistant_text = (
                    partial_text + "\n\n" + assistant_text + " (partial output above)"
                )
            self._append_assistant_record(
                ids=ids,
                merged_reply_to=merged_reply_to,
                assistant_text=assistant_text,
                session_id=self._session_id,
                cost_usd=None,
                duration_ms=None,
                is_error=True,
            )
            # Notify the main agent's inbox so the next heartbeat can see
            # what timed out and decide whether to re-queue or escalate.
            # Errors are swallowed — notification failure must not crash the
            # turn handler.
            try:
                _notify_main_inbox_on_timeout(
                    agent_name=self.name,
                    ids=ids,
                    prompt_snippet=prompt,
                    timeout_seconds=self._turn_timeout,
                )
            except Exception as _notify_err:
                log.warning(
                    "[%s] failed to notify main inbox of turn timeout: %s",
                    self.name,
                    _notify_err,
                )
            # The SDK subprocess may be wedged after a timeout — recreate
            # the client so the next inbox drain starts from a clean state.
            # `self._session_id` is preserved so the SDK resumes the same
            # conversation. Skipped if the in-loop retry already
            # reconnected this turn (avoids double-counting thrash entries).
            if not reconnected_in_loop:
                await self._reconnect_after_error(
                    runner_error or f"turn timeout after {self._turn_timeout}s"
                )
            return

        is_error = sdk_is_error
        if runner_error is not None:
            text_parts.append("[error] " + runner_error)
        response_text = "".join(text_parts).strip()
        if not response_text:
            response_text = "(no response)"
        # Merge every ThinkingBlock seen this turn into one persisted blob —
        # the portal renders all of a turn's thinking as a single collapsed
        # row rather than one row per block.
        thinking_text = "\n\n".join(p for p in thinking_parts if p).strip() or None

        self._append_assistant_record(
            ids=ids,
            merged_reply_to=merged_reply_to,
            assistant_text=response_text,
            thinking_text=thinking_text,
            session_id=self._session_id,
            cost_usd=cost,
            duration_ms=duration_ms,
            is_error=is_error,
        )
        if is_error or runner_error is not None:
            _notify_main_inbox_on_failure(
                agent_name=self.name,
                ids=ids,
                prompt_snippet=prompt,
                reason=runner_error or response_text,
            )

        # If the SDK still raised after the retry loop exhausted (or the
        # error wasn't a retryable subprocess-death signature), reconnect
        # now so the next turn doesn't keep raising against a dead client.
        # `self._session_id` is preserved across reconnect for resume.
        # Skipped if the in-loop retry already reconnected this turn.
        if runner_error is not None and not reconnected_in_loop:
            await self._reconnect_after_error(runner_error)

        # Outbound delivery is the LLM's responsibility — it must call
        # `mcp__internal_agent_routing__send_reply` during the turn. If
        # it forgets, the response is captured in chat_history.json but
        # not delivered anywhere; that is intentional so the LLM is in
        # full control of routing per the agent's rules.

    def _build_user_prompt(self, msgs: list) -> str:
        ordered = sorted(msgs, key=lambda m: str(m.get("timestamp") or ""))

        def _from_str(m: dict) -> str:
            # `from` may be the structured envelope dict or a legacy string.
            frm = m.get("from")
            if isinstance(frm, dict):
                return str(
                    frm.get("handle")
                    or frm.get("source")
                    or frm.get("transport")
                    or frm.get("raw")
                    or "?"
                )
            return str(frm or "?")

        parts: list[str] = []
        for i, m in enumerate(ordered):
            header = (
                "[from="
                + _from_str(m)
                + " type="
                + str(m.get("type") or "message")
                + " reply_to="
                + str(m.get("reply_to") or "")
                + " id="
                + str(m.get("id"))
                + "]"
            )
            parts.append(header)
            subj = str(m.get("subject") or "")
            if subj:
                parts.append("Subject: " + subj)
            parts.append(str(m.get("content") or ""))
            if i < len(ordered) - 1:
                parts.append("---")
        return "\n".join(parts)

    def _readable_user_record(self, msgs: list) -> str:
        ordered = sorted(msgs, key=lambda m: str(m.get("timestamp") or ""))
        chunks = []
        for m in ordered:
            subj = str(m.get("subject") or "")
            content = str(m.get("content") or "")
            if subj:
                chunks.append(subj + "\n" + content)
            else:
                chunks.append(content)
        return "\n\n---\n\n".join(chunks)

    # ── persistence ────────────────────────────────────────────

    def _append_user_record(
        self,
        *,
        ids: list,
        merged_reply_to: str | None,
        user_text: str,
    ) -> None:
        """Persist the inbound user prompt to chat_history.json immediately
        so the portal Chat tab can show it before the agent finishes.

        Note: this and `_append_assistant_record` are intentionally two
        separate `locked_json_rw` calls. If the daemon is SIGKILLed between
        them, the transcript will contain an unpaired user record at the
        tail — that is the documented crash signature and is preferable to
        a transactional combined write, which would re-introduce the bug
        this split solved (no chat update until the SDK turn finishes).
        Inbox history at `_pop_and_group_inbox` preserves the full audit
        trail of incoming envelopes regardless of crash timing.
        """
        user_rec = {
            "role": "user",
            "ts": _now_iso(),
            "content": user_text,
            "source_ids": list(ids),
            "merged_reply_to": merged_reply_to,
        }

        def _rw(items):
            if not isinstance(items, list):
                items = []
            items.append(user_rec)
            return items

        locked_json_rw(_rw, json_file=_chat_history_path(self.name), default=[])
        self._chat_history.append(user_rec)

    def _append_assistant_record(
        self,
        *,
        ids: list,
        merged_reply_to: str | None,
        assistant_text: str,
        session_id: str | None,
        cost_usd,
        duration_ms,
        is_error: bool,
        thinking_text: str | None = None,
    ) -> None:
        """Append the assistant's final response after the SDK turn ends.

        ``thinking_text`` is the merge of every ``ThinkingBlock`` seen during
        the turn (already joined by the caller) — ``None``/absent when the
        turn produced no thinking output (or on the timeout path, which
        intentionally drops partial content). Persisted as its own field so
        the portal can render it collapsed under the response rather than
        inline with the reply text.
        """
        asst_rec = {
            "role": "assistant",
            "ts": _now_iso(),
            "content": assistant_text,
            "source_ids": list(ids),
            "merged_reply_to": merged_reply_to,
            "session_id": session_id,
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
            "is_error": is_error,
            "thinking": thinking_text,
        }

        def _rw(items):
            if not isinstance(items, list):
                items = []
            items.append(asst_rec)
            return items

        locked_json_rw(_rw, json_file=_chat_history_path(self.name), default=[])
        # keep in-memory copy in sync (used by reconnect/system prompt);
        # never truncated — the system-prompt builder picks its own window.
        self._chat_history.append(asst_rec)

    def _load_session_id(self) -> str | None:
        return load_session_id(self.name)

    def _save_session_id(self, sid: str) -> None:
        try:
            save_session_id(self.name, sid)
        except OSError as exc:
            log.warning("[%s] could not persist session id: %s", self.name, exc)

    # ── operator-driven clears ────────────────────────────────
    #
    # Operators set a flag inside the agent's `control` dict in
    # agents.json (see CONTROL_FIELD docstring above). `Fleet.reconcile`
    # surfaces the latest agents.json into `self.cfg` every sweep, so we
    # just read from cfg here. After applying each op we strip that
    # specific key from agents.json (and from `self.cfg`) under the
    # registry's file lock. A failed op leaves the flag in place so the
    # next sweep retries — that is critical for clear_session, where a
    # failed reconnect would otherwise leave us with no SDK and no
    # recovery signal.
    def _clear_control_keys(self, keys: list[str]) -> None:
        if not keys:
            return

        def _rw(items):
            if not isinstance(items, list):
                return items
            for a in items:
                if not isinstance(a, dict) or a.get("name") != self.name:
                    continue
                ctl = a.get(CONTROL_FIELD)
                if not isinstance(ctl, dict):
                    continue
                for k in keys:
                    ctl.pop(k, None)
                if not ctl:
                    a.pop(CONTROL_FIELD, None)
            return items

        locked_json_rw(_rw, json_file=AGENTS_FILE, default=[])
        ctl = self.cfg.get(CONTROL_FIELD)
        if isinstance(ctl, dict):
            for k in keys:
                ctl.pop(k, None)
            if not ctl:
                self.cfg.pop(CONTROL_FIELD, None)

    async def _consume_control_flags(self) -> None:
        ctl = self.cfg.get(CONTROL_FIELD)
        if not isinstance(ctl, dict) or not ctl:
            return
        processed: list[str] = []

        if ctl.get(CONTROL_CLEAR_CHAT):
            self._do_clear_chat(processed)

        if ctl.get(CONTROL_CLEAR_SESSION):
            await self._do_clear_session(processed)

        if processed:
            try:
                self._clear_control_keys(processed)
            except Exception as exc:
                log.error(
                    "[%s] failed to strip processed control keys %s: %s",
                    self.name,
                    processed,
                    exc,
                )

    def _do_clear_chat(self, processed: list[str]) -> None:
        """Archive then truncate `chat_history.json` atomically. Always
        emits an audit entry. If the archive step fails, the live file
        is left intact (or restored) and the control flag stays set so
        the next sweep retries — the user's data is never destroyed
        without a successful archive.
        """
        ok_archive, archived_count, archive_err = _archive_chat_history(self.name)
        archive_path_str = str(_chat_archive_path(self.name))
        if not ok_archive:
            log.error(
                "[%s] clear_chat ABORTED — archive failed: %s",
                self.name,
                archive_err,
            )
            surface_error(
                "internal_agent_chat",
                "clear_chat archive failed: " + str(archive_err),
                context="clear_chat:" + self.name,
            )
            _append_audit_entry(
                self.name,
                {
                    "action": CONTROL_CLEAR_CHAT,
                    "ts": _now_iso(),
                    "ok": False,
                    "error": archive_err,
                    "archived_count": 0,
                    "archive_path": archive_path_str,
                },
            )
            # Flag stays set in agents.json so the next sweep retries.
            return

        # Archive succeeded — chat_history.json is already truncated as
        # part of the atomic swap inside _archive_chat_history. Sync the
        # in-memory copy so the next turn rebuilds the system prompt
        # without the cleared history.
        self._chat_history = []
        log.info(
            "[%s] cleared chat history (operator request); archived %d records",
            self.name,
            archived_count,
        )
        _append_audit_entry(
            self.name,
            {
                "action": CONTROL_CLEAR_CHAT,
                "ts": _now_iso(),
                "ok": True,
                "archived_count": archived_count,
                "archive_path": archive_path_str,
            },
        )
        processed.append(CONTROL_CLEAR_CHAT)

    async def _do_clear_session(self, processed: list[str]) -> None:
        """Drop the SDK resume id, disconnect, and reconnect. Always emits
        an audit entry capturing the prior session id (so an operator can
        still grep SDK logs for it) and the new id observed at audit-time.

        Note on `new_session_id` in the audit entry: a fresh session id
        is only known after the SDK emits its first ResultMessage, which
        happens on the agent's first turn — not at connect time. So the
        success-path audit entry typically records `new_session_id: None`
        and the id appears in `chat_history.json` for the next turn. The
        prior id remains the meaningful field for cross-referencing SDK
        logs after a clear.
        """
        prior_session_id = self._session_id
        try:
            try:
                _session_path(self.name).unlink()
            except FileNotFoundError:
                pass
            self._session_id = None
            if self._sdk is not None:
                try:
                    await self._sdk.disconnect()
                except Exception as exc:
                    log.warning(
                        "[%s] disconnect during clear_session failed: %s",
                        self.name,
                        exc,
                    )
                self._sdk = None
            await self._connect_sdk()
            log.info(
                "[%s] cleared SDK session and reconnected (operator request)",
                self.name,
            )
            _append_audit_entry(
                self.name,
                {
                    "action": CONTROL_CLEAR_SESSION,
                    "ts": _now_iso(),
                    "ok": True,
                    "prior_session_id": prior_session_id,
                    "new_session_id": self._session_id,
                },
            )
            processed.append(CONTROL_CLEAR_SESSION)
        except Exception as exc:
            log.error("[%s] clear_session failed: %s", self.name, exc, exc_info=True)
            surface_error(
                "internal_agent_chat",
                exc,
                context="clear_session:" + self.name,
            )
            _append_audit_entry(
                self.name,
                {
                    "action": CONTROL_CLEAR_SESSION,
                    "ts": _now_iso(),
                    "ok": False,
                    "error": str(exc),
                    "prior_session_id": prior_session_id,
                    "new_session_id": self._session_id,
                },
            )
            # Flag stays set in agents.json so the next sweep retries.


# ---------------------------------------------------------------------------
# Fleet manager
# ---------------------------------------------------------------------------


class Fleet:
    """Owns the live `InternalAgentSession` instances and reconciles them
    with the current contents of `agents.json` on each sweep tick.
    """

    def __init__(self):
        self._sessions: dict = {}
        # Tracks consecutive start failures per agent name so we can back
        # off exponentially instead of hammering server_errors.json on
        # every sweep tick.
        # Schema: {name: {"count": int, "next_try": float (unix timestamp)}}
        self._start_failures: dict = {}

    def _session_start_backoff_s(self, name: str) -> float:
        """Compute the backoff delay (seconds) for the *next* retry of `name`."""
        count = self._start_failures.get(name, {}).get("count", 0)
        return min(START_BACKOFF_BASE_S * (2**count), START_BACKOFF_MAX_S)

    def reconcile(self) -> None:
        agents = _load_agents()
        wanted = _internal_agents(agents)

        # Stop sessions that vanished or got deactivated
        for name in list(self._sessions.keys()):
            if name not in wanted:
                log.info("Stopping session for %s (removed/deactivated)", name)
                try:
                    self._sessions[name].stop()
                except Exception as exc:
                    log.warning("Stop %s failed: %s", name, exc)
                self._sessions.pop(name, None)
                # Clear any backoff state so re-activation starts fresh.
                self._start_failures.pop(name, None)

        # Also clean up backoff entries for agents that were removed *before*
        # they ever landed in _sessions (i.e. they only ever failed to start).
        # Without this, their entries leak in _start_failures forever.
        for name in list(self._start_failures.keys()):
            if name not in wanted:
                log.debug("Cleaning up stale backoff entry for removed agent %s", name)
                self._start_failures.pop(name, None)

        # Start new sessions
        for name, cfg in wanted.items():
            if name in self._sessions:
                # Refresh cfg in-place so routing rule edits take effect.
                self._sessions[name].cfg = cfg
                continue

            # Honour exponential backoff after previous start failures.
            failure_rec = self._start_failures.get(name)
            if failure_rec and time.time() < failure_rec["next_try"]:
                remaining = failure_rec["next_try"] - time.time()
                log.debug(
                    "Skipping start for %s — backing off (%.0fs remaining, "
                    "failure #%d)",
                    name,
                    remaining,
                    failure_rec["count"],
                )
                continue

            log.info("Starting session for %s", name)
            try:
                sess = InternalAgentSession(name, cfg)
                sess.start()
                self._sessions[name] = sess
                # Clear backoff on success.
                self._start_failures.pop(name, None)
            except Exception as exc:
                # Record the failure and compute the next retry window.
                # `_session_start_backoff_s` reads the *current* failure count,
                # so call it before bumping the counter.
                delay = self._session_start_backoff_s(name)
                new_count = self._start_failures.get(name, {}).get("count", 0) + 1
                self._start_failures[name] = {
                    "count": new_count,
                    "next_try": time.time() + delay,
                }
                log.error(
                    "Failed to start %s (attempt #%d, retrying in %.0fs): %s",
                    name,
                    new_count,
                    delay,
                    exc,
                    exc_info=True,
                )
                # Only surface the first failure — subsequent retries are
                # already logged at ERROR level; surfacing every retry would
                # spam the portal and drown out distinct failure events.
                if new_count == 1:
                    surface_error("internal_agent_chat", exc, context="start:" + name)

        # Reflect live session state back into agents.json so the portal,
        # `register_internal_agent --list`, and the main agent's [AGENTS]
        # panel see "online" for every agent we currently have a working
        # SDK client for. `mark_internal_agents_online` is a no-op when
        # the on-disk status is already "online", so the cost is one
        # locked read per sweep tick in steady state.
        live = [name for name, sess in self._sessions.items() if sess.is_alive()]
        if live:
            try:
                mark_internal_agents_online(live)
            except Exception as exc:
                log.warning("mark_internal_agents_online failed: %s", exc)

    def sweep_inboxes(self) -> None:
        for name, sess in self._sessions.items():
            try:
                ctl = sess.cfg.get(CONTROL_FIELD)
                if isinstance(ctl, dict) and (
                    ctl.get(CONTROL_CLEAR_CHAT) or ctl.get(CONTROL_CLEAR_SESSION)
                ):
                    sess.notify_inbox()
                    continue
                inbox = _inbox_path(name)
                if not inbox.exists():
                    continue
                items = read_json_file(inbox, default=[])
                if isinstance(items, list) and items:
                    sess.notify_inbox()
            except Exception as exc:
                log.warning("[%s] sweep error: %s", name, exc)

    def shutdown(self) -> None:
        """Graceful shutdown.

        1. Mark every internal agent as `status: "offline"` in agents.json
           BEFORE tearing down sessions, so any concurrent reader (the
           main agent's `[AGENTS]` panel, register-internal-agent --list,
           etc.) sees the right state immediately. The deactivated state
           is preserved so operators can still see explicit deactivation.
        2. Stop each session. Each session has been persisting its SDK
           `session_id` after every turn (see _save_session_id), so the
           saved state on disk is enough to resume the conversation
           verbatim on the next daemon start.
        """
        names = list(self._sessions.keys())
        if names:
            mark_internal_agents_offline(names)
        for name in names:
            try:
                self._sessions[name].stop()
            except Exception as exc:
                log.warning("Shutdown %s failed: %s", name, exc)
        self._sessions.clear()


def mark_internal_agents_offline(names: list[str]) -> None:
    """Flip every named internal agent in agents.json to status='offline'.

    Used by the daemon's graceful shutdown. Agents already in
    `deactivated` state are left alone so an operator's deactivation
    decision is not silently overwritten on restart.
    """
    if not names:
        return
    target = set(names)

    def _rw(items):
        if not isinstance(items, list):
            return items
        for a in items:
            if not isinstance(a, dict):
                continue
            if a.get("type") != "internal":
                continue
            if a.get("name") not in target:
                continue
            if a.get("status") == "deactivated":
                continue
            a["status"] = "offline"
        return items

    locked_json_rw(_rw, json_file=AGENTS_FILE, default=[])


def mark_internal_agents_online(names: list[str]) -> None:
    """Flip every named internal agent in agents.json to status='online'.

    Called from `Fleet.reconcile` for every successfully-running session
    on each sweep. This is the symmetric counterpart of
    ``mark_internal_agents_offline`` — without it, agents marked offline
    on the previous shutdown stay offline forever in agents.json even
    after the daemon reconnects them, which makes the portal show stale
    state. Only writes when the on-disk status would actually change so
    we don't pay a write+lock cost every 10 s for steady-state agents.
    Agents in `deactivated` state are intentionally left alone.
    """
    if not names:
        return
    target = set(names)

    def _rw(items):
        if not isinstance(items, list):
            return items
        for a in items:
            if not isinstance(a, dict):
                continue
            if a.get("type") != "internal":
                continue
            if a.get("name") not in target:
                continue
            if a.get("status") == "deactivated":
                continue
            if a.get("status") != "online":
                a["status"] = "online"
        return items

    locked_json_rw(_rw, json_file=AGENTS_FILE, default=[])


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _configure_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    HEARTBEAT_DIR.mkdir(parents=True, exist_ok=True)
    INTERNAL_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE),
            logging.StreamHandler(sys.stdout),
        ],
    )


def main() -> int:
    _configure_logging()
    log.info("=" * 60)
    log.info("Internal Agent Chat daemon starting")
    log.info("=" * 60)

    # Move any pre-existing chat files into /agent/memory/chat/<name>/.
    # Idempotent (sentinel file inside CHAT_DIR), so cheap to call on every
    # start. Without this, an upgrade from the legacy layout would leave
    # the daemon reading empty new files while the real history sits at
    # the old paths.
    try:
        report = migrate_chat_layout()
        if not report.get("skipped"):
            log.info("chat-layout migration: %s", report)
    except Exception as exc:
        log.error("chat-layout migration failed: %s", exc, exc_info=True)
        surface_error("internal_agent_chat", exc, context="migrate_chat_layout")

    fleet = Fleet()
    stop_requested = {"v": False}

    def _handle_shutdown(signum, frame):
        log.info("Received signal %s, shutting down...", signum)
        stop_requested["v"] = True

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    try:
        while not stop_requested["v"]:
            try:
                fleet.reconcile()
                fleet.sweep_inboxes()
            except Exception as exc:
                log.error("Sweep error: %s", exc, exc_info=True)
                surface_error("internal_agent_chat", exc, context="sweep")
            try:
                HEARTBEAT_FILE.write_text(str(time.time()))
            except OSError:
                pass
            # Sleep in 1s slices so SIGTERM lands quickly.
            for _ in range(SWEEP_SECONDS):
                if stop_requested["v"]:
                    break
                time.sleep(1)
    finally:
        log.info("Shutting down sessions...")
        fleet.shutdown()
        log.info("Internal Agent Chat daemon stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
