"""Claude Code Chat — drawer pane (``#section-chat``).

Interactive chat with Claude Code via claude-agent-sdk. The SDK adapter
(``ClaudeChat``), system prompt and history persistence live in
``app.data.chat_data``; this module holds the UI and the turn state machine.

One ClaudeChat per portal *process* (module-level singleton guarded by a
lock): per-browser SDK subprocesses would never be released because
browser state outlives any connection. The in-flight turn buffer (streamed
text + tool/thinking events) sits next to the singleton because the SDK
queue can only be drained once — every browser polling sees the same live
bubble and the turn is committed to history exactly once. The persisted
history file is the source of truth and is re-read on each render.

The SDK connection is made lazily after the page paints (``chat/connect``)
so a cold ``claude`` spawn never blocks the page render.

Streaming: while a turn is in flight the live bubble polls ``chat/stream``
every second; when the turn finishes, the poll response re-targets
``#chat-root`` and re-renders the whole section (which stops polling).

Other components can queue a prompt for the chat by setting
``ui.state(sess)["chat_pending_prompt"] = "..."`` and then emitting the
``chatPending`` HTMX event (response header ``HX-Trigger: chatPending``);
``#chat-root`` listens for it and re-renders, submitting the prompt.

Routes:
    GET  /chat           → whole section
    GET  /chat/connect   → build the SDK singleton if needed, return status
    GET  /chat/stream    → live bubble (or the full section when the turn ended)
    POST /chat/send      → submit a prompt
    POST /chat/clear     → clear the history and discard the SDK session, so
                           the next prompt starts without any resumed context
                           (refused while a reply is streaming)
    POST /chat/stop      → interrupt the reply that is streaming
    POST /chat/refresh   → pull late SDK messages and re-read the history
    POST /chat/settings  → change model / effort (reconnects, same conversation)
    POST /chat/retry     → retry a failed connection

Resilience:
    * The SDK session id is persisted (``chat_data.save_chat_session_id``)
      and reloaded at import, so a uvicorn ``--reload`` resumes the session.
    * ``shutdown()`` (called from the ASGI lifespan) saves a partial reply
      with an "interrupted" note before the worker dies.
    * A turn that ends with an error (or a dead ``claude`` subprocess) drops
      the shared client so the next prompt reconnects.
"""

from __future__ import annotations

import json
import threading

from fasthtml.common import (
    Code,
    Div,
    Form,
    Li,
    NotStr,
    P,
    Pre,
    Script,
    Span,
    Style,
    Textarea,
    Ul,
    to_xml,
)
from markdown_it import MarkdownIt
from starlette.responses import HTMLResponse

from app import ui
from app.data import load_chat_sdk_settings, save_portal_config
from app.data.chat_data import (
    CONTAINER_NAME,
    EFFORT_LEVELS,
    PORTAL_MODEL_CHOICES,
    ClaudeChat,
    append_chat_message,
    load_chat_history,
    load_chat_session_id,
    save_chat_history,
    save_chat_session_id,
)

POLL_SECONDS = 1
INTERRUPTED_NOTE = "_(Interrupted by a portal reload.)_"

# Model output is rendered as markdown with raw HTML escaped.
_MD_SAFE = MarkdownIt("gfm-like", {"html": False, "linkify": False})


def _md(text) -> Div:
    return Div(NotStr(_MD_SAFE.render(str(text or ""))), cls="md")


# Event types that carry no visible content in the live chat bubble (see
# `_live_msg`, which only branches on
# "tool_use_group" / "thinking"). The SDK interleaves a SystemMessage
# ("status") between every consecutive tool call — one per tool, e.g.
# tool, status, tool, status, tool — so treating them as run-breakers would
# defeat the grouping almost entirely. They must stay transparent: skipped
# from the grouped output (nothing renders them anyway) and *not* counted
# as a break between tool_use runs.
_TRANSPARENT_EVENT_TYPES = {"system", "result", "error"}


