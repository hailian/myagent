/**
 * SSE 断线续播决策（list.md 低-29）：fetch POST 流中途断开后，
 * 用已收到的最后 seq 调 GET /api/v1/runs/{id}/events?after_seq=N
 * （快照端点，非流）补齐缺失事件。抽出纯函数便于单测：
 * 断线 → 重放补齐 → 终态收尾 / 未终态有限次重试 / 超限上抛。
 */

export const MAX_RECOVERY_ATTEMPTS = 2;
export const RECOVERY_RETRY_DELAY_MS = 1000;

/** 服务端 run 终态（routers.py /runs/{id}/events 返回的 status 取值）。 */
export const TERMINAL_RUN_STATUSES = new Set(["completed", "failed", "cancelled"]);

export type RecoveryPlan =
  | { action: "finish" } // run 已到终态：续播完成，正常收尾
  | { action: "replay"; afterSeq: number; attempt: number } // 调重放快照端点
  | { action: "giveup"; reason: "aborted" | "no-run-id" | "retries-exhausted" }; // 上抛/静默收场

/**
 * 下一步动作：
 * - 主动中止：静默收场（调用方按"用户点停止"处理，不算错误）；
 * - 没拿到 runId（首帧前就断）：无从续播，上抛原始错误；
 * - 重放响应里 run 已终态：finish；
 * - 重试次数（含首次重放）用尽仍未终态：上抛；
 * - 其余：以 afterSeq=lastSeq 再重放一次。
 */
export function nextRecoveryPlan(options: {
  runId: string | null;
  lastSeq: number;
  attempt: number; // 已执行的重放次数
  status: string | null; // 最近一次重放响应的 run 状态；null=尚未重放过
  aborted?: boolean;
}): RecoveryPlan {
  if (options.aborted) return { action: "giveup", reason: "aborted" };
  if (!options.runId) return { action: "giveup", reason: "no-run-id" };
  if (options.status !== null && TERMINAL_RUN_STATUSES.has(options.status)) return { action: "finish" };
  if (options.attempt >= MAX_RECOVERY_ATTEMPTS) return { action: "giveup", reason: "retries-exhausted" };
  return { action: "replay", afterSeq: options.lastSeq, attempt: options.attempt + 1 };
}

/**
 * 重放事件去重（快照按 after_seq 过滤，但防御响应冗余/乱序）：
 * 只保留 seq 严格大于已消费水位的事件，按 seq 升序保证回放顺序。
 */
export function dedupeReplayedEvents<T extends { seq: number }>(events: T[], lastSeq: number): T[] {
  return events.filter((event) => event.seq > lastSeq).sort((a, b) => a.seq - b.seq);
}
