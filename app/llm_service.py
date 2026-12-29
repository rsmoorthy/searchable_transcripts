"""LLM classification & re-classification pipeline via the generic LiteLLM proxy."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx

from app.config import settings
from app.db import db_session, utc_now
from app.parser import seconds_to_label
from app.search_service import search_service

logger = logging.getLogger(__name__)

MAX_TRANSCRIPT_CHARS = 28000  # Keep prompts compact & within token limits


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:64] or "tag"


def _extract_json_object(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("LLM response did not contain a valid JSON object")
    candidate = raw[start : end + 1]

    # 1. Fast path: strictly valid JSON
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError as first_err:
        # 2. Lightweight stdlib repair (trailing commas + missing commas between lines/objects)
        repaired = re.sub(r",(\s*[}\]])", r"\1", candidate)
        repaired = re.sub(
            r"(\}|\]|\"|\d|true|false|null)\s*\n(\s*[\{\"\[])",
            r"\1,\n\2",
            repaired,
        )
        try:
            parsed = json.loads(repaired)
            if isinstance(parsed, dict):
                logger.info("Repaired minor LLM JSON syntax issue via stdlib pass")
                return parsed
        except json.JSONDecodeError:
            pass

        # 3. Full json-repair fallback (handles unescaped inner quotes, missing commas, etc.)
        try:
            import json_repair  # type: ignore

            parsed = json_repair.loads(candidate)
            if isinstance(parsed, dict):
                logger.info("Repaired malformed LLM JSON via json-repair")
                return parsed
        except ImportError:
            pass
        except Exception as repair_exc:
            logger.warning("json-repair failed: %s", repair_exc)

        pos = getattr(first_err, "pos", 0)
        snippet = candidate[max(0, pos - 90) : min(len(candidate), pos + 90)]
        logger.warning("Malformed LLM JSON around pos %s: %r", pos, snippet)
        raise first_err

    raise ValueError("LLM response JSON root must be an object")


def _build_classification_prompt(
    event: dict[str, Any],
    segments: list[dict[str, Any]],
    taxonomy: list[dict[str, Any]],
    glossary: list[dict[str, Any]],
) -> tuple[str, str]:
    tax_lines = "\n".join(
        f"- {t['slug']} ({t['label']}): {t['description']}" for t in taxonomy
    )
    gloss_lines = "\n".join(
        f"- {g['canonical']} ({g['language_hint']}): aliases = {', '.join(json.loads(g['variants_json'] or '[]'))}"
        for g in glossary
    )

    # Assemble timestamped transcript excerpt capped at MAX_TRANSCRIPT_CHARS
    lines: list[str] = []
    total_chars = 0
    for seg in segments:
        line = f"[{seg['timestamp_label']}] {seg['clean_text']}"
        if total_chars + len(line) > MAX_TRANSCRIPT_CHARS:
            lines.append("... [transcript truncated for token budget] ...")
            break
        lines.append(line)
        total_chars += len(line) + 1
    transcript_body = "\n".join(lines)

    system_prompt = (
        "You are an expert archivist and spiritual scholar indexing transcripts of MaunaYogam talks "
        "(Advaita Vedanta, Sri Ramana Maharshi's Guru Vachaka Kovai, Sharanagati, Maunam/Silence, "
        "devotional bhajans, and Q&A). Transcripts come from Whisper speech-to-text and often contain "
        "phonetic misspellings of Sanskrit, Hindi, and Tamil words (e.g., 'Ramana Vaharshi' for "
        "'Ramana Maharshi', 'Vishwantam' for 'Vishrantham').\n"
        "Respond ONLY with a single valid JSON object matching the exact schema requested."
    )

    user_prompt = f"""Analyze this session transcript and return JSON with this exact schema:
{{
  "suggested_title": "Concise descriptive title (5-12 words)",
  "summary": "2-4 sentence clear summary of the talk's themes, verses, or stories",
  "tags": [
    {{"slug": "<must be from OFFICIAL TAXONOMY below>", "confidence": 0.9, "note": "brief reason"}}
  ],
  "chapters": [
    {{"timestamp_sec": 240, "title": "Short topic heading for this section"}}
  ],
  "new_tag_suggestions": [
    {{"keyword": "Short proposed topic/story name not yet in taxonomy", "reason": "Why it matters"}}
  ],
  "new_glossary_candidates": [
    {{"canonical": "correct Sanskrit/Hindi/Tamil term", "variants": ["whisper spelling found"], "language": "sanskrit"}}
  ]
}}

