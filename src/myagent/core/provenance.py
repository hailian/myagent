"""Evidence pool: one run-wide ledger of citable sources with stable indexes.

提交前的问题：召回块（loops.knowledge_block）、knowledge_search、web_search 三套
来源各自从 [1] 编号——kb_qa 同时启用前两者，正文里的 [1] 无法判定指哪个来源；
工具路径的引用只落 ToolResult.metadata（run_tools 从不读取），永不进入 run.citations。

台账把一个 run 内所有可引用来源统一编号（同一 chunk/URL 复用编号），检索类工具先
登记再渲染，循环最终引用直接取台账；审批停车时随 run.citations 持久化，恢复时
``adopt`` 按原编号接回。并行 fan-out 下 ``register`` 是无 await 的同步段，编号不会相撞。

正文解析（find_markers / resolve_citations）：从回答文本里识别 `[n]` 引用标记，
回填台账条目的 cited 与句级 spans（被支撑结论的原文区间），台账外的编号进
invalid_markers。运行期（runner 收口）与评测器（evals/metrics.py）共用同一正则。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..utils import truncate_text

SUPPORT_TEXT_LIMIT = 8_000  # 单条工具输出作为支撑文本的长度上限
MAX_SUPPORT_TEXTS = 20  # 支撑文本条数上限（超出丢最旧）

# ───────────────────────── 正文引用标记解析 ─────────────────────────

# [1] / [1, 2] / [1，2] / [1-3]；范围展开为逐个编号
CITATION_RE = re.compile(r"\[(\d+(?:\s*[,，]\s*\d+|\s*-\s*\d+)*)\]")
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
# 全角 → 半角（逐字符替换，长度不变——扫描位置与原文偏移一一对应）
_FULLWIDTH_MAP = {ord(char) + 0xFEE0: ord(char) for char in "0123456789"}
_FULLWIDTH_MAP[0xFF0C] = ord(",")  # ，→ ,

# 句末终止符（中英文句号/问号/叹号/分号 + 换行）
_SENTENCE_END_RE = re.compile(r"[。！？；;.!?\n]")


@dataclass
class Marker:
    """One inline citation marker occurrence in the answer text."""

    index: int  # 展开后的单个编号（[1-3] 产出 3 个 Marker）
    start: int  # 整个括号分组在原文中的起点
    end: int


@dataclass
class Resolution:
    """resolve_citations 的结果：被引编号、越界编号与逐标记位置。"""

    markers: list[Marker] = field(default_factory=list)
    cited_indexes: list[int] = field(default_factory=list)  # 首次出现序
    invalid_markers: list[int] = field(default_factory=list)  # 台账中没有的编号
    inline: bool = True  # False = 正文无行内标记，标记只出现在文末「来源：」行


def _masked_text(text: str) -> str:
    """归一化全角并遮蔽代码区（围栏块/行内代码逐字符替换为空格，长度不变）。"""
    normalized = text.translate(_FULLWIDTH_MAP)
    masked = _FENCE_RE.sub(lambda m: " " * len(m.group()), normalized)
    masked = _INLINE_CODE_RE.sub(lambda m: " " * len(m.group()), masked)
    return masked


def _expand_marker_numbers(group: str) -> list[int]:
    numbers: list[int] = []
    for part in re.split(r"[,，]", group):
        part = part.strip()
        if "-" in part:
            left, _, right = part.partition("-")
            try:
                low, high = int(left), int(right)
            except ValueError:
                continue
            if 0 < low <= high <= 999:
                numbers.extend(range(low, high + 1))
            continue
        if part.isdigit():
            number = int(part)
            if 0 < number <= 9999:
                numbers.append(number)
    return numbers


def find_markers(answer: str) -> list[Marker]:
    """识别回答文本中的引用标记（跳过 markdown 链接 `[1](url)` 与代码区）。"""
    masked = _masked_text(answer)
    markers: list[Marker] = []
    for match in CITATION_RE.finditer(masked):
        tail = masked[match.end() : match.end() + 1]
        if tail == "(":  # markdown 链接，不是引用
            continue
        for number in _expand_marker_numbers(match.group(1)):
            markers.append(Marker(index=number, start=match.start(), end=match.end()))
    return markers


def _sentence_span(text: str, position: int) -> tuple[int, int]:
    """包含 position 的句子区间（按句末终止符切分；终止符本身归前一句）。"""
    start = 0
    for match in _SENTENCE_END_RE.finditer(text, 0, position):
        start = match.end()
    end_match = _SENTENCE_END_RE.search(text, position)
    end = end_match.end() if end_match else len(text)
    return start, end


def _paragraph_span(text: str, position: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return start, len(text) if end < 0 else end


def _trailing_sources_block(text: str, markers: list[Marker]) -> bool:
    """正文无行内标记、标记只出现在末尾「来源/参考」行——attribution 退化为全文。"""
    if not markers:
        return False
    first_inline = next((m for m in markers if not _line_is_source_label(text, m.start)), None)
    return first_inline is None


def _line_is_source_label(text: str, position: int) -> bool:
    line_start = text.rfind("\n", 0, position) + 1
    line = text[line_start : text.find("\n", line_start) if text.find("\n", line_start) >= 0 else len(text)]
    stripped = line.strip()
    head = stripped[:12]
    return stripped.startswith(("来源", "参考", "依据", "Sources", "References")) or head.rstrip("：:").strip() in (
        "来源",
        "参考",
        "依据",
    )


def resolve_citations(answer: str, pool: EvidencePool) -> Resolution:
    """解析正文标记并回填台账：cited 与句级 spans（被支撑结论的原文区间）。

    归属三级：标记所在句（含紧随句末标点的标记）；同段落无行内标记时归该段；
    只有文末「来源：[n]」行时归全文。
    """
    resolution = Resolution()
    raw_markers = find_markers(answer)
    if not raw_markers:
        return resolution
    whole_text_span = (0, len(answer))
    if _trailing_sources_block(answer, raw_markers):
        resolution.inline = False
    for marker in raw_markers:
        source = pool.get(marker.index)
        if source is None:
            if marker.index not in resolution.invalid_markers:
                resolution.invalid_markers.append(marker.index)
            continue
        if marker.index not in resolution.cited_indexes:
            resolution.cited_indexes.append(marker.index)
        resolution.markers.append(marker)
        source.cited = True
        if resolution.inline:
            span = _sentence_span(answer, marker.end)
            if span[0] == span[1]:  # 空句（标记前无正文）：退回段落
                span = _paragraph_span(answer, marker.start)
            if span[0] == span[1]:
                span = whole_text_span
        else:
            span = whole_text_span  # 文末来源行：全文归属
        if list(span) not in source.spans:
            source.spans.append(list(span))
    return resolution



@dataclass
class Source:
    """One citable entry in the ledger."""

    index: int
    kind: str = "kb"  # kb | web
    document_id: str = ""
    title: str = ""
    source: str = ""
    page: int | None = None
    chunk_id: str = ""
    score: float = 0.0
    text: str = ""  # 完整正文（ grounding 支撑判定用；web 来源为 snippet）
    snippet: str = ""
    key: str = ""
    tool: str = ""
    cited: bool = False
    spans: list[list[int]] = field(default_factory=list)
    support: float | None = None
    vector_score: float | None = None
    lexical_score: float | None = None
    fused_score: float | None = None
    rerank_score: float | None = None


class EvidencePool:
    """Run 级证据台账；挂在 ``ToolContext.evidence``，由 runner 创建、循环与工具共用。"""

    def __init__(self) -> None:
        self._sources: dict[int, Source] = {}
        self._keys: dict[str, int] = {}
        self._next_index = 1
        self._support_texts: list[str] = []

    # ───────────────────────── registration ─────────────────────────
    def register(self, hits: list[Any], *, kind: str = "kb", tool: str = "") -> list[Source]:
        """登记一批检索命中；命中对象鸭子类型读取（RetrievedChunk / SearchHit / 测试桩）。

        同键命中（批内重复或跨批重复）折叠为同一编号——返回列表按批内首次出现序、不含重复。
        """
        sources: list[Source] = []
        for hit in hits or []:
            key = self._key_of(hit, kind)
            existing = self._keys.get(key)
            if existing is not None:
                source = self._sources[existing]
                if source not in sources:
                    sources.append(source)
                continue
            sources.append(self._add(hit, kind, key, tool))
        return sources

    @staticmethod
    def _key_of(hit: Any, kind: str) -> str:
        if kind == "web":
            url = str(getattr(hit, "url", "") or "")
            return f"web:{url}"
        chunk_id = str(getattr(hit, "chunk_id", "") or "")
        if chunk_id:
            return f"kb:{chunk_id}"
        document_id = str(getattr(hit, "document_id", "") or "")
        page = getattr(hit, "page", None)
        title = str(getattr(hit, "title", "") or "")
        return f"kb:{document_id}/{page}/{title}"

    def _add(self, hit: Any, kind: str, key: str, tool: str) -> Source:
        text = str(getattr(hit, "text", None) or getattr(hit, "content", "") or "")
        if kind == "web":
            url = str(getattr(hit, "url", "") or "")
            body = str(getattr(hit, "snippet", "") or text)
            source = Source(
                index=self._next_index,
                kind="web",
                title=str(getattr(hit, "title", "") or ""),
                source=url,
                score=float(getattr(hit, "score", 0.0) or 0.0),
                text=body,
                snippet=body[:200],
                key=key,
                tool=tool,
            )
        else:
            body = text
            source = Source(
                index=self._next_index,
                kind="kb",
                document_id=str(getattr(hit, "document_id", "") or ""),
                title=str(getattr(hit, "title", "") or ""),
                source=str(getattr(hit, "source", "") or ""),
                page=getattr(hit, "page", None),
                chunk_id=str(getattr(hit, "chunk_id", "") or ""),
                score=float(getattr(hit, "score", 0.0) or 0.0),
                text=body,
                snippet=body[:200],
                key=key,
                tool=tool,
                vector_score=getattr(hit, "vector_score", None),
                lexical_score=getattr(hit, "lexical_score", None),
                fused_score=getattr(hit, "fused_score", None),
                rerank_score=getattr(hit, "rerank_score", None),
            )
        self._next_index += 1
        self._sources[source.index] = source
        self._keys[key] = source.index
        return source

    def adopt(self, citations: list[dict[str, Any]]) -> None:
        """审批恢复：按持久化的引用清单接回台账（保留原编号；正文全文不落库，text 退化为 snippet）。"""
        for item in citations or []:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            if index in self._sources:
                continue
            source = Source(
                index=index,
                kind=str(item.get("kind") or "kb"),
                document_id=str(item.get("document_id") or ""),
                title=str(item.get("title") or ""),
                source=str(item.get("source") or ""),
                page=item.get("page"),
                chunk_id=str(item.get("chunk_id") or ""),
                score=float(item.get("score") or 0.0),
                text=str(item.get("snippet") or ""),
                snippet=str(item.get("snippet") or ""),
                cited=bool(item.get("cited")),
                spans=[list(span) for span in item.get("spans") or []],
                support=item.get("support"),
                vector_score=item.get("vector_score"),
                lexical_score=item.get("lexical_score"),
                fused_score=item.get("fused_score"),
                rerank_score=item.get("rerank_score"),
            )
            # Source 对象没有 url 属性（web 的 URL 存在 source.source），不走 _key_of
            if source.kind == "web":
                source.key = f"web:{source.source}"
            elif source.chunk_id:
                source.key = f"kb:{source.chunk_id}"
            else:
                source.key = f"kb:{source.document_id}/{source.page}/{source.title}"
            self._sources[index] = source
            self._keys.setdefault(source.key, index)
            self._next_index = max(self._next_index, index + 1)

    # ───────────────────────── support & access ─────────────────────────
    def add_support(self, tool: str, output: str) -> None:
        """登记本 run 的工具输出作为支撑文本（订单/计算等非检索工具的事实来源）。"""
        text = truncate_text(output or "", SUPPORT_TEXT_LIMIT)
        if not text.strip():
            return
        self._support_texts.append(text)
        if len(self._support_texts) > MAX_SUPPORT_TEXTS:
            del self._support_texts[: len(self._support_texts) - MAX_SUPPORT_TEXTS]

    def get(self, index: int) -> Source | None:
        return self._sources.get(index)

    def sources(self) -> list[Source]:
        """台账全部来源（按编号序；接地支撑判定与引用清单共用）。"""
        return sorted(self._sources.values(), key=lambda s: s.index)

    def support_texts(self) -> list[str]:
        """本 run 登记的工具输出（接地支撑文本）。"""
        return list(self._support_texts)

    def citations(self) -> list[dict[str, Any]]:
        """台账全部来源的引用清单（按编号序；cited/spans 由正文解析回填）。"""
        return [self.citation(source) for source in self.sources()]

    def citation(self, source: Source) -> dict[str, Any]:
        return {
            "index": source.index,
            "kind": source.kind,
            "document_id": source.document_id,
            "title": source.title,
            "source": source.source,
            "page": source.page,
            "chunk_id": source.chunk_id,
            "score": round(source.score, 4),
            "snippet": source.snippet,
            "cited": source.cited,
            "spans": source.spans,
            "support": source.support,
            "vector_score": round(source.vector_score, 4) if source.vector_score is not None else None,
            "lexical_score": round(source.lexical_score, 4) if source.lexical_score is not None else None,
            "fused_score": round(source.fused_score, 4) if source.fused_score is not None else None,
            "rerank_score": round(source.rerank_score, 4) if source.rerank_score is not None else None,
        }

    def evidence_texts(self) -> list[str]:
        """接地支撑判定用的全部依据文本：来源正文 + 工具输出。"""
        texts = [source.text for source in self.sources() if source.text]
        return [*texts, *self._support_texts]

    def render(self, sources: list[Source]) -> str:
        """按台账编号渲染资料块（与召回块历史格式一致）。"""
        lines = []
        for source in sources:
            page = f"（第 {source.page} 页）" if source.page else ""
            lines.append(f"[{source.index}] {source.title}{page}\n{source.text}")
        return "\n\n".join(lines)


__all__ = ["EvidencePool", "Marker", "Resolution", "Source", "CITATION_RE", "find_markers", "resolve_citations"]
