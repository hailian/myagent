/** Console entry: dashboard-style shell — left sidebar nav + top bar (API key / theme toggle). */

import { useEffect, useRef, useState, type SVGProps } from "react";
import { api, readApiKey, type AgentInfo, type ToolInfo } from "./api";
import { applyTheme, resolveInitialTheme } from "./lib/theme";
import { ChatView } from "./components/ChatView";
import { KBView } from "./components/KBView";
import { EvalsView } from "./components/EvalsView";
import { RunsView } from "./components/RunsView";
import { ToolsView } from "./components/ToolsView";
import { WorkflowView } from "./components/WorkflowView";

type Tab = "chat" | "workflow" | "kb" | "runs" | "tools" | "evals";

/** lucide 风格线性图标（stroke 继承 currentColor，16px 网格）。 */
function Icon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      width={16}
      height={16}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden
      {...props}
    />
  );
}

const ICONS = {
  chat: <Icon><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" /></Icon>,
  kb: (
    <Icon>
      <ellipse cx="12" cy="5" rx="9" ry="3" />
      <path d="M3 5v14a9 3 0 0 0 18 0V5" />
      <path d="M3 12a9 3 0 0 0 18 0" />
    </Icon>
  ),
  runs: <Icon><path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.51 0L9.6 2.18a.25.25 0 0 0-.51 0l-2.35 8.36A2 2 0 0 1 4.8 12H2" /></Icon>,
  tools: <Icon><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" /></Icon>,
  evals: (
    <Icon>
      <path d="M10 2v7.527a2 2 0 0 1-.211.896L4.72 20.55a1 1 0 0 0 .9 1.45h12.76a1 1 0 0 0 .9-1.45l-5.069-10.127A2 2 0 0 1 14 9.527V2" />
      <path d="M8.5 2h7" />
      <path d="M7 16h10" />
    </Icon>
  ),
  moon: <Icon><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" /></Icon>,
  workflow: (
    <Icon>
      <circle cx="6" cy="6" r="3" />
      <circle cx="18" cy="18" r="3" />
      <circle cx="6" cy="18" r="3" />
      <path d="M6 9v6" />
      <path d="M9 6h5a4 4 0 0 1 4 4v5" />
    </Icon>
  ),
  sun: (
    <Icon>
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2" />
      <path d="M12 20v2" />
      <path d="m4.93 4.93 1.41 1.41" />
      <path d="m17.66 17.66 1.41 1.41" />
      <path d="M2 12h2" />
      <path d="M20 12h2" />
      <path d="m6.34 17.66-1.41 1.41" />
      <path d="m19.07 4.93-1.41 1.41" />
    </Icon>
  ),
};

const NAV_GROUPS: { label: string; items: [Tab, string][] }[] = [
  {
    label: "功能",
    items: [
      ["chat", "对话"],
      ["workflow", "编排"],
      ["kb", "知识库"],
      ["runs", "运行与 Trace"],
      ["evals", "评测"],
    ],
  },
  { label: "系统", items: [["tools", "工具与模型"]] },
];

