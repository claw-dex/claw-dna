"""Data helpers for the System tab — memory-file health, cycle-log reads, error log."""

from __future__ import annotations

import os

from app.data._cache import _cache, _cache_clear_all
from app.data.metrics import load_memory_file_health
from app.shared import ERROR_LOG_PATH, _write_json_atomic

MEMORY_FILE_LABELS = {
    "state.json": ("Agent State", "Core agent status, cycle number, last heartbeat"),
    "goal.json": ("Goals", "Pending / completed goals from user"),
    "journal.json": ("Journal (active)", "Recent cycle journal entries"),
    "journal_archive.json": ("Journal (archive)", "Archived older journal entries"),
    "cycles.json": ("Cycles", "Complete cycle history with durations"),
    "outbox.json": ("Outbox", "Pending messages for the user"),
    "server_errors.json": ("Tab Errors", "Portal tab crash errors"),
    "bootstrap.json": ("Bootstrap Config", "First-cycle initialization data (stable)"),
    "link_cache.json": ("Link Cache", "URL health check cache (link-checker.py)"),
}

CYCLE_LOG_CAP = 20000  # bytes shown / downloaded per cycle log


def _format_age(age_hours) -> str:
    """Human-readable time since a memory file was last written."""
    age_hours = age_hours or 0
    if age_hours < 1:
        return f"{int(age_hours * 60)}m ago"
    if age_hours < 24:
        return f"{age_hours:.1f}h ago"
    return f"{age_hours / 24:.1f}d ago"


def memory_files_health() -> dict:
    """``load_memory_file_health()`` plus display labels, ages and entry counts.

    Sizes, ages and ok/warn/crit grades are computed by scripts/metrics_db.py at
    collection time, so nothing here walks or parses the memory directory.
    """
    data = load_memory_file_health()
    rows = []
    for r in data["rows"]:
        fname = r["fname"]
        label, desc = MEMORY_FILE_LABELS.get(fname, (fname.replace(".json", ""), ""))
        count, kind = r.get("entry_count"), r.get("entry_kind")
        rows.append(
            {
                **r,
                "label": label,
                "desc": desc,
                "age_str": _format_age(r.get("age_hours")),
                "entries": (
                    f"{count} {kind or 'entries'}" if count is not None else kind or "?"
                ),
            }
        )
    return {**data, "rows": rows}


@_cache(ttl=30)
def read_cycle_log_head(path: str, cap: int = CYCLE_LOG_CAP) -> str:
    """First ``cap`` chars of a cycle log, with a truncation note if larger."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(cap)
        if os.path.getsize(path) > cap:
            content += f"\n\n... (truncated — file exceeds {cap // 1000}KB)"
        return content
    except OSError as e:
        return f"(Could not read log: {e})"


def clear_tab_errors() -> None:
    """Empty memory/server_errors.json."""
    _write_json_atomic(ERROR_LOG_PATH, [])
    _cache_clear_all()
