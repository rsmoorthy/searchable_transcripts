"""Pluggable embedding service (Ollama qwen3-embedding or disabled) with compact SQLite vector cache."""

from __future__ import annotations

import array
import hashlib
import logging
from typing import Any

import httpx

from app.config import settings
from app.db import db_session, utc_now

logger = logging.getLogger(__name__)

QUERY_INSTRUCTION = (
    "Instruct: Given a seeker's search query or question about MaunaYogam spiritual talks "
    "(English, Sanskrit, Hindi, Tamil), retrieve relevant transcript excerpts.\nQuery: "
)


def pack_vector(vec: list[float]) -> bytes:
    arr = array.array("f", vec)
    return arr.tobytes()


def unpack_vector(blob: bytes) -> list[float]:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr.tolist()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _display_title(row: dict[str, Any]) -> str:
    return (
        (row.get("curated_title") or "").strip()
        or (row.get("ai_title") or "").strip()
        or (row.get("meeting_title") or "").strip()
        or row["event_code"]
    )


def format_event_passage(ev: dict[str, Any], tags_text: str = "") -> str:
    parts = [
        f"Title: {_display_title(ev)}",
        f"Session: {ev.get('session_type') or ''} ({ev.get('event_date') or ''})",
    ]
    if ev.get("description"):
        parts.append(f"Description: {ev['description']}")
    if ev.get("curator_notes"):
        parts.append(f"Curator Notes: {ev['curator_notes']}")
    if ev.get("summary"):
        parts.append(f"Summary: {ev['summary']}")
    if tags_text:
        parts.append(f"Topics: {tags_text}")
    return "\n".join(parts)


def format_segment_passage(ev: dict[str, Any], clean_text: str) -> str:
    """Use stable Drive/meeting metadata so AI title or curator edits never invalidate segment embeddings."""
    base_title = (ev.get("meeting_title") or ev.get("event_code") or "").strip()
    return f"[{base_title} | {ev.get('session_type') or ''}]\n{clean_text}"


