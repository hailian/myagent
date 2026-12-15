import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  api,
  streamChat,
  type AgentInfo,
  type Citation,
  type MessageInfo,
  type SessionInfo,
} from "../api";
import { renderMarkdown } from "../lib/markdown";
import { findParkedApproval } from "../lib/approval";
import { eventBelongsToCurrentSession } from "../lib/sessionScope";
import { appendDelta, completeDelta } from "../lib/chatStream";
import { applyGroundingEvent, groundingBadge, type GroundingInfo } from "../lib/grounding";
import { prepareCitationTokens, renderHighlightedSnippet, restoreCitationTokens } from "../lib/citations";
import { activateOnEnterSpace } from "../lib/a11y";

interface ChatMessage {
  role: "user" | "assistant" | "tool";
  content: string;
  reasoning?: string;
  agentTag?: string;
  toolName?: string;
  toolArgs?: string;
  toolOk?: boolean;
  toolCallId?: string;
  citations?: Citation[];
  grounding?: GroundingInfo;
}

// 外链加固：模型输出/知识库内容里的 <a> 统一新窗口 + noopener（防 reverse-tabnabbing）
document.addEventListener("click", (event) => {
  const anchor = (event.target as HTMLElement | null)?.closest?.("a");
  if (anchor instanceof HTMLAnchorElement && anchor.host !== window.location.host) {
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
  }
});

