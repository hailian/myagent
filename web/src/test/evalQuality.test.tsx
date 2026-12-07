/**
 * EvalsView 论点级质量展示（对照 Enterprise-RAG-System 评估体系改进批）：
 * - 报告带 quality → 质量卡片（忠实度/召回均值）渲染；
 * - 逐用例「质量」列：摘要 + details 展开未支撑结论/遗漏要点；
 * - 质量条目带 pass:false（设了阈值）→ 进失败指标列（与后端 failed_metric_names 同口径）；
 * - 对比面板：质量 delta 行渲染，负向退化红字提示。
 * fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { EvalsView } from "../components/EvalsView";
import type { EvalReport } from "../api";

const REPORT_KEY = "myagent.lastEvalReport";
const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

const qualityReport: EvalReport = {
  eval_id: "eval_q",
  dataset: "smoke",
  agent: "general",
  cases: 2,
  passed: 1,
  pass_rate: 0.5,
  avg_latency_ms: 20,
  total_cost_usd: 0,
  quality: { faithfulness: { avg: 0.5, cases: 1 }, answer_recall: { avg: 0.75, cases: 2 } },
  metric_failures: { faithfulness: 1 },
  results: [
    {
      case_id: "c_tool",
      passed: true,
      scores: {
        contains: { pass: true },
        faithfulness: { score: 0.5, claims: 2, unsupported: ["结论甲没有依据"], method: "lexical" },
        answer_recall: { score: 1.0, points: 2, missing: [] },
      },
      output: "ok",
      tool_calls: ["calculator"],
      latency_ms: 15,
    },
    {
      case_id: "c_no_evidence",
      passed: false,
      scores: {
        no_tools: { pass: true },
        faithfulness: { score: null, pass: false, reason: "no_evidence" },
      },
      output: "hi",
      tool_calls: [],
      latency_ms: 5,
    },
  ],
};

const comparison = {
  baseline_eval_id: "eval_base",
  current_eval_id: "eval_q",
  pass_rate: { current: 0.5, baseline: 0.5, delta: 0 },
  avg_latency_ms: { current: 20, baseline: 20, delta: 0 },
  total_cost_usd: { current: 0, baseline: 0, delta: 0 },
  quality: { faithfulness: { current: 0.5, baseline: 0.8, delta: -0.3 } },
  transitions: { fixed: [], regressed: [], still_passing: [], still_failing: [] },
  verdict: "unchanged",
};

const historyRuns = [
  { eval_id: "eval_base", dataset: "smoke", agent: "general", cases: 2, passed: 1, avg_latency_ms: 20, cost_usd: 0 },
];

function stubFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/evals") return json({ runs: historyRuns });
      if (url === "/api/v1/evals/run" && init?.method === "POST") return json({ report: qualityReport });
      if (url === "/api/v1/evals/compare?current=eval_q&baseline=eval_base") return json({ comparison });
      if (/^\/api\/v1\/evals\/(?!compare)[^/]+$/.test(url)) return json({ results: [], quality: undefined });
      throw new Error(`unexpected fetch ${url}`);
    }),
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.removeItem(REPORT_KEY);
});

async function runEval() {
  stubFetch();
  render(<EvalsView />);
  fireEvent.click(screen.getByRole("button", { name: "运行评测" }));
  await screen.findByText(/报告 · smoke/);
}

describe("EvalsView 质量展示", () => {
  it("报告带 quality：质量均值卡片渲染", async () => {
    await runEval();
    // 卡片以 title 标注参与用例数（"忠实度"一词同时出现在逐用例质量列，按 title 定位避免歧义）
    expect(screen.getByTitle(/质量均值（1 例有分/)).toBeInTheDocument();
    expect(screen.getByTitle(/质量均值（2 例有分/)).toBeInTheDocument();
    expect(screen.getByText("0.50")).toBeInTheDocument();
    expect(screen.getByText("0.75")).toBeInTheDocument();
  });

  it("逐用例质量列：摘要可展开，显示未支撑结论明细；无质量条目显示占位", async () => {
    await runEval();
    fireEvent.click(screen.getByText("忠实度 0.5 · 答案召回 1")); // 展开 <details>
    expect(screen.getByText(/未支撑：结论甲没有依据/)).toBeInTheDocument();
    expect(screen.getByText("c_no_evidence").closest("tr")?.textContent).toContain("—");
  });

  it("质量阈值条目（带 pass:false）计入失败指标列，与后端同口径", async () => {
    await runEval();
    const failingRow = screen.getByText("c_no_evidence").closest("tr");
    expect(failingRow?.textContent).toContain("faithfulness");
    // 未设阈值的质量条目（无 pass 键）不算失败指标
    const passingRow = screen.getByText("c_tool").closest("tr");
    expect(passingRow?.textContent).not.toContain("answer_recall");
  });

  it("对比面板：质量 delta 行渲染，负向退化红字提示", async () => {
    await runEval(); // 当前报告 = eval_q；历史行 eval_base 已在刷新后出现
    fireEvent.click(screen.getByRole("button", { name: "基线" }));
    fireEvent.click(screen.getByRole("button", { name: /对比最近一次 vs 基线/ }));
    await screen.findByText(/趋势判定/);
    // <pre> 里的整段文本按 textContent 断言（getByText 的正则会与空白归一化后的元素文本比对，双空格写法必失配）
    const pre = screen.getByText(/趋势判定/).closest(".kb-hit")?.querySelector("pre");
    expect(pre?.textContent).toContain("忠实度  0.8 → 0.5 (Δ-0.3)");
    expect(screen.getByText(/忠实度退化 -0.3/)).toBeInTheDocument();
  });
});
