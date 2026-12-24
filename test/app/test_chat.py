"""Tests for app/chat.py — pure tool-call grouping/formatting helpers.

The first half covers the pure helpers that decide *what* gets grouped and how
it's formatted, plus the SDK option/error helpers; the second half drives the
turn state machine and the routes with a fake client (no real SDK session).

Regression coverage: `_group_tool_events` must merge consecutive tool calls
into one displayed block even when the SDK interleaves invisible
`SystemMessage` ("status") events between them — this is the *actual*
message sequence observed from a live `ClaudeSDKClient` session driving
several Bash/Grep/Read tool calls in a row. An earlier fix that only
tested a clean `tool, tool, thinking, tool` sequence (no `system` events)
passed its unit test but did not fix the live bug, because `SystemMessage`
was being treated as a run-breaker. These tests pin the real interleave
so that regression cannot recur silently.
"""

from __future__ import annotations

import re
import time

import pytest
from fasthtml.common import FastHTML, to_xml
from starlette.testclient import TestClient

import app.chat as chat
import app.data.chat_data as chat_data
from app.chat import (
    ClaudeChat,
    _format_tool_call,
    _format_tool_group_label,
    _group_tool_events,
)


def test_consecutive_tool_calls_merge_into_one_group():
    events = [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.md"}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "b.md"}},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
    ]
    grouped = _group_tool_events(events)
    assert len(grouped) == 1
    assert grouped[0]["type"] == "tool_use_group"
    assert _format_tool_group_label(grouped[0]["names"]) == "Read ×2, Bash"
    assert len(grouped[0]["calls"]) == 3


def test_system_status_events_do_not_break_a_tool_run():
    """Regression: the SDK emits `SystemMessage(subtype="status")` between
    every consecutive tool call in real usage (tool, status, tool, status,
    tool, ...). These must stay invisible to the grouping — they are never
    rendered by the live-bubble loop, so letting them break a run defeats
    the merge almost entirely (one tool call per line again).
    """
    events = [
        {"type": "tool_use", "name": "Bash", "input": {"command": "echo one"}},
        {"type": "system", "subtype": "status", "data": {}},
        {"type": "tool_use", "name": "Grep", "input": {"pattern": "foo"}},
        {"type": "system", "subtype": "status", "data": {}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a.md"}},
        {"type": "system", "subtype": "status", "data": {}},
    ]
    grouped = _group_tool_events(events)
    assert len(grouped) == 1
    group = grouped[0]
    assert group["type"] == "tool_use_group"
    assert _format_tool_group_label(group["names"]) == "Bash, Grep, Read"
    assert [c["name"] for c in group["calls"]] == ["Bash", "Grep", "Read"]


def test_result_and_error_events_are_also_transparent():
    events = [
        {"type": "tool_use", "name": "Bash", "input": {"command": "cmd1"}},
        {"type": "result", "cost": 0.01},
        {"type": "tool_use", "name": "Bash", "input": {"command": "cmd2"}},
        {"type": "error", "error": "transient"},
    ]
    grouped = _group_tool_events(events)
    assert len(grouped) == 1
    assert _format_tool_group_label(grouped[0]["names"]) == "Bash ×2"


def test_thinking_still_breaks_a_tool_run():
    """Unlike system/result/error, `thinking` IS rendered (its own
    expander) — it must remain a real separator between tool bursts."""
    events = [
        {"type": "tool_use", "name": "Bash", "input": {"command": "cmd1"}},
        {"type": "thinking", "text": "pausing to think"},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "x.md"}},
    ]
    grouped = _group_tool_events(events)
    assert [g["type"] for g in grouped] == [
        "tool_use_group",
        "thinking",
        "tool_use_group",
    ]