def _group_tool_events(events: list[dict]) -> list[dict]:
    """Collapse consecutive ``tool_use`` events into a single grouped event.

    Long tool-call sequences (10+ in a row) otherwise render as one
    caption line each, flooding the chat UI with near-empty lines.
    This merges each *consecutive* run of ``tool_use`` events into one
    ``tool_use_group`` event carrying ``names``: an ordered list of
    ``(tool_name, count)`` pairs for that run. ``text``/``thinking`` events
    pass through unchanged and act as a break between runs, so interleaved
    tool calls (e.g. tool, thinking, tool) still show as two separate
    groups rather than merging across the thinking step. Events in
    `_TRANSPARENT_EVENT_TYPES` (system/result/error) are dropped entirely
    and do NOT break a run — see that constant's docstring for why.
    """
    grouped: list[dict] = []
    run: list[dict] = []

    def _flush() -> None:
        if not run:
            return
        counts: dict[str, int] = {}
        order: list[str] = []
        for ev in run:
            name = ev.get("name", "?")
            if name not in counts:
                order.append(name)
            counts[name] = counts.get(name, 0) + 1
        grouped.append(
            {
                "type": "tool_use_group",
                "names": [(n, counts[n]) for n in order],
                # Preserve the individual calls (name + input), in original
                # order, so the expander can list each invocation's params —
                # the count-collapsed `names` above is only for the summary
                # label.
                "calls": list(run),
            }
        )
        run.clear()

    for ev in events:
        ev_type = ev.get("type")
        if ev_type == "tool_use":
            run.append(ev)
        elif ev_type in _TRANSPARENT_EVENT_TYPES:
            continue
        else:
            _flush()
            grouped.append(ev)
    _flush()
    return grouped


def _format_tool_group_label(names: list[tuple]) -> str:
    """Render a `tool_use_group`'s ``names`` as e.g. ``Read ×3, Bash ×2``."""
    return ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in names)


# Ordered param keys to surface per tool, so the expander detail reads like
# a natural function call (e.g. `Edit("path", "old", "new")`) instead of a
# raw dict dump. Tools not listed here fall back to all input values, in
# whatever order the SDK provided them.
_TOOL_PARAM_KEYS: dict[str, list[str]] = {
    "Read": ["file_path"],
    "Write": ["file_path", "content"],
    "Edit": ["file_path", "old_string", "new_string"],
    "Bash": ["command"],
    "BashOutput": ["bash_id"],
    "KillShell": ["shell_id"],
    "Grep": ["pattern", "path"],
    "Glob": ["pattern", "path"],
    "WebFetch": ["url", "prompt"],
    "WebSearch": ["query"],
    "TodoWrite": ["todos"],
    "Skill": ["skill", "args"],
}

_TOOL_PARAM_MAX_LEN = 60


def _format_tool_call(name: str, tool_input: dict | None) -> str:
    """Render one tool invocation as e.g. ``Read("path/to/file.md")``.

    Picks known param keys in a sensible order per tool (falls back to raw
    input values for unrecognized tools), truncates long values so a single
    huge file write / bash heredoc doesn't blow up the expander.
    """
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    keys = _TOOL_PARAM_KEYS.get(name)
    values = (
        [tool_input[k] for k in keys if k in tool_input]
        if keys
        else list(tool_input.values())
    )

    def _render_value(value) -> str:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        text = text.replace("\n", "\\n")
        if len(text) > _TOOL_PARAM_MAX_LEN:
            text = text[: _TOOL_PARAM_MAX_LEN - 1] + "…"
        return json.dumps(text)

    args = ", ".join(_render_value(v) for v in values)
    return f"{name}({args})"


def _reply_text(text: str, events: list[dict]) -> str:
    """History text for a turn; a turn without text still leaves a record."""
    if text:
        return text
    bits = []
    if any(ev.get("type") == "thinking" for ev in events):
        bits.append("_(thinking only)_")
    groups = [g for g in _group_tool_events(events) if g["type"] == "tool_use_group"]
    if groups:
        labels = ", ".join(_format_tool_group_label(g["names"]) for g in groups)
        bits.append("Used tools: " + labels)
    return " ".join(bits)


# ── Process-level singleton + in-flight turn buffer ──────────────────────
_LOCK = threading.RLock()  # guards _CHAT / _TURN / _SESSION_ID (held briefly)
_BUILD_LOCK = threading.Lock()  # serializes SDK (re)connects
_CHAT: ClaudeChat | None = None
_CONNECT_ERROR: str | None = None  # cached failure (cleared by Retry)


def _initial_session_id() -> str | None:
    try:
        return load_chat_session_id()
    except Exception:  # noqa: BLE001 — never break the import over this
        return None


# Captured for resumption on reconnect; persisted so a reload resumes it.
_SESSION_ID: str | None = _initial_session_id()
# "n" counts turns: it keys the live bubble's expander ids.
_TURN: dict = {"streaming": False, "text": "", "events": [], "n": 0}


