import DOMPurify from "dompurify";
import { marked } from "marked";

marked.setOptions({ breaks: true, gfm: true });

/** 模型/知识库输出的 Markdown → 安全 HTML（供气泡 innerHTML 渲染）。
 * img/form/style + 一切可携带 src/href 外连的媒体与命名空间标签整体剔除
 * （全库核对六 低项）：video/audio/source/track/picture/input(type=image)/
 * svg(image href)/table(background) 原先原样放行，渲染即外连——生产被 CSP
 * 拦住，但 Vite dev / 无 CSP 静态托管无纵深。 */
const FORBID_TAGS = [
  "img", "form", "style", "video", "audio", "source", "track", "picture",
  "input", "svg", "math", "object", "embed", "iframe", "frame", "link", "base", "meta",
];
const FORBID_ATTR = ["style", "background", "poster", "ping", "srcdoc", "formaction"];
export function renderMarkdown(content: string): string {
  return DOMPurify.sanitize(marked.parse(content, { async: false }) as string, {
    FORBID_TAGS,
    FORBID_ATTR,
  });
}
