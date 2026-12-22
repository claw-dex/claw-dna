"""Tab: Memory — overview strip plus Journal, Logs, Goals and Memory Files.

Regions re-render independently through HTMX so the client-side sub-tab
selection survives actions:
  memory/journal       journal page (offset) → #mem-journal
  memory/log/toggle    bash-log Details toggle → that log row
  memory/log/refresh   re-read a log's stdout/stderr → that log row
  memory/goals         status filter → #mem-goals
  memory/file          file selector → #mem-file-view
  memory/file/raw      image bytes for the file viewer
"""

from __future__ import annotations

import mimetypes
import re
from urllib.parse import quote

from fasthtml.common import Code, Div, Form, Img, Span, Strong, Style
from starlette.responses import FileResponse, Response

from app import ui
from app.shared import _STATUS_MD_COLORS, message_source

PAGE_SIZE = 20
MAX_CYCLE_ROWS = 500  # load_cycles() includes the archive, which can be huge
MAX_FILE_CHARS = 200_000  # shown per memory file
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_TEXT_SUFFIXES = (".json", ".jsonl", ".txt", ".log", ".csv", ".yaml", ".yml", ".toml")
_STATUS_ICONS = {
    "completed": "✅",
    "failed": "❌",
    "in_progress": "🔄",
    "pending": "⏳",
}

_CSS = Style("""
#mem-root .mem-log-row { border-bottom: 1px solid var(--border); padding: 4px 0; }
#mem-root .mem-log-head { display: flex; align-items: center; gap: 0.5rem; }
#mem-root .mem-log-detail { margin: 0.4rem 0 0.6rem; }
#mem-root .mem-pager { display: grid; grid-template-columns: 1fr 2fr 1fr; align-items: center; gap: 1rem; margin-top: 0.75rem; }
#mem-root .mem-pager > :last-child { justify-self: end; }
#mem-root .mem-timeline { display: grid; grid-template-columns: repeat(auto-fit, minmax(80px, 1fr)); gap: 0.5rem; }
#mem-root .mem-hist-item { padding: 3px 0; }
#mem-root .mem-image { max-width: 100%; border-radius: var(--radius-sm); }
""")


def _ts(v) -> str:
    return str(v or "")[:19].replace("T", " ")


def _status_md(status: str) -> str:
    """Coloured status text for expander labels (inline markdown only)."""
    label = status.replace("_", " ")
    return f":{_STATUS_MD_COLORS.get(status, 'gray')}[**{label}**]"


def _format_size(num_bytes) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


# ── Overview ──────────────────────────────────────────────────────────────
def _overview():
    """Entry counts and store sizes, pre-computed by scripts/metrics_db.py."""
    from app.data.metrics import is_available, load_memory_overview

    if not is_available():
        return ui.section(
            "Memory Overview",
            ui.empty("Metrics store not available yet — collected at cycle close."),
        )
    o = load_memory_overview()

    def cell(label, value, note):
        return Div(ui.metric(label, value), ui.caption(note))

    return ui.section(
        "Memory Overview",
        ui.kpis(
            cell(
                "Long-term Memory",
                _format_size(o["ltm_bytes"]),
                "long_term_memory.lancedb",
            ),
            cell(
                "Journal Entries",
                o["journal_active"] + o["journal_archived"],
                f"{o['journal_active']} active · {o['journal_archived']} archived",
            ),
            cell(
                "Inbox History",
                o["inbox_history"],
                _format_size(o["inbox_history_bytes"]),
            ),
            cell(
                "Outbox History",
                o["outbox_history"],
                _format_size(o["outbox_history_bytes"]),
            ),
            cell(
                "Cycles",
                o["cycles_active"] + o["cycles_archived"],
                f"{o['cycles_active']} active · {o['cycles_archived']} archived",
            ),
        ),
    )


