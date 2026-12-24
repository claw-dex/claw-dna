#!/usr/bin/env python3
"""Headless render check for the FastHTML portal (server.py → app/main.py).

Imports the portal in-process and drives it with Starlette's TestClient,
catching syntax errors, missing imports and runtime exceptions that the
/app/healthz liveness endpoint misses.

Checks performed:
  1. server_render — the full page, every tab body and every lazily loaded
     fragment they reference (elements with an ``hx-get`` triggered on ``load``,
     or lazy expanders opened on ``toggle``), recursively. A tab, route or
     section that crashes is rendered by the portal's crash isolation as an
     inline error box (``<div class="tab-error">``); any such box is a failure.
  2. commands_tab_form — submits the Command Center form and verifies that the
     content actually lands in messages/inbox.json.
  3. server_errors — reports crashes already logged in the real
     memory/server_errors.json (informational; does not change the exit code).

The portal runs against a tmp sandbox holding a copy of the agent's JSON state,
so real data is rendered but real state is never touched.

Exit codes:
  0 = OK (render + form checks passed)
  1 = FAIL (import error, non-200 response, error box, or form not queued)
  2 = TIMEOUT (checks did not complete in time)
  3 = Render check unavailable (FastHTML / Starlette test client not importable)
"""

import json
import os
import shutil
import signal
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = Path(os.environ.get("AGENT_DIR", "/agent"))
RESULT_PATH = AGENT_DIR / "memory" / "app_check_result.json"
RENDER_TIMEOUT_S = 30
# Opening tag of the crash box emitted by app/main.py:error_box() and
# app/ui.py:guard(). Match markup, not prose: chat, journal and goal text can
# contain any phrase (and all user text is HTML-escaped by the portal).
ERROR_MARKER = '<div class="tab-error"'
BASE_URL = "/app/"
# Lazy fragments NOT fetched: chat/* would open a real Claude session;
# email/* logs into the configured IMAP server (external network I/O).
SKIP_FRAGMENT_PREFIXES = ("chat/", "email/")


