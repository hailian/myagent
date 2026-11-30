import { afterEach, describe, expect, it, vi } from "vitest";
import { streamChat, type RunEvent } from "../api";

// 全库核对二 低-29：SSE 断线续播——流中途读流出错后，用最后 seq 调
// GET /runs/{id}/events?after_seq=N 重放补齐缺失事件且不重复；
// 终态完成收尾 / 未终态超限上抛 / 无 runId 上抛原始错误。
describe("streamChat 断线续播", () => {
  afterEach(() => vi.unstubAllGlobals());

  const encoder = new TextEncoder();

  function sseBlock(id: string, type: string, data: Record<string, unknown>): Uint8Array {
    return encoder.encode(`id: ${id}\nevent: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`);
  }

  // 服务端真实形状：data 帧是完整 AgentEvent dump（载荷嵌在 .data 里）
  function sseEventBlock(id: string, type: string, data: Record<string, unknown>): Uint8Array {
    return encoder.encode(
      `id: ${id}\nevent: ${type}\ndata: ${JSON.stringify({ type, seq: Number(id.split(":")[1] ?? 0), data })}\n\n`,
    );
  }

  function eventResponse(payload: { events: Partial<RunEvent>[]; status: string }): Response {
    return new Response(JSON.stringify(payload), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  }

  function chatResponseErroringAfter(chunks: Uint8Array[]): Response {
    // pull 式供数：start 里同步 enqueue+error 会按 Streams 规范清空队列
    // （未读 chunk 直接被丢弃），必须按需逐块交付后再报错。
    let index = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (index < chunks.length) controller.enqueue(chunks[index++]);
        else controller.error(new Error("网络闪断"));
      },
    });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  }

  it("中断→重放 200→终态完成：onEvent 收到完整事件且不重复", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/events?")) {
        expect(url).toContain("/api/v1/runs/run1/events?after_seq=1");
        // 快照故意带回已消费的 seq 0/1 与乱序 seq：客户端必须去重
        return eventResponse({
          events: [
            { seq: 0, type: "agent.started", data: {} },
            { seq: 1, type: "message.delta", data: { text: "A" } },
            { seq: 3, type: "run.completed", data: {} },
            { seq: 2, type: "message.delta", data: { text: "B" } },
          ],
          status: "completed",
        });
      }
      return chatResponseErroringAfter([
        sseBlock("run1:0", "agent.started", {}),
        sseBlock("run1:1", "message.delta", { text: "A" }),
      ]);
    });
    vi.stubGlobal("fetch", fetchMock);

    const received: { type: string; seq?: number }[] = [];
    await streamChat({ content: "你好" }, { onEvent: (event) => received.push({ type: event.type, seq: event.seq }) });

    // 流内 0/1 + 重放补齐 2/3，无重复、按序
    expect(received.map((event) => event.seq)).toEqual([0, 1, 2, 3]);
    expect(received.map((event) => event.type)).toEqual([
      "agent.started",
      "message.delta",
      "message.delta",
      "run.completed",
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("首帧前断线（无 runId）：按原错误路径上抛", async () => {
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.error(new Error("连接被重置"));
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } })),
    );
    await expect(streamChat({ content: "你好" }, { onEvent: () => undefined })).rejects.toThrow("连接被重置");
  });

  it("重放两次仍未终态：超出重试上抛（重试间隔可注入以便测试）", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/events?")) {
        expect(url).toContain("after_seq=1");
        return eventResponse({ events: [], status: "running" });
      }
      return chatResponseErroringAfter([sseBlock("run1:1", "message.delta", { text: "A" })]);
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      streamChat({ content: "你好" }, { onEvent: () => undefined }, { recoveryRetryDelayMs: 1 }),
    ).rejects.toThrow("重试耗尽");
    // 1 次 chat + 2 次重放（上限 2），之后不再重试
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("主动中止（signal）后断线：静默收场不上抛", async () => {
    let index = 0;
    const chunks = [sseBlock("run1:0", "agent.started", {})];
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        const stream = new ReadableStream<Uint8Array>({
          pull(controller) {
            if (index < chunks.length) controller.enqueue(chunks[index++]);
            else controller.error(new Error("网络闪断"));
          },
        });
        return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
      }),
    );
    const controller = new AbortController();
    controller.abort();
    await expect(
      streamChat({ content: "你好" }, { onEvent: () => undefined, signal: controller.signal }),
    ).resolves.toBeUndefined();
  });

  it("重放端点 404（run 不存在）：按现有错误路径上抛", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input).includes("/events?")) {
          return new Response(JSON.stringify({ error: { code: "not_found", message: "run not found" } }), {
            status: 404,
          });
        }
        return chatResponseErroringAfter([sseBlock("run1:1", "message.delta", { text: "A" })]);
      }),
    );
    await expect(
      streamChat({ content: "你好" }, { onEvent: () => undefined }, { recoveryRetryDelayMs: 1 }),
    ).rejects.toThrow("run not found");
  });

  it("完整 AgentEvent 帧归一化为内层 payload（全库核对四补遗：实时工具卡/审批卡此前显示 undefined）", async () => {
    const frames = [
      sseEventBlock("run-x:1", "tool.call", { tool: "process_refund", arguments: { order_id: "ORD-1" }, tool_call_id: "c1" }),
      sseEventBlock("run-x:2", "approval.required", { tool: "process_refund", tool_call_id: "c1", arguments: {} }),
      sseEventBlock("run-x:3", "run.completed", {}),
    ];
    let index = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (index < frames.length) controller.enqueue(frames[index++]);
        else controller.close();
      },
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } })),
    );
    const seen: { type?: string; data?: Record<string, unknown> }[] = [];
    await streamChat({ content: "退款", session_id: "s1" }, { onEvent: (e) => seen.push({ type: e.type, data: e.data }) });
    expect(seen[0].data?.tool).toBe("process_refund");
    expect(seen[0].data?.tool_call_id).toBe("c1");
    expect(seen[1].type).toBe("approval.required");
    expect(seen[1].data?.tool).toBe("process_refund");
    expect(seen[2].type).toBe("run.completed");
  });
});
