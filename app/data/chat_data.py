"""Chat data layer — persisted chat history, system prompt, and the ClaudeChat
SDK adapter (claude-agent-sdk) used by the Chat drawer pane (app/chat.py).

ClaudeChat is a sync adapter with non-blocking streaming: a background daemon
thread owns an asyncio event loop and a persistent ClaudeSDKClient.

The portal is the "main" chat surface: history, archive and the SDK resume id
live under /agent/memory/chat/main/ (see ``services/shared.py`` — CHAT_DIR).
"""

import asyncio
import atexit
import json
import os
import queue
import sys
import threading
import weakref
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    CLIJSONDecodeError,
    ProcessError,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from claude_agent_sdk.types import StreamEvent

from app.data._cache import _cache_clear_all, _mfile_cache
from app.shared import AGENT_DIR, PORTAL_CONFIG_PATH, _write_json_atomic

# Pull the chat-path helpers + migrator from services/shared.py. Same sys.path
# bootstrap as scripts/register_internal_agent.py, so the bare-name
# `import shared` yields the *same* module instance the daemon uses (avoids the
# dual-cache problem of `import services.shared` + `import shared`).
_services_dir = str(Path(__file__).resolve().parents[2] / "services")
if _services_dir not in sys.path:
    sys.path.insert(0, _services_dir)
from shared import (  # noqa: E402
    EFFORT_LEVELS,  # noqa: F401 — used by app/chat.py
    PORTAL_MODEL_CHOICES,  # noqa: F401 — used by app/chat.py
    FATAL_SDK_ERROR_HINTS as _FATAL_SDK_ERROR_HINTS,
    chat_history_path as _chat_history_path,
    ensure_chat_dir as _ensure_chat_dir,
    load_session_id as _shared_load_session_id,
    migrate_chat_layout as _migrate_chat_layout,
    save_session_id as _shared_save_session_id,
    sdk_buffer_size_kwargs as _sdk_buffer_size_kwargs,
    sdk_effort_kwargs as _sdk_effort_kwargs,
    session_path as _session_path,
)

_PORTAL_CHAT_NAME = "main"

# Failures that mean the `claude` subprocess / its stdout reader is gone. The
# SDK runs its stdout reader as a background task; when that task dies it
# pushes one `{"type": "error"}` then `{"type": "end"}` and exits, so every
# later turn on the same ClaudeSDKClient returns nothing (and can block on
# `receive_response()` forever). We flag the instance broken and let
# the UI layer rebuild it, resuming the persisted session_id.
#
# The isinstance tuple is only a fast path for errors raised directly at us
# (e.g. `connect()`/`query()` failures); `_FATAL_SDK_ERROR_HINTS` does the real
# work, because anything surfacing through the reader task arrives as a bare
# `Exception(str(e))` with the SDK error class stripped.
_FATAL_SDK_ERRORS = (CLIConnectionError, CLIJSONDecodeError, ProcessError)

SYSTEM_MD = Path(f"{AGENT_DIR}/system.md")
CONSTITUTION_MD = Path(f"{AGENT_DIR}/constitution.md")
PORTAL_CONFIG = Path(PORTAL_CONFIG_PATH)
CLAUDE_SYSTEM_PROMPT_MD = Path("/home/agent/claude-system-prompt.md")
CONTAINER_NAME = os.environ.get("CONTAINER_NAME", "myagent")


