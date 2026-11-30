/**
 * 会话作用域守卫（list.md 中-26）：流式回调 / 延迟回调写入视图前校验
 * "仍是当前会话"。抽成纯函数便于单测——切换会话后旧流事件必须被丢弃。
 */

/**
 * 流式事件是否允许写入当前视图。三个条件缺一不可：
 * 1. 发起流时的会话 id 仍是当前活跃会话（切换后旧流一律丢弃）；
 * 2. 该流仍是"当前流"（abortRef 未被其他流接管的 ownership 校验）；
 * 3. 流未被主动中止（用户点停止 / 会话切换触发的 abort）。
 */
export function eventBelongsToCurrentSession(options: {
  streamSessionId: string;
  currentSessionId: string;
  ownsStreamSlot?: boolean;
  aborted?: boolean;
}): boolean {
  if (options.aborted) return false;
  if (options.ownsStreamSlot === false) return false;
  return options.streamSessionId === options.currentSessionId;
}