def test_text_still_breaks_a_tool_run():
    events = [
        {"type": "tool_use", "name": "Bash", "input": {"command": "cmd1"}},
        {"type": "text", "text": "now let me check the other file"},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "x.md"}},
    ]
    grouped = _group_tool_events(events)
    assert [g["type"] for g in grouped] == [
        "tool_use_group",
        "text",
        "tool_use_group",
    ]


def test_format_tool_call_known_tools_render_like_function_calls():
    assert _format_tool_call("Read", {"file_path": "path/to/file.md"}) == (
        'Read("path/to/file.md")'
    )
    assert (
        _format_tool_call(
            "Edit",
            {
                "file_path": "path/to/file.md",
                "old_string": "foo",
                "new_string": "bar",
            },
        )
        == 'Edit("path/to/file.md", "foo", "bar")'
    )
    assert _format_tool_call("Bash", {"command": "gh auth status"}) == (
        'Bash("gh auth status")'
    )


def test_format_tool_call_truncates_long_values():
    rendered = _format_tool_call("Bash", {"command": "x" * 200})
    assert rendered.startswith('Bash("')
    assert len(rendered) < 100


def test_format_tool_call_unknown_tool_falls_back_to_all_values():
    rendered = _format_tool_call("SomeCustomTool", {"a": 1, "b": "hello"})
    assert rendered == 'SomeCustomTool("1", "hello")'


def test_format_tool_call_missing_input_renders_empty_parens():
    assert _format_tool_call("Read", None) == "Read()"


# ---------------------------------------------------------------------------
# Fatal-SDK-error classification.
#
# These are pure classmethods, deliberately tested against the *exact* strings
# the SDK produces. The SDK's stdout reader catches its own exception and
# re-raises it downstream as a bare `Exception(str(e))` (see
# claude_agent_sdk/_internal/query.py::_read_messages), so the original error
# class never reaches us and detection must be substring-based. An earlier fix
# classified by `isinstance` alone and was therefore a silent no-op — these
# tests pin the real wire text so that cannot recur.
#
# `CLIJSONDecodeError` formats as f"Failed to decode JSON: {line[:100]}..." and
# `ProcessError` as f"{message} (exit code: {n})".
# ---------------------------------------------------------------------------

_BUFFER_OVERFLOW_TEXT = (
    "Failed to decode JSON: JSON message exceeded maximum buffer size of "
    "1048576 bytes..."
)


def test_buffer_overflow_is_classified_fatal():
    assert ClaudeChat._is_fatal_stream_error(Exception(_BUFFER_OVERFLOW_TEXT))


def test_dead_subprocess_texts_are_classified_fatal():
    for text in (
        "Cannot write to terminated process",
        "Command failed with exit code -9 (exit code: -9)",
        "BrokenPipeError: [Errno 32] Broken pipe",
        "process is not running",
        "Not connected",
    ):
        assert ClaudeChat._is_fatal_stream_error(Exception(text)), text


def test_ordinary_errors_are_not_classified_fatal():
    for text in (
        "model refused to answer",
        "Tool execution failed: file not found",
        "rate limit exceeded",
    ):
        assert not ClaudeChat._is_fatal_stream_error(Exception(text)), text


def test_buffer_overflow_description_explains_the_cause():
    described = ClaudeChat._describe_stream_error(Exception(_BUFFER_OVERFLOW_TEXT))
    assert "more output than the chat transport could buffer" in described
    # The raw SDK text is retained so operators can still grep for it.
    assert "maximum buffer size" in described


def test_non_fatal_description_is_passed_through_verbatim():
    assert ClaudeChat._describe_stream_error(Exception("boom")) == "boom"


# ---------------------------------------------------------------------------
# _build_options — connect-time SDK overrides (model / effort)
#
# `model` and `effort` are turned into `claude --model` / `--effort` when the
# SDK spawns its subprocess, so they only take effect on a fresh connect. These
# assert the options object itself; the reconnect-on-change behaviour lives in
# `render()` and is covered by app_check smoke testing.
# ---------------------------------------------------------------------------


