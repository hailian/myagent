"""Document parsers for ingestion: txt/md, PDF, DOCX, HTML.

Heavy parsers degrade gracefully: a missing optional dependency produces a
clear error instead of crashing ingestion.
"""

from __future__ import annotations

import html
import logging
import re
from pathlib import Path
from typing import Any

from ..errors import InvalidDocumentError, RetrievalError

logger = logging.getLogger(__name__)

MAX_DOCUMENT_CHARS = 2_000_000  # ~500K tokens; bigger files should be split upstream

# DOCX 解压后总量上限（全库核对六 中-18）：上传接口的 20MB 限制按**压缩后**字节
# 计——高压缩比的 document.xml（实测 0.28MB 压缩 → ~240MB XML）解压放大后被
# python-docx 全量物化，20MB 上限内可造出 ~17GB 的 XML 把 API 进程打爆。zip 条目
# 的未压缩大小在解析前即可廉价读取，超限直接拒绝并给可操作的指引。
_MAX_DOCX_UNCOMPRESSED = 64 * 1024 * 1024


def _docx_uncompressed_size(path: Path) -> int:
    import zipfile

    try:
        with zipfile.ZipFile(path) as archive:
            return int(sum(info.file_size for info in archive.infolist()))
    except zipfile.BadZipFile as exc:
        raise InvalidDocumentError(f"cannot read DOCX '{path.name}': {exc}") from exc

_MARKDOWN_NOISE = re.compile(r"<[^>]+>|\{[^}]{0,80}\}")