# ── Journal ───────────────────────────────────────────────────────────────
def _journal(sess):
    from app.data import load_journal

    offset = int(ui.state(sess).get("journal_offset", 0) or 0)
    result = load_journal(limit=PAGE_SIZE, offset=offset)
    entries = result.get("entries", [])
    total = result.get("total", 0)
    has_more = result.get("has_more", False)

    out = [ui.subheader(f"Journal ({total} entries)")]
    if not entries:
        out.append(
            ui.info("No journal entries yet. The agent writes here after each cycle.")
        )
    for entry in entries:
        cycle = entry.get("cycle_number", "?")
        goal = str(entry.get("cycle_goal", "Unknown") or "Unknown")
        status = str(entry.get("cycle_status") or "completed")
        icon = {"completed": "✅", "failed": "❌", "in_progress": "🔄"}.get(
            status, "⏳"
        )
        entry_type = entry.get("cycle_type", "")
        category = entry.get("cycle_category", "")
        actions = entry.get("actions", []) or []
        summary = entry.get("summary") or entry.get("outcome", "")
        body = []
        if entry_type:
            body.append(
                ui.caption(
                    f"Type: {entry_type}"
                    + (f" · Category: {category}" if category else "")
                )
            )
        body.append(ui.md(f"**Goal:** {goal}"))
        if actions:
            body.append(ui.md("**Actions:**"))
            body.append(ui.md("\n".join(f"- {str(a).strip()}" for a in actions)))
        if summary:
            body.append(ui.md(f"**Summary:** {summary}"))
        if not actions and not summary:
            body.append(ui.caption("(No details)"))
        out.append(
            ui.expander(
                f"{icon} {_status_md(status)} · Cycle {cycle} — "
                f"{goal[:60]} "
                f"`{_ts(entry.get('timestamp'))}`",
                *body,
            )
        )

    page_num = offset // PAGE_SIZE + 1
    total_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE if total > 0 else 1

    def _nav(label, new_offset):
        return ui.btn(
            label,
            hx_get=f"memory/journal?offset={new_offset}",
            hx_target="#mem-journal",
            hx_swap="innerHTML",
        )

    out.append(
        Div(
            _nav("← Previous", max(0, offset - PAGE_SIZE)) if offset > 0 else Div(),
            ui.caption(f"Page {page_num} of {total_pages} ({total} total)"),
            _nav("Next →", offset + PAGE_SIZE) if has_more else Div(),
            cls="mem-pager",
        )
    )
    return Div(*out)


# ── Logs ──────────────────────────────────────────────────────────────────
def _log_dom_id(num) -> str:
    return "mem-log-" + re.sub(r"[^A-Za-z0-9_-]", "_", str(num))


def _log_row(sess, log: dict):
    from app.data import load_log_detail

    num = log.get("command_num", "?")
    cmd = (log.get("command") or "")[:60]
    status = log.get("status", "unknown")
    duration = log.get("duration_seconds")
    dur_str = f" ({duration}s)" if duration is not None else ""
    badge = {"completed": "✅", "failed": "❌", "running": "⏳", "exited": "⚠️"}.get(
        status, "•"
    )
    dom_id = _log_dom_id(num)
    shown = bool(ui.state(sess).get("mem_log_open", {}).get(str(num)))

    head = Div(
        Div(
            Span(f"{badge} "),
            Strong(f"#{num}"),
            " ",
            Code(cmd),
            f" — {_ts(log.get('started_at'))}{dur_str}",
            cls="grow",
        ),
        ui.btn(
            "Details",
            cls="sm",
            hx_post=f"memory/log/toggle?num={quote(str(num))}",
            hx_target=f"#{dom_id}",
            hx_swap="outerHTML",
        ),
        cls="mem-log-head",
    )
    detail = ""
    if shown:
        d = load_log_detail(num)
        if d:
            stdout = d.get("stdout", "")
            stderr = d.get("stderr", "")
            detail = Div(
                ui.caption(
                    f"PID: {d.get('pid') or 'N/A'} | Exit code: "
                    f"{d.get('exit_code', 'N/A')}"
                ),
                ui.tabs(
                    [
                        ("stdout", ui.code(stdout or "(empty)", "text")),
                        ("stderr", ui.code(stderr or "(empty)", "text")),
                    ]
                ),
                ui.btn(
                    "Refresh",
                    cls="sm",
                    hx_post=f"memory/log/refresh?num={quote(str(num))}",
                    hx_target=f"#{dom_id}",
                    hx_swap="outerHTML",
                ),
                cls="mem-log-detail",
            )
        else:
            detail = ui.warning(f"Log #{num} not found.")
    return Div(head, detail, id=dom_id, cls="mem-log-row")


def _find_log(num: str):
    from app.data import load_logs

    for log in load_logs() or []:
        if str(log.get("command_num", "?")) == str(num):
            return log
    return None