def _turn_reset() -> None:
    _TURN["streaming"] = False
    _TURN["text"] = ""
    _TURN["events"] = []


def _absorb(events: list[dict]) -> None:
    for ev in events:
        _TURN["events"].append(ev)
        if ev.get("type") == "text":
            _TURN["text"] += ev.get("text", "")
        elif ev.get("type") == "error":
            _TURN["text"] += f"\n\n**Error:** {ev.get('error')}"


def _alive(chat: ClaudeChat | None) -> bool:
    try:
        return chat is not None and chat.is_alive() and not chat.is_closed
    except Exception:
        return False


def _get_or_create_chat() -> ClaudeChat | None:
    """Return a live ClaudeChat, (re)building it when missing or dead.

    Blocks up to 30s while a new ``claude`` subprocess connects (only the
    build lock is held, so renders / stream polls are not blocked). A failure
    is cached in ``_CONNECT_ERROR`` so it does not re-block every request.
    """
    global _CHAT, _CONNECT_ERROR, _SESSION_ID
    with _BUILD_LOCK:
        if _CONNECT_ERROR is not None:
            return None
        old = _CHAT
        if _alive(old):
            return old
        with _LOCK:
            if _TURN["streaming"]:
                # The client died mid-turn: keep what it already delivered
                # (incl. the error that explains it) before replacing it.
                _finish_turn(old)
            _drop_chat(old)
        try:
            sdk_settings = load_chat_sdk_settings()
            built = ClaudeChat(
                resume_session_id=_SESSION_ID,
                chat_history=load_chat_history(),
                model=sdk_settings.get("model"),
                effort=sdk_settings.get("effort"),
            )
        except Exception as exc:  # noqa: BLE001
            _CONNECT_ERROR = str(exc) or exc.__class__.__name__
            with _LOCK:
                _CHAT = None
                if _SESSION_ID:
                    # A stale resume id can make every connect fail: let
                    # "Retry connection" start a fresh session (the history
                    # is still injected into the system prompt).
                    _SESSION_ID = None
                    try:
                        save_chat_session_id(None)
                    except Exception:  # noqa: BLE001
                        pass
            return None
        with _LOCK:
            _CHAT = built
        return built


def _remember_session(chat: ClaudeChat | None) -> None:
    """Capture the chat's SDK session id and persist it (best effort)."""
    global _SESSION_ID
    sid = None
    if chat is not None:
        try:
            sid = chat.session_id
        except Exception:  # noqa: BLE001
            sid = None
    if sid:
        _SESSION_ID = sid
    try:
        save_chat_session_id(_SESSION_ID)
    except Exception:  # noqa: BLE001
        pass


def _close_async(chat: ClaudeChat) -> None:
    """Close a client off the request path (close() may block for seconds)."""

    def _run():
        try:
            chat.close()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_run, daemon=True, name="chat-close").start()


def _drop_chat(chat: ClaudeChat | None) -> None:
    """Forget the shared client (if it is still current) so the next prompt
    reconnects. Caller holds ``_LOCK``."""
    global _CHAT
    if chat is not None and chat is _CHAT:
        _CHAT = None
        _close_async(chat)


def _finish_turn(chat: ClaudeChat | None) -> None:
    """Stream complete: final drain, save reply to history, capture session id.

    A turn that errored (or whose ``claude`` subprocess died) drops the shared
    client — it is likely broken — so the next prompt builds a fresh one. If
    that client never produced a session id, the resumed id is probably the
    cause (e.g. a stale persisted id), so it is forgotten too.
    """
    global _SESSION_ID
    if chat is not None:
        _absorb(chat.poll())
    full_text = _reply_text(_TURN["text"], _TURN["events"])
    failed = any(ev.get("type") == "error" for ev in _TURN["events"])
    if full_text:
        append_chat_message("assistant", full_text)
    broken = chat is not None and (failed or not _alive(chat))
    if broken and not chat.session_id:
        _SESSION_ID = None
    _remember_session(chat)
    if broken:
        _drop_chat(chat)
    _turn_reset()


def _tick() -> None:
    """One streaming poll step: drain new events, finish the turn when done."""
    with _LOCK:
        if not _TURN["streaming"]:
            return
        chat = _CHAT
        if chat is None:
            _finish_turn(None)
            return
        _absorb(chat.poll())
        if not chat.is_streaming() or not chat.is_alive():
            _finish_turn(chat)


