import { useCallback, useEffect, useRef, useState } from "react";
import { api, type RunEvent, type RunInfo } from "../api";

const TERMINAL = new Set(["run.completed", "run.failed", "run.cancelled"]);

export function RunsView() {
  const [runs, setRuns] = useState<RunInfo[]>([]);
  const [active, setActive] = useState<RunInfo | null>(null);
  const [error, setError] = useState("");
  const activeIdRef = useRef<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      // 统一走 api.ts（原实现绕过客户端直连 fetch 并复制 authHeaders）；轮询
      // 期间保持用户已选中的 run，不再每 5 秒重置回第一条。
      const { runs } = await api.runs();
      setRuns(runs);
      const wanted = activeIdRef.current ?? runs[0]?.id;
      if (wanted) {
        const { run } = await api.run(wanted);
        // 轮询路径与 open 同款守卫（六 低项复查补全）：等待期间用户已切到别的 run，
        // 晚到的旧响应不得把选中跳回去——首版只守了点击路径，这里仍直接 setActive，
        // 窗口期内批准/取消按钮作用于旧 run（下一次轮询才自愈）。
        if ((activeIdRef.current ?? wanted) !== wanted) return;
        setActive(run);
      } else {
        setActive(null);
      }
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => clearInterval(timer);
  }, [refresh]);

  const open = async (id: string) => {
    // 全库核对四 杂项：fire-and-forget 调用统一收口
    try {
      activeIdRef.current = id;
      const { run } = await api.run(id);
      // 六 低项：慢 A 晚于 B 到达时不得回跳旧选中（期间批准/取消按钮作用于 A）
      if (activeIdRef.current !== id) return;
      setActive(run);
    } catch (err) {
      if (activeIdRef.current !== id) return; // 已离开的 run 的失败不再打扰
      setError(String(err));
    }
  };

  const cancel = async (id: string) => {
    try {
      await api.cancel(id);
    } catch (err) {
      setError(String(err));
    }
    refresh();
  };

  // 中-17：waiting_approval run 在「运行」页可直接批准/拒绝——原先这里只有取消，
  // 待审批 run 一旦在对话页失去审批卡（切会话/刷新）就永远无法在 UI 处理，
  // 孤儿占满会话并发槽后新消息 429 且无任何处理入口。
  const decide = async (id: string, decision: "approve" | "deny") => {
    const pending = active?.id === id ? active.pending_call : runs.find((r) => r.id === id)?.pending_call;
    if (!pending) return;
    try {
      await api.approve(id, decision, pending.id);
    } catch (err) {
      setError(String(err));
    }
    refresh();
  };

  const summary = active ? summarize(active.events || []) : null;

  return (
    <div className="split">
      <aside className="list">
        <button className="ghost" style={{ width: "100%", marginBottom: 8 }} onClick={refresh}>
          刷新
        </button>
        {runs.map((run) => (
          /* 低-28：裸 div onClick 改为语义化 <button>（无嵌套交互元素），Tab 可达、Enter/Space 原生触发 */
          <button
            type="button"
            key={run.id}
            className={`run-item ${active?.id === run.id ? "active" : ""}`}
            onClick={() => open(run.id)}
          >
            <div className="input">{run.input || "(无输入)"}</div>
            <div className="meta">
              <span className={`status ${run.status}`}>{run.status}</span> · {run.agent} ·{" "}
              {new Date(run.created_at * 1000).toLocaleTimeString()}
            </div>
          </button>
        ))}
        {!runs.length && <div className="empty">暂无运行记录</div>}
      </aside>
      <section className="panel">
        {error && <div className="banner banner-error">{error}</div>}
        {!active && <div className="empty">选择左侧运行查看详情</div>}
        {active && (
          <>
            <h2>
              {active.agent} · <span className={`status ${active.status}`}>{active.status}</span>
              {["running", "waiting_approval"].includes(active.status) && (
                <button className="ghost" style={{ marginLeft: 10 }} onClick={() => cancel(active.id)}>
                  取消运行
                </button>
              )}
              {active.status === "waiting_approval" && active.pending_call && (
                <>
                  <button className="approve" style={{ marginLeft: 10 }} onClick={() => decide(active.id, "approve")}>
                    批准 {active.pending_call.name}
                  </button>
                  <button className="deny" style={{ marginLeft: 6 }} onClick={() => decide(active.id, "deny")}>
                    拒绝
                  </button>
                </>
              )}
            </h2>
            <div className="kv">
              <div className="card">输入<b style={{ fontSize: 13 }}>{active.input.slice(0, 40) || "-"}</b></div>
              <div className="card">模型<b>{active.routed_model || "-"}</b></div>
              <div className="card">步骤<b>{active.usage?.steps ?? "-"}</b></div>
              <div className="card">工具调用<b>{active.usage?.tool_calls ?? 0}</b></div>
              <div className="card">Token<b>{active.usage?.input_tokens ?? 0} → {active.usage?.output_tokens ?? 0}</b></div>
              <div className="card">成本<b>${(active.usage?.cost ?? 0).toFixed(4)}</b></div>
            </div>
            {active.error && <div className="banner banner-error">{active.error}</div>}
            {summary && (
              <div className="kv">
                {Object.entries(summary.durationByKind).map(([kind, ms]) => (
                  <div className="card" key={kind}>
                    {kind} 耗时<b>{ms}ms × {summary.counts[kind]}</b>
                  </div>
                ))}
              </div>
            )}
            <div className="timeline">
              {(active.events || []).map((event) => (
                <EventRow key={event.seq} event={event} />
              ))}
              {!(active.events || []).length && <div className="empty">无事件</div>}
            </div>
          </>
        )}
      </section>
    </div>
  );
}

