/** API client: REST helpers + SSE streaming reader shared by all views. */

import {
  dedupeReplayedEvents,
  nextRecoveryPlan,
  RECOVERY_RETRY_DELAY_MS,
} from "./lib/sseRecovery";

export interface SessionInfo {
  id: string;
  agent: string;
  title: string;
  message_count: number;
  updated_at: number;
  archived: boolean;
}

export interface MessageInfo {
  id: string;
  role: string;
  content: string;
  reasoning?: string | null;
  agent?: string | null;
  name?: string | null; // tool 消息：产生该结果的工具名
  metadata?: Record<string, unknown> | null; // tool 消息：{latency_ms, success}
  tool_calls?: { id: string; name: string; arguments: unknown }[];
  tool_call_id?: string | null;
  created_at: number;
}

export interface RunInfo {
  id: string;
  session_id: string;
  agent: string;
  status: string;
  input: string;
  output: string;
  error?: string | null;
  pending_call: { id: string; name: string; arguments: unknown } | null;
  citations: Citation[];
  handoffs: { to: string; round: number }[];
  plan: { id: number; title: string; status: string; result?: string }[];
  usage: Record<string, number>;
  routed_model?: string | null;
  created_at: number;
  events?: RunEvent[];
}

export interface RunEvent {
  seq: number;
  type: string;
  agent?: string | null;
  timestamp: number;
  data: Record<string, unknown>;
}

export interface Citation {
  index: number;
  title: string;
  source: string;
  page?: number | null;
  score: number;
  // 后端台账扩展字段（EvidencePool / resolve_citations 回填；旧后端/旧缓存缺省）
  document_id?: string;
  chunk_id?: string;
  snippet?: string;
  kind?: string; // kb | web
  cited?: boolean;
  spans?: number[][];
  support?: number | null;
  vector_score?: number | null;
  lexical_score?: number | null;
  fused_score?: number | null;
  rerank_score?: number | null;
}

export interface ToolInfo {
  name: string;
  description: string;
  parameters?: Record<string, unknown>; // JSON Schema（面试点 #6：后端已返回，前端动态表单消费）
  risk_level: string;
  source: string;
  requires_approval: boolean;
  authorized: boolean;
}

export interface AgentInfo {
  name: string;
  description: string;
  mode: string;
  subagents: string[];
}

export interface KBDocument {
  id: string;
  kb: string;
  title: string;
  source: string;
  chunk_count: number;
  created_at: number;
  /** 所属租户（多租户隔离）：空串 = 默认租户；列表天然只含本租户可见文档 */
  tenant?: string;
}

export interface KBSearchHit {
  chunk_id: string;
  document_id: string;
  kb: string;
  title: string;
  source: string;
  text: string;
  score: number;
  page: number | null;
  heading: string;
  // 各腿分数（相关度质量门诊断用；旧后端/词法路由命中可为 null/缺省）
  vector_score?: number | null;
  lexical_score?: number | null;
  fused_score?: number | null;
  rerank_score?: number | null;
}

/** 论点级质量均值（faithfulness/各召回；只统计有分的用例，键按产出情况出现）。 */
export interface QualityMeans {
  avg: number;
  cases: number;
}

export interface EvalReport {
  eval_id: string;
  dataset: string;
  agent: string;
  cases: number;
  passed: number;
  pass_rate: number;
  avg_latency_ms: number;
  total_cost_usd: number;
  avg_judge_score?: number | null;
  quality?: Record<string, QualityMeans>;
  metric_failures: Record<string, number>;
  results: {
    case_id: string;
    passed: boolean;
    scores: Record<string, { pass?: boolean; [k: string]: unknown }>;  // llm_judge 与质量条目（未设阈值）无 pass 键
    output: string;
    tool_calls: string[];
    latency_ms: number;
  }[];
}

/** 读取 API key：默认存 sessionStorage（关标签页即清除，全库核对一 中-24），
 * 勾选"记住"才落 localStorage。两处都读以兼容旧数据。 */
export function readApiKey(): string {
  // storage 访问防御（六 低项）：禁 Cookie/沙箱 iframe 下 getItem 直接抛
  // SecurityError，首帧白屏。theme.ts 已是同款防御。
  try {
    return sessionStorage.getItem("myagent.apiKey") || localStorage.getItem("myagent.apiKey") || "";
  } catch {
    return "";
  }
}