def build_system_prompt(chat_history: list[dict] | None = None) -> str:
    """Build system prompt from system.md + constitution.md + public URL + optional chat history.

    Sections are wrapped in XML tags so that boundaries remain unambiguous when
    concatenated with other markdown content (e.g. by agent.sh). The first three
    sections (`agent_system_prompt`, `agent_constitution`, `public_url`) are
    kept in lock-step — same tag names, same order — with `heartbeat.sh`'s
    `build_system_prompt`, so all three entry points (heartbeat shell agent,
    chat tab, internal-agent daemon) hand the SDK an identically-shaped header.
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
    # Inject public hostname if configured
    if PORTAL_CONFIG.exists():
        try:
            cfg = json.loads(PORTAL_CONFIG.read_text())
            public_url = cfg.get("public_url", "")
            if public_url:
                parts.append("<public_url>")
                parts.append(f"This agent is accessible at: {public_url}")
                parts.append(
                    "When sharing links with the user (portal, file explorer, workspace files, "
                    "generated reports), use this public URL as the base instead of localhost:8080. "
                    "For example:\n"
                    f"- Portal: {public_url}/app/\n"
                    f"- Static Web: {public_url}/web/ (static files from /agent/web/)\n"
                    f"- File Explorer: {public_url}/_/agent/ (only files under /agent/)\n"
                    f"- Workspace files: {public_url}/_/agent/workspace/path/to/<filename>"
                )
                parts.append(
                    "Note: For internal operations (curl, health checks, Caddy admin API), "
                    "continue using localhost."
                )
                parts.append("</public_url>")
        except (json.JSONDecodeError, OSError):
            pass
    if chat_history:
        parts.append("<previous_chat_history>")
        parts.append(
            "Below is the conversation history from the previous session. Use it for context."
        )
        # Cap injected history to avoid exceeding context window limits
        max_chars = 8000
        recent = chat_history[-20:]
        total = 0
        trimmed: list[dict] = []
        for msg in reversed(recent):
            entry_len = len(msg.get("content", "")) + len(msg.get("role", "")) + 10
            if total + entry_len > max_chars:
                break
            trimmed.append(msg)
            total += entry_len
        trimmed.reverse()
        for msg in trimmed:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            parts.append(f"**{role}**: {content}")
        parts.append("</previous_chat_history>")
    if CLAUDE_SYSTEM_PROMPT_MD.exists():
        parts.append("<claude_system_prompt>")
        parts.append(CLAUDE_SYSTEM_PROMPT_MD.read_text())
        parts.append("</claude_system_prompt>")
    return "\n".join(parts)


# ── Chat history helpers ───────────────────────────────────────
MAX_CHAT_HISTORY = 200  # cap persisted messages

# Move legacy chat files (memory/chat_history.json, memory/chat_meta.json,
# messages/internal/<name>/chat_history*.json, memory/sessions/internal/<name>.session)
# into the unified /agent/memory/chat/<name>/ layout. Idempotent — a sentinel
# inside CHAT_DIR makes subsequent calls cheap. Done at import so the very first
# load_chat_history() call hits the new path even if the daemon hasn't run yet.
try:
    _migrate_chat_layout()
    _ensure_chat_dir(_PORTAL_CHAT_NAME)
except Exception:
    # Non-fatal: chat still works against the new path; the daemon's own
    # startup retries the migration if anything was left behind.
    pass


@_mfile_cache(lambda: str(_chat_history_path(_PORTAL_CHAT_NAME)), list)
def _load_chat_history_cached(data):
    """chat_history.json — mtime-cached (shared object: never mutate)."""
    return data if isinstance(data, list) else []


def load_chat_history() -> list:
    """Load chat history from disk (a fresh copy, safe to mutate)."""
    return list(_load_chat_history_cached() or [])


def save_chat_history(messages: list) -> None:
    """Persist chat messages to disk (capped at MAX_CHAT_HISTORY)."""
    path = _chat_history_path(_PORTAL_CHAT_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(str(path), messages[-MAX_CHAT_HISTORY:], indent=2)
    _cache_clear_all()


def append_chat_message(role: str, content: str) -> list:
    """Append one message to the persisted history and return the new list."""
    msgs = load_chat_history()
    msgs.append({"role": role, "content": content})
    save_chat_history(msgs)
    return msgs


# ── Chat SDK session id (survives portal reloads) ──────────────
def load_chat_session_id() -> str | None:
    """Return the persisted Claude SDK session id of the Chat pane (or None)."""
    return _shared_load_session_id(_PORTAL_CHAT_NAME)


def save_chat_session_id(session_id: str | None) -> None:
    """Persist (or clear, with None) the Chat pane's SDK resume id."""
    if (session_id or None) == load_chat_session_id():
        return
    if session_id:
        _shared_save_session_id(_PORTAL_CHAT_NAME, session_id)
    else:
        _session_path(_PORTAL_CHAT_NAME).write_text("")


# ── Module-level cleanup helpers (used by atexit + weakref.finalize) ───────


# Tracks (loop_id, sdk_id) tuples that have already been torn down, so that
# weakref.finalize + atexit + explicit close() racing does not re-disconnect
# an already-closed SDK transport.
_SHUTDOWN_DONE: set[tuple[int, int]] = set()
_SHUTDOWN_LOCK = threading.Lock()


