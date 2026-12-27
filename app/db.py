"""SQLite database connection, schema initialization, and default seeds."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import settings


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS events (
    event_code TEXT PRIMARY KEY,
    event_date TEXT,
    event_time TEXT,
    duration_min REAL,
    session_type TEXT,
    meeting_title TEXT,
    curated_title TEXT,
    ai_title TEXT,
    summary TEXT,
    description TEXT,
    notes TEXT,
    curator_notes TEXT DEFAULT '',
    access_level TEXT,
    ravi_ji_session TEXT,
    pipeline_status TEXT,
    video_drive_id TEXT,
    video_name TEXT,
    video_mime TEXT,
    video_size INTEGER DEFAULT 0,
    audio_drive_id TEXT,
    audio_name TEXT,
    audio_mime TEXT,
    audio_size INTEGER DEFAULT 0,
    transcript_drive_id TEXT,
    transcript_name TEXT,
    transcript_modified_time TEXT,
    transcript_model TEXT,
    has_timestamps INTEGER DEFAULT 0,
    word_count INTEGER DEFAULT 0,
    is_hidden INTEGER DEFAULT 0,
    chapters_json TEXT DEFAULT '[]',
    last_synced_at TEXT,
    last_classified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code TEXT NOT NULL REFERENCES events(event_code) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    start_sec INTEGER NOT NULL DEFAULT 0,
    end_sec INTEGER,
    timestamp_label TEXT NOT NULL DEFAULT '00:00:00',
    raw_text TEXT NOT NULL,
    clean_text TEXT NOT NULL,
    UNIQUE(event_code, seq)
);

CREATE INDEX IF NOT EXISTS idx_segments_event ON segments(event_code, seq);
CREATE INDEX IF NOT EXISTS idx_events_date ON events(event_date DESC);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(session_type);

CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,
    google_sub TEXT,
    name TEXT DEFAULT '',
    picture TEXT DEFAULT '',
    role TEXT NOT NULL DEFAULT 'none' CHECK(role IN ('admin', 'curator', 'reader', 'none')),
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS taxonomy_tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'topic',
    description TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
    created_by TEXT DEFAULT 'system',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_terms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical TEXT NOT NULL UNIQUE,
    variants_json TEXT NOT NULL DEFAULT '[]',
    language_hint TEXT DEFAULT 'sanskrit',
    notes TEXT DEFAULT '',
    updated_by TEXT DEFAULT 'system',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_code TEXT NOT NULL REFERENCES events(event_code) ON DELETE CASCADE,
    tag_slug TEXT NOT NULL,
    tag_label TEXT NOT NULL,
    timestamp_sec INTEGER,
    source TEXT NOT NULL DEFAULT 'human' CHECK(source IN ('human', 'llm', 'spreadsheet')),
    status TEXT NOT NULL DEFAULT 'approved' CHECK(status IN ('approved', 'pending')),
    is_pinned INTEGER NOT NULL DEFAULT 0,
    confidence REAL,
    note TEXT DEFAULT '',
    created_by TEXT DEFAULT 'system',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_tags_event ON event_tags(event_code);
CREATE INDEX IF NOT EXISTS idx_event_tags_slug ON event_tags(tag_slug);

CREATE TABLE IF NOT EXISTS keyword_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT NOT NULL,
    notes TEXT DEFAULT '',
    event_code TEXT,
    requested_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'promoted', 'dismissed')),
    promoted_tag_slug TEXT,
    reviewed_by TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);

CREATE TABLE IF NOT EXISTS sync_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    triggered_by TEXT NOT NULL,
    status TEXT NOT NULL,
    events_total INTEGER DEFAULT 0,
    transcripts_updated INTEGER DEFAULT 0,
    segments_indexed INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS classification_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    triggered_by TEXT NOT NULL,
    scope TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    events_total INTEGER DEFAULT 0,
    events_processed INTEGER DEFAULT 0,
    events_failed INTEGER DEFAULT 0,
    current_event TEXT DEFAULT '',
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    error TEXT DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS embeddings (
    item_key TEXT PRIMARY KEY,
    item_type TEXT NOT NULL CHECK(item_type IN ('segment', 'event')),
    event_code TEXT NOT NULL REFERENCES events(event_code) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    vector_blob BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_embeddings_model ON embeddings(model, item_type);
CREATE INDEX IF NOT EXISTS idx_embeddings_event ON embeddings(event_code);

CREATE TABLE IF NOT EXISTS qa_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_email TEXT NOT NULL,
    question TEXT NOT NULL,
    model TEXT NOT NULL,
    retrieval_engine TEXT NOT NULL,
    sources_count INTEGER DEFAULT 0,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_qa_logs_user_date ON qa_logs(user_email, created_at);
"""

