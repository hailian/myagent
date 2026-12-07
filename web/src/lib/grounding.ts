import type { Citation } from "../api";
import type { StreamBubble } from "./chatStream";

/** 接地检查结果（后端 grounding.checked 事件 / 消息 metadata.grounding 摘要）。 */
export interface GroundingInfo {
  score?: number;
  grounded?: boolean;
  abstained?: boolean;
  reasons?: string[];
  action?: string;
  method?: string;
  regenerated?: boolean;
  uncited_claims?: number;
  misattributed?: number[];
  claims?: { text: string; support?: number; supported?: boolean; fabricated_numbers?: string[] }[];
  citations?: Citation[];
}

const REASON_LABELS: Record<string, string> = {
  no_evidence: "无依据",
  fabricated_numbers: "编造数字",
  low_score: "支撑不足",
  invalid_markers: "越界编号",
};

const ACTION_LABELS: Record<string, string> = {
  flag: "已标记",
  annotate: "已标注",
  block: "已拦截",
};

export function groundingBadge(g: GroundingInfo | undefined): { text: string; tone: "ok" | "warn" } | null {
  if (!g || g.score === undefined) return null;
  const reasons = (g.reasons ?? []).map((r) => REASON_LABELS[r] ?? r).join("、");
  if (g.abstained) return { text: `如实弃答 · 接地 ${g.score.toFixed(2)}`, tone: "ok" };
  if (g.grounded) {
    const extra = g.regenerated ? " · 已重答" : "";
    return { text: `接地 ${g.score.toFixed(2)}${extra}`, tone: "ok" };
  }
  const action = g.action && g.action !== "flag" ? ACTION_LABELS[g.action] ?? g.action : "已标记";
  return { text: `接地 ${g.score.toFixed(2)} · ${reasons || "未通过"} · ${action}`, tone: "warn" };
}

/**
 * grounding.checked 事件落到直播流（提交 6）：
 * - 载荷带 `content`（flag/annotate/block/重答后的最终正文）→ 替换最后一个
 *   assistant 气泡正文（改写发生在 message.completed 之后，delta 已流出，无法撤回，
 *   只能整段替换——与输出护栏同一边界）；`output` 是改写前原答案，仅供审计不回放；
 * - 载荷带 `citations`（解析后的引用，含 cited/spans）→ 挂到最后一个 assistant 气泡；
 * - 其余字段进气泡的 grounding。
 */
export function applyGroundingEvent(stream: StreamBubble[], data: Record<string, unknown>): StreamBubble[] {
  const last = [...stream].reverse().find((b) => b.role === "assistant");
  if (!last) return stream;
  if (typeof data.content === "string" && data.content) last.content = data.content;
  if (Array.isArray(data.citations)) last.citations = data.citations as Citation[];
  const grounding: GroundingInfo = {
    score: typeof data.score === "number" ? data.score : undefined,
    grounded: typeof data.grounded === "boolean" ? data.grounded : undefined,
    abstained: typeof data.abstained === "boolean" ? data.abstained : undefined,
    reasons: Array.isArray(data.reasons) ? (data.reasons as string[]) : undefined,
    action: typeof data.action === "string" ? data.action : undefined,
    method: typeof data.method === "string" ? data.method : undefined,
    regenerated: typeof data.regenerated === "boolean" ? data.regenerated : undefined,
    uncited_claims: typeof data.uncited_claims === "number" ? data.uncited_claims : undefined,
    misattributed: Array.isArray(data.misattributed) ? (data.misattributed as number[]) : undefined,
    claims: Array.isArray(data.claims)
      ? (data.claims as GroundingInfo["claims"])
      : undefined,
  };
  if (grounding.score !== undefined || grounding.citations !== undefined) {
    last.grounding = grounding;
  }
  return stream;
}
