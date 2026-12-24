"""First-run migration — store an uploaded full backup for the bootstrap cycle."""

import fnmatch
import zipfile
from pathlib import Path

from app.data.portal_config import load_portal_config
from app.data.uploads import UploadError, claim_upload, staged_file
from app.shared import AGENT_DIR

BACKUP_DIR = Path(f"{AGENT_DIR}/backup")
BACKUP_NAME_PATTERN = "agent_full_backup_*.zip"


def migration_backup_path() -> str:
    """Backup the bootstrap cycle was asked to restore from, or ""."""
    return str(load_portal_config().get("bootstrap_backup_path") or "")


def save_backup(item: dict) -> Path:
    """Validate a staged backup zip and move it into /agent/backup.

    Raises UploadError with a user-facing message when it is refused.
    """
    name = Path(item["name"]).name
    if not fnmatch.fnmatch(name, BACKUP_NAME_PATTERN):
        raise UploadError(
            f"Backup file must match `{BACKUP_NAME_PATTERN}` (got `{name}`)."
        )
    dest = BACKUP_DIR / name
    if dest.exists():
        raise UploadError(
            f"`{dest}` already exists on this container. Remove or rename it "
            "before uploading a backup with the same name."
        )
    if not zipfile.is_zipfile(staged_file(item)):
        raise UploadError(
            "Failed to save backup: uploaded file is not a valid zip archive"
        )
    claim_upload(item, dest)
    return dest