def _submit(prompt: str) -> str | None:
    """Append the user turn and start streaming. Returns an error string."""
    chat = _get_or_create_chat()
    with _LOCK:
        if not _alive(chat) or chat is not _CHAT:
            return "Chat session is not available. Please check Claude Code CLI authentication."
        if _TURN["streaming"]:
            return "A reply is still streaming — wait for it to finish."
        try:
            chat.submit(prompt)
        except Exception as exc:  # noqa: BLE001 — closed/dead client
            _drop_chat(chat)
            return f"Could not send the prompt ({exc}). Please try again."
        append_chat_message("user", prompt)
        _turn_reset()
        _TURN["streaming"] = True
        _TURN["n"] += 1
        return None


def _stop() -> None:
    """Interrupt the in-flight turn; the stream poll then finishes it normally."""
    with _LOCK:
        chat = _CHAT if _TURN["streaming"] else None
    if chat is not None:
        # interrupt() can block for seconds while the SDK winds the turn down.
        threading.Thread(target=chat.interrupt, daemon=True, name="chat-stop").start()


def _clear() -> bool:
    """Drop history, SDK session and resume id. False while a reply streams.

    Clearing mid-reply would lose the turn's remaining messages, so the user
    has to wait for it or stop it first.
    """
    global _SESSION_ID, _CONNECT_ERROR
    if _TURN["streaming"]:
        return False
    with _BUILD_LOCK, _LOCK:  # not while a client is connecting with the old id
        if _TURN["streaming"]:
            return False
        _drop_chat(_CHAT)
        _SESSION_ID = None
        _CONNECT_ERROR = None
        save_chat_session_id(None)
        save_chat_history([])
        _turn_reset()
    return True


def _refresh() -> tuple[str, str]:
    """Drain late messages into the history. Returns (toast text, toast type)."""
    _tick()
    with _LOCK:
        chat = _CHAT
        if _TURN["streaming"]:
            return "Still streaming — buffered events drained.", "info"
    if not _alive(chat):
        return "No new messages.", "info"
    # Messages the SDK delivered after the turn ended would otherwise only
    # surface with the next prompt.
    events = chat.drain_pending(total_timeout_s=2.0)
    text = "".join(
        (
            ev.get("text", "")
            if ev.get("type") == "text"
            else f"\n\n**Error:** {ev.get('error')}"
        )
        for ev in events
        if ev.get("type") in ("text", "error")
    )
    reply = _reply_text(text, events)
    with _LOCK:
        if chat is not _CHAT:  # cleared or replaced while draining
            return "No new messages.", "info"
        if reply:
            append_chat_message("assistant", reply)
        _remember_session(chat)
        if not _alive(chat):
            _drop_chat(chat)
    if reply:
        return "Loaded a late reply.", "success"
    return "No new messages.", "info"


_SDK_DEFAULT = ""  # form value of the "SDK default" option


def _apply_setting(name: str, value: str) -> str | None:
    """Save one connect-time option and drop the client so it takes effect.

    The SDK turns model/effort into ``claude`` flags when it spawns the
    subprocess, so a live client ignores changes. The resume id is kept: the
    next connect continues the same conversation. Only the changed key is
    written, so two browser tabs cannot overwrite each other's choice.
    Returns an error string when refused.
    """
    global _CONNECT_ERROR
    allowed = PORTAL_MODEL_CHOICES if name == "model" else EFFORT_LEVELS
    if value != _SDK_DEFAULT and value not in allowed:
        return f"Unknown {name}."
    busy = "A reply is still streaming. Change the settings when it finishes."
    if _TURN["streaming"]:
        return busy
    with _BUILD_LOCK, _LOCK:
        if _TURN["streaming"]:
            return busy
        if (load_chat_sdk_settings().get(name) or _SDK_DEFAULT) == value:
            return None
        save_portal_config(f"chat_{name}", value or None)
        _remember_session(_CHAT)
        _drop_chat(_CHAT)
        _CONNECT_ERROR = None
    return None


