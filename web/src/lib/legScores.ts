import type { KBSearchHit } from "../api";

/** 命中行的各腿分数片段（重排/向量/BM25）；服务端未返回的字段不显示（旧后端兼容）。 */
export function formatLegScores(hit: KBSearchHit): string {
  const parts: string[] = [];
  if (hit.rerank_score != null) parts.push(`重排 ${hit.rerank_score.toFixed(2)}`);
  if (hit.vector_score != null) parts.push(`向量 ${hit.vector_score.toFixed(2)}`);
  if (hit.lexical_score != null) parts.push(`BM25 ${hit.lexical_score.toFixed(2)}`);
  return parts.join(" · ");
}
