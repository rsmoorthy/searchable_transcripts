"""Main FastAPI application: HTML pages, Google Sign-In, RBAC APIs, Search, Media Proxy."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app.auth import (
    CurrentUser,
    clear_session_cookie,
    create_oauth_login_url,
    exchange_google_code,
    get_optional_user,
    require_admin,
    require_curator,
    require_reader,
    set_session_cookie,
    upsert_google_user,
    verify_oauth_state,
)
from app.config import settings
from app.db import db_session, init_db, utc_now
from app.embedding_service import embedding_service
from app.llm_service import run_classification_job
from app.media_proxy import stream_drive_media
from app.qa_service import ask_transcripts
from app.search_service import search_service
from app.sync_service import sync_from_drive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:64] or "tag"


async def _periodic_sync_loop() -> None:
    if settings.sync_interval_hours <= 0:
        return
    interval = settings.sync_interval_hours * 3600
    while True:
        await asyncio.sleep(interval)
        try:
            logger.info("Running scheduled Google Drive sync...")
            await asyncio.to_thread(sync_from_drive, "scheduler", False, True)
        except Exception as exc:
            logger.warning("Scheduled sync failed: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(_periodic_sync_loop())
    yield
    task.cancel()


app = FastAPI(title=settings.app_title, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


def _template_ctx(request: Request, user: CurrentUser | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "app_title": settings.app_title,
        "user": user,
        **extra,
    }


# ---------------------------------------------------------------------------
# Health (public, zero sensitive data)
# ---------------------------------------------------------------------------


@app.get("/health")
def health():
    return {
        "status": "ok",
        "meilisearch": search_service.is_healthy(),
    }


# ---------------------------------------------------------------------------
# Auth Pages & Google Sign-In OAuth 2.0 Flow
# ---------------------------------------------------------------------------


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: CurrentUser | None = Depends(get_optional_user)):
    if user:
        return RedirectResponse("/" if user.is_authorized else "/restricted", status_code=302)
    oauth_configured = bool(settings.google_oauth_client_id and settings.google_oauth_client_secret)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context=_template_ctx(request, user=None, oauth_configured=oauth_configured),
    )


@app.get("/auth/google")
def auth_google():
    resp = RedirectResponse("/", status_code=302)
    url = create_oauth_login_url(resp)
    resp.headers["location"] = url
    return resp


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
):
    if error:
        return RedirectResponse(f"/login?error={error}", status_code=302)
    if not code or not verify_oauth_state(request, state):
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    userinfo = await exchange_google_code(code)
    user = upsert_google_user(userinfo)
    target = "/" if user.is_authorized else "/restricted"
    resp = RedirectResponse(target, status_code=302)
    set_session_cookie(resp, user.email)
    resp.delete_cookie("mt_oauth_state", samesite="lax")
    return resp


@app.get("/auth/logout")
@app.post("/auth/logout")
def auth_logout():
    resp = RedirectResponse("/login", status_code=302)
    clear_session_cookie(resp)
    return resp


@app.get("/restricted", response_class=HTMLResponse)
def restricted_page(request: Request, user: CurrentUser | None = Depends(get_optional_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if user.is_authorized:
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        request=request,
        name="restricted.html",
        context=_template_ctx(request, user=user),
    )


# ---------------------------------------------------------------------------
# HTML App Pages (strictly role-gated)
# ---------------------------------------------------------------------------


def _guard_html_page(user: CurrentUser | None, min_role: str = "reader"):
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not user.is_authorized:
        return RedirectResponse("/restricted", status_code=302)
    if min_role == "curator" and not user.is_curator:
        raise HTTPException(status_code=403, detail="Curator role required")
    if min_role == "admin" and not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin role required")
    return None


@app.get("/", response_class=HTMLResponse)
def home_page(request: Request, user: CurrentUser | None = Depends(get_optional_user)):
    redir = _guard_html_page(user, "reader")
    if redir:
        return redir
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context=_template_ctx(request, user=user),
    )


@app.get("/events/{event_code}", response_class=HTMLResponse)
def event_page(
    event_code: str,
    request: Request,
    t: int = Query(default=0, ge=0),
    user: CurrentUser | None = Depends(get_optional_user),
):
    redir = _guard_html_page(user, "reader")
    if redir:
        return redir
    return templates.TemplateResponse(
        request=request,
        name="session.html",
        context=_template_ctx(request, user=user, event_code=event_code, start_t=t),
    )


@app.get("/curator", response_class=HTMLResponse)
def curator_page(request: Request, user: CurrentUser | None = Depends(get_optional_user)):
    redir = _guard_html_page(user, "curator")
    if redir:
        return redir
    return templates.TemplateResponse(
        request=request,
        name="curator.html",
        context=_template_ctx(request, user=user),
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user: CurrentUser | None = Depends(get_optional_user)):
    redir = _guard_html_page(user, "admin")
    if redir:
        return redir
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context=_template_ctx(request, user=user, litellm_model=settings.litellm_model),
    )


# ---------------------------------------------------------------------------
# Reader+ APIs (Search, Browse, Session Details, Media Streaming, Community Tags)
# ---------------------------------------------------------------------------


@app.get("/api/me")
def api_me(user: CurrentUser = Depends(require_reader)):
    return {
        "email": user.email,
        "name": user.name,
        "picture": user.picture,
        "role": user.role,
    }


@app.get("/api/facets")
def api_facets(user: CurrentUser = Depends(require_reader)):
    with db_session() as conn:
        types = [
            {"session_type": r["session_type"], "count": r["cnt"]}
            for r in conn.execute(
                """
                SELECT session_type, COUNT(*) AS cnt
                FROM events
                WHERE is_hidden = 0 AND session_type IS NOT NULL AND session_type != ''
                GROUP BY session_type
                ORDER BY cnt DESC
                """
            ).fetchall()
        ]
        tags = [
            dict(r)
            for r in conn.execute(
                """
                SELECT t.slug, t.label, t.category, t.description,
                       COUNT(DISTINCT CASE WHEN e.is_hidden = 0 THEN et.event_code END) AS event_count
                FROM taxonomy_tags t
                LEFT JOIN event_tags et ON et.tag_slug = t.slug AND et.status = 'approved'
                LEFT JOIN events e ON e.event_code = et.event_code
                WHERE t.status = 'active'
                GROUP BY t.id
                ORDER BY event_count DESC, t.label ASC
                """
            ).fetchall()
        ]
        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS total_events,
                SUM(CASE WHEN is_hidden = 0 THEN 1 ELSE 0 END) AS visible_events,
                MIN(event_date) AS min_date,
                MAX(event_date) AS max_date,
                COALESCE(SUM(word_count), 0) AS total_words
            FROM events
            """
        ).fetchone()
        seg_count = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]

    emb_stats = embedding_service.get_stats()
    return {
        "session_types": types,
        "tags": tags,
        "stats": {
            "total_events": stats["total_events"] or 0,
            "visible_events": stats["visible_events"] or 0,
            "total_segments": seg_count,
            "total_words": stats["total_words"] or 0,
            "min_date": stats["min_date"],
            "max_date": stats["max_date"],
            "meilisearch_healthy": search_service.is_healthy(),
            "embeddings": emb_stats,
        },
    }


