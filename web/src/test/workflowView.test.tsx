/**
 * WorkflowView 组件级回归（面试缺口 #12）：编排画布交互与显式计划执行。
 * fetch 全部打桩（jsdom + ReadableStream 推 SSE 帧），无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { WorkflowView } from "../components/WorkflowView";
import type { AgentInfo } from "../api";

const enc = new TextEncoder();
const frame = (id: string, type: string, data: Record<string, unknown>) =>
  enc.encode(`id: ${id}\nevent: ${type}\ndata: ${JSON.stringify({ type, seq: Number(id.split(":")[1]), data })}\n\n`);

const reactAgent: AgentInfo = { name: "general", description: "react", mode: "react", subagents: [] };
const planAgent: AgentInfo = { name: "data_analyst", description: "plan", mode: "plan_execute", subagents: [] };

let workflowStreams: { push: (u: Uint8Array) => void }[] = [];

function fetchStub() {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/workflows/run") {
      let ctl!: ReadableStreamDefaultController<Uint8Array>;
      const stream = new ReadableStream<Uint8Array>({ start(c) { ctl = c; } });
      const entry = { controller: ctl, push: (u: Uint8Array) => act(() => { ctl.enqueue(u); }) };
      workflowStreams.push(entry);
      return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
    }
    throw new Error(`unexpected fetch ${url}`);
  });
}

const postBodies = () =>
  (globalThis.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls
    .filter(([u]) => String(u) === "/api/v1/workflows/run")
    .map(([, init]) => JSON.parse(String(init?.body)));

const node = (id: number) => screen.getByLabelText(new RegExp(`步骤 ${id}：`));
const addStep = () => fireEvent.click(screen.getByText("＋ 添加步骤"));

/** 建立依赖：点源节点上的「引出」按钮，再点目标节点。 */
async function link(from: number, to: number) {
  fireEvent.click(screen.getByLabelText(`从步骤 ${from} 引出依赖`));
  fireEvent.pointerDown(node(to));
  fireEvent.pointerUp(node(to));
}

afterEach(() => {
  vi.unstubAllGlobals();
  workflowStreams = [];
});

describe("WorkflowView 编排画布", () => {
  it("代理下拉只列 plan_execute 代理", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<WorkflowView agents={[reactAgent, planAgent]} />);
    const select = screen.getByLabelText(/执行代理/) as HTMLSelectElement;
    const options = [...select.options].map((o) => o.value).filter(Boolean);
    expect(options).toEqual(["data_analyst"]);
  });

  it("添加步骤 → 引出依赖：目标节点登记 depends_on", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<WorkflowView agents={[planAgent]} />);
    addStep();
    addStep();
    expect(node(1)).toBeTruthy();
    await link(1, 2);
    expect(screen.getByLabelText(new RegExp("依赖 1"))).toBeTruthy();
    // 连线完成后连线模式退出（再次点击节点是选中，不会追加第二条依赖）
    fireEvent.pointerDown(node(2));
    fireEvent.pointerUp(node(2));
    expect(screen.queryByLabelText(new RegExp("依赖 1, 1"))).toBeNull();
  });

  it("依赖环在运行前被拦下：提示成环且不发请求", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<WorkflowView agents={[planAgent]} />);
    addStep();
    addStep();
    await link(1, 2);
    await link(2, 1);
    fireEvent.change(screen.getByLabelText(/目标/), { target: { value: "环计划" } });
    fireEvent.click(screen.getByText("运行编排"));
    await waitFor(() => expect(screen.getAllByRole("alert").length).toBeGreaterThan(0));
    // 画布校验横幅与执行面板报错都点名依赖环
    expect(screen.getAllByRole("alert").every((el) => el.textContent.includes("依赖成环"))).toBe(true);
    expect(postBodies()).toHaveLength(0);
  });

  it("连线删除按钮移除依赖", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<WorkflowView agents={[planAgent]} />);
    addStep();
    addStep();
    await link(1, 2);
    fireEvent.click(screen.getByLabelText("删除依赖 1 到 2"));
    expect(screen.queryByLabelText(new RegExp("依赖 1"))).toBeNull();
  });

  it("运行编排：POST 显式计划并按事件回涂节点状态与最终回答", async () => {
    vi.stubGlobal("fetch", fetchStub());
    render(<WorkflowView agents={[planAgent]} />);
    addStep();
    addStep();
    await link(1, 2);
    fireEvent.change(screen.getByLabelText(/目标/), { target: { value: "先取数再分析" } });
    fireEvent.click(screen.getByText("运行编排"));

    await waitFor(() => expect(workflowStreams.length).toBe(1));
    const body = postBodies()[0];
    expect(body.goal).toBe("先取数再分析");
    expect(body.agent).toBe("data_analyst");
    expect(body.steps).toEqual([
      { id: 1, title: "步骤 1", detail: "", depends_on: [] },
      { id: 2, title: "步骤 2", detail: "", depends_on: [1] },
    ]);

    workflowStreams[0].push(frame("run_1:0", "plan.created", { goal: "先取数再分析", source: "explicit", steps: [] }));
    workflowStreams[0].push(frame("run_1:1", "step.started", { step: 1, title: "步骤 1", mode: "plan_execute" }));
    await waitFor(() => expect(node(1).textContent).toContain("运行中"));
    workflowStreams[0].push(
      frame("run_1:2", "plan.updated", { completed: 1, total: 2, last: { id: 1, status: "done", result: "营收 100 万" } }),
    );
    await waitFor(() => expect(node(1).textContent).toContain("已完成"));
    workflowStreams[0].push(frame("run_1:3", "message.completed", { content: "最终：营收 100 万。", citations: [], plan: [] }));
    workflowStreams[0].push(frame("run_1:4", "run.completed", {}));
    // 最终回答进输出框（同一文本也会出现在事件日志里，按容器定位）
    await waitFor(() => expect(document.querySelector(".workflow-output")?.textContent).toContain("最终：营收 100 万。"));
    // 运行结束回到可再次运行状态
    await waitFor(() => expect(screen.getByText("运行编排")).toBeTruthy());
    expect(screen.getByLabelText("运行事件").textContent).toContain("plan.created");
    expect(screen.getByLabelText("运行事件").textContent).toContain("step.started");
  });

  it("服务端 422（如代理不是 plan_execute）错误信封展示给用户", async () => {
    const failing = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/workflows/run") {
        return new Response(JSON.stringify({ error: { code: "invalid_input", message: "agent 'general' 不是 plan_execute 模式，无法执行编排计划" } }), {
          status: 422,
          headers: { "content-type": "application/json" },
        });
      }
      throw new Error(`unexpected fetch ${url}`);
    });
    vi.stubGlobal("fetch", failing);
    render(<WorkflowView agents={[reactAgent]} />);
    addStep();
    fireEvent.change(screen.getByLabelText(/目标/), { target: { value: "测试" } });
    fireEvent.click(screen.getByText("运行编排"));
    await waitFor(() => expect(screen.getAllByRole("alert").length).toBeGreaterThan(0));
    expect(screen.getAllByRole("alert").some((el) => el.textContent.includes("plan_execute"))).toBe(true);
  });
});
