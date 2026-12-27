# Pending Items & Improvements

*(No pending items — all items below have been completed.)*

---

## Completed

### 1. Separate Human/Curator Fields from LLM-Generated Fields *(Completed)*
- Added dedicated `curator_notes` column (`events.curator_notes`), never touched by Drive sync or LLM classification.
- Updated `app/search_service.py`, `app/templates/index.html`, and `app/templates/session.html` so `description` (Human/Sheet notes such as `"GVK- VERSE 8, 9, 10, 11"`), `summary` (labeled **AI Summary**), `curator_notes`, and `notes` (Sheet Notes) are all returned and displayed separately—nothing human-authored is ever hidden or overwritten by LLM runs.
- Updated **Curator Controls** to edit `curated_title` (with AI title shown as reference), `description`, `curator_notes`, and `is_hidden`.

### 2. Formal Versioned SQLite Migrations *(Completed)*
- Implemented a built-in `PRAGMA user_version` migration runner in `app/migrations.py` invoked automatically on startup by `app/db.py` (`v001` baseline, `v002` classification progress columns, `v003` `events.curator_notes`).
- Startup also automatically marks orphaned `'running'` jobs from prior container restarts as `'interrupted'`.
- Added `scripts/backup_db.py` for online WAL-safe SQLite backups.

### 3. Faster Parallel LLM Classification + Segment Re-Embedding Fix *(Completed)*
- Fixed `format_segment_passage()` in `app/embedding_service.py` to use stable `meeting_title` + `session_type` so LLM-generated `ai_title` no longer invalidates segment embedding hashes and triggers redundant re-embedding of all segments.
- Added 3-worker parallel classification (`CLASSIFY_CONCURRENCY=3`) with live per-session progress updates (`events_total`, `current_event`, `events_processed`) and automatic exponential backoff on transient `429`/`5xx` responses (while failing fast on daily/monthly hard caps).
- Raised Go proxy defaults in `litellm/config.yaml` (`tpm: 180000`, `daily_token_limit: 1500000`) to comfortably support 3 concurrent workers.