def _logs(sess):
    from app.data import load_cycles, load_inbox_history, load_logs

    out = [ui.subheader("Bash Logs")]
    logs = load_logs() or []
    if not logs:
        out.append(ui.caption("No bash logs yet."))
    else:
        out.append(Div(*[_log_row(sess, log) for log in reversed(logs)]))
    out.append(ui.divider())

    out.append(ui.subheader("Command History"))
    # Archived inbox: portal submissions plus Telegram / agent-forwarded inputs.
    history = [m for m in load_inbox_history() or [] if isinstance(m, dict)]
    if not history:
        out.append(ui.caption("No command history yet."))
    else:
        type_icons = {"goal": "🎯", "message": "💬", "bash": "💻"}
        for cmd in reversed(history[-30:]):
            cmd_type = cmd.get("type", "?")
            content = str(cmd.get("content") or "")[:80]
            source = message_source(cmd) or cmd.get("channel") or ""
            ts = _ts(cmd.get("timestamp"))
            out.append(
                Div(
                    ui.md(
                        f"{type_icons.get(cmd_type, '•')} **[{cmd_type}]** "
                        f"{content}"
                    ),
                    ui.caption(f"{source} | {ts}" if source else ts),
                    cls="mem-hist-item",
                )
            )
    out.append(ui.divider())

    out.append(ui.subheader("Cycle Timeline"))
    cycles = load_cycles() or []
    if not cycles:
        out.append(ui.caption("No cycles recorded yet."))
    else:
        cells = []
        for cycle in cycles[-10:]:
            c_icon = {"completed": "✅", "failed": "❌", "in_progress": "🔄"}.get(
                cycle.get("cycle_status"), "⏳"
            )
            cycle_type = str(cycle.get("cycle_type") or "")
            dur = cycle.get("duration_seconds")
            cells.append(
                Div(
                    ui.md(f"{c_icon} **#{cycle.get('cycle_number', '?')}**"),
                    ui.caption(cycle_type[:12]) if cycle_type else "",
                    ui.caption(f"{dur}s") if dur is not None else "",
                )
            )
        out.append(Div(*cells, cls="mem-timeline"))
        rows = [
            {
                "Cycle": c.get("cycle_number", ""),
                "Type": c.get("cycle_type", ""),
                "Status": c.get("cycle_status", ""),
                "Duration (s)": c.get("duration_seconds"),
                "Goal": str(c.get("cycle_goal") or "")[:60],
                "Start": _ts(c.get("start")),
            }
            for c in reversed(cycles[-MAX_CYCLE_ROWS:])
        ]
        title = f"All {len(cycles)} cycles"
        if len(cycles) > MAX_CYCLE_ROWS:
            title = f"Last {MAX_CYCLE_ROWS} of {len(cycles)} cycles"
        out.append(ui.expander(title, ui.dataframe(rows)))
    return Div(*out)


# ── Goals ─────────────────────────────────────────────────────────────────
def _goals_list(goals: list, selected: str):
    filtered = (
        goals
        if selected == "all"
        else [g for g in goals if g.get("status") == selected]
    )
    total = len(goals)

    def _count(s):
        return sum(1 for g in goals if g.get("status") == s)

    out = [
        ui.kpis(
            ui.metric("Total", total),
            ui.metric("Completed", _count("completed")),
            ui.metric("Failed", _count("failed")),
            ui.metric("In Progress", _count("in_progress")),
            ui.metric("Pending", _count("pending")),
            min_width=110,
        ),
        ui.caption(f"Showing {len(filtered)} of {total} goals"),
    ]
    for g in reversed(filtered):
        g_status = str(g.get("status") or "unknown")
        content = str(g.get("content") or g.get("goal") or "")
        created = _ts(g.get("created_at") or g.get("source_timestamp"))
        out.append(
            ui.expander(
                f"{_STATUS_ICONS.get(g_status, '•')} {content[:80]} " f"`{g_status}`",
                ui.pill(g_status.replace("_", " "), ui.status_tone(g_status)),
                ui.md(f"**Goal:** {content}"),
                ui.caption(f"Created: {created}"),
                ui.caption(f"ID: {g['id']}") if g.get("id") else "",
            )
        )
    return Div(*out)


def _goals(sess):
    from app.data import load_goals

    goals = load_goals() or []
    out = [ui.subheader("Goals")]
    if not goals:
        out.append(ui.info("No goals yet."))
        return Div(*out)
    statuses = ["all"] + sorted(set(str(g.get("status", "unknown")) for g in goals))
    selected = ui.state(sess).get("mem_goal_status_filter", "all")
    if selected not in statuses:
        selected = "all"
    out.append(
        Form(
            ui.selectbox("Filter by status", "status", statuses, value=selected),
            hx_get="memory/goals",
            hx_trigger="change",
            hx_target="#mem-goals",
            hx_swap="innerHTML",
        )
    )
    out.append(Div(_goals_list(goals, selected), id="mem-goals"))
    return Div(*out)


