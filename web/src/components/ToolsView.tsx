import { useState } from "react";
import { api, type AgentInfo, type ToolInfo } from "../api";

export function ToolsView({ tools, agents }: { tools: ToolInfo[]; agents: AgentInfo[] }) {
  const [selected, setSelected] = useState<ToolInfo | null>(null);
  const [argsText, setArgsText] = useState("{}");
  const [result, setResult] = useState("");
  const [error, setError] = useState("");

  const invoke = async () => {
    if (!selected) return;
    setError("");
    setResult("");
    try {
      const args = JSON.parse(argsText || "{}");
      const { result: output } = await api.invokeTool(selected.name, args);
      setResult(output.output || JSON.stringify(output));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const riskColor: Record<string, string> = {
    safe: "var(--muted)", read: "var(--accent)", write: "var(--amber)", dangerous: "var(--red)",
  };

  return (
    <div className="split">
      <section className="panel" style={{ borderRight: "1px solid var(--border)" }}>
        <h2>工具注册表（{tools.length}）</h2>
        <table className="grid">
          <thead>
            <tr><th>工具</th><th>风险</th><th>来源</th><th>审批</th><th></th></tr>
          </thead>
          <tbody>
            {tools.map((tool) => (
              <tr key={tool.name}>
                <td>
                  <b>{tool.name}</b>
                  <div style={{ color: "var(--muted)", fontSize: 12 }}>{tool.description.slice(0, 60)}</div>
                </td>
                <td><span style={{ color: riskColor[tool.risk_level] }}>{tool.risk_level}</span></td>
                <td style={{ fontSize: 12, color: "var(--muted)" }}>{tool.source}</td>
                <td>{tool.requires_approval ? "⚠ 人工" : "—"}</td>
                <td>
                  <button
                    className="ghost"
                    onClick={() => {
                      setSelected(tool);
                      setArgsText("{}");
                      setResult("");
                    }}
                  >
                    调试
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      <section className="panel" style={{ maxWidth: 420 }}>
        <h2>Agent 注册表</h2>
        <table className="grid">
          <tbody>
            {agents.map((agent) => (
              <tr key={agent.name}>
                <td>
                  <b>{agent.name}</b> <span style={{ color: "var(--muted)" }}>{agent.mode}</span>
                  {agent.subagents.length > 0 && (
                    <div style={{ color: "var(--muted)", fontSize: 12 }}>子代理: {agent.subagents.join(", ")}</div>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {selected && (
          <>
            <h2 style={{ marginTop: 24 }}>调试 {selected.name}</h2>
            <textarea
              style={{ width: "100%", height: 120, background: "var(--panel-2)", color: "var(--text)", border: "1px solid var(--border)", borderRadius: 8, padding: 10, fontFamily: "monospace" }}
              value={argsText}
              onChange={(event) => setArgsText(event.target.value)}
            />
            <button className="ghost" style={{ marginTop: 8 }} onClick={invoke}>
              执行（人工调用即视为审批）
            </button>
            {error && <div className="banner banner-error" style={{ borderRadius: 8, marginTop: 8 }}>{error}</div>}
            {result && (
              <pre style={{ background: "var(--panel)", border: "1px solid var(--border)", borderRadius: 8, padding: 10, fontSize: 12, whiteSpace: "pre-wrap", marginTop: 8 }}>
                {result}
              </pre>
            )}
          </>
        )}
      </section>
    </div>
  );
}