@app.get("/api/search")
def api_search(
    q: str = Query(default=""),
    session_type: str = Query(default=""),
    tag: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    include_hidden: bool = Query(default=False),
    mode: str = Query(default="hybrid"),
    semantic_ratio: float | None = Query(default=None, ge=0.0, le=1.0),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = Depends(require_reader),
):
    allow_hidden = include_hidden and user.is_curator
    search_mode = mode if mode in ("hybrid", "keyword", "semantic") else "hybrid"
    return search_service.search(
        q=q,
        session_type=session_type,
        tag=tag,
        date_from=date_from,
        date_to=date_to,
        include_hidden=allow_hidden,
        limit=limit,
        offset=offset,
        search_mode=search_mode,
        semantic_ratio=semantic_ratio,
    )


class AskPayload(BaseModel):
    question: str = Field(min_length=3, max_length=600)
    session_type: str = ""
    tag: str = ""
    date_from: str = ""
    date_to: str = ""
    include_hidden: bool = False


@app.post("/api/ask")
def api_ask_ai(payload: AskPayload, user: CurrentUser = Depends(require_reader)):
    return ask_transcripts(
        question=payload.question,
        user_email=user.email,
        is_privileged=user.is_curator,
        session_type=payload.session_type,
        tag=payload.tag,
        date_from=payload.date_from,
        date_to=payload.date_to,
        include_hidden=payload.include_hidden and user.is_curator,
    )


