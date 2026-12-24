"""Tab: Email — IMAP integration via KeePass credentials.

Flow: check KeePass for the "Email IMAP" entry (cached 60 s) → no entry: setup
form; entry present: verify IMAP auth (cached 600 s), connection status +
Remove Credentials, and when authenticated an Inbox (Status filter, Gmail
"Hide archived", Refresh, the last 100 messages newest first with a page size
picker and ◀ ▶ paging, a Read button per row, and a detail viewer with Close;
message bodies are cached per mailbox + uid).

All keepass.py / email_imap.py calls go through ``app.data.email_data``. The
per-browser caches live in ``ui.state(sess)``; only the entry's username/url
are kept — the password printed by ``keepass.py get`` is dropped.

The body loads as a fragment after page paint (IMAP verification can be slow).

Routes (slug "email"):
    GET  /email/main           → setup form, or auth status + inbox
    POST /email/save-cred      → keepass.py store
    POST /email/remove-cred    → keepass.py delete (hx-confirm)
    POST /email/inbox          → inbox region (status / archived / page size / refresh)
    POST /email/page           → inbox region on another page
    POST /email/read           → message detail for a listed email (uid)
    POST /email/close          → close the message detail
"""

from __future__ import annotations

import json
import time

from fasthtml.common import Div, Form, Hidden, Span, Strong, Style

from app import ui
from app.data import email_data as em
from app.data.email_data import DEFAULT_IMAP_HOST, KEEPASS_ENTRY_TITLE

_FILTER_MAP = {"Unread": "unseen", "Read": "seen", "All": "all"}
_FETCH_MAX = 100
_PAGE_SIZES = [10, 20, 50, 100]
_PAGE_SIZE_DEFAULT = 20

_CSS = Style("""
#email-root .em-conn { display:flex; flex-wrap:wrap; align-items:center; gap:.6rem; }
#email-root .em-conn .grow { flex:1; }
#email-root .em-conn .acct { font-weight:600; }
#email-root .em-setup { max-width:520px; }
#email-root .em-bar { display:flex; flex-wrap:wrap; align-items:flex-end; gap:.75rem; margin:.25rem 0 .75rem; }
#email-root .em-bar .ui-field { margin:0; min-width:140px; }
#email-root .em-nav { display:flex; align-items:center; gap:.5rem; margin-left:auto; }
#email-root .em-row { display:grid; grid-template-columns:minmax(0,4fr) minmax(0,3fr) minmax(0,2fr) auto; gap:.75rem;
  align-items:center; padding:.35rem 0; border-bottom:1px solid var(--border); }
#email-root .em-row.head { font-weight:600; }
#email-root .em-row > div { overflow-wrap:anywhere; }
#email-root .em-row .ui-btn, #email-root .em-row .em-act { min-width:4.5rem; }
#email-root .em-detail pre.ui-code { max-height:520px; overflow:auto; }
""")


def _pop_prefix(ss: dict, *prefixes):
    for k in list(ss.keys()):
        if k.startswith(prefixes):
            ss.pop(k, None)


def _clear_cred_caches(ss: dict):
    for k in ("imap_auth", "imap_auth_ts", "imap_cred_data", "imap_cred_check_ts"):
        ss.pop(k, None)


def _cred_data(ss: dict):
    if time.time() - ss.get("imap_cred_check_ts", 0) > 60 or "imap_cred_data" not in ss:
        ss["imap_cred_data"] = em.get_credential_info()
        ss["imap_cred_check_ts"] = time.time()
    return ss.get("imap_cred_data")


def _clear_selection(ss: dict):
    ss.pop("imap_selected", None)


def _is_gmail(ss: dict) -> bool:
    cred = ss.get("imap_cred_data") or {}
    return "gmail" in (cred.get("url", "") or "").lower()


def _mailbox(ss: dict) -> str:
    hide_archived = ss.get("imap_gmail_hide_archived", True) if _is_gmail(ss) else True
    return "INBOX" if hide_archived else "[Gmail]/All Mail"


