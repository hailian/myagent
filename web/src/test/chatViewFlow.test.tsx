/**
 * ChatView 组件级行为回归（第六轮 中-12/13/14）：
 * - 切会话后「停止」必须取消**当前** run（runIdRef 残留会取消到旧 run）；
 * - 审批卡在批准/拒绝后不得被同一条流的后续事件复活；
 * - 输入法组合中的 Enter 不发送；普通 Enter 仍发送。
 * fetch 全部打桩（jsdom + ReadableStream 推 SSE 帧），无网络。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ChatView } from "../components/ChatView";

const enc = new TextEncoder();
const frame = (id: string, type: string, data: Record<string, unknown>) =>
  enc.encode(`id: ${id}\nevent: ${type}\ndata: ${JSON.stringify({ type, seq: Number(id.split(":")[1]), data })}\n\n`);

let chatStreams: { push: (u: Uint8Array) => void }[] = [];
let cancelCalls: string[] = [];
let approvalCalls: string[] = [];

function session(id: string) {
  return { id, agent: "general", title: id, message_count: 0, updated_at: 1, archived: false, messages: [] as unknown[] };
}

function fetchStub() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const json = (b: unknown) => new Response(JSON.stringify(b), { status: 200, headers: { "content-type": "application/json" } });
    if (url === "/api/v1/sessions") return json({ sessions: [session("sess_A"), session("sess_B")] });
    if (url.startsWith("/api/v1/runs?session_id=")) return json({ runs: [] });
    if (url.endsWith("/cancel")) {
      cancelCalls.push(url);
      return json({ requested: true });
    }
    if (url.endsWith("/approval")) {
      approvalCalls.push(url);
      return json({ run: { id: "run_1", session_id: "sess_A", status: "running" } });
    }
    if (url === "/api/v1/runs/run_1") return json({ run: { id: "run_1", session_id: "sess_A", status: "running", events: [] } });
    if (url.startsWith("/api/v1/sessions/")) return json({ session: session(url.split("/").pop()!) });
    if (url === "/api/v1/chat") {
      let ctl!: ReadableStreamDefaultController<Uint8Array>;
      const stream = new ReadableStream<Uint8Array>({ start(c) { ctl = c; } });
      const signal = init?.signal as AbortSignal | undefined;
      signal?.addEventListener("abort", () => {
        try {
          ctl.error(new DOMException("aborted", "AbortError"));
        } catch {
          /* already closed */
        }
      });
      const entry = { controller: ctl, push: (u: Uint8Array) => act(() => { ctl.enqueue(u); }) };
      chatStreams.push(entry);
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    throw new Error(`unexpected fetch ${url}`);
  });
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const item = (id: string) => screen.getByText(id).closest(".session-item") as HTMLElement;
const chatPostCount = () => (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(([u]) => String(u) === "/api/v1/chat").length;

async function send(text: string) {
  const ta = screen.getByPlaceholderText(/输入内容/) as HTMLTextAreaElement;
  fireEvent.change(ta, { target: { value: text } });
  await act(async () => {
    fireEvent.click(screen.getByText("发送"));
  });
  await waitFor(() => expect(chatStreams.length).toBeGreaterThan(0));
}

beforeEach(() => {
  chatStreams = [];
  cancelCalls = [];
  approvalCalls = [];
  (Element.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = () => undefined;
});
afterEach(() => vi.unstubAllGlobals());

describe("ChatView 交互回归（第六轮）", () => {
  it("中-12：切会话后新 run 的「停止」取消当前 run 而不是旧 run", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<ChatView agents={[]} />);
    await waitFor(() => expect(item("sess_A").getAttribute("aria-current")).toBe("true"));

    await send("hello");
    chatStreams[0].push(frame("run_A:0", "run.started", {}));
    await waitFor(() => expect(screen.getByText("■ 停止")).toBeTruthy());

    // 流式进行中切到会话 B（旧流被 abort、ownership 丢失）
    await act(async () => {
      fireEvent.click(item("sess_B"));
    });
    await waitFor(() => expect(item("sess_B").getAttribute("aria-current")).toBe("true"));
    await sleep(50);

    chatStreams = [];
    await send("world");
    chatStreams[0].push(frame("run_B:0", "run.started", {}));
    await waitFor(() => expect(screen.getByText("■ 停止")).toBeTruthy());

    await act(async () => {
      fireEvent.click(screen.getByText("■ 停止"));
    });
    await waitFor(() => expect(cancelCalls.length).toBe(1));
    expect(cancelCalls[0]).toBe("/api/v1/runs/run_B/cancel");
  });

  it("中-13：批准后审批卡不再被同一条流的后续事件复活", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<ChatView agents={[]} />);
    await waitFor(() => expect(item("sess_A").getAttribute("aria-current")).toBe("true"));
    await send("refund");
    chatStreams[0].push(frame("run_1:2", "tool.call", { tool: "process_refund", arguments: { order_id: "ORD-1" }, tool_call_id: "c1" }));
    chatStreams[0].push(frame("run_1:3", "approval.required", { tool: "process_refund", arguments: { order_id: "ORD-1" }, tool_call_id: "c1" }));
    await waitFor(() => expect(document.querySelector(".approval")).toBeTruthy());

    await act(async () => {
      fireEvent.click(screen.getByText("批准"));
    });
    await waitFor(() => expect(approvalCalls.length).toBe(1));
    await sleep(1000); // decide 的延迟刷新定时器（800ms）→ 卡片清掉
    expect(document.querySelector(".approval")).toBeNull();

    // 同一条流仍在推事件（服务端恢复 run）：已批准的卡不得复活
    chatStreams[0].push(frame("run_1:4", "tool.result", { tool: "process_refund", tool_call_id: "c1", success: true, output: "ok" }));
    await sleep(30);
    expect(document.querySelector(".approval")).toBeNull();
  });

  it("中-13：deny 决策回传（带 decision）不渲染「执行 None」的审批卡", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<ChatView agents={[]} />);
    await waitFor(() => expect(item("sess_A").getAttribute("aria-current")).toBe("true"));
    await send("refund");
    chatStreams[0].push(frame("run_1:2", "tool.call", { tool: "process_refund", arguments: { order_id: "ORD-1" }, tool_call_id: "c1" }));
    chatStreams[0].push(frame("run_1:3", "approval.required", { tool: "process_refund", arguments: { order_id: "ORD-1" }, tool_call_id: "c1" }));
    await waitFor(() => expect(document.querySelector(".approval")).toBeTruthy());
    await act(async () => {
      fireEvent.click(screen.getByText("拒绝"));
    });
    await waitFor(() => expect(approvalCalls.length).toBe(1));
    await sleep(1000);
    // 服务端 deny 后经同一条流回传 approval.required + decision=denied
    chatStreams[0].push(frame("run_1:4", "approval.required", { tool_call_id: "c1", decision: "denied" }));
    await sleep(30);
    expect(document.querySelector(".approval")).toBeNull();
  });

  it("中-14：输入法组合中的 Enter 不发送，普通 Enter 仍发送", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<ChatView agents={[]} />);
    await waitFor(() => expect(item("sess_A").getAttribute("aria-current")).toBe("true"));
    const ta = screen.getByPlaceholderText(/输入内容/) as HTMLTextAreaElement;

    fireEvent.change(ta, { target: { value: "nihao" } });
    await act(async () => {
      fireEvent.keyDown(ta, { key: "Enter", isComposing: true });
    });
    await sleep(30);
    expect(chatPostCount()).toBe(0);
    expect(ta.value).toBe("nihao"); // 不清空输入

    await act(async () => {
      fireEvent.keyDown(ta, { key: "Enter" }); // 普通 Enter：发送
    });
    await waitFor(() => expect(chatPostCount()).toBe(1));
    await waitFor(() => expect((screen.getByPlaceholderText(/输入内容/) as HTMLTextAreaElement).value).toBe(""));
  });
});

