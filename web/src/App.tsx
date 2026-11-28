/** Console entry: tabs for Chat / Runs & Trace / Tools / Evals. */

import { useEffect, useState } from "react";
import { api, type AgentInfo, type ToolInfo } from "./api";
import { ChatView } from "./components/ChatView";
import { KBView } from "./components/KBView";
import { EvalsView } from "./components/EvalsView";
import { RunsView } from "./components/RunsView";
import { ToolsView } from "./components/ToolsView";

type Tab = "chat" | "kb" | "runs" | "tools" | "evals";

export function App() {
  const [tab, setTab] = useState<Tab>("chat");
  const [agents, setAgents] = useState<AgentInfo[]>([]);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [offline, setOffline] = useState(true);
  const [apiKey, setApiKey] = useState(localStorage.getItem("myagent.apiKey") || "");
  const [error, setError] = useState("");

  useEffect(() => {
    api.health().then((h) => setOffline(h.offline)).catch(() => setError("无法连接后端"));
    api.agents().then((r) => setAgents(r.agents)).catch(() => undefined);
    api.tools().then((r) => setTools(r.tools)).catch(() => undefined);
  }, []);

  const saveKey = (value: string) => {
    localStorage.setItem("myagent.apiKey", value);
    setApiKey(value);
  };

  return (
    <div className="shell">
      <header className="topbar">
        <div className="brand">
          <span className="logo">⚙</span> myagent 控制台
          {offline && <span className="badge badge-warn" title="未配置 API key，当前为离线演示模型">离线演示模型</span>}
        </div>
        <nav className="tabs">
          {(
            [
              ["chat", "对话"],
              ["kb", "知识库"],
              ["runs", "运行与 Trace"],
              ["tools", "工具与模型"],
              ["evals", "评测"],
            ] as [Tab, string][]
          ).map(([key, label]) => (
            <button key={key} className={`tab ${tab === key ? "active" : ""}`} onClick={() => setTab(key)}>
              {label}
            </button>
          ))}
        </nav>
        <input
          className="apikey"
          placeholder="X-API-Key（本地开发可用空）"
          value={apiKey}
          onChange={(event) => saveKey(event.target.value)}
        />
      </header>
      {error && <div className="banner banner-error">{error}</div>}
      <main className="content">
        {tab === "chat" && <ChatView agents={agents} />}
        {tab === "kb" && <KBView />}
        {tab === "runs" && <RunsView />}
        {tab === "tools" && <ToolsView tools={tools} agents={agents} />}
        {tab === "evals" && <EvalsView />}
      </main>
    </div>
  );
}
