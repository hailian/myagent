import { describe, expect, it } from "vitest";
import { findParkedApproval } from "../lib/approval";
import type { RunInfo } from "../api";

function run(partial: Partial<RunInfo>): RunInfo {
  return {
    id: "run-1",
    session_id: "s1",
    agent: "customer_service",
    status: "completed",
    input: "",
    output: "",
    pending_call: null,
    citations: [],
    handoffs: [],
    plan: [],
    usage: {},
    created_at: 0,
    ...partial,
  };
}

describe("findParkedApproval（中-17：审批卡从持久化状态恢复）", () => {
  it("从 waiting_approval run 构造审批卡（含工具名/参数/call_id）", () => {
    const card = findParkedApproval([
      run({ id: "run-9", status: "waiting_approval", pending_call: { id: "call-7", name: "process_refund", arguments: { order_id: "ORD-1" } } }),
    ]);
    expect(card).not.toBeNull();
    expect(card?.runId).toBe("run-9");
    expect(card?.toolCallId).toBe("call-7");
    expect(card?.tool).toBe("process_refund");
    expect(JSON.parse(card?.args || "{}")).toEqual({ order_id: "ORD-1" });
  });

  it("没有待审批 run / pending_call 缺失 / 终态 run 时返回 null", () => {
    expect(findParkedApproval([])).toBeNull();
    expect(findParkedApproval([run({ status: "waiting_approval" })])).toBeNull();
    expect(findParkedApproval([run({ status: "completed", pending_call: { id: "c", name: "t", arguments: {} } })])).toBeNull();
  });

  it("多个 run 时取第一个待审批的（跳过终态）", () => {
    const card = findParkedApproval([
      run({ id: "done", status: "failed" }),
      run({ id: "parked-2", status: "waiting_approval", pending_call: { id: "c2", name: "http_request", arguments: {} } }),
    ]);
    expect(card?.runId).toBe("parked-2");
  });
});
