"""HTTP Range streaming proxy for Google Drive audio/video with bounded LRU chunk cache."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.drive_client import DriveClient

logger = logging.getLogger(__name__)

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CHUNK_SIZE = 2 * 1024 * 1024  # 2 MiB cacheable range blocks
STREAM_READ_SIZE = 64 * 1024  # 64 KiB network stream buffer


def _parse_range_header(range_header: str | None, file_size: int) -> tuple[int, int, bool]:
    """Return (start, end_inclusive, is_partial)."""
    if not range_header or file_size <= 0:
        return 0, max(0, file_size - 1), False
    m = RANGE_RE.match(range_header.strip())
    if not m:
        raise HTTPException(status_code=416, detail="Invalid Range header")
    start_s, end_s = m.groups()
    if start_s == "" and end_s == "":
        raise HTTPException(status_code=416, detail="Invalid Range header")
    if start_s == "":
        # Suffix range: bytes=-500
        length = int(end_s)
        start = max(0, file_size - length)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else min(start + CHUNK_SIZE - 1, file_size - 1)
    if start >= file_size or start > end:
        raise HTTPException(status_code=416, detail="Range not satisfiable")
    end = min(end, file_size - 1)
    return start, end, True


def _evict_cache_if_needed(cache_root: Path, max_bytes: int) -> None:
    """Prune oldest-accessed cache chunks when total size exceeds max_bytes."""
    if max_bytes <= 0 or not cache_root.exists():
        return
    files = []
    total = 0
    for p in cache_root.rglob("*.bin"):
        try:
            st = p.stat()
            total += st.st_size
            files.append((st.st_atime, st.st_size, p))
        except OSError:
            continue
    if total <= max_bytes:
        return
    target = int(max_bytes * 0.85)
    files.sort(key=lambda x: x[0])  # oldest atime first
    for _, sz, p in files:
        if total <= target:
            break
        try:
            p.unlink(missing_ok=True)
            total -= sz
        except OSError:
            continue


async def _fetch_chunk_from_drive(
    drive_client: DriveClient, file_id: str, start: int, end: int
) -> bytes:
    token = drive_client.get_access_token()
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    headers = {
        "Authorization": f"Bearer {token}",
        "Range": f"bytes={start}-{end}",
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.get(url, headers=headers)
        if resp.status_code not in (200, 206):
            logger.error("Drive range fetch failed (%s): %s", resp.status_code, resp.text[:300])
            raise HTTPException(status_code=502, detail="Failed to stream media from Google Drive")
        return resp.content


async def _stream_with_chunk_cache(
    drive_client: DriveClient,
    file_id: str,
    file_size: int,
    start: int,
    end: int,
    cache_root: Path,
    max_cache_bytes: int,
) -> AsyncIterator[bytes]:
    """Yield bytes[start..end] using 2 MiB aligned disk-cached chunks."""
    file_cache_dir = cache_root / file_id
    file_cache_dir.mkdir(parents=True, exist_ok=True)
    pos = start
    fetched_new = False

    while pos <= end:
        chunk_idx = pos // CHUNK_SIZE
        chunk_start = chunk_idx * CHUNK_SIZE
        chunk_end = min(chunk_start + CHUNK_SIZE - 1, file_size - 1)
        chunk_path = file_cache_dir / f"chunk_{chunk_idx:06d}.bin"

        if chunk_path.exists():
            try:
                os.utime(chunk_path, None)  # bump atime/mtime for LRU
                data = chunk_path.read_bytes()
            except OSError:
                data = await _fetch_chunk_from_drive(drive_client, file_id, chunk_start, chunk_end)
        else:
            data = await _fetch_chunk_from_drive(drive_client, file_id, chunk_start, chunk_end)
            tmp_path = chunk_path.with_suffix(".tmp")
            try:
                tmp_path.write_bytes(data)
                tmp_path.replace(chunk_path)
                fetched_new = True
            except OSError as exc:
                logger.warning("Could not write media cache chunk: %s", exc)

        slice_start = pos - chunk_start
        slice_end = min(end - chunk_start + 1, len(data))
        view = data[slice_start:slice_end]
        for i in range(0, len(view), STREAM_READ_SIZE):
            yield view[i : i + STREAM_READ_SIZE]
        pos = chunk_end + 1

    if fetched_new:
        _evict_cache_if_needed(cache_root, max_cache_bytes)


async def _stream_direct_passthrough(
    drive_client: DriveClient, file_id: str, start: int, end: int
) -> AsyncIterator[bytes]:
    """Stream directly from Google Drive without disk caching."""
    token = drive_client.get_access_token()
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    headers = {
        "Authorization": f"Bearer {token}",
        "Range": f"bytes={start}-{end}",
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code not in (200, 206):
                raise HTTPException(status_code=502, detail="Failed to stream media from Google Drive")
            async for chunk in resp.aiter_bytes(STREAM_READ_SIZE):
                yield chunk


async def stream_drive_media(
    request: Request,
    file_id: str,
    mime_type: str,
    file_size: int,
) -> StreamingResponse:
    """Return an HTTP 206/200 StreamingResponse for a Google Drive media file."""
    if not file_id:
        raise HTTPException(status_code=404, detail="Media file not found")
    if mime_type.startswith("application/vnd.google-apps."):
        raise HTTPException(
            status_code=415,
            detail=(
                f"This file is a Google native format ({mime_type}) and cannot be byte-range streamed. "
                "Open it directly in Google Drive or replace it with an .mp4 file."
            ),
        )

    drive_client = DriveClient()
    if not file_size or file_size <= 0:
        meta = drive_client.get_file_metadata(file_id)
        file_size = int(meta.get("size", 0))
        if not mime_type:
            mime_type = meta.get("mimeType", "application/octet-stream")

    range_header = request.headers.get("range")
    start, end, is_partial = _parse_range_header(range_header, file_size)
    content_length = end - start + 1

    # Normalize audio/x-m4a -> audio/mp4 for broad browser HTML5 compatibility
    content_type = mime_type or "application/octet-stream"
    if content_type in ("audio/x-m4a", "audio/m4a"):
        content_type = "audio/mp4"

    max_cache_bytes = settings.media_cache_max_mb * 1024 * 1024
    if max_cache_bytes > 0 and file_size > 0:
        # Cap each range response to at most 8 MiB per request for crisp browser seeking
        if is_partial and content_length > 8 * 1024 * 1024:
            end = min(start + 8 * 1024 * 1024 - 1, file_size - 1)
            content_length = end - start + 1
        generator = _stream_with_chunk_cache(
            drive_client,
            file_id,
            file_size,
            start,
            end,
            settings.media_cache_dir,
            max_cache_bytes,
        )
    else:
        generator = _stream_direct_passthrough(drive_client, file_id, start, end)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "private, max-age=3600",
    }
    status_code = 200
    if is_partial:
        status_code = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    if request.method == "HEAD":
        from fastapi.responses import Response
        return Response(status_code=status_code, media_type=content_type, headers=headers)

    return StreamingResponse(
        generator,
        status_code=status_code,
        media_type=content_type,
        headers=headers,
    )
