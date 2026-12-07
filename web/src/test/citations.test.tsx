import { describe, expect, it } from "vitest";
import { citationTooltip, prepareCitationTokens, restoreCitationTokens } from "../lib/citations";
import type { Citation } from "../api";

const CITATIONS: Citation[] = [
  { index: 1, title: "退货政策", source: "policy.pdf", page: 2, score: 0.9, snippet: "签收后 7 天内可无理由退货", cited: true },
  { index: 2, title: "保修政策", source: "", page: null, score: 0.8, cited: false },
];

describe("prepareCitationTokens（提交 6：正文角标两段式渲染）", () => {
  it("单标记/逗号列表/范围/全角逗号都拆成逐个占位符", () => {
    const { tokens } = prepareCitationTokens("根据 [1] 与 [2, 1] 以及 [1-2]，全角 [２，１]。", new Set([1, 2]));
    expect(tokens.map((t) => t.index)).toEqual([1, 2, 1, 1, 2, 2, 1]);
  });

  it("代码区与 markdown 链接里的括号数字不算标记", () => {
    const text = "见 [1](https://example.com) 与 `arr[0]`：\n```\nv[2]\n```\n正文 [2]。";
    const { tokens, text: replaced } = prepareCitationTokens(text, new Set([1, 2]));
    expect(tokens.map((t) => t.index)).toEqual([2]);
    expect(replaced).toContain("[1](https://example.com)"); // 链接原样保留
    expect(replaced).toContain("`arr[0]`"); // 行内代码原样保留
    expect(replaced).toContain("v[2]"); // 围栏代码原样保留
    expect(replaced.match(/@@CITE/g)?.length).toBe(1); // 只有正文里的 [2] 产出占位符
  });

  it("越界编号产 invalid 占位符", () => {
    const { tokens } = prepareCitationTokens("编造来源 [9]。", new Set([1]));
    expect(tokens.length).toBe(1);
    expect(tokens[0].valid).toBe(false);
  });
});

describe("restoreCitationTokens", () => {
  it("合法占位符还原成带 title 的角标，越界的带无效样式", () => {
    const prepared = prepareCitationTokens("依据 [1]；编造 [9]。", new Set([1]));
    const html = restoreCitationTokens(prepared.text, prepared.tokens, CITATIONS);
    expect(html).toContain('<sup class="cite" data-cite="1"');
    expect(html).toContain("签收后 7 天内可无理由退货"); // title 带片段
    expect(html).toContain("cite-invalid");
    expect(html).toContain("不在来源列表中");
    expect(html).not.toContain("@@CITE"); // 占位符全部被替换
  });

  it("无标记时原样返回", () => {
    const html = restoreCitationTokens("<p>正文</p>", [], CITATIONS);
    expect(html).toBe("<p>正文</p>");
  });

  it("tooltip：有来源带页码与片段，越界带提示", () => {
    expect(citationTooltip(CITATIONS[0], 1)).toContain("第 2 页");
    expect(citationTooltip(undefined, 9)).toContain("不在来源列表中");
  });
});
