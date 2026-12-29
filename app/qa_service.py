"""Grounded 'Ask AI' Q&A service using Hybrid Search (Meilisearch + qwen3-embedding) + DeepSeek via Go proxy."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from fastapi import HTTPException

from app.config import settings
from app.db import db_session, utc_now
from app.search_service import search_service

logger = logging.getLogger(__name__)


def _check_daily_user_quota(user_email: str, is_privileged: bool) -> int:
    """Return today's Ask AI count for user; raise 429 if Reader exceeded daily limit."""
    day_prefix = utc_now()[:10]
    with db_session() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM qa_logs WHERE user_email = ? AND created_at LIKE ?",
            (user_email, f"{day_prefix}%"),
        ).fetchone()[0]
    if not is_privileged and settings.ask_ai_daily_limit > 0 and cnt >= settings.ask_ai_daily_limit:
        raise HTTPException(
            status_code=429,
            detail=f"Daily Ask AI limit reached ({settings.ask_ai_daily_limit} questions/day).",
        )
    return int(cnt)


def _expand_segment_context(event_code: str, seq: int) -> str:
    """Merge [seq-1, seq, seq+1] around a matched segment for smoother continuity."""
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT seq, timestamp_label, clean_text
            FROM segments
            WHERE event_code = ? AND seq BETWEEN ? AND ?
            ORDER BY seq ASC
            """,
            (event_code, max(0, seq - 1), seq + 1),
        ).fetchall()
    return " ".join(r["clean_text"] for r in rows if r["clean_text"]).strip()


def ask_transcripts(
    question: str,
    user_email: str,
    is_privileged: bool = False,
    session_type: str = "",
    tag: str = "",
    date_from: str = "",
    date_to: str = "",
    include_hidden: bool = False,
    top_k: int = 12,
) -> dict[str, Any]:
    q = (question or "").strip()
    if len(q) < 3:
        raise HTTPException(status_code=400, detail="Please enter a longer question.")

    _check_daily_user_quota(user_email, is_privileged)

    # 1. Hybrid segment retrieval (Option 3: Meilisearch + qwen3-embedding:0.6b)
    seg_res = search_service.search(
        q=q,
        session_type=session_type,
        tag=tag,
        date_from=date_from,
        date_to=date_to,
        include_hidden=include_hidden and is_privileged,
        limit=max(top_k, 14),
        offset=0,
        search_mode="hybrid",
        semantic_ratio=0.6,
    )
    retrieval_engine = seg_res.get("engine", "unknown")

    # Deduplicate overlapping adjacent segments from the same event
    sources: list[dict[str, Any]] = []
    seen_buckets: set[tuple[str, int]] = set()
    for hit in seg_res.get("hits", []):
        code = hit["event_code"]
        seq = int(hit.get("seq", 0))
        bucket = (code, seq // 2)  # avoid consecutive duplicate windows
        if bucket in seen_buckets:
            continue
        seen_buckets.add(bucket)
        expanded = _expand_segment_context(code, seq) or hit.get("clean_text", "")
        sources.append(
            {
                "event_code": code,
                "display_title": hit.get("display_title", code),
                "event_date": hit.get("event_date", ""),
                "session_type": hit.get("session_type", ""),
                "start_sec": int(hit.get("start_sec", 0)),
                "timestamp_label": hit.get("timestamp_label", "00:00:00"),
                "excerpt": expanded[:1200],
                "snippet_hl": hit.get("snippet_hl", ""),
                "has_video": bool(hit.get("has_video")),
                "has_audio": bool(hit.get("has_audio")),
            }
        )
        if len(sources) >= top_k:
            break

    # 2. Also retrieve top matching event-level summaries for broader context
    event_hits = search_service.search_events_hybrid(
        q=q,
        session_type=session_type,
        tag=tag,
        date_from=date_from,
        date_to=date_to,
        include_hidden=include_hidden and is_privileged,
        limit=4,
    )

    if not sources and not event_hits:
        return {
            "question": q,
            "answer": "No matching passages were found in the indexed transcripts for this question. Try broadening your filters or rephrasing with different terms.",
            "sources": [],
            "retrieval_engine": retrieval_engine,
            "model": settings.litellm_model,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }

    # 3. Build strictly grounded prompt for DeepSeek via Go proxy
    ev_summary_block = ""
    if event_hits:
        ev_lines = []
        for eh in event_hits:
            summ = (eh.get("summary") or eh.get("description") or "").strip()
            if summ:
                ev_lines.append(
                    f"- [{eh['event_code']} | {eh.get('event_date','')} | {eh.get('display_title','')}] {summ}"
                )
        if ev_lines:
            ev_summary_block = "RELEVANT SESSION SUMMARIES:\n" + "\n".join(ev_lines) + "\n\n"

    excerpts_block = "\n\n".join(
        f"[{s['event_code']} @ {s['timestamp_label']}] ({s['event_date']} · {s['session_type']} · {s['display_title']})\n{s['excerpt']}"
        for s in sources
    )

    system_prompt = (
        "You are a careful, contemplative research assistant for MaunaYogam spiritual talks "
        "(Advaita Vedanta, Sri Ramana Maharshi's Guru Vachaka Kovai, Sharanagati, Maunam/Silence, Q&A).\n"
        "STRICT GROUNDING RULES:\n"
        "1. Answer ONLY using the transcript excerpts and session summaries provided below. Do NOT invent teachings, quotes, or stories not present in the excerpts.\n"
        "2. Cite every key point inline using the EXACT bracket format `[E00088 @ 00:04:33]` matching the excerpt headers so readers can click to hear the speaker directly.\n"
        "3. Transcripts come from speech-to-text and may have phonetic misspellings of Sanskrit/Hindi/Tamil words (e.g., 'Ramana Vaharshi' means 'Ramana Maharshi', 'Vishwantam' means 'Vishrantham'). Interpret them gracefully.\n"
        "4. If the provided excerpts do not clearly answer the question, state that honestly and summarize what related points were found.\n"
        "5. Keep the response well-structured, concise, and clear (short paragraphs or bullet points)."
    )

    user_prompt = (
        f"QUESTION: {q}\n\n"
        f"{ev_summary_block}"
        f"TRANSCRIPT EXCERPTS:\n{excerpts_block}"
    )

    headers = {
        "Content-Type": "application/json",
        "CommandCode-Session-Id": f"qa-{uuid.uuid4()}",
    }
    if settings.litellm_api_key:
        headers["Authorization"] = f"Bearer {settings.litellm_api_key}"

    payload = {
        "model": settings.litellm_model,
        "temperature": 0.2,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        with httpx.Client(timeout=90.0) as client:
            resp = client.post(
                f"{settings.litellm_base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM proxy unreachable: {exc}")

    if resp.status_code != 200:
        detail = resp.text[:300]
        try:
            detail = resp.json().get("error", {}).get("message", detail)
        except Exception:
            pass
        raise HTTPException(status_code=502, detail=f"LLM error ({resp.status_code}): {detail}")

    data = resp.json()
    answer = (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
    usage = data.get("usage") or {}
    ptok = int(usage.get("prompt_tokens") or 0)
    ctok = int(usage.get("completion_tokens") or 0)

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO qa_logs (
                user_email, question, model, retrieval_engine,
                sources_count, prompt_tokens, completion_tokens, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_email, q[:500], settings.litellm_model, retrieval_engine, len(sources), ptok, ctok, utc_now()),
        )

    return {
        "question": q,
        "answer": answer,
        "sources": sources,
        "retrieval_engine": retrieval_engine,
        "model": settings.litellm_model,
        "usage": {"prompt_tokens": ptok, "completion_tokens": ctok},
    }