def parse_file(path: Path | str, ocr: Any | None = None) -> tuple[str, list[tuple[int, int, int]] | None]:
    """Parse a file into text plus an optional (start, end, page) offset map.

    ``ocr`` is an :class:`~myagent.config.OCRSettings`; when the PDF's text
    layer is (nearly) empty, the OCR fallback renders pages and runs
    PP-OCRv6-small instead.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in (".txt", ".md", ".markdown", ".rst", ""):
        text = path.read_text(encoding="utf-8", errors="replace")
        return _clean(text), None
    if suffix == ".pdf":
        return _parse_pdf(path, ocr)
    if suffix in (".docx",):
        return _parse_docx(path)
    if suffix in (".html", ".htm"):
        return _clean(_parse_html(path.read_text(encoding="utf-8", errors="replace"))), None
    if suffix in (".json", ".yaml", ".yml", ".csv", ".py", ".jsonl", ".sql"):
        return _clean(path.read_text(encoding="utf-8", errors="replace")), None
    raise InvalidDocumentError(f"unsupported file type '{suffix}' for knowledge ingestion")


def parse_bytes(data: bytes, filename: str, ocr: Any | None = None) -> tuple[str, list[tuple[int, int, int]] | None]:
    """Parse uploaded bytes by filename extension (API uploads)."""
    import tempfile

    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        return _parse_pdf_bytes(data, ocr)
    if suffix == ".docx":
        return _parse_docx_bytes(data)
    with tempfile.NamedTemporaryFile(suffix=suffix or ".txt", delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    try:
        return parse_file(temp_path, ocr=ocr)  # ocr 透传（此前被丢弃——txt/md 类暂不涉 OCR，但接口应一致）
    finally:
        temp_path.unlink(missing_ok=True)


def _clean(text: str) -> str:
    """Normalize whitespace without destroying Markdown structure."""
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()[:MAX_DOCUMENT_CHARS]


def _clean_page(text: str) -> str:
    """单页清洗（全库核对二 中-13）：实体/换行规整逐页进行，page_map 偏移才能与
    清洗后的文本对齐——原实现在整篇 join 后统一 _clean，实体解码与空白收缩
    使页界随清洗漂移（每处 1-5 字符、跨页累积）。"""
    text = html.unescape(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def _pdf_pages(reader: Any) -> tuple[str, list[tuple[int, int, int]]]:
    """从已打开的 PDF reader 提取全文与页码映射（清洗后的偏移，对齐 chunking）。"""
    parts: list[str] = []
    page_map: list[tuple[int, int, int]] = []
    offset = 0
    for number, page in enumerate(reader.pages, 1):
        page_text = _clean_page(page.extract_text() or "")
        page_map.append((offset, offset + len(page_text), number))
        if page_text:
            parts.append(page_text)
            offset += len(page_text) + 1  # +1 for the join newline
    return "\n".join(parts)[:MAX_DOCUMENT_CHARS], page_map


def _parse_pdf(path: Path, ocr: Any | None = None) -> tuple[str, list[tuple[int, int, int]] | None]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise RetrievalError("PDF support requires the 'rag' extra: pip install 'myagent[rag]'") from exc
    try:
        reader = PdfReader(str(path))
    except Exception as exc:  # noqa: BLE001 - corrupt/encrypted files
        raise InvalidDocumentError(f"cannot read PDF '{path.name}': {exc}") from exc
    text, page_map = _pdf_pages(reader)
    if ocr is not None and _should_ocr(text, ocr):
        return _parse_pdf_with_ocr(path, ocr)
    return text, page_map


def _should_ocr(text: str, ocr: Any) -> bool:
    mode = getattr(ocr, "enabled", "auto")
    if mode == "off":
        return False
    if mode == "always":
        return True
    return len(text.strip()) < getattr(ocr, "min_text_chars", 30)


def _parse_pdf_with_ocr(path: Path, ocr: Any) -> tuple[str, list[tuple[int, int, int]] | None]:
    """Render pages (pymupdf) and run PP-OCRv6-small over them."""
    try:
        from .ocr_ppocrv6 import get_ocr
    except ImportError as exc:  # pragma: no cover - onnxruntime/pymupdf/cv2 missing
        raise InvalidDocumentError(
            "扫描版 PDF 需要 OCR 支持：请部署 pip install 'myagent[ocr]'（onnxruntime/pymupdf/opencv）后重试"
        ) from exc
    model_dir = getattr(ocr, "model_dir", None) or Path("data/models/ppocrv6")
    pipeline = get_ocr(
        model_dir,
        dpi=getattr(ocr, "dpi", 200),
        max_pages=getattr(ocr, "max_pages", 50),
        deskew=getattr(ocr, "deskew", True),
    )
    logger.info("PDF '%s' has no usable text layer; running PP-OCRv6 small OCR", path.name)
    return pipeline.recognize_pdf(path)


def _parse_pdf_bytes(data: bytes, ocr: Any | None = None) -> tuple[str, list[tuple[int, int, int]] | None]:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
        handle.write(data)
        temp_path = Path(handle.name)
    try:
        return _parse_pdf(temp_path, ocr)
    finally:
        temp_path.unlink(missing_ok=True)


def _parse_docx(path: Path) -> tuple[str, list[tuple[int, int, int]] | None]:
    try:
        import docx  # python-docx
    except ImportError as exc:  # pragma: no cover
        raise RetrievalError("DOCX support requires the 'rag' extra: pip install 'myagent[rag]'") from exc
    uncompressed = _docx_uncompressed_size(path)
    if uncompressed > _MAX_DOCX_UNCOMPRESSED:
        limit_mb = _MAX_DOCX_UNCOMPRESSED // 1024 // 1024
        raise InvalidDocumentError(
            f"DOCX '{path.name}' 解压后约 {uncompressed / 1024 / 1024:.0f}MB，超过 {limit_mb}MB 上限"
            "（高压缩比文件可解压放大数百倍）；请拆分后分别上传"
        )
    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001 - 损坏/非 zip 文件：用户输入错误 → 领域异常而非裸 500（全库核对四 低-23，与 PDF 路径同口径）
        raise InvalidDocumentError(f"cannot read DOCX '{path.name}': {exc}") from exc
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
