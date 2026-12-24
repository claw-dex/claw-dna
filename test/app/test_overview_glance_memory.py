"""Overview, Quick Glance and Memory rendered from realistic agent data.

The metrics store is really built from the seeded files, so these tests cover
the whole path from memory/*.json to HTML.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("duckdb")

import metrics_db as mdb  # noqa: E402 — bare name, see test_metrics.py

from app.data import _cache as cache_mod  # noqa: E402
from app.data import metrics as metrics_mod  # noqa: E402

XSS = "<script>alert('xss')</script>"
ESCAPED = "&lt;script&gt;"
NOW = datetime.now(timezone.utc)


def _iso(**ago) -> str:
    return (NOW - timedelta(**ago)).isoformat()


def _cycle(n, ctype, category, status="completed", **extra):
    return {
        "cycle_number": n,
        "cycle_type": ctype,
        "cycle_category": category,
        "cycle_status": status,
        "cycle_goal": f"goal of cycle {n}",
        "start": NOW.isoformat(),
        "duration_seconds": 100 * n,
        "summary": f"summary of cycle {n}",
        **extra,
    }


CYCLES = [
    _cycle(1, "evolve", "reliability", duration_seconds=3900),
    _cycle(2, "goal", "capability", summary=f"built {XSS}"),
    _cycle(3, "dream", "memory_consolidation"),
    _cycle(4, "goal", "capability", status="failed"),
    _cycle(5, "goal", "capability"),
]
JOURNAL = [
    {
        "cycle_number": c["cycle_number"],
        "cycle_type": c["cycle_type"],
        "cycle_category": c["cycle_category"],
        "cycle_status": c["cycle_status"],
        "cycle_goal": c["cycle_goal"],
        "actions": [f"action {c['cycle_number']}"],
        "summary": c["summary"],
        "timestamp": NOW.isoformat(),
    }
    for c in CYCLES
]
GOALS = [
    {
        "id": "g-1",
        "content": f"ship the report {XSS}",
        "status": "in_progress",
        "source": "telegram",
        "created_at": _iso(hours=3),
    },
    {
        "id": "g-2",
        "content": "finished goal",
        "status": "completed",
        "created_at": _iso(hours=9),
    },
]
INBOX = [
    {
        "type": "message",
        "content": f"plain inbox entry {XSS}",
        "timestamp": _iso(minutes=5),
        "priority": 2,
    },
    {
        "type": "goal",
        "content": "queued by reminder",
        "task_id": "rem-1",
        "timestamp": _iso(minutes=2),
    },
]
INBOX_HISTORY = [
    {
        "type": "message",
        "content": "older archived command",
        "from": {"type": "human", "source": "telegram"},
        "timestamp": _iso(days=1),
    },
    {
        "type": "goal",
        "content": "earlier fire",
        "task_id": "rem-1",
        "timestamp": _iso(days=2),
    },
    "not a dict",
]
OUTBOX = [
    {
        "type": "needs_human",
        "subject": "Approve the deploy",
        "content": "please confirm",
        "timestamp": _iso(hours=1),
    },
    {"type": "response", "content": "all done", "timestamp": _iso(hours=2)},
]
TASKS = [
    {
        "id": "rem-1",
        "content": "stand up and stretch",
        "source": "reminder",
        "schedule_type": "interval",
        "interval_minutes": 60,
        "last_run": _iso(minutes=2),
        "enabled": True,
    },
    {
        "id": "rem-unfired",
        "content": "never fired yet",
        "source": "reminder",
        "schedule_type": "once",
        "run_at": _iso(hours=-5),
        "enabled": True,
    },
    {
        "id": "nightly",
        "content": "late job",
        "schedule_type": "interval",
        "interval_minutes": 5,
        "last_run": _iso(hours=4),
        "enabled": True,
    },
    {
        "id": "off",
        "content": "switched off",
        "schedule_type": "interval",
        "interval_minutes": 5,
        "enabled": False,
    },
]


@pytest.fixture
def agent(sandbox, monkeypatch):
    """Seed the portal sandbox, build the metrics store, restore afterwards."""
    memory, messages = sandbox / "memory", sandbox / "messages"
    backup = sandbox.parent / f"{sandbox.name}-backup"
    shutil.copytree(sandbox, backup)

    monkeypatch.setattr(mdb, "AGENT_DIR", sandbox)
    monkeypatch.setattr(mdb, "MEMORY_DIR", memory)
    monkeypatch.setattr(mdb, "MESSAGES_DIR", messages)
    monkeypatch.setattr(mdb, "WORKSPACE_DIR", sandbox / "workspace")
    monkeypatch.setattr(mdb, "DB_PATH", memory / "metrics.duckdb")

    state = {
        "cycle_number": 5,
        "agent_status": "running",
        "last_heartbeat": NOW.isoformat(),
        "services": {},
    }
    errors = [{"tab": "Broken Tab", "error": "boom", "timestamp": NOW.isoformat()}]
    for path, data in {
        memory / "state.json": state,
        memory / "cycles.json": CYCLES,
        memory / "journal.json": JOURNAL,
        memory / "goal.json": GOALS,
        memory / "server_errors.json": errors,
        memory / "scheduled_tasks.json": TASKS,
        messages / "inbox.json": INBOX,
        messages / "inbox_history.json": INBOX_HISTORY,
        messages / "outbox.json": OUTBOX,
    }.items():
        path.write_text(json.dumps(data))
    (memory / "notes.md").write_text(
        f"# Notes\nsee /agent/workspace/a.txt and x/agent/b {XSS}"
    )

    metrics_mod._close_conn()
    cache_mod._cache_clear_all()
    mdb.refresh(force=True)
    cache_mod._cache_clear_all()
    yield sandbox
    metrics_mod._close_conn()
    shutil.rmtree(sandbox)
    shutil.copytree(backup, sandbox)
    shutil.rmtree(backup)
    cache_mod._cache_clear_all()


def _render(module):
    """Render a tab outside HTTP with a fresh per-browser state."""
    from fasthtml.common import to_xml

    return to_xml(module.render(None, {}))


def _clean(html: str):
    """No crashed section, no injected markup, no double escaping."""
    assert "tab-error" not in html
    assert XSS not in html
    assert "<script>alert" not in html
    assert "&amp;lt;" not in html and "&amp;amp;" not in html


# ── Overview ──────────────────────────────────────────────────────────────


def test_overview_renders_every_section(agent):
    from app import overview_tab

    html = _render(overview_tab)
    _clean(html)
    for text in (
        "Overview",
        "Today at a Glance",
        "Suggestions",
        "Evolution Balance",
        "Goal Performance",
        "Cycle Velocity",
        "Recent Improvements",
        "running",
        "Broken Tab",
        "in inbox",
        "memory consolidation",
        "1h 5m",
        "Recent Goals",
    ):
        assert text in html, text
    assert "Agent Overview" not in html
    assert "not available yet" not in html
    assert ESCAPED in html


def test_overview_without_metrics_store(agent, monkeypatch):
    from app import overview_tab

    monkeypatch.setattr(metrics_mod, "_query", lambda *a, **k: [], raising=True)
    cache_mod._cache_clear_all()
    html = _render(overview_tab)
    assert "tab-error" not in html
    assert "not available yet" in html
    assert "No cycles yet today" in html


def test_overview_weighted_balance(monkeypatch):
    from fasthtml.common import to_xml

    from app import overview_tab

    row = {
        "category": "deep_sleep",
        "score": 2.0,
        "all_time_count": 3,
        "is_suggested": True,
        "base_need": 1.5,
        "recency_boost": 0.5,
        "goal_alignment": 0,
        "roi_bonus": None,
        "maturity_penalty": 0.25,
    }
    monkeypatch.setattr(
        overview_tab,
        "load_balance_metrics",
        lambda: {
            "rows": [row],
            "total_evolve_cycles": 3,
            "suggestion": "deep_sleep",
            "has_weights": True,
            "max_score": 2.0,
            "goal_signals": [{"goal": XSS, "aligned_categories": ["deep_sleep"]}],
        },
    )
    html = to_xml(overview_tab._evolution_balance())
    _clean(html)
    assert "Deep Sleep ★: score 2 (3 cycles)" in html
    assert "need=1.5" in html and "maturity=-0.25" in html
    assert "roi=" not in html
    assert "Next focus" in html


def test_overview_improvements_route(agent, client):
    r = client.get("/app/overview/improvements?n=5")
    assert r.status_code == 200
    _clean(r.text)
    assert "#5" in r.text and "action 5" in r.text
    # Dream and failed cycles are not improvements.
    assert "#3 ·" not in r.text and "#4 ·" not in r.text
    assert client.get("/app/overview/improvements?n=999").status_code == 200


# ── Quick Glance ──────────────────────────────────────────────────────────


def test_glance_all(agent):
    from app import glance

    html = _render(glance)
    _clean(html)
    assert "ship the report" in html and "finished goal" not in html
    assert "Approve the deploy" in html and "pinned" in html
    assert "stand up and stretch" in html
    # The reminder's own inbox entry is folded into the reminder row.
    assert "queued by reminder" not in html
    assert "never fired yet" not in html
    # Upcoming tasks only show under their own filter.
    assert "Upcoming Tasks" not in html
    assert "⏰ 1" in html and "🔔 1" in html


@pytest.mark.parametrize(
    "name, present, absent",
    [
        ("Goals", "finished goal", "all done"),
        ("Inbox", "plain inbox entry", "queued by reminder"),
        ("Outbox", "all done", "ship the report"),
        ("Reminders", "stand up and stretch", "never fired yet"),
        ("Upcoming", "overdue", "switched off"),
    ],
)
def test_glance_filters(agent, client, name, present, absent):
    r = client.get(f"/app/glance?filter={name}")
    assert r.status_code == 200
    _clean(r.text)
    assert present in r.text
    assert absent not in r.text


def test_reminder_rows_use_latest_fire():
    from app.glance import _collect_reminder_rows

    rows = _collect_reminder_rows(TASKS, INBOX, INBOX_HISTORY)
    assert [r["task_id"] for r in rows] == ["rem-1"]
    assert rows[0]["ts"] == INBOX[1]["timestamp"]


def test_reminder_done_deletes_only_reminders(agent, client):
    tasks_file = agent / "memory" / "scheduled_tasks.json"

    def ids():
        return [t["id"] for t in json.loads(tasks_file.read_text())]

    page = client.get("/app/glance?filter=Reminders").text
    assert "glance/reminder/done" in page and "hx-confirm" in page

    r = client.post("/app/glance/reminder/done", data={"task_id": "nightly"})
    assert r.status_code == 200 and "Failed to clear reminder" in r.text
    assert "nightly" in ids()

    r = client.post("/app/glance/reminder/done", data={"task_id": XSS})
    assert "<script>alert" not in r.text

    r = client.post("/app/glance/reminder/done", data={"task_id": "rem-1"})
    assert r.status_code == 200 and "Reminder cleared" in r.text
    assert ids() == ["rem-unfired", "nightly", "off"]
    assert "stand up and stretch" not in r.text


# ── Memory ────────────────────────────────────────────────────────────────


def test_memory_renders_every_section(agent):
    from app import memory_tab

    html = _render(memory_tab)
    _clean(html)
    for text in (
        "Memory Overview",
        "Long-term Memory",
        "long_term_memory.lancedb",
        "5 active · 0 archived",
        "Journal (5 entries)",
        "goal of cycle 5",
        "action 5",
        "older archived command",
        "telegram |",
        "All 5 cycles",
        "ID: g-1",
        "/_/agent/workspace/a.txt",
        "x/agent/b",
    ):
        assert text in html, text
    assert "memory/search" not in html
    assert "Cycle ? " not in html


def test_memory_journal_paging(agent, client):
    entries = [{**JOURNAL[0], "cycle_number": n} for n in range(100, 125)]
    (agent / "memory" / "journal.json").write_text(json.dumps(entries))
    cache_mod._cache_clear_all()
    first = client.get("/app/memory/journal?offset=0").text
    second = client.get("/app/memory/journal?offset=20").text
    assert "Page 1 of 2" in first and "Next →" in first
    assert "Page 2 of 2" in second and "← Previous" in second
    assert client.get("/app/memory/journal?offset=-9").status_code == 200


def test_memory_goals_filter(agent, client):
    r = client.get("/app/memory/goals?status=completed")
    assert "finished goal" in r.text and "ship the report" not in r.text
    assert "Showing 1 of 2 goals" in r.text


def test_memory_file_route_only_serves_listed_files(agent, client):
    assert "Notes" in client.get("/app/memory/file?name=notes.md").text
    assert "agent_status" in client.get("/app/memory/file?name=state.json").text
    memory = agent / "memory"
    (memory / "vault.kdbx").write_text("secret-bytes")
    try:
        for name in ("vault.kdbx", "../messages/inbox.json", "/etc/passwd", XSS):
            r = client.get("/app/memory/file", params={"name": name})
            assert "Could not read" in r.text
            assert "secret-bytes" not in r.text
            _clean(r.text)
            raw = client.get("/app/memory/file/raw", params={"name": name})
            assert raw.status_code == 404
    finally:
        (memory / "vault.kdbx").unlink()


def test_memory_file_images_and_long_text(agent, client, monkeypatch):
    from app import memory_tab

    png, text = agent / "memory" / "a b.png", agent / "memory" / "long.txt"
    png.write_bytes(b"\x89PNG-data")
    text.write_text("x" * 50 + "TAIL")
    monkeypatch.setattr(memory_tab, "MAX_FILE_CHARS", 50)
    monkeypatch.setattr(
        "app.data.load_memory_files", lambda: ["a b.png", "long.txt", "notes.md"]
    )
    try:
        view = client.get("/app/memory/file", params={"name": "a b.png"}).text
        assert "memory/file/raw?name=a%20b.png" in view
        raw = client.get("/app/memory/file/raw", params={"name": "a b.png"})
        assert raw.content == b"\x89PNG-data"
        assert raw.headers["content-type"] == "image/png"
        # Only images are served raw.
        assert client.get("/app/memory/file/raw?name=notes.md").status_code == 404
        view = client.get("/app/memory/file?name=long.txt").text
        assert "first 50 of 54" in view and "TAIL" not in view
    finally:
        png.unlink()
        text.unlink()


def test_memory_cycle_table_is_capped(agent, client, monkeypatch):
    from app import memory_tab

    monkeypatch.setattr(memory_tab, "MAX_CYCLE_ROWS", 1)
    assert "Last 1 of " in client.get("/app/tab/memory").text


def test_memory_log_actions(agent, client):
    logs = agent / "memory" / "logs"
    out = logs / "bash-1.out"
    out.write_text(f"first line {XSS}")
    (logs / "bash-1.json").write_text(
        json.dumps(
            {
                "command_num": 1,
                "command": "echo hi",
                "status": "completed",
                "started_at": NOW.isoformat(),
                "stdout_log": str(out),
            }
        )
    )
    cache_mod._cache_clear_all()

    r = client.post("/app/memory/log/toggle?num=1")
    assert "echo hi" in r.text and "first line" in r.text
    _clean(r.text)

    out.write_text("second line")
    r = client.post("/app/memory/log/refresh?num=1")
    assert "second line" in r.text

    # A second toggle hides the output again.
    assert "second line" not in client.post("/app/memory/log/toggle?num=1").text

    r = client.post("/app/memory/log/refresh", params={"num": XSS})
    assert r.status_code == 200 and "not found" in r.text
    _clean(r.text)


def test_glance_malformed_data_shows_inline_error(agent, server_errors):
    from app import glance

    (agent / "messages" / "outbox.json").write_text(json.dumps(["not a dict"]))
    cache_mod._cache_clear_all()
    html = _render(glance)
    assert "tab-error" in html and 'id="glance-root"' in html
