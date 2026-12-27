#!/usr/bin/env python3
"""Run a one-shot Google Drive -> SQLite -> Meilisearch sync from the command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import init_db
from app.sync_service import sync_from_drive


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync transcripts and metadata from Google Drive.")
    parser.add_argument("--force", action="store_true", help="Force re-parse all cached/remote transcripts")
    parser.add_argument("--no-search", action="store_true", help="Skip Meilisearch indexing")
    args = parser.parse_args()

    init_db()
    result = sync_from_drive(
        triggered_by="cli",
        force_reparse=args.force,
        reindex_search=not args.no_search,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
