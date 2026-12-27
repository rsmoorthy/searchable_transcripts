# Architecture & Design Decisions

## Locked Decisions

### 1. Google Drive Access — Google Drive API v3 (Service Account)
- Read-only access via a Google Cloud Service Account (`drive.readonly` scope, Viewer permission on root folder `00.Event Media`).
- See [google-drive-setup.md](google-drive-setup.md) for setup instructions.
- **Sync strategy:** Downloads only the `MaunaYogam -Events List` spreadsheet and `.docx` transcripts (~3.7 MB total for 87 sessions). Large audio (`.m4a`) and video (`.mp4`) files stay on Google Drive.
- **Media playback:** FastAPI proxies HTTP `Range` requests directly to Google Drive (`files.get?alt=media`) with an optional bounded local disk LRU cache + automatic cleanup, enabling instant browser seeking to any `[HH:MM:SS]` transcript timestamp.

### 2. Search & Web Stack — FastAPI + SQLite + Meilisearch
- **Backend & Web UI:** Python **FastAPI** serving both REST APIs and a responsive server-rendered/JS Web UI (no separate frontend build container required).
- **Primary Database:** **SQLite** (WAL mode, persisted on a Docker volume) as the source of truth for events, parsed transcript segments, users/roles, taxonomy, multilingual glossary, tags, user keyword requests, and LLM classification jobs.
- **Search Engine:** **Meilisearch** (lightweight Rust container, ~150–300 MB RAM) providing:
  - Built-in typo tolerance (e.g., `Ramana Maharshi` matches Whisper's `Ramana Vaharshi`; `Vishrantham` matches `Vishwantam`).
  - Automatic diacritic folding (`Śānti` ↔ `Shanti`).
  - Dynamic custom synonyms pushed live from the SQLite multilingual glossary.
  - Segment-level (~1 minute) and event-level faceted search (Date, Session Type, Series, Tags, Media availability) with highlighted timestamp snippets.

### 3. Multilingual Indexing & Human ↔ LLM Classification Loop
- **LLM Gateway:** Generic standalone **LiteLLM Proxy** (in `../litellm/`) exposing restricted models (starting with DeepSeek v4.1 Flash 1218 via CommandCode.ai / OpenCode.ai) with token/rate limits. The web app speaks standard OpenAI-compatible HTTP to LiteLLM.
- **Data Cleaning:** Whisper repetition hallucinations (`you you you`, repeated `Ah.`) are cleaned into `clean_text` for search and LLM prompts while preserving `raw_text` untouched.
- **Living Glossary:** Curators maintain canonical terms and Sanskrit/Hindi/Tamil/English variants + Whisper misspellings. Updating the glossary immediately updates Meilisearch synonyms and feeds future LLM prompts.
- **End-User Feedback & Re-classification:**
  - Readers can add community tags to sessions (or specific timestamps) and submit "Interested Keywords / Topics".
  - Curators review/approve tags, promote keyword requests into the official taxonomy, and run targeted or corpus-wide LLM re-classification.
  - **Human-pinned tags are never overwritten** by LLM re-runs.

### 4. End-User Auth & Role-Based Access Control (RBAC)
- **Authentication:** Google Sign-In (OAuth 2.0 / OIDC) only — no local passwords. See [google-auth-setup.md](google-auth-setup.md).
- **Roles:**
  | Role | Capabilities |
  | :--- | :--- |
  | **Unassigned (`none`)** | Sees **only** the "Restricted Access" screen. All data, search, and media endpoints return `403 Forbidden`. |
  | **`reader`** | Search & browse transcripts, stream video/audio with click-to-timestamp jump, add community tags, submit interested keywords/topics. |
  | **`curator`** | All `reader` capabilities + approve/edit/pin/delete tags, edit session titles/descriptions/visibility, manage Taxonomy & Glossary, promote keyword requests, trigger LLM classification. |
  | **`admin`** | All `curator` capabilities + manage user roles, trigger Google Drive sync, view sync & LLM job logs. |
- Initial admin email(s) are seeded via `BOOTSTRAP_ADMIN_EMAILS`.

---

## System Topology

```text
Browser (Google Sign-In + Search UI + Video/Audio Player)
   │
   ▼
FastAPI App Container (port 8000)
   ├── SQLite DB (/data/app.db)          ← Source of truth (events, segments, users, tags, glossary)
   ├── Media Cache (/data/media_cache)   ← Bounded LRU range/file cache (optional)
   ├── Meilisearch Container (port 7700) ← Typo-tolerant, diacritic-folded, synonym-aware search
   ├── LiteLLM Proxy Container (4000)    ← Generic LLM gateway (CommandCode.ai / OpenCode.ai)
   └── Google Drive API v3 (HTTPS)       ← Read-only sync + HTTP Range video/audio streaming
```

---

## Core SQLite Tables
- `events` — Event metadata merged from `MaunaYogam -Events List` and Drive folder inventory (Drive file IDs for video/audio/transcript, dates, session type, meeting title, curated title, summary, description, notes, visibility flag, sync timestamps).
- `segments` — Parsed `[HH:MM:SS]` ~1-minute transcript blocks (`start_sec`, `end_sec`, `raw_text`, `clean_text`).
- `users` — Google OIDC users (`email`, `google_sub`, `name`, `picture`, `role`).
- `taxonomy_tags` — Official curated topic tags (`slug`, `label`, `category`, `description`, `status`).
- `glossary_terms` — Canonical multilingual/Whisper synonym groups (`canonical`, `variants_json`, `language_hint`, `notes`).
- `event_tags` — Tags linked to an event (and optional `timestamp_sec`), tracking `source` (`human` | `llm` | `spreadsheet`), `status` (`approved` | `pending`), `is_pinned`, and `created_by`.
- `keyword_requests` — End-user "Interested Keywords / Topics" wishlist with promotion status.
- `sync_jobs` & `classification_jobs` — Audit logs of Drive syncs and LLM classification runs (including token usage).
