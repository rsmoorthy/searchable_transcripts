"""Parse .docx transcript files into timestamped segments and clean Whisper noise."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
TIMESTAMP_HEADING_RE = re.compile(r"^\[?(\d{1,2}):(\d{2})(?::(\d{2}))?\]?$")
HEADER_FIELD_RE = re.compile(
    r"^(Event Code|Session|Date & Time|Title|Transcribed|Model)\s*:\s*(.*)$",
    re.IGNORECASE,
)

# Whisper hallucination / repetition cleanup patterns
# Collapses 3+ consecutive identical short tokens (e.g., "you you you you", "Ah. Ah. Ah.")
REPEAT_WORD_RE = re.compile(r"\b(\w{1,12})(?:[\s,.!?]+\1){2,}\b", re.IGNORECASE)
MULTI_SPACE_RE = re.compile(r"\s+")


@dataclass
class ParsedSegment:
    seq: int
    start_sec: int
    end_sec: int | None
    timestamp_label: str
    raw_text: str
    clean_text: str


@dataclass
class ParsedTranscript:
    metadata: dict[str, str] = field(default_factory=dict)
    segments: list[ParsedSegment] = field(default_factory=list)
    has_timestamps: bool = False
    word_count: int = 0


def seconds_to_label(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_timestamp_to_seconds(text: str) -> int | None:
    m = TIMESTAMP_HEADING_RE.match(text.strip())
    if not m:
        return None
    a, b, c = m.groups()
    if c is None:
        # MM:SS
        return int(a) * 60 + int(b)
    return int(a) * 3600 + int(b) * 60 + int(c)


def clean_whisper_text(text: str) -> str:
    """Reduce Whisper silence hallucinations while preserving meaningful content."""
    if not text:
        return ""
    # Collapse long runs of repeated filler words ("you you you you" -> "you", "Ah. Ah. Ah." -> "Ah")
    cleaned = REPEAT_WORD_RE.sub(r"\1", text)
    # Remove isolated stray "you" lines common in Whisper silence segments
    lines = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower() in {"you", "you.", "thank you.", "ah.", "ah", "um.", "uh."}:
            continue
        lines.append(stripped)
    result = " ".join(lines) if lines else cleaned.strip()
    return MULTI_SPACE_RE.sub(" ", result).strip()


def _extract_paragraphs(docx_bytes: bytes) -> list[tuple[str | None, str]]:
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[tuple[str | None, str]] = []
    for p in root.findall(".//w:body/w:p", DOCX_NS):
        style_el = p.find("./w:pPr/w:pStyle", DOCX_NS)
        style = (
            style_el.attrib.get(f"{{{DOCX_NS['w']}}}val")
            if style_el is not None
            else None
        )
        text = "".join(t.text for t in p.findall(".//w:t", DOCX_NS) if t.text).strip()
        if text:
            paragraphs.append((style, text))
    return paragraphs


def _chunk_long_text(text: str, max_words: int = 280) -> list[str]:
    """Split untimestamped long transcripts into readable chunks on sentence boundaries."""
    words = text.split()
    if len(words) <= max_words:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    current: list[str] = []
    current_words = 0
    for sent in sentences:
        sw = len(sent.split())
        if current and current_words + sw > max_words:
            chunks.append(" ".join(current))
            current = [sent]
            current_words = sw
        else:
            current.append(sent)
            current_words += sw
    if current:
        chunks.append(" ".join(current))
    return chunks


def parse_docx_bytes(docx_bytes: bytes) -> ParsedTranscript:
    paragraphs = _extract_paragraphs(docx_bytes)
    metadata: dict[str, str] = {}
    raw_blocks: list[tuple[int | None, list[str]]] = []

    current_ts: int | None = None
    current_lines: list[str] = []
    in_header = True
    has_timestamps = False

    for style, text in paragraphs:
        upper = text.upper()
        if upper in {"TRANSCRIPT", "END OF TRANSCRIPT"}:
            if upper == "END OF TRANSCRIPT":
                break
            continue

        if in_header:
            hm = HEADER_FIELD_RE.match(text)
            if hm:
                metadata[hm.group(1).lower()] = hm.group(2).strip()
                continue

        ts_sec = parse_timestamp_to_seconds(text)
        if ts_sec is not None:
            in_header = False
            has_timestamps = True
            if current_lines or current_ts is not None:
                raw_blocks.append((current_ts, current_lines))
            current_ts = ts_sec
            current_lines = []
            continue

        in_header = False
        current_lines.append(text)

    if current_lines or current_ts is not None:
        raw_blocks.append((current_ts, current_lines))

    segments: list[ParsedSegment] = []
    if has_timestamps:
        # Filter out empty blocks and compute end_sec from next segment start
        non_empty = [(ts or 0, lines) for ts, lines in raw_blocks if any(l.strip() for l in lines)]
        for idx, (start_sec, lines) in enumerate(non_empty):
            end_sec = non_empty[idx + 1][0] if idx + 1 < len(non_empty) else None
            raw_text = "\n".join(lines).strip()
            clean_text = clean_whisper_text(raw_text)
            segments.append(
                ParsedSegment(
                    seq=idx,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    timestamp_label=seconds_to_label(start_sec),
                    raw_text=raw_text,
                    clean_text=clean_text or raw_text,
                )
            )
    else:
        combined = "\n".join(line for _, lines in raw_blocks for line in lines).strip()
        if combined:
            for idx, chunk in enumerate(_chunk_long_text(combined)):
                clean_text = clean_whisper_text(chunk)
                segments.append(
                    ParsedSegment(
                        seq=idx,
                        start_sec=0,
                        end_sec=None,
                        timestamp_label="00:00:00",
                        raw_text=chunk,
                        clean_text=clean_text or chunk,
                    )
                )

    word_count = sum(len(seg.clean_text.split()) for seg in segments)
    return ParsedTranscript(
        metadata=metadata,
        segments=segments,
        has_timestamps=has_timestamps,
        word_count=word_count,
    )


def parse_docx_file(path: Path) -> ParsedTranscript:
    return parse_docx_bytes(path.read_bytes())