@app.get("/api/events/{event_code}")
def api_get_event(event_code: str, user: CurrentUser = Depends(require_reader)):
    with db_session() as conn:
        ev = conn.execute("SELECT * FROM events WHERE event_code = ?", (event_code,)).fetchone()
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
        ev_dict = dict(ev)
        if ev_dict["is_hidden"] and not user.is_curator:
            raise HTTPException(status_code=404, detail="Event not found")

        segments = [
            dict(r)
            for r in conn.execute(
                "SELECT id, seq, start_sec, end_sec, timestamp_label, clean_text FROM segments WHERE event_code = ? ORDER BY seq",
                (event_code,),
            ).fetchall()
        ]
        tags = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM event_tags WHERE event_code = ? ORDER BY is_pinned DESC, status ASC, timestamp_sec ASC, id ASC",
                (event_code,),
            ).fetchall()
        ]
        taxonomy = [
            dict(r)
            for r in conn.execute(
                "SELECT slug, label, category FROM taxonomy_tags WHERE status = 'active' ORDER BY label"
            ).fetchall()
        ]

    try:
        chapters = json.loads(ev_dict.get("chapters_json") or "[]")
    except json.JSONDecodeError:
        chapters = []

    display_title = (
        (ev_dict.get("curated_title") or "").strip()
        or (ev_dict.get("ai_title") or "").strip()
        or (ev_dict.get("meeting_title") or "").strip()
        or event_code
    )
    video_streamable = bool(
        ev_dict.get("video_drive_id")
        and not (ev_dict.get("video_mime") or "").startswith("application/vnd.google-apps.")
    )
    audio_streamable = bool(
        ev_dict.get("audio_drive_id")
        and not (ev_dict.get("audio_mime") or "").startswith("application/vnd.google-apps.")
    )

    return {
        "event": {
            **ev_dict,
            "display_title": display_title,
            "chapters": chapters,
            "video_streamable": video_streamable,
            "audio_streamable": audio_streamable,
            "video_drive_url": (
                f"https://drive.google.com/file/d/{ev_dict['video_drive_id']}/view"
                if ev_dict.get("video_drive_id")
                else None
            ),
        },
        "segments": segments,
        "tags": tags,
        "taxonomy": taxonomy,
    }


@app.api_route("/api/media/{event_code}/{media_type}", methods=["GET", "HEAD"])
async def api_stream_media(
    event_code: str,
    media_type: str,
    request: Request,
    user: CurrentUser = Depends(require_reader),
):
    if media_type not in ("video", "audio"):
        raise HTTPException(status_code=400, detail="media_type must be 'video' or 'audio'")
    with db_session() as conn:
        ev = conn.execute("SELECT * FROM events WHERE event_code = ?", (event_code,)).fetchone()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")
    if ev["is_hidden"] and not user.is_curator:
        raise HTTPException(status_code=404, detail="Event not found")

    if media_type == "video":
        file_id = ev["video_drive_id"]
        mime = ev["video_mime"] or "video/mp4"
        size = int(ev["video_size"] or 0)
    else:
        file_id = ev["audio_drive_id"]
        mime = ev["audio_mime"] or "audio/mp4"
        size = int(ev["audio_size"] or 0)

    return await stream_drive_media(request, file_id, mime, size)


