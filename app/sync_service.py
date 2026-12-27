"""Sync Google Drive folder inventory, Events List spreadsheet, and .docx transcripts."""

from __future__ import annotations

import datetime
import io
import logging
import re
from pathlib import Path
from typing import Any

import openpyxl

from app.config import settings
from app.db import db_session, utc_now
from app.drive_client import DriveClient, SHEET_MIME, XLSX_MIME
from app.parser import parse_docx_bytes

logger = logging.getLogger(__name__)

DRIVE_ID_RE = re.compile(r"/d/([a-zA-Z0-9_-]+)")
FILENAME_RE = re.compile(r"^(E\d+)_(\d{4}-\d{2}-\d{2})_([^_]+)_(.+?)(?:_([^_]+))?\.[^.]+$")
EVENT_CODE_PREFIX_RE = re.compile(r"^(E\d+)_")


def _extract_drive_id(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = DRIVE_ID_RE.search(s)
    return m.group(1) if m else None


def _fmt_date(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return val.date().isoformat()
    if isinstance(val, datetime.date):
        return val.isoformat()
    s = str(val).strip()
    return s[:10] if s else None


def _fmt_time(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime.time):
        return val.strftime("%H:%M")
    if isinstance(val, datetime.datetime):
        return val.strftime("%H:%M")
    return str(val).strip() or None


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _is_diagnostic_title(title: str) -> bool:
    low = title.lower()
    return "clip-id:" in low or "recording " in low or "meeting started" in low


def _should_auto_hide(session_type: str, meeting_title: str, notes: str) -> int:
    st = (session_type or "").lower()
    mt = (meeting_title or "").lower()
    nt = (notes or "").lower()
    if st == "meeting":
        return 1
    if any(k in mt for k in ("wix website", "volunteers' meet", "reels in canva")):
        return 1
    if any(k in nt for k in ("false start", "no satsang recording found")):
        return 1
    return 0


def _parse_events_sheet(xlsx_bytes: bytes) -> dict[str, dict[str, Any]]:
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    if "Events" not in wb.sheetnames:
        return {}
    ws = wb["Events"]
    rows_by_code: dict[str, dict[str, Any]] = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        code = _clean_str(row[0] if len(row) > 0 else None)
        if not code or not code.startswith("E"):
            continue
        col_title = _clean_str(row[13] if len(row) > 13 else None)
        col_notes = _clean_str(row[14] if len(row) > 14 else None)
        col_extra = _clean_str(row[15] if len(row) > 15 else None)
        col_desc = _clean_str(row[16] if len(row) > 16 else None)

        desc_parts = [p for p in (col_extra, col_desc) if p]
        combined_desc = " — ".join(desc_parts)

        curated_title = col_title if (col_title and not _is_diagnostic_title(col_title)) else ""
        extra_notes = col_title if (col_title and _is_diagnostic_title(col_title)) else ""
        notes = " | ".join(p for p in (col_notes, extra_notes) if p)

        duration = None
        if len(row) > 3 and row[3] is not None:
            try:
                duration = float(row[3])
            except (TypeError, ValueError):
                duration = None

        rows_by_code[code] = {
            "event_code": code,
            "event_date": _fmt_date(row[1] if len(row) > 1 else None),
            "event_time": _fmt_time(row[2] if len(row) > 2 else None),
            "duration_min": duration,
            "session_type": _clean_str(row[4] if len(row) > 4 else None),
            "meeting_title": _clean_str(row[5] if len(row) > 5 else None),
            "access_level": _clean_str(row[6] if len(row) > 6 else None),
            "ravi_ji_session": _clean_str(row[7] if len(row) > 7 else None),
            "video_drive_id": _extract_drive_id(row[8] if len(row) > 8 else None),
            "audio_drive_id": _extract_drive_id(row[9] if len(row) > 9 else None),
            "transcript_drive_id": _extract_drive_id(row[11] if len(row) > 11 else None),
            "pipeline_status": _clean_str(row[12] if len(row) > 12 else None),
            "curated_title": curated_title,
            "notes": notes,
            "description": combined_desc,
        }
    return rows_by_code


def _extract_spreadsheet_tags(description: str, meeting_title: str, curated_title: str) -> list[tuple[str, str]]:
    """Derive deterministic initial tags from existing human spreadsheet notes."""
    haystack = f"{description} {meeting_title} {curated_title}".lower()
    tags: list[tuple[str, str]] = []
    if "gvk" in haystack or "guru vachaka" in haystack:
        tags.append(("guru-vachaka-kovai", "Guru Vachaka Kovai (GVK)"))
    if "sharanagati" in haystack or "surrender" in haystack:
        tags.append(("sharanagati", "Surrender (Sharanagati)"))
    if "silence" in haystack or "maunam" in haystack or "brahma muhurta" in haystack:
        tags.append(("maunam", "Silence (Maunam)"))
    if "madalasa" in haystack or "story" in haystack:
        tags.append(("stories-parables", "Stories & Parables"))
    if "bhajan" in haystack or "payoji" in haystack:
        tags.append(("devotion-bhajan", "Devotion & Bhajan"))
    return tags


def sync_from_drive(
    triggered_by: str = "system",
    force_reparse: bool = False,
    reindex_search: bool = True,
) -> dict[str, Any]:
    """Run a full incremental sync from Google Drive -> SQLite -> Meilisearch."""
    started_at = utc_now()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO sync_jobs (triggered_by, status, started_at)
            VALUES (?, 'running', ?)
            """,
            (triggered_by, started_at),
        )
        job_id = cur.lastrowid

    try:
        client = DriveClient()
        inventory = client.walk_folder(settings.gdrive_root_folder_id)

        # Index all Drive items by id and by folder/event_code
        by_id: dict[str, dict[str, Any]] = {item["id"]: item for item in inventory}
        transcripts_by_code: dict[str, dict[str, Any]] = {}
        audios_by_code: dict[str, dict[str, Any]] = {}
        videos_by_code: dict[str, dict[str, Any]] = {}

        events_sheet_item: dict[str, Any] | None = None
        for item in inventory:
            if item["parent_path"] == "/" and "events list" in item["name"].lower():
                events_sheet_item = item
            m = EVENT_CODE_PREFIX_RE.match(item["name"])
            if not m:
                continue
            code = m.group(1)
            if item["parent_path"] == "transcripts":
                transcripts_by_code[code] = item
            elif item["parent_path"] == "audios":
                audios_by_code[code] = item
            elif item["parent_path"] == "videos":
                videos_by_code[code] = item

        sheet_rows: dict[str, dict[str, Any]] = {}
        if events_sheet_item:
            export_mime = XLSX_MIME if events_sheet_item["mimeType"] == SHEET_MIME else None
            xlsx_bytes = client.download_bytes(events_sheet_item["id"], export_mime=export_mime)
            sheet_rows = _parse_events_sheet(xlsx_bytes)

        all_codes = sorted(
            set(sheet_rows.keys())
            | set(transcripts_by_code.keys())
            | set(audios_by_code.keys())
            | set(videos_by_code.keys())
        )

        settings.transcripts_cache_dir.mkdir(parents=True, exist_ok=True)
        now = utc_now()
        transcripts_updated = 0
        total_segments = 0

        with db_session() as conn:
            for code in all_codes:
                srow = sheet_rows.get(code, {})
                t_item = (
                    by_id.get(srow.get("transcript_drive_id") or "")
                    or transcripts_by_code.get(code)
                )
                a_item = (
                    by_id.get(srow.get("audio_drive_id") or "")
                    or audios_by_code.get(code)
                )
                v_item = (
                    by_id.get(srow.get("video_drive_id") or "")
                    or videos_by_code.get(code)
                )

                # Fallback metadata parsed from filename if missing from spreadsheet
                ref_name = (t_item or v_item or a_item or {}).get("name", "")
                fm = FILENAME_RE.match(ref_name)
                fn_date = fm.group(2) if fm else None
                fn_type = fm.group(3) if fm else ""
                fn_title = fm.group(4) if fm else ""

                event_date = srow.get("event_date") or fn_date
                event_time = srow.get("event_time")
                duration_min = srow.get("duration_min")
                session_type = srow.get("session_type") or fn_type
                meeting_title = srow.get("meeting_title") or fn_title
                description = srow.get("description") or ""
                notes = srow.get("notes") or ""
                sheet_curated_title = srow.get("curated_title") or ""

                existing = conn.execute(
                    "SELECT event_code, curated_title, description, notes, is_hidden, transcript_modified_time FROM events WHERE event_code = ?",
                    (code,),
                ).fetchone()

                if existing is None:
                    auto_hidden = _should_auto_hide(session_type, meeting_title, notes)
                    conn.execute(
                        """
                        INSERT INTO events (
                            event_code, event_date, event_time, duration_min,
                            session_type, meeting_title, curated_title, description, notes,
                            access_level, ravi_ji_session, pipeline_status,
                            video_drive_id, video_name, video_mime, video_size,
                            audio_drive_id, audio_name, audio_mime, audio_size,
                            transcript_drive_id, transcript_name,
                            is_hidden, last_synced_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            code,
                            event_date,
                            event_time,
                            duration_min,
                            session_type,
                            meeting_title,
                            sheet_curated_title,
                            description,
                            notes,
                            srow.get("access_level") or "",
                            srow.get("ravi_ji_session") or "",
                            srow.get("pipeline_status") or "",
                            v_item["id"] if v_item else srow.get("video_drive_id"),
                            v_item["name"] if v_item else "",
                            v_item["mimeType"] if v_item else "",
                            v_item["size"] if v_item else 0,
                            a_item["id"] if a_item else srow.get("audio_drive_id"),
                            a_item["name"] if a_item else "",
                            a_item["mimeType"] if a_item else "",
                            a_item["size"] if a_item else 0,
                            t_item["id"] if t_item else srow.get("transcript_drive_id"),
                            t_item["name"] if t_item else "",
                            auto_hidden,
                            now,
                            now,
                            now,
                        ),
                    )
                else:
                    # Preserve curator-edited title/description if already filled locally
                    final_curated_title = existing["curated_title"] or sheet_curated_title
                    final_desc = existing["description"] or description
                    conn.execute(
                        """
                        UPDATE events SET
                            event_date = COALESCE(?, event_date),
                            event_time = COALESCE(?, event_time),
                            duration_min = COALESCE(?, duration_min),
                            session_type = CASE WHEN ? != '' THEN ? ELSE session_type END,
                            meeting_title = CASE WHEN ? != '' THEN ? ELSE meeting_title END,
                            curated_title = ?,
                            description = ?,
                            notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                            access_level = COALESCE(NULLIF(?, ''), access_level),
                            ravi_ji_session = COALESCE(NULLIF(?, ''), ravi_ji_session),
                            pipeline_status = COALESCE(NULLIF(?, ''), pipeline_status),
                            video_drive_id = COALESCE(?, video_drive_id),
                            video_name = COALESCE(NULLIF(?, ''), video_name),
                            video_mime = COALESCE(NULLIF(?, ''), video_mime),
                            video_size = CASE WHEN ? > 0 THEN ? ELSE video_size END,
                            audio_drive_id = COALESCE(?, audio_drive_id),
                            audio_name = COALESCE(NULLIF(?, ''), audio_name),
                            audio_mime = COALESCE(NULLIF(?, ''), audio_mime),
                            audio_size = CASE WHEN ? > 0 THEN ? ELSE audio_size END,
                            transcript_drive_id = COALESCE(?, transcript_drive_id),
                            transcript_name = COALESCE(NULLIF(?, ''), transcript_name),
                            last_synced_at = ?,
                            updated_at = ?
                        WHERE event_code = ?
                        """,
                        (
                            event_date,
                            event_time,
                            duration_min,
                            session_type,
                            session_type,
                            meeting_title,
                            meeting_title,
                            final_curated_title,
                            final_desc,
                            notes,
                            notes,
                            srow.get("access_level") or "",
                            srow.get("ravi_ji_session") or "",
                            srow.get("pipeline_status") or "",
                            v_item["id"] if v_item else srow.get("video_drive_id"),
                            v_item["name"] if v_item else "",
                            v_item["mimeType"] if v_item else "",
                            v_item["size"] if v_item else 0,
                            v_item["size"] if v_item else 0,
                            a_item["id"] if a_item else srow.get("audio_drive_id"),
                            a_item["name"] if a_item else "",
                            a_item["mimeType"] if a_item else "",
                            a_item["size"] if a_item else 0,
                            a_item["size"] if a_item else 0,
                            t_item["id"] if t_item else srow.get("transcript_drive_id"),
                            t_item["name"] if t_item else "",
                            now,
                            now,
                            code,
                        ),
                    )

                # Seed deterministic spreadsheet tags (never duplicates)
                for slug, label in _extract_spreadsheet_tags(
                    description, meeting_title, sheet_curated_title
                ):
                    exists_tag = conn.execute(
                        "SELECT 1 FROM event_tags WHERE event_code = ? AND tag_slug = ? AND timestamp_sec IS NULL",
                        (code, slug),
                    ).fetchone()
                    if not exists_tag:
                        conn.execute(
                            """
                            INSERT INTO event_tags (
                                event_code, tag_slug, tag_label, timestamp_sec,
                                source, status, is_pinned, created_by, created_at
                            ) VALUES (?, ?, ?, NULL, 'spreadsheet', 'approved', 0, 'sync', ?)
                            """,
                            (code, slug, label, now),
                        )

                # Download & parse .docx transcript if new/changed
                t_id = t_item["id"] if t_item else srow.get("transcript_drive_id")
                t_mtime = t_item.get("modifiedTime") if t_item else None
                seg_count = conn.execute(
                    "SELECT COUNT(*) FROM segments WHERE event_code = ?", (code,)
                ).fetchone()[0]

                needs_parse = bool(t_id) and (
                    force_reparse
                    or seg_count == 0
                    or existing is None
                    or (t_mtime and existing["transcript_modified_time"] != t_mtime)
                )

                if needs_parse and t_id:
                    cache_file = settings.transcripts_cache_dir / f"{code}.docx"
                    try:
                        if force_reparse and cache_file.exists() and t_mtime and existing and existing["transcript_modified_time"] == t_mtime:
                            docx_bytes = cache_file.read_bytes()
                        else:
                            docx_bytes = client.download_bytes(t_id)
                            cache_file.write_bytes(docx_bytes)

                        parsed = parse_docx_bytes(docx_bytes)
                        conn.execute("DELETE FROM segments WHERE event_code = ?", (code,))
                        for seg in parsed.segments:
                            conn.execute(
                                """
                                INSERT INTO segments (
                                    event_code, seq, start_sec, end_sec,
                                    timestamp_label, raw_text, clean_text
                                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    code,
                                    seg.seq,
                                    seg.start_sec,
                                    seg.end_sec,
                                    seg.timestamp_label,
                                    seg.raw_text,
                                    seg.clean_text,
                                ),
                            )
                        conn.execute(
                            """
                            UPDATE events SET
                                transcript_modified_time = ?,
                                transcript_model = ?,
                                has_timestamps = ?,
                                word_count = ?,
                                updated_at = ?
                            WHERE event_code = ?
                            """,
                            (
                                t_mtime or now,
                                parsed.metadata.get("model", ""),
                                1 if parsed.has_timestamps else 0,
                                parsed.word_count,
                                now,
                                code,
                            ),
                        )
                        transcripts_updated += 1
                    except Exception as exc:
                        logger.warning("Failed parsing transcript for %s: %s", code, exc)

            total_segments = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]

        search_status = "skipped"
        if reindex_search:
            from app.embedding_service import embedding_service
            from app.search_service import search_service

            if embedding_service.enabled and embedding_service.is_healthy():
                try:
                    embedding_service.embed_all_missing(reindex_after=False)
                except Exception as exc:
                    logger.warning("Incremental embedding during sync failed: %s", exc)

            ok = search_service.reindex_all()
            search_status = "indexed" if ok else "meilisearch-unavailable"

        finished_at = utc_now()
        with db_session() as conn:
            conn.execute(
                """
                UPDATE sync_jobs SET
                    status = 'completed',
                    events_total = ?,
                    transcripts_updated = ?,
                    segments_indexed = ?,
                    finished_at = ?
                WHERE id = ?
                """,
                (len(all_codes), transcripts_updated, total_segments, finished_at, job_id),
            )

        return {
            "job_id": job_id,
            "status": "completed",
            "events_total": len(all_codes),
            "transcripts_updated": transcripts_updated,
            "segments_total": total_segments,
            "search_status": search_status,
        }
    except Exception as exc:
        logger.exception("Drive sync failed")
        with db_session() as conn:
            conn.execute(
                """
                UPDATE sync_jobs SET status = 'failed', error = ?, finished_at = ?
                WHERE id = ?
                """,
                (str(exc), utc_now(), job_id),
            )
        raise