# ── Setup form ────────────────────────────────────────────────────────────
def _setup_form(notice=None):
    return ui.card(
        notice if notice is not None else "",
        Form(
            ui.text_input("IMAP server", "server", placeholder=DEFAULT_IMAP_HOST),
            ui.text_input("Email address", "email", placeholder="you@example.com"),
            ui.text_input("Password", "password", type="password", autocomplete="off"),
            ui.submit("Save Credentials", kind="primary"),
            hx_post="email/save-cred",
            hx_target="#email-main",
            hx_swap="innerHTML",
            hx_disabled_elt="find button",
            cls="ui-form",
        ),
        subtitle=(
            "Enter your email credentials to enable IMAP access. "
            "For Gmail, use an App Password (https://myaccount.google.com/apppasswords)."
        ),
        title="Connect a mailbox",
        cls="em-setup",
    )


# ── Main (auth + inbox) ───────────────────────────────────────────────────
def _main(sess, notice=None):
    ss = ui.state(sess)
    cred = _cred_data(ss)
    if cred is None:
        return _setup_form(notice)

    user_email = cred.get("username", "")
    now = time.time()
    if now - ss.get("imap_auth_ts", 0) > 600:
        ss["imap_auth"] = em.verify_auth()
        ss["imap_auth_ts"] = now

    auth_info = ss.get("imap_auth")
    token_valid = False
    if isinstance(auth_info, dict) and auth_info.get("status") == "ok":
        token_valid = True
        status = ui.success(f"Connected — {ui.esc(auth_info.get('email', user_email))}")
    elif isinstance(auth_info, dict) and auth_info.get("error"):
        status = ui.warning(f"Authentication failed: {ui.esc(auth_info['error'])}")
    else:
        status = ui.info("Credentials present. Could not verify connection.")

    out = [notice] if notice is not None else []
    out.append(
        ui.card(
            status,
            Div(
                ui.pill(cred.get("url", "") or "—", "neutral", title="IMAP server"),
                Span(user_email or "—", cls="acct"),
                Span(cls="grow"),
                ui.btn(
                    "Remove Credentials",
                    kind="danger",
                    cls="sm",
                    hx_post="email/remove-cred",
                    hx_target="#email-main",
                    hx_swap="innerHTML",
                    hx_confirm=f"Remove the '{KEEPASS_ENTRY_TITLE}' credentials from KeePass?",
                ),
                cls="em-conn",
            ),
        )
    )
    if token_valid:
        out.append(ui.section("Inbox", Div(_inbox_safe(sess), id="email-inbox")))
    return Div(*out)


# ── Inbox ─────────────────────────────────────────────────────────────────
def _fetch(ss: dict, mailbox: str, imap_filter: str) -> dict:
    cache_key = f"imap_gmail_cache_{mailbox}_{imap_filter}"
    ts_key = f"{cache_key}_ts"
    now = time.time()
    if now - ss.get(ts_key, 0) > 60:
        ss[cache_key] = em.fetch_messages(mailbox, imap_filter, _FETCH_MAX)
        ss[ts_key] = now
    return ss.get(cache_key, {}) or {}


