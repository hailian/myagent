/** API client: REST helpers + SSE streaming reader shared by all views. */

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
}

export interface ToolInfo {
  name: string;
  description: string;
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
  metric_failures: Record<string, number>;
  results: {
    case_id: string;
    passed: boolean;
    scores: Record<string, { pass: boolean; [k: string]: unknown }>;
    output: string;
    tool_calls: string[];
    latency_ms: number;
  }[];
}

const headers = (): HeadersInit => {
  const key = localStorage.getItem("myagent.apiKey") || "";
  return key ? { "X-API-Key": key, "Content-Type": "application/json" } : { "Content-Type": "application/json" };
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, headers: { ...headers(), ...(init?.headers || {}) } });
  if (!response.ok) {
    const body = await response.json().catch(() => ({ error: { message: response.statusText } }));
    throw new Error(body?.error?.message || `HTTP ${response.status}`);
  }
  return response.json() as Promise<T>;
}

async function requestForm<T>(path: string, form: FormData): Promise<T> {
  // multipart：不能手动设置 Content-Type（浏览器需要写入 boundary）
  const headers: HeadersInit = {};
  const key = localStorage.getItem("myagent.apiKey") || "";
  if (key) headers["X-API-Key"] = key;
  const response = await fetch(path, { method: "POST", body: form, headers });
  if (!response.ok) {
    const body = await response.json().catch(() => ({ error: { message: response.statusText } }));
    throw new Error(body?.error?.message || `HTTP ${response.status}`);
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
    const key = localStorage.getItem("myagent.apiKey") || "";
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
  health: () => request<{ status: string; offline: boolean; agents: string[] }>("/health"),
  sessions: () => request<{ sessions: SessionInfo[] }>("/api/v1/sessions"),
  createSession: (agent: string, title: string) =>
    request<{ session: SessionInfo }>("/api/v1/sessions", { method: "POST", body: JSON.stringify({ agent, title }) }),
  session: (id: string) => request<{ session: SessionInfo & { messages: MessageInfo[] } }>(`/api/v1/sessions/${id}`),
  deleteSession: (id: string) => request<{ deleted: boolean }>(`/api/v1/sessions/${id}`, { method: "DELETE" }),
  run: (id: string) => request<{ run: RunInfo }>(`/api/v1/runs/${id}`),
  runs: () => request<{ runs: RunInfo[] }>("/api/v1/runs?limit=50"),
  tools: () => request<{ tools: ToolInfo[] }>("/api/v1/tools"),
  agents: () => request<{ agents: AgentInfo[] }>("/api/v1/agents"),
  evals: () => request<{ runs: Record<string, unknown>[] }>("/api/v1/evals"),
  evalResults: (evalId: string) =>
    request<{ results: { case_id: string; passed: boolean; scores: Record<string, unknown>; output: string; latency_ms: number; cost_usd: number }[] }>(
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
  kbIngestFile: (file: File, kb: string, title: string) => {
    const form = new FormData();
    form.append("file", file);
    form.append("kb", kb);
    if (title) form.append("title", title);
    return requestForm<{ document: KBDocument }>("/api/v1/kb/ingest/file", form);
  },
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
  onEvent: (event: { type: string; runId?: string; seq?: number; data: Record<string, unknown> }) => void;
  signal?: AbortSignal;
}

/** POST /chat and incrementally parse the SSE stream. */
export async function streamChat(
  body: { content: string; session_id?: string; agent?: string },
  callbacks: StreamCallbacks,
): Promise<void> {
  const response = await fetch("/api/v1/chat", {
    method: "POST",
    headers: headers(),
    body: JSON.stringify(body),
    signal: callbacks.signal,
  });
  if (!response.ok || !response.body) {
    const detail = await response.json().catch(() => null);
    throw new Error(detail?.error?.message || `HTTP ${response.status}`);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let done = false;
  while (!done) {
    const { value, done: finished } = await reader.read();
    if (finished) break;
    buffer += decoder.decode(value, { stream: true });
    let index: number;
    while ((index = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, index);
      buffer = buffer.slice(index + 2);
      let type = "";
      let runId: string | undefined;
      let seq: number | undefined;
      const dataLines: string[] = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event: ")) type = line.slice(7);
        else if (line.startsWith("id: ")) {
          const parts = line.slice(4).split(":");
          runId = parts[0];
          seq = Number(parts[1]);
        } else if (line.startsWith("data: ")) dataLines.push(line.slice(6));
      }
      if (dataLines.length) {
        const data = JSON.parse(dataLines.join("\n"));
        callbacks.onEvent({ type: type || data.type, runId, seq, data });
        if (type === "run.completed" || type === "run.failed" || type === "run.cancelled") done = true;
      }
    }
  }
}
