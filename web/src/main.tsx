import { createRoot } from "react-dom/client";
import { App } from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { resolveInitialTheme } from "./lib/theme";
import "./styles.css";

// 低-29：首帧前同步挂 .dark 类——深色用户不再先闪白屏（FOUC），
// 无显式选择时跟随系统 prefers-color-scheme。CSP 禁内联脚本，
// 不能放 index.html，故在入口模块于 createRoot 之前执行。
document.documentElement.classList.toggle("dark", resolveInitialTheme() === "dark");

createRoot(document.getElementById("root")!).render(
  <ErrorBoundary>
    <App />
  </ErrorBoundary>,
);
