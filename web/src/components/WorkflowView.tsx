/**
 * DAG 可视化编排画布（面试缺口 #12）：拖拽摆位、点选连线、显式计划执行。
 *
 * 与 /chat 的分工：对话页让模型自己规划；这里由用户画 DAG（步骤 + depends_on），
 * POST /api/v1/workflows/run 显式执行——服务端跳过规划 LLM，复用 plan_execute
 * 的波次调度（同层并行、依赖失败级联）与审批停车。图校验前端先行
 * （validateDag 与后端 normalize_explicit_plan 同口径），运行中事件实时回涂
 * 节点状态（step.started → 运行中，plan.updated → 已完成/失败/跳过）。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { streamWorkflow, type AgentInfo } from "../api";
import {
  DEFAULT_LAYOUT,
  edgeMidpoint,
  edgePath,
  layeredLayout,
  validateDag,
  type DagStep,
} from "../lib/dagLayout";

type NodeStatus = "pending" | "running" | "done" | "failed" | "skipped";

const STATUS_LABEL: Record<NodeStatus, string> = {
  pending: "待执行",
  running: "运行中",
  done: "已完成",
  failed: "失败",
  skipped: "已跳过",
};

interface LogEntry {
  seq: number | undefined;
  type: string;
  text: string;
}

export function WorkflowView({ agents }: { agents: AgentInfo[] }) {
  const planAgents = useMemo(() => agents.filter((a) => a.mode === "plan_execute"), [agents]);
  const [steps, setSteps] = useState<DagStep[]>([]);
  const [positions, setPositions] = useState<Record<number, { x: number; y: number }>>({});
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [pendingFrom, setPendingFrom] = useState<number | null>(null);
  const [goal, setGoal] = useState("");
  const [agent, setAgent] = useState("");
  const [problems, setProblems] = useState<string[]>([]);
  const [running, setRunning] = useState(false);
  const [nodeStatus, setNodeStatus] = useState<Record<number, NodeStatus>>({});
  const [log, setLog] = useState<LogEntry[]>([]);
  const [output, setOutput] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const dragRef = useRef<{ id: number; dx: number; dy: number; moved: boolean } | null>(null);
  const canvasRef = useRef<HTMLDivElement | null>(null);

  // 默认选中第一个可编排代理：留空会把决定权交给服务端 default_agent（react 模式），
  // 用户画完直接点运行必 422——编排入口的默认值必须自己落在 plan_execute 上。
  useEffect(() => {
    if (planAgents.length && !planAgents.some((a) => a.name === agent)) setAgent(planAgents[0].name);
  }, [planAgents, agent]);

  const graph = useMemo(() => validateDag(steps), [steps]);
  const layout = useMemo(() => layeredLayout(steps), [steps]);
  // 用户拖过的节点用拖后位置，没拖过的跟布局走（新增步骤自动就位）
  const posOf = useCallback(
    (id: number) => positions[id] ?? layout[id] ?? { x: DEFAULT_LAYOUT.originX, y: DEFAULT_LAYOUT.originY },
    [positions, layout],
  );

  const addStep = () => {
    const id = steps.reduce((max, s) => Math.max(max, s.id), 0) + 1;
    setSteps([...steps, { id, title: `步骤 ${id}`, detail: "", depends_on: [] }]);
    setNodeStatus((s) => ({ ...s, [id]: "pending" }));
    setSelectedId(id);
  };

  const removeStep = (id: number) => {
    // 删除步骤时同步摘除它参与的依赖（悬空引用会被 validateDag 拦下，但这里直接清更顺）
    setSteps(
      steps
        .filter((s) => s.id !== id)
        .map((s) => ({ ...s, depends_on: s.depends_on.filter((d) => d !== id) })),
    );
    if (selectedId === id) setSelectedId(null);
    if (pendingFrom === id) setPendingFrom(null);
  };

  const updateStep = (id: number, patch: Partial<DagStep>) => {
    setSteps(steps.map((s) => (s.id === id ? { ...s, ...patch } : s)));
  };

  const addDependency = (from: number, to: number) => {
    if (from === to) return;
    setSteps(
      steps.map((s) =>
        s.id === to && !s.depends_on.includes(from) ? { ...s, depends_on: [...s.depends_on, from] } : s,
      ),
    );
  };

  const removeDependency = (from: number, to: number) => {
    setSteps(steps.map((s) => (s.id === to ? { ...s, depends_on: s.depends_on.filter((d) => d !== from) } : s)));
  };

  const relayout = () => setPositions({});

  // 节点指针交互：位移 <4px 视为点击（选中 / 连线目标），否则是拖拽摆位
  const onNodePointerDown = (event: React.PointerEvent, id: number) => {
    if ((event.target as HTMLElement).closest("button")) return; // 节点内按钮不触发拖拽
    const p = posOf(id);
    dragRef.current = { id, dx: event.clientX - p.x, dy: event.clientY - p.y, moved: false };
    // setPointerCapture 在 jsdom 上不存在（测试环境无真实指针），可选调用
    (event.currentTarget as HTMLElement).setPointerCapture?.(event.pointerId);
  };
  const onNodePointerMove = (event: React.PointerEvent) => {
    const drag = dragRef.current;
    if (!drag) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const bounds = canvas.getBoundingClientRect();
    const x = Math.max(0, Math.min(bounds.width - DEFAULT_LAYOUT.nodeWidth, event.clientX - bounds.left - drag.dx));
    const y = Math.max(0, Math.min(bounds.height - DEFAULT_LAYOUT.nodeHeight, event.clientY - bounds.top - drag.dy));
    const prev = posOf(drag.id);
    if (Math.abs(prev.x - x) > 3 || Math.abs(prev.y - y) > 3) drag.moved = true;
    if (drag.moved) setPositions((p) => ({ ...p, [drag.id]: { x, y } }));
  };
  const onNodePointerUp = (id: number) => {
    const drag = dragRef.current;
    dragRef.current = null;
    if (drag?.moved) return; // 拖拽不当作点击
    if (pendingFrom !== null) {
      // 连线模式：点到的节点成为依赖下游；点回源节点即取消
      if (id !== pendingFrom) addDependency(pendingFrom, id);
      setPendingFrom(null);
    } else {
      setSelectedId((cur) => (cur === id ? null : id));
    }
  };

  const run = async () => {
    if (!steps.length || running) return;
    if (graph.length) {
      setProblems(graph.map((p) => p.message));
      return;
    }
    if (!goal.trim()) {
      setProblems(["请填写本次编排要完成的目标"]);
      return;
    }
    setProblems([]);
    setNodeStatus(Object.fromEntries(steps.map((s) => [s.id, "pending" as NodeStatus])));
    setLog([]);
    setOutput("");
    setRunning(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await streamWorkflow(
        { goal, agent: agent || undefined, steps: steps.map((s) => ({ ...s })) },
        {
          signal: controller.signal,
          onEvent: (event) => {
            const data = event.data as Record<string, unknown>;
            const text =
              event.type === "step.started"
                ? `开始步骤 [${data.step}] ${data.title ?? ""}`
                : event.type === "plan.updated"
                  ? `进度 ${data.completed}/${data.total}：步骤 ${(data.last as { id?: number } | undefined)?.id} ${String((data.last as { status?: string } | undefined)?.status ?? "")}`
                  : event.type === "message.completed"
                    ? String(data.content ?? "")
                    : "";
            setLog((entries) => [...entries.slice(-40), { seq: event.seq, type: event.type, text }]);
            if (event.type === "step.started") {
              setNodeStatus((s) => ({ ...s, [Number(data.step)]: "running" }));
            } else if (event.type === "plan.updated") {
              const last = data.last as { id?: number; status?: string } | undefined;
              if (last?.id !== undefined && ["done", "failed", "skipped"].includes(String(last.status))) {
                setNodeStatus((s) => ({ ...s, [Number(last.id)]: last.status as NodeStatus }));
              }
            } else if (event.type === "message.completed") {
              setOutput(String(data.content ?? ""));
            }
          },
        },
      );
    } catch (err) {
      setProblems([err instanceof Error ? err.message : String(err)]);
    } finally {
      setRunning(false);
      abortRef.current = null;
    }
  };

  const selected = steps.find((s) => s.id === selectedId) ?? null;
  const edges = steps.flatMap((s) => s.depends_on.map((dep) => ({ from: dep, to: s.id })));

  return (
    <div className="workflow-layout">
      <div className="workflow-canvas-wrap">
        <div className="workflow-toolbar">
          <button className="btn" onClick={addStep} disabled={steps.length >= 12}>
            ＋ 添加步骤
          </button>
          <button className="btn" onClick={relayout} disabled={!steps.length}>
            整理布局
          </button>
          {pendingFrom !== null && (
            <span className="badge badge-warn">连线中：点击目标步骤建立依赖，再次点击源步骤取消</span>
          )}
          <span className="workflow-hint">{steps.length} 个步骤 · {edges.length} 条依赖（拖动节点摆位，节点上的「连接」引出依赖）</span>
        </div>
        {graph.length > 0 && (
          <div className="banner banner-error" role="alert">
            {graph.map((p, i) => (
              <div key={i}>{p.message}</div>
            ))}
          </div>
        )}
        <div className="workflow-canvas" ref={canvasRef} onPointerMove={onNodePointerMove}>
          <svg className="workflow-edges" aria-hidden>
            {edges.map(({ from, to }) => {
              const a = posOf(from);
              const b = posOf(to);
              const mid = edgeMidpoint(a, b);
              return (
                <g key={`${from}-${to}`}>
                  <path d={edgePath(a, b)} className="workflow-edge" />
                  <g
                    className="workflow-edge-delete"
                    role="button"
                    aria-label={`删除依赖 ${from} 到 ${to}`}
                    tabIndex={0}
                    onKeyDown={(e) => e.key === "Enter" && removeDependency(from, to)}
                    onClick={() => removeDependency(from, to)}
                  >
                    <circle cx={mid.x} cy={mid.y} r={9} />
                    <text x={mid.x} y={mid.y + 4}>
                      ×
                    </text>
                  </g>
                </g>
              );
            })}
          </svg>
          {steps.length === 0 && <div className="workflow-empty">还没有步骤——点「添加步骤」开始编排</div>}
          {steps.map((step) => {
            const p = posOf(step.id);
            const status: NodeStatus = nodeStatus[step.id] ?? "pending";
            return (
              <div
                key={step.id}
                className={`workflow-node ${selectedId === step.id ? "selected" : ""} ${pendingFrom === step.id ? "linking" : ""} status-${status}`}
                style={{ left: p.x, top: p.y, width: DEFAULT_LAYOUT.nodeWidth, height: DEFAULT_LAYOUT.nodeHeight }}
                role="button"
                tabIndex={0}
                aria-label={`步骤 ${step.id}：${step.title}，${STATUS_LABEL[status]}`}
                onPointerDown={(e) => onNodePointerDown(e, step.id)}
                onPointerUp={() => onNodePointerUp(step.id)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onNodePointerUp(step.id);
                  }
                }}
              >
                <div className="workflow-node-head">
                  <span className="workflow-node-id">#{step.id}</span>
                  <span className="workflow-node-title">{step.title || "（未命名）"}</span>
                </div>
                <div className="workflow-node-foot">
                  <span className={`workflow-node-status status-${status}`}>{STATUS_LABEL[status]}</span>
                  {step.depends_on.length > 0 && <span className="workflow-node-deps">依赖 {step.depends_on.join(",")}</span>}
                </div>
                <button
                  className="workflow-link-btn"
                  title="从这个步骤引出依赖"
                  aria-label={`从步骤 ${step.id} 引出依赖`}
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => {
                    e.stopPropagation();
                    setPendingFrom((cur) => (cur === step.id ? null : step.id));
                  }}
                >
                  →
                </button>
              </div>
            );
          })}
        </div>
      </div>

      <aside className="workflow-side">
        {selected ? (
          <div className="panel">
            <div className="panel-title">步骤 #{selected.id}</div>
            <label className="field">
              标题
              <input value={selected.title} onChange={(e) => updateStep(selected.id, { title: e.target.value })} maxLength={200} />
            </label>
            <label className="field">
              说明（给模型的执行要点）
              <textarea
                value={selected.detail}
                onChange={(e) => updateStep(selected.id, { detail: e.target.value })}
                maxLength={1000}
                rows={4}
              />
            </label>
            {selected.depends_on.length > 0 && (
              <div className="field">
                依赖的前置步骤
                <div className="dep-chips">
                  {selected.depends_on.map((dep) => (
                    <span key={dep} className="dep-chip">
                      #{dep}
                      <button aria-label={`移除对步骤 ${dep} 的依赖`} onClick={() => removeDependency(dep, selected.id)}>
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              </div>
            )}
            <div className="row-actions">
              <button className="btn btn-danger" onClick={() => removeStep(selected.id)}>
                删除步骤
              </button>
              {pendingFrom === null && (
                <button className="btn" onClick={() => setPendingFrom(selected.id)}>
                  从这一步引出依赖
                </button>
              )}
            </div>
          </div>
        ) : (
          <div className="panel panel-muted">点击画布上的节点编辑步骤</div>
        )}

        <div className="panel">
          <div className="panel-title">执行</div>
          <label className="field">
            目标（本次编排要完成什么）
            <textarea value={goal} onChange={(e) => setGoal(e.target.value)} rows={3} maxLength={24000} />
          </label>
          <label className="field">
            执行代理（仅 plan_execute 可编排）
            <select value={agent} onChange={(e) => setAgent(e.target.value)}>
              <option value="">默认</option>
              {planAgents.map((a) => (
                <option key={a.name} value={a.name}>
                  {a.name}
                </option>
              ))}
            </select>
          </label>
          <div className="row-actions">
            <button className="btn btn-primary" onClick={run} disabled={running || steps.length === 0}>
              {running ? "执行中…" : "运行编排"}
            </button>
            {running && (
              <button className="btn" onClick={() => abortRef.current?.abort()}>
                停止
              </button>
            )}
          </div>
          {problems.length > 0 && (
            <div className="banner banner-error" role="alert">
              {problems.map((p, i) => (
                <div key={i}>{p}</div>
              ))}
            </div>
          )}
          {output && <div className="workflow-output">{output}</div>}
          {log.length > 0 && (
            <div className="workflow-log" aria-label="运行事件">
              {log.map((entry, i) => (
                <div key={i} className="workflow-log-line">
                  <span className="workflow-log-type">{entry.type}</span>
                  {entry.text && <span>{entry.text.slice(0, 160)}</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
