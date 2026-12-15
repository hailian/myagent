/**
 * 单步 Prompt 调试视图（面试缺口 #10）：RunsView 的 llm.request 事件渲染
 * 发送给模型的完整消息快照（系统提示/历史/召回）。fetch 全部打桩，无网络。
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
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/runs?limit=50") return json({ runs: [run("r1", [])] });
    if (url.startsWith("/api/v1/runs/r1")) return json({ run: run("r1", events) });
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("RunsView llm.request 快照展示", () => {
  it("渲染发送给模型的完整消息（系统提示 + 用户消息）", async () => {
    mountRunWithEvents([
      {
        seq: 1,
        type: "llm.request",
        timestamp: 1,
        data: {
          model: "glm-4-flash",
          messages: [
            { role: "system", content: "你是客服助手，必须引用知识库 [n]。" },
            { role: "user", content: "退货政策是什么？" },
          ],
          tools_count: 3,
        },
      },
    ]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/glm-4-flash · 2 条消息 · 工具 3 个/)).toBeInTheDocument();
      expect(screen.getByText(/\[system\] 你是客服助手/)).toBeInTheDocument();
      expect(screen.getByText(/\[user\] 退货政策是什么/)).toBeInTheDocument();
    });
  });

  it("多轮消息逐条展示（历史快照可复盘哪段把模型带偏）", async () => {
    mountRunWithEvents([
      {
        seq: 1,
        type: "llm.request",
        timestamp: 1,
        data: {
          model: "demo",
          messages: [
            { role: "system", content: "sys" },
            { role: "user", content: "第一轮问题" },
            { role: "assistant", content: "第一轮回答" },
            { role: "user", content: "追问" },
          ],
          tools_count: 0,
        },
      },
    ]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/demo · 4 条消息/)).toBeInTheDocument();
      expect(screen.getByText(/\[user\] 追问/)).toBeInTheDocument();
    });
  });

  it("无 messages 载荷时退回通用 JSON（防御性降级）", async () => {
    mountRunWithEvents([{ seq: 1, type: "llm.request", timestamp: 1, data: {} }]);
    render(<RunsView />);
    fireEvent.click(await screen.findByRole("button", { name: /输入 r1/ }));
    await waitFor(() => {
      expect(screen.getByText(/llm\.request/)).toBeInTheDocument();
    });
  });
});