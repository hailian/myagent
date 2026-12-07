import { describe, expect, it } from "vitest";

import { appendDelta, type StreamBubble } from "../lib/chatStream";

describe("appendDelta 按事件 agent 分段（第五轮低-4）", () => {
  it("同一 agent 的连续 delta 合并进同一气泡", () => {
    const stream: StreamBubble[] = [];
    appendDelta(stream, "订单已", "customer_service");
    appendDelta(stream, "发货", "customer_service");
    expect(stream).toHaveLength(1);
    expect(stream[0].content).toBe("订单已发货");
    expect(stream[0].agentTag).toBe("customer_service");
  });

  it("子代理与主管的 delta 分段成独立气泡", () => {
    const stream: StreamBubble[] = [];
    appendDelta(stream, "您的订单已发货。", "customer_service");
    appendDelta(stream, "综合两个专家的结果：", "supervisor");
    expect(stream).toHaveLength(2);
    expect(stream[0].agentTag).toBe("customer_service");
    expect(stream[1].agentTag).toBe("supervisor");
    expect(stream[1].content).toBe("综合两个专家的结果：");
  });

  it("工具卡之后开启新气泡（沿用原行为）", () => {
    const stream: StreamBubble[] = [
      { role: "tool", content: "", toolName: "get_order", agentTag: "customer_service" },
    ];
    appendDelta(stream, "查询完成：", "customer_service");
    expect(stream).toHaveLength(2);
    expect(stream[1].role).toBe("assistant");
  });

  it("agent 未标注的事件沿用合并行为", () => {
    const stream: StreamBubble[] = [];
    appendDelta(stream, "你好", undefined);
    appendDelta(stream, "！", undefined);
    expect(stream).toHaveLength(1);
    expect(stream[0].content).toBe("你好！");
  });

  it("reasoning 通道同样分段且不污染 content", () => {
    const stream: StreamBubble[] = [];
    appendDelta(stream, "先查订单", "customer_service", "reasoning");
    appendDelta(stream, "再回答", "customer_service", "reasoning");
    expect(stream).toHaveLength(1);
    expect(stream[0].reasoning).toBe("先查订单再回答");
    expect(stream[0].content).toBe("");
  });
});

// ───────────────────────── 六 低项：completeDelta（缓存命中直播补全） ─────────────────────────

import { completeDelta } from "../lib/chatStream";

describe("completeDelta（六 低项）", () => {
  it("缓存命中（流内只有 user）→ 新起回答气泡", () => {
    const stream: StreamBubble[] = [{ role: "user", content: "q" }];
    const filled = completeDelta(stream, "缓存答案", "kb_qa");
    expect(filled?.content).toBe("缓存答案");
    expect(stream[1].role).toBe("assistant");
    expect(stream[1].agentTag).toBe("kb_qa");
  });

  it("末尾空气泡且 agent 一致 → 就地补全", () => {
    const stream: StreamBubble[] = [
      { role: "user", content: "q" },
      { role: "assistant", content: "", agentTag: "kb_qa" },
    ];
    const filled = completeDelta(stream, "回答", "kb_qa");
    expect(filled?.content).toBe("回答");
    expect(stream.length).toBe(2);
  });

  it("无匹配气泡时新起（工具卡后到达的 completed）", () => {
    const stream: StreamBubble[] = [
      { role: "user", content: "q" },
      { role: "tool", content: "r", toolName: "t" },
    ];
    const bubble = completeDelta(stream, "拒绝语", undefined);
    expect(bubble?.content).toBe("拒绝语");
    expect(stream[2].role).toBe("assistant");
  });
});

// ───────────────────────── grounding.checked 落流（提交 6） ─────────────────────────
import { applyGroundingEvent } from "../lib/grounding";
import { groundingBadge } from "../lib/grounding";

describe("applyGroundingEvent（grounding.checked 更新直播气泡）", () => {
  it("content 替换最后一个 assistant 气泡正文（block/annotate/重答）", () => {
    const stream: StreamBubble[] = [
      { role: "assistant", content: "根据资料，签收后 30 天内可无理由退货 [1]。" },
    ];
    applyGroundingEvent(stream, { content: "抱歉，这个回答未能通过与检索资料的核对。", grounded: false, score: 0.2 });
    expect(stream[0].content).toBe("抱歉，这个回答未能通过与检索资料的核对。");
    expect(stream[0].grounding?.grounded).toBe(false);
  });

  it("citations 挂到最后一个 assistant 气泡", () => {
    const stream: StreamBubble[] = [{ role: "assistant", content: "结论 [1]。" }];
    applyGroundingEvent(stream, {
      citations: [{ index: 1, title: "退货政策", source: "", page: null, score: 0.9, cited: true }],
      score: 1, grounded: true,
    });
    expect(stream[0].citations?.length).toBe(1);
    expect(stream[0].grounding?.score).toBe(1);
  });

  it("没有 assistant 气泡时不动流", () => {
    const stream: StreamBubble[] = [{ role: "user", content: "问" }];
    applyGroundingEvent(stream, { content: "x", score: 1 });
    expect(stream.length).toBe(1);
    expect(stream[0].content).toBe("问");
  });

  it("多气泡（多智能体分段）取最后一个 assistant", () => {
    const stream: StreamBubble[] = [
      { role: "assistant", content: "子代理输出", agentTag: "kb_qa" },
      { role: "tool", content: "", toolName: "x" },
      { role: "assistant", content: "主管整合", agentTag: "sup" },
    ];
    applyGroundingEvent(stream, { content: "主管整合（已重答）", score: 1, grounded: true, regenerated: true });
    expect(stream[2].content).toBe("主管整合（已重答）");
    expect(stream[0].content).toBe("子代理输出");
  });
});

describe("groundingBadge", () => {
  it("接地/弃答/未通过三种徽标文案", () => {
    expect(groundingBadge({ score: 1, grounded: true })?.tone).toBe("ok");
    expect(groundingBadge({ score: 1, grounded: true, abstained: true })?.text).toContain("如实弃答");
    const warn = groundingBadge({ score: 0.4, grounded: false, reasons: ["fabricated_numbers"], action: "block" });
    expect(warn?.tone).toBe("warn");
    expect(warn?.text).toContain("编造数字");
    expect(warn?.text).toContain("已拦截");
    expect(groundingBadge(undefined)).toBeNull();
  });
});
