import { afterEach, describe, expect, it, vi } from "vitest";
import { api, readApiKey } from "../api";

describe("api 客户端", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("把统一错误信封转成带 message 的 Error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ error: { code: "rate_limited", message: "配额已用尽" } }), { status: 429 }),
      ),
    );
    await expect(api.sessions()).rejects.toThrow("配额已用尽");
  });

  it("非 JSON 错误响应退回 HTTP 状态码文案", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>gateway error</html>", { status: 502, statusText: "Bad Gateway" })),
    );
    await expect(api.sessions()).rejects.toThrow("Bad Gateway");
  });

  it("正常响应透传 JSON 并携带存储的 API key 头", async () => {
    localStorage.setItem("myagent.apiKey", "test-key-123");
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response(JSON.stringify({ sessions: [] }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const body = await api.sessions();
    expect(body.sessions).toEqual([]);
    const headers = fetchMock.mock.calls[0][1]?.headers as Record<string, string>;
    expect(headers["X-API-Key"]).toBe("test-key-123");
    localStorage.removeItem("myagent.apiKey");
  });

  it("evalCompare 用 encodeURIComponent 编码评测 ID", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      new Response(JSON.stringify({ comparison: {} }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await api.evalCompare("eval a/b", "eval c");
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain(encodeURIComponent("eval a/b"));
    expect(url).not.toContain("eval a/b");
  });
});

// list.md 中-24：默认 sessionStorage、勾选"记住"才落 localStorage——readApiKey 两处都读
describe("readApiKey storage priority", () => {
  it("prefers sessionStorage over localStorage", () => {
    sessionStorage.setItem("myagent.apiKey", "session-key");
    localStorage.setItem("myagent.apiKey", "persisted-key");
    expect(readApiKey()).toBe("session-key");
  });
  it("falls back to localStorage when only there", () => {
    sessionStorage.clear();
    expect(readApiKey()).toBe("persisted-key");
  });
});