export function ChatView({ agents }: { agents: AgentInfo[] }) {
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [activeId, setActiveId] = useState("");
  const [messages, setMessages] = useState<MessageInfo[]>([]);
  const [live, setLive] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [agent, setAgent] = useState("general");
  const [busy, setBusy] = useState(false);
  const [approval, setApproval] = useState<{ runId: string; toolCallId: string; tool: string; args: string } | null>(null);
  const [error, setError] = useState("");
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const runIdRef = useRef<string>("");
  // 中-13：已成功决策的审批（"run:call"）——批准/拒绝后，同一条流仍在推事件
  // （恢复 run 的 tool.result/message.delta、deny 决策回传），旧 pending 闭包
  // 不得再把已决策的审批卡挂出来（复活卡点批准必 409）。
  const handledApprovalRef = useRef<string>("");
  // 中-26：会话 id 的同步 ref——onEvent/定时器等闭包里以它为准判断"仍是当前
  // 会话"（state 闭包值在切换后会过期）。每次 setActiveId 必须同步更新此 ref。
  const activeIdRef = useRef("");
  // 中-26：decide() 的延迟刷新定时器——切换会话/卸载时清理，回调执行前校验会话
  const decisionTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearDecisionTimer = useCallback(() => {
    if (decisionTimerRef.current !== null) {
      clearTimeout(decisionTimerRef.current);
      decisionTimerRef.current = null;
    }
  }, []);

  /** 切换活跃会话：state 与 ref 同步更新（ref 供异步闭包比对）。 */
  const activateSession = useCallback((id: string) => {
    activeIdRef.current = id;
    setActiveId(id);
  }, []);

  // 中-26：卸载时中止在途流并清理延迟定时器
  useEffect(
    () => () => {
      abortRef.current?.abort();
      if (decisionTimerRef.current !== null) clearTimeout(decisionTimerRef.current);
    },
    [],
  );

  const refreshSessions = useCallback(async () => {
    const { sessions } = await api.sessions();
    setSessions(sessions);
    return sessions;
  }, []);

  const openSession = useCallback(
    async (id: string) => {
      // 中-26：流式进行中切换会话——先中止旧流并清空 live/审批/运行态，
      // 否则旧流的 onEvent 会持续把旧会话内容写进新会话视图。
      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null; // 置空使旧流 finally/onEvent 的 ownership 校验失效
      }
      // 中-12：旧流已不归本组件管——runIdRef 不清则下一次 run 的 id 写不进来，
      // 「停止」按钮会取消到上一个会话的旧 run（新 run 服务端继续跑而 UI 显示已停止）。
      runIdRef.current = "";
      clearDecisionTimer();
      activateSession(id);
      setLive([]);
      setApproval(null);
      setBusy(false);
      setError("");
      try {
        const { session } = await api.session(id);
        // 等待加载期间用户可能又切走：只把消息落进仍是当前的会话
        if (activeIdRef.current === id) {
          setMessages(session.messages || []);
          setAgent(session.agent);
        }
      } catch (err) {
        // 全库核对四 杂项：openSession 被多处 fire-and-forget 调用——会话已删
        // （404）等失败原先变成 unhandled rejection，界面无任何反馈。
        if (activeIdRef.current === id) setError(String(err));
      }
      // 中-17：审批卡从持久化状态恢复——原先只存在于 SSE approval.required 事件，
      // 切会话/刷新页面后卡片消失、待审批 run 在控制台永远无法批准（孤儿占满
      // 会话并发槽后新消息 429 且 UI 无处理入口）。服务端早已在 run.pending_call
      // 持久化该信息，打开会话时按状态找回。
      try {
        const { runs } = await api.runsForSession(id);
        const restored = findParkedApproval(runs);
        if (restored && activeIdRef.current === id) setApproval(restored);
      } catch {
        // 恢复失败不阻塞会话打开（runs 查询无权限/网络抖动时静默）
      }
    },
    [clearDecisionTimer, activateSession],
  );

  useEffect(() => {
    refreshSessions().then((items) => {
      if (items.length) openSession(items[0].id);
    }).catch(() => undefined);
  }, [refreshSessions, openSession]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, live]);

  const send = async () => {
    const content = input.trim();
    if (!content || busy) return;
    setError("");
    setBusy(true);
    setInput("");
    const controller = new AbortController();
    abortRef.current = controller;
    runIdRef.current = ""; // 中-12：新流从零登记 run id（残留的旧 id 会让「停止」取消到旧 run）
    // 中-26：闭包捕获发起流时的会话 id——onEvent 写入前以 ref 里的当前值比对
    const streamSessionId = activeIdRef.current;
    const stream: ChatMessage[] = [{ role: "user", content }];  // 用户消息常驻流数组，不被事件覆盖
    setLive([
      { role: "user", content },
      { role: "assistant", content: "", reasoning: "…" },
    ]);
    let pending: { runId: string; toolCallId: string; tool: string; args: string } | null = null;
    try {
      await streamChat(
        { content, session_id: streamSessionId || undefined, agent },
        {
          signal: controller.signal,
          onEvent: (event) => {
            // 中-26：切换会话后旧流事件一律丢弃——会话 id 不匹配、流已被
            // 新流接管（abortRef 易主）或已中止时不得写入新会话视图
            if (
              !eventBelongsToCurrentSession({
                streamSessionId,
                currentSessionId: activeIdRef.current,
                ownsStreamSlot: abortRef.current === controller,
                aborted: controller.signal.aborted,
              })
            ) {
              return;
            }
            const { type, data, runId, agent } = event;
            if (runId && !runIdRef.current) runIdRef.current = runId;
            if (type === "reasoning.delta" && data.text) {
              // 低-4：delta 按 agent 分段（多智能体流不再把子代理输出与主管答案拼进同一段）
              appendDelta(stream, String(data.text), agent, "reasoning");
            } else if (type === "message.delta" && data.text) {
              appendDelta(stream, String(data.text), agent);
            } else if (type === "tool.call") {
              stream.push({
                role: "tool", content: "", toolName: String(data.tool),
                toolArgs: JSON.stringify(data.arguments, null, 1),
                toolCallId: String(data.tool_call_id ?? ""),
              });
            } else if (type === "tool.result") {
              // 按 tool_call_id 配对（同名工具并行调用时按名字会配错卡）
              const callId = String(data.tool_call_id ?? "");
              const card = [...stream]
                .reverse()
                .find(
                  (m) =>
                    m.role === "tool" &&
                    m.toolOk === undefined &&
                    (callId ? m.toolCallId === callId : m.toolName === data.tool),
                );
              if (card) {
                card.toolOk = Boolean(data.success);
                card.content = String(data.output || "");
              }
            } else if (type === "approval.required" && !data.decision) {
              // deny 决策回传（带 decision 字段）不是新的待审批事件（中-13）
              pending = {
                runId: String(runId), toolCallId: String(data.tool_call_id),
                tool: String(data.tool), args: JSON.stringify(data.arguments, null, 1),
              };
            } else if (type === "message.completed") {
              const streamed = stream.some((b) => b.role === "assistant" && b.content);
              if (!streamed && data.content) {
                // 缓存命中/护栏拒绝的回答只有 message.completed.content、没有 delta
                // （六 低项）：直播期气泡原先一直空白，要等流结束回读才有内容。
                const filled = completeDelta(stream, String(data.content), agent);
                if (filled && data.citations) filled.citations = data.citations as Citation[];
              } else if (data.citations) {
                const last = stream[stream.length - 1];
                if (last && last.role === "assistant") last.citations = data.citations as Citation[];
              }
            } else if (type === "grounding.checked") {
              // 接地检查完成：替换正文（block/annotate/重答）+ 挂解析后的引用与接地度
              applyGroundingEvent(stream, data as Record<string, unknown>);
            } else if (type === "handoff") {
              stream.push({ role: "assistant", content: `—— 转交专家 ${data.to} ——`, agentTag: "handoff" });
            } else if (type === "run.failed") {
              // 全库核对四 杂项：run.failed 原先对话页零呈现——流正常收尾、无错误
              // 条，用户以为成功，要去「运行」页才看到失败。
              const reason = String(data.error || "运行失败");
              stream.push({ role: "assistant", content: `⚠ ${reason}` });
              setError(reason);
            } else if (type === "run.cancelled") {
              stream.push({ role: "assistant", content: "（运行已取消）" });
            }
            // 中-13：本 run 的审批已成功决策过——旧 pending 闭包随任何后续事件
            // 复活卡片（点批准必 409），此处一并清掉。
            if (pending && handledApprovalRef.current === `${pending.runId}:${pending.toolCallId}`) {
              pending = null;
            }
            setLive([...stream]);
            if (pending) setApproval(pending);
          },
        },
      );
      // 中-26：流结束后回读落库结果——会话已切走时直接收场，不得覆盖新会话消息
      if (activeIdRef.current !== streamSessionId) return;
      // Refresh persisted transcript (session may have been created server-side).
      const items = await refreshSessions();
      // 先按标题匹配本次消息，匹配不到才取最新会话（原实现 `|| items[0]` 写在
      // find 谓词内恒为真值，导致无论匹配与否都取第一条）
      const created = items.find((s) => s.title.includes(content.slice(0, 12)));
      const targetId = !streamSessionId && created ? created.id : streamSessionId || (items.length ? items[0].id : "");
      if (targetId) {
        if (targetId !== activeIdRef.current) {
          activateSession(targetId);
        }
        const { session } = await api.session(targetId);
        if (activeIdRef.current === targetId) setMessages(session.messages || []);
      }
    } catch (err) {
      // 中-26：会话切换/停止触发的 abort 不是错误，静默收场不弹错误条
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      // 中-26：仅当本流仍持有流槽位时才收尾清理——切换会话后新流可能已在
      // 运行，旧流收尾不得清掉新流的 live/busy 状态（清理职责归 openSession）
      if (abortRef.current === controller) {
        abortRef.current = null;
        runIdRef.current = ""; // run 已终态：不清空会让"停止"按钮取消到旧 run
        setLive([]);
        setApproval(null);
        setBusy(false);
      }
    }
  };

  const stopRun = async () => {
    abortRef.current?.abort();
    if (runIdRef.current) {
      await api.cancel(runIdRef.current).catch(() => undefined);
    }
    runIdRef.current = "";
    setBusy(false);
    setApproval(null);
    await refreshSessions().catch(() => undefined);
    const currentId = activeIdRef.current;
    if (currentId) {
      const { session } = await api.session(currentId).catch(() => ({ session: null }));
      // 等待期间可能已切走：只覆盖仍是当前会话的消息
      if (session && activeIdRef.current === currentId) setMessages(session.messages || []);
    }
  };

  const decide = async (decision: "approve" | "deny") => {
    if (!approval) return;
    const decidedAtSessionId = activeIdRef.current;
    // 中-13：决策成功即登记（run:call）——onEvent 里据此丢弃旧 pending；失败
    // （409 已被并发决策等）保留卡片并提示，不再走 800ms 刷新。
    try {
      await api.approve(approval.runId, decision, approval.toolCallId);
      handledApprovalRef.current = `${approval.runId}:${approval.toolCallId}`;
    } catch (err) {
      setError(String(err));
      return;
    }
    // Resumed events arrive on the original stream (still open); keep the UI live
    // by refreshing the transcript shortly after the model finishes.
    // 中-26：定时器 id 存 ref——切换会话/卸载时 clearTimeout；回调执行前
    // 校验仍停留在发起决策的会话，避免覆盖切换后新会话的消息。
    clearDecisionTimer();
    decisionTimerRef.current = setTimeout(async () => {
      decisionTimerRef.current = null;
      if (activeIdRef.current !== decidedAtSessionId) return;
      // 全库核对四 杂项：回调里的 api 调用无 catch——批准成功但转写刷新失败时
      // 审批卡永挂（再点批准吃 409）且 unhandled rejection。
      try {
        const runId = approval.runId ? (await api.run(approval.runId)).run.session_id : decidedAtSessionId;
        const { session } = await api.session(runId);
        if (activeIdRef.current !== decidedAtSessionId) return;
        setMessages(session.messages || []);
        setApproval(null);
      } catch (err) {
        setError(String(err));
        setApproval(null);
      }
    }, 800);
  };

  const renameSession = async (id: string) => {
    const title = prompt("新的会话标题：");
    if (!title || !title.trim()) return;
    await api.renameSession(id, title.trim()).catch((err) => setError(String(err)));
    refreshSessions().catch(() => undefined); // fire-and-forget 也收口（六 低项）
    if (activeIdRef.current === id) openSession(id);
  };

  const newSession = async () => {
    // 全库核对四 杂项：fire-and-forget 异步处理器统一收口（unhandled rejection 无 UI 反馈）
    try {
      const { session } = await api.createSession(agent, "新会话");
      await refreshSessions();
      await openSession(session.id);
    } catch (err) {
      setError(String(err));
    }
  };

  const removeSession = async (id: string) => {
    try {
      await api.deleteSession(id);
    } catch (err) {
      setError(String(err)); // 并发删除后点"删"→404：原先静默无提示
    }
    const items = await refreshSessions().catch(() => []);
    if (activeIdRef.current === id) {
      if (items.length) await openSession(items[0].id);
      else {
        activateSession("");
        setMessages([]);
      }
    }
  };

  const cancelRun = () => {
    // 中-17："断开"必须中止在途流——原先只清 UI 态，旧流闭包里的 pending 在
    // 后续事件到达时经 `if (pending) setApproval(pending)` 复活已失效的审批卡
    // （点批准必 409）。中止后事件守卫直接丢弃旧流事件；服务端 run 不受影响，
    // 重新打开会话时经 pending_call 恢复审批卡。
    abortRef.current?.abort();
    abortRef.current = null;
    runIdRef.current = ""; // 中-12：旧 run 已不在本组件的可停止范围内
    setApproval(null);
    setBusy(false);
  };

  // 历史消息渲染节点：assistant(tool_calls) 与其后 tool 结果按 call_id 合并为
  // 一张卡片（与流式终态一致），无主的结果单独成卡。
  const historyNodes = (() => {
    const results = new Map<string, MessageInfo>();
    for (const message of messages) {
      if (message.role === "tool" && message.tool_call_id) results.set(message.tool_call_id, message);
    }
    const claimed = new Set([...results.keys()].filter((id) => messages.some((m) => m.tool_calls?.some((c) => c.id === id))));
    const nodes: ReactNode[] = [];
    for (const message of messages) {
      if (message.role === "tool") {
        // 已并入对应调用卡片的不再单独渲染（孤立的 tool 结果仍显示）
        if (message.tool_call_id && claimed.has(message.tool_call_id)) continue;
        nodes.push(
          <MessageBubble
            key={message.id}
            role="tool"
            content={message.content}
            toolName={message.name || undefined}
            toolOk={message.metadata?.success === undefined ? undefined : Boolean(message.metadata.success)}
          />,
        );
        continue;
      }
      for (const call of message.tool_calls || []) {
        const result = results.get(call.id);
        nodes.push(
          <MessageBubble
            key={`${message.id}-${call.id}`}
            role="tool"
            content={result?.content || ""}
            toolName={call.name}
            toolArgs={JSON.stringify(call.arguments, null, 1)}
            toolOk={result?.metadata?.success === undefined ? undefined : Boolean(result.metadata.success)}
          />,
        );
      }
      if (message.role === "assistant" && (message.content || message.reasoning)) {
        nodes.push(
          <MessageBubble
            key={message.id}
            role={message.role}
            content={message.content}
            reasoning={message.reasoning || undefined}
            agentTag={message.agent || undefined}
            citations={(message.metadata?.citations as Citation[] | undefined) || undefined}
            grounding={(message.metadata?.grounding as GroundingInfo | undefined) || undefined}
          />,
        );
      } else if (message.role === "user") {
        // 平台记录（取消说明等，后端写回会话的 metadata.kind）不是用户说的话：按工具卡片
        // 渲染（第七轮 中-5）——supervisor 子代理停车被取消时父会话没有对应的调用请求，
        // 后端改写 USER 位说明让模型可见，控制台不能把它冒充成用户气泡。
        if (message.metadata?.kind === "cancel_note") {
          nodes.push(
            <MessageBubble
              key={message.id}
              role="tool"
              content={message.content}
              toolName={String(message.metadata.tool || "工具调用")}
              toolOk={false}
            />,
          );
        } else {
          nodes.push(<MessageBubble key={message.id} role="user" content={message.content} />);
        }
      }
    }
    return nodes;
  })();

  return (
    <div className="chat-layout">
      <aside className={`session-list ${sidebarOpen ? "" : "collapsed"}`}>
        <button
          className="ghost"
          style={{ width: "100%", marginBottom: 8 }}
          title={sidebarOpen ? "新建会话" : "新建会话（列表已收起）"}
          onClick={newSession}
        >
          {sidebarOpen ? "+ 新会话" : "+"}
        </button>
        {sessions.map((session) => (
          <div
            key={session.id}
            /* 低-28：会话项可点但内部还嵌"改名/删"按钮（button 不能嵌套交互
               元素），故用 role="button" + tabIndex + Enter/Space 键处理 */
            role="button"
            tabIndex={0}
            aria-current={session.id === activeId ? "true" : undefined}
            className={`session-item ${session.id === activeId ? "active" : ""}`}
            onClick={() => openSession(session.id)}
            onKeyDown={activateOnEnterSpace(() => openSession(session.id))}
          >
            <div className="session-title">{session.title || "(无标题)"}</div>
            <div className="session-meta">
              {session.agent} · {session.message_count} 条 · {new Date(session.updated_at * 1000).toLocaleTimeString()}
              <span style={{ float: "right" }}>
                <button
                  type="button"
                  className="session-action rename"
                  onClick={(event) => {
                    event.stopPropagation();
                    renameSession(session.id);
                  }}
                >
                  改名
                </button>
                <button
                  type="button"
                  className="session-action delete"
                  onClick={(event) => {
                    event.stopPropagation();
                    removeSession(session.id);
                  }}
                >
                  删
                </button>
              </span>
            </div>
          </div>
        ))}
      </aside>
      <section className="chat-main">
        <div className="chat-header">
          <button
            className="ghost"
            title={sidebarOpen ? "收起会话列表" : "展开会话列表"}
            onClick={() => setSidebarOpen(!sidebarOpen)}
          >
            {sidebarOpen ? "◧" : "▤"}
          </button>
          <select value={agent} onChange={(event) => setAgent(event.target.value)}>
            {agents.map((a) => (
              <option key={a.name} value={a.name}>
                {a.name} — {a.description || a.mode}
              </option>
            ))}
          </select>
          {busy && (
            <>
              <span style={{ color: "var(--muted)" }}>运行中…</span>
              <button className="ghost" onClick={stopRun}>■ 停止</button>
            </>
          )}
        </div>
        <div className="messages">
          {historyNodes}
          {live.map((message, index) => (
            <MessageBubble
              key={`live-${index}`}
              role={message.role}
              content={message.content}
              reasoning={message.reasoning}
              agentTag={message.agentTag}
              toolName={message.toolName}
              toolArgs={message.toolArgs}
              toolOk={message.toolOk}
              citations={message.citations}
              grounding={message.grounding}
              streaming={busy}
            />
          ))}
          {approval && (
            <div className="approval">
              ⚠ 需要人工审批：执行 <b>{approval.tool}</b>
              <pre style={{ fontSize: 11 }}>{approval.args}</pre>
              <button className="approve" onClick={() => decide("approve")}>批准</button>
              <button className="deny" onClick={() => decide("deny")}>拒绝</button>
              <button onClick={cancelRun}>断开</button>
            </div>
          )}
          {error && <div className="banner banner-error" style={{ borderRadius: 8 }}>{error}</div>}
          <div ref={bottomRef} />
        </div>
        <div className="composer">
          <textarea
            value={input}
            placeholder="输入内容，Enter 发送（Shift+Enter 换行）"
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={(event) => {
              // 输入法组合中的 Enter（选词确认）不是发送意图（中-14）：Firefox/Safari
              // 选词回车冒泡为 key==="Enter"，直接发送会把拼音半成品发出去。
              if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                send();
              }
            }}
          />
          <button onClick={send} disabled={busy || !input.trim()}>
            发送
          </button>
        </div>
      </section>
    </div>
  );
}

