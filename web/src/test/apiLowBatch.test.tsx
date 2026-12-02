/**
 * 第六轮 前端低项批回归（api.ts）：
 * - SSE 分帧容忍 CRLF 行尾/帧界（含任意字节切块）、`data:` 无空格变体；
 * - 缺 `event:` 行时 type 回退到帧顶层 type（不是已解包的 payload.type）；
 * - 422 把校验明细（loc + msg）附进 message；
 * - 禁存储（SecurityError）时读 key 不崩、请求照发；App 首帧可渲染。
 * fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { App } from "../App";
import { api, readApiKey, streamChat } from "../api";

const enc = new TextEncoder();
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function sseResponse(chunks: Uint8Array[]): Response {
  let index = 0;
  const stream = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (index < chunks.length) controller.enqueue(chunks[index++]);
      else controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
}

async function collect(chunks: Uint8Array[], options?: { recoveryRetryDelayMs: number }) {
  const fetchMock = vi.fn(async () => sseResponse(chunks));
  vi.stubGlobal("fetch", fetchMock);
  const seen: { type: string; seq?: number; runId?: string; data: Record<string, unknown> }[] = [];
  await streamChat(
    { content: "你好" },
    { onEvent: (event) => seen.push({ type: event.type, seq: event.seq, runId: event.runId, data: event.data }) },
    options,
  );
  return { seen, fetchMock };
}

/** 每 step 字节切一块（会切在多字节字符与 \r\n 中间）。 */
function chunked(body: string, step: number): Uint8Array[] {
  const bytes = enc.encode(body);
  const chunks: Uint8Array[] = [];
  for (let i = 0; i < bytes.length; i += step) chunks.push(bytes.slice(i, i + step));
  return chunks;
}

afterEach(() => vi.unstubAllGlobals());

