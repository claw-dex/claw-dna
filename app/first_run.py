"""First-run setup screen — shown instead of the portal while state.cycle_number == 0.

Step 1 is mandatory: the user creates the portal login. Until then every other
route is blocked (``_setup_guard`` in app/main.py) and heartbeat.sh does not start
a cycle.

Step 2: the user enters a first goal (or uploads a full backup from another container
to migrate from) and a working timezone; submitting writes the goal, saves the
settings to portal config and triggers the bootstrap heartbeat. Once
the goal exists the screen switches to a "bootstrapping" notice that polls until
the agent has completed its first cycle, then reloads into the full portal.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import available_timezones

from fasthtml.common import Div, Form, P

from app import ui
from app.data import (
    load_goals,
    load_state,
    portal_config,
    save_portal_config,
    trigger_bootstrap_heartbeat,
    write_first_goal,
)
from app.data.migration import migration_backup_path, save_backup
from app.data.uploads import UploadError, discard_uploads, parse_manifest

# No spaces, colons or braces: the browser splits the login at the first colon,
# and Caddy replaces {placeholders}.
_USERNAME_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
_PASSWORD_MIN, _PASSWORD_MAX = 12, 72  # bcrypt uses at most 72 bytes
# Browsers do not agree on how to send other characters.
_PASSWORD_RE = re.compile(r"[!-~](?:[ -~]*[!-~])?")


def _login_problem(username: str, password: str, confirm: str) -> str | None:
    if not _USERNAME_RE.fullmatch(username):
        return "The username can only contain letters, numbers and . _ @ -"
    if not _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX:
        return f"The password must have {_PASSWORD_MIN} to {_PASSWORD_MAX} characters."
    if not _PASSWORD_RE.fullmatch(password):
        return (
            "The password can only contain English letters, numbers, symbols and "
            "spaces, and cannot start or end with a space."
        )
    if password != confirm:
        return "The two passwords are not the same."
    return None


def _login_form(error: str | None = None, username: str = "admin"):
    return Div(
        P(
            "Step 1 of 2: create the login for this portal. Anyone who can open the "
            "portal can control the agent, so this step is required."
        ),
        ui.error(ui.esc(error)) if error else "",
        Form(
            ui.text_input(
                "Username",
                "username",
                value=username,
                autocomplete="username",
                required=True,
            ),
            ui.text_input(
                f"Password (at least {_PASSWORD_MIN} characters)",
                "password",
                type="password",
                autocomplete="new-password",
                minlength=_PASSWORD_MIN,
                maxlength=_PASSWORD_MAX,
                required=True,
            ),
            ui.text_input(
                "Repeat the password",
                "confirm",
                type="password",
                autocomplete="new-password",
                required=True,
            ),
            ui.submit("Create login", kind="primary"),
            hx_post="first-run/login",
            hx_target="#first-run",
            hx_swap="outerHTML",
            hx_disabled_elt="find button",
            cls="ui-form",
        ),
        ui.caption("Your browser will then ask you to sign in with this login."),
        id="first-run",
    )


def _goal_text(goals: list) -> str:
    if not goals:
        return ""
    g = goals[0]
    return g.get("goal") or g.get("content", "") or ""


def _bootstrapping(goal_text: str):
    backup = migration_backup_path()
    if backup:
        notice = [
            ui.success("Backup uploaded. The agent is migrating…"),
            ui.write(f"**Restoring from:** `{backup}`"),
            ui.info(
                "The agent is unpacking and applying the backup. "
                "This page will update automatically when migration completes."
            ),
        ]
    else:
        notice = [
            ui.success("Goal saved. The agent is bootstrapping..."),
            ui.write(f"**Your goal:** {goal_text}") if goal_text else "",
            ui.info(
                "The agent is reading your goal and initialising. "
                "This page will update automatically when it is ready."
            ),
        ]
    return Div(
        *notice,
        P("To start the automatic heartbeat, run from your terminal:"),
        ui.code("./orchestrator.sh", "bash"),
        ui.caption("Auto-refresh every 60 seconds."),
        # Poll; once the first cycle has run, first-run/poll returns HX-Refresh.
        Div(hx_get="first-run/poll", hx_trigger="every 60s", hx_swap="none"),
        id="first-run",
    )


def _form(error: str | None = None, goal: str = "", tz: str = "UTC"):
    tz_list = sorted(available_timezones())
    return Div(
        P(
            "Step 2 of 2: tell the agent what you would like it to work on. It will bootstrap "
            "itself with your goal in mind and may customise its interface accordingly."
        ),
        ui.caption(
            "Migrating from another agent container? Skip the goal and upload your "
            "`agent_full_backup_*.zip` instead — the agent will restore from it on "
            "first cycle."
        ),
        ui.error(error) if error else "",
        ui.chunk_form(
            ui.chunk_file_input(
                "Migrate from existing agent backup (optional)",
                "backup",
                accept=".zip",
                help="An agent_full_backup_*.zip produced by the "
                "full-backup-and-migrate skill on another container. When provided, "
                "the agent restores from it instead of bootstrapping toward a new goal.",
            ),
            ui.text_area(
                "Your first goal (optional if uploading a backup)",
                "first_goal",
                value=goal,
                placeholder="e.g. Monitor my stock portfolio, Help me learn Python, Build a web scraper…",
                height=150,
            ),
            ui.selectbox(
                "Your working timezone",
                "tz",
                tz_list,
                value=tz if tz in tz_list else "UTC",
                help="The agent will use this to show dates/times in your local timezone.",
            ),
            ui.submit("Start Agent", kind="primary"),
            hx_post="first-run/start",
            hx_target="#first-run",
            hx_swap="outerHTML",
            cls="ui-form",
        ),
        id="first-run",
    )


def render(req, sess):
    if not portal_config.login_enabled():
        return ui.section("Welcome — First Run Setup", _login_form())
    goals = load_goals() or []
    st_ = ui.state(sess)
    if st_.get("bootstrap_triggered") or goals:
        body = _bootstrapping(_goal_text(goals) or st_.get("first_goal", ""))
    else:
        body = _form()
    return ui.section("Welcome — First Run Setup", body)


def register(rt):
    @rt("/first-run/login", methods=["post"])
    def post_login(username: str = "", password: str = "", confirm: str = ""):
        from starlette.responses import Response

        # The reload makes the browser ask for the login.
        reload = Response("", headers={"HX-Refresh": "true"})
        if portal_config.login_enabled():
            return reload
        username = username.strip()
        problem = _login_problem(username, password, confirm)
        problem = problem or portal_config.create_login(username, password)
        return _login_form(problem, username) if problem else reload

    @rt("/first-run/start", methods=["post"])
    def post_start(req, sess, first_goal: str = "", tz: str = "", backup: str = ""):
        tz = tz or "UTC"
        goal = (first_goal or "").strip()
        try:
            uploads = parse_manifest(backup)
        except UploadError as exc:
            return _form(str(exc), goal, tz)
        if not uploads and not goal:
            return _form(
                "Please enter a goal, or upload a backup zip to migrate from "
                "another container.",
                tz=tz,
            )
        backup_path = None
        if uploads:
            try:
                backup_path = save_backup(uploads[0])
            except (UploadError, OSError) as exc:
                discard_uploads(uploads)
                return _form(str(exc), goal, tz)
            # With both, the agent restores first and then acts on the goal.
            goal = (
                goal or f"Migrate agent state from uploaded backup: {backup_path.name}"
            )
        write_first_goal(goal, datetime.now(timezone.utc).isoformat())
        save_portal_config("timezone", tz)
        if backup_path:
            save_portal_config("bootstrap_backup_path", str(backup_path))
        result = trigger_bootstrap_heartbeat()
        if not result.get("ok"):
            return _form(f"Failed to start agent: {result.get('error')}", goal, tz)
        st_ = ui.state(sess)
        st_["bootstrap_triggered"] = True
        st_["first_goal"] = goal
        return _bootstrapping(goal)

    @rt("/first-run/poll")
    def get_poll():
        from starlette.responses import Response

        state = load_state() or {}
        if (state.get("cycle_number", 0) or 0) > 0:
            return Response("", headers={"HX-Refresh": "true"})
        return Response("")
