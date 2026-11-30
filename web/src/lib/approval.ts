// 中-17：审批卡的持久化恢复——审批状态原先只存在于 SSE approval.required 事件，
// 切会话/刷新页面后卡片消失，待审批 run 在控制台永远无法批准。服务端早已在
// run.pending_call 持久化该信息，打开会话时按状态找回。
import type { RunInfo } from "../api";

export interface ApprovalCard {
  runId: string;
  toolCallId: string;
  tool: string;
  args: string;
}

/** 从会话的 runs 里找待审批 run 构造审批卡；没有则返回 null。 */
export function findParkedApproval(runs: RunInfo[]): ApprovalCard | null {
  const parked = runs.find((r) => r.status === "waiting_approval" && r.pending_call);
  if (!parked?.pending_call) return null;
  return {
    runId: parked.id,
    toolCallId: parked.pending_call.id,
    tool: parked.pending_call.name,
    args: JSON.stringify(parked.pending_call.arguments, null, 1),
  };
}