def shutdown() -> None:
    """Worker shutdown hook (ASGI lifespan): keep what we can across a reload.

    If a turn is streaming, drain the remaining events, commit the partial
    reply with an "interrupted" note, persist the session id and close the
    SDK client. Safe to call when nothing is connected, and idempotent.
    """
    global _CHAT
    with _LOCK:
        chat = _CHAT
        if _TURN["streaming"]:
            if chat is not None:
                try:
                    _absorb(chat.poll())
                except Exception:  # noqa: BLE001
                    pass
            text = _reply_text(_TURN["text"], _TURN["events"]).rstrip()
            try:
                append_chat_message(
                    "assistant",
                    f"{text}\n\n{INTERRUPTED_NOTE}" if text else INTERRUPTED_NOTE,
                )
            except Exception:  # noqa: BLE001
                pass
            _turn_reset()
        _remember_session(chat)
        _CHAT = None
    if chat is not None:
        try:
            chat.close()
        except Exception:  # noqa: BLE001
            pass


# ── Rendering ────────────────────────────────────────────────────────────
_CSS = Style("""
#chat-root { display:flex; flex-direction:column; min-height:calc(100vh - 7.5rem); }
#chat-root .chat-log { flex:1; padding:.2rem 0 .6rem; }
#chat-root .chat-msg { font-size:13.5px; line-height:1.5; }
#chat-root .chat-msg .md > :first-child { margin-top:0; }
#chat-root .chat-msg .md > :last-child { margin-bottom:0; }
#chat-root .chat-msg .md pre { max-width:100%; overflow:auto; font-size:12px; }
#chat-root .chat-msg .md table { display:block; overflow-x:auto; }
#chat-root .live-status { display:flex; align-items:center; gap:.4rem; margin-top:.35rem; }
#chat-root .dot { width:7px; height:7px; border-radius:50%; background:var(--primary); animation:chatpulse 1.2s ease-in-out infinite; }
@keyframes chatpulse { 0%,100% { opacity:.25; } 50% { opacity:1; } }
#chat-root .chat-composer { position:sticky; bottom:-0.9rem; margin:0 -0.9rem -0.9rem; padding:.55rem .9rem .9rem; background:var(--bg-elev); border-top:1px solid var(--border); z-index:2; }
#chat-root .chat-input { display:flex; gap:.4rem; align-items:flex-end; border:1px solid var(--border-strong); border-radius:var(--radius); padding:.3rem; background:var(--surface); }
#chat-root .chat-input:focus-within { border-color:var(--primary); box-shadow:0 0 0 3px var(--primary-soft); }
#chat-root .chat-input textarea { flex:1; resize:none; min-height:2.2rem; max-height:12rem; border:0; background:transparent; color:var(--text); font:inherit; padding:.35rem .5rem; outline:none; field-sizing:content; }
#chat-root .chat-input textarea:disabled { opacity:.6; }
#chat-root .chat-input .ui-btn { margin:0; height:2.2rem; width:2.4rem; padding:0; }
#chat-root .chat-foot { display:flex; align-items:center; justify-content:space-between; gap:.5rem; margin-top:.35rem; }
#chat-root .chat-actions { display:flex; gap:.35rem; }
#chat-root .tool-calls { margin:0; padding-left:1.1rem; font-size:12px; }
#chat-root .chat-hint { color:var(--faint); font-size:11px; }
""")

# Enter sends, Shift+Enter inserts a newline. Keeps the drawer scrolled to the
# newest message after a re-render (and while streaming if already at bottom).
_JS = Script("""
(function(){
  if (window.__chatInputBound) return; window.__chatInputBound = true;
  document.addEventListener('keydown', function(e){
    var t = e.target;
    if (!t || t.id !== 'chat-prompt' || e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
    e.preventDefault();
    if (t.value.trim() && !t.disabled) htmx.trigger(t.form, 'submit');
  });
  function scroller(){ var r = document.getElementById('chat-root'); return r && r.closest('.drawer-body'); }
  function toBottom(){ var s = scroller(); if (s && document.documentElement.dataset.pane === 'chat') s.scrollTop = s.scrollHeight; }
  var near = true;
  document.addEventListener('htmx:beforeSwap', function(){
    var s = scroller(); if (!s) return;
    near = (s.scrollHeight - s.scrollTop - s.clientHeight) < 160;
  });
  document.addEventListener('htmx:afterSettle', function(e){
    var t = e.detail && e.detail.target; if (!t) return;
    if (t.id === 'chat-root' || t.id === 'section-chat') toBottom();
    else if (near && t.id === 'chat-live') toBottom();
  });
  document.addEventListener('click', function(e){
    var b = e.target.closest && e.target.closest('[data-action="drawer"],[data-action="drawer-pane"]');
    if (b && b.dataset.pane === 'chat') setTimeout(toBottom, 30);
  });
  setTimeout(toBottom, 50);
})();
""")