class AddEventTagPayload(BaseModel):
    tag_slug: str | None = None
    tag_label: str = Field(min_length=1, max_length=80)
    timestamp_sec: int | None = Field(default=None, ge=0)
    note: str = Field(default="", max_length=300)


@app.post("/api/events/{event_code}/tags")
def api_add_event_tag(
    event_code: str,
    payload: AddEventTagPayload,
    user: CurrentUser = Depends(require_reader),
):
    now = utc_now()
    with db_session() as conn:
        ev = conn.execute("SELECT event_code FROM events WHERE event_code = ?", (event_code,)).fetchone()
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")

        slug = _slugify(payload.tag_slug or payload.tag_label)
        tax = conn.execute(
            "SELECT slug, label FROM taxonomy_tags WHERE slug = ? AND status = 'active'", (slug,)
        ).fetchone()
        if tax:
            slug = tax["slug"]
            label = tax["label"]
            status = "approved"
        else:
            label = payload.tag_label.strip()
            # Curators/Admins approve immediately; Reader free-form tags enter curator review
            status = "approved" if user.is_curator else "pending"

        is_pinned = 1 if user.is_curator else 0
        cur = conn.execute(
            """
            INSERT INTO event_tags (
                event_code, tag_slug, tag_label, timestamp_sec,
                source, status, is_pinned, note, created_by, created_at
            ) VALUES (?, ?, ?, ?, 'human', ?, ?, ?, ?, ?)
            """,
            (
                event_code,
                slug,
                label,
                payload.timestamp_sec,
                status,
                is_pinned,
                payload.note.strip(),
                user.email,
                now,
            ),
        )
        tag_id = cur.lastrowid

    if status == "approved":
        search_service.reindex_event(event_code)

    return {"id": tag_id, "tag_slug": slug, "tag_label": label, "status": status}


class KeywordRequestPayload(BaseModel):
    keyword: str = Field(min_length=2, max_length=120)
    notes: str = Field(default="", max_length=500)
    event_code: str | None = None


@app.post("/api/keyword-requests")
def api_create_keyword_request(
    payload: KeywordRequestPayload,
    user: CurrentUser = Depends(require_reader),
):
    now = utc_now()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO keyword_requests (keyword, notes, event_code, requested_by, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (
                payload.keyword.strip(),
                payload.notes.strip(),
                payload.event_code,
                user.email,
                now,
            ),
        )
        req_id = cur.lastrowid
    return {"id": req_id, "status": "pending"}


