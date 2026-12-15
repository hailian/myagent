import type { Citation } from "../api";

/**
 * 正文引用标记 → 角标的两段式渲染：
 * 1. prepareCitationTokens 在 Markdown 渲染**前**把代码区之外的合法 `[n]` 标记
 *    替换为占位符（`@@CITE<seq>:<index>@@`——marked 不会变换纯文本）；
 * 2. restoreCitationTokens 在 DOMPurify 消毒**后**把占位符还原成
 *    `<sup class="cite">` 角标（DOMPurify 会剥掉 sanitize 前注入的属性/标签，
 *    所以还原必须在 sanitize 之后）。
 * 与后端 core/provenance.py 同一套识别口径：`[1]`、`[1, 2]`、`[1，2]`、`[1-3]`
 * 算标记；markdown 链接 `[1](url)` 与代码区（``` 围栏 / 行内反引号）不算。
 */

const CITATION_RE = /\[(\d+(?:\s*[,，]\s*\d+|\s*-\s*\d+)*)\]/g;
const FENCE_RE = /```[\s\S]*?```|~~~[\s\S]*?~~~/g;
const INLINE_CODE_RE = /`[^`\n]*`/g;

export interface CitationToken {
  token: string;
  index: number;
  valid: boolean;
}

function expandGroup(group: string): number[] {
  const numbers: number[] = [];
  for (const part of group.split(/[,，]/)) {
    const trimmed = part.trim();
    if (trimmed.includes("-")) {
      const [left, right] = trimmed.split("-");
      const low = Number(left);
      const high = Number(right);
      if (Number.isInteger(low) && Number.isInteger(high) && low > 0 && low <= high && high <= 999) {
        for (let n = low; n <= high; n += 1) numbers.push(n);
      }
      continue;
    }
    const n = Number(trimmed);
    if (Number.isInteger(n) && n > 0 && n <= 9999) numbers.push(n);
  }
  return numbers;
}

// 全角数字/逗号 → 半角（逐字符替换，长度不变——扫描位置与原文偏移一一对应，
// 与后端 _FULLWIDTH_MAP 同口径）
function foldFullwidth(text: string): string {
  return text
    .replace(/[０-９]/g, (ch) => String.fromCharCode(ch.charCodeAt(0) - 0xfee0))
    .replace(/，/g, ",");
}

export function prepareCitationTokens(
  content: string,
  validIndexes: ReadonlySet<number>,
): { text: string; tokens: CitationToken[] } {
  // 全角折叠 + 代码区遮蔽后扫描，位置与原文一一对应（与后端 _masked_text 同思路）
  const masked = foldFullwidth(content)
    .replace(FENCE_RE, (m) => " ".repeat(m.length))
    .replace(INLINE_CODE_RE, (m) => " ".repeat(m.length));
  const tokens: CitationToken[] = [];
  let seq = 0;
  const pieces: string[] = [];
  let cursor = 0;
  CITATION_RE.lastIndex = 0;
  for (const match of masked.matchAll(CITATION_RE)) {
    const tail = masked.slice(match.index + match[0].length, match.index + match[0].length + 1);
    if (tail === "(") continue; // markdown 链接 [1](url)，不是引用
    const numbers = expandGroup(match[1]);
    if (!numbers.length) continue;
    pieces.push(content.slice(cursor, match.index));
    for (const n of numbers) {
      const token = `@@CITE${seq}:${n}@@`;
      tokens.push({ token, index: n, valid: validIndexes.has(n) });
      pieces.push(token);
      seq += 1;
    }
    cursor = match.index + match[0].length;
  }
  pieces.push(content.slice(cursor));
  return { text: pieces.join(""), tokens };
}

function escapeHtml(text: string): string {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

export function citationTooltip(citation: Citation | undefined, index: number): string {
  if (!citation) return `引用编号 ${index} 不在来源列表中`;
  const page = citation.page ? ` · 第 ${citation.page} 页` : "";
  return `${citation.title || "来源"}${page}${citation.snippet ? `\n${citation.snippet}` : ""}`;
}

export function restoreCitationTokens(html: string, tokens: CitationToken[], citations: Citation[]): string {
  if (!tokens.length) return html;
  const byIndex = new Map(citations.map((c) => [c.index, c]));
  let output = html;
  for (const item of tokens) {
    const citation = byIndex.get(item.index);
    const title = escapeHtml(citationTooltip(citation, item.index));
    const sup = citation
      ? `<sup class="cite" data-cite="${item.index}" title="${title}">[${item.index}]</sup>`
      : `<sup class="cite cite-invalid" data-cite="${item.index}" title="${title}">[${item.index}]</sup>`;
    output = output.split(item.token).join(sup);
  }
  return output;
}

/**
 * 原文 spans 高亮（面试缺口 #11）：后端 provenance.resolve_citations 回填的
 * spans（被支撑结论的原文区间 [start, end]）在来源条目里高亮——鼠标悬停答案
 * 角标时用户能直接看到"结论对应原文哪一段"，而不是只有标题 + 片段 tooltip。
 *
 * 纯函数：文本 + spans → 分段数组（highlight: true 的段渲染 <mark>）。
 * 越界/倒序区间忽略；区间重叠时按起点排序后逐段切分，span 外的文本原样保留。
 */
export interface HighlightSegment {
  text: string;
  highlight: boolean;
}

export function highlightSegments(text: string, spans: number[][] | undefined): HighlightSegment[] {
  if (!text || !Array.isArray(spans) || spans.length === 0) return [{ text, highlight: false }];
  // 收集合法区间（start/end 整数、0 <= start < end <= len），排序去重叠
  const valid: Array<[number, number]> = [];
  for (const span of spans) {
    if (!Array.isArray(span) || span.length !== 2) continue;
    const start = Number(span[0]);
    const end = Number(span[1]);
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start || end > text.length) continue;
    valid.push([start, end]);
  }
  if (!valid.length) return [{ text, highlight: false }];
  valid.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  // 合并重叠/相接区间，避免相邻 <mark> 碎片
  const merged: Array<[number, number]> = [valid[0]];
  for (const [start, end] of valid.slice(1)) {
    const last = merged[merged.length - 1];
    if (start <= last[1]) last[1] = Math.max(last[1], end);
    else merged.push([start, end]);
  }
  const segments: HighlightSegment[] = [];
  let cursor = 0;
  for (const [start, end] of merged) {
    if (start > cursor) segments.push({ text: text.slice(cursor, start), highlight: false });
    segments.push({ text: text.slice(start, end), highlight: true });
    cursor = end;
  }
  if (cursor < text.length) segments.push({ text: text.slice(cursor), highlight: false });
  return segments;
}

/** 来源条目渲染（DOMPurify 安全：先 escape 再拼 <mark>——不注入原始 HTML）。 */
export function renderHighlightedSnippet(text: string, spans: number[][] | undefined): string {
  return highlightSegments(text, spans)
    .map((seg) => (seg.highlight ? `<mark class="cite-hit">${escapeHtml(seg.text)}</mark>` : escapeHtml(seg.text)))
    .join("");
}
