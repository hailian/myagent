/**
 * 第六轮 前端低项批回归（组件级）：
 * - RunsView：慢响应晚到不得把选中跳回旧 run——点击路径与 5 秒轮询路径都要守
 *   （复查发现首版只守了点击路径，轮询里 await 后仍直接 setActive）；
 * - EvalsView：持久化报告的元素形状逐项校验（缺 scores/tool_calls 不得进渲染期
 *   TypeError → ErrorBoundary）；禁存储时跑评测照常出报告、不冒 SecurityError 错误条。
 * fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RunsView } from "../components/RunsView";
import { EvalsView } from "../components/EvalsView";
import type { EvalReport, RunInfo } from "../api";

const REPORT_KEY = "myagent.lastEvalReport";
const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.removeItem(REPORT_KEY);
});

// ───────────────────────── RunsView：选中竞态 ─────────────────────────

function run(id: string, agent: string): RunInfo {
  return {
    id,
    session_id: "s1",
    agent,
    status: "completed",
    input: `输入 ${id}`,
    output: "",
    pending_call: null,
    citations: [],
    handoffs: [],
    plan: [],
    usage: {},
    created_at: 1,
    events: [],
  };
}

/** `/runs/{id}` 的响应由测试手动放行，用来制造"先发后到"。 */
function deferredRunsFetch(ids: string[]) {
  const pending = new Map<string, (response: Response) => void>();
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/runs?limit=50") return json({ runs: ids.map((id) => run(id, `agent-${id}`)) });
    if (url.startsWith("/api/v1/runs/")) {
      const id = url.split("/").pop()!;
      return new Promise<Response>((resolve) => pending.set(id, resolve));
    }
    throw new Error(`unexpected fetch ${url}`);
  });
  const settle = async (id: string) => {
    await act(async () => {
      pending.get(id)!(json({ run: run(id, `agent-${id}`) }));
      await Promise.resolve();
    });
  };
  return { fetchMock, settle };
}

const detailAgent = () => screen.getByRole("heading", { level: 2 }).textContent?.split(" · ")[0];
// 详情面板也显示输入文本，按列表按钮（可访问名以输入开头）定位
const runButton = (id: string) => screen.getByRole("button", { name: new RegExp(`^输入 ${id}`) });

describe("RunsView 选中竞态", () => {
  it("点击路径：慢 A 晚于 B 到达时不得回跳到 A", async () => {
    const { fetchMock, settle } = deferredRunsFetch(["run_A", "run_B"]);
    vi.stubGlobal("fetch", fetchMock);
    render(<RunsView />);
    await waitFor(() => expect(runButton("run_B")).toBeInTheDocument());
    // 首轮轮询已对 run_A 发起请求（默认选中第一条），放行它建立基线
    await settle("run_A");
    await waitFor(() => expect(detailAgent()).toBe("agent-run_A"));

    fireEvent.click(runButton("run_A"));
    fireEvent.click(runButton("run_B"));
    await settle("run_B"); // B 先到
    await waitFor(() => expect(detailAgent()).toBe("agent-run_B"));
    await settle("run_A"); // 点击 A 的慢响应后到
    await act(async () => {
      await Promise.resolve();
    });
    expect(detailAgent()).toBe("agent-run_B");
  });

  it("轮询路径：刷新在途时用户切到 B，晚到的旧响应不得覆盖选中", async () => {
    const { fetchMock, settle } = deferredRunsFetch(["run_A", "run_B"]);
    vi.stubGlobal("fetch", fetchMock);
    render(<RunsView />);
    await waitFor(() => expect(runButton("run_B")).toBeInTheDocument());
    // 此刻首轮 refresh 正在等 /runs/run_A（默认选中第一条）——用户直接点了 B
    fireEvent.click(runButton("run_B"));
    await settle("run_B");
    await waitFor(() => expect(detailAgent()).toBe("agent-run_B"));
    await settle("run_A"); // 轮询的旧响应晚到
    await act(async () => {
      await Promise.resolve();
    });
    expect(detailAgent()).toBe("agent-run_B");
  });
});