const headers = (): HeadersInit => {
  const key = readApiKey();
  return key ? { "X-API-Key": key, "Content-Type": "application/json" } : { "Content-Type": "application/json" };
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, headers: { ...headers(), ...(init?.headers || {}) } });
  if (!response.ok) {
    const body = await response.json().catch(() => ({ error: { message: response.statusText } }));
    let message = body?.error?.message || `HTTP ${response.status}`;
    const details = body?.error?.details;
    if (Array.isArray(details) && details.length) {
      // 422 只回 "request validation failed"（六 低项）：附前两条校验明细便于自修
      const summary = details
        .slice(0, 2)
        .map((d) => `${Array.isArray(d.loc) ? d.loc.join(".") : d.loc}: ${d.msg}`)
        .join("; ");
      if (summary) message = `${message} (${summary})`;
    }
    throw new Error(message);
  }
  return response.json() as Promise<T>;
}

/** XHR 版 multipart 上传：fetch 拿不到上传进度，大 PDF 需要进度条。 */
function requestFormWithProgress<T>(
  path: string,
  form: FormData,
  onProgress: (percent: number) => void,
): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    const key = readApiKey();
    if (key) xhr.setRequestHeader("X-API-Key", key);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100));
    };
    xhr.onload = () => {
      let body: { error?: { message?: string }; document?: T } = {};
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        /* 非 JSON 响应（如网关错误页） */
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body.document as T);
      else reject(new Error(body?.error?.message || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error("网络错误，上传失败"));
    xhr.send(form);
  });
}

