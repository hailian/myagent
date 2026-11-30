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
# 中文句读零宽切分；ASCII 的 . 与 ; 只在**后随空白**时切分（全库核对四 中-11）：
# 原正则 lookbehind 含 `.` 且 `\s*` 允许空匹配——"192.168.1.1" 被切成
# "192.\n168.\n1.\n1"，块文本系统性偏离原文，点式标识符（IP/版本号/日期）的
# 嵌入、BM25 精确匹配与引用展示三处同时失效。
_SENTENCE_RE = re.compile(r"(?<=[。！？!?；])\s*|(?<=[.;])[ \t]+")


@dataclass
class Chunk:
    text: str
    index: int
    heading: str = ""  # nearest enclosing Markdown heading, if any
    # 主内容（不含 overlap 尾巴与标题前缀）在**原文**中的起点——page_map 对齐用
    # （全库核对二 中-13：原实现按"含前缀与尾巴的块文本长度"累计偏移，页码随块
    # 重叠系统性漂移、尾块丢页码）。
    start: int | None = None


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


def _pieces_with_spans(text: str, size: int) -> list[tuple[str, int, int]]:
    """切分为 (piece, start, end)——piece 在 ``text`` 中的原文区间。

    split 产物均经过 strip，仍是 text 的精确子串，用 find 顺序回定位即可；
    硬切兜底路径的位置直接可得。
    """
    pieces = _split_by_separators(text, size)
    spans: list[tuple[str, int, int]] = []
    cursor = 0
    for piece in pieces:
        start = text.find(piece, cursor)
        if start < 0:  # 理论不可达；兜底放弃追踪（页码置 None，不影响文本本身）
            spans.append((piece, -1, -1))
            continue
        cursor = start + len(piece)
        spans.append((piece, start, start + len(piece)))
    return spans


def _pack(items: list[tuple[str, int, int]], size: int, overlap: int) -> list[tuple[str, int]]:
    """Merge small pieces up to ``size``, keeping ``overlap`` chars of context.

    返回 (packed_text, primary_start)：primary_start 是该块**主内容**（新 piece，
    不含上一块的 overlap 尾巴）在原文中的起点，供页码对齐（全库核对二 中-13）。
    """
    chunks: list[tuple[str, int]] = []
    buffer = ""
    primary_start = -1
    for piece, start, _end in items:
        if buffer and len(buffer) + len(piece) + 1 > size:
            chunks.append((buffer, primary_start))
            buffer = buffer[-overlap:] + "\n" + piece if overlap and len(buffer) > overlap else piece
            primary_start = start  # 新块主内容从该 piece 起；overlap 尾是上一块的重复
        else:
            buffer = f"{buffer}\n{piece}" if buffer else piece
            if primary_start < 0:
                primary_start = start
    if buffer.strip():
        chunks.append((buffer, primary_start))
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
    stripped = text.strip()
    lead = len(text) - len(text.lstrip())  # 原文起点 = strip 掉的前导空白 + 块内偏移
    packed = _pack(_pieces_with_spans(stripped, size), size, overlap)
    chunks: list[Chunk] = []
    current_heading = ""
    for index, (body, primary_start) in enumerate(packed):
        heading_match = re.match(r"^(#{1,6}\s.+)$", body.split("\n", 1)[0])
        if heading_match:
            current_heading = heading_match.group(1).strip()[:120]
        prefix = f"[{title}] " if title and index == 0 and len(packed) > 1 else ""
        start = lead + primary_start if primary_start >= 0 else None
        chunks.append(Chunk(text=f"{prefix}{body}", index=index, heading=current_heading, start=start))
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
    the PDF parser. 页码按块**主内容的原文起点**判定（全库核对二 中-13）：原实现
    按含标题前缀与 overlap 尾的块文本长度累计偏移，页码随块重叠系统性漂移、
    尾块超出页界后恒为 None。
    """
    chunks = chunk_text(text, size=size, overlap=overlap, title=title)
    out: list[dict] = []
    for chunk in chunks:
        page = None
        if page_map and chunk.start is not None:
            for start, end, number in page_map:
                if start <= chunk.start < end:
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
    return out


__all__ = ["Chunk", "chunk_text", "chunk_with_metadata"]
