import { useCallback, useEffect, useState } from "react";
import { api, type EvalReport } from "../api";

interface Comparison {
  baseline_eval_id: string;
  current_eval_id: string;
  pass_rate: { current: number; baseline: number; delta: number };
  avg_latency_ms: { current: number; baseline: number; delta: number };
  total_cost_usd: { current: number; baseline: number; delta: number };
  transitions: { fixed: string[]; regressed: string[]; still_passing: string[]; still_failing: string[] };
  verdict: string;
}

export function EvalsView() {
  const [runs, setRuns] = useState<Record<string, unknown>[]>([]);
  const [report, setReport] = useState<EvalReport | null>(null);
  const [dataset, setDataset] = useState("smoke");
  const [judge, setJudge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [baselineId, setBaselineId] = useState("");
  const [comparison, setComparison] = useState<Comparison | null>(null);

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

  const runCompare = async () => {
    if (!baselineId) return;
    setError("");
    setComparison(null);
    try {
      const { comparison } = await api.evalCompare(dataset, baselineId);
      setComparison(comparison as unknown as Comparison);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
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
                <td>
                  <button
                    className="ghost"
                    onClick={() => {
                      setBaselineId(String(run.eval_id));
                      setComparison(null);
                    }}
                    title="作为对比基线"
                  >
                    基线
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!runs.length && <div className="empty">还没有评测记录，点上方「运行评测」开始</div>}
        {baselineId && (
          <div style={{ marginTop: 12 }}>
            <button className="ghost" onClick={runCompare} disabled={!baselineId || busy}>
              对比最近一次 vs 基线（{baselineId.slice(0, 12)}）
            </button>
          </div>
        )}
        {comparison && (
          <div className="kb-hits" style={{ marginTop: 12 }}>
            <div className="kb-hit">
              <div className="head">趋势判定：{comparison.verdict}</div>
              <pre style={{ whiteSpace: "pre-wrap" }}>
                {`通过率  ${comparison.pass_rate.baseline} → ${comparison.pass_rate.current} (Δ${comparison.pass_rate.delta})\n` +
                  `平均延迟 ${Math.round(comparison.avg_latency_ms.baseline)} → ${Math.round(comparison.avg_latency_ms.current)}ms\n` +
                  `成本    $${comparison.total_cost_usd.baseline.toFixed(4)} → $${comparison.total_cost_usd.current.toFixed(4)}`}
              </pre>
              {comparison.transitions.fixed.length > 0 && (
                <div style={{ color: "var(--green)", fontSize: 12 }}>修复：{comparison.transitions.fixed.join(", ")}</div>
              )}
              {comparison.transitions.regressed.length > 0 && (
                <div style={{ color: "var(--red)", fontSize: 12 }}>退化：{comparison.transitions.regressed.join(", ")}</div>
              )}
              {comparison.transitions.still_failing.length > 0 && (
                <div style={{ color: "var(--amber)", fontSize: 12 }}>仍失败：{comparison.transitions.still_failing.join(", ")}</div>
              )}
            </div>
          </div>
        )}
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