class _LazyFragmentParser(HTMLParser):
    """Collect hx-get URLs of elements that load on their own (no user input)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        url, trig = a.get("hx-get"), (a.get("hx-trigger") or "")
        if not url:
            return
        words = trig.replace(",", " ").split()
        if "load" in words or trig.startswith("toggle once"):
            self.urls.append(url)


def lazy_fragment_urls(page_html: str) -> list[str]:
    """Absolute paths of the lazily loaded fragments referenced by a page."""
    parser = _LazyFragmentParser()
    try:
        parser.feed(page_html)
    except Exception:
        return []
    out = []
    for url in parser.urls:
        rel = url.split("#", 1)[0]
        if rel.startswith("/") or "://" in rel:
            continue  # portal convention: client URLs are relative to /app/
        if rel.startswith(SKIP_FRAGMENT_PREFIXES):
            continue
        out.append(urljoin(BASE_URL, rel))
    return out


def write_result(
    status: str,
    detail: str = "",
    exceptions: list[str] | None = None,
    checks: dict | None = None,
):
    """Atomically write result JSON when --json flag is passed."""
    if "--json" not in sys.argv:
        return
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": status,
        "detail": detail,
        "exceptions": exceptions or [],
        "checks": checks or {},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    tmp = RESULT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.rename(RESULT_PATH)


def _make_sandbox() -> Path:
    """Create a tmp dir mirroring /agent, seeded with a copy of its state files."""
    sandbox = Path(tempfile.mkdtemp(prefix="app-check-sandbox-"))
    for sub in ("memory/logs", "messages", "scripts", "web", "workspace"):
        (sandbox / sub).mkdir(parents=True, exist_ok=True)
    for pattern in (
        "memory/*.json",
        "memory/*.duckdb",
        "messages/*.json",
        "memory/chat/*/*.json",
    ):
        for src in AGENT_DIR.glob(pattern):
            dst = sandbox / src.relative_to(AGENT_DIR)
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            except OSError as e:
                print(f"[app-check] could not copy {src}: {e}")
    return sandbox


class _Timeout(Exception):
    pass


def _on_alarm(signum, frame):
    raise _Timeout(f"checks did not complete within {RENDER_TIMEOUT_S}s")


def check_server_render(client, portal_main) -> list[str]:
    """Fetch every page, tab and lazy fragment. Returns the list of problems."""
    failures = []
    # Modules that failed to import/register at startup
    for name, tb in sorted(portal_main._LOAD_ERRORS.items()):
        last = tb.strip().splitlines()[-1] if tb.strip() else "load error"
        failures.append(f"module app.{name}: {last}")

    pages = ["/app/healthz", "/app/"] + [
        f"/app/tab/{t[4]}" for t in portal_main.TAB_REGISTRY
    ]
    seen = set(pages)
    fragments: list[str] = []
    queue = list(pages)
    while queue:
        path = queue.pop(0)
        resp = client.get(path)
        if resp.status_code != 200:
            failures.append(f"GET {path} → HTTP {resp.status_code}")
            continue
        if ERROR_MARKER in resp.text:
            failures.append(f"GET {path} → rendered an error box")
        elif path.endswith("/healthz") and resp.text.strip() != "ok":
            failures.append(f"GET {path} → {resp.text.strip()[:80]!r}")
        for frag in lazy_fragment_urls(resp.text):
            if frag not in seen:
                seen.add(frag)
                fragments.append(frag)
                queue.append(frag)
    if "--verbose" in sys.argv or "-v" in sys.argv:
        print(f"[app-check] fetched {len(fragments)} lazy fragment(s):")
        for frag in fragments:
            print(f"  {frag}")
    return failures


def check_commands_tab_form(client, inbox_path: Path) -> list[str]:
    """Submit the Command Center form; the content must reach the sandbox inbox."""
    content = (
        f"[app-check] form submission test {datetime.now(timezone.utc).isoformat()}"
    )
    resp = client.post(
        "/app/commands/send",
        data={"cmd_type": "message", "content": content, "priority": "3"},
    )
    if resp.status_code != 200:
        return [f"commands_tab: form submission → HTTP {resp.status_code}"]
    if ERROR_MARKER in resp.text:
        return ["commands_tab: form submission rendered an error box"]
    if not inbox_path.exists():
        return ["commands_tab: inbox.json was not created by the submission"]
    if not any(m.get("content") == content for m in json.loads(inbox_path.read_text())):
        return ["commands_tab: submitted content not found in inbox.json"]
    return []


def check_server_errors() -> tuple[str, str, list[dict]]:
    """Read the real memory/server_errors.json and deduplicate its entries."""
    path = AGENT_DIR / "memory" / "server_errors.json"
    if not path.exists():
        return "ok", "", []
    try:
        errors = json.loads(path.read_text())
    except Exception as e:
        return "fail", f"Failed to read server errors: {e}", []
    if not isinstance(errors, list):
        return "ok", "", []

    unique = {}
    for err in errors:
        if isinstance(err, dict):
            unique[(err.get("tab") or err.get("method"), err.get("error"))] = err
    if not unique:
        return "ok", "", []
    return "warn", f"Found {len(unique)} unique server errors", list(unique.values())


def _run_checks(sandbox: Path) -> tuple[list[str], list[str]]:
    """Import the portal and run checks 1 and 2 against ``sandbox``."""
    # app.shared, services/shared.py and metrics_db.py read AGENT_DIR at import
    # time, so it must point at the sandbox before the portal is imported.
    os.environ["AGENT_DIR"] = str(sandbox)
    os.chdir(REPO_ROOT)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from starlette.testclient import TestClient

    try:
        import server
        from app import main as portal_main
    except _Timeout:
        raise
    except Exception as e:
        return [f"Portal import raised: {type(e).__name__}: {e}"], []

    # Before the first-run login exists every tab is blocked; check them anyway.
    portal_main.portal_config.login_enabled = lambda: True

    client = TestClient(server.asgi)
    return (
        check_server_render(client, portal_main),
        check_commands_tab_form(client, sandbox / "messages" / "inbox.json"),
    )


def main() -> int:
    try:
        import fasthtml  # noqa: F401
        from starlette.testclient import TestClient  # noqa: F401
    except (ImportError, RuntimeError) as e:
        msg = f"Render check unavailable: {e}"
        print(f"[app-check] SKIP — {msg}")
        write_result("skip", msg)
        return 3

    err_status, err_detail, server_errors = check_server_errors()
    if server_errors:
        print("\n[app-check] Server Errors (Deduplicated):")
        for i, err in enumerate(server_errors, 1):
            tab = err.get("tab") or err.get("method") or "Unknown"
            ts = str(err.get("timestamp", ""))[:19].replace("T", " ")
            print(f"  {i}. [{ts}] Tab: {tab} — {err.get('error', '')}")
        print()

    sandbox = _make_sandbox()
    signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(RENDER_TIMEOUT_S)
    try:
        render_failures, form_failures = _run_checks(sandbox)
    except _Timeout as e:
        print(f"[app-check] TIMEOUT — {e}")
        write_result("timeout", str(e))
        return 2
    except Exception as e:
        msg = f"Render raised: {type(e).__name__}: {e}"
        print(f"[app-check] FAIL — {msg}")
        write_result("fail", msg, [str(e)])
        return 1
    finally:
        signal.alarm(0)
        shutil.rmtree(sandbox, ignore_errors=True)

    checks = {
        name: {"status": "fail" if fails else "ok", "detail": "; ".join(fails[:3])}
        for name, fails in (
            ("server_render", render_failures),
            ("commands_tab_form", form_failures),
        )
    }
    checks["server_errors"] = {
        "status": err_status,
        "detail": err_detail,
        "errors": server_errors,
    }

    failures = render_failures + form_failures
    if failures:
        detail = "; ".join(failures[:3])
        print(f"[app-check] FAIL — {len(failures)} problem(s): {detail}")
        write_result("fail", detail, failures, checks)
        return 1
    print("[app-check] OK — server render + commands_tab form")
    write_result("ok", checks=checks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
