import type { KeyboardEvent } from "react";

/**
 * 键盘激活处理（list.md 低-28）：给 role="button" 的非原生可点元素
 * （如表格行 tr、含嵌套操作按钮的会话项 div）补齐 Enter/Space 触发，
 * 使其与原生 <button> 的键盘行为一致。
 *
 * 事件源必须是元素本身——内部已有真实控件（如行内"基线"按钮）时，
 * 其按键事件会冒泡上来，此处不得越权重复触发。
 */
export function activateOnEnterSpace(handler: () => void) {
  return (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    if (event.target !== event.currentTarget) return;
    event.preventDefault(); // 阻止 Space 滚动页面 / Enter 触发表单默认行为
    handler();
  };
}
