#!/usr/bin/env python3
"""Create a consistent online backup of SQLite app.db (safe in WAL mode)."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Create an online SQLite backup of app.db.")
    parser.add_argument(
        "--out",
        default="",
        help="Destination path (default: <DATA_DIR>/backups/app-YYYYMMDD-HHMMSS.db.bak)",
    )
    args = parser.parse_args()

    src_path = settings.db_path
    if not src_path.exists():
        raise SystemExit(f"Database not found: {src_path}")

    if args.out:
        dst_path = Path(args.out)
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dst_path = settings.data_dir / "backups" / f"app-{ts}.db.bak"

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(src_path))
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    print(f"Backed up {src_path} -> {dst_path} ({dst_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
