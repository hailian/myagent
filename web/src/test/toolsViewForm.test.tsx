/**
 * ToolsView JSON Schema 动态表单（面试缺口 #6）：schema 驱动的调试面板——
 * 渲染字段、required 校验、类型转换提交。fetch 打桩无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ToolsView } from "../components/ToolsView";
import type { ToolInfo } from "../api";

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => {
  vi.unstubAllGlobals();
});

const schemaTool: ToolInfo = {
  name: "calculator",
  description: "计算数学表达式",
  parameters: {
    type: "object",
    properties: {
      expression: { type: "string", title: "表达式", description: "如 2+3*4" },
      precision: { type: "number", title: "精度", default: 2 },
    },
    required: ["expression"],
  },
  risk_level: "safe",
  source: "builtin",
  requires_approval: false,
  authorized: true,
};

const plainTool: ToolInfo = {
  name: "legacy",
  description: "无 schema 的老工具",
  risk_level: "read",
  source: "builtin",
  requires_approval: false,
  authorized: true,
};

function mount(tool: ToolInfo, invokeBody: unknown) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/tools") return json({ tools: [tool] });
    if (url.startsWith("/api/v1/tools/") && url.endsWith("/invoke")) return json(invokeBody);
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<ToolsView tools={[tool]} agents={[]} />);
  return fetchMock;
}

describe("ToolsView 动态表单", () => {
  it("渲染 schema 字段（标题/说明/类型控件）", async () => {
    mount(schemaTool, { result: { output: "5", success: true } });
    fireEvent.click(await screen.findByRole("button", { name: "调试" }));
    expect(screen.getByText("✱ 表达式")).toBeInTheDocument();
    expect(screen.getByText("如 2+3*4")).toBeInTheDocument();
    expect(screen.getByText("精度")).toBeInTheDocument();
    expect(screen.getByDisplayValue("2")).toBeInTheDocument(); // default 预填
  });

  it("必填缺失时拦截提交并提示（不发请求）", async () => {
    const fetchMock = mount(schemaTool, { result: { output: "5", success: true } });
    fireEvent.click(await screen.findByRole("button", { name: "调试" }));
    fireEvent.click(screen.getByRole("button", { name: /执行/ }));
    await waitFor(() => {
      expect(screen.getByText(/缺少必填参数：expression/)).toBeInTheDocument();
    });
    const calls = fetchMock.mock.calls.filter((c) => String(c[0]).includes("/invoke"));
    expect(calls).toHaveLength(0);
  });

  it("填齐后提交：类型转换（precision 字符串→数字）", async () => {
    mount(schemaTool, { result: { output: "5", success: true } });
    fireEvent.click(await screen.findByRole("button", { name: "调试" }));
    fireEvent.change(screen.getByDisplayValue("2"), { target: { value: "4" } });
    // expression 是表单区唯一的 text input（precision 为 number 控件）
    const textInput = Array.from(document.querySelectorAll("input")).find((i) => i.type === "text");
    fireEvent.change(textInput as HTMLElement, { target: { value: "1+2" } });
    fireEvent.click(screen.getByRole("button", { name: /执行/ }));
    await waitFor(() => {
      expect(screen.getByText("5")).toBeInTheDocument();
    });
    const invokeCall = fetchMockCalls().find((c) => String(c[0]).includes("/invoke"));
    expect(invokeCall).toBeDefined();
    const body = JSON.parse(String(invokeCall![1].body));
    expect(body.arguments).toEqual({ expression: "1+2", precision: 4 });
  });

  it("无 schema 的工具退回 textarea 裸 JSON（兜底不变）", async () => {
    mount(plainTool, { result: { output: "ok", success: true } });
    fireEvent.click(await screen.findByRole("button", { name: "调试" }));
    expect(document.querySelector("textarea")).toBeInTheDocument();
  });
});

function fetchMockCalls(): { url: string; body?: unknown }[][] {
  return (globalThis.fetch as unknown as { mock: { calls: { 0: unknown; 1?: { body?: unknown } }[] } }).mock.calls as { url: string; body?: unknown }[][];
}