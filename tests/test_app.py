"""Automated tests for parser, RBAC, APIs, search fallback, media range parsing, and LLM pipeline."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.auth import SESSION_COOKIE, sign_session
from app.llm_service import classify_single_event
from app.main import app
from app.media_proxy import _parse_range_header
from app.parser import clean_whisper_text, parse_docx_bytes


def _make_docx(paragraphs: list[str]) -> bytes:
    """Build a minimal valid .docx byte payload for testing."""
    body = "".join(
        f"<w:p><w:r><w:t>{p.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</w:t></w:r></w:p>"
        for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


@pytest.fixture()
def isolated_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    monkeypatch.setattr(config.settings, "bootstrap_admin_emails", {"admin@example.com"})
    monkeypatch.setattr(config.settings, "dev_auth_bypass_email", "")
    # Point Meilisearch to a closed local port so tests exercise deterministic SQLite fallback fast
    monkeypatch.setattr(config.settings, "meili_url", "http://127.0.0.1:19999")
    monkeypatch.setattr(config.settings, "embedding_provider", "none")

    from app.search_service import search_service
    monkeypatch.setattr(search_service, "base_url", "http://127.0.0.1:19999")

    db.init_db(tmp_path / "app.db")

    now = db.utc_now()
    with db.db_session(tmp_path / "app.db") as conn:
        # Seed users across all 4 states
        for email, role in [
            ("admin@example.com", "admin"),
            ("curator@example.com", "curator"),
            ("reader@example.com", "reader"),
            ("stranger@example.com", "none"),
        ]:
            conn.execute(
                """
                INSERT INTO users (email, name, role, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET role = excluded.role
                """,
                (email, role.title(), role, now),
            )

        # Seed one visible event and one hidden event
        conn.execute(
            """
            INSERT INTO events (
                event_code, event_date, duration_min, session_type, meeting_title,
                curated_title, description, video_drive_id, video_mime, video_size,
                has_timestamps, word_count, is_hidden, created_at, updated_at
            ) VALUES (
                'E00088', '2026-12-20', 62, 'Satsang', 'Buddham Sharanam Gachchami',
                'GVK Verses 20-23', 'Blessing can be a curse. mosquito story',
                'fake-video-id', 'video/mp4', 10000000,
                1, 50, 0, ?, ?
            )
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO segments (event_code, seq, start_sec, end_sec, timestamp_label, raw_text, clean_text)
            VALUES
              ('E00088', 0, 122, 182, '00:02:02', 'Sri Ramana Vaharshi spoke about Vishwantam.', 'Sri Ramana Vaharshi spoke about Vishwantam.'),
              ('E00088', 1, 182, 242, '00:03:02', 'There is nothing to attain in supreme truth.', 'There is nothing to attain in supreme truth.')
            """
        )
        conn.execute(
            """
            INSERT INTO events (
                event_code, event_date, session_type, meeting_title, is_hidden, created_at, updated_at
            ) VALUES ('E00009', '2026-07-25', 'Meeting', 'Canva Reels', 1, ?, ?)
            """,
            (now, now),
        )

    return TestClient(app)


def _auth_cookies(email: str) -> dict[str, str]:
    return {SESSION_COOKIE: sign_session(email)}


def test_whisper_cleaner_and_parser():
    cleaned = clean_whisper_text("you you you you\nAh. Ah. Ah. Ah.\nShantam and Vishrantham.")
    assert "you you you" not in cleaned
    assert "Shantam and Vishrantham." in cleaned

    docx = _make_docx(
        [
            "TRANSCRIPT",
            "Event Code: E00999",
            "Session: Satsang",
            "Model: whisper-medium",
            "[00:00:00]",
            "you you you you",
            "Shambho. Sit comfortably.",
            "[00:01:05]",
            "Now let us look at Sharanagati.",
            "END OF TRANSCRIPT",
        ]
    )
    parsed = parse_docx_bytes(docx)
    assert parsed.has_timestamps is True
    assert parsed.metadata["event code"] == "E00999"
    assert len(parsed.segments) == 2
    assert parsed.segments[0].start_sec == 0
    assert parsed.segments[0].end_sec == 65
    assert parsed.segments[1].start_sec == 65
    assert "Sharanagati" in parsed.segments[1].clean_text

    # Single-block untimestamped transcript (like E00011 with IAST diacritics)
    docx_plain = _make_docx(["TRANSCRIPT", "Event Code: E00011", "Śānti and Gurūpāsanā."])
    parsed_plain = parse_docx_bytes(docx_plain)
    assert parsed_plain.has_timestamps is False
    assert len(parsed_plain.segments) == 1
    assert "Śānti" in parsed_plain.segments[0].clean_text


def test_range_header_parser():
    assert _parse_range_header(None, 1000) == (0, 999, False)
    assert _parse_range_header("bytes=0-99", 1000) == (0, 99, True)
    assert _parse_range_header("bytes=500-", 1000) == (500, 999, True)
    assert _parse_range_header("bytes=-200", 1000) == (800, 999, True)
    with pytest.raises(Exception):
        _parse_range_header("bytes=2000-2500", 1000)


def test_unauthenticated_and_restricted_access(isolated_app: TestClient):
    # Unauthenticated -> redirect /login for HTML, 401 for API
    r = isolated_app.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    assert isolated_app.get("/api/search").status_code == 401
    assert isolated_app.get("/api/media/E00088/video").status_code == 401

    # Unassigned role ('none') -> strictly redirected to /restricted, 403 on all APIs
    c = _auth_cookies("stranger@example.com")
    r_home = isolated_app.get("/", cookies=c, follow_redirects=False)
    assert r_home.status_code == 302 and r_home.headers["location"] == "/restricted"
    r_rest = isolated_app.get("/restricted", cookies=c)
    assert r_rest.status_code == 200
    assert "Restricted Access" in r_rest.text
    assert "E00088" not in r_rest.text

    for endpoint in ("/api/search", "/api/facets", "/api/events/E00088", "/api/media/E00088/video"):
        assert isolated_app.get(endpoint, cookies=c).status_code == 403


def test_reader_search_synonyms_and_tagging(isolated_app: TestClient):
    c = _auth_cookies("reader@example.com")

    # Search using canonical "Vishrantham" finds Whisper's "Vishwantam" via glossary synonyms!
    res = isolated_app.get("/api/search?q=Vishrantham", cookies=c)
    assert res.status_code == 200
    data = res.json()
    assert data["total"] == 1
    assert data["hits"][0]["event_code"] == "E00088"
    assert data["hits"][0]["start_sec"] == 122

    # Search using "Ramana Maharshi" finds "Ramana Vaharshi" / "GVK"
    res2 = isolated_app.get("/api/search?q=Ramana+Maharshi", cookies=c)
    assert res2.status_code == 200
    assert res2.json()["total"] >= 1
    assert res2.json()["hits"][0]["event_code"] == "E00088"

    # HTML pages render cleanly for authorized roles
    assert isolated_app.get("/", cookies=c).status_code == 200
    assert isolated_app.get("/events/E00088", cookies=c).status_code == 200

    # Hidden event is NOT visible to reader even with include_hidden=true
    res_hid = isolated_app.get("/api/search?include_hidden=true", cookies=c)
    codes = [h["event_code"] for h in res_hid.json()["hits"]]
    assert "E00088" in codes
    assert "E00009" not in codes
    assert isolated_app.get("/api/events/E00009", cookies=c).status_code == 404

    # Reader adds an official taxonomy tag -> approved immediately
    r_tag1 = isolated_app.post(
        "/api/events/E00088/tags",
        cookies=c,
        json={"tag_slug": "sharanagati", "tag_label": "Surrender (Sharanagati)", "timestamp_sec": 125},
    )
    assert r_tag1.status_code == 200
    assert r_tag1.json()["status"] == "approved"

    # Reader adds a custom free-form tag -> pending curator review
    r_tag2 = isolated_app.post(
        "/api/events/E00088/tags",
        cookies=c,
        json={"tag_label": "Mosquito Parable"},
    )
    assert r_tag2.status_code == 200
    assert r_tag2.json()["status"] == "pending"

    # Reader submits an interested keyword request
    r_kw = isolated_app.post(
        "/api/keyword-requests",
        cookies=c,
        json={"keyword": "Mosquito Story", "notes": "Blessing can be a curse"},
    )
    assert r_kw.status_code == 200

    # Reader cannot access curator or admin endpoints
    assert isolated_app.get("/curator", cookies=c).status_code == 403
    assert isolated_app.get("/admin", cookies=c).status_code == 403
    assert isolated_app.post("/api/admin/users", cookies=c, json={"email": "x@y.com", "role": "admin"}).status_code == 403


def test_curator_and_admin_workflows_and_llm_preserves_pinned_tags(isolated_app: TestClient):
    cur_c = _auth_cookies("curator@example.com")
    adm_c = _auth_cookies("admin@example.com")

    # Curator & Admin HTML pages render cleanly
    assert isolated_app.get("/curator", cookies=cur_c).status_code == 200
    assert isolated_app.get("/admin", cookies=adm_c).status_code == 200

    # Curator approves & pins a human tag
    t_res = isolated_app.post(
        "/api/events/E00088/tags",
        cookies=cur_c,
        json={"tag_label": "Human Pinned Gem"},
    )
    assert t_res.status_code == 200
    assert t_res.json()["status"] == "approved"

    # Curator cannot access admin endpoints
    assert isolated_app.get("/api/admin/users", cookies=cur_c).status_code == 403

    # Admin can assign roles, but cannot demote self
    assert isolated_app.post(
        "/api/admin/users",
        cookies=adm_c,
        json={"email": "stranger@example.com", "role": "reader"},
    ).status_code == 200
    assert isolated_app.post(
        "/api/admin/users",
        cookies=adm_c,
        json={"email": "admin@example.com", "role": "reader"},
    ).status_code == 400

    # Mock LiteLLM response and verify LLM classification respects curated_title & pinned human tags
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "suggested_title": "AI Title About GVK",
                            "summary": "Talk covering Guru Vachaka Kovai verses and stillness.",
                            "tags": [{"slug": "guru-vachaka-kovai", "confidence": 0.95, "note": "GVK"}],
                            "chapters": [{"timestamp_sec": 122, "title": "Ramana Maharshi on Vishrantham"}],
                            "new_tag_suggestions": [{"keyword": "Blessing and Curse", "reason": "Core theme"}],
                            "new_glossary_candidates": [],
                        }
                    )
                }
            }
        ],
        "usage": {"prompt_tokens": 500, "completion_tokens": 120},
    }

    with patch("app.llm_service.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp
        usage = classify_single_event("E00088")
        sent_headers = mock_client.post.call_args.kwargs["headers"]

    assert sent_headers["CommandCode-Session-Id"].startswith("classify-E00088-")
    assert usage["prompt_tokens"] == 500
    ev_resp = isolated_app.get("/api/events/E00088", cookies=cur_c).json()
    # Curated title MUST remain intact; ai_title stored separately
    assert ev_resp["event"]["curated_title"] == "GVK Verses 20-23"
    assert ev_resp["event"]["ai_title"] == "AI Title About GVK"
    assert ev_resp["event"]["display_title"] == "GVK Verses 20-23"
    assert len(ev_resp["event"]["chapters"]) == 1

    tag_slugs = {t["tag_slug"] for t in ev_resp["tags"]}
    assert "human-pinned-gem" in tag_slugs
    assert "guru-vachaka-kovai" in tag_slugs

    # LLM suggestion should appear in keyword_requests for curator review
    kws = isolated_app.get("/api/keyword-requests", cookies=cur_c).json()["items"]
    assert any(k["keyword"] == "Blessing and Curse" and k["requested_by"] == "llm-classifier" for k in kws)


def test_ask_ai_grounded_qa_and_rbac(isolated_app: TestClient):
    # Unassigned user blocked from /api/ask
    stranger_c = _auth_cookies("stranger@example.com")
    assert isolated_app.post("/api/ask", cookies=stranger_c, json={"question": "What is Vishrantham?"}).status_code == 403

    reader_c = _auth_cookies("reader@example.com")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": "Sri Ramana Maharshi spoke about Vishrantham [E00088 @ 00:02:02] and supreme truth [E00088 @ 00:03:02]."
                }
            }
        ],
        "usage": {"prompt_tokens": 310, "completion_tokens": 45},
    }

    with patch("app.qa_service.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp
        resp = isolated_app.post("/api/ask", cookies=reader_c, json={"question": "What is Vishrantham?"})
        qa_headers = mock_client.post.call_args.kwargs["headers"]

    assert qa_headers["CommandCode-Session-Id"].startswith("qa-")
    assert resp.status_code == 200
    body = resp.json()
    assert "[E00088 @ 00:02:02]" in body["answer"]
    assert len(body["sources"]) >= 1
    assert body["sources"][0]["event_code"] == "E00088"
    assert body["usage"]["prompt_tokens"] == 310


def test_migrations_curator_fields_and_stable_segment_hash(isolated_app: TestClient):
    from app.embedding_service import content_hash, format_segment_passage
    from app.llm_service import run_classification_job

    # Verify PRAGMA user_version reached latest migration (v3)
    with db.db_session() as conn:
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
    assert uv == 3

    # Verify segment hash does NOT change when ai_title or curated_title changes
    ev_before = {"event_code": "E00088", "meeting_title": "Buddham Sharanam Gachchami", "session_type": "Satsang", "ai_title": "", "curated_title": ""}
    ev_after = {**ev_before, "ai_title": "Brand New AI Title", "curated_title": "Human Title"}
    assert content_hash(format_segment_passage(ev_before, "Hello world")) == content_hash(
        format_segment_passage(ev_after, "Hello world")
    )

    # Curator updates curator_notes; verify both description & summary stay separate
    cur_c = _auth_cookies("curator@example.com")
    upd = isolated_app.patch(
        "/api/events/E00088",
        cookies=cur_c,
        json={"curator_notes": "Verify verse numbering with Indrani"},
    )
    assert upd.status_code == 200

    # Run parallel classification job and verify progress fields & non-overwrite of description/curator_notes
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "suggested_title": "AI Title",
                            "summary": "AI generated summary text.",
                            "tags": [],
                            "chapters": [],
                            "new_tag_suggestions": [],
                            "new_glossary_candidates": [],
                        }
                    )
                }
            }
        ],
        "usage": {"prompt_tokens": 200, "completion_tokens": 50},
    }
    with patch("app.llm_service.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.post.return_value = mock_resp
        job = run_classification_job(triggered_by="curator@example.com", scope="unclassified")

    assert job["status"] == "completed"
    assert job["events_processed"] == 1

    jobs = isolated_app.get("/api/classify/jobs", cookies=cur_c).json()["items"]
    assert jobs[0]["events_total"] == 1
    assert jobs[0]["events_processed"] == 1
    assert jobs[0]["current_event"] == ""

    # Browse results MUST return description, curator_notes, and summary separately!
    browse = isolated_app.get("/api/search", cookies=cur_c).json()
    ev_hit = next(h for h in browse["hits"] if h["event_code"] == "E00088")
    assert ev_hit["description"] == "Blessing can be a curse. mosquito story"
    assert ev_hit["summary"] == "AI generated summary text."
    assert ev_hit["curator_notes"] == "Verify verse numbering with Indrani"


def test_extract_json_object_repairs_missing_and_trailing_commas():
    from app.llm_service import _extract_json_object

    malformed = """```json
    {
      "suggested_title": "Conviction on the Path",
      "summary": "A discussion on receptivity.",
      "chapters": [
        {"timestamp_sec": 60, "title": "Opening question"}
        {"timestamp_sec": 420, "title": "Unwavering conviction"},
      ],
      "tags": []
    }
    ```"""
    parsed = _extract_json_object(malformed)
    assert parsed["suggested_title"] == "Conviction on the Path"
    assert len(parsed["chapters"]) == 2
