import type { Citation } from "../api";
import type { GroundingInfo } from "./grounding";

export interface StreamBubble {
  role: "user" | "assistant" | "tool";
  content: string;
  reasoning?: string;
  agentTag?: string;
  toolName?: string;
  toolArgs?: string;
  toolCallId?: string;
  toolOk?: boolean;
  citations?: Citation[];
  grounding?: GroundingInfo;
}

/**
 * 把一条 delta 追加进直播流（第五轮 低-4）：多智能体（supervisor 顺序转交 /
 * fanout）的子代理中间输出与主管最终答案共用同一条 SSE 流——原先一律拼进最后一个
 * assistant 气泡，customer_service 的中间回答与 supervisor 的整合回答连成一整段。
 * 现按事件携带的 agent 分段成独立气泡；agent 未标注的事件沿用原合并行为
 * （单代理 run 的 delta 自始至终带同一 agent，分段规则不影响其合并）。
 */
export function appendDelta(
  stream: StreamBubble[],
  text: string,
  agent: string | null | undefined,
  field: "content" | "reasoning" = "content",
): StreamBubble[] {
  const last = stream[stream.length - 1];
  const sameAgent = last !== undefined && (last.agentTag ?? "") === (agent ?? "");
  if (last && last.role === "assistant" && !last.toolName && sameAgent) {
    if (field === "reasoning") last.reasoning = (last.reasoning || "") + text;
    else last.content += text;
    return stream;
  }
  const bubble: StreamBubble = { role: "assistant", content: "", agentTag: agent ?? undefined };
  if (field === "reasoning") bubble.reasoning = text;
  else bubble.content = text;
  stream.push(bubble);
  return stream;
}

/**
 * 补全式回答（全库核对六 低项）：缓存命中/护栏拒绝的回答没有 delta 流、只有
 * `message.completed.content`——直播期气泡原先一直空白。仅在"本 run 尚无已流出的
 * 回答"时由调用方使用；正常流的 completed 不走这里（防重复）。
 */
export function completeDelta(
  stream: StreamBubble[],
  content: string,
  agent: string | null | undefined,
): StreamBubble | null {
  const last = stream[stream.length - 1];
  if (last && last.role === "assistant" && !last.content && (last.agentTag ?? "") === (agent ?? "")) {
    last.content = content;
    return last;
  }
  const bubble: StreamBubble = { role: "assistant", content, agentTag: agent ?? undefined };
  stream.push(bubble);
  return bubble;
}