function MessageBubble(props: {
  role: string;
  content: string;
  reasoning?: string;
  agentTag?: string;
  toolName?: string;
  toolArgs?: string;
  toolOk?: boolean;
  citations?: Citation[];
  grounding?: GroundingInfo;
  streaming?: boolean;  // 流式进行中：思考展开 + 打字光标
}) {
  if (props.role === "tool") {
    return (
      <div className={`tool-card ${props.toolOk === undefined ? "ok" : props.toolOk ? "ok" : "error"}`}>
        <span className="tool-name">🔧 {props.toolName || "工具调用"}</span>{" "}
        {props.toolArgs && <span className="tool-args">{props.toolArgs}</span>}
        {props.content && (
          <pre style={{ margin: "6px 0 0", whiteSpace: "pre-wrap", maxHeight: 160, overflow: "auto", fontSize: 11 }}>
            {props.content}
          </pre>
        )}
      </div>
    );
  }
  const citations = props.citations ?? [];
  const validIndexes = new Set(citations.map((c) => c.index));
  const prepared = prepareCitationTokens(props.content || "", validIndexes);
  const html = restoreCitationTokens(renderMarkdown(prepared.text), prepared.tokens, citations);
  const citedList = citations.filter((c) => c.cited !== false);
  const otherList = citations.filter((c) => c.cited === false);
  const badge = groundingBadge(props.grounding);
  const unsupported = (props.grounding?.claims ?? []).filter((c) => c.supported === false);
  const scroll_to_citation = (index: number) => {
    document.getElementById(`cite-src-${index}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
  };
  const source_entry = (c: Citation) => (
    <span key={c.index} id={`cite-src-${c.index}`} className="citation-entry">
      <code
        role="button"
        tabIndex={0}
        title={c.snippet || c.title}
        onClick={() => scroll_to_citation(c.index)}
        onKeyDown={activateOnEnterSpace(() => scroll_to_citation(c.index))}
      >
        [{c.index}]
      </code>{" "}
      {c.kind === "web" && c.source ? (
        <a href={c.source} target="_blank" rel="noopener noreferrer">{c.title || c.source}</a>
      ) : (
        <span>{c.title}</span>
      )}
      {c.page ? ` · 第 ${c.page} 页` : ""}
      {c.source && c.kind !== "web" ? ` (${c.source})` : ""}
      {/* 原文高亮（面试缺口 #11）：spans 命中时展示被支撑结论的原文区间 */}
      {c.spans && c.spans.length > 0 && c.snippet ? (
        <details className="cite-snippet">
          <summary>原文依据</summary>
          <span dangerouslySetInnerHTML={{ __html: renderHighlightedSnippet(c.snippet, c.spans) }} />
        </details>
      ) : null}
      {";"}
    </span>
  );
  return (
    <div className={`msg ${props.role}`}>
      {props.agentTag && <div className="agent-tag">{props.agentTag}</div>}
      {props.reasoning && (
        <details className="reasoning" open={props.streaming || undefined}>
          <summary>💭 {props.streaming && !props.content ? "思考中…" : "思考过程（点击展开）"}</summary>
          <div className="reasoning-body">{props.reasoning}</div>
        </details>
      )}
      {props.role === "assistant" ? (
        <div
          className={`markdown-body ${props.streaming ? "streaming" : ""}`}
          dangerouslySetInnerHTML={{ __html: html }}
        />
      ) : (
        props.content
      )}
      {badge && <div className={`grounding-badge ${badge.tone === "ok" ? "ok" : "warn"}`}>{badge.text}</div>}
      {unsupported.length > 0 && (
        <details className="grounding-claims">
          <summary>未找到依据的结论（{unsupported.length}）</summary>
          <ul>
            {unsupported.map((claim, i) => (
              <li key={i}>
                {claim.text}
                {claim.fabricated_numbers && claim.fabricated_numbers.length > 0 && (
                  <span className="fabricated">（编造数字：{claim.fabricated_numbers.join("、")}）</span>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
      {citations.length > 0 && (
        <div className="citations">
          来源：
          {citedList.map(source_entry)}
          {otherList.length > 0 && (
            <details className="citation-others">
              <summary>其他检索命中（{otherList.length}）</summary>
              {otherList.map(source_entry)}
            </details>
          )}
        </div>
      )}
    </div>
  );
}