describe("ChatView 历史渲染（第七轮）", () => {
  it("中-5：取消说明（metadata.kind=cancel_note）按工具卡片渲染，不冒充用户气泡", async () => {
    const base = fetchStub();
    const note = {
      id: "m3",
      role: "user",
      content: "[平台记录] 子代理发起的工具调用 process_refund({...}) 该操作已被用户取消（cancelled by user）。",
      metadata: { kind: "cancel_note", tool: "process_refund", tool_call_id: "c1" },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === "/api/v1/sessions/sess_A") {
          const s = session("sess_A");
          s.messages = [{ id: "m1", role: "user", content: "我要退款" }, note] as unknown[];
          return new Response(JSON.stringify({ session: s }), { status: 200, headers: { "content-type": "application/json" } });
        }
        return base(input, init);
      }),
    );
    render(<ChatView agents={[]} />);
    await waitFor(() => expect(item("sess_A").getAttribute("aria-current")).toBe("true"));
    const card = (await screen.findByText(/已被用户取消/)).closest(".tool-card") as HTMLElement;
    expect(card.classList.contains("error")).toBe(true);
    expect(card.textContent).toContain("process_refund");
    // 普通用户消息仍是用户气泡；平台记录不占用户气泡位
    expect(screen.getByText("我要退款").closest(".msg.user")).toBeTruthy();
    expect(document.querySelectorAll(".msg.user").length).toBe(1);
  });
});
