#!/usr/bin/env python3
"""Generate missing Ollama embeddings for all events & segments and reindex Meilisearch."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import init_db
from app.embedding_service import embedding_service


def main() -> None:
    init_db()
    print("Embedding stats before:", json.dumps(embedding_service.get_stats()))
    result = embedding_service.embed_all_missing(batch_size=32, reindex_after=True)
    print("Embedding result:", json.dumps(result, indent=2))
    print("Embedding stats after:", json.dumps(embedding_service.get_stats()))


if __name__ == "__main__":
    main()