def _chat_msg(role: str, *children, cls: str = "", **kw):
    role = "user" if role == "user" else "assistant"
    return Div(
        Div("🧑" if role == "user" else "🤖", cls="avatar"),
        Div(*children, cls="content"),
        cls=f"chat-msg {role} {cls}".strip(),
        **kw,
    )


def _live_msg():
    """Active stream (in progress, not yet saved to history)."""
    body = [_md(_TURN["text"] or "Processing...")]
    for i, ev in enumerate(_group_tool_events(list(_TURN["events"]))):
        # Stable ids keep an opened expander open across the 1s re-render.
        ev_id = f"chat-ev-{_TURN['n']}-{i}"
        if ev["type"] == "tool_use_group":
            noun = "tools" if len(ev["names"]) > 1 else "tool"
            calls = [
                Li(Code(_format_tool_call(str(c.get("name", "?")), c.get("input"))))
                for c in ev["calls"]
            ]
            body.append(
                ui.expander(
                    f"Used {noun}: {_format_tool_group_label(ev['names'])}",
                    Ul(*calls, cls="tool-calls"),
                    id=ev_id,
                )
            )
        elif ev["type"] == "thinking" and str(ev.get("text") or "").strip():
            body.append(ui.expander("Thinking...", _md(ev.get("text", "")), id=ev_id))
    body.append(
        Div(
            Span(cls="dot"),
            Span("Streaming..." if _TURN["text"] else "Thinking..."),
            cls="live-status ui-caption",
        )
    )
    return _chat_msg(
        "assistant",
        *body,
        id="chat-live",
        hx_get="chat/stream",
        hx_trigger=f"every {POLL_SECONDS}s",
        hx_swap="outerHTML",
    )


def _connect_block():
    """Connection status: warning + Retry on failure, lazy connect otherwise."""
    if _CONNECT_ERROR is not None:
        return Div(
            ui.warning(
                Div(
                    P(f"Could not start Claude Code chat session: {_CONNECT_ERROR}"),
                    P("Make sure Claude Code CLI is authenticated:"),
                    Pre(Code(f"docker exec -it {CONTAINER_NAME} claude")),
                    cls="md",
                )
            ),
            ui.btn(
                "Retry connection",
                hx_post="chat/retry",
                hx_target="#chat-root",
                hx_swap="outerHTML",
            ),
            id="chat-connect",
        )
    if _CHAT is None:
        # Connect after paint; the response replaces this placeholder.
        return Div(
            id="chat-connect",
            hx_get="chat/connect",
            hx_trigger="load",
            hx_swap="outerHTML",
        )
    return Div(id="chat-connect")


def _settings_panel(streaming: bool):
    """Model / effort selectors; a change posts itself and reconnects."""
    saved = load_chat_sdk_settings()

    def select(label, name, choices, help):
        return ui.selectbox(
            label,
            name,
            [(_SDK_DEFAULT, "SDK default"), *((c, c) for c in choices)],
            value=saved.get(name) or _SDK_DEFAULT,
            help=help,
            disabled=streaming,
            hx_post="chat/settings",
            hx_trigger="change",
            hx_target="#chat-root",
            hx_swap="outerHTML",
        )

    return ui.expander(
        "⚙️ Session settings",
        ui.columns(
            select(
                "Model",
                "model",
                PORTAL_MODEL_CHOICES,
                "Leave on 'SDK default' to let the SDK pick the model.",
            ),
            select(
                "Effort",
                "effort",
                EFFORT_LEVELS,
                "How much the model thinks per turn (claude --effort).",
            ),
        ),
        ui.caption(
            "Changing either setting reconnects the chat session — the "
            "conversation is preserved. With effort 'low' the model thinks "
            "minimally, so the 'Thinking…' section may be short or empty."
        ),
        id="chat-settings",
    )


def _foot_btn(label: str, url: str, **kw):
    return ui.btn(
        label, cls="sm", hx_post=url, hx_target="#chat-root", hx_swap="outerHTML", **kw
    )


