"""Tab: Workspace — file upload + iframe to the Caddy file browser.

Files are sent in 16MB chunks (``ui.chunk_form``) so uploads of any size get
past the hosting proxy's request-body limit. Path confinement and file writes
live in ``app.data.workspace_data``.

Routes:
    POST /workspace/upload  → move the uploaded files into place, return result alerts
    GET  /workspace/browser → file-browser iframe (Refresh button)
"""

from __future__ import annotations

import time

from fasthtml.common import Div, Iframe, Style

from app import ui
from app.data.uploads import UploadError, discard_uploads, parse_manifest
from app.data.workspace_data import safe_subdir, save_upload

# Caddy's file browser lives outside the /app/ mount, so this URL is absolute
# on purpose (a relative URL would resolve under /app/).
FILE_BROWSER_URL = "/_/agent/workspace/"

_CSS = Style(
    "#workspace-root .ws-iframe { width:100%; height:1000px; border:1px solid var(--border);"
    " border-radius:var(--radius); background:var(--surface); }"
)


def _upload_expander():
    return ui.expander(
        "⬆ Upload files",
        ui.chunk_form(
            ui.text_input(
                "Subdirectory (optional)",
                "subdir",
                value="upload/",
                placeholder="e.g. data/input",
                help="Leave empty to upload to the workspace root.",
            ),
            ui.chunk_file_input(
                "Choose files",
                "files",
                multiple=True,
                help="Files are streamed in 16MB chunks, so large files are fine.",
            ),
            ui.submit("Upload", kind="primary"),
            hx_post="workspace/upload",
            hx_target="#ws-upload-msg",
        ),
        Div(id="ws-upload-msg"),
        id="ws-upload-exp",
    )


def _browser():
    # A changing query string makes the browser reload the listing.
    return Iframe(
        src=f"{FILE_BROWSER_URL}?v={time.time_ns()}", cls="ws-iframe", scrolling="yes"
    )


def render(req, sess):
    return Div(
        _CSS,
        ui.subheader("Workspace"),
        ui.caption(
            "Browse and manage files in /agent/workspace/ via the Caddy file browser."
        ),
        _upload_expander(),
        ui.toolbar(
            ui.btn("↺ Refresh", hx_get="workspace/browser", hx_target="#ws-browser"),
            ui.link_button("Open in new tab", FILE_BROWSER_URL),
        ),
        Div(_browser(), id="ws-browser"),
        id="workspace-root",
    )


def register(rt):
    @rt("/workspace/browser")
    def get_browser():
        return _browser()

    @rt("/workspace/upload", methods=["post"])
    def post_upload(req, sess, subdir: str = "", files: str = ""):
        try:
            items = parse_manifest(files)
        except UploadError as exc:
            return ui.error(str(exc))
        if not items:
            return ui.warning("No files selected.")
        dest = safe_subdir(subdir.strip())
        if dest is None:
            discard_uploads(items)
            return ui.error("Invalid subdirectory path.")
        saved, out = [], []
        for item in items:
            try:
                rel = save_upload(dest, item)
            except (UploadError, OSError) as exc:
                out.append(ui.error(f"{item['name']}: {exc}"))
                continue
            if rel is None:
                out.append(
                    ui.warning(f"Skipping file with invalid name: {item['name']}")
                )
                continue
            saved.append(rel)
        discard_uploads(items)
        if saved:
            out.append(ui.success(f"Uploaded {len(saved)} file(s): {', '.join(saved)}"))
        return Div(*out)
