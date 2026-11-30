import { describe, expect, it } from "vitest";
import {
  dedupeReplayedEvents,
  nextRecoveryPlan,
  RECOVERY_RETRY_DELAY_MS,
} from "../lib/sseRecovery";

// list.md 低-29：SSE 断线续播决策纯函数——中断后按 lastSeq 重放，
// 终态收尾 / 未终态有限次重试 / 无 runId 或超限上抛。
describe("nextRecoveryPlan", () => {
  it("尚未重放过且有 runId：以 lastSeq 为 after_seq 立即重放", () => {
    const plan = nextRecoveryPlan({ runId: "run1", lastSeq: 4, attempt: 0, status: null });
    expect(plan).toEqual({ action: "replay", afterSeq: 4, attempt: 1 });
  });

  it("重放后 run 已终态：finish 正常收尾", () => {
    for (const status of ["completed", "failed", "cancelled"]) {
      expect(nextRecoveryPlan({ runId: "run1", lastSeq: 4, attempt: 1, status })).toEqual({ action: "finish" });
    }
  });

  it("重放后 run 未终态：在重试上限内继续重放（间隔由调用方控制）", () => {
    const plan = nextRecoveryPlan({ runId: "run1", lastSeq: 6, attempt: 1, status: "running" });
    expect(plan).toEqual({ action: "replay", afterSeq: 6, attempt: 2 });
  });

  it("重试次数用尽仍未终态：giveup（上抛）", () => {
    const plan = nextRecoveryPlan({ runId: "run1", lastSeq: 6, attempt: 2, status: "running" });
    expect(plan).toEqual({ action: "giveup", reason: "retries-exhausted" });
  });

  it("首帧前断线（无 runId）：giveup，由调用方上抛原始错误", () => {
    expect(nextRecoveryPlan({ runId: null, lastSeq: -1, attempt: 0, status: null })).toEqual({
      action: "giveup",
      reason: "no-run-id",
    });
  });

  it("signal 已中止：giveup aborted（静默收场）", () => {
    expect(nextRecoveryPlan({ runId: "run1", lastSeq: 0, attempt: 0, status: null, aborted: true })).toEqual({
      action: "giveup",
      reason: "aborted",
    });
  });

  it("默认重试 2 次、间隔 1s", () => {
    expect(RECOVERY_RETRY_DELAY_MS).toBe(1000);
    // attempt: 0 → replay(1) → replay(2) → giveup：共两次重放机会
    const attempt1 = nextRecoveryPlan({ runId: "r", lastSeq: 0, attempt: 0, status: "running" });
    expect(attempt1).toMatchObject({ action: "replay", attempt: 1 });
    const attempt2 = nextRecoveryPlan({ runId: "r", lastSeq: 0, attempt: 1, status: "running" });
    expect(attempt2).toMatchObject({ action: "replay", attempt: 2 });
    const attempt3 = nextRecoveryPlan({ runId: "r", lastSeq: 0, attempt: 2, status: "running" });
    expect(attempt3).toMatchObject({ action: "giveup" });
  });
});

describe("dedupeReplayedEvents", () => {
  it("过滤已消费 seq 并按升序回放（防御快照冗余/乱序）", () => {
    const events = [
      { seq: 3, type: "message.delta" },
      { seq: 1, type: "agent.started" },
      { seq: 2, type: "message.delta" },
      { seq: 4, type: "run.completed" },
    ];
    expect(dedupeReplayedEvents(events, 2)).toEqual([
      { seq: 3, type: "message.delta" },
      { seq: 4, type: "run.completed" },
    ]);
  });
});
