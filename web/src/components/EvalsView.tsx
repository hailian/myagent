import { useCallback, useEffect, useState } from "react";
import { api, type EvalReport } from "../api";
import { activateOnEnterSpace } from "../lib/a11y";

interface Comparison {
  baseline_eval_id: string;
  current_eval_id: string;
  pass_rate: { current: number; baseline: number; delta: number };
  avg_latency_ms: { current: number; baseline: number; delta: number };
  total_cost_usd: { current: number; baseline: number; delta: number };
  quality?: Record<string, { current: number; baseline: number; delta: number }>;
  transitions: { fixed: string[]; regressed: string[]; still_passing: string[]; still_failing: string[] };
  verdict: string;
}

// 质量指标中文标签（与后端 QUALITY_KEYS 对应；未知键原样展示）
const QUALITY_LABELS: Record<string, string> = {
  faithfulness: "忠实度",
  answer_recall: "答案召回",
  context_recall: "上下文召回",
  source_recall: "来源召回",
  citation_recall: "引用召回",
};

/** 逐用例 scores 里的质量条目（键在标签表内且值为对象）。 */
function qualityEntries(scores: EvalReport["results"][number]["scores"]): { key: string; label: string; entry: Record<string, unknown> }[] {
  return Object.entries(scores)
    .filter(([key, value]) => QUALITY_LABELS[key] && value !== null && typeof value === "object")
    .map(([key, value]) => ({ key, label: QUALITY_LABELS[key], entry: value as Record<string, unknown> }));
}

function qualityScoreText(entry: Record<string, unknown>): string {
  return typeof entry.score === "number" ? String(entry.score) : "N/A";
}

/** 质量条目明细：未支撑结论 / 遗漏要点（后端截断到前 3 条）。 */
function qualityDetailText(entry: Record<string, unknown>): string {
  const parts: string[] = [];
  if (Array.isArray(entry.unsupported) && entry.unsupported.length > 0) {
    parts.push(`未支撑：${(entry.unsupported as unknown[]).map(String).join("；")}`);
  }
  if (Array.isArray(entry.missing) && entry.missing.length > 0) {
    parts.push(`遗漏：${(entry.missing as unknown[]).map(String).join("；")}`);
  }
  return parts.join(" · ");
}

const LAST_REPORT_KEY = "myagent.lastEvalReport";

