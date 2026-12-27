"""Formal versioned SQLite migrations tracked via PRAGMA user_version."""

from __future__ import annotations

import logging
import sqlite3
from typing import Callable

logger = logging.getLogger(__name__)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    return column in cols


def _m001_baseline(conn: sqlite3.Connection) -> None:
    """Baseline schema already ensured by SCHEMA_SQL."""
    return


def _m002_classification_progress_columns(conn: sqlite3.Connection) -> None:
    """Track total session count and active session(s) during LLM classification."""
    if not _has_column(conn, "classification_jobs", "events_total"):
        conn.execute("ALTER TABLE classification_jobs ADD COLUMN events_total INTEGER DEFAULT 0")
    if not _has_column(conn, "classification_jobs", "current_event"):
        conn.execute("ALTER TABLE classification_jobs ADD COLUMN current_event TEXT DEFAULT ''")


def _m003_events_curator_notes(conn: sqlite3.Connection) -> None:
    """Separate human curator-only notes from Google Sheet notes and LLM summaries."""
    if not _has_column(conn, "events", "curator_notes"):
        conn.execute("ALTER TABLE events ADD COLUMN curator_notes TEXT DEFAULT ''")


MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "baseline_schema", _m001_baseline),
    (2, "classification_progress_columns", _m002_classification_progress_columns),
    (3, "events_curator_notes", _m003_events_curator_notes),
]


def run_migrations(conn: sqlite3.Connection) -> int:
    """Apply all pending migrations in order inside the caller's transaction."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for version, name, fn in MIGRATIONS:
        if version > current:
            logger.info("Applying SQLite migration v%03d: %s", version, name)
            fn(conn)
            conn.execute(f"PRAGMA user_version = {version}")
            current = version
    return current
