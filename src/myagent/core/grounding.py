"""Answer-level grounding check: claim splitting + lexical support + verdict.

参照 Enterprise-RAG-System 的 hallucination_checker（NLI 蕴含闸门）的**意图**，但
避开其三个硬伤：整段答案取前 512 字符对块前缀取 max——一个相关块就能让大半编造的
答案过关；三分类 NLI 直接 max(logits) 没有 softmax 也没有选蕴含列；空召回时检查器
恰好跳过。这里逐结论检查：数字核对（全角/千分位/中文数字归一，习语豁免）+ 词法
支撑（归一化包含 or 内容词召回率），代理分档 strict/advisory，动作 flag/annotate/
block 可配且默认 flag（只记录不改写）。NLI/LLM 语义层是可选升级，接口预留
（provider 字段），失败一律回落词法。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .provenance import EvidencePool, Marker, Resolution, find_markers

logger = logging.getLogger(__name__)

UNGROUNDED_MESSAGE = (
    "抱歉，这个回答未能通过与检索资料的核对，为避免误导已不再展示。请换个问法，或补充背景后再试。"
)

# 弃答表述：证据缺失时模型如实说"没找到"——这是接地而非编造
ABSTAIN_PATTERNS = (
    re.compile(r"知识库中未找到"),
    re.compile(r"未(找到|检索到|查询到|找到相关)[^。]{0,12}(资料|文档|政策|依据|相关内容|记录)"),
    re.compile(r"资料(中|里)没有[^。]{0,10}(相关|直接)"),
    re.compile(r"没有找到[^。]{0,12}(资料|文档|政策|依据|相关)"),
    re.compile(r"No relevant documents", re.I),
    re.compile(r"not found in the (knowledge|documents|provided)", re.I),
)

# 结论文本里的噪声：客套/收尾/追问建议不算结论
_NOISE_RE = re.compile(
    r"^(谢谢|感谢|不客气|你好|您好|欢迎|祝|希望(这|以上|能)|如(有|果)其他|还有其他|随时|以上希望|请问|需要我|可以告诉我|想知道)"
)
_QUESTION_RE = re.compile(r"[？?]\s*$")
# 切分符已吃掉句末问号——以语气词收尾或疑问词开头同样视为问句（追问建议不是结论）
_QUESTION_HINT_RE = re.compile(r"(?:吗|呢|么)$")
_QUESTION_STARTERS = ("您想", "你想", "要不要", "能不能", "可不可以", "如何", "怎么", "什么", "哪里", "哪个", "为什么")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_SOURCES_LINE_RE = re.compile(r"^\s{0,6}(来源|参考|依据|Sources?|References?)\s*[：:]")
_BULLET_RE = re.compile(r"^\s{0,6}([-*+]|\d{1,2}[.、)])\s+")

# 习语豁免：这些词里的"数字"不是数量（先从结论扫描副本中剔除）
_IDIOMS = ("一次性", "十分", "万一", "千万", "一定", "一起", "一律", "统一", "不断", "万分")

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 中文数字后跟计量单位才视为数量词（"七天"→7；"一般""一定"不动）
_CN_UNIT_CHARS = "天日月年个元件次条位度倍页步人只辆台笔层期岁周千米克升瓦吨点点钟小时分钟/%"
_CN_NUM_RE = re.compile(r"[零一二两三四五六七八九]+(?:[十百千][零一二两三四五六七八九]*)?")
_ARABIC_RE = re.compile(r"\d+(?:\.\d+)?")
_FULLWIDTH_MAP = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_FULLWIDTH_MAP[0x3000] = 0x20
_WS_RE = re.compile(r"[ \t]+")


def normalize(text: str) -> str:
    """归一化：全角→半角、小写、中文数字（后随计量单位）→阿拉伯数字、压空白。

    结论与依据两侧口径一致（"七天"与"7 天"归一为同一形态），数字核对与包含
    判定才可比。
    """
    lowered = text.translate(_FULLWIDTH_MAP).lower()
    return _WS_RE.sub(" ", convert_cn_numbers(lowered))


def _cn_to_arabic(match: re.Match[str]) -> str:
    token = match.group()

    def parse(seq: str) -> int:
        total, num = 0, 0
        for char in seq:
            if char in _CN_DIGITS:
                num = _CN_DIGITS[char]
            elif char == "十":
                total += (num or 1) * 10
                num = 0
            elif char == "百":
                total += (num or 1) * 100
                num = 0
            elif char == "千":
                total += (num or 1) * 1000
                num = 0
        return total + num

    return str(parse(token))


def convert_cn_numbers(text: str) -> str:
    """把「后随计量单位」的中文数字替换为阿拉伯数字（两侧口径一致，比对才有意义）。"""
    out: list[str] = []
    position = 0
    for match in _CN_NUM_RE.finditer(text):
        tail = text[match.end() : match.end() + 1]
        if tail and tail in _CN_UNIT_CHARS:
            out.append(text[position : match.start()])
            out.append(_cn_to_arabic(match))
            position = match.end()
    out.append(text[position:])
    return "".join(out)


def claim_numbers(claim_text: str) -> list[str]:
    """结论里的全部数量（阿拉伯 + 已换算的中文数字）；习语先行剔除。

    习语剔除必须在中文数字换算**之前**——"一次性"先被换算成"1次性"就再也剥不掉，
    会凭空多出一个数量。引用标记同样先剥（"[1]" 里的 1 不是数量）。
    """
    cleaned = CITATION_STRIP_RE.sub(" ", claim_text)
    for idiom in _IDIOMS:
        cleaned = cleaned.replace(idiom, "")
    return _ARABIC_RE.findall(normalize(cleaned))


def content_tokens(text: str) -> set[str]:
    """内容词集合：中文相邻二元组 + 英数词元（去标点，供召回率计算）。"""
    normalized = normalize(text)
    tokens: set[str] = set()
    for run in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", normalized):
        if re.fullmatch(r"[a-z0-9]+", run):
            tokens.add(run)
            continue
        if len(run) == 1:
            tokens.add(run)
            continue
        tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


@dataclass
class Claim:
    """一个待核对的结论（原文区间保留，事件与归属都要用）。"""

    text: str
    start: int
    end: int


@dataclass
class ClaimCheck:
    text: str
    start: int
    end: int
    support: float = 0.0
    supported: bool = False
    fabricated_numbers: list[str] = field(default_factory=list)
    cited_indexes: list[int] = field(default_factory=list)


@dataclass
class GroundingResult:
    """一次接地检查的完整结论（完整 claims 只进事件，元数据只存摘要）。"""

    checked: bool = False
    method: str = "lexical"  # lexical | nli | llm
    score: float = 1.0  # 有依据结论 / 全部结论
    grounded: bool = True
    abstained: bool = False
    no_evidence: bool = False
    reasons: list[str] = field(default_factory=list)  # no_evidence | fabricated_numbers | low_score | invalid_markers
    claims: list[ClaimCheck] = field(default_factory=list)
    uncited_claims: int = 0  # 有依据但没标编号的结论数（只报告）
    misattributed: list[int] = field(default_factory=list)  # 标错的来源编号（只报告）
    # annotate/block 改写前的原答案（只进 grounding.checked 事件供审计，不进消息元数据）
    original_output: str | None = None


def split_claims(text: str, *, max_claims: int = 40) -> list[Claim]:
    """把回答拆成待核对结论：剔除代码块、标题行、来源行、问句、客套与弃答句。"""
    claims: list[Claim] = []
    # 代码区不产出结论（遮蔽为空白，长度不变）
    masked = re.sub(r"```.*?```|~~~.*?~~~", lambda m: " " * len(m.group()), text, flags=re.S)
    masked = re.sub(r"`[^`\n]*`", lambda m: " " * len(m.group()), masked)
    for line_match in re.finditer(r"[^\n]*", masked):
        raw_line = line_match.group()
        line_start = line_match.start()
        if not raw_line.strip() or _HEADING_RE.match(raw_line) or _SOURCES_LINE_RE.match(raw_line):
            continue
        # 列表标记剥掉，条目本身是结论
        bullet = _BULLET_RE.match(raw_line)
        cut = bullet.end() if bullet else 0
        for match in re.finditer(r"[^。！？；;.!?\n]+", raw_line):
            if match.end() <= cut:
                continue
            segment = match.group()
            stripped = segment.strip()
            if not stripped:
                continue
            cleaned = _NOISE_RE.sub("", stripped).strip()
            cleaned = re.sub(r"\s+", " ", cleaned)
            is_question = bool(_QUESTION_RE.search(cleaned) or _QUESTION_HINT_RE.search(cleaned)) or cleaned.startswith(
                _QUESTION_STARTERS
            )
            if len(cleaned) < 6 or is_question:
                continue
            if any(pattern.search(cleaned) for pattern in ABSTAIN_PATTERNS):
                continue  # 弃答句不是结论
            start = line_start + match.start() + (len(segment) - len(segment.lstrip()))
            claims.append(Claim(text=cleaned, start=start, end=start + len(cleaned)))
            if len(claims) >= max_claims:
                return claims
    return claims


@dataclass
class _Evidence:
    """一次检查的依据集合：来源正文（含标题页码）+ 工具输出 + 用户提问。"""

    texts: list[str]
    tokens: set[str]
    normalized_blob: str
    per_source_tokens: dict[int, set[str]]


def _build_evidence(pool: EvidencePool, query: str, cited_only_sources: list[int] | None = None) -> _Evidence:
    texts: list[str] = []
    per_source_tokens: dict[int, set[str]] = {}
    for source in pool.sources():
        if cited_only_sources is not None and source.index not in cited_only_sources:
            continue
        label = source.title + (f" 第{source.page}页" if source.page else "")
        text = f"{label}\n{source.text}" if source.text else label
        texts.append(text)
        per_source_tokens[source.index] = content_tokens(text)
    for extra in pool.support_texts():
        texts.append(extra)
    if query.strip():
        texts.append(query)
    tokens: set[str] = set()
    for text in texts:
        tokens |= content_tokens(text)
    return _Evidence(texts=texts, tokens=tokens, normalized_blob=normalize(" ".join(texts)), per_source_tokens=per_source_tokens)


def _lexical_support(claim: Claim, evidence: _Evidence) -> tuple[float, list[str]]:
    """词法支撑度：归一化包含 1.0；否则 0.6×内容词召回率 + 0.4×数字命中率。"""
    claim_normalized = normalize(claim.text)
    # 引用标记不参与支撑计算（编号本身不是内容）
    claim_body = CITATION_STRIP_RE.sub(" ", claim_normalized)
    numbers = claim_numbers(claim.text)
    blob = evidence.normalized_blob
    missing: list[str] = [n for n in numbers if n not in blob]
    compact = re.sub(r"[\s，,。.；;：:、\"'()（）\[\]【】]+", "", claim_body)
    if len(compact) >= 6 and compact in re.sub(r"[\s，,。.；;：:、\"'()（）\[\]【】]+", "", blob):
        score = 1.0
    else:
        claim_tokens = content_tokens(claim_body)
        if not claim_tokens:
            score = 1.0 if not missing else 0.4 * (1 - len(missing) / max(1, len(numbers)))
        else:
            recall = len(claim_tokens & evidence.tokens) / len(claim_tokens)
            number_ratio = 1.0 if not numbers else (len(numbers) - len(missing)) / len(numbers)
            score = 0.6 * recall + 0.4 * number_ratio
    return score, missing


CITATION_STRIP_RE = re.compile(r"\[\d+(?:\s*[,，-]\s*\d+)*\]")


def _markers_in_span(markers: list[Marker], start: int, end: int) -> list[int]:
    return [m.index for m in markers if start <= m.start < end]


def check_grounding(
    answer: str,
    pool: EvidencePool,
    *,
    level: str,  # strict | advisory
    query: str = "",
    min_score: float = 0.6,
    min_support: float = 0.45,
    max_claims: int = 40,
    resolution: Resolution | None = None,
) -> GroundingResult:
    """词法层接地检查（同步、零模型调用）。语义层由 GroundingChecker 升级个别结论。"""
    result = GroundingResult(checked=True, method="lexical")
    evidence_texts = pool.evidence_texts()
    abstained = any(pattern.search(answer) for pattern in ABSTAIN_PATTERNS)
    result.abstained = abstained
    if not evidence_texts:
        result.no_evidence = True
        result.score = 0.0
        if level == "strict" and not abstained:
            result.grounded = False
            result.reasons.append("no_evidence")
        else:
            # advisory 无证据不检查；strict 弃答即接地（如实说"未找到"）
            result.grounded = True
            result.score = 1.0 if abstained else result.score
            if abstained:
                result.reasons = []
        result.claims = []
        return result

    claims = split_claims(answer, max_claims=max_claims)
    markers = find_markers(answer) if resolution is None else resolution.markers
    invalid = set(resolution.invalid_markers) if resolution is not None else {
        m.index for m in markers if pool.get(m.index) is None
    }
    cited_indexes = sorted({m.index for m in markers if pool.get(m.index) is not None})
    all_evidence = _build_evidence(pool, query)
    cited_evidence = _build_evidence(pool, query, cited_only_sources=cited_indexes) if cited_indexes else all_evidence

    supported_count = 0
    for claim in claims:
        score, missing = _lexical_support(claim, all_evidence)
        claim_cited = _markers_in_span(markers, claim.start, claim.end)
        fabricated = list(missing)
        supported = score >= min_support and not missing
        if supported:
            supported_count += 1
        if claim_cited:
            # 错标只报告：被引来源单独支撑不住、而别的来源其实支撑得住。
            # 口径用纯内容词召回率（不带数字/包含的加分项）——主判定的 0.4 基础分
            # 会被查询词垫高，被引侧几乎必然过线，错标就检不出来了
            claim_tokens = content_tokens(CITATION_STRIP_RE.sub(" ", normalize(claim.text)))
            if claim_tokens:
                cited_recall = len(claim_tokens & cited_evidence.tokens) / len(claim_tokens)
                if cited_recall < min_support:
                    best_other = 0.0
                    best_other_index: int | None = None
                    for index, tokens in all_evidence.per_source_tokens.items():
                        if index in claim_cited:
                            continue
                        overlap = len(claim_tokens & tokens) / len(claim_tokens)
                        if overlap > best_other:
                            best_other, best_other_index = overlap, index
                    if best_other_index is not None and best_other >= min_support:
                        for source_index in claim_cited:
                            if source_index not in result.misattributed:
                                result.misattributed.append(source_index)
        if not claim_cited and supported:
            result.uncited_claims += 1
        result.claims.append(
            ClaimCheck(
                text=claim.text,
                start=claim.start,
                end=claim.end,
                support=round(score, 3),
                supported=supported,
                fabricated_numbers=fabricated,
                cited_indexes=claim_cited,
            )
        )
    total = len(result.claims)
    result.score = round(supported_count / total, 3) if total else 1.0
    if invalid and level == "strict":
        result.reasons.append("invalid_markers")
    fabricated_any = any(claim.fabricated_numbers for claim in result.claims)
    if fabricated_any:
        result.reasons.append("fabricated_numbers")
    if total and result.score < min_score:
        result.reasons.append("low_score")
    result.grounded = not result.reasons
    return result


def annotate_answer(answer: str, resolution: Resolution, result: GroundingResult, *, max_notes: int = 3) -> str:
    """annotate 动作：剥离越界编号，文末追加未找到依据的结论清单（只严格代理使用）。"""
    cleaned = answer
    invalid = sorted(set(resolution.invalid_markers), reverse=True)
    for index in invalid:
        cleaned = re.sub(rf"\[{index}\](?!\()", "", cleaned)
    unsupported = [claim for claim in result.claims if not claim.supported][:max_notes]
    if not unsupported:
        return cleaned
    notes = "\n".join(f"- {CITATION_STRIP_RE.sub(' ', claim.text)[:60].strip()}" for claim in unsupported)
    return f"{cleaned.rstrip()}\n\n> 以下内容未在检索资料中找到依据，请谨慎对待：\n{notes}"


class GroundingChecker:
    """接地检查器（词法层默认；provider=nli/llm 为可选语义层，失败回落词法）。"""

    def __init__(
        self,
        settings: Any = None,  # GroundingSettings（鸭子类型：缺字段走 getattr 默认）
        *,
        metrics: Any | None = None,
        llm: Any | None = None,
        model_factory: Any | None = None,
    ) -> None:
        self.settings = settings
        self.metrics = metrics
        self.llm = llm
        self.model_factory = model_factory

    @property
    def action(self) -> str:
        return str(getattr(self.settings, "action", "flag") or "flag")

    async def check(self, answer: str, pool: EvidencePool, *, level: str, query: str = "", agent: str = "") -> GroundingResult:
        provider = str(getattr(self.settings, "provider", "lexical") or "lexical")
        method = provider if provider in ("nli", "llm") else "lexical"
        result = check_grounding(
            answer,
            pool,
            level=level,
            query=query,
            min_score=float(getattr(self.settings, "min_score", 0.6)),
            min_support=float(getattr(self.settings, "min_support", 0.45)),
            max_claims=int(getattr(self.settings, "max_claims", 40)),
        )
        result.method = method
        if provider != "lexical" and not result.abstained and pool.evidence_texts():
            # 语义层升级：逐结论复核（失败回落词法分；commit 4 落地 nli/llm 实现）
            try:
                await self._semantic_upgrade(answer, pool, result, provider=provider, query=query)
            except Exception as exc:  # noqa: BLE001 - 语义层是增强，失败回落词法（含未实现的 provider）
                logger.warning(
                    "grounding provider %s failed (%s: %.80s) — falling back to lexical",
                    provider,
                    exc.__class__.__name__,
                    str(exc),
                )
                result.method = "lexical"
        if self.metrics is not None:
            self.metrics.incr("grounding_checks_total", {"agent": agent or "unknown", "grounded": str(result.grounded).lower()})
            self.metrics.observe("grounding_score", None, result.score)
        return result

    async def _semantic_upgrade(
        self, answer: str, pool: EvidencePool, result: GroundingResult, *, provider: str, query: str
    ) -> None:
        raise NotImplementedError("semantic providers land in the follow-up commit; lexical is the default")


STRICT_RULE = (
    '引用与作答规则：只依据参考资料回答；每个关键结论后标注来源编号，如 [1]；'
    '资料中没有依据时明确说"知识库中未找到"，不要凭记忆补充；不要使用资料中不存在的编号。'
)
ADVISORY_RULE = '引用与作答规则：引用参考资料或工具结果时标注来源编号，如 [1]；工具报错或未找到时照实说明，不要编造。'
KEEP_INDEX_RULE = "整合时保留结果中已有的来源编号，不要重新编号。"


__all__ = [
    "ADVISORY_RULE",
    "STRICT_RULE",
    "KEEP_INDEX_RULE",
    "GroundingChecker",
    "GroundingResult",
    "ClaimCheck",
    "UNGROUNDED_MESSAGE",
    "ABSTAIN_PATTERNS",
    "annotate_answer",
    "check_grounding",
    "split_claims",
]