SEED_TAXONOMY = [
    ("sharanagati", "Surrender (Sharanagati)", "topic", "Unconditional surrender, letting go, Nirupadhika Sharanagati"),
    ("maunam", "Silence (Maunam)", "practice", "Inner silence, stillness, Brahma Muhurta, Maha Maunam"),
    ("guru-vachaka-kovai", "Guru Vachaka Kovai (GVK)", "scripture", "Sri Ramana Maharshi's Garland of Guru's Sayings and verse discussions"),
    ("self-inquiry", "Self-Inquiry (Atma Vichara)", "practice", "Who am I, observing the observer, turning awareness inward"),
    ("shanti", "Peace & Stillness (Shanti)", "topic", "Shantam, Prashantam, Vishrantham, equanimity"),
    ("mind-and-thoughts", "Mind & Thoughts", "topic", "Thought patterns, ego, restlessness, witness awareness"),
    ("guru-and-grace", "Guru & Grace", "topic", "Role of the Guru, grace, discipleship"),
    ("non-duality", "Non-Duality (Advaita)", "topic", "Jeeva-Brahman unity, truth beyond attainment, pure awareness"),
    ("devotion-bhajan", "Devotion & Bhajan", "practice", "Bhakti, chanting, devotional songs and poems"),
    ("stories-parables", "Stories & Parables", "story", "Traditional stories such as Queen Madalasa, Buddha/Ananda, parables"),
]

SEED_GLOSSARY = [
    ("sharanagati", ["saranagati", "surrender", "nirupadhika sharanagati"], "sanskrit", "Unconditional surrender"),
    ("guru vachaka kovai", ["gvk", "ramana maharshi", "ramana vaharshi", "garland of guru's sayings"], "tamil/sanskrit", "Includes common Whisper spelling 'Vaharshi'"),
    ("shanti", ["shantam", "santi", "peace"], "sanskrit", "Peace / stillness"),
    ("prashantam", ["prasantham"], "sanskrit", "Deep settled stillness"),
    ("vishrantham", ["vishwantam", "vishwanti"], "sanskrit", "Ultimate resting stillness (includes Whisper variants)"),
    ("maunam", ["mauna", "silence", "maha maunam", "brahma muhurta", "brahmamuhurtam"], "sanskrit", "Silence and Brahma Muhurta practice"),
    ("jnana", ["gyana", "gnana", "jnyana", "self-knowledge"], "sanskrit", "Direct knowledge / wisdom"),
    ("sadhana", ["spiritual practice", "practice"], "sanskrit", "Spiritual discipline or practice"),
    ("atman", ["atma", "brahman", "jeeva brahman", "brahmaikyam", "true self"], "sanskrit", "The Self / ultimate reality"),
    ("guru", ["sadhguru", "satguru", "master"], "sanskrit", "Spiritual teacher"),
    ("aum", ["om", "pranava"], "sanskrit", "Sacred syllable"),
    ("shambho", ["shambo", "sambho", "shiva"], "sanskrit", "Invocation"),
]


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or settings.db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def db_session(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    from app.migrations import run_migrations

    now = utc_now()
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        run_migrations(conn)

        # Mark any orphaned 'running' jobs from a prior container restart as interrupted
        conn.execute(
            """
            UPDATE classification_jobs
            SET status = 'interrupted', current_event = '', finished_at = COALESCE(finished_at, ?)
            WHERE status = 'running'
            """,
            (now,),
        )
        conn.execute(
            """
            UPDATE sync_jobs
            SET status = 'interrupted', finished_at = COALESCE(finished_at, ?)
            WHERE status = 'running'
            """,
            (now,),
        )

        # Seed bootstrap admins
        for email in settings.bootstrap_admin_emails:
            conn.execute(
                """
                INSERT INTO users (email, role, created_at)
                VALUES (?, 'admin', ?)
                ON CONFLICT(email) DO UPDATE SET role = 'admin'
                """,
                (email, now),
            )

        # Seed starter taxonomy only if empty
        count = conn.execute("SELECT COUNT(*) FROM taxonomy_tags").fetchone()[0]
        if count == 0:
            for slug, label, category, desc in SEED_TAXONOMY:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO taxonomy_tags (slug, label, category, description, status, created_by, created_at)
                    VALUES (?, ?, ?, ?, 'active', 'system', ?)
                    """,
                    (slug, label, category, desc, now),
                )

        # Seed starter multilingual glossary only if empty
        gcount = conn.execute("SELECT COUNT(*) FROM glossary_terms").fetchone()[0]
        if gcount == 0:
            for canonical, variants, lang, notes in SEED_GLOSSARY:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO glossary_terms (canonical, variants_json, language_hint, notes, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, 'system', ?)
                    """,
                    (canonical, json.dumps(variants, ensure_ascii=False), lang, notes, now),
                )
