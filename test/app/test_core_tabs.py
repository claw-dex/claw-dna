"""Command Center, Services & Cron, System, Credentials and Email tabs.

Everything runs against the AGENT_DIR sandbox from conftest. KeePass, SSH, IMAP
and service_manager calls are redirected or stubbed: no real credential,
mailbox or process is touched.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ERROR_BOX = "tab-error"
XSS = "<img src=x onerror=alert(1)>"
RAW_XSS = "<img src=x"


@pytest.fixture(autouse=True)
def _fresh_caches():
    from app.data import _cache_clear_all

    _cache_clear_all()
    yield
    _cache_clear_all()


@pytest.fixture
def put(sandbox):
    """Write JSON files under the sandbox and restore them after the test."""
    from app.data import _cache_clear_all

    saved = {}

    def _put(rel: str, data):
        path = sandbox / rel
        if path not in saved:
            saved[path] = path.read_bytes() if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        _cache_clear_all()
        return path

    yield _put
    for path, old in saved.items():
        if old is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(old)


def _read(path):
    return json.loads(path.read_text())


def _tab(client, slug):
    r = client.get(f"/app/tab/{slug}")
    assert r.status_code == 200
    assert ERROR_BOX not in r.text
    return r.text


def _post(client, url, **data):
    r = client.post(f"/app/{url}", data=data)
    assert r.status_code == 200, r.text
    return r


# ── Command Center ────────────────────────────────────────────────────────
GOALS = [
    {
        "id": "goal-001",
        "goal": "Long-term goal",
        "status": "completed",
        "created_at": "2026-05-01T00:00:00+00:00",
    },
    {
        "id": "task-9",
        "goal": f"Short goal {XSS}",
        "status": "failed",
        "source": "telegram",
        "created_at": "2026-05-02T00:00:00+00:00",
    },
    {
        "id": "task-10",
        "goal": "Delegated goal",
        "status": "in_progress",
        "delegated_to": {"name": "ada", "type": "internal"},
        "delegated_at": "2026-05-03T10:11:12+00:00",
        "delegated_message_id": "0123456789abcdef",
        "notes": "some notes",
    },
]


@pytest.fixture
def commands(put):
    return {
        "goals": put("memory/goal.json", GOALS),
        "goal_history": put("memory/goal_history.json", []),
        "inbox": put(
            "messages/inbox.json",
            [
                {
                    "type": "goal",
                    "content": f"queued {XSS}",
                    "timestamp": "2026-05-04T00:00:00+00:00",
                    "from": {"source": "portal"},
                },
                {
                    "type": "message",
                    "content": {"k": "structured"},
                    "timestamp": "2026-05-04T01:00:00+00:00",
                },
            ],
        ),
        "inbox_history": put(
            "messages/inbox_history.json",
            [
                {
                    "type": "message",
                    "content": "from telegram",
                    "timestamp": "2026-05-01T01:00:00+00:00",
                    "from": {"source": "telegram"},
                },
                {
                    "type": "message",
                    "content": "legacy source",
                    "timestamp": "2026-05-01T02:00:00+00:00",
                    "source": "slack",
                },
                {
                    "type": "message",
                    "content": {"nested": XSS},
                    "timestamp": "2026-05-01T03:00:00+00:00",
                    "channel": "ops-channel",
                },
            ],
        ),
        "outbox": put(
            "messages/outbox.json",
            [
                {
                    "type": "needs_human",
                    "subject": "Approve",
                    "content": f"please {XSS}",
                    "timestamp": "2026-05-04T02:00:00+00:00",
                }
            ],
        ),
        "outbox_history": put(
            "messages/outbox_history.json",
            [
                {
                    "type": "response",
                    "subject": "Done",
                    "content": "y" * 900,
                    "timestamp": "2026-05-01T04:00:00+00:00",
                }
            ],
        ),
    }


class TestCommands:
    def test_renders_all_panels(self, client, commands):
        html = _tab(client, "commands")
        assert RAW_XSS not in html
        for text in (
            "Queue Command to Agent Inbox for Next Cycle",
            "Goals (3)",
            "Inbox (2)",
            "Outbox (1)",
            "source: telegram",
            "🤝 → ada (internal)",
            "Delegated at: 2026-05-03 10:11:12",
            "message_id: 01234567…",
            "Archive &amp; Clean Up (1)",
            "Approve",
            "structured",
        ):
            assert text in html, text

    def test_priority_slider_submits_integers_with_p1_on_the_right(
        self, client, commands
    ):
        html = _tab(client, "commands")
        slider = html[html.index('type="range"') - 200 :][:600]
        assert 'dir="rtl"' in slider and 'name="priority"' in slider
        assert "<output>P3</output>" in html

    def test_history_uses_inbox_history_and_shows_sources(self, client, commands):
        r = client.get("/app/commands/history?n=5")
        assert r.status_code == 200 and ERROR_BOX not in r.text
        for text in ("telegram", "slack", "ops-channel", "nested", "Show full"):
            assert text in r.text, text
        assert RAW_XSS not in r.text
        one = client.get("/app/commands/history?n=1").text
        assert "Done" in one and "from telegram" not in one

    def test_send_writes_inbox(self, client, commands):
        r = _post(
            client, "commands/send", cmd_type="goal", content=" do it ", priority="1"
        )
        assert "Goals (3)" in r.text
        assert 'id="glance-root"' in r.text  # Quick Glance refreshed too
        item = _read(commands["inbox"])[-1]
        assert (item["type"], item["content"], item["priority"]) == ("goal", "do it", 1)

    def test_send_rejects_empty(self, client, commands):
        r = _post(
            client, "commands/send", cmd_type="message", content="  ", priority="2"
        )
        assert "Content cannot be empty." in r.text
        assert "<output>P2</output>" in r.text
        assert len(_read(commands["inbox"])) == 2

    def test_goals_archive_keeps_long_term_goals(self, client, commands):
        r = _post(client, "commands/goals-archive")
        assert [g["id"] for g in _read(commands["goals"])] == ["goal-001", "task-10"]
        assert [g["id"] for g in _read(commands["goal_history"])] == ["task-9"]
        assert "Clean Up" not in r.text

    def test_goal_status(self, client, commands):
        url = "commands/goal-status"
        _post(client, url, idx="1", goal_id="task-9", status="completed")
        assert _read(commands["goals"])[1]["status"] == "completed"
        _post(client, url, idx="1", goal_id="task-9", status="bogus")
        assert _read(commands["goals"])[1]["status"] == "completed"
        # The list changed since the page was drawn: refuse to write.
        _post(client, url, idx="0", goal_id="task-9", status="pending")
        assert _read(commands["goals"])[0]["status"] == "completed"

    def test_inbox_delete(self, client, commands):
        _post(client, "commands/inbox-delete", idx="0", ts="stale")
        assert len(_read(commands["inbox"])) == 2
        _post(client, "commands/inbox-delete", idx="0", ts="2026-05-04T00:00:00+00:00")
        assert [i["type"] for i in _read(commands["inbox"])] == ["message"]

    def test_outbox_clear_archives(self, client, commands):
        _post(client, "commands/outbox-clear")
        assert _read(commands["outbox"]) == []
        assert _read(commands["outbox_history"])[-1]["subject"] == "Approve"


# ── Services & Cron ───────────────────────────────────────────────────────
@pytest.fixture
def services(put, sandbox):
    out = put("memory/logs/web.out", "\n".join(f"line-{i}" for i in range(250)))
    err = put("memory/logs/web.err", f"boom {XSS}\n")
    path = put(
        "memory/services.json",
        {
            "web": {
                "pid": 999999999,
                "port": 9000,
                "command": ["python", "-m", "http.server"],
                "started": "2026-05-01T00:00:00+00:00",
                "auto_start": True,
                "stdout_log": str(out),
                "stderr_log": str(err),
            }
        },
    )
    tasks = put(
        "memory/scheduled_tasks.json",
        [
            {
                "id": "daily",
                "schedule_type": "cron",
                "schedule": "0 9 * * *",
                "type": "message",
                "content": f"say {XSS}",
                "priority": 2,
                "enabled": True,
            },
            {
                "id": "poll",
                "schedule_type": "interval",
                "interval_minutes": 15,
                "type": "goal",
                "content": "poll it",
                "enabled": False,
            },
        ],
    )
    return {"services": path, "tasks": tasks}


class TestServices:
    def test_renders_services_and_tasks(self, client, services):
        html = _tab(client, "services")
        assert RAW_XSS not in html
        for text in ("web", "9000", "stopped", "0 9 * * * (UTC)", "every 15m"):
            assert text in html, text
        assert "last 200 of 250 lines" in html
        assert "line-249" in html and "line-49\n" not in html
        assert 'hx-get="services/logs?name=web"' in html
        assert "every 10s" in html

    def test_log_fragment(self, client, services):
        r = client.get("/app/services/logs?name=web")
        assert "line-249" in r.text and RAW_XSS not in r.text
        assert "No log files" in client.get("/app/services/logs?name=nope").text

    def test_log_download(self, client, services):
        r = client.get("/app/services/logs/web/download?stream=stdout")
        assert r.status_code == 200 and "line-0\n" in r.text
        for bad in ("web/download?stream=../x", "nope/download?stream=stdout"):
            assert client.get(f"/app/services/logs/{bad}").status_code == 404

    def test_start_failure_offers_help(self, client, services, monkeypatch):
        import app.data

        monkeypatch.setattr(
            app.data, "start_service", lambda n: {"ok": False, "error": f"no {XSS}"}
        )
        r = _post(client, "services/start", name="web")
        assert "Ask AI for Help" in r.text and RAW_XSS not in r.text
        r = _post(client, "services/ask-ai", name="web")
        assert r.headers["hx-trigger"] == "chatPending"
        assert "Ask AI for Help" not in r.text

    def test_stop_error_is_shown_escaped(self, client, services, monkeypatch):
        import app.data

        monkeypatch.setattr(
            app.data, "stop_service", lambda n: {"ok": False, "error": XSS}
        )
        r = _post(client, "services/stop", name="web")
        assert "&lt;img" in r.text and RAW_XSS not in r.text

    def test_delete_needs_confirmation(self, client, services, monkeypatch):
        import app.data

        removed = []
        monkeypatch.setattr(
            app.data, "remove_service", lambda n: removed.append(n) or {"ok": True}
        )
        assert "Confirm Delete" in _post(client, "services/delete-ask", name="web").text
        r = _post(client, "services/delete-cancel", name="web")
        assert "Confirm Delete" not in r.text and removed == []
        _post(client, "services/delete", name="web")
        assert removed == ["web"]

    def test_edit_task_saves_inbox_type(self, client, services):
        _post(
            client,
            "services/sched/save",
            tid="daily",
            msg_id="sched-edit-msg-0",
            content="new",
            inbox_type="goal",
            priority="4",
            schedule_val="0 8 * * *",
        )
        t = _read(services["tasks"])[0]
        assert (t["type"], t["priority"]) == ("goal", 4)
        assert (t["content"], t["schedule"]) == ("new", "0 8 * * *")

    @pytest.mark.parametrize(
        "change, message",
        [
            ({"inbox_type": "bash"}, "Invalid inbox type."),
            ({"priority": "9"}, "Priority must be"),
            ({"priority": "inf"}, "Priority must be"),
            ({"interval": "0"}, "Interval must be"),
            ({"tid": "ghost"}, "not found"),
        ],
    )
    def test_edit_task_validation(self, client, services, change, message):
        before = services["tasks"].read_text()
        data = {
            "tid": "poll",
            "msg_id": "sched-edit-msg-1",
            "content": "x",
            "inbox_type": "goal",
            "priority": "3",
            "interval": "5",
        }
        r = _post(client, "services/sched/save", **{**data, **change})
        assert message in r.text
        assert r.headers["hx-retarget"] == "#sched-edit-msg-1"
        assert services["tasks"].read_text() == before

    def test_create_toggle_delete(self, client, services):
        url = "services/sched/create"
        new = {"new_id": "n1", "content": "c", "interval": "30"}
        assert "required" in _post(client, url, **{**new, "content": ""}).text
        assert "Invalid" in _post(client, url, **{**new, "inbox_type": "x"}).text
        assert "already exists" in _post(client, url, **{**new, "new_id": "poll"}).text
        _post(client, url, **new)
        assert _read(services["tasks"])[-1]["interval_minutes"] == 30
        _post(client, "services/sched/toggle", tid="n1")
        assert _read(services["tasks"])[-1]["enabled"] is False
        _post(client, "services/sched/delete", tid="n1")
        assert [t["id"] for t in _read(services["tasks"])] == ["daily", "poll"]


# ── System ────────────────────────────────────────────────────────────────
SYSTEM_PANELS = (
    "health",
    "collector",
    "usage",
    "runscript",
    "errors",
    "validation",
    "memfiles",
    "scripts",
    "cyclelogs",
)


def _panel(client, key):
    r = client.get(f"/app/system/sec/{key}")
    assert r.status_code == 200 and ERROR_BOX not in r.text, r.text
    return r.text


@pytest.fixture
def fake_script(sandbox):
    path = sandbox / "scripts" / "memory_ask.py"
    path.write_text('"""memory_ask.py — ask the store."""\n')
    from app.data import _cache_clear_all

    _cache_clear_all()
    yield path
    path.unlink()


@pytest.fixture
def metrics_store(sandbox):
    """Build the real DuckDB store in the sandbox; put the old one back after."""
    pytest.importorskip("duckdb")
    import metrics_db

    from app.data import _cache_clear_all

    path = metrics_db.db_path()
    assert str(path).startswith(str(sandbox))
    old = path.read_bytes() if path.exists() else None

    def build():
        metrics_db.refresh(force=True)
        _cache_clear_all()

    yield build
    if old is None:
        path.unlink(missing_ok=True)
    else:
        path.write_bytes(old)


class TestSystem:
    @pytest.mark.parametrize("key", SYSTEM_PANELS)
    def test_every_panel_renders(self, client, key):
        _panel(client, key)

    def test_layout_links_every_lazy_panel(self, client):
        html = _tab(client, "system")
        for key in SYSTEM_PANELS[1:]:
            assert f"system/sec/{key}" in html

    def test_store_unavailable(self, client, monkeypatch):
        from app import system_tab
        from app.data import system_tab_data

        monkeypatch.setattr(system_tab, "built_at", lambda: None)
        monkeypatch.setattr(system_tab, "load_handler_status", lambda: [])
        monkeypatch.setattr(
            system_tab_data,
            "load_memory_file_health",
            lambda: {"rows": [], "available": False},
        )
        assert "Metrics store unavailable" in _panel(client, "collector")
        assert "Metrics store unavailable" in _panel(client, "memfiles")

    def test_collector_reports_failures_and_staleness(self, client, monkeypatch):
        from app import system_tab

        old = datetime.now(timezone.utc) - timedelta(minutes=90)
        monkeypatch.setattr(system_tab, "built_at", old.isoformat)
        monkeypatch.setattr(
            system_tab,
            "load_handler_status",
            lambda: [
                {"name": "usage", "ok": True, "state": "collected"},
                {"name": "bad", "ok": False, "state": "error", "error": XSS},
            ],
        )
        html = _panel(client, "collector")
        assert "last built 90m ago" in html and "usage (collected)" in html
        assert "failed: " in html and RAW_XSS not in html

    def test_token_usage(self, client, monkeypatch):
        from app import system_tab

        totals = {
            "available": True,
            "transcripts": 3,
            "requests": 42,
            "total_tokens": 4_630_000,
            "output_tokens": 812,
            "cache_read_input_tokens": 44_100,
            "cache_creation_input_tokens": 2_000,
            "input_tokens": 10,
            "models": ["model-a", XSS],
            "collected_at": "2026-05-01T10:20:30+00:00",
            "pending": 2,
        }
        day = {"total_tokens": 5, "requests": 6, "cycles": 7}
        monkeypatch.setattr(system_tab, "load_usage_totals", lambda: totals)
        monkeypatch.setattr(
            system_tab,
            "load_usage_daily",
            lambda limit: [{**day, "day": "2026-05-02"}, {**day, "day": "2026-05-01"}],
        )
        html = _panel(client, "usage")
        for text in ("4.63M", "812", "44.1K", "42 requests", "Backfilling", "model-a"):
            assert text in html, text
        assert "collected 2026-05-01 10:20 UTC" in html
        assert html.index("2026-05-01: 6 request(s) in 7") < html.index("2026-05-02: ")
        assert RAW_XSS not in html

    def test_memory_files_from_real_metrics_store(self, client, put, metrics_store):
        put("memory/journal_archive.json", [{"cycle": 1}, {"cycle": 2}])
        put("memory/cycles.json", json.dumps(["x" * 1000] * 600))
        metrics_store()
        html = _panel(client, "memfiles")
        assert "Journal (archive)" in html and "2 entries" in html
        assert "large (" in html and "tone-text-warning" in html
        assert "Metrics collected" in _panel(client, "collector")

    def test_errors_download_and_clear(self, client, server_errors):
        server_errors.write_text(
            json.dumps(
                [
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "tab": "Memory",
                        "error": XSS,
                        "traceback": "tb",
                    }
                ]
            )
        )
        html = _panel(client, "errors")
        assert "1 error(s) in the last 24 hours" in html and RAW_XSS not in html
        r = client.get("/app/system/errors/download")
        assert "server_errors.json" in r.headers["content-disposition"]
        assert r.json()[0]["tab"] == "Memory"
        assert "No tab errors logged" in _post(client, "system/errors/clear").text
        assert _read(server_errors) == []

    def test_script_arguments_match_existing_scripts(self):
        """The Run Script form must not offer scripts that were removed."""
        from app.system_tab import _SCRIPT_ARGS

        scripts = Path(__file__).resolve().parents[2] / "scripts"
        missing = [n for n in _SCRIPT_ARGS if not (scripts / n).exists()]
        assert missing == []

    def test_run_script(self, client, fake_script, monkeypatch):
        from app import system_tab

        calls = []

        def fake_run(name, args):
            calls.append((name, args))
            return {"ok": True, "exit_code": 3, "stdout": XSS, "stderr": ""}

        monkeypatch.setattr(system_tab, "run_script", fake_run)
        assert "--min-score" in _panel(client, "runscript")
        r = _post(
            client,
            "system/run-script",
            script="memory_ask.py",
            chk_0="1",
            txt_1="0.5",
            extra="what now",
        )
        assert calls == [
            (
                "memory_ask.py",
                ["--context-only", "--min-score", "0.5", "what", "now"],
            )
        ]
        assert "exited with code 3" in r.text and RAW_XSS not in r.text
        r = _post(client, "system/run-script", script="../evil.py")
        assert "Unknown script" in r.text and len(calls) == 1

    def test_cycle_logs(self, client, sandbox):
        path = sandbox / "memory" / "logs" / "cycle-12.log"
        path.write_text(f"start {XSS}\n" + "z" * 30000)
        from app.data import _cache_clear_all

        _cache_clear_all()
        try:
            html = _panel(client, "cyclelogs")
            assert "Cycle 12" in html and "truncated" in html
            assert RAW_XSS not in html
            url = "/app/system/cycle-log/download?cycle="
            assert client.get(url + "12").text.startswith("start")
            assert client.get(url + "999").status_code == 404
        finally:
            path.unlink()


# ── Credentials ───────────────────────────────────────────────────────────
SECRET = "s3cr3t-Pa55"


@pytest.fixture
def keepass(tmp_path, monkeypatch):
    pytest.importorskip("pykeepass")
    from app.data import credentials_data as creds

    monkeypatch.setattr(creds, "KEEPASS_DIR", tmp_path / "kp")
    monkeypatch.setattr(creds, "DB_PATH", tmp_path / "kp" / "credentials.kdbx")
    monkeypatch.setattr(creds, "SSH_DIR", tmp_path / "ssh")
    monkeypatch.setattr(creds, "SSH_KEY_PATH", tmp_path / "ssh" / "id_ed25519")
    assert creds.init_db()[0] == "ok"
    status, _ = creds.add_entry(
        f"Site {XSS}", "bob", SECRET, "https://x.test", "note", "(none)", ""
    )
    assert status == "ok"
    return creds


class TestCredentials:
    def test_password_is_never_in_the_page(self, client, keepass):
        html = _tab(client, "credentials")
        listing = client.get("/app/credentials/list?search=bob").text
        for body in (html, listing):
            assert "bob" in body
            assert SECRET not in body and RAW_XSS not in body

    def test_reveal_and_edit_are_post_only_and_not_cached(self, client, keepass):
        uid = keepass.search_entries()[0]["uuid"]
        for url in ("credentials/reveal", "credentials/edit-form"):
            assert SECRET not in client.get(f"/app/{url}?uid={uid}").text
            r = _post(client, url, uid=uid)
            assert SECRET in r.text
            assert "no-store" in r.headers["cache-control"]
        assert SECRET not in _post(client, "credentials/hide", uid=uid).text

    def test_add_save_delete(self, client, keepass):
        assert "required" in _post(client, "credentials/add", title="T").text
        new = {"title": "T", "username": "u", "password": SECRET}
        assert SECRET not in _post(client, "credentials/add", **new).text
        assert "already exists" in _post(client, "credentials/add", **new).text
        uid = next(e["uuid"] for e in keepass.search_entries() if e["title"] == "T")
        r = _post(client, "credentials/save", uid=uid, title="")
        assert "Title cannot be empty" in r.text
        _post(client, "credentials/save", **{**new, "uid": uid, "username": "u2"})
        assert keepass.get_entry(uid)["username"] == "u2"
        assert "Confirm Delete" in _post(client, "credentials/delete-ask", uid=uid).text
        assert keepass.get_entry(uid) is not None
        _post(client, "credentials/delete", uid=uid)
        assert keepass.get_entry(uid) is None

    def test_ssh_key(self, client, keepass):
        r = _post(client, "credentials/ssh-save", key=" ")
        assert "cannot be empty" in r.text and not keepass.ssh_key_installed()
        r = _post(client, "credentials/ssh-save", key="PRIVATE-KEY-BODY")
        assert "PRIVATE-KEY-BODY" not in r.text
        assert keepass.SSH_KEY_PATH.stat().st_mode & 0o777 == 0o400

    def test_replace_database(self, client, keepass):
        def upload(name, data):
            return client.post(
                "/app/credentials/kdbx-validate", files={"kdbx": (name, data)}
            ).text

        original = keepass.DB_PATH.read_bytes()
        assert "Only" in upload("x.txt", b"x")
        assert "Invalid" in upload("x.kdbx", b"junk")
        upload("x.kdbx", original)
        r = _post(client, "credentials/kdbx-replace", confirm_text="nope")
        assert "You must type" in r.text
        backup = keepass.DB_PATH.with_suffix(".kdbx.bak")
        assert not backup.exists()
        _post(client, "credentials/kdbx-replace", confirm_text="confirm")
        assert backup.read_bytes() == original


# ── Email ─────────────────────────────────────────────────────────────────
class FakeMail:
    """Stands in for keepass.py / email_imap.py behind ``run_script``."""

    def __init__(self, count=45, url="imap.gmail.com"):
        self.calls = []
        self.url = url
        self.present = True
        self.fail_fetch = False
        start = datetime(2026, 5, 1, tzinfo=timezone.utc)
        self.messages = [
            {
                "uid": str(i),
                "subject": f"Subject-{i:02d} {XSS}",
                "from": f"p{i}@example.com",
                # Mixed offsets, as real mailboxes have.
                "date": (start + timedelta(hours=i)).strftime(
                    "%a, %d %b %Y %H:%M:%S " + ("+0000" if i % 2 else "-0000")
                ),
            }
            for i in range(count)
        ]

    def named(self, verb):
        return [a for _, a in self.calls if verb in a]

    def __call__(self, script, args=None):
        self.calls.append((script, args))
        ok = lambda d: {"ok": True, "exit_code": 0, "stdout": json.dumps(d)}  # noqa
        bad = {"ok": True, "exit_code": 1, "stdout": "", "stderr": f"nope {XSS}"}
        if script == "keepass.py":
            if "get" in args:
                entry = {"username": "me@x.test", "url": self.url, "password": SECRET}
                return ok(entry) if self.present else bad
            self.present = "store" in args
            return ok({})
        if args[0] == "auth":
            return ok({"status": "ok", "email": "me@x.test"})
        if args[0] == "fetch":
            if self.fail_fetch:
                return bad
            n = int(args[args.index("--max") + 1])
            res = ok({"messages": self.messages[-n:]})
            res["stdout"] = res["stdout"][:20000]  # a cut-off reply
            return res
        uid = args[args.index("--uid") + 1]
        return ok(
            {"subject": "S", "from": "F", "date": "D", "body_text": f"body {uid} {XSS}"}
        )


@pytest.fixture
def mail(monkeypatch):
    from app.data import email_data

    fake = FakeMail()
    monkeypatch.setattr(email_data, "run_script", fake)
    return fake


class TestEmail:
    def test_inbox_first_page(self, client, mail):
        _tab(client, "email")
        html = client.get("/app/email/main").text
        assert ERROR_BOX not in html and RAW_XSS not in html
        assert SECRET not in html
        assert "Connected — me@x.test" in html
        assert "Showing 1–20 of 45 emails" in html and "Page 1 / 3" in html
        assert html.index("Subject-44") < html.index("Subject-43")
        assert "Subject-24" not in html
        fetch = mail.named("fetch")[0]
        assert fetch[fetch.index("--max") + 1] == "100"

    def test_paging_and_page_size(self, client, mail):
        client.get("/app/email/main")
        r = _post(client, "email/page", page="3")
        assert "Showing 41–45 of 45" in r.text and "Subject-00" in r.text
        assert "Page 1 / 3" in _post(client, "email/page", page="99").text
        r = _post(client, "email/inbox", ctl="1", status="Unread", page_size="50")
        assert "Showing 1–45 of 45" in r.text and "Page 1 / 1" in r.text
        r = _post(client, "email/inbox", ctl="1", page_size="7")
        assert "Showing 1–45 of 45" in r.text
        assert "Showing 1–45 of 45" in _post(client, "email/inbox", ctl="1").text

    def test_read_close_and_uid_check(self, client, mail):
        client.get("/app/email/main")
        r = _post(client, "email/read", uid="44")
        assert "body 44" in r.text and RAW_XSS not in r.text
        _post(client, "email/read", uid="44")
        assert len(mail.named("read")) == 1  # cached
        r = _post(client, "email/read", uid="1 OR 2")
        assert "not found" in r.text and len(mail.named("read")) == 1
        # Stays open across a refresh of the list, until closed.
        assert "body 44" in _post(client, "email/inbox", ctl="1").text
        assert _post(client, "email/close").text.strip() == ""
        assert "body 44" not in _post(client, "email/inbox", ctl="1").text

    def test_filters_choose_mailbox_and_read_cache_is_per_mailbox(self, client, mail):
        client.get("/app/email/main")
        _post(client, "email/read", uid="44")
        _post(client, "email/inbox", ctl="1", status="All", hide_archived="")
        fetch = mail.named("fetch")[-1]
        assert "[Gmail]/All Mail" in fetch and "all" in fetch
        _post(client, "email/read", uid="44")
        assert [a[2] for a in mail.named("read")] == ["INBOX", "[Gmail]/All Mail"]

    def test_refresh_refetches(self, client, mail):
        client.get("/app/email/main")
        _post(client, "email/inbox", ctl="1", hide_archived="1")
        assert len(mail.named("fetch")) == 1
        _post(client, "email/inbox", ctl="1", hide_archived="1", refresh="1")
        assert len(mail.named("fetch")) == 2

    def test_fetch_error_is_escaped(self, client, mail):
        mail.fail_fetch = True
        html = client.get("/app/email/main").text
        assert "Email fetch failed" in html and RAW_XSS not in html

    def test_oversized_list_is_reduced_not_shown_as_empty(self, client, mail):
        mail.messages = [
            {**mail.messages[0], "uid": str(i), "subject": "long " * 50}
            for i in range(100)
        ]
        html = client.get("/app/email/main").text
        assert "No emails found" not in html
        assert "Showing 1–20 of 50 emails (newest 50 only)" in html

    def test_unreadable_list_is_an_error(self, client, mail):
        mail.messages = [{**mail.messages[0], "subject": "x" * 30000}]
        html = client.get("/app/email/main").text
        assert "Could not read the message list" in html

    def test_credentials_save_and_remove(self, client, mail):
        mail.present = False
        assert "Connect a mailbox" in client.get("/app/email/main").text
        r = _post(client, "email/save-cred", email="me@x.test", password=SECRET)
        assert "all required" in r.text and SECRET not in r.text
        r = _post(
            client,
            "email/save-cred",
            server="imap.x.test",
            email="me@x.test",
            password=SECRET,
        )
        assert "Connected" in r.text and SECRET not in r.text
        r = _post(client, "email/remove-cred")
        assert "Connect a mailbox" in r.text and mail.named("delete")


def test_token_usage_lists_each_day(client, monkeypatch):
    from app import system_tab

    totals = dict.fromkeys(
        (
            "total_tokens",
            "output_tokens",
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "requests",
        ),
        1500,
    )
    totals |= {"available": True, "transcripts": 1, "models": [], "pending": 0}
    day = {"day": f"2026-05-01{XSS}", "requests": 17, "cycles": 3, "total_tokens": 1500}
    monkeypatch.setattr(system_tab, "load_usage_totals", lambda: totals)
    monkeypatch.setattr(system_tab, "load_usage_daily", lambda limit=14: [day])
    html = client.get("/app/system/sec/usage").text
    assert ERROR_BOX not in html and RAW_XSS not in html
    table = html[html.index("<table") : html.index("</table>")]
    assert "2026-05-01" in table and ">17<" in table and "1.5K" in table
