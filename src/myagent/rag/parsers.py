"""Document parsers for ingestion: txt/md, PDF, DOCX, HTML.

Heavy parsers degrade gracefully: a missing optional dependency produces a
clear error instead of crashing ingestion.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

from ..errors import RetrievalError
from ..utils import run_sync

MAX_DOCUMENT_CHARS = 2_000_000  # ~500K tokens; bigger files should be split upstream

_MARKDOWN_NOISE = re.compile(r"<[^>]+>|\{[^}]{0,80}\}")


def parse_file(path: Path | str) -> tuple[str, list[tuple[int, int, int]] | None]:
    """Parse a file into text plus an optional (start, end, page) offset map."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in (".txt", ".md", ".markdown", ".rst", ""):
        text = path.read_text(encoding="utf-8", errors="replace")
        return _clean(text), None
    if suffix == ".pdf":
        return run_sync(_parse_pdf, path)
    if suffix in (".docx",):
        return run_sync(_parse_docx, path)
    if suffix in (".html", ".htm"):
        return _clean(_parse_html(path.read_text(encoding="utf-8", errors="replace"))), None
    if suffix in (".json", ".yaml", ".yml", ".csv", ".py", ".jsonl", ".sql"):
        return _clean(path.read_text(encoding="utf-8", errors="replace")), None
    raise RetrievalError(f"unsupported file type '{suffix}' for knowledge ingestion")


def parse_bytes(data: bytes, filename: str) -> tuple[str, list[tuple[int, int, int]] | None]:
    """Parse uploaded bytes by filename extension (API uploads)."""
    import tempfile

    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        return run_sync(_parse_pdf_bytes, data)
    if suffix == ".docx":
        return run_sync(_parse_docx_bytes, data)
    with tempfile.NamedTemporaryFile(suffix=suffix or ".txt", delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    try:
        return parse_file(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _clean(text: str) -> str:
    """Normalize whitespace without destroying Markdown structure."""
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()[:MAX_DOCUMENT_CHARS]


def _parse_pdf(path: Path) -> tuple[str, list[tuple[int, int, int]] | None]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise RetrievalError("PDF support requires the 'rag' extra: pip install 'myagent[rag]'") from exc
    try:
        reader = PdfReader(str(path))
    except Exception as exc:  # noqa: BLE001 - corrupt/encrypted files
        raise RetrievalError(f"cannot read PDF '{path.name}': {exc}") from exc
    parts: list[str] = []
    page_map: list[tuple[int, int, int]] = []
    offset = 0
    for number, page in enumerate(reader.pages, 1):
        page_text = (page.extract_text() or "").strip()
        page_map.append((offset, offset + len(page_text) + 1, number))
        parts.append(page_text)
        offset += len(page_text) + 1  # +1 for the join newline
    return _clean("\n".join(parts)), page_map


def _parse_pdf_bytes(data: bytes) -> tuple[str, list[tuple[int, int, int]] | None]:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    try:
        return _parse_pdf(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _parse_docx(path: Path) -> tuple[str, list[tuple[int, int, int]] | None]:
    try:
        import docx  # python-docx
    except ImportError as exc:  # pragma: no cover
        raise RetrievalError("DOCX support requires the 'rag' extra: pip install 'myagent[rag]'") from exc
    document = docx.Document(str(path))
    paragraphs = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:  # tables carry real content in business docs
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                paragraphs.append(" | ".join(cells))
    return _clean("\n".join(paragraphs)), None


def _parse_docx_bytes(data: bytes) -> tuple[str, list[tuple[int, int, int]] | None]:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    try:
        return _parse_docx(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _parse_html(raw: str) -> str:
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:  # pragma: no cover
        raise RetrievalError("HTML support requires the 'rag' extra: pip install 'myagent[rag]'") from exc
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n")
    return re.sub(r"\n{3,}", "\n\n", text)


def guess_title(path: Path | str, text: str) -> str:
    """Best-effort title: first Markdown heading, else the filename stem."""
    for line in text.splitlines()[:20]:
        line = line.strip()
        if line.startswith("#"):
            return _MARKDOWN_NOISE.sub("", line.lstrip("#").strip())[:120]
    return Path(path).stem


__all__ = ["guess_title", "parse_bytes", "parse_file"]
