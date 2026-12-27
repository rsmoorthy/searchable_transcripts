"""Meilisearch hybrid (keyword + vector) indexing, dynamic multilingual synonyms, and search."""

from __future__ import annotations

import datetime
import json
import logging
import re
import time
import unicodedata
from typing import Any

import httpx

from app.config import settings
from app.db import db_session
from app.embedding_service import embedding_service

logger = logging.getLogger(__name__)

SEGMENTS_INDEX = "segments"
EVENTS_INDEX = "events"
EMBEDDER_NAME = "qwen3"


def _date_to_ts(date_str: str | None) -> int:
    if not date_str:
        return 0
    try:
        dt = datetime.datetime.strptime(date_str[:10], "%Y-%m-%d").replace(
            tzinfo=datetime.timezone.utc
        )
        return int(dt.timestamp())
    except ValueError:
        return 0


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _display_title(row: dict[str, Any]) -> str:
    return (
        (row.get("curated_title") or "").strip()
        or (row.get("ai_title") or "").strip()
        or (row.get("meeting_title") or "").strip()
        or row["event_code"]
    )


class SearchService:
    def __init__(self) -> None:
        self.base_url = settings.meili_url
        self.api_key = settings.meili_master_key

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def is_healthy(self) -> bool:
        try:
            r = httpx.get(f"{self.base_url}/health", timeout=2.0)
            return r.status_code == 200
        except Exception:
            return False

    def _wait_task(self, client: httpx.Client, task_uid: int | None) -> None:
        if task_uid is None:
            return
        for _ in range(300):
            r = client.get(f"{self.base_url}/tasks/{task_uid}", headers=self._headers())
            if r.status_code != 200:
                return
            status = r.json().get("status")
            if status in ("succeeded", "failed", "canceled"):
                if status != "succeeded":
                    logger.warning(
                        "Meilisearch task %s ended with status %s: %s",
                        task_uid,
                        status,
                        r.text[:400],
                    )
                return
            time.sleep(0.2)

    def _build_synonyms_map(self) -> dict[str, list[str]]:
        synonyms: dict[str, list[str]] = {}
        with db_session() as conn:
            rows = conn.execute("SELECT canonical, variants_json FROM glossary_terms").fetchall()
        for row in rows:
            canonical = (row["canonical"] or "").strip().lower()
            try:
                variants = [
                    str(v).strip().lower()
                    for v in json.loads(row["variants_json"] or "[]")
                    if str(v).strip()
                ]
            except json.JSONDecodeError:
                variants = []
            group = list(dict.fromkeys([t for t in [canonical, *variants] if t]))
            if len(group) < 2:
                continue
            for term in group:
                others = [o for o in group if o != term]
                existing = synonyms.get(term, [])
                synonyms[term] = list(dict.fromkeys([*existing, *others]))
        return synonyms

    def configure_indexes(self, vector_dim: int | None = None) -> bool:
        if not self.is_healthy():
            return False
        synonyms = self._build_synonyms_map()
        embedders_cfg: dict[str, Any] = {}
        if embedding_service.enabled and (vector_dim or embedding_service.dimensions) > 0:
            embedders_cfg = {
                EMBEDDER_NAME: {
                    "source": "userProvided",
                    "dimensions": int(vector_dim or embedding_service.dimensions),
                }
            }

        try:
            with httpx.Client(timeout=30.0) as client:
                if embedders_cfg:
                    # Enable vectorStore on Meilisearch v1.12 (harmless if already enabled/built-in)
                    try:
                        client.patch(
                            f"{self.base_url}/experimental-features",
                            headers=self._headers(),
                            json={"vectorStore": True},
                        )
                    except Exception:
                        pass

                for uid, pk in ((EVENTS_INDEX, "event_code"), (SEGMENTS_INDEX, "id")):
                    r = client.post(
                        f"{self.base_url}/indexes",
                        headers=self._headers(),
                        json={"uid": uid, "primaryKey": pk},
                    )
                    if r.status_code in (200, 202):
                        self._wait_task(client, r.json().get("taskUid"))

                ev_settings: dict[str, Any] = {
                    "searchableAttributes": [
                        "display_title",
                        "meeting_title",
                        "description",
                        "curator_notes",
                        "summary",
                        "tags_text",
                        "notes",
                        "event_code",
                    ],
                    "filterableAttributes": [
                        "session_type",
                        "date_ts",
                        "event_date",
                        "tag_slugs",
                        "is_hidden",
                        "has_video",
                        "has_audio",
                        "meeting_title",
                    ],
                    "sortableAttributes": ["date_ts", "duration_min"],
                    "synonyms": synonyms,
                }
                seg_settings: dict[str, Any] = {
                    "searchableAttributes": [
                        "clean_text",
                        "tags_text",
                    ],
                    "filterableAttributes": [
                        "event_code",
                        "session_type",
                        "date_ts",
                        "event_date",
                        "tag_slugs",
                        "is_hidden",
                        "has_video",
                        "has_audio",
                        "meeting_title",
                    ],
                    "sortableAttributes": ["date_ts", "start_sec"],
                    "synonyms": synonyms,
                }
                if embedders_cfg:
                    ev_settings["embedders"] = embedders_cfg
                    seg_settings["embedders"] = embedders_cfg

                r1 = client.patch(
                    f"{self.base_url}/indexes/{EVENTS_INDEX}/settings",
                    headers=self._headers(),
                    json=ev_settings,
                )
                if r1.status_code in (200, 202):
                    self._wait_task(client, r1.json().get("taskUid"))

                r2 = client.patch(
                    f"{self.base_url}/indexes/{SEGMENTS_INDEX}/settings",
                    headers=self._headers(),
                    json=seg_settings,
                )
                if r2.status_code in (200, 202):
                    self._wait_task(client, r2.json().get("taskUid"))
            return True
        except Exception as exc:
            logger.warning("Failed to configure Meilisearch indexes: %s", exc)
            return False

    def sync_synonyms(self) -> bool:
        if not self.is_healthy():
            return False
        synonyms = self._build_synonyms_map()
        try:
            with httpx.Client(timeout=15.0) as client:
                for uid in (EVENTS_INDEX, SEGMENTS_INDEX):
                    r = client.put(
                        f"{self.base_url}/indexes/{uid}/settings/synonyms",
                        headers=self._headers(),
                        json=synonyms,
                    )
                    if r.status_code in (200, 202):
                        self._wait_task(client, r.json().get("taskUid"))
            return True
        except Exception as exc:
            logger.warning("Failed syncing synonyms to Meilisearch: %s", exc)
            return False

    def _load_event_tags_map(self, conn) -> dict[str, list[dict[str, str]]]:
        rows = conn.execute(
            "SELECT event_code, tag_slug, tag_label FROM event_tags WHERE status = 'approved'"
        ).fetchall()
        tags_map: dict[str, list[dict[str, str]]] = {}
        for r in rows:
            tags_map.setdefault(r["event_code"], []).append(
                {"slug": r["tag_slug"], "label": r["tag_label"]}
            )
        return tags_map

    def reindex_event(self, event_code: str) -> bool:
        if not self.is_healthy():
            return False
        # Incrementally ensure event/segment embeddings exist if Ollama is reachable
        if embedding_service.enabled:
            try:
                embedding_service.embed_event(event_code)
            except Exception as exc:
                logger.warning("Skipping vector update for %s: %s", event_code, exc)

        vectors = embedding_service.load_vectors_for_event(event_code) if embedding_service.enabled else {}

        with db_session() as conn:
            ev = conn.execute("SELECT * FROM events WHERE event_code = ?", (event_code,)).fetchone()
            if not ev:
                return False
            ev_dict = dict(ev)
            tags = conn.execute(
                "SELECT tag_slug, tag_label FROM event_tags WHERE event_code = ? AND status = 'approved'",
                (event_code,),
            ).fetchall()
            segs = conn.execute(
                "SELECT * FROM segments WHERE event_code = ? ORDER BY seq",
                (event_code,),
            ).fetchall()

        tag_slugs = list(dict.fromkeys(t["tag_slug"] for t in tags))
        tag_labels = list(dict.fromkeys(t["tag_label"] for t in tags))
        tags_text = " ".join(tag_labels)
        dtitle = _display_title(ev_dict)
        date_ts = _date_to_ts(ev_dict.get("event_date"))

        event_doc: dict[str, Any] = {
            "event_code": event_code,
            "event_date": ev_dict.get("event_date") or "",
            "date_ts": date_ts,
            "duration_min": ev_dict.get("duration_min") or 0,
            "session_type": ev_dict.get("session_type") or "",
            "meeting_title": ev_dict.get("meeting_title") or "",
            "display_title": dtitle,
            "summary": ev_dict.get("summary") or "",
            "description": ev_dict.get("description") or "",
            "curator_notes": ev_dict.get("curator_notes") or "",
            "notes": ev_dict.get("notes") or "",
            "tag_slugs": tag_slugs,
            "tag_labels": tag_labels,
            "tags_text": tags_text,
            "word_count": ev_dict.get("word_count") or 0,
            "has_video": bool(ev_dict.get("video_drive_id")),
            "has_audio": bool(ev_dict.get("audio_drive_id")),
            "has_timestamps": bool(ev_dict.get("has_timestamps")),
            "is_hidden": bool(ev_dict.get("is_hidden")),
        }
        if embedding_service.enabled:
            ev_vec = vectors.get(f"evt:{event_code}")
            event_doc["_vectors"] = {EMBEDDER_NAME: ev_vec if ev_vec else None}

        seg_docs = []
        for s in segs:
            seg_id = f"{event_code}__{s['seq']}"
            sdoc: dict[str, Any] = {
                "id": seg_id,
                "event_code": event_code,
                "seq": s["seq"],
                "start_sec": s["start_sec"],
                "timestamp_label": s["timestamp_label"],
                "clean_text": s["clean_text"],
                "event_date": ev_dict.get("event_date") or "",
                "date_ts": date_ts,
                "session_type": ev_dict.get("session_type") or "",
                "meeting_title": ev_dict.get("meeting_title") or "",
                "display_title": dtitle,
                "description": ev_dict.get("description") or "",
                "tag_slugs": tag_slugs,
                "tag_labels": tag_labels,
                "tags_text": tags_text,
                "has_video": bool(ev_dict.get("video_drive_id")),
                "has_audio": bool(ev_dict.get("audio_drive_id")),
                "is_hidden": bool(ev_dict.get("is_hidden")),
            }
            if embedding_service.enabled:
                s_vec = vectors.get(f"seg:{seg_id}")
                sdoc["_vectors"] = {EMBEDDER_NAME: s_vec if s_vec else None}
            seg_docs.append(sdoc)

        try:
            with httpx.Client(timeout=45.0) as client:
                r1 = client.post(
                    f"{self.base_url}/indexes/{EVENTS_INDEX}/documents",
                    headers=self._headers(),
                    json=[event_doc],
                )
                if r1.status_code in (200, 202):
                    self._wait_task(client, r1.json().get("taskUid"))
                if seg_docs:
                    for i in range(0, len(seg_docs), 150):
                        r2 = client.post(
                            f"{self.base_url}/indexes/{SEGMENTS_INDEX}/documents",
                            headers=self._headers(),
                            json=seg_docs[i : i + 150],
                        )
                        if r2.status_code in (200, 202):
                            self._wait_task(client, r2.json().get("taskUid"))
            return True
        except Exception as exc:
            logger.warning("Meilisearch reindex_event(%s) failed: %s", event_code, exc)
            return False

    def reindex_all(self) -> bool:
        vectors, detected_dim = (
            embedding_service.load_all_vectors()
            if embedding_service.enabled
            else ({}, embedding_service.dimensions)
        )
        if not self.configure_indexes(vector_dim=detected_dim):
            return False

        with db_session() as conn:
            events = [
                dict(r)
                for r in conn.execute("SELECT * FROM events ORDER BY event_date DESC").fetchall()
            ]
            tags_map = self._load_event_tags_map(conn)
            segments = conn.execute("SELECT * FROM segments ORDER BY event_code, seq").fetchall()

        event_docs = []
        event_lookup: dict[str, dict[str, Any]] = {}
        for ev in events:
            code = ev["event_code"]
            tlist = tags_map.get(code, [])
            tag_slugs = list(dict.fromkeys(t["slug"] for t in tlist))
            tag_labels = list(dict.fromkeys(t["label"] for t in tlist))
            dtitle = _display_title(ev)
            date_ts = _date_to_ts(ev.get("event_date"))
            doc: dict[str, Any] = {
                "event_code": code,
                "event_date": ev.get("event_date") or "",
                "date_ts": date_ts,
                "duration_min": ev.get("duration_min") or 0,
                "session_type": ev.get("session_type") or "",
                "meeting_title": ev.get("meeting_title") or "",
                "display_title": dtitle,
                "summary": ev.get("summary") or "",
                "description": ev.get("description") or "",
                "curator_notes": ev.get("curator_notes") or "",
                "notes": ev.get("notes") or "",
                "tag_slugs": tag_slugs,
                "tag_labels": tag_labels,
                "tags_text": " ".join(tag_labels),
                "word_count": ev.get("word_count") or 0,
                "has_video": bool(ev.get("video_drive_id")),
                "has_audio": bool(ev.get("audio_drive_id")),
                "has_timestamps": bool(ev.get("has_timestamps")),
                "is_hidden": bool(ev.get("is_hidden")),
            }
            if embedding_service.enabled:
                ev_vec = vectors.get(f"evt:{code}")
                doc["_vectors"] = {EMBEDDER_NAME: ev_vec if ev_vec else None}
            event_docs.append(doc)
            event_lookup[code] = doc

        seg_docs = []
        for s in segments:
            ev_doc = event_lookup.get(s["event_code"])
            if not ev_doc:
                continue
            seg_id = f"{s['event_code']}__{s['seq']}"
            sdoc: dict[str, Any] = {
                "id": seg_id,
                "event_code": s["event_code"],
                "seq": s["seq"],
                "start_sec": s["start_sec"],
                "timestamp_label": s["timestamp_label"],
                "clean_text": s["clean_text"],
                "event_date": ev_doc["event_date"],
                "date_ts": ev_doc["date_ts"],
                "session_type": ev_doc["session_type"],
                "meeting_title": ev_doc["meeting_title"],
                "display_title": ev_doc["display_title"],
                "description": ev_doc["description"],
                "tag_slugs": ev_doc["tag_slugs"],
                "tag_labels": ev_doc["tag_labels"],
                "tags_text": ev_doc["tags_text"],
                "has_video": ev_doc["has_video"],
                "has_audio": ev_doc["has_audio"],
                "is_hidden": ev_doc["is_hidden"],
            }
            if embedding_service.enabled:
                s_vec = vectors.get(f"seg:{seg_id}")
                sdoc["_vectors"] = {EMBEDDER_NAME: s_vec if s_vec else None}
            seg_docs.append(sdoc)

        try:
            with httpx.Client(timeout=60.0) as client:
                for uid in (EVENTS_INDEX, SEGMENTS_INDEX):
                    r_del = client.delete(
                        f"{self.base_url}/indexes/{uid}/documents", headers=self._headers()
                    )
                    if r_del.status_code in (200, 202):
                        self._wait_task(client, r_del.json().get("taskUid"))

                if event_docs:
                    for i in range(0, len(event_docs), 100):
                        r1 = client.post(
                            f"{self.base_url}/indexes/{EVENTS_INDEX}/documents",
                            headers=self._headers(),
                            json=event_docs[i : i + 100],
                        )
                        if r1.status_code in (200, 202):
                            self._wait_task(client, r1.json().get("taskUid"))

                batch_size = 150 if vectors else 1000
                for i in range(0, len(seg_docs), batch_size):
                    r2 = client.post(
                        f"{self.base_url}/indexes/{SEGMENTS_INDEX}/documents",
                        headers=self._headers(),
                        json=seg_docs[i : i + batch_size],
                    )
                    if r2.status_code in (200, 202):
                        self._wait_task(client, r2.json().get("taskUid"))
            return True
        except Exception as exc:
            logger.warning("Meilisearch reindex_all failed: %s", exc)
            return False

    def search(
        self,
        q: str = "",
        session_type: str = "",
        tag: str = "",
        date_from: str = "",
        date_to: str = "",
        include_hidden: bool = False,
        limit: int = 30,
        offset: int = 0,
        search_mode: str = "hybrid",
        semantic_ratio: float | None = None,
    ) -> dict[str, Any]:
        q_clean = (q or "").strip()
        if self.is_healthy():
            try:
                return self._search_meili(
                    q_clean,
                    session_type,
                    tag,
                    date_from,
                    date_to,
                    include_hidden,
                    limit,
                    offset,
                    search_mode,
                    semantic_ratio,
                )
            except Exception as exc:
                logger.warning("Meilisearch query failed, using SQLite fallback: %s", exc)

        return self._search_sqlite_fallback(
            q_clean, session_type, tag, date_from, date_to, include_hidden, limit, offset
        )

    def search_events_hybrid(
        self,
        q: str,
        session_type: str = "",
        tag: str = "",
        date_from: str = "",
        date_to: str = "",
        include_hidden: bool = False,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Retrieve top relevant event-level summaries using hybrid search for Q&A."""
        if not self.is_healthy() or not q.strip():
            return []
        filters = self._build_meili_filters(session_type, tag, date_from, date_to, include_hidden)
        payload: dict[str, Any] = {
            "q": q.strip(),
            "filter": filters,
            "matchingStrategy": "frequency",
            "limit": limit,
        }
        q_vec = embedding_service.embed_query(q)
        if q_vec:
            payload["vector"] = q_vec
            payload["hybrid"] = {"embedder": EMBEDDER_NAME, "semanticRatio": 0.65}
        try:
            with httpx.Client(timeout=10.0) as client:
                r = client.post(
                    f"{self.base_url}/indexes/{EVENTS_INDEX}/search",
                    headers=self._headers(),
                    json=payload,
                )
                if r.status_code == 400 and "hybrid" in payload:
                    payload.pop("hybrid", None)
                    payload.pop("vector", None)
                    r = client.post(
                        f"{self.base_url}/indexes/{EVENTS_INDEX}/search",
                        headers=self._headers(),
                        json=payload,
                    )
                r.raise_for_status()
                return r.json().get("hits", [])
        except Exception as exc:
            logger.warning("Event hybrid search failed: %s", exc)
            return []

    def _build_meili_filters(
        self,
        session_type: str,
        tag: str,
        date_from: str,
        date_to: str,
        include_hidden: bool,
    ) -> list[str]:
        filters: list[str] = []
        if not include_hidden:
            filters.append("is_hidden = false")
        if session_type:
            safe = session_type.replace('"', '\\"')
            filters.append(f'session_type = "{safe}"')
        if tag:
            safe = tag.replace('"', '\\"')
            filters.append(f'tag_slugs = "{safe}"')
        if date_from:
            filters.append(f"date_ts >= {_date_to_ts(date_from)}")
        if date_to:
            filters.append(f"date_ts <= {_date_to_ts(date_to)}")
        return filters

    def _search_meili(
        self,
        q: str,
        session_type: str,
        tag: str,
        date_from: str,
        date_to: str,
        include_hidden: bool,
        limit: int,
        offset: int,
        search_mode: str = "hybrid",
        semantic_ratio: float | None = None,
    ) -> dict[str, Any]:
        filters = self._build_meili_filters(session_type, tag, date_from, date_to, include_hidden)
        with httpx.Client(timeout=15.0) as client:
            if q:
                payload: dict[str, Any] = {
                    "q": q,
                    "filter": filters,
                    "matchingStrategy": "frequency",
                    "limit": limit,
                    "offset": offset,
                    "attributesToCrop": ["clean_text"],
                    "cropLength": 42,
                    "attributesToHighlight": ["clean_text", "display_title", "description"],
                    "highlightPreTag": "<mark>",
                    "highlightPostTag": "</mark>",
                    "facets": ["session_type", "tag_slugs"],
                }
                engine_label = "meilisearch"
                use_vectors = search_mode in ("hybrid", "semantic") and embedding_service.enabled
                if use_vectors:
                    q_vec = embedding_service.embed_query(q)
                    if q_vec:
                        ratio = (
                            1.0
                            if search_mode == "semantic"
                            else (
                                semantic_ratio
                                if semantic_ratio is not None
                                else settings.hybrid_semantic_ratio
                            )
                        )
                        payload["vector"] = q_vec
                        payload["hybrid"] = {
                            "embedder": EMBEDDER_NAME,
                            "semanticRatio": max(0.0, min(1.0, float(ratio))),
                        }
                        engine_label = (
                            "meilisearch-semantic" if search_mode == "semantic" else "meilisearch-hybrid"
                        )

                r = client.post(
                    f"{self.base_url}/indexes/{SEGMENTS_INDEX}/search",
                    headers=self._headers(),
                    json=payload,
                )
                # If Meilisearch doesn't have embedder configured yet, retry cleanly with keyword search
                if r.status_code == 400 and "hybrid" in payload:
                    payload.pop("hybrid", None)
                    payload.pop("vector", None)
                    engine_label = "meilisearch"
                    r = client.post(
                        f"{self.base_url}/indexes/{SEGMENTS_INDEX}/search",
                        headers=self._headers(),
                        json=payload,
                    )
                r.raise_for_status()
                data = r.json()
                hits = []
                for h in data.get("hits", []):
                    fmt = h.get("_formatted") or {}
                    hits.append(
                        {
                            "kind": "segment",
                            "event_code": h["event_code"],
                            "seq": h.get("seq", 0),
                            "event_date": h.get("event_date", ""),
                            "session_type": h.get("session_type", ""),
                            "meeting_title": h.get("meeting_title", ""),
                            "display_title": h.get("display_title", h["event_code"]),
                            "display_title_hl": fmt.get("display_title", h.get("display_title", "")),
                            "start_sec": h.get("start_sec", 0),
                            "timestamp_label": h.get("timestamp_label", "00:00:00"),
                            "snippet_hl": fmt.get("clean_text", h.get("clean_text", "")[:280]),
                            "clean_text": h.get("clean_text", ""),
                            "tag_slugs": h.get("tag_slugs", []),
                            "tag_labels": h.get("tag_labels", []),
                            "has_video": h.get("has_video", False),
                            "has_audio": h.get("has_audio", False),
                        }
                    )
                return {
                    "engine": engine_label,
                    "mode": "segments",
                    "query": q,
                    "total": data.get("estimatedTotalHits", len(hits)),
                    "hits": hits,
                    "facets": data.get("facetDistribution", {}),
                }
            else:
                payload = {
                    "q": "",
                    "filter": filters,
                    "sort": ["date_ts:desc"],
                    "limit": limit,
                    "offset": offset,
                    "facets": ["session_type", "tag_slugs"],
                }
                r = client.post(
                    f"{self.base_url}/indexes/{EVENTS_INDEX}/search",
                    headers=self._headers(),
                    json=payload,
                )
                r.raise_for_status()
                data = r.json()
                hits = [
                    {
                        "kind": "event",
                        "event_code": h["event_code"],
                        "event_date": h.get("event_date", ""),
                        "duration_min": h.get("duration_min"),
                        "session_type": h.get("session_type", ""),
                        "meeting_title": h.get("meeting_title", ""),
                        "display_title": h.get("display_title", h["event_code"]),
                        "description": h.get("description") or "",
                        "curator_notes": h.get("curator_notes") or "",
                        "summary": h.get("summary") or "",
                        "tag_slugs": h.get("tag_slugs", []),
                        "tag_labels": h.get("tag_labels", []),
                        "word_count": h.get("word_count", 0),
                        "has_video": h.get("has_video", False),
                        "has_audio": h.get("has_audio", False),
                        "is_hidden": h.get("is_hidden", False),
                    }
                    for h in data.get("hits", [])
                ]
                return {
                    "engine": "meilisearch",
                    "mode": "events",
                    "query": "",
                    "total": data.get("estimatedTotalHits", len(hits)),
                    "hits": hits,
                    "facets": data.get("facetDistribution", {}),
                }

    def _search_sqlite_fallback(
        self,
        q: str,
        session_type: str,
        tag: str,
        date_from: str,
        date_to: str,
        include_hidden: bool,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Fallback search directly against SQLite (with glossary synonym expansion)."""
        with db_session() as conn:
            tags_map = self._load_event_tags_map(conn)
            where = ["1=1"]
            params: list[Any] = []
            if not include_hidden:
                where.append("e.is_hidden = 0")
            if session_type:
                where.append("e.session_type = ?")
                params.append(session_type)
            if date_from:
                where.append("e.event_date >= ?")
                params.append(date_from)
            if date_to:
                where.append("e.event_date <= ?")
                params.append(date_to)
            if tag:
                where.append(
                    "EXISTS (SELECT 1 FROM event_tags et WHERE et.event_code = e.event_code AND et.tag_slug = ? AND et.status = 'approved')"
                )
                params.append(tag)

            if not q:
                sql_where = " AND ".join(where)
                total = conn.execute(
                    f"SELECT COUNT(*) FROM events e WHERE {sql_where}", params
                ).fetchone()[0]
                rows = conn.execute(
                    f"SELECT e.* FROM events e WHERE {sql_where} ORDER BY e.event_date DESC, e.event_code DESC LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
                hits = []
                for r in rows:
                    d = dict(r)
                    tlist = tags_map.get(d["event_code"], [])
                    hits.append(
                        {
                            "kind": "event",
                            "event_code": d["event_code"],
                            "event_date": d.get("event_date") or "",
                            "duration_min": d.get("duration_min"),
                            "session_type": d.get("session_type") or "",
                            "meeting_title": d.get("meeting_title") or "",
                            "display_title": _display_title(d),
                            "description": d.get("description") or "",
                            "curator_notes": d.get("curator_notes") or "",
                            "summary": d.get("summary") or "",
                            "tag_slugs": [t["slug"] for t in tlist],
                            "tag_labels": [t["label"] for t in tlist],
                            "word_count": d.get("word_count") or 0,
                            "has_video": bool(d.get("video_drive_id")),
                            "has_audio": bool(d.get("audio_drive_id")),
                            "is_hidden": bool(d.get("is_hidden")),
                        }
                    )
                return {
                    "engine": "sqlite-fallback",
                    "mode": "events",
                    "query": "",
                    "total": total,
                    "hits": hits,
                    "facets": {},
                }

            synonyms = self._build_synonyms_map()
            q_low = _strip_accents(q.lower())
            terms = [q_low]
            if q_low in synonyms:
                terms.extend(synonyms[q_low])

            # Also expand meaningful individual words for natural-language questions in SQLite fallback
            stop_words = {
                "what", "is", "are", "was", "were", "the", "a", "an", "of", "in", "on", "to",
                "for", "and", "or", "about", "does", "do", "did", "how", "why", "who", "when",
                "where", "can", "should", "with", "from", "that", "this", "between", "say", "said",
            }
            for tok in re.findall(r"[a-z0-9]+", q_low):
                if len(tok) >= 3 and tok not in stop_words:
                    terms.append(tok)
                    if tok in synonyms:
                        terms.extend(synonyms[tok])

            like_clauses = []
            like_params: list[str] = []
            for t in dict.fromkeys(terms):
                like_clauses.append("LOWER(s.clean_text) LIKE ?")
                like_params.append(f"%{t}%")

            sql_where = " AND ".join([*where, "(" + " OR ".join(like_clauses) + ")"])
            all_params = [*params, *like_params]
            total = conn.execute(
                f"SELECT COUNT(*) FROM segments s JOIN events e ON e.event_code = s.event_code WHERE {sql_where}",
                all_params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT s.event_code, s.seq, s.start_sec, s.timestamp_label, s.clean_text,
                       e.event_date, e.session_type, e.meeting_title, e.curated_title, e.ai_title,
                       e.video_drive_id, e.audio_drive_id
                FROM segments s
                JOIN events e ON e.event_code = s.event_code
                WHERE {sql_where}
                ORDER BY e.event_date DESC, s.start_sec ASC
                LIMIT ? OFFSET ?
                """,
                [*all_params, limit, offset],
            ).fetchall()

            pattern = re.compile(
                "|".join(re.escape(t) for t in sorted(set(terms), key=len, reverse=True)),
                re.IGNORECASE,
            )
            hits = []
            for r in rows:
                d = dict(r)
                tlist = tags_map.get(d["event_code"], [])
                text = d["clean_text"]
                m = pattern.search(text)
                if m:
                    s_idx = max(0, m.start() - 100)
                    e_idx = min(len(text), m.end() + 140)
                    snippet = (
                        ("..." if s_idx > 0 else "")
                        + text[s_idx:e_idx]
                        + ("..." if e_idx < len(text) else "")
                    )
                else:
                    snippet = text[:240]
                snippet_hl = pattern.sub(lambda mm: f"<mark>{mm.group(0)}</mark>", snippet)
                dtitle = _display_title(d)
                hits.append(
                    {
                        "kind": "segment",
                        "event_code": d["event_code"],
                        "seq": d["seq"],
                        "event_date": d.get("event_date") or "",
                        "session_type": d.get("session_type") or "",
                        "meeting_title": d.get("meeting_title") or "",
                        "display_title": dtitle,
                        "display_title_hl": pattern.sub(
                            lambda mm: f"<mark>{mm.group(0)}</mark>", dtitle
                        ),
                        "start_sec": d["start_sec"],
                        "timestamp_label": d["timestamp_label"],
                        "snippet_hl": snippet_hl,
                        "clean_text": text,
                        "tag_slugs": [t["slug"] for t in tlist],
                        "tag_labels": [t["label"] for t in tlist],
                        "has_video": bool(d.get("video_drive_id")),
                        "has_audio": bool(d.get("audio_drive_id")),
                    }
                )
            return {
                "engine": "sqlite-fallback",
                "mode": "segments",
                "query": q,
                "total": total,
                "hits": hits,
                "facets": {},
            }


search_service = SearchService()