function loadLastReport(): EvalReport | null {
  try {
    const raw = localStorage.getItem(LAST_REPORT_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as EvalReport;
    // 形状校验（全库核对四 杂项）：损坏/旧版数据原先直接流入渲染——
    // report.total_cost_usd.toFixed / eval_id.slice 对 undefined 抛 TypeError，
    // 评测页进 ErrorBoundary 且"重试"后再崩，只能手动清存储。
    // 元素形状也校验（六 低项）：`results ?? []` 对缺失/null 放行、元素缺
    // scores/tool_calls 时渲染期 TypeError → ErrorBoundary 且"重试"再崩。
    const ok =
      parsed &&
      typeof parsed.eval_id === "string" &&
      typeof parsed.total_cost_usd === "number" &&
      typeof parsed.pass_rate === "number" &&
      Array.isArray(parsed.results) &&
      parsed.results.every(
        (r) =>
          r &&
          typeof r === "object" &&
          typeof r.case_id === "string" &&
          typeof r.passed === "boolean" &&
          // 渲染期直接 Object.entries(scores) / tool_calls.join（复查补全：首版只查了
          // case_id/passed，注释声称的两项并没拦住）
          typeof r.scores === "object" &&
          r.scores !== null &&
          Array.isArray(r.tool_calls),
      );
    if (!ok && raw) {
      try {
        localStorage.removeItem(LAST_REPORT_KEY); // 损坏数据清掉，"重试"不再反复崩
      } catch {
        /* storage 不可用 */
      }
    }
    return ok ? parsed : null;
  } catch {
    return null;
  }
}

function saveLastReport(report: EvalReport | null) {
  // 禁存储（SecurityError / 配额）时持久化只是 best-effort：抛出去会被 runEval 的
  // catch 当成评测失败弹错误条（复查补全，与 api.ts readApiKey 同款防御）
  try {
    if (report) localStorage.setItem(LAST_REPORT_KEY, JSON.stringify(report));
    else localStorage.removeItem(LAST_REPORT_KEY);
  } catch {
    /* storage 不可用：报告仅保内存态 */
  }
}

export function EvalsView() {
  const [runs, setRuns] = useState<Record<string, unknown>[]>([]);
  const [report, setReportState] = useState<EvalReport | null>(null);
  const [dataset, setDataset] = useState("smoke");
  const [judge, setJudge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [baselineId, setBaselineId] = useState("");
  const [comparison, setComparison] = useState<Comparison | null>(null);

  // 报告持久化：内存态在刷新后丢失，落 localStorage 并可点击历史行回看
  const setReport = useCallback((value: EvalReport | null) => {
    setReportState(value);
    saveLastReport(value);
  }, []);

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
    const restored = loadLastReport();
    if (restored) setReportState(restored);
  }, [refresh]);

  const openHistoryReport = async (evalId: string, row: Record<string, unknown>) => {
    setError("");
    try {
      // 服务端随行返回质量均值（条目存于 score_json 现算）；旧后端/旧评测无该键 → undefined
      const { results, quality } = await api.evalResults(evalId);
      setReport({
        eval_id: evalId,
        dataset: String(row.dataset ?? ""),
        agent: String(row.agent ?? ""),
        cases: Number(row.cases ?? results.length),
        passed: Number(row.passed ?? results.filter((r) => r.passed).length),
        pass_rate: Number(row.cases) ? Number(row.passed) / Number(row.cases) : 0,
        avg_latency_ms: Number(row.avg_latency_ms ?? 0),
        total_cost_usd: Number(row.cost_usd ?? 0),
        avg_judge_score: row.avg_judge_score === undefined ? null : Number(row.avg_judge_score),
        quality,
        metric_failures: {},
        results: results.map((r) => ({
          ...r,
          // 服务端逐用例持久化了 tool_calls（全库核对七 低项）：历史报告工具列不再恒空
          tool_calls: Array.isArray(r.tool_calls) ? r.tool_calls : [],
          scores: (r.scores ?? {}) as EvalReport["results"][number]["scores"],
        })),
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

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
    // 当前报告的评测 ID（localStorage 持久化的 report），不是数据集名——
    // 后端 /evals/compare 接收的是 eval_id（原实现传数据集名必 404）
    const currentId = report?.eval_id;
    if (!currentId || !baselineId) return;
    setError("");
    setComparison(null);
    try {
      const { comparison } = await api.evalCompare(currentId, baselineId);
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
          {/* 自定义数据集可自由输入（全库核对七 低项：select 写死两项，自定义数据集无法在控制台选） */}
          <input
            list="dataset-options"
            value={dataset}
            onChange={(event) => setDataset(event.target.value)}
            placeholder="数据集名（可自定义）"
            style={{ background: "var(--panel-2)", color: "var(--text)", border: "1px solid var(--border)", borderRadius: 8, padding: "6px 10px" }}
          />
          <datalist id="dataset-options">
            <option value="smoke">smoke（离线冒烟）</option>
            <option value="customer_service">customer_service（客服回归）</option>
          </datalist>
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
              <tr
                key={String(run.eval_id) + index}
                style={{ cursor: "pointer" }}
                onClick={() => openHistoryReport(String(run.eval_id), run)}
                /* 低-28：tr 无法换成 <button>，补 role/tabIndex/Enter+Space 键处理 */
                role="button"
                tabIndex={0}
                onKeyDown={activateOnEnterSpace(() => openHistoryReport(String(run.eval_id), run))}
                title="点击查看该次报告"
              >
                <td style={{ fontFamily: "monospace", fontSize: 12 }}>{String(run.eval_id).slice(0, 12)}</td>
                <td>{String(run.dataset)}</td>
                <td>{String(run.passed)}/{String(run.cases)}</td>
                <td>{Math.round(Number(run.avg_latency_ms))}ms</td>
                <td>${Number(run.cost_usd).toFixed(4)}</td>
                <td>
                  <button
                    className="ghost"
                    onClick={(event) => {
                      event.stopPropagation();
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
                  `成本    $${comparison.total_cost_usd.baseline.toFixed(4)} → $${comparison.total_cost_usd.current.toFixed(4)}` +
                  Object.entries(comparison.quality ?? {})
                    .map(([key, v]) => `\n${QUALITY_LABELS[key] ?? key}  ${v.baseline} → ${v.current} (Δ${v.delta})`)
                    .join("")}
              </pre>
              {comparison.quality && (
                <div style={{ color: "var(--red)", fontSize: 12 }}>
                  {Object.entries(comparison.quality)
                    .filter(([, v]) => v.delta < 0)
                    .map(([key, v]) => `${QUALITY_LABELS[key] ?? key}退化 ${v.delta}`)
                    .join("，")}
                </div>
              )}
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
        {!report && <div className="empty">运行一次评测查看报告，或点击左侧历史记录回看</div>}
        {report && (
          <>
            <h2>
              报告 · {report.dataset}
              <span style={{ fontSize: 12, color: "var(--muted)", fontWeight: 400, marginLeft: 8 }}>
                {report.eval_id.slice(0, 12)}
              </span>
            </h2>
            <div className="kv">
              <div className="card">通过率<b>{report.pass_rate ? Math.round(report.pass_rate * 100) : 0}% ({report.passed}/{report.cases})</b></div>
              <div className="card">平均延迟<b>{Math.round(report.avg_latency_ms)}ms</b></div>
              <div className="card">总成本<b>${report.total_cost_usd.toFixed(4)}</b></div>
              {report.avg_judge_score !== null && report.avg_judge_score !== undefined && (
                <div className="card">LLM 评分<b>{report.avg_judge_score}</b></div>
              )}
              {Object.entries(report.quality ?? {})
                .filter(([, v]) => v && typeof v.avg === "number")
                .map(([key, v]) => (
                  <div key={key} className="card" title={`质量均值（${v.cases} 例有分，N/A 不参与）`}>
                    {QUALITY_LABELS[key] ?? key}<b>{v.avg.toFixed(2)}</b>
                  </div>
                ))}
            </div>
            <table className="grid">
              <thead>
                <tr><th>用例</th><th>结果</th><th>失败指标</th><th>质量</th><th>工具</th><th>延迟</th></tr>
              </thead>
              <tbody>
                {report.results.map((row) => {
                  // 与后端 failed_metric_names 同款：llm_judge/未设阈值的质量条目无 pass 键
                  // （通过与否已联动 row.passed），不计为失败指标
                  const failedMetrics = Object.entries(row.scores)
                    .filter(([, v]) => v !== null && typeof v === "object" && "pass" in v && !(v as { pass?: boolean }).pass)
                    .map(([k]) => k);
                  const quality = qualityEntries(row.scores);
                  return (
                    <tr key={row.case_id}>
                      <td><b>{row.case_id}</b></td>
                      <td className={row.passed ? "pass" : "fail"}>{row.passed ? "✓ 通过" : "✗ 失败"}</td>
                      <td style={{ color: "var(--amber)", fontSize: 12 }}>{failedMetrics.join(", ") || "—"}</td>
                      <td style={{ fontSize: 12 }}>
                        {quality.length === 0 ? (
                          <span style={{ color: "var(--muted)" }}>—</span>
                        ) : (
                          <details>
                            <summary style={{ cursor: "pointer" }}>
                              {quality.map((q) => `${q.label} ${qualityScoreText(q.entry)}`).join(" · ")}
                            </summary>
                            <div style={{ color: "var(--muted)", marginTop: 4 }}>
                              {quality.map((q) => {
                                const detail = qualityDetailText(q.entry);
                                return <div key={q.key}>{detail ? `${q.label} · ${detail}` : q.label}</div>;
                              })}
                            </div>
                          </details>
                        )}
                      </td>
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