def _options_only_chat(model=None, effort=None):
    """A ClaudeChat with just enough state for `_build_options` — no connect."""
    chat = ClaudeChat.__new__(ClaudeChat)
    chat._chat_history = []
    chat._resume_session_id = None
    chat._model = model
    chat._effort = effort
    return chat


def test_build_options_defaults_to_sdk_defaults():
    options = _options_only_chat()._build_options()
    assert options.model is None
    assert getattr(options, "effort", None) is None


def test_build_options_forwards_model_and_effort():
    options = _options_only_chat(model="haiku", effort="low")._build_options()
    assert options.model == "haiku"
    assert options.effort == "low"


def test_build_options_effort_independent_of_model():
    options = _options_only_chat(effort="max")._build_options()
    assert options.model is None
    assert options.effort == "max"


# ── turn state machine (fake client) ─────────────────────────────────────


class FakeChat:
    """Stand-in for ClaudeChat: events are queued by the test and drained by poll()."""

    built = 0
    fail_build = False

    def __init__(
        self, resume_session_id=None, chat_history=None, model=None, effort=None
    ):
        if FakeChat.fail_build:
            raise RuntimeError("connect failed (fake)")
        FakeChat.built += 1
        self.resume = resume_session_id
        self.model, self.effort = model, effort
        self.interrupted = False
        self.queue: list[dict] = []
        self.streaming = False
        self.closed = False
        self.dead = False
        self.session_id = None

    def submit(self, prompt):
        self.streaming = True
        self.prompt = prompt

    def poll(self):
        events, self.queue = self.queue, []
        return events

    def is_streaming(self):
        return self.streaming

    def is_alive(self):
        return not self.dead

    @property
    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def interrupt(self):
        self.interrupted = True
        self.streaming = False

    def drain_pending(self, total_timeout_s=2.0):
        return self.poll()


@pytest.fixture
def fake_chat(monkeypatch):
    monkeypatch.setattr(chat, "ClaudeChat", FakeChat)
    FakeChat.built = 0
    FakeChat.fail_build = False
    chat_data.save_chat_history([])
    chat_data.save_chat_session_id(None)
    chat._CHAT = None
    chat._SESSION_ID = None
    chat._CONNECT_ERROR = None
    chat._turn_reset()
    yield
    chat.shutdown()
    chat._CHAT = None
    chat._CONNECT_ERROR = None


@pytest.fixture
def routes(fake_chat):
    app = FastHTML(secret_key="test-secret")  # no .sesskey file in the repo
    chat.register(app.route)
    return TestClient(app)


def _clear_button(html: str) -> str:
    return re.search(r'<button[^>]*hx-post="chat/clear"[^>]*>', html).group(0)


def _history():
    return [m["content"] for m in chat_data.load_chat_history()]


def test_clear_is_refused_while_streaming(routes):
    assert chat._submit("prompt A") is None
    chat._CHAT.queue.append({"type": "text", "text": "partial A"})
    chat._tick()

    assert "disabled" in _clear_button(to_xml(chat.render(None, {})))
    r = routes.post("/chat/clear")
    assert "still streaming" in r.text
    assert _history() == ["prompt A"]
    assert chat._TURN["streaming"]


def test_finished_turn_is_saved_and_clear_works(routes):
    assert chat._submit("prompt A") is None
    c = chat._CHAT
    c.queue.append({"type": "text", "text": "answer A"})
    c.streaming = False
    c.session_id = "sid-1"
    r = routes.get("/chat/stream")

    assert _history() == ["prompt A", "answer A"]
    assert chat_data.load_chat_session_id() == "sid-1"
    assert "disabled" not in _clear_button(r.text)
    routes.post("/chat/clear")
    assert _history() == []


