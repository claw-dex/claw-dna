"""Tab: Agents — per-agent chat history, inbox, config, and operator actions.

Surfaces every entry in ``memory/agents.json`` (internal + external) and lets
the operator inspect or interact with one agent at a time:

* **💬 Chat** — for internal agents, the daemon's ``chat_history.json``. The
  daemon writes the inbound user record as soon as a message arrives and
  appends the assistant record once the SDK turn finishes, so a user-only tail
  is the expected mid-turn state — not a stuck agent. For external agents, a
  synthesized transcript of inbox (main → agent) and outbox (agent → main)
  traffic. The transcript refreshes itself every 10s.
* **📥 Inbox** — the live ``inbox.json`` plus ``inbox_history.json``.
* **🎯 Goals** — goals from goal.json delegated to this agent.
* **⚙️ Config** — responsibilities, system prompt, routing rules, raw entry.
* **🛠️ Actions** — send-message, clear-chat, clear-session.
* **🏥 Health** — per-agent error totals and log from ``server_errors.json``.

Data access lives in app/data/agents_data.py. Agent output is untrusted: it is
only rendered through ``ui.md`` / ``ui.json_view`` / ``ui.pill`` (all escape).

Routes (the agent is always looked up by name in agents.json):
    GET  /agents/view?name=   → whole tab with that agent selected
    GET  /agents/chat?name=   → chat transcript (10s refresh)
    POST /agents/send         → write an envelope to the agent's inbox
    POST /agents/clear        → queue clear-chat / clear-session
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fasthtml.common import Div, Form, Hidden, Input, NotStr, Style

from app import ui
from app.data import agents_data as data
from app.data.metrics import load_agent_error_metrics
from app.shared import parse_dt

_TAB = "Agents"
_CHAT_TAIL_LIMIT = 10
_CHAT_REFRESH_SECONDS = 10
_INBOX_HISTORY_LIMIT = 50
_HEALTH_WARNING_COUNT = 3  # ≥ this many recent errors triggers a warning

_GOAL_STATUS_ICONS = {
    "completed": "✅",
    "failed": "❌",
    "in_progress": "🔄",
    "pending": "⏳",
}
_CLEAR_ACTIONS = {
    "chat": data.AGENT_CONTROL_CLEAR_CHAT,
    "session": data.AGENT_CONTROL_CLEAR_SESSION,
}

_CSS = Style("""
.agent-prio { display:flex; align-items:center; gap:.6rem; }
.agent-prio input { flex:1; accent-color:var(--primary); }
.agent-prio output { min-width:2rem; font-weight:600; }
""")


def _find_agent(name: str) -> dict | None:
    return next((a for a in data.load_agents() if a["name"] == name), None)


def _age(delta_secs: float) -> str:
    if delta_secs < 3600:
        return f"{int(delta_secs // 60)}m ago"
    if delta_secs < 86400:
        return f"{int(delta_secs // 3600)}h ago"
    return f"{int(delta_secs // 86400)}d ago"


def _is_within(timestamp, now, window) -> bool:
    """True when *timestamp* is inside *window* of *now*.

    parse_dt assumes UTC for a timezone-naive value — the same normalisation
    scripts/metrics_db.py applies, so the "recent" flag on each row agrees with
    the pre-computed recent count above it.
    """
    parsed = parse_dt(timestamp)
    return parsed is not None and (now - parsed) < window


# ── Chat ─────────────────────────────────────────────────────────────────


def _chat_body(name: str):
    agent = _find_agent(name)
    if agent is None:
        return ui.caption(f"Agent {name!r} no longer registered.")
    if agent.get("type") == "internal":
        return _transcript(
            data.load_internal_chat(name),
            source_path=str(data.chat_history_path(name)),
        )
    return Div(
        ui.caption(
            "External agents have no local chat_history; this is a "
            "synthesized transcript merging inbox (main → agent) and "
            "outbox (agent → main)."
        ),
        _transcript(data.synthesize_external_chat(agent)),
    )


def _transcript(history: list, source_path: str | None = None):
    """The last ``_CHAT_TAIL_LIMIT`` {role, content, ts} records as bubbles.

    When the history is longer, a line above them says how many are hidden and
    links to the full file in the Caddy file browser (if ``source_path``).
    """
    history = [m for m in history if isinstance(m, dict)]
    if not history:
        return ui.caption("(empty)")
    out = []
    older = len(history) - _CHAT_TAIL_LIMIT
    if older > 0:
        head = f"📜 Showing last {_CHAT_TAIL_LIMIT} of {len(history)} messages"
        if source_path:
            url = data.caddy_url(source_path)
            out.append(ui.md(f"{head} — [{older} older in full history]({url})"))
        else:
            out.append(ui.md(f"{head} ({older} older hidden)"))
    for i, msg in enumerate(history[-_CHAT_TAIL_LIMIT:]):
        ts = str(msg.get("ts") or "")
        user = msg.get("role") == "user"
        thinking = msg.get("thinking")
        out.append(
            Div(
                Div("🧑" if user else "🤖", cls="avatar"),
                Div(
                    ui.caption(ts) if ts else "",
                    ui.md(ui.clip(str(msg.get("content") or "_(no content)_"))),
                    (
                        # The stable id keeps it open across the 10s refresh.
                        ui.expander(
                            "Thinking...",
                            ui.md(ui.clip(str(thinking))),
                            id=f"agent-think-{quote(ts, safe='') or i}",
                        )
                        if thinking
                        else ""
                    ),
                    cls="content",
                ),
                cls=f"chat-msg {'user' if user else 'assistant'}",
            )
        )
    return Div(*out)


# ── Inbox ────────────────────────────────────────────────────────────────


def _envelope(env):
    if not isinstance(env, dict):
        return ui.json_view(env)
    label = " · ".join(
        [
            str(env.get("type") or "?"),
            str(data.from_label(env) or env.get("source") or "?"),
            data.envelope_ts(env) or "?",
        ]
    )
    return ui.expander(label, ui.json_view(env))


def _inbox(agent: dict):
    path = data.agent_inbox_path(agent)
    if path is None:
        return ui.warning("This agent has no `inbox` field in agents.json.")
    pending, archived = data.load_agent_inbox(agent)
    newest = list(reversed(archived))[:_INBOX_HISTORY_LIMIT]
    return Div(
        ui.md(f"**Pending ({len(pending)})** · `{path}`"),
        *([_envelope(e) for e in pending] or [ui.caption("(no pending envelopes)")]),
        ui.divider(),
        ui.md(f"**History ({len(archived)})**"),
        (
            ui.caption(f"Showing the newest {_INBOX_HISTORY_LIMIT}.")
            if len(archived) > len(newest)
            else ""
        ),
        *([_envelope(e) for e in newest] or [ui.caption("(no archived envelopes)")]),
    )


# ── Goals ────────────────────────────────────────────────────────────────


def _goal(name: str, g: dict):
    status = str(g.get("status") or "pending")
    text = str(g.get("goal") or g.get("content") or "")
    preview = text[:100] + ("..." if len(text) > 100 else "")
    meta = [
        f"{label}: {str(g[key])[:19].replace('T', ' ')}"
        for label, key in (("Created", "created_at"), ("Delegated at", "delegated_at"))
        if g.get(key)
    ]
    mid = g.get("delegated_message_id")
    notes = g.get("notes")
    return ui.expander(
        f"{_GOAL_STATUS_ICONS.get(status, '•')} 🤝 {g.get('id') or '?'} — {preview}",
        ui.toolbar(
            ui.pill(status.replace("_", " "), ui.status_tone(status)),
            ui.pill(f"🤝 → {name} ({g['delegated_to'].get('type') or '?'})", "info"),
        ),
        ui.md(ui.clip(text)) if text else "",
        ui.caption(" · ".join(meta)) if meta else "",
        (
            ui.caption(
                f"Reply correlation: outbox messages with `reply_to_id == {mid}` "
                "close this goal."
            )
            if mid
            else ""
        ),
        ui.info(ui.clip(f"**Notes:** {notes}")) if notes else "",
        expanded=status == "in_progress",
    )


def _goals(agent: dict):
    """Goals the main agent is polling, i.e. waiting on this delegate."""
    name = agent["name"]
    goals = data.load_agent_goals(name)
    return Div(
        ui.caption(
            f"Goals from `{data.GOALS_PATH}` whose `delegated_to.name` "
            f"matches `{name}`. The main agent polls these; this delegate's "
            "outbox replies (matched by `reply_to_id`) close them."
        ),
        *(
            [_goal(name, g) for g in goals]
            or [ui.caption("No goals delegated to this agent.")]
        ),
    )


# ── Config ───────────────────────────────────────────────────────────────


def _config(agent: dict):
    def value(key, default):
        return f"`{agent[key]}`" if agent.get(key) else default

    out = [
        ui.md(
            f"**Type:** {value('type', '`?`')} · "
            f"**Status:** {value('status', '`?`')} · "
            f"**Model:** {value('model', '_(default)_')} · "
            f"**Effort:** {value('effort', '_(default)_')}"
        )
    ]
    responsibilities = str(agent.get("responsibilities") or "").strip()
    if responsibilities:
        out += [ui.md("**Responsibilities**"), ui.md(ui.clip(responsibilities))]
    prompt = str(agent.get("system_prompt") or "").strip()
    if prompt:
        out += [
            ui.md("**System prompt** (appended to shared prompt)"),
            ui.code(prompt, language="markdown"),
        ]
    for title, key in (
        ("Outbox routing rules", "outbox_routing_rules"),
        ("Capabilities", "capabilities"),
    ):
        items = agent.get(key)
        if isinstance(items, list) and items:
            out += [ui.md(f"**{title}**"), ui.json_view(items)]
    out.append(
        ui.expander(f"Raw agents.json entry for `{agent['name']}`", ui.json_view(agent))
    )
    return Div(*out)


# ── Actions ──────────────────────────────────────────────────────────────


def _alert(result: tuple[str, str] | None):
    if result is None:
        return ""
    kind, message = result
    return {"success": ui.success, "warning": ui.warning, "error": ui.error}[kind](
        message
    )


def _actions(agent: dict, *, sent=None, cleared=None, form: dict | None = None):
    """Send form + operator actions; both routes re-render just this panel.

    ``form`` keeps the typed values when a send was refused.
    """
    name = agent["name"]
    form = form or {}
    prio = int(form.get("priority") or 3)
    target = {"hx_target": "#agents-actions", "hx_swap": "outerHTML"}

    # Same look as the command form in app/commands_tab.py: both write an
    # envelope to an ``inbox.json``. The slider runs P5 → P1 (right = highest).
    send_form = Form(
        Hidden(name="name", value=name),
        ui.selectbox(
            "Type", "cmd_type", ["goal", "message"], value=form.get("cmd_type")
        ),
        ui.text_input(
            "Subject (optional)",
            "subject",
            value=form.get("subject", ""),
            placeholder="Short summary",
        ),
        ui.text_area(
            "Content",
            "content",
            value=form.get("content", ""),
            placeholder="Enter your command or goal here...",
        ),
        ui._field(
            "Priority",
            Div(
                Input(
                    type="range",
                    name="level",
                    min="1",
                    max="5",
                    step="1",
                    value=str(6 - prio),
                    oninput="this.nextElementSibling.value='P'+(6-this.value)",
                    aria_label="Priority",
                ),
                NotStr(f"<output>P{prio}</output>"),
                cls="agent-prio",
            ),
            help="P1 = highest priority (right), P5 = lowest (left)",
        ),
        ui.submit("Send"),
        hx_post="agents/send",
        hx_disabled_elt="find button[type=submit]",
        cls="ui-form",
        **target,
    )

    if agent.get("type") == "internal":

        def clear_btn(label, what, confirm):
            return Form(
                Hidden(name="name", value=name),
                Hidden(name="what", value=what),
                ui.submit(label, kind="secondary"),
                hx_post="agents/clear",
                hx_confirm=confirm,
                **target,
            )

        operator = ui.toolbar(
            clear_btn(
                "🧹 Clear chat", "chat", f"Clear the chat history of agent {name}?"
            ),
            clear_btn(
                "🔄 Clear session",
                "session",
                f"Clear the session of agent {name}? It loses its current context.",
            ),
        )
    else:
        operator = ui.caption(
            "clear_chat / clear_session are internal-agent only — external "
            "agents do not run an SDK session inside this container."
        )

    return Div(
        ui.subheader("Send a message"),
        _alert(sent),
        send_form,
        ui.divider(),
        ui.subheader("Operator actions"),
        _alert(cleared),
        operator,
        id="agents-actions",
    )


# ── Health ───────────────────────────────────────────────────────────────


def _error_entry(err: dict, now, window):
    ts = str(err.get("timestamp") or "")
    err_dt = parse_dt(ts)
    age = _age((now - err_dt).total_seconds()) if err_dt else ts[:10]
    recent = _is_within(ts, now, window)
    source_type = err.get("source_type")
    return ui.expander(
        f"{'🔴' if recent else '⚪'} `{ts[:16] or '?'}` ({age or '?'}) — "
        f"**{err.get('error', 'unknown')}**"
        + (f" [{source_type}]" if source_type else ""),
        ui.caption(f"Type: `{err['error_type']}`") if err.get("error_type") else "",
        ui.caption(f"Context: `{err['context']}`") if err.get("context") else "",
        expanded=recent,
    )


def _health(agent: dict):
    """Per-agent errors, including turn timeouts logged by the daemon."""
    name = agent["name"]
    # Counts come pre-computed from the DuckDB metrics store; the list below is
    # read from server_errors.json, which is raw log content.
    stats = load_agent_error_metrics(name)
    errors = data.load_agent_errors(name)

    now = datetime.now(timezone.utc)
    hours = stats["recent_hours"]
    window = timedelta(hours=hours)

    # The store may be unavailable, or lag a daemon poll behind a just-logged
    # error. Reconcile with the live list — never claim fewer than are shown.
    recent_live = [e for e in errors if _is_within(e.get("timestamp"), now, window)]
    total = max(stats["total"], len(errors))
    recent = max(stats["recent_count"], len(recent_live))

    last_ts = str(
        stats["last_error_ts"] or (errors[0].get("timestamp") if errors else "") or ""
    )
    last_dt = parse_dt(last_ts)
    last = _age((now - last_dt).total_seconds()) if last_dt else last_ts[:10] or "—"

    out = [
        ui.columns(
            ui.metric("Total errors (all time)", total),
            ui.metric(
                f"Errors (last {hours}h)",
                recent,
                delta="⚠ active" if recent >= _HEALTH_WARNING_COUNT else None,
                delta_color="normal" if recent == 0 else "inverse",
            ),
            ui.metric("Last error", last),
        )
    ]
    if not errors:
        out.append(ui.success(f"No errors logged for **{name}**."))
        return Div(*out)
    if recent >= _HEALTH_WARNING_COUNT:
        out.append(
            ui.warning(
                f"{recent} error(s) in the last {hours}h — "
                "consider restarting the agent or checking the service log."
            )
        )
    elif recent > 0:
        out.append(
            ui.info(
                f"{recent} error(s) in the last {hours}h (below warning threshold)."
            )
        )
    else:
        out.append(ui.success(f"No recent errors for **{name}** (last {hours}h)."))
    out += [
        ui.subheader("Error log"),
        ui.caption(
            f"Showing {len(errors)} entries from server_errors.json filtered for "
            f"`{name}`. Old entries are dropped when the log is full."
        ),
        *[_error_entry(e, now, window) for e in errors],
    ]
    return Div(*out)


# ── Top level ────────────────────────────────────────────────────────────


def _label(agent: dict) -> str:
    icon = "🤖" if agent.get("type") == "internal" else "🛰️"
    return (
        f"{icon} {agent['name']}  ({agent.get('type')}, {agent.get('status') or '?'})"
    )


def render(req, sess):
    agents = data.load_agents()
    if not agents:
        return Div(
            ui.subheader("Agents"),
            ui.info(
                "No internal or external agents are registered. Use "
                "`scripts/register_internal_agent.py` or "
                "`scripts/register_external_agent.py` to add one."
            ),
        )

    selected = ui.state(sess).get("agents_selected")
    agent = next((a for a in agents if a["name"] == selected), agents[0])
    name = agent["name"]

    def count(label, load):
        try:
            n = len(load(name))
        except Exception:  # the section itself reports the error
            n = 0
        return f"{label} ({n})" if n else label

    def section(label, fn):
        return ui.guard(_TAB, label, fn, agent)

    return Div(
        _CSS,
        ui.subheader("Agents"),
        ui.selectbox(
            "Agent",
            "name",
            [(a["name"], _label(a)) for a in agents],
            value=name,
            hx_get="agents/view",
            hx_trigger="change",
            hx_target="#tab-body",
            hx_swap="innerHTML",
        ),
        ui.tabs(
            [
                (
                    "💬 Chat",
                    ui.fragment(
                        f"agents/chat?name={quote(name, safe='')}",
                        every=_CHAT_REFRESH_SECONDS,
                        content=ui.guard(_TAB, "Chat", _chat_body, name),
                        id="agents-chat",
                    ),
                ),
                ("📥 Inbox", section("Inbox", _inbox)),
                (
                    count("🎯 Goals", data.load_agent_goals),
                    section("Goals", _goals),
                ),
                ("⚙️ Config", section("Config", _config)),
                ("🛠️ Actions", section("Actions", _actions)),
                (
                    count("🏥 Health", data.load_agent_errors),
                    section("Health", _health),
                ),
            ],
            key="agents",
        ),
    )


def register(rt):
    @rt("/agents/view")
    def get_view(req, sess, name: str = ""):
        if _find_agent(name):
            ui.state(sess)["agents_selected"] = name
        return render(req, sess)

    @rt("/agents/chat")
    def get_chat(req, sess, name: str = ""):
        return ui.guard(_TAB, "Chat", _chat_body, name)

    def _gone(name):
        return Div(
            ui.warning(f"Agent {name!r} no longer registered."), id="agents-actions"
        )

    @rt("/agents/send", methods=["post"])
    def post_send(
        req,
        sess,
        name: str = "",
        cmd_type: str = "goal",
        subject: str = "",
        content: str = "",
        level: int = 3,
    ):
        agent = _find_agent(name)
        if agent is None:
            return _gone(name)
        form = {
            "cmd_type": cmd_type if cmd_type in ("goal", "message") else "goal",
            "subject": subject,
            "content": content,
            "priority": 6 - max(1, min(5, level)),
        }
        sent = data.send_message(agent, **form)
        return _actions(agent, sent=sent, form=None if sent[0] == "success" else form)

    @rt("/agents/clear", methods=["post"])
    def post_clear(req, sess, name: str = "", what: str = ""):
        agent = _find_agent(name)
        if agent is None:
            return _gone(name)
        if what not in _CLEAR_ACTIONS or agent.get("type") != "internal":
            return _actions(agent, cleared=("error", "This action is not available."))
        return _actions(
            agent, cleared=data.set_clear_flag(name, _CLEAR_ACTIONS[what], what)
        )
