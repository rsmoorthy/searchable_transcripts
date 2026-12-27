"""Application configuration loaded from environment variables / .env."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_csv_emails(raw: str) -> set[str]:
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


@dataclass
class Settings:
    app_base_url: str = field(
        default_factory=lambda: os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    )
    app_title: str = field(
        default_factory=lambda: os.environ.get("APP_TITLE", "MaunaYogam Transcripts")
    )
    session_secret: str = field(
        default_factory=lambda: os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
    )
    data_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")).resolve()
    )

    gdrive_credentials_file: Path = field(
        default_factory=lambda: Path(
            os.environ.get("GDRIVE_CREDENTIALS_FILE", "secrets/gdrive-service-account.json")
        )
    )
    gdrive_root_folder_id: str = field(
        default_factory=lambda: os.environ.get(
            "GDRIVE_ROOT_FOLDER_ID", "15QJ_kHJ5Ds5cVDFOlRqTMVyuj5jrqWzQ"
        )
    )
    sync_interval_hours: int = field(
        default_factory=lambda: int(os.environ.get("SYNC_INTERVAL_HOURS", "24"))
    )

    media_cache_max_mb: int = field(
        default_factory=lambda: int(os.environ.get("MEDIA_CACHE_MAX_MB", "2048"))
    )

    meili_url: str = field(
        default_factory=lambda: os.environ.get("MEILI_URL", "http://meili:7700").rstrip("/")
    )
    meili_master_key: str = field(
        default_factory=lambda: os.environ.get("MEILI_MASTER_KEY", "")
    )

    # Embeddings & Hybrid Search (Ollama qwen3-embedding or 'none')
    embedding_provider: str = field(
        default_factory=lambda: os.environ.get("EMBEDDING_PROVIDER", "ollama").strip().lower()
    )
    ollama_url: str = field(
        default_factory=lambda: os.environ.get("OLLAMA_URL", "http://10.9.0.1:11434").rstrip("/")
    )
    embedding_model: str = field(
        default_factory=lambda: os.environ.get("EMBEDDING_MODEL", "qwen3-embedding:0.6b").strip()
    )
    embedding_dimensions: int = field(
        default_factory=lambda: int(os.environ.get("EMBEDDING_DIMENSIONS", "1024"))
    )
    hybrid_semantic_ratio: float = field(
        default_factory=lambda: float(os.environ.get("HYBRID_SEMANTIC_RATIO", "0.5"))
    )

    google_oauth_client_id: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
    )
    google_oauth_client_secret: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    )
    bootstrap_admin_emails: set[str] = field(
        default_factory=lambda: _parse_csv_emails(os.environ.get("BOOTSTRAP_ADMIN_EMAILS", ""))
    )
    dev_auth_bypass_email: str = field(
        default_factory=lambda: os.environ.get("DEV_AUTH_BYPASS_EMAIL", "").strip().lower()
    )

    # LiteLLM / Go LLM Proxy (OpenAI-compatible endpoint)
    litellm_base_url: str = field(
        default_factory=lambda: os.environ.get("LITELLM_BASE_URL", "http://litellm:4000/v1").rstrip("/")
    )
    litellm_api_key: str = field(
        default_factory=lambda: os.environ.get("LITELLM_API_KEY", "")
    )
    litellm_model: str = field(
        default_factory=lambda: os.environ.get("LITELLM_MODEL", "deepseek-v41-flash")
    )
    classify_concurrency: int = field(
        default_factory=lambda: max(1, min(6, int(os.environ.get("CLASSIFY_CONCURRENCY", "3"))))
    )
    ask_ai_daily_limit: int = field(
        default_factory=lambda: int(os.environ.get("ASK_AI_DAILY_LIMIT", "30"))
    )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def transcripts_cache_dir(self) -> Path:
        return self.data_dir / "transcripts_cache"

    @property
    def media_cache_dir(self) -> Path:
        return self.data_dir / "media_cache"

    @property
    def is_https(self) -> bool:
        return self.app_base_url.startswith("https://")


settings = Settings()
