import { describe, expect, it } from "vitest";
import { eventBelongsToCurrentSession } from "../lib/sessionScope";

// list.md 中-26：流式进行中切换会话——旧流的 onEvent 写入前必须校验
// "仍是当前会话"，否则旧会话内容会串进新会话视图。
describe("eventBelongsToCurrentSession", () => {
  it("会话 id 一致且流仍持有槽位时允许写入", () => {
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "s1",
        currentSessionId: "s1",
        ownsStreamSlot: true,
        aborted: false,
      }),
    ).toBe(true);
  });

  it("切换会话后旧流事件被丢弃（串屏修复的核心场景）", () => {
    // 发起流时在 s1，随后用户切到 s2——旧流事件不得写入 s2 视图
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "s1",
        currentSessionId: "s2",
        ownsStreamSlot: true,
        aborted: false,
      }),
    ).toBe(false);
  });

  it("abortRef 已被新流接管（槽位易主）时旧流事件被丢弃", () => {
    // 切回原会话再发新消息：会话 id 重新一致，但旧 controller 已不在槽位上
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "s1",
        currentSessionId: "s1",
        ownsStreamSlot: false,
        aborted: false,
      }),
    ).toBe(false);
  });

  it("流被主动中止（停止按钮/会话切换 abort）时事件被丢弃", () => {
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "s1",
        currentSessionId: "s1",
        ownsStreamSlot: true,
        aborted: true,
      }),
    ).toBe(false);
  });

  it("未指定槽位/中止状态时仅按会话 id 判定（decide 延迟刷新等场景）", () => {
    expect(eventBelongsToCurrentSession({ streamSessionId: "s1", currentSessionId: "s1" })).toBe(true);
    expect(eventBelongsToCurrentSession({ streamSessionId: "s1", currentSessionId: "s2" })).toBe(false);
  });

  it("尚未落库的新会话（空 id）期间事件属于当前视图", () => {
    // 新会话首条消息：发起流时 activeId 为 ""，服务端随后才建会话——
    // 流式期间 "" === "" 事件照常写入，不被误丢
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "",
        currentSessionId: "",
        ownsStreamSlot: true,
        aborted: false,
      }),
    ).toBe(true);
    expect(
      eventBelongsToCurrentSession({
        streamSessionId: "",
        currentSessionId: "created-id",
        ownsStreamSlot: true,
        aborted: false,
      }),
    ).toBe(false);
  });
});
