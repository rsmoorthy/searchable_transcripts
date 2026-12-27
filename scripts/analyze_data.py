#!/usr/bin/env python3
"""Analyze the Drive inventory, Events List spreadsheet, and sample .docx transcripts."""

import io
import json
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path

import openpyxl
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
CREDENTIALS_FILE = os.environ.get(
    "GDRIVE_CREDENTIALS_FILE", "secrets/gdrive-service-account.json"
)
DATA_DIR = Path("data")
SAMPLE_DIR = DATA_DIR / "sample_transcripts"


def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        CREDENTIALS_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def download_binary(service, file_id: str, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, req)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    dest.write_bytes(fh.getvalue())
    return dest


def extract_docx_paragraphs(docx_path: Path):
    """Extract paragraphs and tables from a .docx using stdlib zipfile + XML."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(docx_path) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs = []
    for p in root.findall(".//w:body/w:p", ns):
        style_el = p.find("./w:pPr/w:pStyle", ns)
        style = style_el.attrib.get(f"{{{ns['w']}}}val") if style_el is not None else None
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        text = "".join(texts).strip()
        if text:
            paragraphs.append((style, text))
    tables = root.findall(".//w:body/w:tbl", ns)
    return paragraphs, len(tables)


def inspect_spreadsheet():
    print("=" * 70)
    print("1. SPREADSHEET: MaunaYogam -Events List.xlsx")
    print("=" * 70)
    wb = openpyxl.load_workbook(DATA_DIR / "MaunaYogam -Events List.xlsx", data_only=False)
    for name in wb.sheetnames:
        ws = wb[name]
        print(f"\nSheet: {name!r} (rows={ws.max_row}, cols={ws.max_column})")
        rows = list(ws.iter_rows(values_only=False))
        for i, row in enumerate(rows[:12], start=1):
            vals = []
            for cell in row:
                v = cell.value
                link = cell.hyperlink.target if cell.hyperlink else None
                if link:
                    vals.append(f"{v} [LINK:{link}]")
                else:
                    vals.append(v)
            if any(x is not None for x in vals):
                print(f"  Row {i:2d}: {vals}")
        if len(rows) > 12:
            print(f"  ... ({len(rows) - 12} more rows)")


def inspect_naming_and_matching(inventory):
    print("\n" + "=" * 70)
    print("2. FILENAME PATTERNS & CROSS-FOLDER MATCHING")
    print("=" * 70)
    transcripts = [f for f in inventory if f["parent_path"] == "transcripts"]
    audios = [f for f in inventory if f["parent_path"] == "audios"]
    videos = [f for f in inventory if f["parent_path"] == "videos"]

    print(f"Counts -> transcripts: {len(transcripts)}, audios: {len(audios)}, videos: {len(videos)}")

    # Inspect video non-mp4 item(s)
    non_mp4 = [v for v in videos if not v["name"].lower().endswith(".mp4")]
    if non_mp4:
        print("Non-.mp4 items in videos/:", [(x["name"], x["mimeType"], x["size"]) for x in non_mp4])

    # Parse naming pattern: E00001_YYYY-MM-DD_Type_Title_source.ext
    pattern = re.compile(r"^(E\d+)_(\d{4}-\d{2}-\d{2})_([^_]+)_(.+?)(?:_([^_]+))?\.[^.]+$")
    session_types = Counter()
    sources = Counter()
    dates = []
    unmatched_names = []

    for f in transcripts:
        m = pattern.match(f["name"])
        if m:
            eid, dt, stype, title, src = m.groups()
            session_types[stype] += 1
            sources[src or "(none)"] += 1
            dates.append(dt)
        else:
            unmatched_names.append(f["name"])

    print(f"\nParsed {len(transcripts) - len(unmatched_names)}/{len(transcripts)} transcript filenames with E#####_YYYY-MM-DD_Type_Title[_Source].ext")
    if dates:
        print(f"Date range: {min(dates)} .. {max(dates)}")
    print("Session types:", dict(session_types.most_common()))
    print("Sources/suffixes:", dict(sources.most_common()))
    if unmatched_names:
        print("Unmatched transcript names:")
        for u in unmatched_names:
            print(f"  - {u}")

    # Match stems across transcripts, audios, videos
    t_stems = {Path(f["name"]).stem: f for f in transcripts}
    a_stems = {Path(f["name"]).stem: f for f in audios}
    v_stems = {Path(f["name"]).stem: f for f in videos}
    all_stems = sorted(set(t_stems) | set(a_stems) | set(v_stems))
    only_t = [s for s in all_stems if s in t_stems and (s not in a_stems or s not in v_stems)]
    missing_t = [s for s in all_stems if s not in t_stems]
    print(f"\nTotal unique stems: {len(all_stems)}")
    print(f"Transcripts missing matching audio or video ({len(only_t)}):")
    for s in only_t[:15]:
        print(f"  - {s} (audio={s in a_stems}, video={s in v_stems})")
    print(f"Audio/video missing transcript ({len(missing_t)}):")
    for s in missing_t[:15]:
        print(f"  - {s} (audio={s in a_stems}, video={s in v_stems})")

    print("\nAll transcript filenames (first 25 and last 10):")
    for f in transcripts[:25]:
        print(f"  {f['name']} ({f['size']} B)")
    if len(transcripts) > 35:
        print("  ...")
    for f in transcripts[-10:]:
        print(f"  {f['name']} ({f['size']} B)")

    return transcripts, session_types


def inspect_sample_transcripts(inventory, transcripts):
    print("\n" + "=" * 70)
    print("3. SAMPLE TRANSCRIPT CONTENT INSPECTION")
    print("=" * 70)
    service = get_drive_service()

    # Pick diverse samples (one per session type if possible + earliest + latest)
    seen_types = set()
    chosen = []
    pattern = re.compile(r"^E\d+_\d{4}-\d{2}-\d{2}_([^_]+)_")
    for f in transcripts:
        m = pattern.match(f["name"])
        stype = m.group(1) if m else "OTHER"
        if stype not in seen_types:
            seen_types.add(stype)
            chosen.append(f)
    # Also include the last transcript to check recent formatting
    if transcripts and transcripts[-1] not in chosen:
        chosen.append(transcripts[-1])
    chosen = chosen[:7]

    non_ascii_scripts = Counter()
    ts_regex = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")

    for f in chosen:
        dest = SAMPLE_DIR / f["name"]
        download_binary(service, f["id"], dest)
        paras, n_tables = extract_docx_paragraphs(dest)
        full_text = "\n".join(t for _, t in paras)
        words = full_text.split()
        timestamps = ts_regex.findall(full_text)
        styles = Counter(s or "Normal" for s, _ in paras)

        # Check Unicode ranges (Devanagari 0900-097F, Tamil 0B80-0BFF, etc.)
        deva = sum(1 for c in full_text if "\u0900" <= c <= "\u097f")
        tamil = sum(1 for c in full_text if "\u0b80" <= c <= "\u0bff")
        other_non_ascii = Counter(c for c in full_text if ord(c) > 127 and not ("\u0900" <= c <= "\u097f") and not ("\u0b80" <= c <= "\u0bff"))

        print(f"\n--- FILE: {f['name']} ---")
        print(f"  Paragraphs: {len(paras)}, Tables: {n_tables}, Words: {len(words)}, Timestamps found: {len(timestamps)}")
        print(f"  Styles: {dict(styles.most_common(6))}")
        print(f"  Scripts: Devanagari chars={deva}, Tamil chars={tamil}, Top other non-ASCII={other_non_ascii.most_common(8)}")
        if timestamps:
            print(f"  Sample timestamps: {timestamps[:8]} ... {timestamps[-4:]}")
        print("  First 15 paragraphs:")
        for style, text in paras[:15]:
            preview = text if len(text) <= 220 else text[:220] + "..."
            print(f"    [{style or 'Normal'}] {preview}")
        if len(paras) > 20:
            print("  Middle 5 paragraphs:")
            mid = len(paras) // 2
            for style, text in paras[mid : mid + 5]:
                preview = text if len(text) <= 220 else text[:220] + "..."
                print(f"    [{style or 'Normal'}] {preview}")


def main():
    inventory = json.loads((DATA_DIR / "drive_inventory.json").read_text(encoding="utf-8"))
    inspect_spreadsheet()
    transcripts, _ = inspect_naming_and_matching(inventory)
    inspect_sample_transcripts(inventory, transcripts)


if __name__ == "__main__":
    main()