class EmbeddingService:
    @property
    def enabled(self) -> bool:
        return settings.embedding_provider == "ollama" and bool(settings.ollama_url)

    @property
    def model(self) -> str:
        return settings.embedding_model

    @property
    def dimensions(self) -> int:
        return settings.embedding_dimensions

    def is_healthy(self) -> bool:
        if not self.enabled:
            return False
        try:
            r = httpx.get(f"{settings.ollama_url}/api/tags", timeout=2.5)
            return r.status_code == 200
        except Exception:
            return False

    def embed_texts(self, texts: list[str], is_query: bool = False) -> list[list[float]]:
        if not self.enabled or not texts:
            return []
        prepared = [f"{QUERY_INSTRUCTION}{t}" for t in texts] if is_query else texts
        payload: dict[str, Any] = {
            "model": self.model,
            "input": prepared,
            "truncate": True,
        }
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(f"{settings.ollama_url}/api/embed", json=payload)
            if resp.status_code != 200:
                raise RuntimeError(f"Ollama embed error ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
        vectors = data.get("embeddings") or []
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"Ollama returned {len(vectors)} embeddings for {len(texts)} inputs"
            )
        # Apply optional MRL truncation if configured dimensions < native dimensions
        target_dim = self.dimensions
        if target_dim > 0 and vectors and len(vectors[0]) > target_dim:
            out = []
            for v in vectors:
                sliced = v[:target_dim]
                norm = sum(x * x for x in sliced) ** 0.5
                out.append([x / norm for x in sliced] if norm > 0 else sliced)
            return out
        return vectors

    def embed_query(self, query: str) -> list[float] | None:
        if not self.enabled or not query.strip():
            return None
        try:
            vecs = self.embed_texts([query.strip()], is_query=True)
            return vecs[0] if vecs else None
        except Exception as exc:
            logger.warning("Query embedding failed (falling back to keyword search): %s", exc)
            return None

    def get_stats(self) -> dict[str, Any]:
        with db_session() as conn:
            total_segs = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
            total_evts = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            emb_segs = conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE item_type = 'segment' AND model = ?",
                (self.model,),
            ).fetchone()[0]
            emb_evts = conn.execute(
                "SELECT COUNT(*) FROM embeddings WHERE item_type = 'event' AND model = ?",
                (self.model,),
            ).fetchone()[0]
            dim_row = conn.execute(
                "SELECT dim FROM embeddings WHERE model = ? LIMIT 1", (self.model,)
            ).fetchone()
        return {
            "enabled": self.enabled,
            "healthy": self.is_healthy(),
            "provider": settings.embedding_provider,
            "model": self.model,
            "dimensions": dim_row["dim"] if dim_row else self.dimensions,
            "embedded_segments": emb_segs,
            "total_segments": total_segs,
            "embedded_events": emb_evts,
            "total_events": total_evts,
        }

    def load_vectors_for_event(self, event_code: str) -> dict[str, list[float]]:
        with db_session() as conn:
            rows = conn.execute(
                "SELECT item_key, vector_blob FROM embeddings WHERE event_code = ? AND model = ?",
                (event_code, self.model),
            ).fetchall()
        return {r["item_key"]: unpack_vector(r["vector_blob"]) for r in rows}

    def load_all_vectors(self) -> tuple[dict[str, list[float]], int]:
        """Return ({item_key: vector}, detected_dim) for current model."""
        with db_session() as conn:
            rows = conn.execute(
                "SELECT item_key, dim, vector_blob FROM embeddings WHERE model = ?",
                (self.model,),
            ).fetchall()
        if not rows:
            return {}, self.dimensions
        dim = rows[0]["dim"]
        return {r["item_key"]: unpack_vector(r["vector_blob"]) for r in rows if r["dim"] == dim}, dim

    def embed_event(self, event_code: str, batch_size: int = 24) -> int:
        """Incrementally embed missing/changed segments and event summary for one event."""
        if not self.enabled:
            return 0
        with db_session() as conn:
            ev_row = conn.execute("SELECT * FROM events WHERE event_code = ?", (event_code,)).fetchone()
            if not ev_row:
                return 0
            ev = dict(ev_row)
            tags = [
                r["tag_label"]
                for r in conn.execute(
                    "SELECT tag_label FROM event_tags WHERE event_code = ? AND status = 'approved'",
                    (event_code,),
                ).fetchall()
            ]
            segs = [
                dict(r)
                for r in conn.execute(
                    "SELECT seq, clean_text FROM segments WHERE event_code = ? ORDER BY seq",
                    (event_code,),
                ).fetchall()
            ]
            existing = {
                r["item_key"]: r["content_hash"]
                for r in conn.execute(
                    "SELECT item_key, content_hash FROM embeddings WHERE event_code = ? AND model = ?",
                    (event_code, self.model),
                ).fetchall()
            }

        todo: list[tuple[str, str, str, str]] = []  # (item_key, item_type, text, hash)

        ev_text = format_event_passage(ev, " ".join(tags))
        ev_hash = content_hash(ev_text)
        ev_key = f"evt:{event_code}"
        if existing.get(ev_key) != ev_hash:
            todo.append((ev_key, "event", ev_text, ev_hash))

        for s in segs:
            seg_text = format_segment_passage(ev, s["clean_text"])
            seg_hash = content_hash(seg_text)
            seg_key = f"seg:{event_code}__{s['seq']}"
            if existing.get(seg_key) != seg_hash:
                todo.append((seg_key, "segment", seg_text, seg_hash))

        if not todo:
            return 0

        now = utc_now()
        written = 0
        for i in range(0, len(todo), batch_size):
            batch = todo[i : i + batch_size]
            vecs = self.embed_texts([b[2] for b in batch], is_query=False)
            with db_session() as conn:
                for (key, itype, _, h), vec in zip(batch, vecs):
                    conn.execute(
                        """
                        INSERT INTO embeddings (item_key, item_type, event_code, model, dim, content_hash, vector_blob, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_key) DO UPDATE SET
                            model = excluded.model,
                            dim = excluded.dim,
                            content_hash = excluded.content_hash,
                            vector_blob = excluded.vector_blob,
                            updated_at = excluded.updated_at
                        """,
                        (key, itype, event_code, self.model, len(vec), h, pack_vector(vec), now),
                    )
                    written += 1
        return written

    def embed_all_missing(self, batch_size: int = 32, reindex_after: bool = True) -> dict[str, Any]:
        """Embed all missing/changed events and segments across the corpus."""
        if not self.enabled:
            return {"status": "disabled", "embedded": 0}
        with db_session() as conn:
            codes = [r[0] for r in conn.execute("SELECT event_code FROM events ORDER BY event_date DESC").fetchall()]

        total_embedded = 0
        failed_events: list[str] = []
        for code in codes:
            try:
                total_embedded += self.embed_event(code, batch_size=batch_size)
            except Exception as exc:
                logger.warning("Embedding failed for %s: %s", code, exc)
                failed_events.append(f"{code}: {exc}")

        reindexed = False
        if reindex_after and total_embedded > 0:
            from app.search_service import search_service

            reindexed = search_service.reindex_all()

        return {
            "status": "completed" if not failed_events else "partial",
            "model": self.model,
            "events_checked": len(codes),
            "items_embedded": total_embedded,
            "reindexed": reindexed,
            "errors": failed_events[:10],
        }


embedding_service = EmbeddingService()