Rules:
- Only choose `tags[].slug` values that appear in OFFICIAL TAXONOMY below (0 to 5 most relevant tags).
- Provide 3 to 8 `chapters` if the transcript has timestamps; otherwise empty array [].
- Provide 0 to 3 `new_tag_suggestions` ONLY for notable recurring stories/scriptures/themes not yet in taxonomy.
- Provide 0 to 3 `new_glossary_candidates` ONLY for Indian-language terms with notable Whisper spelling errors.
- Return strictly valid RFC 8259 JSON only. Never put double quotes inside string values (use single quotes '...' instead), and never include comments or trailing commas.

EVENT METADATA:
- Event Code: {event['event_code']}
- Date: {event.get('event_date') or 'unknown'}
- Session Type: {event.get('session_type') or 'unknown'}
- Meeting Title: {event.get('meeting_title') or ''}
- Existing Description/Notes: {event.get('description') or ''} {event.get('notes') or ''}

OFFICIAL TAXONOMY:
{tax_lines}

KNOWN MULTILINGUAL GLOSSARY:
{gloss_lines}

TRANSCRIPT:
{transcript_body}
"""
    return system_prompt, user_prompt


def classify_single_event(
    event_code: str,
    model: str | None = None,
) -> dict[str, int]:
    """Classify one event via LiteLLM, preserving all human/pinned tags."""
    chosen_model = model or settings.litellm_model
    with db_session() as conn:
        ev_row = conn.execute("SELECT * FROM events WHERE event_code = ?", (event_code,)).fetchone()
        if not ev_row:
            raise ValueError(f"Event {event_code} not found")
        event = dict(ev_row)
        segments = [
            dict(r)
            for r in conn.execute(
                "SELECT seq, start_sec, timestamp_label, clean_text FROM segments WHERE event_code = ? ORDER BY seq",
                (event_code,),
            ).fetchall()
        ]
        if not segments:
            return {"prompt_tokens": 0, "completion_tokens": 0}
        taxonomy = [
            dict(r)
            for r in conn.execute(
                "SELECT slug, label, description FROM taxonomy_tags WHERE status = 'active' ORDER BY slug"
            ).fetchall()
        ]
        glossary = [
            dict(r)
            for r in conn.execute(
                "SELECT canonical, variants_json, language_hint FROM glossary_terms ORDER BY canonical"
            ).fetchall()
        ]

    system_prompt, user_prompt = _build_classification_prompt(event, segments, taxonomy, glossary)
    session_id = f"classify-{event_code}-{uuid.uuid4()}"
    headers = {
        "Content-Type": "application/json",
        "CommandCode-Session-Id": session_id,
    }
    if settings.litellm_api_key:
        headers["Authorization"] = f"Bearer {settings.litellm_api_key}"

    def _call_llm(messages: list[dict[str, str]], temperature: float) -> tuple[dict[str, Any], dict[str, Any]]:
        payload = {
            "model": chosen_model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        backoff_delays = (5, 15, 30)
        data = None
        last_err: Exception | None = None
        with httpx.Client(timeout=120.0) as client:
            for attempt in range(len(backoff_delays) + 1):
                try:
                    resp = client.post(
                        f"{settings.litellm_base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                    )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    last_err = exc
                    if attempt < len(backoff_delays):
                        wait_s = backoff_delays[attempt]
                        logger.warning(
                            "LLM network/timeout for %s, retrying in %ds: %s",
                            event_code,
                            wait_s,
                            exc,
                        )
                        time.sleep(wait_s)
                        continue
                    raise RuntimeError(f"LiteLLM connection failed for {event_code}: {exc}")

                if resp.status_code == 200:
                    data = resp.json()
                    break

                body_preview = resp.text[:400]
                body_low = body_preview.lower()
                is_hard_cap = resp.status_code == 429 and (
                    "daily token limit" in body_low or "monthly token limit" in body_low
                )
                is_retryable = (resp.status_code in (429, 502, 503, 504)) and not is_hard_cap
                if is_retryable and attempt < len(backoff_delays):
                    wait_s = backoff_delays[attempt]
                    logger.warning(
                        "Transient LiteLLM %s for %s, backing off %ds...",
                        resp.status_code,
                        event_code,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"LiteLLM error ({resp.status_code}): {body_preview}")

        if data is None:
            raise RuntimeError(f"LiteLLM failed for {event_code}: {last_err}")
        content = data["choices"][0]["message"]["content"]
        return _extract_json_object(content), (data.get("usage") or {})

    base_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    total_prompt_tokens = 0
    total_completion_tokens = 0
    try:
        parsed, u1 = _call_llm(base_messages, temperature=0.2)
        total_prompt_tokens += int(u1.get("prompt_tokens") or 0)
        total_completion_tokens += int(u1.get("completion_tokens") or 0)
    except (json.JSONDecodeError, ValueError) as parse_err:
        logger.warning(
            "Invalid JSON from LLM for %s (%s); retrying once at temperature=0.0",
            event_code,
            parse_err,
        )
        retry_messages = [
            *base_messages,
            {
                "role": "user",
                "content": (
                    "Your previous response had invalid JSON syntax. Return ONLY a single strictly "
                    "valid compact JSON object with no unescaped double quotes inside string values."
                ),
            },
        ]
        parsed, u2 = _call_llm(retry_messages, temperature=0.0)
        total_prompt_tokens += int(u2.get("prompt_tokens") or 0)
        total_completion_tokens += int(u2.get("completion_tokens") or 0)
    usage = {
        "prompt_tokens": total_prompt_tokens,
        "completion_tokens": total_completion_tokens,
    }

    tax_by_slug = {t["slug"]: t["label"] for t in taxonomy}
    now = utc_now()

    chapters = []
    for ch in parsed.get("chapters") or []:
        try:
            tsec = max(0, int(ch.get("timestamp_sec", 0)))
            title = str(ch.get("title", "")).strip()
            if title:
                chapters.append(
                    {
                        "timestamp_sec": tsec,
                        "timestamp_label": seconds_to_label(tsec),
                        "title": title,
                    }
                )
        except (TypeError, ValueError):
            continue

    with db_session() as conn:
        # Update AI fields without overwriting curator-authored curated_title
        conn.execute(
            """
            UPDATE events SET
                ai_title = ?,
                summary = ?,
                chapters_json = ?,
                last_classified_at = ?,
                updated_at = ?
            WHERE event_code = ?
            """,
            (
                str(parsed.get("suggested_title") or "").strip()[:200],
                str(parsed.get("summary") or "").strip()[:1500],
                json.dumps(chapters, ensure_ascii=False),
                now,
                now,
                event_code,
            ),
        )

        # Replace ONLY non-pinned LLM tags; never touch human, spreadsheet, or pinned tags
        conn.execute(
            "DELETE FROM event_tags WHERE event_code = ? AND source = 'llm' AND is_pinned = 0",
            (event_code,),
        )

        # Avoid duplicating tags already pinned/human-applied on this event
        existing_slugs = {
            r[0]
            for r in conn.execute(
                "SELECT tag_slug FROM event_tags WHERE event_code = ? AND timestamp_sec IS NULL",
                (event_code,),
            ).fetchall()
        }

        for tag_obj in parsed.get("tags") or []:
            slug = str(tag_obj.get("slug") or "").strip().lower()
            if slug not in tax_by_slug or slug in existing_slugs:
                continue
            conf = None
            try:
                conf = float(tag_obj.get("confidence"))
            except (TypeError, ValueError):
                conf = None
            conn.execute(
                """
                INSERT INTO event_tags (
                    event_code, tag_slug, tag_label, timestamp_sec,
                    source, status, is_pinned, confidence, note, created_by, created_at
                ) VALUES (?, ?, ?, NULL, 'llm', 'approved', 0, ?, ?, ?, ?)
                """,
                (
                    event_code,
                    slug,
                    tax_by_slug[slug],
                    conf,
                    str(tag_obj.get("note") or "")[:300],
                    f"llm:{chosen_model}",
                    now,
                ),
            )
            existing_slugs.add(slug)

        # Queue new tag suggestions for curator review (deduplicated)
        for sug in parsed.get("new_tag_suggestions") or []:
            kw = str(sug.get("keyword") or "").strip()
            if not kw or _slugify(kw) in tax_by_slug:
                continue
            dup = conn.execute(
                "SELECT 1 FROM keyword_requests WHERE LOWER(keyword) = LOWER(?) AND status = 'pending'",
                (kw,),
            ).fetchone()
            if not dup:
                conn.execute(
                    """
                    INSERT INTO keyword_requests (keyword, notes, event_code, requested_by, status, created_at)
                    VALUES (?, ?, ?, 'llm-classifier', 'pending', ?)
                    """,
                    (kw[:120], str(sug.get("reason") or "")[:400], event_code, now),
                )

    search_service.reindex_event(event_code)
    return {
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
    }


def run_classification_job(
    triggered_by: str,
    scope: str = "unclassified",
    event_code: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Run a tracked LLM classification batch across one, unclassified, or all visible events."""
    chosen_model = model or settings.litellm_model
    started_at = utc_now()

    with db_session() as conn:
        if scope == "event" and event_code:
            targets = [event_code]
        elif scope == "all":
            targets = [
                r[0]
                for r in conn.execute(
                    "SELECT event_code FROM events WHERE is_hidden = 0 AND word_count > 0 ORDER BY event_date DESC"
                ).fetchall()
            ]
        else:
            targets = [
                r[0]
                for r in conn.execute(
                    "SELECT event_code FROM events WHERE is_hidden = 0 AND word_count > 0 AND last_classified_at IS NULL ORDER BY event_date DESC"
                ).fetchall()
            ]

        cur = conn.execute(
            """
            INSERT INTO classification_jobs (triggered_by, scope, model, status, events_total, started_at)
            VALUES (?, ?, ?, 'running', ?, ?)
            """,
            (
                triggered_by,
                f"{scope}:{event_code}" if event_code else scope,
                chosen_model,
                len(targets),
                started_at,
            ),
        )
        job_id = cur.lastrowid

    processed = 0
    failed = 0
    prompt_tokens = 0
    completion_tokens = 0
    errors: list[str] = []
    in_flight: set[str] = set()
    lock = threading.Lock()

    def _flush_progress() -> None:
        active_str = ", ".join(sorted(in_flight))
        with db_session() as conn:
            conn.execute(
                """
                UPDATE classification_jobs SET
                    events_processed = ?,
                    events_failed = ?,
                    current_event = ?,
                    prompt_tokens = ?,
                    completion_tokens = ?,
                    error = ?
                WHERE id = ?
                """,
                (
                    processed,
                    failed,
                    active_str,
                    prompt_tokens,
                    completion_tokens,
                    "\n".join(errors[:10]),
                    job_id,
                ),
            )

    def _worker(code: str) -> None:
        nonlocal processed, failed, prompt_tokens, completion_tokens
        with lock:
            in_flight.add(code)
            _flush_progress()
        try:
            usage = classify_single_event(code, model=chosen_model)
            with lock:
                processed += 1
                prompt_tokens += usage["prompt_tokens"]
                completion_tokens += usage["completion_tokens"]
                in_flight.discard(code)
                _flush_progress()
        except Exception as exc:
            logger.warning("Classification failed for %s: %s", code, exc)
            with lock:
                failed += 1
                errors.append(f"{code}: {exc}")
                in_flight.discard(code)
                _flush_progress()

    workers = min(max(1, settings.classify_concurrency), max(1, len(targets)))
    if targets:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_worker, code) for code in targets]
            for fut in as_completed(futures):
                fut.result()

    status = "completed" if failed == 0 else ("partial" if processed > 0 else "failed")
    with db_session() as conn:
        conn.execute(
            """
            UPDATE classification_jobs SET
                status = ?,
                events_processed = ?,
                events_failed = ?,
                current_event = '',
                prompt_tokens = ?,
                completion_tokens = ?,
                error = ?,
                finished_at = ?
            WHERE id = ?
            """,
            (
                status,
                processed,
                failed,
                prompt_tokens,
                completion_tokens,
                "\n".join(errors[:10]),
                utc_now(),
                job_id,
            ),
        )

    return {
        "job_id": job_id,
        "status": status,
        "events_processed": processed,
        "events_failed": failed,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }
