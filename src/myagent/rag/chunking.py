"""Document chunking for RAG ingestion.

Strategy: recursive splitting on structural separators (Markdown headings →
blank lines → sentences → hard wrap) with overlap, so chunks respect document
structure instead of cutting mid-sentence. Sizes are in characters (~tokens
for CJK) and each chunk carries its position for citation display.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING_RE = re.compile(r"^#{1,6}\s", re.M)
_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;.])\s*")


@dataclass
class Chunk:
    text: str
    index: int
    heading: str = ""  # nearest enclosing Markdown heading, if any


def _split_by_separators(text: str, size: int) -> list[str]:
    """Recursive splitting: try the finest separator that yields pieces < size."""
    if len(text) <= size:
        return [text] if text.strip() else []
    for splitter in (
        lambda t: _HEADING_RE.split(t) and list(re.split(r"(?=^#{1,6}\s)", t, flags=re.M)),
        lambda t: t.split("\n\n"),
        lambda t: _SENTENCE_RE.split(t),
        lambda t: t.split("\n"),
    ):
        pieces = [p.strip() for p in splitter(text) if p.strip()]
        if len(pieces) > 1 and all(len(p) <= size for p in pieces):
            return pieces
        if len(pieces) > 1:
            # Recurse into oversized pieces instead of hard-cutting.
            merged: list[str] = []
            for piece in pieces:
                merged.extend(_split_by_separators(piece, size) if len(piece) > size else [piece])
            return merged
    # Last resort: hard wrap.
    return [text[i : i + size] for i in range(0, len(text), size) if text[i : i + size].strip()]


def _pack(pieces: list[str], size: int, overlap: int) -> list[str]:
    """Merge small pieces up to ``size``, keeping ``overlap`` chars of context."""
    chunks: list[str] = []
    buffer = ""
    for piece in pieces:
        if buffer and len(buffer) + len(piece) + 1 > size:
            chunks.append(buffer)
            buffer = buffer[-overlap:] + "\n" + piece if overlap and len(buffer) > overlap else piece
        else:
            buffer = f"{buffer}\n{piece}" if buffer else piece
    if buffer.strip():
        chunks.append(buffer)
    return chunks


def chunk_text(
    text: str,
    *,
    size: int = 500,
    overlap: int = 80,
    title: str = "",
) -> list[Chunk]:
    """Split ``text`` into overlapping chunks of ~``size`` characters."""
    if not text or not text.strip():
        return []
    size = max(50, size)
    overlap = max(0, min(overlap, size // 2))
    pieces = _split_by_separators(text.strip(), size)
    packed = _pack(pieces, size, overlap)
    chunks: list[Chunk] = []
    current_heading = ""
    for index, body in enumerate(packed):
        heading_match = re.match(r"^(#{1,6}\s.+)$", body.split("\n", 1)[0])
        if heading_match:
            current_heading = heading_match.group(1).strip()[:120]
        prefix = f"[{title}] " if title and index == 0 and len(packed) > 1 else ""
        chunks.append(Chunk(text=f"{prefix}{body}", index=index, heading=current_heading))
    return chunks


def chunk_with_metadata(
    text: str,
    *,
    size: int = 500,
    overlap: int = 80,
    title: str = "",
    page_map: list[tuple[int, int]] | None = None,
) -> list[dict]:
    """Chunk and attach 1-based page numbers when a page offset map is given.

    ``page_map`` maps (start_offset, end_offset) → page number, as produced by
    the PDF parser.
    """
    chunks = chunk_text(text, size=size, overlap=overlap, title=title)
    out: list[dict] = []
    offset = 0
    for chunk in chunks:
        page = None
        if page_map:
            for start, end, number in page_map:
                if start <= offset < end:
                    page = number
                    break
        out.append(
            {
                "text": chunk.text,
                "index": chunk.index,
                "heading": chunk.heading,
                "page": page,
            }
        )
        offset += len(chunk.text)
    return out


__all__ = ["Chunk", "chunk_text", "chunk_with_metadata"]
