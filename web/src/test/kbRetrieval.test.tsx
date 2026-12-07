/**
 * 检索质量门批回归：KBView 命中行展示各腿分数（重排/向量/BM25）；
 * 服务端未返回各腿字段时（旧后端）不渲染对应片段。fetch 全部打桩，无网络。
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { KBView } from "../components/KBView";
import { formatLegScores } from "../lib/legScores";
import type { KBSearchHit } from "../api";

const json = (b: unknown) =>
  new Response(JSON.stringify(b), { status: 200, headers: { "content-type": "application/json" } });

/** 按 URL 分流的 fetch 打桩：文档列表与检索各自返回。 */
const stubFetch = (results: KBSearchHit[]) =>
  vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/kb/documents")) return json({ documents: [] });
    if (url.includes("/kb/search")) return json({ results });
    return json({});
  });

const HIT: KBSearchHit = {
  chunk_id: "c1",
  document_id: "d1",
  kb: "support",
  title: "售后政策",
  source: "",
  text: "自签收之日起 7 天内可无理由退货。",
  score: 0.0164,
  page: 1,
  heading: "",
  vector_score: 0.62,
  lexical_score: 1.3,
  fused_score: 0.0164,
  rerank_score: 0.91,
};

afterEach(() => {
  vi.unstubAllGlobals();
});

/** 模拟旧后端命中：不含各腿分数字段。 */
const legacyHit = (hit: KBSearchHit): KBSearchHit => ({
  ...hit,
  vector_score: undefined,
  lexical_score: undefined,
  fused_score: undefined,
  rerank_score: undefined,
});

describe("formatLegScores", () => {
  it("拼接重排/向量/BM25 分数片段", () => {
    expect(formatLegScores(HIT)).toBe("重排 0.91 · 向量 0.62 · BM25 1.30");
  });

  it("无各腿字段（旧后端）返回空串", () => {
    expect(
      formatLegScores({ ...HIT, vector_score: null, lexical_score: null, rerank_score: null }),
    ).toBe("");
    expect(formatLegScores(legacyHit(HIT))).toBe("");
  });

  it("仅词法命中只显示 BM25 片段", () => {
    expect(formatLegScores({ ...HIT, vector_score: null, rerank_score: null })).toBe("BM25 1.30");
  });
});

describe("KBView 检索结果", () => {
  it("命中行渲染各腿分数", async () => {
    vi.stubGlobal("fetch", stubFetch([HIT]));
    render(<KBView />);
    const input = screen.getByPlaceholderText(/试试换个说法提问/);
    fireEvent.change(input, { target: { value: "退货" } });
    fireEvent.click(screen.getByText("检索"));
    expect(await screen.findByText(/重排 0\.91 · 向量 0\.62 · BM25 1\.30/)).toBeTruthy();
  });

  it("旧后端（无各腿字段）命中行不渲染分数片段", async () => {
    vi.stubGlobal("fetch", stubFetch([legacyHit(HIT)]));
    render(<KBView />);
    const input = screen.getByPlaceholderText(/试试换个说法提问/);
    fireEvent.change(input, { target: { value: "退货" } });
    fireEvent.click(screen.getByText("检索"));
    expect(await screen.findByText(/score=0\.0164 · 售后政策/)).toBeTruthy();
    expect(screen.queryByText(/向量 0\.62/)).toBeNull();
  });
});
