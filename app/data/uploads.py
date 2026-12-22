"""Chunked browser uploads — staging area shared by every upload form.

Hosting proxies in front of the portal reject large request bodies, so the
browser sends each file in small chunks (``static/app.js``) to
``POST /upload/chunk``. Chunks are appended to a staging file; the form that
owns the upload is submitted afterwards with a JSON manifest
(``[{"id", "name", "size"}]``) and its handler moves the finished file into
place with ``claim_upload``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

from app.shared import AGENT_DIR

# Outside web/ and workspace/, git-ignored, and not part of full_backup.sh.
STAGING_DIR = Path(f"{AGENT_DIR}/.cache/uploads")
CHUNK_BYTES = 16 * 1024 * 1024
MAX_CHUNK_BYTES = 2 * CHUNK_BYTES
MAX_UPLOAD_BYTES = 4096 * 1024 * 1024
STALE_SECONDS = 24 * 3600

_ID_RE = re.compile(r"[0-9a-f]{32}")


class UploadError(ValueError):
    """A chunk or manifest the server refuses; the message is safe to show."""


def _staged_path(upload_id: str) -> Path:
    if not _ID_RE.fullmatch(upload_id or ""):
        raise UploadError("Invalid upload id.")
    return STAGING_DIR / f"{upload_id}.part"


def _remove_stale() -> None:
    cutoff = time.time() - STALE_SECONDS
    for p in STAGING_DIR.glob("*.part"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def append_chunk(upload_id: str, offset: int, data: bytes) -> int:
    """Write one chunk at ``offset`` and return the staged size.

    Chunks arrive in order. A retried chunk (offset below the current size)
    overwrites what the failed attempt left behind; a gap is refused.
    """
    path = _staged_path(upload_id)
    if len(data) > MAX_CHUNK_BYTES:
        raise UploadError("Chunk too large.")
    if offset < 0 or offset + len(data) > MAX_UPLOAD_BYTES:
        raise UploadError(f"File exceeds {MAX_UPLOAD_BYTES // 1024**2} MB.")
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    if offset == 0:
        _remove_stale()
    size = path.stat().st_size if path.exists() else 0
    if offset > size:
        raise UploadError("Missing chunk — please upload the file again.")
    with open(path, "r+b" if path.exists() else "wb") as f:
        f.truncate(offset)
        f.seek(offset)
        f.write(data)
    return offset + len(data)


def parse_manifest(raw: str) -> list[dict]:
    """Decode a form's upload manifest into ``[{"id", "name", "size"}]``."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
        return [
            {"id": str(i["id"]), "name": str(i["name"]), "size": int(i["size"])}
            for i in items
        ]
    except (ValueError, TypeError, KeyError) as exc:
        raise UploadError("Invalid upload data.") from exc


def staged_file(item: dict) -> Path:
    """Path of a completely received upload; raises UploadError if incomplete."""
    path = _staged_path(item["id"])
    if not path.is_file() or path.stat().st_size != item["size"]:
        raise UploadError("Upload is incomplete — please try again.")
    return path


def claim_upload(item: dict, dest: Path) -> None:
    """Move a completed upload to ``dest``, replacing any existing file."""
    src = staged_file(item)
    os.makedirs(dest.parent, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        shutil.move(str(src), str(tmp))
        os.replace(tmp, dest)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def discard_uploads(items: list[dict]) -> None:
    """Drop staged files that were not claimed."""
    for item in items:
        try:
            _staged_path(item["id"]).unlink(missing_ok=True)
        except (UploadError, OSError):
            pass
