/**
 * 查询改写可观测：RunsView 的 retrieval 事件渲染改写查询/缓存/时延/降级原因。
 * fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RunsView } from "../components/RunsView";
import type { RunInfo } from "../api";

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => {
  vi.unstubAllGlobals();
});

function run(id: string, events: unknown[]): RunInfo {
  return {
    id,
    session_id: "s1",
    agent: "kb_qa",
    status: "completed",
    input: `输入 ${id}`,
    output: "",
    pending_call: null,
    citations: [],
    handoffs: [],
    plan: [],
    usage: {},
    created_at: 1,
    events: events as RunInfo["events"],
  };
}

function mountRunWithEvents(events: unknown[]) {
  const detail = run("r1", events);
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/runs?limit=50") return json({ runs: [run("r1", [])] });
    if (url.startsWith("/api/v1/runs/r1")) return json({ run: detail });
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("RunsView retrieval 改写展示", () => {
  it("渲染改写查询、缓存与时延", async () => {
    mountRunWithEvents([
      {
        seq: 1,
        type: "retrieval",
        timestamp: 1,
        data: {
          query: "那二线城市呢",
          hits: 3,
          citations: [],
          rewrite: { queries: ["二线城市住宿费标准是多少"], cached: true, latency_ms: 12.3 },
        },
      },
    ]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/改写 二线城市住宿费标准是多少/)).toBeInTheDocument();
      expect(screen.getByText(/缓存命中/)).toBeInTheDocument();
      expect(screen.getByText(/12ms/)).toBeInTheDocument();
    });
  });

  it("渲染降级原因（规划失败时如实展示）", async () => {
    mountRunWithEvents([
      {
        seq: 1,
        type: "retrieval",
        timestamp: 1,
        data: {
          query: "那二线城市呢",
          hits: 1,
          citations: [],
          rewrite: { queries: [], cached: false, latency_ms: 8100, fallback: "规划超时（>8s），按原问题检索" },
        },
      },
    ]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/规划超时/)).toBeInTheDocument();
    });
  });

  it("无 rewrite 载荷时退回原始 query · hits 展示", async () => {
    mountRunWithEvents([
      { seq: 1, type: "retrieval", timestamp: 1, data: { query: "退货政策", hits: 5, citations: [] } },
    ]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/退货政策 · 5 条/)).toBeInTheDocument();
    });
  });
});