def render(req, sess, *, notice=None):
    bstate = ui.state(sess)

    # Pending prompt from other components (e.g. "Ask AI" buttons).
    pending_warning = None
    if bstate.get("chat_pending_prompt") and not _TURN["streaming"]:
        pending = bstate.pop("chat_pending_prompt")
        if _submit(pending):
            # Drop the pending prompt when the chat session is unavailable.
            pending_warning = ui.warning(
                Div(
                    P("Chat session is not available. Could not send prompt:"),
                    P(pending[:200]),
                    cls="md",
                )
            )

    streaming = bool(_TURN["streaming"])
    messages = load_chat_history()

    log = [
        _chat_msg(m.get("role", "assistant"), _md(m.get("content", "")))
        for m in messages
    ]
    actions = []
    if streaming:
        actions.append(_foot_btn("■ Stop", "chat/stop", title="Interrupt the reply"))
    if messages:
        actions += [
            _foot_btn(
                "Refresh",
                "chat/refresh",
                title="Pull any pending reply and reload the chat history from disk",
            ),
            _foot_btn(
                "Clear chat",
                "chat/clear",
                hx_confirm="Clear the chat history and start a new Claude session?",
                disabled=streaming,
                title="Wait for the reply to finish or stop it" if streaming else None,
            ),
        ]

    composer = Div(
        Form(
            Textarea(
                name="prompt",
                id="chat-prompt",
                placeholder="Ask Claude Code anything...",
                rows=1,
                disabled=streaming,
                aria_label="Chat message",
            ),
            ui.submit("➤", kind="primary", disabled=streaming, title="Send"),
            hx_post="chat/send",
            hx_target="#chat-root",
            hx_swap="outerHTML",
            hx_disabled_elt="find button",
            cls="chat-input",
        ),
        Div(
            Div("Enter to send · Shift+Enter for a new line", cls="chat-hint"),
            Div(*actions, cls="chat-actions"),
            cls="chat-foot",
        ),
        cls="chat-composer",
    )

    return Div(
        _CSS,
        _JS,
        ui.subheader("Claude Code Chat"),
        ui.caption(
            "Interactive chat with Claude Code (native, powered by Claude Agent SDK)."
        ),
        _settings_panel(streaming),
        _connect_block(),
        notice or "",
        Div(*log, _live_msg() if streaming else "", id="chat-history", cls="chat-log"),
        pending_warning or "",
        composer,
        id="chat-root",
        hx_get="chat",
        hx_trigger="chatPending from:body",
        hx_swap="outerHTML",
    )


def register(rt):
    @rt("/chat")
    def get_chat(req, sess):
        return render(req, sess)

    @rt("/chat/connect")
    def get_connect(req, sess):
        _get_or_create_chat()
        return _connect_block()

    @rt("/chat/stream")
    def get_stream(req, sess):
        _tick()
        if _TURN["streaming"]:
            return _live_msg()
        # Turn finished — re-render the whole section (stops polling, moves
        # the reply into history, re-enables the input).
        return HTMLResponse(
            to_xml(render(req, sess)),
            headers={"HX-Retarget": "#chat-root", "HX-Reswap": "outerHTML"},
        )

    @rt("/chat/send", methods=["post"])
    def post_send(req, sess, prompt: str = ""):
        prompt = (prompt or "").strip()
        if not prompt or _TURN["streaming"]:
            return render(req, sess)
        err = _submit(prompt)
        return render(
            req, sess, notice=ui.error(Div(P(err), cls="md")) if err else None
        )

    @rt("/chat/clear", methods=["post"])
    def post_clear(req, sess):
        notice = None
        if not _clear():
            notice = ui.warning(
                "A reply is still streaming. Clear the chat when it finishes."
            )
        return render(req, sess, notice=notice)

    @rt("/chat/stop", methods=["post"])
    def post_stop(req, sess):
        _stop()
        return render(req, sess)

    @rt("/chat/refresh", methods=["post"])
    def post_refresh(req, sess):
        ui.toast(sess, *_refresh())
        return render(req, sess)

    @rt("/chat/settings", methods=["post"])
    def post_settings(req, sess, model: str | None = None, effort: str | None = None):
        for name, value in (("model", model), ("effort", effort)):
            if value is not None:
                err = _apply_setting(name, value)
                if err:
                    return render(req, sess, notice=ui.warning(err))
        return render(req, sess)

    @rt("/chat/retry", methods=["post"])
    def post_retry(req, sess):
        global _CONNECT_ERROR
        _CONNECT_ERROR = None
        return render(req, sess)
