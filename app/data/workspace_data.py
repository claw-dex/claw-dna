"""Workspace uploads — path confinement and file writes for the Workspace tab."""

from pathlib import Path

from app.data.uploads import claim_upload
from app.shared import AGENT_DIR

WORKSPACE_ROOT = Path(f"{AGENT_DIR}/workspace")


def safe_subdir(subdir: str) -> Path | None:
    """Resolve subdir under WORKSPACE_ROOT. Return None if path traversal detected."""
    if not subdir:
        return WORKSPACE_ROOT
    target = (WORKSPACE_ROOT / subdir).resolve()
    if not target.is_relative_to(WORKSPACE_ROOT.resolve()):
        return None
    return target


def save_upload(dest: Path, item: dict) -> str | None:
    """Move one staged upload (see app/data/uploads.py) into ``dest``.

    ``dest`` is a safe_subdir result. Returns the path relative to the
    workspace root, or None when the file name is invalid.
    """
    safe_name = Path(item["name"]).name
    if not safe_name or safe_name in (".", ".."):
        return None
    filepath = Path(dest).resolve() / safe_name
    claim_upload(item, filepath)
    return str(filepath.relative_to(WORKSPACE_ROOT.resolve()))