def _inbox(sess):
    ss = ui.state(sess)
    is_gmail = _is_gmail(ss)
    status = ss.get("imap_gmail_status", "Unread")
    hide_archived = ss.get("imap_gmail_hide_archived", True) if is_gmail else True
    mailbox = _mailbox(ss)
    imap_filter = _FILTER_MAP.get(status, "unseen")

    trig = dict(
        hx_post="email/inbox",
        hx_trigger="change",
        hx_target="#email-inbox",
        hx_include="#email-ctl",
    )
    controls = Form(
        Hidden(name="ctl", value="1"),
        ui.selectbox("Status", "status", list(_FILTER_MAP), value=status, **trig),
        (
            ui.checkbox("Hide archived", "hide_archived", checked=hide_archived, **trig)
            if is_gmail
            else ""
        ),
        ui.selectbox(
            "Per page",
            "page_size",
            _PAGE_SIZES,
            value=ss.get("imap_page_size", _PAGE_SIZE_DEFAULT),
            **trig,
        ),
        ui.btn(
            "Refresh",
            hx_post="email/inbox",
            hx_target="#email-inbox",
            hx_include="#email-ctl",
            hx_vals='{"refresh": "1"}',
            hx_disabled_elt="this",
        ),
        id="email-ctl",
        cls="em-bar",
        onsubmit="return false",
    )

    data = _fetch(ss, mailbox, imap_filter)
    out = [controls]
    if "error" in data:
        out.append(ui.error(f"Email fetch failed: {ui.esc(data['error'])}"))
        return Div(*out)
    messages = data.get("messages", []) or []
    if not messages:
        out.append(ui.caption("No emails found."))
        return Div(*out)

    # Messages without a uid cannot be opened, so they are not listed.
    rows = [m for m in em.sort_messages(messages) if m.get("uid")]
    if not rows:
        out.append(ui.caption("No emails found."))
        return Div(*out)
    ss["imap_listed"] = {"mailbox": mailbox, "uids": [str(m["uid"]) for m in rows]}

    total = len(rows)
    page_size = ss.get("imap_page_size", _PAGE_SIZE_DEFAULT)
    pages = max(1, (total + page_size - 1) // page_size)
    page = ss.get("imap_page", 1)
    if not 1 <= page <= pages:  # e.g. after a filter change
        page = ss["imap_page"] = 1
    start = (page - 1) * page_size
    end = min(start + page_size, total)

    out.append(_pager(page, pages))
    # The full list was too large to load; say so rather than hide it.
    limited = f" (newest {data['limited']} only)" if data.get("limited") else ""
    out.append(ui.caption(f"Showing {start + 1}–{end} of {total} emails{limited}"))
    out.append(
        Div(
            Div("Subject"),
            Div("From"),
            Div("Date"),
            Div(cls="em-act"),
            cls="em-row head",
        )
    )
    out.extend(_row(m) for m in rows[start:end])
    out.append(
        Div(
            ui.guard("Email", "Message", _detail, ss),
            id="email-detail",
            cls="em-detail",
        )
    )
    return Div(*out)


def _inbox_safe(sess):
    return ui.guard("Email", "Inbox", _inbox, sess)


def _pager(page: int, pages: int):
    def nav(label, title, to, disabled):
        return ui.btn(
            label,
            cls="sm",
            title=title,
            aria_label=title,
            disabled=disabled,
            hx_post="email/page",
            hx_target="#email-inbox",
            hx_vals=json.dumps({"page": to}),
        )

    return Div(
        nav("◀", "Previous page", page - 1, page <= 1),
        ui.caption(f"Page {page} / {pages}"),
        nav("▶", "Next page", page + 1, page >= pages),
        cls="em-nav",
    )


def _clip(value, n: int) -> str:
    value = str(value or "")
    return value[:n] + ("…" if len(value) > n else "")


def _row(m: dict):
    return Div(
        Div(_clip(m.get("subject", "(no subject)"), 70)),
        Div(_clip(m.get("from", "unknown"), 60), cls="ui-caption"),
        Div(str(m.get("date") or "")[:16], cls="ui-caption"),
        ui.btn(
            "Read",
            cls="sm",
            hx_post="email/read",
            hx_target="#email-detail",
            hx_swap="innerHTML show:top",
            hx_vals=json.dumps({"uid": str(m["uid"])}),
            hx_disabled_elt="this",
        ),
        cls="em-row",
    )


def _detail(ss: dict):
    """The selected email, or "" when none is open."""
    sel = ss.get("imap_selected")
    if not sel:
        return ""
    mailbox, uid = sel
    # UIDs are only unique inside one mailbox.
    rkey = f"imap_read_cache_{mailbox}_{uid}"
    if rkey not in ss:
        ss[rkey] = em.read_message(mailbox, uid)
    email = ss.get(rkey, {}) or {}
    close = ui.btn(
        "✕ Close", cls="sm", hx_post="email/close", hx_target="#email-detail"
    )
    if "error" in email:
        return Div(
            ui.divider(),
            close,
            ui.error(f"Could not load email: {ui.esc(email['error'])}"),
        )
    return Div(
        ui.divider(),
        close,
        Div(Strong("Subject: "), str(email.get("subject", ""))),
        Div(Strong("From: "), str(email.get("from", ""))),
        Div(Strong("Date: "), str(email.get("date", ""))),
        ui.code(email.get("body_text", "") or "(no content)", wrap=True),
    )


# ── Render ────────────────────────────────────────────────────────────────
def render(req, sess):
    return Div(
        _CSS,
        ui.section(
            "Email (IMAP)",
            ui.fragment(
                "email/main",
                content=ui.caption("Verifying IMAP connection..."),
                id="email-main",
            ),
        ),
        id="email-root",
    )


def register(rt):
    @rt("/email/main")
    def email_main(req, sess):
        return ui.guard("Email", "Mailbox", _main, sess)

    @rt("/email/save-cred", methods=["post"])
    def email_save_cred(
        req, sess, server: str = "", email: str = "", password: str = ""
    ):
        if not email or not password or not server:
            return _setup_form(
                ui.error("IMAP server, email, and password are all required.")
            )
        ok, err = em.store_credential(server, email, password)
        if not ok:
            return _setup_form(ui.error(f"Failed to save: {ui.esc(err)}"))
        _clear_cred_caches(ui.state(sess))
        ui.toast(sess, "Credentials saved to KeePass.", "success")
        return _main(sess)

    @rt("/email/remove-cred", methods=["post"])
    def email_remove_cred(req, sess):
        ok, err = em.delete_credential()
        ss = ui.state(sess)
        if not ok:
            return _main(sess, ui.error(f"Failed to remove: {ui.esc(err)}"))
        _clear_cred_caches(ss)
        _pop_prefix(ss, "imap_gmail_cache", "imap_read_cache_", "imap_listed")
        _clear_selection(ss)
        ui.toast(sess, "Credentials removed.", "success")
        return _main(sess)

    @rt("/email/inbox", methods=["post"])
    def email_inbox(
        req,
        sess,
        ctl: str = "",
        status: str = "",
        hide_archived: str = "",
        page_size: str = "",
        refresh: str = "",
    ):
        ss = ui.state(sess)
        if ctl:
            if status in _FILTER_MAP:
                ss["imap_gmail_status"] = status
            if _is_gmail(ss):  # the checkbox only exists for Gmail
                ss["imap_gmail_hide_archived"] = ui.form_bool(hide_archived)
            if page_size.isdigit() and int(page_size) in _PAGE_SIZES:
                ss["imap_page_size"] = int(page_size)
        if refresh:
            _pop_prefix(ss, "imap_gmail_cache", "imap_read_cache_")
        return _inbox_safe(sess)

    @rt("/email/page", methods=["post"])
    def email_page(req, sess, page: int = 1):
        ss = ui.state(sess)
        ss["imap_page"] = page
        _clear_selection(ss)
        return _inbox_safe(sess)

    @rt("/email/read", methods=["post"])
    def email_read(req, sess, uid: str = ""):
        ss = ui.state(sess)
        listed = ss.get("imap_listed") or {}
        # Only uids this browser was shown; nothing else reaches email_imap.py.
        if uid not in (listed.get("uids") or []):
            return ui.warning("Email not found — refresh the inbox.")
        ss["imap_selected"] = (listed["mailbox"], uid)
        return ui.guard("Email", "Message", _detail, ss)

    @rt("/email/close", methods=["post"])
    def email_close(req, sess):
        _clear_selection(ui.state(sess))
        return ""
