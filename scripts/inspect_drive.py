#!/usr/bin/env python3
"""Read-only inspection of the shared Google Drive folder."""

import io
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME = "application/vnd.google-apps.folder"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
DOC_MIME = "application/vnd.google-apps.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

CREDENTIALS_FILE = os.environ.get(
    "GDRIVE_CREDENTIALS_FILE", "secrets/gdrive-service-account.json"
)
ROOT_FOLDER_ID = os.environ.get(
    "GDRIVE_ROOT_FOLDER_ID", "15QJ_kHJ5Ds5cVDFOlRqTMVyuj5jrqWzQ"
)

DATA_DIR = Path("data")
SAMPLE_DIR = DATA_DIR / "sample_transcripts"


def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_children(service, folder_id):
    items = []
    page_token = None
    while True:
        resp = (
            service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields=(
                    "nextPageToken, files(id, name, mimeType, size, "
                    "modifiedTime, createdTime, parents, shortcutDetails)"
                ),
                pageSize=1000,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                pageToken=page_token,
            )
            .execute()
        )
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def walk_drive(service, folder_id, path=""):
    results = []
    children = list_children(service, folder_id)
    for item in sorted(children, key=lambda x: (x["mimeType"] != FOLDER_MIME, x["name"].lower())):
        item_path = f"{path}/{item['name']}" if path else item["name"]
        entry = {
            "id": item["id"],
            "name": item["name"],
            "path": item_path,
            "parent_path": path or "/",
            "mimeType": item["mimeType"],
            "size": int(item.get("size", 0)),
            "modifiedTime": item.get("modifiedTime"),
            "createdTime": item.get("createdTime"),
        }
        if item["mimeType"] == "application/vnd.google-apps.shortcut":
            entry["shortcutDetails"] = item.get("shortcutDetails")
        results.append(entry)
        if item["mimeType"] == FOLDER_MIME:
            results.extend(walk_drive(service, item["id"], item_path))
    return results


def download_file(service, file_id, mime_type, dest_path: Path):
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if mime_type == SHEET_MIME:
        request = service.files().export_media(fileId=file_id, mimeType=XLSX_MIME)
    elif mime_type == DOC_MIME:
        request = service.files().export_media(fileId=file_id, mimeType="text/plain")
    else:
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    dest_path.write_bytes(fh.getvalue())
    return dest_path


def human_size(num_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} PB"


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    service = get_drive_service()

    # Check root folder metadata
    root = (
        service.files()
        .get(
            fileId=ROOT_FOLDER_ID,
            fields="id, name, mimeType",
            supportsAllDrives=True,
        )
        .execute()
    )
    print(f"Connected! Root folder: {root['name']} ({root['id']})\n")

    inventory = walk_drive(service, ROOT_FOLDER_ID)
    inv_path = DATA_DIR / "drive_inventory.json"
    inv_path.write_text(json.dumps(inventory, indent=2), encoding="utf-8")
    print(f"Saved full inventory ({len(inventory)} items) to {inv_path}\n")

    # Summarize by folder
    by_folder = defaultdict(list)
    for item in inventory:
        if item["mimeType"] != FOLDER_MIME:
            by_folder[item["parent_path"]].append(item)

    print("=== FOLDER SUMMARY ===")
    for folder, files in sorted(by_folder.items()):
        total_size = sum(f["size"] for f in files)
        exts = Counter(
            (Path(f["name"]).suffix.lower() or f["mimeType"].split(".")[-1])
            for f in files
        )
        ext_str = ", ".join(f"{k}:{v}" for k, v in exts.most_common())
        print(f"  {folder:45s} | {len(files):4d} files | {human_size(total_size):>10s} | {ext_str}")

    print("\n=== SAMPLE FILENAMES PER FOLDER (up to 5 each) ===")
    for folder, files in sorted(by_folder.items()):
        print(f"\n[{folder}] ({len(files)} files)")
        for f in files[:5]:
            print(f"  - {f['name']}  ({f['mimeType']}, {human_size(f['size'])})")
        if len(files) > 5:
            print(f"  ... ({len(files) - 5} more)")

    # Find and export spreadsheets
    print("\n=== SPREADSHEETS ===")
    sheets = [
        f for f in inventory
        if f["mimeType"] in (SHEET_MIME, XLSX_MIME) or "events" in f["name"].lower()
    ]
    for s in sheets:
        print(f"Found: {s['path']} ({s['mimeType']}, id={s['id']})")
        if s["mimeType"] in (SHEET_MIME, XLSX_MIME):
            out = DATA_DIR / f"{s['name'].replace('/', '_')}.xlsx"
            download_file(service, s["id"], s["mimeType"], out)
            print(f"  Exported to {out}")

    # Sample transcripts
    transcript_files = [
        f for f in inventory
        if "transcript" in f["parent_path"].lower() and f["mimeType"] != FOLDER_MIME
    ]
    print(f"\n=== TRANSCRIPT FILES FOUND: {len(transcript_files)} ===")
    if transcript_files:
        # Pick up to 5 spread across the list (start, middle, end, different extensions)
        by_ext = defaultdict(list)
        for tf in transcript_files:
            ext = Path(tf["name"]).suffix.lower() or tf["mimeType"]
            by_ext[ext].append(tf)

        samples = []
        for ext, flist in by_ext.items():
            samples.append(flist[0])
            if len(flist) > 2:
                samples.append(flist[len(flist) // 2])
            if len(flist) > 1:
                samples.append(flist[-1])
        # Deduplicate and cap at 6
        seen = set()
        unique_samples = []
        for s in samples:
            if s["id"] not in seen:
                seen.add(s["id"])
                unique_samples.append(s)
        unique_samples = unique_samples[:6]

        for s in unique_samples:
            safe_name = s["name"].replace("/", "_")
            if s["mimeType"] == DOC_MIME and not safe_name.endswith(".txt"):
                safe_name += ".txt"
            dest = SAMPLE_DIR / safe_name
            download_file(service, s["id"], s["mimeType"], dest)
            print(f"  Downloaded sample: {dest} ({dest.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
