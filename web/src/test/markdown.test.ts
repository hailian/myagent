import { describe, expect, it } from "vitest";
import { renderMarkdown } from "../lib/markdown";

describe("renderMarkdown 安全加固", () => {
  it("剔除 img/form/style——外域图片是隐私外连向量（todo 控制台残余加固）", () => {
    const html = renderMarkdown("![tracker](https://evil.com/pixel.png)\n\n<style>body{}</style>\n\n<form></form>");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<style");
    expect(html).not.toContain("<form");
  });

  it("剥离 script 与 javascript: 链接（XSS 兜底）", () => {
    const html = renderMarkdown("<script>alert(1)</script>\n\n[点我](javascript:alert(1))");
    expect(html).not.toContain("<script");
    expect(html).not.toContain("javascript:");
  });

  it("正常 Markdown 原样保留（加粗/行内代码/代码块/链接）", () => {
    const html = renderMarkdown("**加粗** `code` [文档](https://example.com)");
    expect(html).toContain("<strong>加粗</strong>");
    expect(html).toContain("<code>code</code>");
    expect(html).toContain('href="https://example.com"');
  });

  it("代码块包裹在 pre 里且不执行内容", () => {
    const html = renderMarkdown("```py\n<img src=x>\n```");
    expect(html).toContain("<pre");
    expect(html).not.toContain("<img");
  });

  it("style 属性整体剔除（CSS 背景图是隐私外连向量，FORBID_TAGS 管不到属性）", () => {
    const html = renderMarkdown('<div style="background:url(https://evil.com/x.png)">正文</div>');
    expect(html).not.toContain("style=");
    expect(html).not.toContain("evil.com");
    expect(html).toContain("正文");
  });
});

// ───────────────────────── 六 低项：外连向量扩展禁项 ─────────────────────────

describe("renderMarkdown 外连向量扩展（六 低项）", () => {
  it("video/audio/source/track/input/svg/table background 全部剔除", () => {
    const html = renderMarkdown(
      [
        '<video src="https://evil.example/v.mp4" poster="https://evil.example/p.jpg"></video>',
        '<audio src="https://evil.example/a.mp3"></audio>',
        "<video><source src=\\\"https://evil.example/s.mp4\\\"></video>",
        '<input type="image" src="https://evil.example/i.png">',
        '<svg><image href="https://evil.example/x.png"></image></svg>',
        '<table background="https://evil.example/bg.png"><tr><td>x</td></tr></table>',
      ].join("\n"),
    );
    expect(html).not.toContain("evil.example");
  });
});