@app.get("/api/keyword-requests")
def api_list_keyword_requests(
    status: str = Query(default=""),
    user: CurrentUser = Depends(require_reader),
):
    with db_session() as conn:
        where = []
        params: list[Any] = []
        if not user.is_curator:
            where.append("requested_by = ?")
            params.append(user.email)
        if status:
            where.append("status = ?")
            params.append(status)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(
            f"SELECT * FROM keyword_requests {clause} ORDER BY created_at DESC LIMIT 200",
            params,
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Curator+ APIs (Edit Event Metadata, Review Tags, Taxonomy, Glossary, LLM)
# ---------------------------------------------------------------------------


class UpdateEventPayload(BaseModel):
    curated_title: str | None = None
    summary: str | None = None
    description: str | None = None
    curator_notes: str | None = None
    is_hidden: bool | None = None


@app.patch("/api/events/{event_code}")
def api_update_event(
    event_code: str,
    payload: UpdateEventPayload,
    user: CurrentUser = Depends(require_curator),
):
    updates = []
    params: list[Any] = []
    if payload.curated_title is not None:
        updates.append("curated_title = ?")
        params.append(payload.curated_title.strip())
    if payload.summary is not None:
        updates.append("summary = ?")
        params.append(payload.summary.strip())
    if payload.description is not None:
        updates.append("description = ?")
        params.append(payload.description.strip())
    if payload.curator_notes is not None:
        updates.append("curator_notes = ?")
        params.append(payload.curator_notes.strip())
    if payload.is_hidden is not None:
        updates.append("is_hidden = ?")
        params.append(1 if payload.is_hidden else 0)
    if not updates:
        return {"updated": False}
    updates.append("updated_at = ?")
    params.append(utc_now())
    params.append(event_code)

    with db_session() as conn:
        res = conn.execute(f"UPDATE events SET {', '.join(updates)} WHERE event_code = ?", params)
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Event not found")
    search_service.reindex_event(event_code)
    return {"updated": True}


@app.get("/api/curator/pending-tags")
def api_pending_tags(user: CurrentUser = Depends(require_curator)):
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT et.*, e.event_date, e.meeting_title, e.curated_title
            FROM event_tags et
            JOIN events e ON e.event_code = et.event_code
            WHERE et.status = 'pending'
            ORDER BY et.created_at DESC
            LIMIT 200
            """
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


class UpdateEventTagPayload(BaseModel):
    status: str | None = None  # 'approved' | 'pending'
    is_pinned: bool | None = None


@app.patch("/api/event-tags/{tag_id}")
def api_update_event_tag(
    tag_id: int,
    payload: UpdateEventTagPayload,
    user: CurrentUser = Depends(require_curator),
):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM event_tags WHERE id = ?", (tag_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tag not found")
        new_status = payload.status if payload.status in ("approved", "pending") else row["status"]
        new_pinned = (
            (1 if payload.is_pinned else 0) if payload.is_pinned is not None else row["is_pinned"]
        )
        conn.execute(
            "UPDATE event_tags SET status = ?, is_pinned = ? WHERE id = ?",
            (new_status, new_pinned, tag_id),
        )
        event_code = row["event_code"]
    search_service.reindex_event(event_code)
    return {"id": tag_id, "status": new_status, "is_pinned": bool(new_pinned)}


@app.delete("/api/event-tags/{tag_id}")
def api_delete_event_tag(tag_id: int, user: CurrentUser = Depends(require_curator)):
    with db_session() as conn:
        row = conn.execute("SELECT event_code FROM event_tags WHERE id = ?", (tag_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tag not found")
        event_code = row["event_code"]
        conn.execute("DELETE FROM event_tags WHERE id = ?", (tag_id,))
    search_service.reindex_event(event_code)
    return {"deleted": True}


class TaxonomyPayload(BaseModel):
    label: str = Field(min_length=2, max_length=80)
    slug: str | None = None
    category: str = Field(default="topic", max_length=40)
    description: str = Field(default="", max_length=400)


@app.get("/api/taxonomy")
def api_list_taxonomy(user: CurrentUser = Depends(require_reader)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM taxonomy_tags ORDER BY status ASC, label ASC").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.post("/api/taxonomy")
def api_create_taxonomy(payload: TaxonomyPayload, user: CurrentUser = Depends(require_curator)):
    slug = _slugify(payload.slug or payload.label)
    now = utc_now()
    with db_session() as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO taxonomy_tags (slug, label, category, description, status, created_by, created_at)
                VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                (slug, payload.label.strip(), payload.category.strip(), payload.description.strip(), user.email, now),
            )
            tag_id = cur.lastrowid
        except Exception:
            raise HTTPException(status_code=409, detail=f"Taxonomy tag '{slug}' already exists")
    return {"id": tag_id, "slug": slug, "label": payload.label.strip()}


class TaxonomyPatchPayload(BaseModel):
    label: str | None = None
    category: str | None = None
    description: str | None = None
    status: str | None = None


@app.patch("/api/taxonomy/{tag_id}")
def api_update_taxonomy(
    tag_id: int, payload: TaxonomyPatchPayload, user: CurrentUser = Depends(require_curator)
):
    updates, params = [], []
    if payload.label is not None:
        updates.append("label = ?")
        params.append(payload.label.strip())
    if payload.category is not None:
        updates.append("category = ?")
        params.append(payload.category.strip())
    if payload.description is not None:
        updates.append("description = ?")
        params.append(payload.description.strip())
    if payload.status in ("active", "archived"):
        updates.append("status = ?")
        params.append(payload.status)
    if not updates:
        return {"updated": False}
    params.append(tag_id)
    with db_session() as conn:
        res = conn.execute(f"UPDATE taxonomy_tags SET {', '.join(updates)} WHERE id = ?", params)
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Taxonomy tag not found")
    return {"updated": True}


class PromoteKeywordPayload(BaseModel):
    label: str | None = None
    category: str = "topic"
    description: str = ""
    glossary_variants: list[str] = Field(default_factory=list)


@app.post("/api/keyword-requests/{req_id}/promote")
def api_promote_keyword_request(
    req_id: int,
    payload: PromoteKeywordPayload,
    user: CurrentUser = Depends(require_curator),
):
    now = utc_now()
    with db_session() as conn:
        req = conn.execute("SELECT * FROM keyword_requests WHERE id = ?", (req_id,)).fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Keyword request not found")
        label = (payload.label or req["keyword"]).strip()
        slug = _slugify(label)
        conn.execute(
            """
            INSERT OR IGNORE INTO taxonomy_tags (slug, label, category, description, status, created_by, created_at)
            VALUES (?, ?, ?, ?, 'active', ?, ?)
            """,
            (slug, label, payload.category, payload.description or req["notes"] or "", user.email, now),
        )
        conn.execute(
            """
            UPDATE keyword_requests
            SET status = 'promoted', promoted_tag_slug = ?, reviewed_by = ?, reviewed_at = ?
            WHERE id = ?
            """,
            (slug, user.email, now, req_id),
        )
        if payload.glossary_variants:
            canonical = label.lower()
            variants = [v.strip().lower() for v in payload.glossary_variants if v.strip()]
            conn.execute(
                """
                INSERT INTO glossary_terms (canonical, variants_json, language_hint, notes, updated_by, updated_at)
                VALUES (?, ?, 'multilingual', ?, ?, ?)
                ON CONFLICT(canonical) DO UPDATE SET variants_json = excluded.variants_json, updated_by = excluded.updated_by, updated_at = excluded.updated_at
                """,
                (canonical, json.dumps(variants, ensure_ascii=False), payload.description, user.email, now),
            )

    if payload.glossary_variants:
        search_service.sync_synonyms()
    return {"promoted": True, "slug": slug, "label": label}


@app.post("/api/keyword-requests/{req_id}/dismiss")
def api_dismiss_keyword_request(req_id: int, user: CurrentUser = Depends(require_curator)):
    with db_session() as conn:
        res = conn.execute(
            "UPDATE keyword_requests SET status = 'dismissed', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
            (user.email, utc_now(), req_id),
        )
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Keyword request not found")
    return {"dismissed": True}


class GlossaryPayload(BaseModel):
    canonical: str = Field(min_length=1, max_length=100)
    variants: list[str] = Field(default_factory=list)
    language_hint: str = Field(default="sanskrit", max_length=40)
    notes: str = Field(default="", max_length=400)


@app.get("/api/glossary")
def api_list_glossary(user: CurrentUser = Depends(require_reader)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM glossary_terms ORDER BY canonical ASC").fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["variants"] = json.loads(d.pop("variants_json") or "[]")
        items.append(d)
    return {"items": items}


@app.post("/api/glossary")
def api_upsert_glossary(payload: GlossaryPayload, user: CurrentUser = Depends(require_curator)):
    canonical = payload.canonical.strip().lower()
    variants = list(dict.fromkeys(v.strip().lower() for v in payload.variants if v.strip()))
    now = utc_now()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO glossary_terms (canonical, variants_json, language_hint, notes, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(canonical) DO UPDATE SET
                variants_json = excluded.variants_json,
                language_hint = excluded.language_hint,
                notes = excluded.notes,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (canonical, json.dumps(variants, ensure_ascii=False), payload.language_hint, payload.notes, user.email, now),
        )
    synced = search_service.sync_synonyms()
    return {"canonical": canonical, "variants": variants, "synonyms_synced": synced}


@app.delete("/api/glossary/{term_id}")
def api_delete_glossary(term_id: int, user: CurrentUser = Depends(require_curator)):
    with db_session() as conn:
        res = conn.execute("DELETE FROM glossary_terms WHERE id = ?", (term_id,))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Glossary term not found")
    search_service.sync_synonyms()
    return {"deleted": True}


class ClassifyPayload(BaseModel):
    scope: str = Field(default="unclassified")  # 'event' | 'unclassified' | 'all'
    event_code: str | None = None
    model: str | None = None


@app.post("/api/classify")
def api_trigger_classify(
    payload: ClassifyPayload,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(require_curator),
):
    if payload.scope not in ("event", "unclassified", "all"):
        raise HTTPException(status_code=400, detail="scope must be 'event', 'unclassified', or 'all'")
    if payload.scope == "event" and not payload.event_code:
        raise HTTPException(status_code=400, detail="event_code required when scope='event'")
    background_tasks.add_task(
        run_classification_job,
        user.email,
        payload.scope,
        payload.event_code,
        payload.model,
    )
    return {"queued": True, "scope": payload.scope, "event_code": payload.event_code}


@app.get("/api/classify/jobs")
def api_list_classify_jobs(user: CurrentUser = Depends(require_curator)):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM classification_jobs ORDER BY id DESC LIMIT 30"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Admin-Only APIs (User Roles, Google Drive Sync, Search Reindex)
# ---------------------------------------------------------------------------


@app.get("/api/admin/users")
def api_admin_list_users(user: CurrentUser = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY role ASC, email ASC").fetchall()
    return {"items": [dict(r) for r in rows]}


class UserRolePayload(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    role: str = Field(pattern="^(admin|curator|reader|none)$")
    name: str = ""


@app.post("/api/admin/users")
def api_admin_upsert_user(payload: UserRolePayload, user: CurrentUser = Depends(require_admin)):
    email = payload.email.strip().lower()
    if email == user.email and payload.role != "admin":
        raise HTTPException(status_code=400, detail="You cannot demote your own admin account")
    now = utc_now()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO users (email, name, role, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(email) DO UPDATE SET
                role = excluded.role,
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE users.name END
            """,
            (email, payload.name.strip(), payload.role, now),
        )
    return {"email": email, "role": payload.role}


