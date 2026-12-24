"""scripts/app_check.py: headless render check used by heartbeat.sh."""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_CHECK = REPO_ROOT / "scripts" / "app_check.py"


def _run(sandbox, *args):
    env = dict(os.environ, AGENT_DIR=str(sandbox))
    return subprocess.run(
        [sys.executable, str(APP_CHECK), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=str(REPO_ROOT),
    )


def test_app_check_passes_and_writes_result(sandbox):
    r = _run(sandbox, "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[app-check] OK" in r.stdout
    result = json.loads((sandbox / "memory" / "app_check_result.json").read_text())
    assert result["status"] == "ok"
    assert set(result["checks"]) == {
        "server_render",
        "commands_tab_form",
        "server_errors",
    }


def test_app_check_never_touches_real_state(sandbox):
    """The form check must queue its message in a copy, not in the agent's inbox."""
    inbox = sandbox / "messages" / "inbox.json"
    errors = sandbox / "memory" / "server_errors.json"
    saved = {p: p.read_text() if p.exists() else None for p in (inbox, errors)}
    crash = {"tab": "Memory", "error": "old crash", "timestamp": "2026-01-01T00:00:00Z"}
    try:
        inbox.write_text("[]")
        errors.write_text(json.dumps([crash, crash]))
        r = _run(sandbox, "--json")
        assert r.returncode == 0, r.stdout + r.stderr
        assert inbox.read_text() == "[]"
        result = json.loads((sandbox / "memory" / "app_check_result.json").read_text())
        assert result["checks"]["server_errors"]["errors"] == [crash]
    finally:
        for path, data in saved.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(data)


def test_error_phrase_in_page_content_is_not_a_failure(sandbox):
    """Prose like 'encountered an error' in agent data must not trigger heal:app_error."""
    phrase = "The service encountered an error while starting."
    journal = sandbox / "memory" / "journal.json"
    original = journal.read_text() if journal.exists() else None
    history = sandbox / "memory" / "chat" / "main" / "chat_history.json"
    history.parent.mkdir(parents=True, exist_ok=True)
    original_history = history.read_text() if history.exists() else None
    try:
        journal.write_text(
            json.dumps(
                [
                    {
                        "cycle_number": 6,
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "summary": phrase,
                        "actions": [phrase],
                    }
                ]
            )
        )
        history.write_text(json.dumps([{"role": "assistant", "content": phrase}]))
        r = _run(sandbox)
        assert r.returncode == 0, r.stdout + r.stderr
    finally:
        for path, data in ((journal, original), (history, original_history)):
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(data)