function EventRow({ event }: { event: RunEvent }) {
  const interesting = new Set([
    "message.completed", "tool.call", "tool.result", "approval.required",
    "plan.created", "plan.updated", "handoff", "guardrail.blocked", "cache.hit", "run.failed", "retrieval",
    "grounding.checked", "llm.request",
  ]);
  if (!interesting.has(event.type) && !TERMINAL.has(event.type)) return null;
  let payload = "";
  if (event.type === "llm.request") {
    // 单步 Prompt 调试视图（面试缺口 #10/#17）：展示发送给模型的完整消息快照
    const messages = (event.data.messages as { role: string; content: string }[] | undefined) ?? [];
    const parts = messages.map((m) => `[${m.role}] ${String(m.content).slice(0, 240)}`);
    payload = `${event.data.model ?? "?"} · ${messages.length} 条消息 · 工具 ${event.data.tools_count ?? 0} 个
${parts.join("\n")}`.slice(0, 1600);
  }
  else if (event.type === "tool.call") payload = `${event.data.tool}(${JSON.stringify(event.data.arguments)})`;
  else if (event.type === "tool.result") payload = `${event.data.tool} → ${String(event.data.output).slice(0, 220)}`;
  else if (event.type === "message.completed") payload = String(event.data.content).slice(0, 400);
  else if (event.type === "handoff") payload = `转交 ${event.data.to}: ${String(event.data.instruction || "").slice(0, 120)}`;
  else if (event.type === "plan.created") payload = (event.data.steps as { title: string }[] | undefined)?.map((s) => s.title).join(" → ") || "";
  else if (event.type === "approval.required") payload = `${event.data.tool} 需要审批`;
  else if (event.type === "retrieval") {
    const queries = (event.data.rewrite as { queries?: unknown } | undefined)?.queries;
    const derived = Array.isArray(queries) ? (queries as string[]) : [];
    const rewriteParts = [
      derived.length ? `改写 ${derived.map((q) => String(q).slice(0, 40)).join(" / ")}` : "",
      (event.data.rewrite as { cached?: boolean } | undefined)?.cached ? "缓存命中" : "",
      typeof (event.data.rewrite as { latency_ms?: unknown } | undefined)?.latency_ms === "number"
        ? `${((event.data.rewrite as { latency_ms: number }).latency_ms).toFixed(0)}ms`
        : "",
      (event.data.rewrite as { fallback?: string } | undefined)?.fallback || "",
    ].filter(Boolean);
    payload = `${String(event.data.query).slice(0, 120)} · ${String(event.data.hits)} 条${
      rewriteParts.length ? ` · ${rewriteParts.join(" · ")}` : ""
    }`;
  }
  else if (event.type === "grounding.checked") {
    const grounded = event.data.grounded;
    const score = typeof event.data.score === "number" ? event.data.score.toFixed(2) : "-";
    const invalid = (event.data.invalid_markers as number[] | undefined) ?? [];
    const reasons = (event.data.reasons as string[] | undefined)?.join("、") || "";
    payload = `接地 ${score}${grounded === true ? " ✓" : grounded === false ? " ✗" : ""}${reasons ? ` · ${reasons}` : ""}${
      invalid.length ? ` · 越界编号 ${invalid.join(",")}` : ""
    }`;
  } else payload = JSON.stringify(event.data).slice(0, 220);
  return (
    <div className="event">
      <div className="head">
        <code>{event.type}</code> {new Date(event.timestamp * 1000).toLocaleTimeString()} {event.agent || ""}
      </div>
      {payload && <pre>{payload}</pre>}
    </div>
  );
}

function summarize(events: RunEvent[]) {
  const durationByKind: Record<string, number> = {};
  const counts: Record<string, number> = {};
  let previous = events[0]?.timestamp;
  for (const event of events) {
    const kind = event.type.split(".")[0];
    if (previous !== undefined) {
      durationByKind[kind] = (durationByKind[kind] || 0) + (event.timestamp - previous) * 1000;
    }
    counts[kind] = (counts[kind] || 0) + 1;
    previous = event.timestamp;
  }
  return { durationByKind, counts };
}