export const api = {
  health: () => request<{ status: string; offline: boolean; version?: string }>("/health"), // 服务端有意不返回 agents（拓扑不进公开健康检查）
  sessions: () => request<{ sessions: SessionInfo[] }>("/api/v1/sessions"),
  createSession: (agent: string, title: string) =>
    request<{ session: SessionInfo }>("/api/v1/sessions", { method: "POST", body: JSON.stringify({ agent, title }) }),
  session: (id: string) => request<{ session: SessionInfo & { messages: MessageInfo[] } }>(`/api/v1/sessions/${id}`),
  deleteSession: (id: string) => request<{ deleted: boolean }>(`/api/v1/sessions/${id}`, { method: "DELETE" }),
  run: (id: string) => request<{ run: RunInfo }>(`/api/v1/runs/${id}`),
  runs: () => request<{ runs: RunInfo[] }>("/api/v1/runs?limit=50"),
  // 会话级 runs 查询（中-17）：审批卡从持久化状态恢复需要按会话找 waiting_approval run
  runsForSession: (sessionId: string) =>
    request<{ runs: RunInfo[] }>(`/api/v1/runs?session_id=${encodeURIComponent(sessionId)}&limit=10`),
  tools: () => request<{ tools: ToolInfo[] }>("/api/v1/tools"),
  agents: () => request<{ agents: AgentInfo[] }>("/api/v1/agents"),
  evals: () => request<{ runs: Record<string, unknown>[] }>("/api/v1/evals"),
  evalResults: (evalId: string) =>
    request<{ results: { case_id: string; passed: boolean; scores: Record<string, unknown>; output: string; latency_ms: number; cost_usd: number; tool_calls?: string[] }[]; quality?: Record<string, QualityMeans> }>(
      `/api/v1/evals/${evalId}`,
    ),
  evalCompare: (current: string, baseline: string) =>
    request<{ comparison: Record<string, unknown> }>(
      `/api/v1/evals/compare?current=${encodeURIComponent(current)}&baseline=${encodeURIComponent(baseline)}`,
    ),
  renameSession: (id: string, title: string) =>
    request<{ session: SessionInfo }>(`/api/v1/sessions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    }),
  runEval: (dataset: string, useJudge: boolean) =>
    request<{ report: EvalReport }>("/api/v1/evals/run", {
      method: "POST",
      body: JSON.stringify({ dataset, use_judge: useJudge }),
    }),
  approve: (runId: string, decision: "approve" | "deny", toolCallId: string) =>
    request<{ run: RunInfo }>(`/api/v1/runs/${runId}/approval`, {
      method: "POST",
      body: JSON.stringify({ decision, tool_call_id: toolCallId }),
    }),
  cancel: (runId: string) => request<{ requested: boolean }>(`/api/v1/runs/${runId}/cancel`, { method: "POST" }),
  kbDocuments: (kb?: string) =>
    request<{ documents: KBDocument[] }>(`/api/v1/kb/documents${kb ? `?kb=${encodeURIComponent(kb)}` : ""}`),
  kbIngestFileWithProgress: (file: File, kb: string, title: string, onProgress: (percent: number) => void) => {
    const form = new FormData();
    form.append("file", file);
    form.append("kb", kb);
    if (title) form.append("title", title);
    return requestFormWithProgress<KBDocument>("/api/v1/kb/ingest/file", form, onProgress);
  },
  kbIngestText: (text: string, kb: string, title: string, chunkSize = 500, chunkOverlap = 80) =>
    request<{ document: KBDocument }>("/api/v1/kb/ingest/text", {
      method: "POST",
      body: JSON.stringify({ text, kb, title, chunk_size: chunkSize, chunk_overlap: chunkOverlap }),
    }),
  kbDelete: (documentId: string) =>
    request<{ deleted: boolean }>(`/api/v1/kb/documents/${documentId}`, { method: "DELETE" }),
  kbSearch: (query: string, kb: string | null, topK = 5) =>
    request<{ results: KBSearchHit[] }>("/api/v1/kb/search", {
      method: "POST",
      body: JSON.stringify({ query, kb, top_k: topK }),
    }),
  invokeTool: (name: string, args: Record<string, unknown>) =>
    request<{ result: { output: string; success: boolean } }>(`/api/v1/tools/${name}/invoke`, {
      method: "POST",
      body: JSON.stringify({ arguments: args }),
    }),
};

export interface StreamCallbacks {
  onEvent: (event: { type: string; runId?: string; seq?: number; agent?: string; data: Record<string, unknown> }) => void;
  signal?: AbortSignal;
}

interface SseProgress {
  runId: string;
  lastSeq: number; // 已完整消费的最大 seq；-1 = 尚未消费任何事件
}

/**
 * 读取一段 SSE 流并把事件推给 callbacks。返回是否看到终态事件。
 * 读流出错时抛出；已消费的 runId/seq 经 progress 累积，供断线续播使用。
 */
async function readSseStream(
  stream: ReadableStream<Uint8Array>,
  callbacks: StreamCallbacks,
  progress: SseProgress,
): Promise<boolean> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let done = false;
  try {
    while (!done) {
      const { value, done: finished } = await reader.read();
      if (finished) break;
      buffer += decoder.decode(value, { stream: true });
      // 分帧容忍 CRLF（六 低项）：仅按 \n\n 分帧时 CRLF 流整条零事件（表现为
      // "连接被服务端提前关闭"）。`\r?\n\r?\n` 双向兼容。
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const block of frames) {
        let type = "";
        let runId: string | undefined;
        let seq: number | undefined;
        const dataLines: string[] = [];
        for (const line of block.split(/\r?\n/)) {
          if (line.startsWith("event: ")) type = line.slice(7);
          else if (line.startsWith("id: ")) {
            const parts = line.slice(4).split(":");
            runId = parts[0];
            seq = Number(parts[1]);
          } else if (line.startsWith("data: ")) dataLines.push(line.slice(6));
          else if (line.startsWith("data:")) dataLines.push(line.slice(5)); // 无空格变体
        }
        // runId/seq 先登记再解析 payload（六 低项）：首帧损坏时续播才有锚点
        if (runId) progress.runId = runId;
        if (!dataLines.length) continue;
        let parsed: Record<string, unknown>;
        try {
          parsed = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
        } catch {
          continue; // 畸形帧跳过（续播仍可经 after_seq 补齐）
        }
        // SSE data 帧是完整 AgentEvent dump（真实载荷嵌在 .data 里）——归一化为
        // 内层 payload，与 after_seq 重放路径（直接返回 event.data）对齐。
        // 原实现把整个事件当 payload 透传：对话页实时工具卡/审批卡的
        // data.tool 全部 undefined（重放路径却是好的，两条路径不一致）。
        const data =
          parsed && typeof parsed === "object" && "type" in parsed && "data" in parsed
            ? (parsed.data as Record<string, unknown>)
            : parsed;
        // 顶层 type 缺失时回退 parsed.type 而不是已解包 payload 的（六 低项）：
        // 无 event: 行时 type 为空，回退读 data.type 得 undefined。
        const topType = typeof parsed.type === "string" ? parsed.type : undefined;
        // lastSeq 在 onEvent 成功之后才推进（全库核对四 杂项）：先推进后投递
        // 会把投递失败的事件标记为已消费，续播时被跳过。
        callbacks.onEvent({
          type: type || topType || (typeof data.type === "string" ? (data.type as string) : ""),
          runId,
          seq,
          // 发出事件的 agent（多智能体流分段依据，第五轮 低-4）：AgentEvent dump 顶层字段
          agent: typeof parsed.agent === "string" && parsed.agent ? parsed.agent : undefined,
          data,
        });
        if (seq !== undefined && Number.isFinite(seq)) progress.lastSeq = Math.max(progress.lastSeq, seq);
        const effectiveType = type || topType || "";
        if (effectiveType === "run.completed" || effectiveType === "run.failed" || effectiveType === "run.cancelled") done = true;
      }
    }
  } finally {
    void reader.cancel().catch(() => undefined); // 中断/结束时释放底层连接
  }
  return done;
}

/**
 * 断线续播循环（低-29）：按 nextRecoveryPlan 的决策调重放快照端点，
 * 补齐 seq > lastSeq 的事件并推进水位，直至 run 终态或超出重试上抛。
 * 重放端点不是流——未终态时以有限次重试轮询它兜底。
 */
async function recoverAfterDisconnect(
  callbacks: StreamCallbacks,
  progress: SseProgress,
  cause: unknown,
  options?: { recoveryRetryDelayMs?: number },
): Promise<void> {
  const retryDelay = options?.recoveryRetryDelayMs ?? RECOVERY_RETRY_DELAY_MS;
  const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
  let attempt = 0;
  let status: string | null = null;
  for (;;) {
    const plan = nextRecoveryPlan({
      runId: progress.runId || null,
      lastSeq: progress.lastSeq,
      attempt,
      status,
      aborted: callbacks.signal?.aborted ?? false,
    });
    if (plan.action === "finish") return;
    if (plan.action === "giveup") {
      if (plan.reason === "aborted") return; // 主动停止：静默收场，不算错误
      if (plan.reason === "no-run-id") {
        // 首帧前就断，无从续播：按现有错误路径上抛原始错误
        throw cause instanceof Error ? cause : new Error(String(cause ?? "SSE 流中断"));
      }
      throw new Error("连接中断且重试耗尽：run 未到终态，可稍后在「运行」页查看结果");
    }
    if (plan.attempt > 1) await sleep(retryDelay); // 首次重放立即执行，其后间隔等待
    const payload = await request<{ events: RunEvent[]; status: string }>(
      `/api/v1/runs/${encodeURIComponent(progress.runId)}/events?after_seq=${plan.afterSeq}`,
    );
    status = payload.status;
    attempt = plan.attempt;
    for (const event of dedupeReplayedEvents(payload.events || [], progress.lastSeq)) {
      progress.lastSeq = Math.max(progress.lastSeq, event.seq);
      callbacks.onEvent({ type: event.type, runId: progress.runId, seq: event.seq, agent: event.agent ?? undefined, data: event.data || {} });
    }
  }
}

/**
 * POST 一个 SSE 流式端点并增量解析事件（/chat 与 /workflows/run 共用）。
 * 低-29：流中途断开（读流出错/服务端提前关闭且未到终态）时不再整流丢弃——
 * 解析 `id: runId:seq` 得到的水位驱动 after_seq 重放补齐缺失事件后继续；
 * 主动中止（signal）静默收场。
 */
async function streamSsePost(
  path: string,
  body: unknown,
  callbacks: StreamCallbacks,
  options?: { recoveryRetryDelayMs?: number },
): Promise<void> {
  const response = await fetch(path, {
    method: "POST",
    headers: headers(),
    body: JSON.stringify(body),
    signal: callbacks.signal,
  });
  if (!response.ok || !response.body) {
    const detail = await response.json().catch(() => null);
    throw new Error(detail?.error?.message || `HTTP ${response.status}`);
  }
  const progress: SseProgress = { runId: "", lastSeq: -1 };
  try {
    const finished = await readSseStream(response.body, callbacks, progress);
    if (finished) return;
  } catch (err) {
    if (callbacks.signal?.aborted) return; // 主动停止：静默收场
    await recoverAfterDisconnect(callbacks, progress, err, options);
    return;
  }
  // 流提前关闭但未收到终态事件：视为断线，走续播
  await recoverAfterDisconnect(callbacks, progress, new Error("连接被服务端提前关闭"), options);
}

export async function streamChat(
  body: { content: string; session_id?: string; agent?: string },
  callbacks: StreamCallbacks,
  options?: { recoveryRetryDelayMs?: number },
): Promise<void> {
  return streamSsePost("/api/v1/chat", body, callbacks, options);
}

/**
 * 执行编排画布画好的 DAG 计划（面试缺口 #12）：POST /api/v1/workflows/run。
 * 计划由请求体显式给出（服务端不调规划 LLM），SSE 帧形态与 /chat 完全一致，
 * 断线续播语义同款。
 */
export async function streamWorkflow(
  body: { goal: string; steps: { id: number; title: string; detail?: string; depends_on: number[] }[]; agent?: string; session_id?: string },
  callbacks: StreamCallbacks,
  options?: { recoveryRetryDelayMs?: number },
): Promise<void> {
  return streamSsePost("/api/v1/workflows/run", body, callbacks, options);
}
