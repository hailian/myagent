/**
 * 主题解析与应用（list.md 低-29）：
 * - localStorage["myagent.theme"] 的显式选择优先；
 * - 无存储值时跟随系统 prefers-color-scheme（原来完全不感知）；
 * - 由 main.tsx 在 createRoot 渲染前同步调用，首帧即挂 .dark 类，
 *   消除深色用户的白屏闪烁（FOUC）。CSP script-src 'self' 禁内联脚本，
 *   故初始化放在随入口 bundle 加载的本模块，而不是 index.html。
 */

export type Theme = "light" | "dark";

/** 读取显式主题选择；无效值/存储不可用时返回 null（视为无选择）。 */
export function readStoredTheme(): Theme | null {
  try {
    const value = localStorage.getItem("myagent.theme");
    return value === "dark" || value === "light" ? value : null;
  } catch {
    return null;
  }
}

/** 系统是否偏好深色；matchMedia 不可用（旧 jsdom 等）视为浅色。 */
export function systemPrefersDark(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-color-scheme: dark)").matches;
}

/** 初始主题：显式选择优先，否则跟随系统偏好。 */
export function resolveInitialTheme(): Theme {
  return readStoredTheme() ?? (systemPrefersDark() ? "dark" : "light");
}

/** 应用主题到文档根元素并持久化（用户一旦切换即记录显式选择，不再跟随系统）。 */
export function applyTheme(theme: Theme): void {
  document.documentElement.classList.toggle("dark", theme === "dark");
  try {
    localStorage.setItem("myagent.theme", theme);
  } catch {
    /* 隐私模式等存储不可用：只影响下次记忆，不影响本次生效 */
  }
}