# ── Memory files ──────────────────────────────────────────────────────────
def _viewable_files() -> list[str]:
    """Markdown first, then other text files and images (databases are left out)."""
    from app.data import load_memory_files

    files = load_memory_files() or []
    markdown = [f for f in files if f.lower().endswith(".md")]
    return markdown + [
        f for f in files if f.lower().endswith(_TEXT_SUFFIXES + _IMAGE_SUFFIXES)
    ]


def _file_view(name: str):
    from app.data import read_memory_file

    content = read_memory_file(name) if name in _viewable_files() else None
    if content is None:
        return ui.error(f"Could not read: {name}")
    if isinstance(content, dict):  # image marker
        src = f"memory/file/raw?name={quote(name, safe='')}"
        return Div(Img(src=src, alt=name, cls="mem-image"), ui.caption(name))
    size = ui.caption(f"Size: {len(content)} chars")
    if not name.lower().endswith(".md"):
        body = ui.code(
            content[:MAX_FILE_CHARS], "json" if name.endswith(".json") else "text"
        )
        if len(content) > MAX_FILE_CHARS:
            size = ui.caption(
                f"Showing the first {MAX_FILE_CHARS} of {len(content)} chars"
            )
        return Div(body, size)
    # Paths under /agent/ open in the Caddy file browser.
    linked = re.sub(r"(?<![A-Za-z0-9_/])/agent/", "/_/agent/", content)
    return Div(ui.md(linked), size)


def _memfiles(sess):
    out = [ui.subheader("Memory Files")]
    files = _viewable_files()
    if not files:
        out.append(ui.caption("No memory files found in /agent/memory/"))
        return Div(*out)
    selected = ui.state(sess).get("mem_file_select")
    if selected not in files:
        selected = files[0]
    out.append(
        Form(
            ui.selectbox("Select file", "name", files, value=selected),
            hx_get="memory/file",
            hx_trigger="change",
            hx_target="#mem-file-view",
            hx_swap="innerHTML",
        )
    )
    out.append(Div(_file_view(selected), id="mem-file-view"))
    return Div(*out)


# ── Page ──────────────────────────────────────────────────────────────────
def _guard(label, fn, *args):
    return ui.guard("Memory", label, fn, *args)


def render(req, sess):
    return Div(
        _CSS,
        _guard("Memory Overview", _overview),
        ui.tabs(
            [
                (
                    "📓 Journal",
                    Div(_guard("Journal", _journal, sess), id="mem-journal"),
                ),
                ("📋 Logs", _guard("Logs", _logs, sess)),
                ("🎯 Goals", _guard("Goals", _goals, sess)),
                ("🗂 Memory Files", _guard("Memory Files", _memfiles, sess)),
            ],
            key="mem",
        ),
        id="mem-root",
    )


def register(rt):
    @rt("/memory/journal")
    def get_journal(req, sess, offset: int = 0):
        ui.state(sess)["journal_offset"] = max(0, int(offset))
        return _journal(sess)

    def _log_action(sess, num: str, refresh: bool):
        from app.data import load_log_detail

        st_ = ui.state(sess)
        opened = st_.setdefault("mem_log_open", {})
        if refresh:
            load_log_detail.clear()
            opened[str(num)] = True
        else:
            opened[str(num)] = not opened.get(str(num), False)
        log = _find_log(num)
        if log is None:
            return Div(ui.warning(f"Log #{num} not found."), id=_log_dom_id(num))
        return _log_row(sess, log)

    @rt("/memory/log/toggle", methods=["post"])
    def post_log_toggle(req, sess, num: str = ""):
        return _log_action(sess, num, refresh=False)

    @rt("/memory/log/refresh", methods=["post"])
    def post_log_refresh(req, sess, num: str = ""):
        return _log_action(sess, num, refresh=True)

    @rt("/memory/goals")
    def get_goals(req, sess, status: str = "all"):
        from app.data import load_goals

        ui.state(sess)["mem_goal_status_filter"] = status
        return _goals_list(load_goals() or [], status)

    @rt("/memory/file")
    def get_file(req, sess, name: str = ""):
        ui.state(sess)["mem_file_select"] = name
        return _file_view(name)

    @rt("/memory/file/raw")
    def get_file_raw(name: str = ""):
        from app.data import read_memory_file

        content = read_memory_file(name) if name in _viewable_files() else None
        if not isinstance(content, dict):  # only images are served raw
            return Response("Not found", status_code=404)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return FileResponse(content["path"], media_type=mime)
