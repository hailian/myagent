/**
 * 第七轮 前端低项批回归：
 * - KBView 文档表格只渲染选中知识库（原先渲染全部 KB，标题却按选中 kb 计数）；
 * - EvalsView 数据集输入可自由填写（原先 select 写死两项，自定义数据集无法选择）；
 * - EvalsView 历史报告渲染服务端持久化的逐用例 tool_calls（原先恒空）。
 * fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { KBView } from "../components/KBView";
import { EvalsView } from "../components/EvalsView";
import type { EvalReport } from "../api";

const REPORT_KEY = "myagent.lastEvalReport";
const json = (b: unknown) =>
  new Response(JSON.stringify(b), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
});

describe("KBView 文档表格（第七轮 低项）", () => {
  it("只渲染选中知识库的文档，行数与标题计数一致", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        json({
          documents: [
            { id: "d1", kb: "support", title: "售后手册", source: "a.pdf", chunk_count: 3, created_at: 1 },
            { id: "d2", kb: "products", title: "产品白皮书", source: "b.pdf", chunk_count: 9, created_at: 2 },
          ],
        }),
      ),
    );
    render(<KBView />);
    await screen.findByText("售后手册");
    expect(screen.queryByText("产品白皮书")).toBeNull();
    expect(screen.getByText(/support：1 篇/)).toBeTruthy();
    expect(document.querySelectorAll(".grid tbody tr").length).toBe(1);
  });
});

describe("EvalsView 数据集输入（第七轮 低项）", () => {
  it("数据集可自由输入自定义名字，发起评测时按输入值请求", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url === "/api/v1/evals/run") {
          bodies.push(JSON.parse(String(init?.body)));
          return json({
            report: {
              eval_id: "eval_x",
              dataset: "custom_set",
              agent: "general",
              cases: 1,
              passed: 1,
              pass_rate: 1,
              avg_latency_ms: 1,
              total_cost_usd: 0,
              avg_judge_score: null,
              metric_failures: {},
              results: [{ case_id: "c1", passed: true, scores: {}, output: "ok", tool_calls: [], latency_ms: 1 }],
            },
          });
        }
        if (url === "/api/v1/evals") return json({ runs: [] });
        return json({});
      }),
    );
    render(<EvalsView />);
    const input = await screen.findByPlaceholderText(/数据集名/);
    fireEvent.change(input, { target: { value: "custom_set" } });
    fireEvent.click(screen.getByText("运行评测"));
    await waitFor(() => expect(bodies.length).toBe(1));
    expect(bodies[0]).toEqual({ dataset: "custom_set", use_judge: false });
    expect(await screen.findByText(/报告 · custom_set/)).toBeTruthy();
  });
});

describe("EvalsView 历史报告工具列（第七轮 低项）", () => {
  it("历史报告渲染服务端持久化的逐用例 tool_calls", async () => {
    const fresh: EvalReport = {
      eval_id: "eval_hist",
      dataset: "smoke",
      agent: "general",
      cases: 1,
      passed: 1,
      pass_rate: 1,
      avg_latency_ms: 1,
      total_cost_usd: 0,
      avg_judge_score: null,
      metric_failures: {},
      results: [{ case_id: "c1", passed: true, scores: {}, output: "ok", tool_calls: ["get_order"], latency_ms: 1 }],
    };
    localStorage.setItem(REPORT_KEY, JSON.stringify(fresh));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/evals/eval_hist")
          return json({
            results: [{ case_id: "c1", passed: true, scores: {}, output: "ok", latency_ms: 1, cost_usd: 0, tool_calls: ["get_order", "calculator"] }],
          });
        if (url === "/api/v1/evals")
          return json({ runs: [{ eval_id: "eval_hist", dataset: "smoke", agent: "general", cases: 1, passed: 1, latency: 1, cost: 0 }] });
        return json({});
      }),
    );
    render(<EvalsView />);
    // 点历史行回看：工具列应显示服务端返回的 tool_calls（原先恒空 "—"）
    const historyButton = await screen.findByTitle("点击查看该次报告");
    fireEvent.click(historyButton);
    await waitFor(() => expect(screen.getByText(/get_order, calculator/)).toBeTruthy());
  });
});