def _shutdown_chat_resources(loop, sdk, thread) -> None:
    """Best-effort tear-down of an asyncio loop, SDK client, and daemon thread.

    Module-level (not a method) so it can be called from a weakref.finalize
    callback without keeping the ClaudeChat instance alive. Idempotent:
    repeated calls for the same (loop, sdk) pair are a no-op.
    """
    key = (id(loop), id(sdk))
    with _SHUTDOWN_LOCK:
        if key in _SHUTDOWN_DONE:
            return
        _SHUTDOWN_DONE.add(key)
    try:
        if loop is not None and loop.is_running() and sdk is not None:

            async def _shutdown():
                try:
                    await sdk.disconnect()
                finally:
                    loop.stop()

            try:
                fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
                fut.result(timeout=5)
            except Exception:
                pass
        elif sdk is not None:
            # Loop is already dead but the SDK may still own a child process.
            # Try a synchronous best-effort terminate on whatever transport it
            # exposes — attribute names vary across claude-agent-sdk versions
            # so we probe a few rather than hard-coding one.
            for attr in ("_transport", "transport", "_process", "process"):
                obj = getattr(sdk, attr, None)
                if obj is None:
                    continue
                proc = getattr(obj, "process", obj)
                for action in ("terminate", "kill"):
                    fn = getattr(proc, action, None)
                    if callable(fn):
                        try:
                            fn()
                        except Exception:
                            pass
                        break
                break
    except Exception:
        pass
    try:
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
    except Exception:
        pass


def _atexit_close_chat(ref) -> None:
    """atexit callback that closes a ClaudeChat instance via weakref.

    Using a weakref means atexit does not pin the instance in memory — if it
    has already been GC'd / closed, this is a no-op.
    """
    inst = ref()
    if inst is None:
        return
    try:
        inst.close()
    except Exception:
        pass