def test_stream_error_drops_client_and_next_prompt_reconnects(routes):
    assert chat._submit("A") is None
    c = chat._CHAT
    c.session_id = "sid-1"
    c.queue.append({"type": "error", "error": "CLI died"})
    c.streaming = False
    chat._tick()

    assert chat._CHAT is None
    time.sleep(0.2)  # client is closed on a background thread
    assert c.closed
    built = FakeChat.built
    assert chat._submit("B") is None
    assert FakeChat.built == built + 1
    assert chat._CHAT.resume == "sid-1"


def test_dead_subprocess_drops_client(routes):
    assert chat._submit("A") is None
    chat._CHAT.dead = True
    chat._tick()
    assert chat._CHAT is None
    assert not chat._TURN["streaming"]


def test_failed_reconnect_shows_retry(routes):
    FakeChat.fail_build = True
    assert chat._submit("A")  # returns an error message
    html = to_xml(chat.render(None, {}))
    assert "Retry connection" in html
    FakeChat.fail_build = False
    routes.post("/chat/retry")
    routes.get("/chat/connect")
    assert chat._CHAT is not None


def test_shutdown_mid_stream_keeps_partial_reply_and_session(fake_chat):
    assert chat._submit("E") is None
    c = chat._CHAT
    c.queue.append({"type": "text", "text": "half of E"})
    chat._tick()
    c.queue.append({"type": "text", "text": " more"})
    c.session_id = "sid-9"

    chat.shutdown()

    assert _history()[-1] == "half of E more\n\n" + chat.INTERRUPTED_NOTE
    assert chat_data.load_chat_session_id() == "sid-9"
    assert c.closed and chat._CHAT is None and not chat._TURN["streaming"]
    chat.shutdown()  # idempotent
    chat.shutdown()


def test_chat_content_is_escaped(fake_chat):
    chat_data.save_chat_history(
        [{"role": "user", "content": "<script>alert(1)</script>"}]
    )
    assert "<script>alert(1)" not in to_xml(chat.render(None, {}))


def _finish(text="answer", sid="sid-1"):
    c = chat._CHAT
    c.queue.append({"type": "text", "text": text})
    c.streaming = False
    c.session_id = sid
    chat._tick()


def test_clear_discards_the_sdk_session(routes):
    assert chat._submit("A") is None
    old = chat._CHAT
    _finish()
    routes.post("/chat/clear")
    assert chat._CHAT is None or chat._CHAT is not old
    assert chat._SESSION_ID is None
    assert chat_data.load_chat_session_id() is None
    assert chat._submit("B") is None
    assert chat._CHAT.resume is None


def test_live_bubble_groups_tools_and_shows_thinking(fake_chat):
    assert chat._submit("A") is None
    chat._CHAT.queue += [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "<b>a.md"}},
        {"type": "system", "subtype": "status", "data": {}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "b.md"}},
        {"type": "thinking", "text": ""},
        {"type": "thinking", "text": "pondering"},
    ]
    chat._tick()
    html = to_xml(chat.render(None, {}))
    assert "Used tool: Read ×2" in html
    assert "b.md" in html and "<b>a.md" not in html
    assert html.count("<summary>Thinking...</summary>") == 1
    assert "pondering" in html


def test_turn_without_text_leaves_a_record(fake_chat):
    assert chat._submit("A") is None
    chat._CHAT.queue += [
        {"type": "thinking", "text": "x"},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
    ]
    chat._CHAT.streaming = False
    chat._tick()
    assert _history()[-1] == "_(thinking only)_ Used tools: Bash"


def test_events_of_a_client_that_died_mid_turn_are_kept(fake_chat):
    assert chat._submit("A") is None
    chat._CHAT.queue.append({"type": "text", "text": "last words"})
    chat._CHAT.dead = True
    assert chat._submit("B") is None
    assert _history() == ["A", "last words", "B"]


def test_stop_interrupts_the_reply(routes):
    assert chat._submit("A") is None
    c = chat._CHAT
    routes.post("/chat/stop")
    time.sleep(0.1)  # interrupt runs on a background thread
    assert c.interrupted
    chat._tick()
    assert not chat._TURN["streaming"]


