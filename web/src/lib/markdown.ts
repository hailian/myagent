import DOMPurify from "dompurify";
import { marked } from "marked";

marked.setOptions({ breaks: true, gfm: true });

/** 模型/知识库输出的 Markdown → 安全 HTML（供气泡 innerHTML 渲染）。
 * img/form/style 整体剔除：外域图片是隐私外连向量（todo 控制台残余加固）。 */
export function renderMarkdown(content: string): string {
  return DOMPurify.sanitize(marked.parse(content, { async: false }) as string, {
    FORBID_TAGS: ["img", "form", "style"],
    FORBID_ATTR: ["style"], // style 属性可携带 CSS 背景图外连（background:url(...)），FORBID_TAGS 管不到
  });
}