class SyncPayload(BaseModel):
    force_reparse: bool = False


@app.post("/api/admin/sync")
def api_admin_sync(
    payload: SyncPayload,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(require_admin),
):
    background_tasks.add_task(sync_from_drive, user.email, payload.force_reparse, True)
    return {"queued": True}


@app.post("/api/admin/reindex")
def api_admin_reindex(user: CurrentUser = Depends(require_admin)):
    ok = search_service.reindex_all()
    if not ok:
        return JSONResponse(
            status_code=503,
            content={"reindexed": False, "detail": "Meilisearch is unreachable"},
        )
    return {"reindexed": True}


@app.get("/api/admin/sync-jobs")
def api_admin_sync_jobs(user: CurrentUser = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM sync_jobs ORDER BY id DESC LIMIT 30").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/api/admin/embeddings-status")
def api_admin_embeddings_status(user: CurrentUser = Depends(require_admin)):
    return embedding_service.get_stats()


@app.post("/api/admin/embed")
def api_admin_embed(
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(require_admin),
):
    if not embedding_service.enabled:
        raise HTTPException(status_code=400, detail="Embeddings are disabled (EMBEDDING_PROVIDER=none).")
    background_tasks.add_task(embedding_service.embed_all_missing, 32, True)
    return {"queued": True, "model": embedding_service.model}