describe("SSE 分帧", () => {
  it("CRLF 行尾 + CRLF 帧界：全部解析、终态识别、不触发续播", async () => {
    const body = [
      'id: run1:0\r\nevent: agent.started\r\ndata: {"type":"agent.started","seq":0,"data":{}}\r\n\r\n',
      'id: run1:1\r\nevent: message.delta\r\ndata: {"type":"message.delta","seq":1,"data":{"text":"你好A"}}\r\n\r\n',
      'id: run1:2\r\nevent: run.completed\r\ndata: {"type":"run.completed","seq":2,"data":{}}\r\n\r\n',
    ].join("");
    const { seen, fetchMock } = await collect(chunked(body, 7));
    expect(seen.map((e) => e.type)).toEqual(["agent.started", "message.delta", "run.completed"]);
    expect(seen.map((e) => e.seq)).toEqual([0, 1, 2]);
    expect(seen[1].runId).toBe("run1");
    expect(seen[1].data.text).toBe("你好A");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("`data:` 无空格变体照常解析", async () => {
    const { seen, fetchMock } = await collect([
      enc.encode('id: run1:0\nevent: agent.started\ndata:{"type":"agent.started","seq":0,"data":{}}\n\n'),
      enc.encode('id: run1:1\nevent: run.completed\ndata:{"type":"run.completed","seq":1,"data":{}}\n\n'),
    ]);
    expect(seen.map((e) => e.type)).toEqual(["agent.started", "run.completed"]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("缺 event: 行：type 取帧顶层 type，不取已解包 payload 里的 type；终态照样识别", async () => {
    // payload.data.type 故意叫 "doc"：修复前回退读的是解包后的 data.type
    const { seen, fetchMock } = await collect([
      enc.encode('id: run1:0\ndata: {"type":"tool.result","seq":0,"data":{"type":"doc","output":"x"}}\n\n'),
      enc.encode('id: run1:1\ndata: {"type":"run.completed","seq":1,"data":{}}\n\n'),
    ]);
    expect(seen.map((e) => e.type)).toEqual(["tool.result", "run.completed"]);
    expect(seen[0].data.output).toBe("x");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("帧尾残片跨块到达不丢事件、不产生半截 JSON", async () => {
    const body =
      'id: run1:0\nevent: message.delta\ndata: {"type":"message.delta","seq":0,"data":{"text":"甲"}}\n\n' +
      'id: run1:1\nevent: run.failed\ndata: {"type":"run.failed","seq":1,"data":{"error":"boom"}}\n\n';
    const bytes = enc.encode(body);
    const boundary = body.indexOf("\n\n") + 1; // 第一帧的最后一个 \n 留到下一块
    const { seen, fetchMock } = await collect([bytes.slice(0, boundary), bytes.slice(boundary)]);
    expect(seen.map((e) => e.type)).toEqual(["message.delta", "run.failed"]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("request 错误映射", () => {
  it("422 把前两条校验明细（loc: msg）附在 message 后", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        json(
          {
            error: {
              code: "invalid_input",
              message: "request validation failed",
              details: [
                { loc: ["body", "content"], msg: "Field required" },
                { loc: ["body", "agent"], msg: "unknown agent" },
                { loc: ["body", "extra"], msg: "third one is dropped" },
              ],
            },
          },
          422,
        ),
      ),
    );
    await expect(api.createSession("general", "t")).rejects.toThrow(
      "request validation failed (body.content: Field required; body.agent: unknown agent)",
    );
  });

  it("422 无明细数组时保持原 message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ error: { code: "invalid_input", message: "仅此一句", details: { known: ["a"] } } }, 422)),
    );
    await expect(api.createSession("general", "t")).rejects.toThrow("仅此一句");
  });
});

function deniedStorage(): Storage {
  const denied = () => {
    throw new DOMException("Access is denied for this document.", "SecurityError");
  };
  return {
    get length() {
      denied();
      return 0;
    },
    clear: denied,
    getItem: denied,
    key: denied,
    removeItem: denied,
    setItem: denied,
  } as unknown as Storage;
}

describe("禁存储（禁 Cookie / 沙箱 iframe）", () => {
  it("readApiKey 不抛、请求照发且不带 X-API-Key", async () => {
    vi.stubGlobal("localStorage", deniedStorage());
    vi.stubGlobal("sessionStorage", deniedStorage());
    expect(readApiKey()).toBe("");
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => json({ sessions: [] }));
    vi.stubGlobal("fetch", fetchMock);
    expect((await api.sessions()).sessions).toEqual([]);
    const headers = fetchMock.mock.calls[0][1]?.headers as Record<string, string>;
    expect("X-API-Key" in headers).toBe(false);
  });

  it("App 首帧可渲染（API key 输入框在、无错误条）", async () => {
    // jsdom 没有 scrollIntoView（ChatView 首帧会调），与 chatViewFlow.test 同款垫片
    (Element.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = () => undefined;
    vi.stubGlobal("localStorage", deniedStorage());
    vi.stubGlobal("sessionStorage", deniedStorage());
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ status: "ok", offline: true, agents: [], tools: [], sessions: [], runs: [] })),
    );
    render(<App />);
    expect(screen.getByPlaceholderText(/X-API-Key/)).toBeInTheDocument();
    expect(document.querySelector(".banner-error")).toBeNull();
  });
});

// ───────────────────────── App 页脚版本（第七轮 低项） ─────────────────────────
it("页脚渲染 /health 返回的包版本（原硬编码 v0.2.0）", async () => {
  (Element.prototype as unknown as { scrollIntoView: unknown }).scrollIntoView = () => undefined;
  vi.stubGlobal("localStorage", deniedStorage());
  vi.stubGlobal("sessionStorage", deniedStorage());
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      // 按路由分发：ChatView 对会话详情做 session.messages.map，单一响应形状会让它崩
      if (url === "/health") return json({ status: "ok", offline: true, version: "9.9.9-test" });
      if (url === "/api/v1/sessions") return json({ sessions: [] });
      if (url.startsWith("/api/v1/sessions/"))
        return json({ session: { id: url.split("/").pop(), agent: "general", title: "", messages: [] } });
      if (url.startsWith("/api/v1/runs")) return json({ runs: [] });
      if (url === "/api/v1/agents") return json({ agents: [] });
      if (url === "/api/v1/tools") return json({ tools: [], models: [] });
      return json({});
    }),
  );
  render(<App />);
  await waitFor(() => expect(document.querySelector(".sidebar-footer")?.textContent).toBe("myagent v9.9.9-test"));
});
