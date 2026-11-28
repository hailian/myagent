import { useCallback, useEffect, useState } from "react";
import { api, type EvalReport } from "../api";

export function EvalsView() {
  const [runs, setRuns] = useState<Record<string, unknown>[]>([]);
  const [report, setReport] = useState<EvalReport | null>(null);
  const [dataset, setDataset] = useState("smoke");
  const [judge, setJudge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    try {
      const data = await api.evals();
      setRuns(data.runs || []);
    } catch {
      /* evals may 404 before the first run */
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const runEval = async () => {
    setBusy(true);
    setError("");
    try {
      const { report } = await api.runEval(dataset, judge);
      setReport(report);
      refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="split">
      <section className="panel" style={{ borderRight: "1px solid var(--border)" }}>
        <h2>评测历史</h2>
        <div style={{ display: "flex", gap: 8, marginBottom: 12 }}>
          <select
            value={dataset}
            onChange={(event) => setDataset(event.target.value)}
            style={{ background: "var(--panel-2)", color: "var(--text)", border: "1px solid var(--border)", borderRadius: 8, padding: "6px 10px" }}
          >
            <option value="smoke">smoke（离线冒烟）</option>
            <option value="customer_service">customer_service（客服回归）</option>
          </select>
          <label style={{ fontSize: 12, color: "var(--muted)", display: "flex", alignItems: "center", gap: 4 }}>
            <input type="checkbox" checked={judge} onChange={(event) => setJudge(event.target.checked)} />
            LLM 评审
          </label>
          <button className="ghost" onClick={runEval} disabled={busy}>
            {busy ? "运行中…" : "运行评测"}
          </button>
        </div>
        {error && <div className="banner banner-error" style={{ borderRadius: 8 }}>{error}</div>}
        <table className="grid">
          <thead>
            <tr><th>评测 ID</th><th>数据集</th><th>通过</th><th>延迟</th><th>成本</th></tr>
          </thead>
          <tbody>
            {runs.map((run, index) => (
              <tr key={String(run.eval_id) + index}>
                <td style={{ fontFamily: "monospace", fontSize: 12 }}>{String(run.eval_id).slice(0, 12)}</td>
                <td>{String(run.dataset)}</td>
                <td>{String(run.passed)}/{String(run.cases)}</td>
                <td>{Math.round(Number(run.avg_latency_ms))}ms</td>
                <td>${Number(run.cost_usd).toFixed(4)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!runs.length && <div className="empty">还没有评测记录，点上方「运行评测」开始</div>}
      </section>
      <section className="panel">
        {!report && <div className="empty">运行一次评测查看报告</div>}
        {report && (
          <>
            <h2>报告 · {report.dataset}</h2>
            <div className="kv">
              <div className="card">通过率<b>{report.pass_rate ? Math.round(report.pass_rate * 100) : 0}% ({report.passed}/{report.cases})</b></div>
              <div className="card">平均延迟<b>{Math.round(report.avg_latency_ms)}ms</b></div>
              <div className="card">总成本<b>${report.total_cost_usd.toFixed(4)}</b></div>
              {report.avg_judge_score !== null && report.avg_judge_score !== undefined && (
                <div className="card">LLM 评分<b>{report.avg_judge_score}</b></div>
              )}
            </div>
            <table className="grid">
              <thead>
                <tr><th>用例</th><th>结果</th><th>失败指标</th><th>工具</th><th>延迟</th></tr>
              </thead>
              <tbody>
                {report.results.map((row) => {
                  const failedMetrics = Object.entries(row.scores)
                    .filter(([, v]) => !v.pass)
                    .map(([k]) => k);
                  return (
                    <tr key={row.case_id}>
                      <td><b>{row.case_id}</b></td>
                      <td className={row.passed ? "pass" : "fail"}>{row.passed ? "✓ 通过" : "✗ 失败"}</td>
                      <td style={{ color: "var(--amber)", fontSize: 12 }}>{failedMetrics.join(", ") || "—"}</td>
                      <td style={{ fontSize: 12, color: "var(--muted)" }}>{row.tool_calls.join(", ") || "—"}</td>
                      <td>{Math.round(row.latency_ms)}ms</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </>
        )}
      </section>
    </div>
  );
}