class ClaudeChat:
    """Sync adapter for claude-agent-sdk.

    A background daemon thread runs an asyncio event loop with a persistent
    ClaudeSDKClient.  Public API:

    - send(prompt)   — blocking, returns full response text (for programmatic use)
    - submit(prompt) — non-blocking, starts background streaming
    - poll()         — non-blocking, drains available typed events from the queue
    - is_streaming() — True while a submit() is in progress
    - is_alive()     — True if the background thread and the ``claude``
                       subprocess are both usable
    - close()        — disconnect and stop
    """

    def __init__(
        self,
        resume_session_id: str | None = None,
        chat_history: list[dict] | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sdk: ClaudeSDKClient | None = None
        self._ready = threading.Event()
        self._error: Exception | None = None
        self._lock = threading.Lock()
        self._submit_lock = threading.Lock()
        self._closed = False
        # Set when the SDK transport dies mid-turn (see _FATAL_SDK_ERRORS).
        # Makes is_alive() report False so the singleton gets rebuilt.
        self._broken = False
        self._resume_session_id = resume_session_id
        self._chat_history = chat_history or []
        # Connect-time SDK overrides: the SDK maps them onto `claude --model`
        # / `--effort` when it spawns the subprocess, so changing them on a
        # live client does nothing — the portal tears the singleton down and
        # rebuilds it instead (see `apply_settings` in app/chat.py).
        self._model = model
        self._effort = effort
        self._session_id: str | None = None

        # Streaming state (for submit/poll pattern)
        self._chunk_q: queue.Queue | None = None
        self._done_event: threading.Event | None = None
        self._stream_future: asyncio.Future | None = None

        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        # Block until SDK is connected (or failed)
        if not self._ready.wait(timeout=30):
            # Connect timed out — best-effort cleanup so we don't leak the
            # daemon thread + a possibly half-spawned `claude` subprocess.
            _shutdown_chat_resources(self._loop, self._sdk, self._thread)
            raise TimeoutError("Claude SDK client did not connect within 30s")
        if self._error is not None:
            # _connect raised — the loop has already exited via _run_loop's
            # except branch, but the SDK may have started a subprocess before
            # failing. Best-effort tear-down.
            _shutdown_chat_resources(self._loop, self._sdk, self._thread)
            raise self._error

        # Register cleanup hooks AFTER the SDK is up, so we never finalize a
        # half-built instance.
        # - weakref.finalize: instance GC'd without close() (e.g.
        #   the daemon thread died and a new instance replaced this one) → still tear down the subprocess.
        # - atexit: portal process exit → disconnect SDK → reap `claude`
        #   child. Wrapped in a weakref so atexit doesn't keep the instance
        #   alive past its natural lifetime.
        self._finalizer = weakref.finalize(
            self,
            _shutdown_chat_resources,
            self._loop,
            self._sdk,
            self._thread,
        )
        self._atexit_ref = weakref.ref(self)
        # Wrap in a per-instance closure so atexit.unregister(self._atexit_cb)
        # in close() only drops THIS instance's hook — atexit.unregister
        # matches by callable identity, not by (callable, args).
        ref = self._atexit_ref
        self._atexit_cb = lambda: _atexit_close_chat(ref)
        atexit.register(self._atexit_cb)

    # ── background thread ─────────────────────────────────────

    def _run_loop(self) -> None:
        """Entry point for the daemon thread — owns the asyncio event loop."""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect())
            self._loop.run_forever()
        except Exception as exc:
            self._error = exc
            self._ready.set()  # unblock __init__ on failure
        finally:
            try:
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception:
                pass
            self._loop.close()

    def _build_options(self) -> ClaudeAgentOptions:
        """Build the SDK options for this session.

        Kept in lock-step with `services/internal_agent_chat.py::_build_options`
        — the two call sites are intentionally identical apart from the
        internal agents' `send_reply` MCP tool and appended system prompt.

        Split out of `_connect` so the options can be asserted in tests
        without spawning a `claude` subprocess.
        """
        return ClaudeAgentOptions(
            **_sdk_buffer_size_kwargs(ClaudeAgentOptions),
            # Both `model` and `effort` are consumed when the SDK spawns the
            # `claude` subprocess. `effort` is a newer option than `model`, so
            # it is passed through a field probe rather than unconditionally.
            **_sdk_effort_kwargs(ClaudeAgentOptions, self._effort),
            model=self._model,
            system_prompt=build_system_prompt(self._chat_history),
            permission_mode="bypassPermissions",
            include_partial_messages=True,
            # Recent claude-agent-sdk versions default newer models (Opus
            # 4.7+) to `display: "omitted"` for extended-thinking output,
            # which silently drops ThinkingBlock content from the stream
            # entirely (no ThinkingBlock is ever constructed — see
            # message_parser.py). Explicitly request summarized thinking
            # text so the portal's "Thinking..." expander keeps working
            # regardless of which model the session resolves to.
            thinking={"type": "adaptive", "display": "summarized"},
            cwd=AGENT_DIR,
            add_dirs=["/home/agent", "/home/agent/.claude", f"{AGENT_DIR}/.claude"],
            setting_sources=["user", "project"],  # Load Skills from filesystem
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
            ],  # Enable Skill tool
            disallowed_tools=["AskUserQuestion"],
            resume=self._resume_session_id,
        )

    async def _connect(self) -> None:
        """Create and connect the SDK client."""
        self._sdk = ClaudeSDKClient(self._build_options())
        await self._sdk.connect()
        self._ready.set()

    # ── async helpers (run on background loop) ────────────────

    async def _async_send(self, prompt: str) -> str:
        """Send prompt, collect and return full response text."""
        await self._sdk.query(prompt)
        parts: list[str] = []
        async for msg in self._sdk.receive_response():
            if isinstance(msg, StreamEvent):
                continue  # skip deltas — we want the final AssistantMessage
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        parts.append(block.text)
            elif isinstance(msg, ResultMessage):
                sid = getattr(msg, "session_id", None)
                if sid:
                    with self._lock:
                        self._session_id = sid
                break
        return "\n".join(parts)

    def _msg_to_events(self, msg, *, streamed_any: bool) -> tuple[list[dict], bool]:
        """Translate one SDK message into zero or more typed event dicts.

        Shared between `_async_stream` (in-turn) and `_async_drain` (Refresh
        button) so the two paths cannot disagree on event shape. Returns
        ``(events, new_streamed_any)``: events to enqueue, and the updated
        `streamed_any` flag that controls whether a final AssistantMessage
        TextBlock should be re-emitted (skip when deltas already covered it).
        """
        events: list[dict] = []
        if isinstance(msg, StreamEvent):
            event = msg.event
            sid = getattr(msg, "session_id", None)
            if sid:
                with self._lock:
                    self._session_id = sid
            if event.get("type") == "content_block_delta":
                text = (event.get("delta") or {}).get("text", "")
                if text:
                    streamed_any = True
                    events.append({"type": "text", "text": text})
        elif isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock) and block.text:
                    if not streamed_any:
                        events.append({"type": "text", "text": block.text})
                elif isinstance(block, ToolUseBlock):
                    events.append(
                        {
                            "type": "tool_use",
                            "name": block.name,
                            "tool_id": block.id,
                            "input": block.input,
                        }
                    )
                elif isinstance(block, ThinkingBlock) and block.thinking:
                    # Guard against empty-string ThinkingBlocks: some
                    # thinking-display configs (or a session without an
                    # explicit `thinking` option) can yield a ThinkingBlock
                    # with `thinking=""` — skip it rather than showing a
                    # blank "Thinking..." expander.
                    events.append({"type": "thinking", "text": block.thinking})
            streamed_any = False
        elif isinstance(msg, SystemMessage):
            events.append({"type": "system", "subtype": msg.subtype, "data": msg.data})
        elif isinstance(msg, ResultMessage):
            sid = getattr(msg, "session_id", None)
            if sid:
                with self._lock:
                    self._session_id = sid
            events.append(
                {
                    "type": "result",
                    "cost": msg.total_cost_usd,
                    "duration_ms": msg.duration_ms,
                    "is_error": msg.is_error,
                    "num_turns": msg.num_turns,
                    "session_id": self._session_id,
                }
            )
        return events, streamed_any

    # Drain window after the turn's ResultMessage. The SDK occasionally
    # pushes follow-up messages 100-1500 ms after the Result on the same
    # receive channel. A short window (the original 50 ms) stranded those
    # in the SDK's internal anyio memory channel, where the *next* turn's
    # iterator picked them up — surfacing as "response to message N
    # appears at the start of turn N+1." 1.5 s catches the common case
    # while keeping turn-end latency bounded.
    _POST_RESULT_DRAIN_TIMEOUT_S = 1.5

    async def _async_stream(
        self, prompt: str, chunk_q: queue.Queue, done_event: threading.Event
    ) -> None:
        """Send prompt, push typed event dicts to *chunk_q*, set done_event when complete.

        Iterates `receive_messages()` directly (rather than `receive_response()`)
        so that after the turn's `ResultMessage` we can keep pulling on the
        *same* iterator for a short drain window — catching any late-arriving
        messages so they do not leak into the next turn. Opening a parallel
        iterator on the SDK's shared receive stream while a query is active
        would steal messages and race this loop, so the in-turn drain must
        reuse this iterator. (See `drain_pending` for the between-turn case.)
        """
        try:
            await self._sdk.query(prompt)
            streamed_any = False
            result_seen = False
            it = self._sdk.receive_messages().__aiter__()
            while True:
                if result_seen:
                    try:
                        msg = await asyncio.wait_for(
                            it.__anext__(),
                            timeout=self._POST_RESULT_DRAIN_TIMEOUT_S,
                        )
                    except (asyncio.TimeoutError, StopAsyncIteration):
                        break
                else:
                    try:
                        msg = await it.__anext__()
                    except StopAsyncIteration:
                        break
                events, streamed_any = self._msg_to_events(
                    msg, streamed_any=streamed_any
                )
                for ev in events:
                    chunk_q.put(ev)
                if isinstance(msg, ResultMessage):
                    result_seen = True
                    # Continue iterating in drain mode to catch any late
                    # post-Result messages on this same iterator.
        except Exception as exc:
            chunk_q.put({"type": "error", "error": self._describe_stream_error(exc)})
            self._mark_broken_if_fatal(exc)
        finally:
            done_event.set()

    @staticmethod
    def _is_fatal_stream_error(exc: Exception) -> bool:
        """True if *exc* means this SDK client can no longer serve turns."""
        if isinstance(exc, _FATAL_SDK_ERRORS):
            return True
        text = str(exc)
        return any(hint in text for hint in _FATAL_SDK_ERROR_HINTS)

    def _mark_broken_if_fatal(self, exc: Exception) -> None:
        """Flag the instance for rebuild when *exc* killed the transport."""
        if self._is_fatal_stream_error(exc):
            with self._lock:
                self._broken = True

    @classmethod
    def _describe_stream_error(cls, exc: Exception) -> str:
        """Human-facing text for a stream failure.

        The SDK's buffer-overflow message ("JSON message exceeded maximum
        buffer size of N bytes") is opaque on its own, so we say what
        actually happened and that the session reconnects itself.
        """
        text = str(exc)
        if "maximum buffer size" in text:
            return (
                "A tool returned more output than the chat transport could "
                "buffer, so this turn was cut short. Reconnecting — please "
                "send the message again, ideally asking for less output at "
                f"once.\n\n_({text})_"
            )
        if cls._is_fatal_stream_error(exc):
            return f"{text}\n\n_Reconnecting the chat session…_"
        return text

    async def _async_drain(self, total_timeout_s: float) -> list[dict]:
        """Pull any messages the SDK has buffered on its receive channel
        without sending a new query.

        Used by the Refresh button to recover late-arriving content that
        slipped past `_async_stream`'s post-result drain window. Must only
        run when no turn is in flight — otherwise it competes with the
        active stream's iterator on the same anyio memory channel.
        """
        events: list[dict] = []
        loop = asyncio.get_event_loop()
        deadline = loop.time() + total_timeout_s
        it = self._sdk.receive_messages().__aiter__()
        streamed_any = False
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                per_msg_timeout = min(0.2, remaining)
                try:
                    msg = await asyncio.wait_for(
                        it.__anext__(), timeout=per_msg_timeout
                    )
                except (asyncio.TimeoutError, StopAsyncIteration):
                    break
                new_events, streamed_any = self._msg_to_events(
                    msg, streamed_any=streamed_any
                )
                events.extend(new_events)
        except Exception as exc:
            events.append({"type": "error", "error": self._describe_stream_error(exc)})
            self._mark_broken_if_fatal(exc)
        return events

    # ── public API ────────────────────────────────────────────

    def send(self, prompt: str, timeout: float = 300) -> str:
        """Blocking send. Returns full response text.

        Does NOT hold `_lock` across the wait: `_async_send` takes the same
        non-reentrant lock on the loop thread to store the session_id, so
        holding it here would self-deadlock — and would also block
        `is_alive()` (which takes `_lock`) for the whole timeout.
        """
        future = asyncio.run_coroutine_threadsafe(
            self._async_send(prompt),
            self._loop,
        )
        return future.result(timeout=timeout)

    def submit(self, prompt: str) -> None:
        """Non-blocking: start processing prompt in background.

        Call poll() afterwards to drain results.
        Call is_streaming() to check if the stream has finished.

        Serialized via _submit_lock so that if a previous turn is still
        in-flight, this call interrupts it and waits for its consumer to
        finish (consuming the resulting ResultMessage and draining any tail)
        before issuing the new query. That ordering is what prevents stale
        SDK messages from surfacing as the next turn's response.
        """
        with self._submit_lock:
            with self._lock:
                if self._closed:
                    raise RuntimeError("ClaudeChat session is closed")
                prev_future = self._stream_future
                prev_done = self._done_event

            if prev_future is not None and not prev_future.done():
                # Ask the SDK to end the in-flight turn cleanly so the
                # consumer can drain the tail and exit on its own.
                try:
                    int_fut = asyncio.run_coroutine_threadsafe(
                        self._sdk.interrupt(), self._loop
                    )
                    try:
                        int_fut.result(timeout=2)
                    except Exception:
                        pass
                except Exception:
                    pass
                settled = prev_done.wait(timeout=5) if prev_done is not None else False
                if not settled and not prev_future.done():
                    # Interrupt didn't take — fall back to hard cancel.
                    prev_future.cancel()

            with self._lock:
                self._chunk_q = queue.Queue()
                self._done_event = threading.Event()
                self._stream_future = asyncio.run_coroutine_threadsafe(
                    self._async_stream(prompt, self._chunk_q, self._done_event),
                    self._loop,
                )

    def poll(self) -> list[dict]:
        """Non-blocking: drain all available events from the queue right now.

        Returns a list of typed event dicts (may be empty if nothing new).
        Event types: "text", "tool_use", "thinking", "system", "result", "error".
        """
        if self._chunk_q is None:
            return []
        events = []
        while True:
            try:
                item = self._chunk_q.get_nowait()
                events.append(item)
            except queue.Empty:
                break
        return events

    def is_streaming(self) -> bool:
        """True if a submit() stream is in progress (not yet finished)."""
        if self._done_event is None:
            return False
        return not self._done_event.is_set()

    def drain_pending(self, total_timeout_s: float = 2.0) -> list[dict]:
        """Drain SDK-buffered messages without sending a new query.

        Returns the typed event dicts collected (same shape as `poll()`).
        Safe to call only when no turn is in flight; while streaming, the
        active `_async_stream` owns the receive iterator and a parallel
        drain would steal messages. We hold `_submit_lock` so `submit()`
        cannot start a new turn mid-drain.
        """
        with self._submit_lock:
            if self.is_streaming():
                return []
            if self._closed or self._sdk is None:
                return []
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._async_drain(total_timeout_s), self._loop
                )
                return fut.result(timeout=total_timeout_s + 2.0)
            except Exception:
                return []

    def is_alive(self) -> bool:
        """Return True if the background thread is running AND the SDK
        transport is still usable.

        The daemon thread survives a dead `claude` subprocess, so thread
        liveness alone is not enough: without the `_broken` check the portal
        would keep handing prompts to a client whose stdout reader has already
        raised, and every turn would fail the same way. `_subprocess_alive`
        additionally catches a CLI killed between turns (e.g. OOM).
        """
        with self._lock:
            if self._broken:
                return False
        return self._thread.is_alive() and self._subprocess_alive()

    def _subprocess_alive(self) -> bool:
        transport = getattr(self._sdk, "_transport", None)
        if transport is None:
            # Connected clients always have a transport; None = disconnected.
            return self._sdk is None or not self._ready.is_set()
        is_ready = getattr(transport, "is_ready", None)
        try:
            if callable(is_ready) and not is_ready():
                return False
        except Exception:
            pass
        process = getattr(transport, "_process", None)
        if process is None:
            return True
        return getattr(process, "returncode", None) is None

    @property
    def is_closed(self) -> bool:
        """Return True if close() has been called."""
        return self._closed

    @property
    def session_id(self) -> str | None:
        """Return the current SDK session ID (captured from responses)."""
        with self._lock:
            return self._session_id

    def interrupt(self) -> None:
        """Best-effort cancel of the in-flight stream WITHOUT closing the SDK.

        Used by the "Stop" button so an abandoned turn (and any tool
        calls it would have made) actually stops on the server side, instead
        of leaking until the next user prompt.

        Serialized via ``_submit_lock`` so we can't race ``submit()`` and end
        up SDK-interrupting the *next* turn after this one has already
        completed (the SDK's ``interrupt()`` cancels whatever is currently
        active, not a specific future).
        """
        with self._submit_lock:
            with self._lock:
                if self._closed or self._loop is None or self._sdk is None:
                    return
                future = self._stream_future
                done = self._done_event
            if future is None or future.done():
                return
            try:
                int_fut = asyncio.run_coroutine_threadsafe(
                    self._sdk.interrupt(), self._loop
                )
                try:
                    int_fut.result(timeout=2)
                except Exception:
                    pass
            except Exception:
                pass
            # Only wait/cancel if it's still the same in-flight turn.
            with self._lock:
                still_current = future is self._stream_future
            if not still_current:
                return
            if done is not None:
                done.wait(timeout=5)
            if not future.done():
                future.cancel()

    def close(self) -> None:
        """Disconnect the SDK client and stop the background loop."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        # Cancel any in-flight stream
        if self._stream_future is not None and not self._stream_future.done():
            self._stream_future.cancel()
        if self._loop is not None and self._loop.is_running():

            async def _shutdown():
                if self._sdk is not None:
                    await self._sdk.disconnect()
                self._loop.stop()

            fut = asyncio.run_coroutine_threadsafe(_shutdown(), self._loop)
            try:
                fut.result(timeout=10)
            except Exception:
                pass
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            # The disconnect hung — kill the `claude` subprocess directly so it
            # doesn't outlive us, and stop the loop.
            transport = getattr(self._sdk, "_transport", None)
            process = getattr(transport, "_process", None)
            try:
                if process is not None and process.returncode is None:
                    process.kill()
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
        # Detach lifetime hooks now that we've cleaned up explicitly.
        try:
            if getattr(self, "_finalizer", None) is not None:
                self._finalizer.detach()
        except Exception:
            pass
        try:
            cb = getattr(self, "_atexit_cb", None)
            if cb is not None:
                atexit.unregister(cb)
        except Exception:
            pass