export function App() {
  const [tab, setTab] = useState<Tab>("chat");
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [offline, setOffline] = useState(true);
  const [version, setVersion] = useState("");
  const [apiKey, setApiKey] = useState(readApiKey());
  const [rememberKey, setRememberKey] = useState(() => {
    try {
      return localStorage.getItem("myagent.apiKey") !== null;
    } catch {
      return false; // storage 不可用（禁 Cookie/沙箱 iframe）首帧不崩（六 低项）
    }
  });
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [error, setError] = useState("");
  // 低-29：初始主题与 main.tsx 用同一来源（显式选择优先，否则跟随系统偏好），
  // 切换即写入 localStorage 记录显式选择（此后不再跟随系统）
  const [dark, setDark] = useState(() => resolveInitialTheme() === "dark");

  // 全库核对四 杂项：首帧 applyTheme 不落 localStorage（否则"跟随系统偏好"被
  // 固化成显式选择）；ref 区分首帧与用户切换，切换才持久化。
  const themeTouched = useRef(false);
  useEffect(() => {
    applyTheme(dark ? "dark" : "light", themeTouched.current);
    themeTouched.current = true;
  }, [dark]);

  useEffect(() => {
    api.health().then((h) => {
      setOffline(h.offline);
      setVersion(h.version || "");  // 页脚版本单一来源（全库核对七 低项：曾硬编码 v0.2.0）
    }).catch(() => setError("无法连接后端"));
  }, []);

  // 填入/更换 API key 后立即重新拉取平台信息（原实现只拉一次，401 被吞掉，
  // 必须手动刷新页面才能看到 agents/tools）
  useEffect(() => {
    // 全库核对四 杂项：每个键击触发 agents+tools 两个请求（无防抖无取消）——
    // 慢网下旧响应可后到覆盖新响应。300ms 防抖 + 重触发/卸载时清理。
    const timer = setTimeout(() => {
      api.agents().then((r) => setAgents(r.agents)).catch(() => undefined);
      api.tools().then((r) => setTools(r.tools)).catch(() => undefined);
    }, 300);
    return () => clearTimeout(timer);
  }, [apiKey]);

  const saveKey = (value: string, remember: boolean) => {
    // 默认 sessionStorage（关标签页即清除）；勾选"记住"才落 localStorage（全库核对一 中-24）
    try {
      sessionStorage.removeItem("myagent.apiKey");
      localStorage.removeItem("myagent.apiKey");
      (remember ? localStorage : sessionStorage).setItem("myagent.apiKey", value);
    } catch {
      // storage 不可用时仅保内存态（六 低项）
    }
    setRememberKey(remember);
    setApiKey(value);
  };

  return (
    <div className="shell">
      <aside className={`sidebar ${sidebarCollapsed ? "collapsed" : ""}`}>
        <div className="brand">
          <span className="logo">⚙</span>
          <span className="brand-text">myagent 控制台</span>
          {offline && <span className="badge badge-warn" title="未配置 API key，当前为离线演示模型">离线</span>}
        </div>
        <button
          className="sidebar-toggle"
          title={sidebarCollapsed ? "展开侧栏" : "收起侧栏"}
          onClick={() => setSidebarCollapsed(!sidebarCollapsed)}
        >
          {sidebarCollapsed ? "▤" : "◧"}
        </button>
        {NAV_GROUPS.map((group) => (
          <div key={group.label}>
            <div className="nav-group">{group.label}</div>
            <nav className="side-nav">
              {group.items.map(([key, label]) => (
                <button
                  key={key}
                  className={`nav-item ${tab === key ? "active" : ""}`}
                  title={sidebarCollapsed ? label : undefined}
                  onClick={() => setTab(key)}
                >
                  {ICONS[key]}
                  <span>{label}</span>
                </button>
              ))}
            </nav>
          </div>
        ))}
        <div className="sidebar-footer">myagent{version ? ` v${version}` : ""}</div>
      </aside>
      <div className="main">
        <header className="topbar">
          <div className="spacer" />
          <input
            className="apikey"
            type="password"
            autoComplete="off"
            placeholder="X-API-Key（本地开发用 myagent serve 打印的 dev key）"
            value={apiKey}
            onChange={(event) => saveKey(event.target.value, rememberKey)}
          />
          <label className="remember-key" title="勾选后密钥存 localStorage（持久），默认仅存 sessionStorage（关标签页即清除）">
            <input
              type="checkbox"
              checked={rememberKey}
              onChange={(event) => {
                if (apiKey) saveKey(apiKey, event.target.checked);
                else setRememberKey(event.target.checked);
              }}
            />
            记住
          </label>
          <button
            className="icon-btn"
            title={dark ? "切换到浅色" : "切换到深色"}
            onClick={() => setDark((value) => !value)}
          >
            {dark ? ICONS.sun : ICONS.moon}
          </button>
        </header>
        {error && <div className="banner banner-error">{error}</div>}
        <main className="content">
          {tab === "chat" && <ChatView agents={agents} />}
          {tab === "workflow" && <WorkflowView agents={agents} />}
          {tab === "kb" && <KBView />}
          {tab === "runs" && <RunsView />}
          {tab === "tools" && <ToolsView tools={tools} agents={agents} />}
          {tab === "evals" && <EvalsView />}
        </main>
      </div>
    </div>
  );
}