// ───────────────────────── EvalsView：报告形状与存储 ─────────────────────────

const goodReport: EvalReport = {
  eval_id: "eval_1",
  dataset: "smoke",
  agent: "general",
  cases: 1,
  passed: 1,
  pass_rate: 1,
  avg_latency_ms: 12,
  total_cost_usd: 0,
  avg_judge_score: null,
  metric_failures: {},
  results: [{ case_id: "c1", passed: true, scores: { accuracy: { pass: true } }, output: "ok", tool_calls: [], latency_ms: 12 }],
};

describe("EvalsView 持久化报告形状校验", () => {
  it.each([
    ["元素缺 scores", [{ case_id: "c1", passed: true, tool_calls: [] }]],
    ["元素缺 tool_calls", [{ case_id: "c1", passed: true, scores: {} }]],
    ["元素为 null", [null]],
    ["results 为 null", null],
  ])("%s：不渲染、不崩，并清掉损坏数据", async (_label, results) => {
    localStorage.setItem(
      REPORT_KEY,
      JSON.stringify({ ...goodReport, eval_id: "eval_bad", results }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ runs: [] })),
    );
    render(<EvalsView />);
    await screen.findByText("运行一次评测查看报告，或点击左侧历史记录回看");
    expect(screen.queryByText(/报告 ·/)).toBeNull();
    expect(localStorage.getItem(REPORT_KEY)).toBeNull();
  });

  it("形状完整的报告正常回显", async () => {
    localStorage.setItem(REPORT_KEY, JSON.stringify(goodReport));
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ runs: [] })),
    );
    render(<EvalsView />);
    await screen.findByText(/报告 · smoke/);
    expect(screen.getByText("c1")).toBeInTheDocument();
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

describe("EvalsView 禁存储（SecurityError）", () => {
  it("跑完评测照常显示报告，不冒错误条", async () => {
    vi.stubGlobal("localStorage", deniedStorage());
    vi.stubGlobal("sessionStorage", deniedStorage());
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === "/api/v1/evals/run") {
          expect(JSON.parse(String(init?.body))).toEqual({ dataset: "smoke", use_judge: false });
          return json({ report: goodReport });
        }
        return json({ runs: [] });
      }),
    );
    render(<EvalsView />);
    fireEvent.click(screen.getByRole("button", { name: "运行评测" }));
    await screen.findByText(/报告 · smoke/);
    expect(document.querySelector(".banner-error")).toBeNull();
  });
});

// ───────────────────────── EvalsView：llm_judge 不计为失败指标（第七轮 低项） ─────────────────────────
describe("EvalsView 失败指标列", () => {
  it("llm_judge 条目（无 pass 键）不计为失败指标；确定性断言失败照常显示", async () => {
    const report: EvalReport = {
      ...goodReport,
      cases: 2,
      passed: 1,
      pass_rate: 0.5,
      results: [
        {
          case_id: "c_pass",
          passed: true,
          scores: { accuracy: { pass: true }, llm_judge: { score: 0.9, rationale: "好" } },
          output: "ok",
          tool_calls: [],
          latency_ms: 12,
        },
        {
          case_id: "c_fail",
          passed: false,
          scores: { accuracy: { pass: false }, llm_judge: { score: 0.2, rationale: "差" } },
          output: "bad",
          tool_calls: [],
          latency_ms: 12,
        },
      ],
    };
    localStorage.setItem(REPORT_KEY, JSON.stringify(report));
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json({ runs: [] })),
    );
    render(<EvalsView />);
    await screen.findByText(/报告 · smoke/);
    const passRow = screen.getByText("c_pass").closest("tr") as HTMLElement;
    const failRow = screen.getByText("c_fail").closest("tr") as HTMLElement;
    expect(passRow.querySelectorAll("td")[2].textContent).toBe("—");
    expect(failRow.querySelectorAll("td")[2].textContent).toBe("accuracy");
    expect(screen.queryByText(/llm_judge/)).toBeNull();
  });
});