def test_refresh_loads_a_late_reply(routes):
    assert "chat/refresh" not in to_xml(chat.render(None, {}))
    assert chat._submit("A") is None
    _finish()
    chat._CHAT.queue.append({"type": "text", "text": "late"})
    r = routes.post("/chat/refresh")
    assert "chat/refresh" in r.text
    assert _history() == ["A", "answer", "late"]


def test_settings_change_reconnects_the_same_conversation(routes, monkeypatch):
    saved = {"chat_model": None, "chat_effort": None}
    monkeypatch.setattr(chat, "save_portal_config", saved.__setitem__)
    monkeypatch.setattr(
        chat,
        "load_chat_sdk_settings",
        lambda: {"model": saved["chat_model"], "effort": saved["chat_effort"]},
    )
    assert chat._submit("A") is None
    routes.post("/chat/settings", data={"effort": "high"})
    assert saved["chat_effort"] is None  # refused while streaming
    _finish()

    routes.post("/chat/settings", data={"model": "bogus"})
    assert saved["chat_model"] is None
    old = chat._CHAT
    routes.post("/chat/settings", data={"effort": "high"})
    assert saved == {"chat_model": None, "chat_effort": "high"}
    assert chat._submit("B") is None
    assert chat._CHAT is not old
    assert (chat._CHAT.resume, chat._CHAT.effort) == ("sid-1", "high")
    assert _history()[:2] == ["A", "answer"]


def test_pending_ask_ai_prompt_is_sent_once(routes, monkeypatch):
    state = {"chat_pending_prompt": "explain this"}
    monkeypatch.setattr(chat.ui, "state", lambda sess: state)
    routes.get("/chat")
    routes.get("/chat")
    assert _history() == ["explain this"]


def test_dropped_pending_prompt_is_reported(routes, monkeypatch):
    FakeChat.fail_build = True
    state = {"chat_pending_prompt": "explain this"}
    monkeypatch.setattr(chat.ui, "state", lambda sess: state)
    html = routes.get("/chat").text
    assert "Could not send prompt" in html and "explain this" in html


def test_late_reply_is_dropped_when_cleared_during_refresh(fake_chat):
    assert chat._submit("A") is None
    _finish()
    c = chat._CHAT

    def drain(total_timeout_s=2.0):
        assert chat._clear()
        return [{"type": "text", "text": "late"}]

    c.drain_pending = drain
    chat._refresh()
    assert _history() == []
    assert chat_data.load_chat_session_id() is None


def test_close_kills_the_cli_when_disconnect_hangs():
    """A hung disconnect must not leave the `claude` subprocess behind."""
    import asyncio
    import threading
    from types import SimpleNamespace

    killed = []
    proc = SimpleNamespace(returncode=None, kill=lambda: killed.append(1))

    class HungSDK:
        _transport = SimpleNamespace(_process=proc)

        async def disconnect(self):
            await asyncio.sleep(60)

    c = ClaudeChat.__new__(ClaudeChat)
    c._lock = threading.Lock()
    c._closed = False
    c._stream_future = None
    c._sdk = HungSDK()
    c._loop = asyncio.new_event_loop()
    real = threading.Thread(target=c._loop.run_forever, daemon=True)
    real.start()
    # Skip the 10s waits: the point is what happens after they expire.
    c._thread = SimpleNamespace(join=lambda timeout=None: None, is_alive=lambda: True)
    orig = asyncio.run_coroutine_threadsafe

    def fast(coro, loop):
        fut = orig(coro, loop)
        return SimpleNamespace(result=lambda timeout=None: fut.result(timeout=0.1))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(chat_data.asyncio, "run_coroutine_threadsafe", fast)
        c.close()
    real.join(timeout=2)
    assert killed and not real.is_alive()
